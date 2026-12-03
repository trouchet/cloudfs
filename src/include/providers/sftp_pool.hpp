#pragma once
// The session pool of the SFTP backend, apart from libssh2 so that
// test/cpp/test_sftp_pool.cpp can test it with fake sessions.
//
// A libssh2 session must not be used by two threads at once, and DuckDB reads
// the row groups of a file, and the files of a list, from several threads
// (#94).  Each server therefore has a few sessions, and an operation borrows
// one for its whole duration.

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

// The sessions of each server ("user@host:port"), at most max_per_server of
// them open at once; a thread that finds them all borrowed waits for one.
//
// Sessions are bound to the credential they were opened with.  Another
// credential for the same server (a secret replaced or switched) starts a new
// generation: idle sessions of the old one are closed, and borrowed ones are
// closed when they are given back, so a session authenticated with one
// secret never serves another.
//
// Conn is closed by its destructor.  Sessions are always closed outside the
// pool's lock: closing waits for the server.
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
    // else a new one from `connect`, called without the lock held.  An empty
    // lease, with err set by `connect`, when the session cannot be opened.
    Lease Acquire(const std::string& server, const std::string& credential,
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
                if (!s.idle.empty()) {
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

    // Gives a borrowed session back.  A broken one is closed.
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

// Runs `op` on a session borrowed from `pool`.  `op` sets the session's
// `broken` when the session failed, so that it is closed instead of going back
// to the pool; `prepare` runs on the session before `op` (the backend applies
// the current timeout).
template <class Conn>
bool SFTPRunPooled(SFTPSessionPool<Conn>& pool, const std::string& server,
                   const std::string& credential,
                   const typename SFTPSessionPool<Conn>::Connector& connect,
                   const std::function<void(Conn&)>& prepare,
                   const std::function<bool(Conn&, std::string&)>& op, std::string& err) {
    auto lease = pool.Acquire(server, credential, connect, err);
    if (!lease)
        return false;
    Conn& c = *lease.conn;
    if (prepare)
        prepare(c);
    err.clear();
    const bool ok = op(c, err);
    pool.Release(lease, c.broken);
    return ok;
}

} // namespace duckdb
