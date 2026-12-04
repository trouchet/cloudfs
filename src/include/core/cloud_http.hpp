#pragma once
// Must be defined before any Windows header (pulled in by curl/curl.h on Windows)
// to prevent min/max macro pollution that breaks std::min/std::max.
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include "core/cloud_metrics.hpp"

#include <chrono>
#include <functional>
#include <string>
#include <unordered_map>
#include <vector>

#include <curl/curl.h>

namespace duckdb {

// ─────────────────────────────────────────────────────────────────────────────
// HttpRequest / HttpResponse
// Shared HTTP plumbing used by all backends.
// ─────────────────────────────────────────────────────────────────────────────

// Whether sending a request twice has the same effect as sending it once, as
// declared by the code that builds it (#88).  It decides which failures
// CloudHttpClient may retry after:
//   kIdempotent     any retryable status or transport error.
//   kNonIdempotent  only failures that show the server did not act on the
//                   request: no connection (DNS, connect), or a 429 or 503
//                   answer.  Never a lost or cut-off exchange (SEND_ERROR,
//                   RECV_ERROR, a timeout) nor a 500, 502 or 504, which may
//                   come after the work was done.
//   kUnspecified    not classified yet: retried like kIdempotent, the policy
//                   every request had before.  The cloud backends (SharePoint,
//                   OneDrive, Google Drive, Dropbox) still send these; their
//                   classification is pending, after their contract tests.
enum class HttpIdempotency : uint8_t { kUnspecified, kIdempotent, kNonIdempotent };

struct HttpRequest {
    std::string method = "GET";
    std::string url;
    std::unordered_map<std::string, std::string> headers;
    std::string body; // for POST/PUT with string body
    const char* body_data = nullptr;
    int64_t body_size = 0; // for PUT with binary body
    // PEM file of CA certificates to verify the server with, instead of the
    // system store (CURLOPT_CAINFO).  Empty: the system store.  Only the VFS
    // backend sets it, from the vfs secret's CA_CERT.
    std::string ca_info;
    HttpIdempotency idempotency = HttpIdempotency::kUnspecified;

    // Range request helpers
    void SetRange(int64_t offset, int64_t length) {
        headers["Range"] =
            "bytes=" + std::to_string(offset) + "-" + std::to_string(offset + length - 1);
    }
    void SetBearerAuth(const std::string& token) {
        if (!token.empty())
            headers["Authorization"] = "Bearer " + token;
    }
    void SetContentRange(int64_t offset, int64_t length, int64_t total) {
        headers["Content-Range"] = "bytes " + std::to_string(offset) + "-" +
                                   std::to_string(offset + length - 1) + "/" +
                                   (total >= 0 ? std::to_string(total) : "*");
    }
};

struct HttpResponse {
    long status = 0;
    std::string body;
    // Set when curl_easy_perform() fails at the transport level (DNS, TCP,
    // TLS, timeout, ...). In that case status stays 0 because no HTTP
    // response was ever received, so callers need this to explain why.
    std::string error;
    std::unordered_map<std::string, std::string> headers;
    // Set when CloudHttpClient stopped retrying early: the server asked for a
    // longer wait than the policy allows, the total duration ran out, or the
    // request is not idempotent and the failure may have followed its effect.
    std::string retry_note;
    // The curl_easy_perform() calls of the call this response ends.
    int attempts = 0;
    bool ok() const { return status >= 200 && status < 300; }
    std::string header(const std::string& k) const {
        auto it = headers.find(k);
        return it == headers.end() ? "" : it->second;
    }
    // Human-readable status for error messages: the HTTP status code, plus
    // the curl transport error when the request never got an HTTP response
    // (status == 0). Use this instead of std::to_string(status) when
    // building user-facing error strings.
    std::string StatusLine() const {
        std::string line = std::to_string(status);
        if (status == 0 && !error.empty())
            line += " — " + error;
        if (!retry_note.empty())
            line += " (" + retry_note + ")";
        return line;
    }
    // StatusLine() plus a trimmed excerpt of the response body.  Providers put
    // their own error code and explanation there (Graph "error.code", Google
    // "error.errors[].reason", Dropbox "error_summary"), and passing it
    // through unparsed is what turns "createFolder failed" into something a
    // user can act on.  Collapses whitespace so a pretty-printed JSON error
    // does not become a multi-line exception message.
    std::string Describe(size_t max_body = 200) const;
};

// ─────────────────────────────────────────────────────────────────────────────
// CloudHttpClient
// Shared libcurl wrapper with:
//   - retry of 429/5xx with exponential backoff or the server's Retry-After,
//     bounded per wait (max_wait_ms) and per call (max_elapsed_ms); a 429 or
//     503 with Retry-After does not count against max_retries
//   - a request that receives nothing for the stall timeout fails, and is
//     not retried; no attempt outlives the call's max_elapsed_ms
//   - direct-to-buffer range reads (zero-copy for Parquet footer reads)
//   - connection reuse (CURLOPT_TCP_KEEPALIVE)
//   - follow redirects (for pre-auth URL hops)
// ─────────────────────────────────────────────────────────────────────────────
// Retry policy for CloudHttpClient — declared outside class to avoid GCC nested-struct issues
struct CloudRetryPolicy {
    // Retries after a failure the server gave no time for: a retryable status
    // without Retry-After, or a transport error.  Waits back off exponentially.
    int max_retries = 4;
    // Retries after a 429 or 503 that carries Retry-After, counted apart from
    // max_retries (#205): the server said when to come back, so those waits
    // are bounded by max_elapsed_ms, and this cap only keeps a server that
    // never stops asking from holding the call for the whole of it.
    int max_retry_after_retries = 10;
    int initial_wait_ms = 500;
    double backoff_factor = 2.0;
    int max_wait_ms = 30000;
    // Upper bound on the whole call, attempts and waits included: each
    // attempt's curl timeout is what is left of it, and a retry is only
    // started with at least a second to run.
    int max_elapsed_ms = 120000;
    std::vector<int> retryable = {429, 500, 502, 503, 504};
    // How to wait between attempts; unset means std::this_thread::sleep_for.
    // Tests inject a recorder.
    std::function<void(int ms)> sleep_for_ms;
};

// The PEM bundle of trusted CAs to give curl: $SSL_CERT_FILE or
// $CURL_CA_BUNDLE when set to a file, else the first bundle found at the
// usual Linux and macOS locations.  Empty when there is none, which leaves
// curl's built-in default.  Takes the environment and the filesystem as
// arguments so it can be tested; SystemCABundle() is the real thing.
std::string FindCABundle(const std::function<std::string(const char*)>& getenv_fn,
                         const std::function<bool(const std::string&)>& is_file);

// FindCABundle() over the process environment and filesystem, looked up once.
const std::string& SystemCABundle();

// Points a curl handle at the CAs to verify servers with: `ca_info` when
// given, else SystemCABundle().  Every handle that makes an HTTPS request
// goes through this.
void UseTrustStore(CURL* c, const std::string& ca_info = "");

// Parses an HTTP Retry-After value (RFC 9110 §10.2.3): delay-seconds or an
// IMF-fixdate.  Returns the wait in milliseconds (0 for a date in the past),
// or -1 when the value is absent or invalid.
int64_t ParseRetryAfterMs(const std::string& value, std::chrono::system_clock::time_point now);

// The first byte position of a Content-Range value of the form
// "bytes <first>-<last>/<total or *>" (RFC 9110 §14.4), or -1 when the value
// is absent, unsatisfied ("bytes */<total>") or malformed.
int64_t ParseContentRangeStart(const std::string& value);

class CloudHttpClient {
  public:
    CloudHttpClient();
    ~CloudHttpClient();

    // General-purpose request (body returned in response.body)
    HttpResponse Execute(const HttpRequest& req,
                         const CloudRetryPolicy& policy = CloudRetryPolicy());

    // Optimized range read: writes directly into caller's buffer.
    // Returns bytes written, or -1 on error.  A 206 may hold fewer bytes than
    // asked for: the caller checks the count.  A 206 whose Content-Range does
    // not start at `offset` is an error.  A 200 (Range ignored) is accepted
    // only at offset 0.
    // `ca_info` as in HttpRequest.
    int64_t ReadRange(const std::string& url, const std::string& access_token, int64_t offset,
                      int64_t length, char* out_buffer, std::string& err,
                      const CloudRetryPolicy& policy = CloudRetryPolicy(),
                      const std::string& ca_info = "");

    // Seconds a request may go without receiving any data, connecting
    // included, before it fails with "timed out: no data from the server".
    // Read before every attempt, so a setting changed with SET applies to
    // the next request.  Unset or < 1: kDefaultStallTimeoutS.
    static constexpr int64_t kDefaultStallTimeoutS = 30;
    void SetStallTimeout(std::function<int64_t()> seconds) {
        stall_timeout_s_ = std::move(seconds);
    }

    // Convenience wrappers
    HttpResponse Get(const std::string& url, const std::string& token,
                     const std::string& range_header = "");
    HttpResponse Post(const std::string& url, const std::string& token, const std::string& body,
                      const std::string& ct = "application/json");
    HttpResponse Put(const std::string& url, const char* data, int64_t size,
                     const std::unordered_map<std::string, std::string>& extra_headers = {});
    HttpResponse Delete(const std::string& url, const std::string& token);
    HttpResponse Patch(const std::string& url, const std::string& token, const std::string& body,
                       const std::string& ct = "application/json");

    // Counters of the requests made through this client; off by default.
    HttpMetrics& Metrics() { return metrics_; }

    // Where collection is switched on and off: read at the start of every
    // Execute() and ReadRange(), which then turn Metrics() on or off to match,
    // so a setting changed with SET applies to the next request.  Unset, only
    // Metrics().SetEnabled() decides.
    void SetMetricsSwitch(std::function<bool()> on) { metrics_switch_ = std::move(on); }
    // Metrics().Enabled() after applying the switch, if there is one: what
    // decides whether the work about to start is counted.
    bool MetricsOn();

  private:
    static size_t WriteCb(char* p, size_t s, size_t n, void* ud);
    static size_t WriteBufCb(char* p, size_t s, size_t n, void* ud);
    static size_t HeaderCb(char* p, size_t s, size_t n, void* ud);

    CURL* MakeCurl(HttpResponse& resp);

    bool ShouldRetry(long status, const CloudRetryPolicy& policy);
    int64_t StallTimeoutS() const;

    std::function<int64_t()> stall_timeout_s_;
    std::function<bool()> metrics_switch_;
    HttpMetrics metrics_;
};

// ─────────────────────────────────────────────────────────────────────────────
// UrlUtil
// Safe URL parameter encoding using libcurl's built-in percent-encoding.
// ─────────────────────────────────────────────────────────────────────────────
struct UrlUtil {
    // Percent-encode a single string (for query params, path segments)
    static std::string Encode(const std::string& s);
    // Percent-encode a slash-separated path segment by segment, keeping the
    // slashes: "/Shared Documents/a#b.csv" → "/Shared%20Documents/a%23b.csv"
    static std::string EncodePath(const std::string& path);
    // Build a query string from key-value pairs (returns "k1=v1&k2=v2")
    static std::string BuildQuery(const std::vector<std::pair<std::string, std::string>>& params);
};

// ─────────────────────────────────────────────────────────────────────────────
// JsonUtil
// Reading: typed accessors over a JSON document, parsed with yyjson.  A key is
// always looked up in the top-level object of `json`; invalid JSON or a missing
// key yields the empty/zero value.
// Writing: escaping helpers for building request bodies.
// ─────────────────────────────────────────────────────────────────────────────
struct JsonUtil {
    // Strings are returned unescaped; numbers and booleans as text; objects and
    // arrays as JSON text (so "is the key present" checks keep working).
    static std::string GetString(const std::string& json, const std::string& key);
    // Accepts JSON numbers and numeric strings.
    static int64_t GetInt64(const std::string& json, const std::string& key);
    static bool GetBool(const std::string& json, const std::string& key);
    // Unix milliseconds for an ISO-8601 / RFC-3339 timestamp held at `key`,
    // the form every provider uses for modification times
    // (Graph "lastModifiedDateTime", Drive "modifiedTime", Dropbox
    // "server_modified").  0 when the key is missing or unparseable.
    static int64_t GetTimestampMs(const std::string& json, const std::string& key);
    // The parser behind GetTimestampMs, exposed for testing.
    // Accepts YYYY-MM-DDThh:mm:ss with optional fractional seconds and an
    // optional zone (Z, +hh:mm, -hhmm).  No zone is read as UTC.
    // Returns 0 for anything it does not fully understand.
    static int64_t ParseIso8601Ms(const std::string& s);
    // True when `key` holds a JSON object (e.g. the "folder" facet of a Graph item).
    static bool HasObject(const std::string& json, const std::string& key);
    // Elements of the array at `key`, each as JSON text, for use with the
    // accessors above:  for (auto& item : GetArray(body, "files")) GetString(item, "id")
    static std::vector<std::string> GetArray(const std::string& json, const std::string& key);
    // Elements of an array of strings, unescaped.
    static std::vector<std::string> GetStringArray(const std::string& json, const std::string& key);
    // Safe JSON string builder with proper escaping
    static std::string MakeObject(const std::vector<std::pair<std::string, std::string>>& kv);
    // Escape a string for safe inclusion in JSON (handles quotes, backslashes, control chars)
    static std::string EscapeJsonString(const std::string& s);
    // A complete JSON string literal, quotes included: abc → "abc".
    // Use this for every user-controlled value placed in a request body.
    static std::string Quote(const std::string& s);
    // Like Quote(), but the result is pure ASCII: every non-ASCII character
    // (and DEL) becomes a \uXXXX escape.  Required for JSON carried in an HTTP
    // header, e.g. Dropbox-API-Arg.  Input is expected to be UTF-8.
    static std::string QuoteAscii(const std::string& s);
};

} // namespace duckdb
