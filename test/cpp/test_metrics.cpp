// Unit tests for the HTTP metrics collector (BENCH-001A, #67): what
// CloudHttpClient counts for each request, attempt, response and retry wait,
// that nothing secret reaches the metrics, and that the counters are exact
// under concurrency and silent when collection is off.
//
// Uses the scripted loopback server of test_retry.cpp; waits are injected so
// nothing sleeps.
//
//   make -C test/cpp

#include "core/cloud_http.hpp"
#include "core/cloud_metrics.hpp"

#include "scripted_server.hpp"

#include <chrono>
#include <cstdio>
#include <string>
#include <thread>
#include <vector>

using duckdb::ClassifyEndpoint;
using duckdb::CloudHttpClient;
using duckdb::CloudRetryPolicy;
using duckdb::DurationBucket;
using duckdb::DurationBucketUpperUs;
using duckdb::FsOp;
using duckdb::FsOpName;
using duckdb::HttpAttemptSample;
using duckdb::HttpEndpoint;
using duckdb::HttpMetrics;
using duckdb::HttpMetricsSnapshot;
using duckdb::HttpRequest;
using duckdb::HttpResponse;

static int g_failures = 0;

static void Check(const std::string& what, long long got, long long want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %lld\n  want: %lld\n", what.c_str(), got, want);
}

static void CheckTrue(const std::string& what, bool ok, const std::string& detail = "") {
    if (ok)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s %s\n", what.c_str(), detail.c_str());
}

static CloudRetryPolicy Recording(std::vector<int>& waits) {
    CloudRetryPolicy p;
    p.sleep_for_ms = [&waits](int ms) { waits.push_back(ms); };
    return p;
}

static HttpResponse Get(CloudHttpClient& client, const std::string& url,
                        const CloudRetryPolicy& p) {
    HttpRequest r;
    r.url = url;
    return client.Execute(r, p);
}

static const HttpMetricsSnapshot::Endpoint& Ep(const HttpMetricsSnapshot& s, HttpEndpoint e) {
    return s.endpoints[static_cast<size_t>(e)];
}

// -1 when `key` is not in the flattened snapshot.
static long long Value(const HttpMetricsSnapshot& s, const std::string& key) {
    for (auto& kv : s.Flatten())
        if (kv.first == key)
            return kv.second;
    return -1;
}

static long long Sum(const std::vector<int>& v) {
    long long total = 0;
    for (int x : v)
        total += x;
    return total;
}

static std::string Repeat(char c, size_t n) {
    return std::string(n, c);
}

int main() {
    // ── Endpoint categories ──────────────────────────────────────────────────
    Check("classify stat", (int)ClassifyEndpoint("http://h:1/v1/stat?path=a"),
          (int)HttpEndpoint::kStat);
    Check("classify read", (int)ClassifyEndpoint("https://h/v1/read?path=%2Fx#frag"),
          (int)HttpEndpoint::kRead);
    Check("classify list", (int)ClassifyEndpoint("http://h/v1/list"), (int)HttpEndpoint::kList);
    Check("classify upload start", (int)ClassifyEndpoint("http://h/prefix/v1/upload/start"),
          (int)HttpEndpoint::kUploadStart);
    Check("classify upload chunk", (int)ClassifyEndpoint("http://h/v1/upload/chunk?session=s"),
          (int)HttpEndpoint::kUploadChunk);
    Check("classify upload finish", (int)ClassifyEndpoint("http://h/v1/upload/finish?session=s"),
          (int)HttpEndpoint::kUploadFinish);
    Check("classify upload abort", (int)ClassifyEndpoint("http://h/v1/upload/abort?session=s"),
          (int)HttpEndpoint::kUploadAbort);
    Check("classify delete", (int)ClassifyEndpoint("http://h/v1/delete?path=a"),
          (int)HttpEndpoint::kDelete);
    Check("classify mkdir", (int)ClassifyEndpoint("http://h/v1/mkdir"), (int)HttpEndpoint::kMkdir);
    Check("classify move", (int)ClassifyEndpoint("http://h/v1/move"), (int)HttpEndpoint::kMove);
    Check("classify ping", (int)ClassifyEndpoint("http://h/v1/ping"), (int)HttpEndpoint::kPing);
    Check("classify unknown op", (int)ClassifyEndpoint("http://h/v1/evil"),
          (int)HttpEndpoint::kOther);
    Check("classify op with suffix", (int)ClassifyEndpoint("http://h/v1/read/../x"),
          (int)HttpEndpoint::kOther);
    Check("classify /v1/ only in query", (int)ClassifyEndpoint("http://h/x?p=/v1/read"),
          (int)HttpEndpoint::kOther);
    Check("classify graph", (int)ClassifyEndpoint("https://graph.microsoft.com/v1.0/me/drive"),
          (int)HttpEndpoint::kOther);
    Check("classify empty", (int)ClassifyEndpoint(""), (int)HttpEndpoint::kOther);

    // ── Duration buckets ─────────────────────────────────────────────────────
    Check("bucket 0 us", (long long)DurationBucket(0), 0);
    Check("bucket 63 us", (long long)DurationBucket(63), 0);
    Check("bucket 64 us", (long long)DurationBucket(64), 1);
    Check("bucket 127 us", (long long)DurationBucket(127), 1);
    Check("bucket 128 us", (long long)DurationBucket(128), 2);
    Check("bucket huge", (long long)DurationBucket(1LL << 40), duckdb::kDurationBuckets - 1);
    Check("bucket negative", (long long)DurationBucket(-5), 0);
    Check("upper of bucket 0", DurationBucketUpperUs(0), 64);
    Check("upper of bucket 1", DurationBucketUpperUs(1), 128);
    Check("upper of last bucket", DurationBucketUpperUs(duckdb::kDurationBuckets - 1), -1);

    // ── 429, 429, 200: one request, three attempts, two retries ──────────────
    {
        ScriptedServer s(
            {Response(429, "", "slow"), Response(429, "", "slow"), Response(200, "", "ok")});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        auto r = Get(client, s.Url(), Recording(waits));
        Check("429x2: status", r.status, 200);
        auto m = client.Metrics().Snapshot();
        Check("429x2: http_requests_total", m.requests, 1);
        Check("429x2: http_attempts_total", m.attempts, 3);
        Check("429x2: http_retries_total", m.retries, 2);
        Check("429x2: http_429_total", m.status_429, 2);
        Check("429x2: http_status_total", m.status_total, 3);
        Check("429x2: status 200", m.status[200], 1);
        Check("429x2: status 429", m.status[429], 2);
        Check("429x2: no 5xx", m.status_5xx, 0);
        Check("429x2: retries after status", m.retries_after_status, 2);
        Check("429x2: retries after transport", m.retries_after_transport, 0);
        Check("429x2: backoff waits = injected waits", m.backoff_wait_ms, Sum(waits));
        Check("429x2: no Retry-After", m.retry_after_received, 0);
        Check("429x2: response bytes", m.bytes_received, 4 + 4 + 2);
        Check("429x2: endpoint other requests", Ep(m, HttpEndpoint::kOther).requests, 1);
        Check("429x2: endpoint other attempts", Ep(m, HttpEndpoint::kOther).attempts, 3);
        Check("429x2: flattened requests", Value(m, "http_requests_total"), 1);
        Check("429x2: flattened 429", Value(m, "http_429_total"), 2);
        Check("429x2: flattened status 429", Value(m, "http_status_429_total"), 2);
        Check("429x2: flattened retries", Value(m, "http_retries_total"), 2);
        Check("429x2: flattened endpoint", Value(m, "endpoint_other_attempts_total"), 3);

        // Timings are reported by curl for a completed transfer.
        CheckTrue("timing: connection time", m.connect_us > 0, std::to_string(m.connect_us));
        CheckTrue("timing: time to first byte", m.time_to_first_byte_us > 0,
                  std::to_string(m.time_to_first_byte_us));
        CheckTrue("timing: duration", m.duration_us > 0, std::to_string(m.duration_us));
        CheckTrue("timing: duration >= first byte", m.duration_us >= m.time_to_first_byte_us);
        Check("timing: one new connection per attempt", m.new_connections, 3);
        Check("timing: histogram counts every attempt", Ep(m, HttpEndpoint::kOther).duration_count,
              3);
        long long in_buckets = 0;
        for (auto b : Ep(m, HttpEndpoint::kOther).duration_buckets)
            in_buckets += b;
        Check("timing: bucket counts add up", in_buckets, 3);
        Check("timing: histogram sum is the duration", Ep(m, HttpEndpoint::kOther).duration_us_sum,
              m.duration_us);

        // Reset zeroes everything.
        client.Metrics().Reset();
        auto z = client.Metrics().Snapshot();
        for (auto& kv : z.Flatten())
            Check("reset: " + kv.first, kv.second, 0);
        Check("reset: status 200", z.status[200], 0);
        Check("reset: endpoint buckets", Ep(z, HttpEndpoint::kOther).duration_count, 0);
    }

    // ── Retry-After is counted with the wait it asked for ────────────────────
    {
        ScriptedServer s({Response(503, "Retry-After: 2\r\n", "busy"), Response(200, "", "ok")});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        Get(client, s.Url(), Recording(waits));
        auto m = client.Metrics().Snapshot();
        Check("retry-after: received", m.retry_after_received, 1);
        Check("retry-after: wait ms", m.retry_after_wait_ms, 2000);
        Check("retry-after: no backoff", m.backoff_wait_ms, 0);
        Check("retry-after: 503", m.status_503, 1);
        Check("retry-after: 5xx", m.status_5xx, 1);
        Check("retry-after: retries", m.retries, 1);
    }

    // ── Early stops ──────────────────────────────────────────────────────────
    {
        ScriptedServer s({Response(429, "Retry-After: 120\r\n", "later")});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_wait_ms = 30000;
        Get(client, s.Url(), p);
        auto m = client.Metrics().Snapshot();
        Check("too long: stopped", m.retry_stopped_wait_too_long, 1);
        Check("too long: Retry-After received", m.retry_after_received, 1);
        Check("too long: no retry", m.retries, 0);
        Check("too long: no elapsed stop", m.retry_stopped_elapsed, 0);
    }
    {
        ScriptedServer s({Response(503, "", "busy")});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_retries = 20;
        p.initial_wait_ms = 1000;
        p.backoff_factor = 1.0;
        p.max_elapsed_ms = 3500;
        Get(client, s.Url(), p);
        auto m = client.Metrics().Snapshot();
        Check("elapsed: stopped", m.retry_stopped_elapsed, 1);
        Check("elapsed: retries = waits", m.retries, (long long)waits.size());
        Check("elapsed: attempts = retries + 1", m.attempts, m.retries + 1);
        Check("elapsed: backoff total", m.backoff_wait_ms, Sum(waits));
    }

    // ── A refused connection is a transport error, not a status ─────────────
    {
        const int port = RefusedPort();
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_retries = 0;
        auto r = Get(client, "http://127.0.0.1:" + std::to_string(port) + "/x", p);
        Check("refused: status 0", r.status, 0);
        auto m = client.Metrics().Snapshot();
        Check("refused: transport errors", m.transport_errors, 1);
        Check("refused: by CURLcode", m.transport_errors_by_code[CURLE_COULDNT_CONNECT], 1);
        Check("refused: flattened code",
              Value(m, "http_transport_errors_curl_" + std::to_string((int)CURLE_COULDNT_CONNECT) +
                           "_total"),
              1);
        Check("refused: no status", m.status_total, 0);
        Check("refused: status 0 not counted", m.status[0], 0);
        Check("refused: one attempt", m.attempts, 1);
        Check("refused: no retry", m.retries, 0);
    }
    {
        const int port = RefusedPort();
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_retries = 1;
        Get(client, "http://127.0.0.1:" + std::to_string(port) + "/x", p);
        auto m = client.Metrics().Snapshot();
        Check("refused retried: retries after transport", m.retries_after_transport, 1);
        Check("refused retried: transport errors", m.transport_errors, 2);
    }

    // ── Range reads ──────────────────────────────────────────────────────────
    {
        const std::string data = Repeat('a', 1000);
        ScriptedServer s({Response(206, "Content-Range: bytes 10-1009/5000\r\n", data)});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        std::vector<char> buf(1000);
        std::string err;
        auto n = client.ReadRange(s.Url("/v1/read?path=%2Fdata.parquet"), "", 10, 1000, buf.data(),
                                  err, Recording(waits));
        Check("range 206: bytes", n, 1000);
        auto m = client.Metrics().Snapshot();
        Check("range 206: range_requests_total", m.range_requests, 1);
        Check("range 206: range_bytes_requested", m.range_bytes_requested, 1000);
        Check("range 206: range_bytes_received", m.range_bytes_received, 1000);
        Check("range 206: status 206", m.status[206], 1);
        Check("range 206: response bytes", m.bytes_received, 1000);
        Check("range 206: requests", m.requests, 1);
        Check("range 206: endpoint read", Ep(m, HttpEndpoint::kRead).requests, 1);
        Check("range 206: endpoint read attempts", Ep(m, HttpEndpoint::kRead).attempts, 1);
    }
    {
        // 503 then 206: the error body is not counted as range data.
        const std::string data = Repeat('b', 100);
        ScriptedServer s({Response(503, "", "busy"), Response(206, "", data)});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        std::vector<char> buf(100);
        std::string err;
        client.ReadRange(s.Url("/v1/read?path=a"), "", 0, 100, buf.data(), err, Recording(waits));
        auto m = client.Metrics().Snapshot();
        Check("range retried: range requests", m.range_requests, 1);
        Check("range retried: range bytes received", m.range_bytes_received, 100);
        Check("range retried: attempts", m.attempts, 2);
        Check("range retried: retries", m.retries, 1);
        Check("range retried: response bytes", m.bytes_received, 104);
    }
    {
        // A 200 to a ranged request at offset > 0 is refused, but the response
        // was still received and is counted.
        const std::string data = Repeat('c', 500);
        ScriptedServer s({Response(200, "", data)});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        std::vector<char> buf(100);
        std::string err;
        auto n = client.ReadRange(s.Url("/v1/read?path=a"), "", 50, 100, buf.data(), err,
                                  Recording(waits));
        Check("range 200: refused", n, -1);
        auto m = client.Metrics().Snapshot();
        Check("range 200: status 200", m.status[200], 1);
        Check("range 200: response bytes", m.bytes_received, 500);
        Check("range 200: range requests", m.range_requests, 1);
        Check("range 200: no range bytes returned", m.range_bytes_received, 0);
    }

    // ── Nothing secret reaches the metrics ───────────────────────────────────
    {
        const std::string token = "TOKEN0123456789secret";
        const std::string query_value = "QUERYVALUEsecret";
        ScriptedServer s({Response(200, "", "{}")});
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        HttpRequest r;
        r.url = s.Url("/v1/stat?path=" + query_value);
        r.SetBearerAuth(token);
        client.Execute(r, Recording(waits));
        std::vector<char> buf(10);
        std::string err;
        client.ReadRange(s.Url("/v1/read?path=" + query_value), token, 0, 10, buf.data(), err,
                         Recording(waits));
        auto m = client.Metrics().Snapshot();
        Check("redaction: endpoint stat", Ep(m, HttpEndpoint::kStat).requests, 1);
        const std::vector<std::string> forbidden = {
            token, query_value, "Bearer", "Authorization", "127.0.0.1", "http:", "?", "/", "path="};
        for (auto& kv : m.Flatten()) {
            for (auto& f : forbidden)
                CheckTrue("redaction: key contains " + f, kv.first.find(f) == std::string::npos,
                          kv.first);
            for (char ch : kv.first)
                CheckTrue("redaction: key charset",
                          (ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') || ch == '_',
                          kv.first);
        }
    }

    // ── Exact totals under concurrency ───────────────────────────────────────
    {
        HttpMetrics metrics;
        metrics.SetEnabled(true);
        const int kThreads = 8;
        const int kPerThread = 10000;
        std::vector<std::thread> threads;
        for (int t = 0; t < kThreads; ++t) {
            threads.emplace_back([&metrics] {
                HttpAttemptSample s;
                s.endpoint = HttpEndpoint::kRead;
                s.status = 206;
                s.bytes_received = 3;
                s.bytes_sent = 1;
                s.new_connections = 1;
                s.connect_us = 2;
                s.time_to_first_byte_us = 5;
                s.total_us = 100;
                for (int i = 0; i < kPerThread; ++i) {
                    metrics.RecordRequest(HttpEndpoint::kRead);
                    metrics.RecordAttempt(s);
                    metrics.RecordRetry(true, false, 1);
                }
            });
        }
        for (auto& th : threads)
            th.join();
        auto m = metrics.Snapshot();
        const long long n = (long long)kThreads * kPerThread;
        Check("threads: requests", m.requests, n);
        Check("threads: attempts", m.attempts, n);
        Check("threads: status 206", m.status[206], n);
        Check("threads: status total", m.status_total, n);
        Check("threads: bytes received", m.bytes_received, 3 * n);
        Check("threads: bytes sent", m.bytes_sent, n);
        Check("threads: new connections", m.new_connections, n);
        Check("threads: connect us", m.connect_us, 2 * n);
        Check("threads: ttfb us", m.time_to_first_byte_us, 5 * n);
        Check("threads: duration us", m.duration_us, 100 * n);
        Check("threads: retries", m.retries, n);
        Check("threads: backoff ms", m.backoff_wait_ms, n);
        Check("threads: endpoint attempts", Ep(m, HttpEndpoint::kRead).attempts, n);
        Check("threads: endpoint bucket",
              Ep(m, HttpEndpoint::kRead).duration_buckets[DurationBucket(100)], n);
    }

    // ── Collection off: nothing changes ──────────────────────────────────────
    {
        ScriptedServer s({Response(429, "Retry-After: 1\r\n", "slow"), Response(206, "", "abc")});
        CloudHttpClient client;
        CheckTrue("off by default", !client.Metrics().Enabled());
        std::vector<int> waits;
        Get(client, s.Url("/v1/stat?path=a"), Recording(waits));
        std::vector<char> buf(3);
        std::string err;
        client.ReadRange(s.Url("/v1/read?path=a"), "", 0, 3, buf.data(), err, Recording(waits));
        HttpAttemptSample sample;
        sample.status = 200;
        client.Metrics().RecordRequest(HttpEndpoint::kStat);
        client.Metrics().RecordAttempt(sample);
        client.Metrics().RecordRangeRequest(10);
        client.Metrics().RecordRangeReceived(10);
        client.Metrics().RecordRetry(false, true, 10);
        client.Metrics().RecordRetryAfterReceived();
        client.Metrics().RecordRetryStopped(duckdb::HttpRetryStop::kElapsed);
        auto m = client.Metrics().Snapshot();
        auto flat = m.Flatten();
        CheckTrue("off: aggregate keys still listed", flat.size() >= 20,
                  std::to_string(flat.size()));
        for (auto& kv : flat)
            Check("off: " + kv.first, kv.second, 0);
        long long statuses = 0;
        for (auto v : m.status)
            statuses += v;
        Check("off: no status", statuses, 0);
    }

    // ── Switch: a setting read at the start of every call (#68) ──────────────
    {
        ScriptedServer s({Response(200, "", "ok"), Response(200, "", "ok"), Response(206, "", "ab"),
                          Response(200, "", "ok")});
        CloudHttpClient client;
        bool on = true;
        client.SetMetricsSwitch([&on]() { return on; });
        std::vector<int> waits;
        Get(client, s.Url("/v1/stat?path=a"), Recording(waits));
        Check("switch on: counted", client.Metrics().Snapshot().requests, 1);
        CheckTrue("switch on: collector enabled", client.Metrics().Enabled());
        on = false;
        Get(client, s.Url("/v1/stat?path=a"), Recording(waits));
        std::vector<char> buf(2);
        std::string err;
        client.ReadRange(s.Url("/v1/read?path=a"), "", 0, 2, buf.data(), err, Recording(waits));
        Check("switch off: not counted", client.Metrics().Snapshot().requests, 1);
        Check("switch off: range not counted", client.Metrics().Snapshot().range_requests, 0);
        CheckTrue("switch off: collector disabled", !client.Metrics().Enabled());
        on = true;
        client.Metrics().Reset();
        Get(client, s.Url("/v1/stat?path=a"), Recording(waits));
        Check("switch on again after reset", client.Metrics().Snapshot().requests, 1);
    }

    // ── JSON export (#68): versioned, every value a number ───────────────────
    {
        HttpMetrics metrics;
        CheckTrue("json: version", std::string(duckdb::kMetricsSchemaVersion) == "1.0");
        const std::string empty = duckdb::MetricsSnapshotJson(metrics.Snapshot());
        CheckTrue("json: starts with the version",
                  empty.rfind("{\"schema_version\":\"1.0\",\"metrics\":{", 0) == 0, empty);
        CheckTrue("json: ends the object",
                  empty.size() > 2 && empty.substr(empty.size() - 2) == "}}", empty);
        for (auto& kv : metrics.Snapshot().Flatten())
            CheckTrue("json: zero " + kv.first,
                      empty.find("\"" + kv.first + "\":0") != std::string::npos, empty);

        metrics.SetEnabled(true);
        HttpAttemptSample sample;
        sample.endpoint = HttpEndpoint::kRead;
        sample.status = 206;
        sample.bytes_received = 1234;
        sample.total_us = 100;
        metrics.RecordRequest(HttpEndpoint::kRead);
        metrics.RecordAttempt(sample);
        const std::string json = duckdb::MetricsSnapshotJson(metrics.Snapshot());
        size_t keys = 0;
        for (auto& kv : metrics.Snapshot().Flatten()) {
            ++keys;
            const std::string pair = "\"" + kv.first + "\":" + std::to_string(kv.second);
            CheckTrue("json: has " + pair, json.find(pair) != std::string::npos, json);
        }
        CheckTrue("json: dynamic keys",
                  json.find("\"http_status_206_total\":1") != std::string::npos, json);
        CheckTrue("json: endpoint keys",
                  json.find("\"endpoint_read_requests_total\":1") != std::string::npos, json);
        size_t colons = 0;
        for (char c : json)
            colons += c == ':';
        Check("json: one pair per key, plus version and metrics", (long long)colons,
              (long long)keys + 2);
    }

    // ── Overhead of the collector (#68) ──────────────────────────────────────
    // What one instrumented call adds (a request and an attempt), with
    // collection on and off.  Printed, never asserted: timing is not a pass
    // criterion.
    {
        const int n = 2000000;
        HttpMetrics metrics;
        HttpAttemptSample sample;
        sample.endpoint = HttpEndpoint::kRead;
        sample.status = 206;
        sample.bytes_received = 4096;
        sample.total_us = 900;
        sample.connect_us = 50;
        sample.time_to_first_byte_us = 300;
        auto run = [&](bool on) {
            metrics.SetEnabled(on);
            metrics.Reset();
            auto start = std::chrono::steady_clock::now();
            for (int i = 0; i < n; ++i) {
                metrics.RecordRequest(sample.endpoint);
                metrics.RecordAttempt(sample);
            }
            auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                          std::chrono::steady_clock::now() - start)
                          .count();
            return (double)ns / n;
        };
        run(true); // warm-up
        const double off = run(false);
        Check("overhead: off counted nothing", metrics.Snapshot().requests, 0);
        const double on = run(true);
        Check("overhead: on counted every call", metrics.Snapshot().requests, n);
        std::printf("collector overhead per instrumented call (request + attempt), %d calls: "
                    "off %.1f ns, on %.1f ns\n",
                    n, off, on);
    }

    // ── File system operations (BENCH-001C, #69) ─────────────────────────────
    {
        HttpMetrics metrics;
        // Every fs_ key is there from the start, at 0.
        auto z = metrics.Snapshot();
        for (const char* key :
             {"fs_open_total", "fs_open_duration_us_total", "fs_read_total", "fs_read_bytes",
              "fs_write_total", "fs_file_exists_total", "fs_directory_exists_total",
              "fs_list_files_total", "fs_glob_total", "fs_move_file_total", "fs_remove_file_total",
              "fs_remove_directory_total", "fs_create_directory_total", "fs_upload_finish_total",
              "fs_upload_abort_total", "fs_upload_chunks_total",
              "fs_upload_abort_duration_us_total"})
            Check(std::string("fs: ") + key + " present at 0", Value(z, key), 0);

        // Off: nothing is counted.
        metrics.RecordFsOp(FsOp::kOpen, 10);
        metrics.RecordFsReadBytes(100);
        metrics.RecordFsUploadChunk();
        Check("fs off: open", Value(metrics.Snapshot(), "fs_open_total"), 0);
        Check("fs off: read bytes", Value(metrics.Snapshot(), "fs_read_bytes"), 0);
        Check("fs off: chunks", Value(metrics.Snapshot(), "fs_upload_chunks_total"), 0);

        metrics.SetEnabled(true);
        metrics.RecordFsOp(FsOp::kOpen, 10);
        metrics.RecordFsOp(FsOp::kOpen, 5);
        metrics.RecordFsOp(FsOp::kRead, 7);
        metrics.RecordFsReadBytes(100);
        metrics.RecordFsReadBytes(23);
        metrics.RecordFsOp(FsOp::kUploadFinish, 3);
        metrics.RecordFsOp(FsOp::kUploadAbort, 4);
        metrics.RecordFsUploadChunk();
        metrics.RecordFsUploadChunk();
        metrics.RecordFsUploadChunk();
        auto m = metrics.Snapshot();
        Check("fs: open count", Value(m, "fs_open_total"), 2);
        Check("fs: open duration", Value(m, "fs_open_duration_us_total"), 15);
        Check("fs: read count", Value(m, "fs_read_total"), 1);
        Check("fs: read duration", Value(m, "fs_read_duration_us_total"), 7);
        Check("fs: read bytes", Value(m, "fs_read_bytes"), 123);
        Check("fs: finish", Value(m, "fs_upload_finish_total"), 1);
        Check("fs: abort", Value(m, "fs_upload_abort_total"), 1);
        Check("fs: chunks", Value(m, "fs_upload_chunks_total"), 3);
        Check("fs: glob untouched", Value(m, "fs_glob_total"), 0);
        // Bytes delivered to DuckDB are not HTTP bytes.
        Check("fs: response bytes untouched", Value(m, "response_bytes_received"), 0);
        // A negative duration (clock trouble) counts the call, adds no time.
        metrics.RecordFsOp(FsOp::kGlob, -1);
        Check("fs: glob counted", Value(metrics.Snapshot(), "fs_glob_total"), 1);
        Check("fs: glob no time", Value(metrics.Snapshot(), "fs_glob_duration_us_total"), 0);
        CheckTrue("fs: op name",
                  std::string(FsOpName(FsOp::kCreateDirectory)) == "create_directory");

        metrics.Reset();
        for (auto& kv : metrics.Snapshot().Flatten())
            if (kv.first.rfind("fs_", 0) == 0)
                Check("fs reset: " + kv.first, kv.second, 0);
    }

    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_metrics: all passed\n");
    return 0;
}
