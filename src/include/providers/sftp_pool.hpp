#pragma once
// The session pool of the SFTP backend and its retry rule, apart from libssh2
// so that test/cpp/test_sftp_pool.cpp can test them with fake sessions.
//
// A libssh2 session must not be used by two threads at once, and DuckDB reads
// the row groups of a file, and the files of a list, from several threads
// (#94).  Each server therefore has a few sessions, and an operation borrows
// one for its whole duration.
//
// A session can also die between two uses: the server restarted, or a NAT
// forgot the connection (#101).  An operation that finds its session broken
// runs once more on a newly opened one, when that is safe; see
// SFTPShouldRetry.

#include <condition_variable>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace duckdb {

// Whether an operation that failed is run once more, on a new session.
//   attempt:   0 for the first run.  There is never a third: a server that
//              keeps failing gets one error, not a loop.
//   broken:    the session itself failed (the connection was lost), as
//              opposed to the server answering with a status such as
//              "no such file", which a new session would only repeat.
//   timed_out: the server stopped answering for cloudfs_sftp_timeout.  That
//              is reported as it is: a retry would make the query wait twice
//              as long as the user allowed.
//   committed: the operation had already sent a request that must not be sent
//              twice (a rename): whether the first one took effect is unknown.
inline bool SFTPShouldRetry(int attempt, bool broken, bool timed_out, bool committed) {
    return attempt == 0 && broken && !timed_out && !committed;
}

// The sessions of each server ("user@host:port"), at most max_per_server of
// them open at once; a thread that finds them all borrowed waits for one.
//
// Sessions are bound to the credential they were opened with.  Another
// credential for the same server (a secret replaced or switched) starts a new
// generation: idle sessions of the old one are closed, and borrowed ones are
// closed when they are given back, so a session authenticated with one
// secret never serves another.
//
// Conn is closed by its destructor and has a `bool broken` member, which the
// pool sets on the sessions it closes because another one of the server broke.
// Sessions are always closed outside the pool's lock: closing waits for the
// server.
template <class Conn> class SFTPSessionPool {
  public:
    using Ptr = std::unique_ptr<Conn>;
    using Connector = std::function<Ptr(std::string& err)>;

    explicit SFTPSessionPool(size_t max_per_server) : max_(max_per_server ? max_per_server : 1) {}

    struct Lease {
        std::string server;
        Ptr conn;
        uint64_t generation = 0;
        bool reused = false; // an idle session, rather than a new one
        explicit operator bool() const { return conn != nullptr; }
    };

    // Borrows a session of `server` opened with `credential`: an idle one, or
    // else a new one from `connect`, called without the lock held.  `fresh`
    // skips the idle ones.  An empty lease, with err set by `connect`, when
    // the session cannot be opened.
    Lease Acquire(const std::string& server, const std::string& credential, bool fresh,
                  const Connector& connect, std::string& err) {
        Lease lease;
        lease.server = server;
        std::vector<Ptr> to_close;
        {
            std::unique_lock<std::mutex> lk(mu_);
            while (true) {
                auto& s = servers_[server];
                if (s.credential != credential) {
                    s.credential = credential;
                    s.generation++;
                    to_close = TakeIdle(s);
                    cv_.notify_all();
                }
                if (!fresh && !s.idle.empty()) {
                    lease.conn = std::move(s.idle.back());
                    s.idle.pop_back();
                    lease.generation = s.generation;
                    lease.reused = true;
                    break;
                }
                if (s.open < max_) {
                    s.open++; // taken now, so that waiting threads count it
                    lease.generation = s.generation;
                    break;
                }
                if (fresh && !s.idle.empty()) {
                    // Every slot is taken and some are idle: close one to
                    // make room instead of waiting for a borrowed one.
                    to_close.push_back(std::move(s.idle.back()));
                    s.idle.pop_back();
                    lease.generation = s.generation;
                    break;
                }
                cv_.wait(lk);
            }
        }
        to_close.clear();
        if (lease.conn)
            return lease;

        lease.conn = connect(err);
        if (!lease.conn) {
            std::lock_guard<std::mutex> lk(mu_);
            servers_[server].open--;
            cv_.notify_one();
        }
        return lease;
    }

    // Gives a borrowed session back.  A broken one is closed, and so are the
    // idle sessions of its server: whatever broke it (a restart, a network
    // that went away) has most likely broken them too, and finding that out
    // one by one would cost every later operation a failed attempt.
    void Release(Lease& lease, bool broken) {
        if (!lease.conn)
            return;
        std::vector<Ptr> to_close;
        {
            std::lock_guard<std::mutex> lk(mu_);
            auto& s = servers_[lease.server];
            if (broken || lease.generation != s.generation) {
                s.open--;
                to_close.push_back(std::move(lease.conn));
                if (broken) {
                    for (auto& idle : s.idle)
                        idle->broken = true;
                    auto idle = TakeIdle(s);
                    for (auto& c : idle)
                        to_close.push_back(std::move(c));
                }
            } else {
                s.idle.push_back(std::move(lease.conn));
            }
            cv_.notify_all();
        }
        lease.conn.reset();
    }

    // For tests and diagnostics.
    size_t Open(const std::string& server) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = servers_.find(server);
        return it == servers_.end() ? 0 : it->second.open;
    }
    size_t Idle(const std::string& server) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = servers_.find(server);
        return it == servers_.end() ? 0 : it->second.idle.size();
    }

  private:
    struct Server {
        std::string credential;
        uint64_t generation = 0;
        size_t open = 0; // idle + borrowed + being opened
        std::vector<Ptr> idle;
    };

    static std::vector<Ptr> TakeIdle(Server& s) {
        std::vector<Ptr> taken = std::move(s.idle);
        s.idle.clear();
        s.open -= taken.size();
        return taken;
    }

    const size_t max_;
    std::mutex mu_;
    std::condition_variable cv_;
    std::unordered_map<std::string, Server> servers_;
};

// Runs `op` on a session borrowed from `pool`, and once more on a new session
// when SFTPShouldRetry says so.  Conn has the members `broken`, `timed_out` and
// `committed`, which `op` sets (see SFTPShouldRetry); `prepare` runs on each
// borrowed session before `op` (the backend applies the current timeout).
template <class Conn>
bool SFTPRunPooled(SFTPSessionPool<Conn>& pool, const std::string& server,
                   const std::string& credential,
                   const typename SFTPSessionPool<Conn>::Connector& connect,
                   const std::function<void(Conn&)>& prepare,
                   const std::function<bool(Conn&, std::string&)>& op, std::string& err) {
    std::string lost;
    for (int attempt = 0;; attempt++) {
        auto lease = pool.Acquire(server, credential, attempt > 0, connect, err);
        if (!lease) {
            if (!lost.empty())
                err = lost + "; reconnecting failed: " + err;
            return false;
        }
        Conn& c = *lease.conn;
        c.timed_out = false;
        c.committed = false;
        if (prepare)
            prepare(c);
        err.clear();
        const bool ok = op(c, err);
        const bool retry = !ok && SFTPShouldRetry(attempt, c.broken, c.timed_out, c.committed);
        pool.Release(lease, c.broken);
        if (!retry)
            return ok;
        lost = err;
    }
}

} // namespace duckdb
