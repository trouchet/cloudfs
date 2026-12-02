// Unit tests for CloudHttpClient's retry policy: Retry-After, the total
// duration limit, and what the caller gets when retries run out (#87).
//
// A minimal HTTP server runs on a loopback port in a thread and answers each
// request with the next scripted response.  The policy's sleep is injected, so
// waits are recorded instead of slept.
//
//   make -C test/cpp

#include "core/cloud_http.hpp"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <ctime>
#include <string>
#include <thread>
#include <vector>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

using duckdb::CloudHttpClient;
using duckdb::CloudRetryPolicy;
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

// Answers request i with script[min(i, size-1)].
class ScriptedServer {
  public:
    explicit ScriptedServer(std::vector<std::string> script) : script_(std::move(script)) {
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
    ~ScriptedServer() {
        stop_ = true;
        shutdown(fd_, SHUT_RDWR);
        close(fd_);
        thread_.join();
    }
    std::string Url() const { return "http://127.0.0.1:" + std::to_string(port_) + "/x"; }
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
            size_t i = (size_t)requests_++;
            const std::string& resp = script_[i < script_.size() ? i : script_.size() - 1];
            send(c, resp.data(), resp.size(), 0);
            close(c);
        }
    }

    std::vector<std::string> script_;
    int fd_ = -1;
    int port_ = 0;
    std::atomic<int> requests_{0};
    std::atomic<bool> stop_{false};
    std::thread thread_;
};

static std::string Response(int status, const std::string& extra_headers, const std::string& body) {
    return "HTTP/1.1 " + std::to_string(status) +
           " X\r\nContent-Length: " + std::to_string(body.size()) + "\r\nConnection: close\r\n" +
           extra_headers + "\r\n" + body;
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
