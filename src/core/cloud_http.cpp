#include "core/cloud_http.hpp"

#include "core/provider_error.hpp"

#include "yyjson.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <sstream>
#include <thread>

#ifndef _WIN32
#include <sys/stat.h>
#endif

#include <curl/curl.h>

namespace duckdb {

// ─── Write callbacks ──────────────────────────────────────────────────────────
size_t CloudHttpClient::WriteCb(char* p, size_t s, size_t n, void* ud) {
    static_cast<HttpResponse*>(ud)->body.append(p, s * n);
    return s * n;
}

struct BufCtx {
    char* buf;
    int64_t cap;
    int64_t* written;
};
size_t CloudHttpClient::WriteBufCb(char* p, size_t s, size_t n, void* ud) {
    auto* c = static_cast<BufCtx*>(ud);
    int64_t bytes = (int64_t)(s * n);
    int64_t space = c->cap - *c->written;
    int64_t copy = std::min(bytes, space);
    if (copy > 0) {
        memcpy(c->buf + *c->written, p, copy);
        *c->written += copy;
    }
    return s * n; // always consume; excess is discarded when server ignores Range
}

size_t CloudHttpClient::HeaderCb(char* p, size_t s, size_t n, void* ud) {
    auto* r = static_cast<HttpResponse*>(ud);
    std::string h(p, s * n);
    auto colon = h.find(':');
    if (colon != std::string::npos) {
        std::string key = h.substr(0, colon);
        std::string val = h.substr(colon + 1);
        while (!val.empty() && (val.front() == ' ' || val.front() == '\t'))
            val.erase(val.begin());
        while (!val.empty() && (val.back() == '\r' || val.back() == '\n' || val.back() == ' '))
            val.pop_back();
        std::transform(key.begin(), key.end(), key.begin(), ::tolower);
        r->headers[key] = val;
    }
    return s * n;
}

// ─── CURL setup ───────────────────────────────────────────────────────────────
CURL* CloudHttpClient::MakeCurl(HttpResponse& resp) {
    CURL* c = curl_easy_init();
    curl_easy_setopt(c, CURLOPT_WRITEFUNCTION, WriteCb);
    curl_easy_setopt(c, CURLOPT_WRITEDATA, &resp);
    curl_easy_setopt(c, CURLOPT_HEADERFUNCTION, HeaderCb);
    curl_easy_setopt(c, CURLOPT_HEADERDATA, &resp);

    // Security: verify both peer certificate AND hostname
    curl_easy_setopt(c, CURLOPT_SSL_VERIFYPEER, 1L);
    curl_easy_setopt(c, CURLOPT_SSL_VERIFYHOST, 2L); // Verify hostname matches cert
    UseTrustStore(c);
    curl_easy_setopt(c, CURLOPT_NOSIGNAL, 1L); // Thread-safe, no signals

    curl_easy_setopt(c, CURLOPT_FOLLOWLOCATION, 1L);
    curl_easy_setopt(c, CURLOPT_MAXREDIRS, 5L);
    curl_easy_setopt(c, CURLOPT_TCP_KEEPALIVE, 1L);
    return c;
}

static struct curl_slist* BuildHeaders(const std::unordered_map<std::string, std::string>& hdrs) {
    struct curl_slist* list = nullptr;
    for (auto& [k, v] : hdrs)
        list = curl_slist_append(list, (k + ": " + v).c_str());
    return list;
}

CloudHttpClient::CloudHttpClient() {
    curl_global_init(CURL_GLOBAL_DEFAULT);
}
CloudHttpClient::~CloudHttpClient() {}

bool CloudHttpClient::ShouldRetry(long status, const CloudRetryPolicy& p) {
    return std::find(p.retryable.begin(), p.retryable.end(), (int)status) != p.retryable.end();
}

// ─── Trust store ──────────────────────────────────────────────────────────────
// The Linux binary is built on a RHEL-family image and links curl statically,
// so the CA path compiled into it is /etc/pki/tls/certs/ca-bundle.crt.  On
// Debian, Ubuntu, Alpine or openSUSE that file does not exist and every HTTPS
// request failed with "problem with the SSL CA cert".  The bundle is found at
// run time instead, as DuckDB's httpfs does.
std::string FindCABundle(const std::function<std::string(const char*)>& getenv_fn,
                         const std::function<bool(const std::string&)>& is_file) {
    for (const char* var : {"SSL_CERT_FILE", "CURL_CA_BUNDLE"}) {
        const std::string path = getenv_fn(var);
        if (!path.empty() && is_file(path))
            return path;
    }
    static const char* kBundles[] = {
        "/etc/ssl/certs/ca-certificates.crt",                // Debian, Ubuntu, Arch, Gentoo
        "/etc/pki/tls/certs/ca-bundle.crt",                  // Fedora, RHEL, CentOS
        "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem", // RHEL 7+
        "/etc/ssl/ca-bundle.pem",                            // openSUSE
        "/etc/pki/tls/cacert.pem",                           // OpenELEC
        "/etc/ssl/cert.pem",                                 // Alpine, macOS, BSD
    };
    for (const char* path : kBundles)
        if (is_file(path))
            return path;
    return "";
}

const std::string& SystemCABundle() {
#ifdef _WIN32
    // curl on Windows verifies against the system certificate store.
    static const std::string bundle;
#else
    static const std::string bundle = FindCABundle(
        [](const char* var) {
            const char* v = std::getenv(var);
            return std::string(v ? v : "");
        },
        [](const std::string& path) {
            struct stat st;
            return ::stat(path.c_str(), &st) == 0 && S_ISREG(st.st_mode);
        });
#endif
    return bundle;
}

void UseTrustStore(CURL* c, const std::string& ca_info) {
    const std::string& ca = ca_info.empty() ? SystemCABundle() : ca_info;
    if (!ca.empty())
        curl_easy_setopt(c, CURLOPT_CAINFO, ca.c_str());
}

// ─── Timeouts ─────────────────────────────────────────────────────────────────
int64_t CloudHttpClient::StallTimeoutS() const {
    const int64_t s = stall_timeout_s_ ? stall_timeout_s_() : 0;
    return s >= 1 ? s : kDefaultStallTimeoutS;
}

// The time limits of one attempt.  Connecting may take `stall_s`, and so may
// any stretch without data afterwards (under 1 byte/s for that long), which is
// how a server that accepted the connection and went silent is detected.  The
// whole attempt may take `attempt_ms`, what is left of the call's budget, so a
// slow but steady transfer still ends with the call.
static void ApplyTimeouts(CURL* c, int64_t stall_s, int64_t attempt_ms) {
    curl_easy_setopt(c, CURLOPT_CONNECTTIMEOUT_MS, (long)(stall_s * 1000));
    curl_easy_setopt(c, CURLOPT_LOW_SPEED_LIMIT, 1L);
    curl_easy_setopt(c, CURLOPT_LOW_SPEED_TIME, (long)stall_s);
    curl_easy_setopt(c, CURLOPT_TIMEOUT_MS, (long)attempt_ms);
}

// Which limit ended an attempt that failed with CURLE_OPERATION_TIMEDOUT,
// in words.  Call before curl_easy_cleanup().
static std::string TimeoutCause(CURL* c, int64_t stall_s, int64_t attempt_ms) {
    curl_off_t pretransfer_us = 0;
    curl_off_t total_us = 0;
    curl_easy_getinfo(c, CURLINFO_PRETRANSFER_TIME_T, &pretransfer_us);
    curl_easy_getinfo(c, CURLINFO_TOTAL_TIME_T, &total_us);
    if (total_us / 1000 + 100 >= attempt_ms)
        return "timed out: the request did not finish within " + std::to_string(attempt_ms) +
               " ms, the time left of the limit for the whole call";
    const std::string setting = " s (cloudfs_http_timeout)";
    if (pretransfer_us == 0)
        return "timed out: no connection to the server within " + std::to_string(stall_s) + setting;
    return "timed out: no data from the server for " + std::to_string(stall_s) + setting;
}

// ─── Retry timing ─────────────────────────────────────────────────────────────
static bool AllDigits(const std::string& s) {
    return !s.empty() && s.find_first_not_of("0123456789") == std::string::npos;
}

// Days since 1970-01-01 for a proleptic Gregorian date (H. Hinnant's algorithm),
// so no timegm(), which Windows lacks.
static int64_t DaysFromCivil(int64_t y, unsigned m, unsigned d) {
    y -= m <= 2;
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const unsigned yoe = (unsigned)(y - era * 400);
    const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + (int64_t)doe - 719468;
}

// IMF-fixdate, the form RFC 9110 requires senders to use:
// "Sun, 06 Nov 1994 08:49:37 GMT".
static bool ParseImfFixdate(const std::string& s, int64_t& out_epoch_s) {
    static const char* kMonths[] = {"Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"};
    if (s.size() != 29 || s[3] != ',' || s[4] != ' ' || s[7] != ' ' || s[11] != ' ' ||
        s[16] != ' ' || s[19] != ':' || s[22] != ':' || s[25] != ' ' || s.substr(26) != "GMT")
        return false;
    const std::string day = s.substr(5, 2), year = s.substr(12, 4), hh = s.substr(17, 2),
                      mm = s.substr(20, 2), ss = s.substr(23, 2);
    if (!AllDigits(day) || !AllDigits(year) || !AllDigits(hh) || !AllDigits(mm) || !AllDigits(ss))
        return false;
    unsigned month = 0;
    for (unsigned i = 0; i < 12; ++i)
        if (s.compare(8, 3, kMonths[i]) == 0)
            month = i + 1;
    const int d = std::stoi(day), h = std::stoi(hh), mi = std::stoi(mm), se = std::stoi(ss);
    if (month == 0 || d < 1 || d > 31 || h > 23 || mi > 59 || se > 60)
        return false;
    out_epoch_s =
        DaysFromCivil(std::stoi(year), month, (unsigned)d) * 86400 + h * 3600 + mi * 60 + se;
    return true;
}

int64_t ParseRetryAfterMs(const std::string& value, std::chrono::system_clock::time_point now) {
    const auto first = value.find_first_not_of(" \t");
    if (first == std::string::npos)
        return -1;
    const std::string v = value.substr(first, value.find_last_not_of(" \t") - first + 1);
    if (AllDigits(v)) {
        if (v.size() > 9) // more than ~31 years: not a real request
            return -1;
        return std::stoll(v) * 1000;
    }
    int64_t at_s = 0;
    if (!ParseImfFixdate(v, at_s))
        return -1;
    const int64_t now_ms =
        std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()).count();
    return std::max<int64_t>(0, at_s * 1000 - now_ms);
}

int64_t ParseContentRangeStart(const std::string& value) {
    const auto first = value.find_first_not_of(" \t");
    if (first == std::string::npos || value.size() - first < 6)
        return -1;
    std::string unit = value.substr(first, 6);
    std::transform(unit.begin(), unit.end(), unit.begin(), ::tolower);
    if (unit != "bytes ")
        return -1;
    const auto dash = value.find('-', first + 6);
    const auto slash = value.find('/', first + 6);
    if (dash == std::string::npos || slash == std::string::npos || slash < dash)
        return -1;
    const std::string start = value.substr(first + 6, dash - first - 6);
    const std::string last = value.substr(dash + 1, slash - dash - 1);
    if (!AllDigits(start) || !AllDigits(last) || start.size() > 18 || last.size() > 18)
        return -1;
    const int64_t from = std::stoll(start);
    return std::stoll(last) < from ? -1 : from;
}

// Paces the attempts of one call: whether to try again, how long to wait
// first, and when to stop.  Waits follow the server's Retry-After when it sends
// one and exponential backoff with jitter otherwise.  Both the single wait and
// the whole call are bounded by the policy.
// Two kinds of retry are counted apart (#205): those after a 429 or 503 with
// Retry-After, where the server said when to come back, against
// max_retry_after_retries; every other one against max_retries.
// Every wait and early stop is reported to `metrics` when given; injected
// waits count the same as real ones.  Every note that ends the retries says
// how many attempts were made and how long was spent waiting.
class RetryClock {
  public:
    RetryClock(const CloudRetryPolicy& p, HttpMetrics* metrics)
        : p_(p), metrics_(metrics), start_(std::chrono::steady_clock::now()) {}

    // After an attempt answered with a retryable status: waits before the
    // next one and returns true, or returns false and explains why in `note`.
    bool AfterStatus(const HttpResponse& resp, std::string& note) {
        ++attempts_;
        new_connection_ = false;
        const int64_t asked =
            ParseRetryAfterMs(resp.header("retry-after"), std::chrono::system_clock::now());
        if (asked >= 0 && metrics_)
            metrics_->RecordRetryAfterReceived();
        if (asked > p_.max_wait_ms) {
            if (metrics_)
                metrics_->RecordRetryStopped(HttpRetryStop::kWaitTooLong);
            note = "retries stopped: the server asked to wait " + std::to_string(asked / 1000) +
                   " s (Retry-After), more than the limit of " +
                   std::to_string(p_.max_wait_ms / 1000) + " s, " + Spent();
            return false;
        }
        // Throttled or unavailable, and told when to come back: the server did
        // not act on the request, and waiting as asked is what it wants.
        const bool told_when = asked >= 0 && (resp.status == 429 || resp.status == 503);
        if (told_when) {
            if (retry_after_retries_ >= p_.max_retry_after_retries) {
                note = "retries stopped: the server asked " +
                       std::to_string(retry_after_retries_ + 1) +
                       " times to come back later (429 or 503 with Retry-After), " + Spent();
                return false;
            }
            if (!Sleep(asked, true, true, note))
                return false;
            ++retry_after_retries_;
            return true;
        }
        if (retries_ >= p_.max_retries) {
            note = Exhausted();
            return false;
        }
        if (!Sleep(asked >= 0 ? asked : Backoff(), true, asked >= 0, note))
            return false;
        ++retries_;
        return true;
    }

    // After an attempt that failed in transport (no HTTP answer, `rc`): as
    // AfterStatus().
    // A connection dropped mid-exchange (SEND_ERROR, RECV_ERROR: a reset, a
    // keep-alive the server closed) says nothing about load, so when it is
    // the call's first failure the retry goes out at once, on a new
    // connection (#204).  Any failure after that backs off as usual, starting
    // from initial_wait_ms; so does a refused connection, where the server
    // may be down.
    bool AfterTransport(CURLcode rc, std::string& note) {
        const bool dropped = rc == CURLE_SEND_ERROR || rc == CURLE_RECV_ERROR;
        const bool first_failure = attempts_ == 0;
        ++attempts_;
        if (retries_ >= p_.max_retries) {
            note = Exhausted();
            return false;
        }
        if (!Sleep(dropped && first_failure ? 0 : Backoff(), false, false, note))
            return false;
        ++retries_;
        new_connection_ = true;
        return true;
    }

    // Whether the next attempt must open a new connection: the last one
    // failed in transport, so a connection kept alive may be the cause.
    // Every attempt uses its own curl handle today, so this only keeps that
    // true if handles ever share a connection cache.
    bool NewConnection() const { return new_connection_; }

    // What the next attempt may take: the rest of the call's budget.
    int64_t Remaining() const { return std::max<int64_t>(1, p_.max_elapsed_ms - Elapsed()); }

  private:
    static constexpr int64_t kMinAttemptMs = 1000;

    // The next exponential wait, with jitter of ±20% so clients that failed
    // together do not retry together.
    int64_t Backoff() {
        int64_t ms = (int64_t)(p_.initial_wait_ms * std::pow(p_.backoff_factor, backoffs_++));
        ms = std::min<int64_t>(ms, p_.max_wait_ms);
        const int64_t jitter = (ms * 20) / 100;
        return std::max<int64_t>(0, ms + (rand() % (jitter * 2 + 1)) - jitter);
    }

    // Waits `ms`, unless the attempt after it could not finish within the
    // call's limit.
    bool Sleep(int64_t ms, bool after_status, bool retry_after, std::string& note) {
        if (Elapsed() + ms + kMinAttemptMs > p_.max_elapsed_ms) {
            if (metrics_)
                metrics_->RecordRetryStopped(HttpRetryStop::kElapsed);
            note = "retries stopped: waiting " + std::to_string(ms) +
                   " ms would leave less than 1 s of the limit of " +
                   std::to_string(p_.max_elapsed_ms) + " ms for the whole request, " + Spent();
            return false;
        }
        if (ms <= 0) {
            // A retry at once: nothing to wait for.
        } else if (p_.sleep_for_ms) {
            p_.sleep_for_ms((int)ms);
            injected_ms_ += ms;
        } else {
            std::this_thread::sleep_for(std::chrono::milliseconds(ms));
        }
        waited_ms_ += ms;
        if (metrics_)
            metrics_->RecordRetry(after_status, retry_after, ms);
        return true;
    }

    std::string Exhausted() const {
        return "retries exhausted (at most " + std::to_string(p_.max_retries) + "), " + Spent();
    }

    // "after 5 attempts and 7.4 s of waiting"
    std::string Spent() const {
        char waited[32];
        snprintf(waited, sizeof(waited), "%.1f", (double)waited_ms_ / 1000.0);
        return "after " + std::to_string(attempts_) + (attempts_ == 1 ? " attempt" : " attempts") +
               " and " + waited + " s of waiting";
    }

    int64_t Elapsed() const {
        const auto real = std::chrono::steady_clock::now() - start_;
        return std::chrono::duration_cast<std::chrono::milliseconds>(real).count() + injected_ms_;
    }

    const CloudRetryPolicy& p_;
    HttpMetrics* metrics_;
    std::chrono::steady_clock::time_point start_;
    int64_t injected_ms_ = 0;     // waits a test recorded instead of sleeping
    int64_t waited_ms_ = 0;       // every wait, slept or recorded
    int attempts_ = 0;            // failed attempts seen
    int retries_ = 0;             // against max_retries
    int retry_after_retries_ = 0; // against max_retry_after_retries
    int backoffs_ = 0;            // exponent of the next backoff
    bool new_connection_ = false; // see NewConnection()
};

// ─── Metrics ──────────────────────────────────────────────────────────────────
static_assert(CURL_LAST <= kCurlCodeSlots, "kCurlCodeSlots must hold every CURLcode");

static int64_t TimeInfoUs(CURL* c, CURLINFO what) {
    curl_off_t us = 0;
    return curl_easy_getinfo(c, what, &us) == CURLE_OK ? (int64_t)us : -1;
}

// Reports one finished curl_easy_perform() on `c`.
static void RecordAttempt(HttpMetrics& metrics, CURL* c, HttpEndpoint endpoint, CURLcode rc,
                          long status) {
    HttpAttemptSample s;
    s.endpoint = endpoint;
    s.curl_code = (int)rc;
    s.status = status;
    curl_off_t bytes = 0;
    if (curl_easy_getinfo(c, CURLINFO_SIZE_UPLOAD_T, &bytes) == CURLE_OK)
        s.bytes_sent = (int64_t)bytes;
    if (curl_easy_getinfo(c, CURLINFO_SIZE_DOWNLOAD_T, &bytes) == CURLE_OK)
        s.bytes_received = (int64_t)bytes;
    long connects = 0;
    if (curl_easy_getinfo(c, CURLINFO_NUM_CONNECTS, &connects) == CURLE_OK)
        s.new_connections = connects;
    s.connect_us = TimeInfoUs(c, CURLINFO_CONNECT_TIME_T);
    s.time_to_first_byte_us = TimeInfoUs(c, CURLINFO_STARTTRANSFER_TIME_T);
    s.total_us = TimeInfoUs(c, CURLINFO_TOTAL_TIME_T);
    metrics.RecordAttempt(s);
}

bool CloudHttpClient::MetricsOn() {
    if (metrics_switch_) {
        const bool on = metrics_switch_();
        if (on != metrics_.Enabled())
            metrics_.SetEnabled(on);
        return on;
    }
    return metrics_.Enabled();
}

// ─── Idempotency (#88) ────────────────────────────────────────────────────────
// A transport error that proves the request never reached a server: nothing
// was sent, so nothing can have been done.
static bool FailedBeforeSending(CURLcode rc) {
    return rc == CURLE_COULDNT_RESOLVE_HOST || rc == CURLE_COULDNT_RESOLVE_PROXY ||
           rc == CURLE_COULDNT_CONNECT;
}

// An answer in which the server says it did not do the work: throttled (429)
// or unavailable (503).  A 500, 502 or 504 says no such thing.
static bool RefusedWithoutActing(long status) {
    return status == 429 || status == 503;
}

// The note for a retry withheld because the request is not idempotent.
static std::string NotIdempotentNote(const HttpRequest& req, int attempt) {
    return "not retried: " + req.method +
           " is not idempotent and the failure may have come after the server acted on it"
           " (attempt " +
           std::to_string(attempt + 1) + ")";
}

// ─── Execute ──────────────────────────────────────────────────────────────────
HttpResponse CloudHttpClient::Execute(const HttpRequest& req, const CloudRetryPolicy& policy) {
    // Decided once per call, so its attempts are counted with its request.
    const bool metered = MetricsOn();
    const HttpEndpoint endpoint = metered ? ClassifyEndpoint(req.url) : HttpEndpoint::kOther;
    if (metered)
        metrics_.RecordRequest(endpoint);
    RetryClock clock(policy, metered ? &metrics_ : nullptr);
    const bool once_only = req.idempotency == HttpIdempotency::kNonIdempotent;
    // A retry the policy would make, withheld because the request may have
    // taken effect: the caller gets this attempt's response, and why.
    auto withhold = [&](HttpResponse& resp, int attempt) {
        if (metered)
            metrics_.RecordRetryStopped(HttpRetryStop::kNotIdempotent);
        resp.retry_note = NotIdempotentNote(req, attempt);
    };
    for (int attempt = 0;; ++attempt) {
        HttpResponse resp;
        resp.attempts = attempt + 1;
        CURL* c = MakeCurl(resp);
        if (clock.NewConnection())
            curl_easy_setopt(c, CURLOPT_FRESH_CONNECT, 1L);
        const int64_t stall_s = StallTimeoutS();
        const int64_t attempt_ms = clock.Remaining();
        ApplyTimeouts(c, stall_s, attempt_ms);
        curl_easy_setopt(c, CURLOPT_URL, req.url.c_str());

        if (req.method == "POST") {
            curl_easy_setopt(c, CURLOPT_POST, 1L);
            curl_easy_setopt(c, CURLOPT_POSTFIELDS, req.body.c_str());
            curl_easy_setopt(c, CURLOPT_POSTFIELDSIZE, (long)req.body.size());
        } else if (req.method == "PUT") {
            curl_easy_setopt(c, CURLOPT_CUSTOMREQUEST, "PUT");
            if (req.body_data) {
                curl_easy_setopt(c, CURLOPT_POSTFIELDS, req.body_data);
                curl_easy_setopt(c, CURLOPT_POSTFIELDSIZE, (long)req.body_size);
            } else {
                curl_easy_setopt(c, CURLOPT_POSTFIELDS, req.body.c_str());
                curl_easy_setopt(c, CURLOPT_POSTFIELDSIZE, (long)req.body.size());
            }
        } else if (req.method == "DELETE") {
            curl_easy_setopt(c, CURLOPT_CUSTOMREQUEST, "DELETE");
        } else if (req.method == "PATCH") {
            curl_easy_setopt(c, CURLOPT_CUSTOMREQUEST, "PATCH");
            curl_easy_setopt(c, CURLOPT_POSTFIELDS, req.body.c_str());
            curl_easy_setopt(c, CURLOPT_POSTFIELDSIZE, (long)req.body.size());
        }

        auto* hdrs = BuildHeaders(req.headers);
        if (hdrs)
            curl_easy_setopt(c, CURLOPT_HTTPHEADER, hdrs);
        if (!req.ca_info.empty())
            UseTrustStore(c, req.ca_info); // replaces the system store MakeCurl set

        CURLcode rc = curl_easy_perform(c);
        curl_easy_getinfo(c, CURLINFO_RESPONSE_CODE, &resp.status);
        if (metered)
            RecordAttempt(metrics_, c, endpoint, rc, resp.status);
        if (rc != CURLE_OK)
            resp.error = curl_easy_strerror(rc);
        if (rc == CURLE_OPERATION_TIMEDOUT)
            resp.error += "; " + TimeoutCause(c, stall_s, attempt_ms);
        if (hdrs)
            curl_slist_free_all(hdrs);
        curl_easy_cleanup(c);

        if (rc != CURLE_OK) {
            // Headers may have arrived before the failure; a cut-off body is
            // still no response.
            resp.status = 0;
            // A timeout is not retried: the server already had the whole
            // stall timeout to answer, and the call's budget may be spent.
            // A send or receive error may come after the server got the whole
            // request, so only an idempotent request is retried after one.
            const bool retryable_curl = rc == CURLE_COULDNT_RESOLVE_HOST ||
                                        rc == CURLE_COULDNT_CONNECT || rc == CURLE_SEND_ERROR ||
                                        rc == CURLE_RECV_ERROR;
            if (!retryable_curl)
                return resp;
            if (once_only && !FailedBeforeSending(rc)) {
                withhold(resp, attempt);
                return resp;
            }
            if (clock.AfterTransport(rc, resp.retry_note))
                continue;
            return resp;
        }
        // Out of attempts, or told to stop: the caller gets this last response
        // (status, headers and body), never an empty one.
        if (!ShouldRetry(resp.status, policy))
            return resp;
        if (once_only && !RefusedWithoutActing(resp.status)) {
            withhold(resp, attempt);
            return resp;
        }
        if (!clock.AfterStatus(resp, resp.retry_note))
            return resp;
    }
}

// ─── ReadRange ────────────────────────────────────────────────────────────────
int64_t CloudHttpClient::ReadRange(const std::string& url, const std::string& access_token,
                                   int64_t offset, int64_t length, char* out_buffer,
                                   std::string& err, const CloudRetryPolicy& policy,
                                   const std::string& ca_info) {
    const bool metered = MetricsOn();
    const HttpEndpoint endpoint = metered ? ClassifyEndpoint(url) : HttpEndpoint::kOther;
    if (metered) {
        metrics_.RecordRequest(endpoint);
        metrics_.RecordRangeRequest(length);
    }
    RetryClock clock(policy, metered ? &metrics_ : nullptr);
    for (;;) {
        int64_t written = 0;
        BufCtx ctx{out_buffer, length, &written};

        HttpResponse resp_hdr; // for headers only
        CURL* c = curl_easy_init();
        curl_easy_setopt(c, CURLOPT_URL, url.c_str());
        if (clock.NewConnection())
            curl_easy_setopt(c, CURLOPT_FRESH_CONNECT, 1L);

        // Security: verify both peer certificate AND hostname
        curl_easy_setopt(c, CURLOPT_SSL_VERIFYPEER, 1L);
        curl_easy_setopt(c, CURLOPT_SSL_VERIFYHOST, 2L);
        UseTrustStore(c, ca_info);
        const int64_t stall_s = StallTimeoutS();
        const int64_t attempt_ms = clock.Remaining();
        ApplyTimeouts(c, stall_s, attempt_ms);
        curl_easy_setopt(c, CURLOPT_NOSIGNAL, 1L);

        curl_easy_setopt(c, CURLOPT_FOLLOWLOCATION, 1L);
        curl_easy_setopt(c, CURLOPT_MAXREDIRS, 5L);
        curl_easy_setopt(c, CURLOPT_WRITEFUNCTION, WriteBufCb);
        curl_easy_setopt(c, CURLOPT_WRITEDATA, &ctx);
        curl_easy_setopt(c, CURLOPT_HEADERFUNCTION, HeaderCb);
        curl_easy_setopt(c, CURLOPT_HEADERDATA, &resp_hdr);

        char range_hdr[64];
        snprintf(range_hdr, sizeof(range_hdr), "Range: bytes=%lld-%lld", (long long)offset,
                 (long long)(offset + length - 1));

        struct curl_slist* hdrs = nullptr;
        hdrs = curl_slist_append(hdrs, range_hdr);
        if (!access_token.empty())
            hdrs = curl_slist_append(hdrs, ("Authorization: Bearer " + access_token).c_str());
        curl_easy_setopt(c, CURLOPT_HTTPHEADER, hdrs);

        CURLcode rc = curl_easy_perform(c);
        long status = 0;
        curl_easy_getinfo(c, CURLINFO_RESPONSE_CODE, &status);
        if (metered)
            RecordAttempt(metrics_, c, endpoint, rc, status);
        if (rc != CURLE_OK)
            err = std::string("curl: ") + curl_easy_strerror(rc);
        if (rc == CURLE_OPERATION_TIMEDOUT)
            err += "; " + TimeoutCause(c, stall_s, attempt_ms);
        curl_slist_free_all(hdrs);
        curl_easy_cleanup(c);

        std::string note;
        if (rc != CURLE_OK) {
            // A timeout is not retried, as in Execute().
            if (rc != CURLE_OPERATION_TIMEDOUT && clock.AfterTransport(rc, note))
                continue;
            if (!note.empty())
                err += " (" + note + ")";
            return -1;
        }
        if (ShouldRetry(status, policy)) {
            resp_hdr.status = status;
            if (clock.AfterStatus(resp_hdr, note))
                continue;
            // Falls through to the error below, which adds `note`.
        }

        // Strict range read handling: we expect 206 Partial Content
        if (status == 206) {
            // The server honoured Range, possibly with fewer bytes than asked
            // for.  Content-Range says where they start: anything but the
            // requested offset would put the wrong bytes in the buffer.
            const std::string content_range = resp_hdr.header("content-range");
            if (!content_range.empty() && ParseContentRangeStart(content_range) != offset) {
                err = "ReadRange: asked for bytes from offset " + std::to_string(offset) +
                      ", server sent Content-Range '" + content_range + "'";
                return -1;
            }
            if (metered)
                metrics_.RecordRangeReceived(written);
            return written;
        }

        // Server returned 200 OK - it ignored the Range header
        // This is a data correctness issue: we asked for a specific slice
        // but got a full response starting at offset 0.
        // Only safe if we can verify Content-Range or offset is 0.
        if (status == 200) {
            // Check if we requested from offset 0
            if (offset == 0 && written <= length) {
                // Safe: full file starting at 0 is same as range from 0
                if (metered)
                    metrics_.RecordRangeReceived(written);
                return written;
            }
            // Otherwise, this is a correctness bug - don't silently return wrong data
            err = "Server ignored Range header (returned 200 instead of 206) - data correctness "
                  "issue";
            return -1;
        }

        err = "ReadRange HTTP " + std::to_string(status);
        // The error body went to the caller's buffer: it holds the provider's
        // error code (#64).
        const std::string detail = ProviderErrorDetail(std::string(out_buffer, (size_t)written));
        if (!detail.empty())
            err += ": " + detail;
        if (!note.empty())
            err += " (" + note + ")";
        return -1;
    }
}

// ─── Convenience wrappers ─────────────────────────────────────────────────────
HttpResponse CloudHttpClient::Get(const std::string& url, const std::string& tok,
                                  const std::string& range_hdr) {
    HttpRequest r;
    r.url = url;
    r.SetBearerAuth(tok);
    if (!range_hdr.empty())
        r.headers["Range"] = range_hdr;
    return Execute(r);
}
HttpResponse CloudHttpClient::Post(const std::string& url, const std::string& tok,
                                   const std::string& body, const std::string& ct) {
    HttpRequest r;
    r.method = "POST";
    r.url = url;
    r.body = body;
    r.SetBearerAuth(tok);
    r.headers["Content-Type"] = ct;
    return Execute(r);
}
HttpResponse CloudHttpClient::Put(const std::string& url, const char* data, int64_t sz,
                                  const std::unordered_map<std::string, std::string>& extra) {
    HttpRequest r;
    r.method = "PUT";
    r.url = url;
    r.body_data = data;
    r.body_size = sz;
    for (auto& [k, v] : extra)
        r.headers[k] = v;
    char cl[32];
    snprintf(cl, sizeof(cl), "%lld", (long long)sz);
    r.headers["Content-Length"] = cl;
    return Execute(r);
}
HttpResponse CloudHttpClient::Delete(const std::string& url, const std::string& tok) {
    HttpRequest r;
    r.method = "DELETE";
    r.url = url;
    r.SetBearerAuth(tok);
    return Execute(r);
}
HttpResponse CloudHttpClient::Patch(const std::string& url, const std::string& tok,
                                    const std::string& body, const std::string& ct) {
    HttpRequest r;
    r.method = "PATCH";
    r.url = url;
    r.body = body;
    r.SetBearerAuth(tok);
    r.headers["Content-Type"] = ct;
    return Execute(r);
}

// ─── URL encoding ─────────────────────────────────────────────────────────────
std::string UrlUtil::Encode(const std::string& s) {
    CURL* c = curl_easy_init();
    char* enc = curl_easy_escape(c, s.c_str(), (int)s.size());
    std::string result(enc);
    curl_free(enc);
    curl_easy_cleanup(c);
    return result;
}

std::string UrlUtil::EncodePath(const std::string& path) {
    std::string out;
    size_t start = 0;
    while (start <= path.size()) {
        size_t slash = path.find('/', start);
        if (slash == std::string::npos)
            slash = path.size();
        if (slash > start)
            out += Encode(path.substr(start, slash - start));
        if (slash < path.size())
            out += '/';
        start = slash + 1;
    }
    return out;
}
std::string UrlUtil::BuildQuery(const std::vector<std::pair<std::string, std::string>>& params) {
    if (params.empty())
        return "";
    std::string q;
    for (size_t i = 0; i < params.size(); ++i) {
        if (i > 0)
            q += "&";
        q += Encode(params[i].first) + "=" + Encode(params[i].second);
    }
    return q;
}

// ─── JsonUtil ─────────────────────────────────────────────────────────────────
// ─── JsonUtil: reading ────────────────────────────────────────────────────────
// Responses are parsed with yyjson (vendored by DuckDB).  Every accessor looks
// the key up in the TOP-LEVEL object only, so a nested object or a string that
// happens to contain the key name can never shadow the field being read.
namespace {

using namespace duckdb_yyjson; // NOLINT

class JsonDoc {
  public:
    explicit JsonDoc(const std::string& json)
        : doc_(yyjson_read(json.data(), json.size(), YYJSON_READ_NOFLAG)) {}
    ~JsonDoc() {
        if (doc_)
            yyjson_doc_free(doc_);
    }
    JsonDoc(const JsonDoc&) = delete;
    JsonDoc& operator=(const JsonDoc&) = delete;

    // Member `key` of the root object, or nullptr (also for invalid JSON).
    yyjson_val* Get(const std::string& key) const {
        if (!doc_)
            return nullptr;
        yyjson_val* root = yyjson_doc_get_root(doc_);
        if (!yyjson_is_obj(root))
            return nullptr;
        return yyjson_obj_getn(root, key.data(), key.size());
    }

  private:
    yyjson_doc* doc_;
};

std::string Serialize(yyjson_val* val) {
    size_t len = 0;
    char* raw = yyjson_val_write(val, YYJSON_WRITE_NOFLAG, &len);
    if (!raw)
        return "";
    std::string out(raw, len);
    free(raw);
    return out;
}

// Text of a value: strings unquoted and unescaped, scalars as written,
// objects and arrays as JSON.  null and missing are "".
std::string ToText(yyjson_val* val) {
    if (!val || yyjson_is_null(val))
        return "";
    if (yyjson_is_str(val))
        return std::string(yyjson_get_str(val), yyjson_get_len(val));
    if (yyjson_is_bool(val))
        return yyjson_get_bool(val) ? "true" : "false";
    return Serialize(val);
}

} // namespace

std::string JsonUtil::GetString(const std::string& json, const std::string& key) {
    JsonDoc doc(json);
    return ToText(doc.Get(key));
}

std::string HttpResponse::Describe(size_t max_body) const {
    std::string out = StatusLine();
    if (body.empty())
        return out;

    std::string excerpt;
    excerpt.reserve(std::min(body.size(), max_body) + 1);
    bool in_space = false;
    for (char c : body) {
        const bool is_space = (c == ' ' || c == '\t' || c == '\n' || c == '\r');
        if (is_space) {
            in_space = true;
            continue;
        }
        if (in_space && !excerpt.empty())
            excerpt += ' ';
        in_space = false;
        excerpt += c;
        if (excerpt.size() >= max_body)
            break;
    }
    if (excerpt.empty())
        return out;
    if (excerpt.size() >= max_body)
        excerpt += "…";
    return out + ": " + excerpt;
}

int64_t JsonUtil::GetInt64(const std::string& json, const std::string& key) {
    JsonDoc doc(json);
    yyjson_val* val = doc.Get(key);
    if (!val)
        return 0;
    if (yyjson_is_sint(val))
        return yyjson_get_sint(val);
    if (yyjson_is_uint(val))
        return (int64_t)yyjson_get_uint(val);
    if (yyjson_is_real(val))
        return (int64_t)yyjson_get_real(val);
    if (yyjson_is_str(val)) // some APIs send 64-bit numbers as strings (Drive "size")
        return (int64_t)strtoll(yyjson_get_str(val), nullptr, 10);
    return 0;
}

// Days since 1970-01-01 for a proleptic Gregorian date.  Pure arithmetic, so
// it is free of the locale, timezone-database and thread-safety problems that
// come with timegm()/mktime(), and it behaves the same on every platform.
// (Howard Hinnant, "chrono-Compatible Low-Level Date Algorithms".)
static int64_t DaysFromCivil(int64_t y, int m, int d) {
    y -= m <= 2;
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const int64_t yoe = y - era * 400;                                  // [0, 399]
    const int64_t doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1; // [0, 365]
    const int64_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;          // [0, 146096]
    return era * 146097 + doe - 719468;
}

// Read exactly `n` digits starting at `i`, advancing `i`.  False if there are
// not that many digits, which keeps the parser strict about field widths.
static bool ReadDigits(const std::string& s, size_t& i, int n, int& out) {
    if (i + (size_t)n > s.size())
        return false;
    int v = 0;
    for (int k = 0; k < n; ++k) {
        const char c = s[i + (size_t)k];
        if (c < '0' || c > '9')
            return false;
        v = v * 10 + (c - '0');
    }
    i += (size_t)n;
    out = v;
    return true;
}

int64_t JsonUtil::ParseIso8601Ms(const std::string& s) {
    size_t i = 0;
    int year = 0, month = 0, day = 0, hour = 0, minute = 0, second = 0;
    if (!ReadDigits(s, i, 4, year) || i >= s.size() || s[i++] != '-')
        return 0;
    if (!ReadDigits(s, i, 2, month) || i >= s.size() || s[i++] != '-')
        return 0;
    if (!ReadDigits(s, i, 2, day))
        return 0;
    if (i >= s.size() || (s[i] != 'T' && s[i] != 't' && s[i] != ' '))
        return 0;
    ++i;
    if (!ReadDigits(s, i, 2, hour) || i >= s.size() || s[i++] != ':')
        return 0;
    if (!ReadDigits(s, i, 2, minute) || i >= s.size() || s[i++] != ':')
        return 0;
    if (!ReadDigits(s, i, 2, second))
        return 0;

    // Fractional seconds: keep milliseconds, ignore any further precision.
    int64_t millis = 0;
    if (i < s.size() && (s[i] == '.' || s[i] == ',')) {
        ++i;
        int digits = 0;
        while (i < s.size() && s[i] >= '0' && s[i] <= '9') {
            if (digits < 3)
                millis = millis * 10 + (s[i] - '0');
            ++digits;
            ++i;
        }
        if (digits == 0)
            return 0;
        for (; digits < 3; ++digits)
            millis *= 10;
    }

    // Zone.  Absent means UTC: every provider CloudFS talks to sends Z.
    int64_t offset_minutes = 0;
    if (i < s.size()) {
        const char z = s[i];
        if (z == 'Z' || z == 'z') {
            ++i;
        } else if (z == '+' || z == '-') {
            ++i;
            int oh = 0, om = 0;
            if (!ReadDigits(s, i, 2, oh))
                return 0;
            if (i < s.size() && s[i] == ':')
                ++i;
            if (!ReadDigits(s, i, 2, om))
                return 0;
            offset_minutes = (int64_t)oh * 60 + om;
            if (z == '-')
                offset_minutes = -offset_minutes;
        } else {
            return 0;
        }
    }
    if (i != s.size())
        return 0;

    // Range-check before converting, so nonsense dates do not silently roll
    // over into a plausible-looking timestamp.
    if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || second > 60)
        return 0;

    const int64_t days = DaysFromCivil(year, month, day);
    const int64_t secs =
        days * 86400 + (int64_t)hour * 3600 + (int64_t)minute * 60 + second - offset_minutes * 60;
    return secs * 1000 + millis;
}

int64_t JsonUtil::GetTimestampMs(const std::string& json, const std::string& key) {
    const std::string raw = GetString(json, key);
    return raw.empty() ? 0 : ParseIso8601Ms(raw);
}

bool JsonUtil::GetBool(const std::string& json, const std::string& key) {
    JsonDoc doc(json);
    yyjson_val* val = doc.Get(key);
    if (!val)
        return false;
    if (yyjson_is_bool(val))
        return yyjson_get_bool(val);
    return yyjson_is_str(val) && std::string(yyjson_get_str(val), yyjson_get_len(val)) == "true";
}

bool JsonUtil::HasObject(const std::string& json, const std::string& key) {
    JsonDoc doc(json);
    return yyjson_is_obj(doc.Get(key));
}

std::vector<std::string> JsonUtil::GetArray(const std::string& json, const std::string& key) {
    std::vector<std::string> items;
    JsonDoc doc(json);
    yyjson_val* arr = doc.Get(key);
    if (!yyjson_is_arr(arr))
        return items;
    items.reserve(yyjson_arr_size(arr));
    size_t idx, max;
    yyjson_val* elem;
    yyjson_arr_foreach(arr, idx, max, elem) items.push_back(Serialize(elem));
    return items;
}

std::vector<std::string> JsonUtil::GetStringArray(const std::string& json, const std::string& key) {
    std::vector<std::string> items;
    JsonDoc doc(json);
    yyjson_val* arr = doc.Get(key);
    if (!yyjson_is_arr(arr))
        return items;
    size_t idx, max;
    yyjson_val* elem;
    yyjson_arr_foreach(arr, idx, max, elem) items.push_back(ToText(elem));
    return items;
}

// ─── JsonUtil: writing ────────────────────────────────────────────────────────
std::string JsonUtil::MakeObject(const std::vector<std::pair<std::string, std::string>>& kv) {
    std::string s = "{";
    for (size_t i = 0; i < kv.size(); ++i) {
        if (i)
            s += ",";
        s += "\"" + EscapeJsonString(kv[i].first) + "\":\"" + EscapeJsonString(kv[i].second) + "\"";
    }
    return s + "}";
}

std::string JsonUtil::Quote(const std::string& s) {
    return "\"" + EscapeJsonString(s) + "\"";
}

std::string JsonUtil::QuoteAscii(const std::string& s) {
    const std::string escaped = EscapeJsonString(s);
    std::string out = "\"";
    auto append_unit = [&out](unsigned unit) {
        char buf[7];
        snprintf(buf, sizeof(buf), "\\u%04x", unit);
        out += buf;
    };
    for (size_t i = 0; i < escaped.size();) {
        unsigned char c = (unsigned char)escaped[i];
        if (c < 0x7F) {
            out += (char)c;
            ++i;
            continue;
        }
        // Decode one UTF-8 sequence; malformed input becomes U+FFFD.
        unsigned cp = 0xFFFD;
        size_t len = 1;
        if (c >= 0xC2 && c <= 0xDF)
            len = 2, cp = c & 0x1F;
        else if (c >= 0xE0 && c <= 0xEF)
            len = 3, cp = c & 0x0F;
        else if (c >= 0xF0 && c <= 0xF4)
            len = 4, cp = c & 0x07;
        else if (c == 0x7F)
            cp = 0x7F;
        if (len > 1) {
            if (i + len > escaped.size()) {
                cp = 0xFFFD;
                len = 1;
            } else {
                for (size_t k = 1; k < len; ++k) {
                    unsigned char cc = (unsigned char)escaped[i + k];
                    if ((cc & 0xC0) != 0x80) {
                        cp = 0xFFFD;
                        len = 1;
                        break;
                    }
                    cp = (cp << 6) | (cc & 0x3F);
                }
            }
        }
        if (cp >= 0x10000) { // outside the BMP: UTF-16 surrogate pair
            cp -= 0x10000;
            append_unit(0xD800 + (cp >> 10));
            append_unit(0xDC00 + (cp & 0x3FF));
        } else {
            append_unit(cp);
        }
        i += len;
    }
    return out + "\"";
}

std::string JsonUtil::EscapeJsonString(const std::string& s) {
    std::string result;
    result.reserve(s.size());
    for (char c : s) {
        switch (c) {
        case '"':
            result += "\\\"";
            break;
        case '\\':
            result += "\\\\";
            break;
        case '\b':
            result += "\\b";
            break;
        case '\f':
            result += "\\f";
            break;
        case '\n':
            result += "\\n";
            break;
        case '\r':
            result += "\\r";
            break;
        case '\t':
            result += "\\t";
            break;
        default:
            if ((unsigned char)c < 0x20) {
                char buf[7];
                snprintf(buf, sizeof(buf), "\\u%04x", (int)c);
                result += buf;
            } else {
                result += c;
            }
        }
    }
    return result;
}

} // namespace duckdb
