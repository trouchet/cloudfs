// Unit tests for CloudHttpClient's retry policy: Retry-After, the total
// duration limit, and what the caller gets when retries run out (#87); and its
// timeouts against a server that stops answering (#104); and which failures
// a request that is not idempotent may be retried after (#88).
//
// A minimal HTTP server runs on a loopback port in a thread and answers each
// request with the next scripted response.  The policy's sleep is injected, so
// waits are recorded instead of slept.  HoldingServer accepts connections and
// then sends a fixed prefix, a trickle, or nothing at all.
//
//   make -C test/cpp

#include "core/cloud_http.hpp"

#include "scripted_server.hpp"

#include <chrono>
#include <cstdio>
#include <ctime>
#include <mutex>
#include <string>
#include <vector>

using duckdb::CloudHttpClient;
using duckdb::CloudRetryPolicy;
using duckdb::HttpIdempotency;
using duckdb::HttpRequest;
using duckdb::HttpResponse;
using duckdb::ParseRetryAfterMs;

static int g_failures = 0;

static void Check(const char* what, long long got, long long want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %lld\n  want: %lld\n", what, got, want);
}

static void CheckTrue(const char* what, bool ok, const std::string& detail = "") {
    if (ok)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s %s\n", what, detail.c_str());
}

// Accepts every connection and never closes it.  Sends `prefix` once (e.g. the
// headers and the start of a body), then, when `trickle_ms` > 0, one more byte
// every `trickle_ms`; otherwise nothing.  An empty prefix and no trickle is a
// server that accepts and never answers.
class HoldingServer {
  public:
    HoldingServer(std::string prefix, int trickle_ms)
        : prefix_(std::move(prefix)), trickle_ms_(trickle_ms) {
        fd_ = socket(AF_INET, SOCK_STREAM, 0);
        int one = 1;
        setsockopt(fd_, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        bind(fd_, (sockaddr*)&addr, sizeof(addr));
        socklen_t len = sizeof(addr);
        getsockname(fd_, (sockaddr*)&addr, &len);
        port_ = ntohs(addr.sin_port);
        listen(fd_, 16);
        accept_thread_ = std::thread([this] { Accept(); });
        trickle_thread_ = std::thread([this] { Trickle(); });
    }
    ~HoldingServer() {
        stop_ = true;
        shutdown(fd_, SHUT_RDWR);
        close(fd_);
        accept_thread_.join();
        trickle_thread_.join();
        for (int c : conns_)
            close(c);
    }
    std::string Url() const { return "http://127.0.0.1:" + std::to_string(port_) + "/x"; }
    int Connections() const { return connections_; }

  private:
    void Accept() {
        while (!stop_) {
            int c = accept(fd_, nullptr, nullptr);
            if (c < 0)
                return;
            ++connections_;
            if (!prefix_.empty())
                send(c, prefix_.data(), prefix_.size(), MSG_NOSIGNAL);
            std::lock_guard<std::mutex> lk(mu_);
            conns_.push_back(c);
        }
    }
    void Trickle() {
        while (!stop_) {
            const int ms = trickle_ms_ > 0 ? trickle_ms_ : 50;
            std::this_thread::sleep_for(std::chrono::milliseconds(ms));
            if (trickle_ms_ <= 0)
                continue;
            std::lock_guard<std::mutex> lk(mu_);
            for (int c : conns_)
                send(c, "x", 1, MSG_NOSIGNAL);
        }
    }

    std::string prefix_;
    int trickle_ms_;
    int fd_ = -1;
    int port_ = 0;
    std::atomic<int> connections_{0};
    std::atomic<bool> stop_{false};
    std::mutex mu_;
    std::vector<int> conns_;
    std::thread accept_thread_;
    std::thread trickle_thread_;
};

// Reads each request, then resets the connection (SO_LINGER 0) without
// answering, for the first `resets` connections; answers the rest with
// `response`.  curl sees the reset after sending the whole request:
// CURLE_RECV_ERROR, the failure where the server may already have acted.
class ResettingServer {
  public:
    ResettingServer(int resets, std::string response)
        : resets_(resets), response_(std::move(response)) {
        fd_ = socket(AF_INET, SOCK_STREAM, 0);
        int one = 1;
        setsockopt(fd_, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        bind(fd_, (sockaddr*)&addr, sizeof(addr));
        socklen_t len = sizeof(addr);
        getsockname(fd_, (sockaddr*)&addr, &len);
        port_ = ntohs(addr.sin_port);
        listen(fd_, 16);
        thread_ = std::thread([this] { Serve(); });
    }
    ~ResettingServer() {
        stop_ = true;
        shutdown(fd_, SHUT_RDWR);
        close(fd_);
        thread_.join();
    }
    std::string Url(const std::string& path = "/x") const {
        return "http://127.0.0.1:" + std::to_string(port_) + path;
    }
    int Requests() const { return requests_; }

  private:
    void Serve() {
        while (!stop_) {
            int c = accept(fd_, nullptr, nullptr);
            if (c < 0)
                return;
            std::string req;
            char buf[4096];
            while (req.find("\r\n\r\n") == std::string::npos) {
                ssize_t n = recv(c, buf, sizeof(buf), 0);
                if (n <= 0)
                    break;
                req.append(buf, (size_t)n);
            }
            if (requests_++ < resets_) {
                linger l{1, 0};
                setsockopt(c, SOL_SOCKET, SO_LINGER, &l, sizeof(l));
            } else {
                send(c, response_.data(), response_.size(), 0);
            }
            close(c);
        }
    }

    int resets_;
    std::string response_;
    int fd_ = -1;
    int port_ = 0;
    std::atomic<int> requests_{0};
    std::atomic<bool> stop_{false};
    std::thread thread_;
};

static double SecondsSince(std::chrono::steady_clock::time_point t0) {
    return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
}

static bool Contains(const std::string& s, const std::string& part) {
    return s.find(part) != std::string::npos;
}

static CloudRetryPolicy Recording(std::vector<int>& waits) {
    CloudRetryPolicy p;
    p.sleep_for_ms = [&waits](int ms) { waits.push_back(ms); };
    return p;
}

static HttpResponse Get(const std::string& url, const CloudRetryPolicy& p) {
    CloudHttpClient client;
    HttpRequest r;
    r.url = url;
    return client.Execute(r, p);
}

int main() {
    // ── ParseRetryAfterMs ────────────────────────────────────────────────────
    // 2015-10-21 07:27:58 UTC
    const auto now = std::chrono::system_clock::from_time_t((time_t)1445412478);
    Check("seconds", ParseRetryAfterMs("5", now), 5000);
    Check("zero seconds", ParseRetryAfterMs("0", now), 0);
    Check("spaces around", ParseRetryAfterMs(" 3 ", now), 3000);
    Check("negative is invalid", ParseRetryAfterMs("-3", now), -1);
    Check("text is invalid", ParseRetryAfterMs("soon", now), -1);
    Check("empty is absent", ParseRetryAfterMs("", now), -1);
    Check("http-date", ParseRetryAfterMs("Wed, 21 Oct 2015 07:28:00 GMT", now), 2000);
    Check("http-date in the past", ParseRetryAfterMs("Wed, 21 Oct 2015 07:00:00 GMT", now), 0);
    Check("malformed date", ParseRetryAfterMs("Wed, 99 Foo 2015 07:28:00 GMT", now), -1);

    // ── Retry-After is honoured ──────────────────────────────────────────────
    {
        ScriptedServer s(
            {Response(429, "Retry-After: 2\r\n", "slow down"), Response(200, "", "ok")});
        std::vector<int> waits;
        auto r = Get(s.Url(), Recording(waits));
        Check("429 then 200: status", r.status, 200);
        Check("429 then 200: requests", s.Requests(), 2);
        Check("429 then 200: one wait", (long long)waits.size(), 1);
        CheckTrue("429 then 200: waited at least Retry-After", !waits.empty() && waits[0] >= 2000);
    }

    // ── Exhausted retries return the last response, not status 0 ─────────────
    {
        ScriptedServer s({Response(503, "", "busy")});
        std::vector<int> waits;
        auto r = Get(s.Url(), Recording(waits));
        Check("exhausted: status", r.status, 503);
        CheckTrue("exhausted: body kept", r.body == "busy", r.body);
        Check("exhausted: 1 + max_retries requests", s.Requests(),
              CloudRetryPolicy().max_retries + 1);
    }

    // ── 403 is not throttling ────────────────────────────────────────────────
    {
        ScriptedServer s({Response(403, "Retry-After: 1\r\n", "denied")});
        std::vector<int> waits;
        auto r = Get(s.Url(), Recording(waits));
        Check("403: status", r.status, 403);
        Check("403: one request", s.Requests(), 1);
    }

    // ── A Retry-After beyond the ceiling stops retrying, and says so ────────
    {
        ScriptedServer s({Response(429, "Retry-After: 120\r\n", "later"), Response(200, "", "ok")});
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_wait_ms = 30000;
        auto r = Get(s.Url(), p);
        Check("over ceiling: status", r.status, 429);
        Check("over ceiling: no retry", s.Requests(), 1);
        Check("over ceiling: no wait", (long long)waits.size(), 0);
        const std::string line = r.StatusLine();
        CheckTrue("over ceiling: message names Retry-After",
                  line.find("Retry-After") != std::string::npos, line);
    }

    // ── The total duration is bounded, not only the number of attempts ──────
    {
        ScriptedServer s({Response(503, "", "busy")});
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_retries = 20;
        p.initial_wait_ms = 1000;
        p.backoff_factor = 1.0;
        p.max_elapsed_ms = 3500;
        auto r = Get(s.Url(), p);
        Check("elapsed: status", r.status, 503);
        CheckTrue("elapsed: stopped before max_retries", s.Requests() < 21,
                  std::to_string(s.Requests()) + " requests");
        long long total = 0;
        for (int w : waits)
            total += w;
        CheckTrue("elapsed: waits within the limit", total <= 3500, std::to_string(total) + " ms");
        const std::string line = r.StatusLine();
        CheckTrue("elapsed: message says why", line.find("retries stopped") != std::string::npos,
                  line);
    }

    // ── Retry-After does not use up max_retries (#205) ──────────────────────
    // A 429 or 503 with Retry-After is the server saying when to come back:
    // those retries are bounded by max_retry_after_retries and max_elapsed_ms.
    {
        std::vector<std::string> script(6, Response(429, "Retry-After: 0\r\n", "slow down"));
        script.push_back(Response(200, "", "ok"));
        ScriptedServer s(script);
        std::vector<int> waits;
        auto r = Get(s.Url(), Recording(waits));
        Check("6 x 429 + Retry-After then 200: status", r.status, 200);
        Check("6 x 429 + Retry-After then 200: requests", s.Requests(), 7);
        Check("6 x 429 + Retry-After then 200: attempts reported", r.attempts, 7);
    }
    {
        std::vector<std::string> script(6, Response(429, "Retry-After: 0\r\n", "slow down"));
        script.push_back(Response(206, "Content-Range: bytes 0-3/4\r\n", "abcd"));
        ScriptedServer s(script);
        std::vector<int> waits;
        CloudHttpClient client;
        char buf[4];
        std::string err;
        Check("ReadRange 6 x 429 + Retry-After then 206: bytes",
              client.ReadRange(s.Url(), "", 0, 4, buf, err, Recording(waits)), 4);
        Check("ReadRange 6 x 429 + Retry-After then 206: requests", s.Requests(), 7);
        CheckTrue("ReadRange 6 x 429 + Retry-After then 206: no error", err.empty(), err);
    }
    {
        // Without Retry-After a 429 still counts against max_retries.
        ScriptedServer s({Response(429, "", "slow down")});
        std::vector<int> waits;
        CloudHttpClient client;
        char buf[4];
        std::string err;
        auto p = Recording(waits);
        Check("ReadRange 429 without Retry-After: error",
              client.ReadRange(s.Url(), "", 0, 4, buf, err, p), -1);
        Check("ReadRange 429 without Retry-After: 1 + max_retries requests", s.Requests(),
              p.max_retries + 1);
        CheckTrue("ReadRange 429 without Retry-After: message names the status",
                  Contains(err, "HTTP 429"), err);
        CheckTrue("ReadRange 429 without Retry-After: message counts attempts",
                  Contains(err, std::to_string(p.max_retries + 1) + " attempts"), err);
        CheckTrue("ReadRange 429 without Retry-After: message counts waiting",
                  Contains(err, "s of waiting"), err);
    }
    {
        // Retries on Retry-After and counted ones mix: 4 of each, then success.
        std::vector<std::string> script;
        for (int i = 0; i < 4; ++i) {
            script.push_back(Response(429, "Retry-After: 0\r\n", "slow down"));
            script.push_back(Response(500, "", "boom"));
        }
        script.push_back(Response(200, "", "ok"));
        ScriptedServer s(script);
        std::vector<int> waits;
        auto r = Get(s.Url(), Recording(waits));
        Check("4 x 429 + Retry-After, 4 x 500, then 200: status", r.status, 200);
        Check("4 x 429 + Retry-After, 4 x 500, then 200: requests", s.Requests(), 9);
    }
    {
        // Retry-After forever: stops after max_retry_after_retries, and says
        // how many attempts and how much waiting it took.
        ScriptedServer s({Response(429, "Retry-After: 0\r\n", "slow down")});
        std::vector<int> waits;
        auto p = Recording(waits);
        auto r = Get(s.Url(), p);
        Check("429 + Retry-After forever: status", r.status, 429);
        Check("429 + Retry-After forever: 1 + max_retry_after_retries requests", s.Requests(),
              p.max_retry_after_retries + 1);
        const std::string line = r.StatusLine();
        CheckTrue("429 + Retry-After forever: message counts attempts",
                  Contains(line, std::to_string(p.max_retry_after_retries + 1) + " attempts"),
                  line);
        CheckTrue("429 + Retry-After forever: message counts waiting",
                  Contains(line, "s of waiting"), line);
        CheckTrue("429 + Retry-After forever: message names Retry-After",
                  Contains(line, "Retry-After"), line);
    }
    {
        // max_elapsed_ms still bounds retries on Retry-After: 2 s each, 5.5 s
        // in all, and each attempt needs 1 s of it.
        ScriptedServer s({Response(503, "Retry-After: 2\r\n", "busy")});
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_elapsed_ms = 5500;
        auto r = Get(s.Url(), p);
        Check("Retry-After 2 s, 5.5 s limit: status", r.status, 503);
        Check("Retry-After 2 s, 5.5 s limit: requests", s.Requests(), 3);
        const std::string line = r.StatusLine();
        CheckTrue("Retry-After 2 s, 5.5 s limit: message says why",
                  Contains(line, "retries stopped"), line);
        CheckTrue("Retry-After 2 s, 5.5 s limit: message counts attempts",
                  Contains(line, "3 attempts"), line);
        CheckTrue("Retry-After 2 s, 5.5 s limit: message counts waiting",
                  Contains(line, "4.0 s of waiting"), line);
    }
    {
        // A Retry-After longer than what is left of max_elapsed_ms: no retry.
        ScriptedServer s({Response(429, "Retry-After: 10\r\n", "later"), Response(200, "", "ok")});
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_elapsed_ms = 5000;
        auto r = Get(s.Url(), p);
        Check("Retry-After beyond max_elapsed_ms: status", r.status, 429);
        Check("Retry-After beyond max_elapsed_ms: no retry", s.Requests(), 1);
        Check("Retry-After beyond max_elapsed_ms: no wait", (long long)waits.size(), 0);
    }
    {
        // The plain exhausted case also says what it spent.
        ScriptedServer s({Response(503, "", "busy")});
        std::vector<int> waits;
        auto p = Recording(waits);
        auto r = Get(s.Url(), p);
        const std::string line = r.StatusLine();
        CheckTrue("exhausted: message counts attempts",
                  Contains(line, std::to_string(p.max_retries + 1) + " attempts"), line);
        CheckTrue("exhausted: message counts waiting", Contains(line, "s of waiting"), line);
    }

    // ── A retry that could not finish is not started ────────────────────────
    {
        // Each attempt needs at least a second of the budget: after a wait of
        // 700 ms ± 20% jitter at most 940 ms would be left of 1500, so no
        // retry is made.  (600 ms could jitter down to 480 and leave 1020.)
        ScriptedServer s({Response(503, "", "busy")});
        std::vector<int> waits;
        auto p = Recording(waits);
        p.initial_wait_ms = 700;
        p.backoff_factor = 1.0;
        p.max_elapsed_ms = 1500;
        auto r = Get(s.Url(), p);
        Check("no hopeless retry: status", r.status, 503);
        Check("no hopeless retry: one request", s.Requests(), 1);
        CheckTrue("no hopeless retry: message says why",
                  Contains(r.StatusLine(), "retries stopped"), r.StatusLine());
    }

    // ── A server that accepts and never answers fails within the timeout ────
    {
        HoldingServer s("", 0);
        CloudHttpClient client;
        client.SetStallTimeout([] { return int64_t(1); });
        HttpRequest req;
        req.url = s.Url();
        const auto t0 = std::chrono::steady_clock::now();
        auto r = client.Execute(req);
        const double took = SecondsSince(t0);
        Check("silent: status", r.status, 0);
        CheckTrue("silent: fails within the 1 s timeout plus margin", took < 3.5,
                  std::to_string(took) + " s");
        Check("silent: not retried", s.Connections(), 1);
        CheckTrue("silent: message names the cause",
                  Contains(r.StatusLine(), "timed out: no data from the server for 1 s"),
                  r.StatusLine());
    }

    // ── Headers, then a body that stops mid-way ─────────────────────────────
    {
        HoldingServer s("HTTP/1.1 206 Partial Content\r\nContent-Length: 1000\r\n"
                        "Content-Range: bytes 0-999/1000\r\n\r\nabc",
                        0);
        CloudHttpClient client;
        client.SetStallTimeout([] { return int64_t(1); });
        char buf[1000];
        std::string err;
        const auto t0 = std::chrono::steady_clock::now();
        const int64_t n = client.ReadRange(s.Url(), "", 0, 1000, buf, err);
        const double took = SecondsSince(t0);
        Check("stalled body: error", n, -1);
        // curl averages the speed over a window of about 5 s, so the bytes
        // already received keep it above 1 byte/s for a few seconds.
        CheckTrue("stalled body: fails within the 1 s timeout plus margin", took < 8.0,
                  std::to_string(took) + " s");
        Check("stalled body: not retried", s.Connections(), 1);
        CheckTrue("stalled body: message names the cause",
                  Contains(err, "timed out: no data from the server for 1 s"), err);
    }

    // ── A trickle keeps the stall timer quiet; the call's budget still ends it
    {
        HoldingServer s("HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n", 200);
        CloudHttpClient client; // default stall timeout: 30 s
        CloudRetryPolicy p;
        p.max_elapsed_ms = 1500;
        HttpRequest req;
        req.url = s.Url();
        const auto t0 = std::chrono::steady_clock::now();
        auto r = client.Execute(req, p);
        const double took = SecondsSince(t0);
        Check("budget: a cut-off body is not a response", r.status, 0);
        CheckTrue("budget: attempt capped to max_elapsed_ms", took < 3.0,
                  std::to_string(took) + " s");
        Check("budget: not retried", s.Connections(), 1);
        CheckTrue("budget: message names the limit",
                  Contains(r.StatusLine(), "timed out: the request did not finish within"),
                  r.StatusLine());
    }

    // ── Idempotency (#88) ────────────────────────────────────────────────────
    // A request the caller declares not idempotent is retried only after a
    // failure that proves the server did not act on it.
    auto post = [](const std::string& url, HttpIdempotency idem) {
        HttpRequest r;
        r.method = "POST";
        r.url = url;
        r.body = "{}";
        r.idempotency = idem;
        return r;
    };
    {
        ResettingServer s(1, Response(200, "", "ok"));
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        auto r = client.Execute(post(s.Url(), HttpIdempotency::kNonIdempotent), Recording(waits));
        Check("POST + reset after sending: one attempt", s.Requests(), 1);
        Check("POST + reset after sending: no wait", (long long)waits.size(), 0);
        Check("POST + reset after sending: status", r.status, 0);
        Check("POST + reset after sending: attempts reported", r.attempts, 1);
        CheckTrue("POST + reset after sending: message says why",
                  Contains(r.StatusLine(), "not retried: POST is not idempotent"), r.StatusLine());
        CheckTrue("POST + reset after sending: message keeps the transport error",
                  Contains(r.StatusLine(), "receiving data"), r.StatusLine());
        auto m = client.Metrics().Snapshot();
        Check("POST + reset after sending: retry avoided counted", m.retry_stopped_not_idempotent,
              1);
        Check("POST + reset after sending: no retry counted", m.retries, 0);
        bool listed = false;
        for (auto& kv : m.Flatten())
            listed = listed || kv.first == "retry_stopped_not_idempotent_total";
        CheckTrue("retry_stopped_not_idempotent_total is always in the snapshot", listed);
    }
    {
        ResettingServer s(1, Response(200, "", "ok"));
        std::vector<int> waits;
        auto r = Get(s.Url(), Recording(waits));
        Check("GET + reset: retried", s.Requests(), 2);
        Check("GET + reset: status", r.status, 200);
        Check("GET + reset: attempts reported", r.attempts, 2);
    }
    {
        ResettingServer s(1, Response(202, "", ""));
        CloudHttpClient client;
        std::vector<int> waits;
        HttpRequest r;
        r.method = "PUT";
        r.url = s.Url("/v1/upload/chunk?session=a&offset=0");
        r.body = "abc";
        r.idempotency = HttpIdempotency::kIdempotent;
        auto resp = client.Execute(r, Recording(waits));
        Check("PUT declared idempotent + reset: retried", s.Requests(), 2);
        Check("PUT declared idempotent + reset: status", resp.status, 202);
    }
    {
        // Nothing listens: the request never reached a server.
        const std::string url = "http://127.0.0.1:" + std::to_string(RefusedPort()) + "/x";
        CloudHttpClient client;
        std::vector<int> waits;
        auto p = Recording(waits);
        auto r = client.Execute(post(url, HttpIdempotency::kNonIdempotent), p);
        Check("POST + connection refused: retried", (long long)waits.size(), p.max_retries);
        Check("POST + connection refused: attempts reported", r.attempts, p.max_retries + 1);
        CheckTrue("POST + connection refused: not stopped for idempotency",
                  !Contains(r.StatusLine(), "not idempotent"), r.StatusLine());
    }
    {
        // 429 and 503 are answers: the server says it did not do the work.
        ScriptedServer s({Response(503, "Retry-After: 1\r\n", "busy"),
                          Response(429, "Retry-After: 1\r\n", "slow down"),
                          Response(200, "", "ok")});
        CloudHttpClient client;
        std::vector<int> waits;
        auto r = client.Execute(post(s.Url(), HttpIdempotency::kNonIdempotent), Recording(waits));
        Check("POST + 503, 429: retried", s.Requests(), 3);
        Check("POST + 503, 429: status", r.status, 200);
    }
    {
        // A 500, 502 or 504 may come after the server acted.
        ScriptedServer s({Response(500, "", "boom"), Response(200, "", "ok")});
        CloudHttpClient client;
        std::vector<int> waits;
        auto r = client.Execute(post(s.Url(), HttpIdempotency::kNonIdempotent), Recording(waits));
        Check("POST + 500: not retried", s.Requests(), 1);
        Check("POST + 500: last response kept", r.status, 500);
        CheckTrue("POST + 500: body kept", r.body == "boom", r.body);
        CheckTrue("POST + 500: message says why", Contains(r.StatusLine(), "not idempotent"),
                  r.StatusLine());
    }
    {
        // Undeclared requests keep the old policy until their backend is
        // classified (the cloud providers).
        ResettingServer s(1, Response(200, "", "ok"));
        CloudHttpClient client;
        std::vector<int> waits;
        auto r = client.Execute(post(s.Url(), HttpIdempotency::kUnspecified), Recording(waits));
        Check("undeclared POST + reset: retried as before", s.Requests(), 2);
        Check("undeclared POST + reset: status", r.status, 200);
    }

    // ── A dropped connection is retried at once, once (#204) ────────────────
    // A reset says nothing about load: the first retry after one goes out
    // without waiting, on a new connection; a second failure in a row backs
    // off as before.
    {
        ResettingServer s(1, Response(200, "", "ok"));
        CloudHttpClient client;
        client.Metrics().SetEnabled(true);
        std::vector<int> waits;
        HttpRequest req;
        req.url = s.Url();
        auto r = client.Execute(req, Recording(waits));
        Check("reset once: retried", s.Requests(), 2);
        Check("reset once: status", r.status, 200);
        Check("reset once: no wait", (long long)waits.size(), 0);
        auto m = client.Metrics().Snapshot();
        Check("reset once: retry counted", m.retries_after_transport, 1);
        Check("reset once: no backoff counted", m.backoff_wait_ms, 0);
        Check("reset once: a new connection per attempt", m.new_connections, 2);
    }
    {
        ResettingServer s(3, Response(200, "", "ok"));
        std::vector<int> waits;
        auto p = Recording(waits);
        auto r = Get(s.Url(), p);
        Check("reset 3 times: status", r.status, 200);
        Check("reset 3 times: requests", s.Requests(), 4);
        Check("reset 3 times: two waits", (long long)waits.size(), 2);
        CheckTrue("reset 3 times: second failure backs off from initial_wait_ms",
                  waits.size() == 2 && waits[0] >= p.initial_wait_ms * 8 / 10 &&
                      waits[0] <= p.initial_wait_ms * 12 / 10,
                  waits.empty() ? "" : std::to_string(waits[0]) + " ms");
        CheckTrue("reset 3 times: and then exponentially",
                  waits.size() == 2 && waits[1] >= p.initial_wait_ms * 2 * 8 / 10 &&
                      waits[1] <= p.initial_wait_ms * 2 * 12 / 10,
                  waits.size() < 2 ? "" : std::to_string(waits[1]) + " ms");
    }
    {
        ResettingServer s(1, Response(206, "Content-Range: bytes 0-3/4\r\n", "abcd"));
        CloudHttpClient client;
        std::vector<int> waits;
        char buf[4];
        std::string err;
        Check("ReadRange reset once: bytes",
              client.ReadRange(s.Url(), "", 0, 4, buf, err, Recording(waits)), 4);
        Check("ReadRange reset once: retried", s.Requests(), 2);
        Check("ReadRange reset once: no wait", (long long)waits.size(), 0);
    }
    {
        ResettingServer s(2, Response(206, "Content-Range: bytes 0-3/4\r\n", "abcd"));
        CloudHttpClient client;
        std::vector<int> waits;
        char buf[4];
        std::string err;
        Check("ReadRange reset twice: bytes",
              client.ReadRange(s.Url(), "", 0, 4, buf, err, Recording(waits)), 4);
        Check("ReadRange reset twice: one wait", (long long)waits.size(), 1);
    }
    {
        // Only a dropped connection: a refused one keeps backing off from the
        // first retry (the server may be down), and so does a 503.
        const std::string url = "http://127.0.0.1:" + std::to_string(RefusedPort()) + "/x";
        std::vector<int> waits;
        auto p = Recording(waits);
        p.max_retries = 1;
        Get(url, p);
        Check("refused: waits before its retry", (long long)waits.size(), 1);
        ScriptedServer s({Response(503, "", "busy"), Response(200, "", "ok")});
        waits.clear();
        Get(s.Url(), p);
        Check("503: waits before its retry", (long long)waits.size(), 1);
    }
    {
        // The idempotency rules hold (#88): a POST whose connection dropped
        // after it was sent is still not retried, at once or later.
        ResettingServer s(1, Response(200, "", "ok"));
        CloudHttpClient client;
        std::vector<int> waits;
        auto r = client.Execute(post(s.Url(), HttpIdempotency::kNonIdempotent), Recording(waits));
        Check("POST + reset: still one attempt", s.Requests(), 1);
        CheckTrue("POST + reset: still says why", Contains(r.StatusLine(), "not idempotent"),
                  r.StatusLine());
    }

    // ── ReadRange checks that a 206 is the range it asked for (#58) ──────────
    {
        CloudHttpClient client;
        std::string err;
        char buf[16];
        ScriptedServer ok({Response(206, "Content-Range: bytes 4-7/20\r\n", "abcd")});
        Check("206 at the offset: bytes", client.ReadRange(ok.Url(), "", 4, 4, buf, err), 4);
        CheckTrue("206 at the offset: data", std::string(buf, 4) == "abcd");

        ScriptedServer partial({Response(206, "Content-Range: bytes 4-5/20\r\n", "ab")});
        Check("shorter 206: bytes it holds", client.ReadRange(partial.Url(), "", 4, 4, buf, err),
              2);

        ScriptedServer bare({Response(206, "", "abcd")});
        Check("206 without Content-Range", client.ReadRange(bare.Url(), "", 4, 4, buf, err), 4);

        ScriptedServer moved({Response(206, "Content-Range: bytes 0-3/20\r\n", "wxyz")});
        err.clear();
        Check("206 at another offset: error", client.ReadRange(moved.Url(), "", 4, 4, buf, err),
              -1);
        CheckTrue("206 at another offset: message names Content-Range",
                  err.find("Content-Range") != std::string::npos, err);

        ScriptedServer bad({Response(206, "Content-Range: bytes */20\r\n", "")});
        err.clear();
        Check("206 with an invalid Content-Range: error",
              client.ReadRange(bad.Url(), "", 4, 4, buf, err), -1);
    }

    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_retry: all passed\n");
    return 0;
}
