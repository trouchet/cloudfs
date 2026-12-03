// Unit tests for providers/sftp_pool.hpp: the per-server session pool of the
// SFTP backend (#94) and when a failed operation runs again on a new session
// (#101), with fake sessions instead of libssh2.
//
// Standalone on purpose (no DuckDB, no libssh2, no test framework).
//
//   make -C test/cpp

#include "providers/sftp_pool.hpp"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <string>
#include <thread>
#include <vector>

using duckdb::SFTPRunPooled;
using duckdb::SFTPSessionPool;
using duckdb::SFTPShouldRetry;

static int g_failures = 0;

static void Check(const std::string& what, long long got, long long want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %lld\n  want: %lld\n", what.c_str(), got, want);
}

static void Check(const std::string& what, const std::string& got, const std::string& want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %s\n  want: %s\n", what.c_str(), got.c_str(),
                 want.c_str());
}

// A fake session: counts how many are alive and remembers which credential
// opened it.
static std::atomic<int> g_alive{0};
static std::atomic<int> g_opened{0};

struct FakeConn {
    int id;
    std::string credential;
    bool broken = false;
    bool timed_out = false;
    bool committed = false;
    // Set by a test to make the next operation on this session break.
    bool dead = false;

    FakeConn(int id_, std::string cred) : id(id_), credential(std::move(cred)) { g_alive++; }
    ~FakeConn() { g_alive--; }
};

using Pool = SFTPSessionPool<FakeConn>;

static Pool::Connector Opener(const std::string& credential) {
    return [credential](std::string&) {
        return std::unique_ptr<FakeConn>(new FakeConn(++g_opened, credential));
    };
}

static Pool::Connector Refuser(const std::string& message, std::atomic<int>* calls = nullptr) {
    return [message, calls](std::string& err) {
        if (calls)
            (*calls)++;
        err = message;
        return std::unique_ptr<FakeConn>();
    };
}

static void TestShouldRetry() {
    Check("broken session: retried", SFTPShouldRetry(0, true, false, false), true);
    Check("server status (not broken): not retried", SFTPShouldRetry(0, false, false, false),
          false);
    Check("timeout: not retried", SFTPShouldRetry(0, true, true, false), false);
    Check("committed rename: not retried", SFTPShouldRetry(0, true, false, true), false);
    Check("second failure: no third attempt", SFTPShouldRetry(1, true, false, false), false);
}

static void TestReuse() {
    Pool pool(4);
    std::string err;
    auto a = pool.Acquire("s", "cred", false, Opener("cred"), err);
    Check("first lease is new", a.reused, false);
    const int id = a.conn->id;
    pool.Release(a, false);
    Check("released session is idle", (long long)pool.Idle("s"), 1);
    auto b = pool.Acquire("s", "cred", false, Opener("cred"), err);
    Check("idle session is reused", b.conn->id, id);
    Check("reused flag", b.reused, true);
    pool.Release(b, false);

    auto c = pool.Acquire("s", "cred", true, Opener("cred"), err);
    Check("fresh lease skips the idle one", c.conn->id != id, true);
    pool.Release(c, false);
    Check("both open", (long long)pool.Open("s"), 2);
}

static void TestConcurrentLeasesAreDistinct() {
    Pool pool(4);
    std::string err;
    std::vector<Pool::Lease> leases;
    for (int i = 0; i < 4; i++)
        leases.push_back(pool.Acquire("s", "cred", false, Opener("cred"), err));
    for (size_t i = 0; i < leases.size(); i++)
        for (size_t j = i + 1; j < leases.size(); j++)
            Check("two borrowers never share a session", leases[i].conn == leases[j].conn, false);
    Check("four open", (long long)pool.Open("s"), 4);
    for (auto& l : leases)
        pool.Release(l, false);
}

static void TestLimitWaits() {
    Pool pool(2);
    std::string err;
    auto a = pool.Acquire("s", "cred", false, Opener("cred"), err);
    auto b = pool.Acquire("s", "cred", false, Opener("cred"), err);
    std::atomic<bool> got{false};
    std::thread t([&] {
        std::string e;
        auto c = pool.Acquire("s", "cred", false, Opener("cred"), e);
        got = true;
        pool.Release(c, false);
    });
    std::this_thread::sleep_for(std::chrono::milliseconds(100));
    Check("third borrower waits at the limit", got.load(), false);
    pool.Release(a, false);
    t.join();
    Check("and gets the released session", got.load(), true);
    Check("never more than the limit open", (long long)pool.Open("s"), 2);
    pool.Release(b, false);

    // Servers are independent.
    auto x = pool.Acquire("other", "cred", false, Opener("cred"), err);
    Check("another server has its own sessions", (long long)pool.Open("other"), 1);
    pool.Release(x, false);
}

static void TestManyThreads() {
    // 16 threads, 4 sessions: no session is ever used by two threads at once.
    Pool pool(4);
    std::atomic<int> in_use[64] = {};
    std::atomic<int> overlaps{0};
    std::vector<std::thread> threads;
    for (int t = 0; t < 16; t++) {
        threads.emplace_back([&] {
            for (int i = 0; i < 200; i++) {
                std::string err;
                auto lease = pool.Acquire("s", "cred", false, Opener("cred"), err);
                const int slot = lease.conn->id % 64;
                if (in_use[slot]++ != 0)
                    overlaps++;
                std::this_thread::yield();
                in_use[slot]--;
                pool.Release(lease, false);
            }
        });
    }
    for (auto& t : threads)
        t.join();
    Check("no session borrowed twice at once", overlaps.load(), 0);
    Check("at most the limit open", (long long)pool.Open("s") <= 4, true);
}

static void TestBrokenClosesIdleSiblings() {
    Pool pool(4);
    std::string err;
    auto a = pool.Acquire("s", "cred", false, Opener("cred"), err);
    auto b = pool.Acquire("s", "cred", false, Opener("cred"), err);
    auto c = pool.Acquire("s", "cred", false, Opener("cred"), err);
    pool.Release(b, false);
    pool.Release(c, false);
    const int alive = g_alive;
    pool.Release(a, true);
    Check("broken session and its idle siblings are closed", g_alive.load(), alive - 3);
    Check("nothing open", (long long)pool.Open("s"), 0);
    Check("nothing idle", (long long)pool.Idle("s"), 0);
}

static void TestConnectFailureFreesTheSlot() {
    Pool pool(1);
    std::string err;
    auto a = pool.Acquire("s", "cred", false, Refuser("TCP connect failed"), err);
    Check("empty lease", (bool)a, false);
    Check("error from the connector", err, "TCP connect failed");
    Check("slot given back", (long long)pool.Open("s"), 0);
    auto b = pool.Acquire("s", "cred", false, Opener("cred"), err);
    Check("the next one can connect", (bool)b, true);
    pool.Release(b, false);
}

static void TestCredentialGeneration() {
    Pool pool(2);
    std::string err;
    auto a = pool.Acquire("s", "old", false, Opener("old"), err);
    auto b = pool.Acquire("s", "old", false, Opener("old"), err);
    pool.Release(b, false); // idle, opened with "old"
    const int alive = g_alive;

    // A replaced secret: the idle "old" session is closed, not reused.
    auto c = pool.Acquire("s", "new", false, Opener("new"), err);
    Check("new credential gets a new session", c.conn->credential, "new");
    Check("idle session of the old credential closed", g_alive.load(), alive);

    // The "old" session borrowed during the change is closed on release.
    pool.Release(a, false);
    Check("borrowed old session closed when given back", g_alive.load(), alive - 1);
    Check("its slot is free again", (long long)pool.Open("s"), 1);
    pool.Release(c, false);
    auto d = pool.Acquire("s", "new", false, Opener("new"), err);
    Check("new-credential session reused", d.conn->credential, "new");
    Check("and it is the same one", d.reused, true);
    pool.Release(d, false);

    // The limit holds across a change: no slot leaks.
    std::vector<Pool::Lease> leases;
    for (int i = 0; i < 2; i++)
        leases.push_back(pool.Acquire("s", "third", false, Opener("third"), err));
    Check("limit still 2 after changes", (long long)pool.Open("s"), 2);
    for (auto& l : leases)
        pool.Release(l, false);
}

// ─── SFTPRunPooled ───────────────────────────────────────────────────────────

// An operation like a stat: fails with a broken session when the session is
// dead, and with a status (not broken) when the file is missing.
static bool FakeStat(FakeConn& c, std::string& err, bool missing) {
    if (c.dead) {
        c.broken = true;
        err = "connection lost";
        return false;
    }
    if (missing) {
        err = "no such file";
        return false;
    }
    return true;
}

static void TestRunRetriesOnceOnAStaleSession() {
    Pool pool(4);
    std::string err;
    // An idle session that the server dropped while it was idle.
    auto a = pool.Acquire("s", "cred", false, Opener("cred"), err);
    a.conn->dead = true;
    pool.Release(a, false);

    int runs = 0;
    bool ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Opener("cred"), nullptr,
        [&](FakeConn& c, std::string& e) {
            runs++;
            return FakeStat(c, e, false);
        },
        err);
    Check("succeeds on a new session", ok, true);
    Check("two runs", runs, 2);
    Check("dead session gone, new one idle", (long long)pool.Idle("s"), 1);
    Check("one open", (long long)pool.Open("s"), 1);
}

static void TestRunDoesNotRetryAStatus() {
    Pool pool(4);
    std::string err;
    int runs = 0;
    bool ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Opener("cred"), nullptr,
        [&](FakeConn& c, std::string& e) {
            runs++;
            return FakeStat(c, e, true);
        },
        err);
    Check("missing file fails", ok, false);
    Check("not retried", runs, 1);
    Check("error kept", err, "no such file");
    Check("session kept for reuse", (long long)pool.Idle("s"), 1);
}

static void TestRunServerDown() {
    // The session breaks, and the server cannot be reached again: one error
    // that says both, after a single reconnection attempt.
    Pool pool(4);
    std::string err;
    auto a = pool.Acquire("s", "cred", false, Opener("cred"), err);
    a.conn->dead = true;
    pool.Release(a, false);

    std::atomic<int> connects{0};
    int runs = 0;
    bool ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Refuser("TCP connect failed to h:22", &connects), nullptr,
        [&](FakeConn& c, std::string& e) {
            runs++;
            return FakeStat(c, e, false);
        },
        err);
    Check("fails", ok, false);
    Check("op ran once", runs, 1);
    Check("one reconnection attempt", connects.load(), 1);
    Check("error says both", err,
          "connection lost; reconnecting failed: TCP connect failed to h:22");

    // With nothing idle, a down server costs one connection attempt and no run.
    connects = 0;
    runs = 0;
    ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Refuser("TCP connect failed to h:22", &connects), nullptr,
        [&](FakeConn& c, std::string& e) {
            runs++;
            return FakeStat(c, e, false);
        },
        err);
    Check("fails again", ok, false);
    Check("one attempt only", connects.load(), 1);
    Check("op never ran", runs, 0);
    Check("plain connect error", err, "TCP connect failed to h:22");
    Check("no slot leaked", (long long)pool.Open("s"), 0);
}

static void TestRunNoRetryAfterTimeoutOrCommit() {
    for (int which = 0; which < 2; which++) {
        Pool pool(4);
        std::string err;
        int runs = 0;
        bool ok = SFTPRunPooled<FakeConn>(
            pool, "s", "cred", Opener("cred"), nullptr,
            [&](FakeConn& c, std::string& e) {
                runs++;
                if (which == 0) {
                    c.timed_out = true;
                } else {
                    c.committed = true; // e.g. the rename request was sent
                }
                c.broken = true;
                e = "lost";
                return false;
            },
            err);
        const std::string name = which == 0 ? "timeout" : "committed";
        Check(name + ": fails", ok, false);
        Check(name + ": not retried", runs, 1);
        Check(name + ": broken session closed", (long long)pool.Open("s"), 0);
    }
}

static void TestRunRetryFailsToo() {
    // Breaks on the new session as well: the second error is reported, and
    // there is no third attempt.
    Pool pool(4);
    std::string err;
    int runs = 0;
    bool ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Opener("cred"), nullptr,
        [&](FakeConn& c, std::string& e) {
            runs++;
            c.broken = true;
            e = "lost " + std::to_string(runs);
            return false;
        },
        err);
    Check("fails", ok, false);
    Check("two runs, no more", runs, 2);
    Check("last error", err, "lost 2");
}

static void TestRunResetsFlagsAndPrepares() {
    Pool pool(4);
    std::string err;
    int prepared = 0;
    for (int i = 0; i < 2; i++) {
        SFTPRunPooled<FakeConn>(
            pool, "s", "cred", Opener("cred"), [&](FakeConn&) { prepared++; },
            [&](FakeConn& c, std::string&) {
                Check("committed starts false", c.committed, false);
                c.committed = true; // a successful rename
                return true;
            },
            err);
    }
    Check("prepare on every borrow", prepared, 2);
}

int main() {
    TestShouldRetry();
    TestReuse();
    TestConcurrentLeasesAreDistinct();
    TestLimitWaits();
    TestManyThreads();
    TestBrokenClosesIdleSiblings();
    TestConnectFailureFreesTheSlot();
    TestCredentialGeneration();
    TestRunRetriesOnceOnAStaleSession();
    TestRunDoesNotRetryAStatus();
    TestRunServerDown();
    TestRunNoRetryAfterTimeoutOrCommit();
    TestRunRetryFailsToo();
    TestRunResetsFlagsAndPrepares();
    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_sftp_pool: all passed\n");
    return 0;
}
