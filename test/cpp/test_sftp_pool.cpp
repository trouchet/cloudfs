// Unit tests for providers/sftp_pool.hpp: the per-server session pool of the
// SFTP backend (#94), with fake sessions instead of libssh2.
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

static void TestReuse() {
    Pool pool(4);
    std::string err;
    auto a = pool.Acquire("s", "cred", Opener("cred"), err);
    Check("first lease is new", a.reused, false);
    const int id = a.conn->id;
    pool.Release(a, false);
    Check("released session is idle", (long long)pool.Idle("s"), 1);
    auto b = pool.Acquire("s", "cred", Opener("cred"), err);
    Check("idle session is reused", b.conn->id, id);
    Check("reused flag", b.reused, true);
    pool.Release(b, false);
    Check("one open", (long long)pool.Open("s"), 1);
}

static void TestConcurrentLeasesAreDistinct() {
    Pool pool(4);
    std::string err;
    std::vector<Pool::Lease> leases;
    for (int i = 0; i < 4; i++)
        leases.push_back(pool.Acquire("s", "cred", Opener("cred"), err));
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
    auto a = pool.Acquire("s", "cred", Opener("cred"), err);
    auto b = pool.Acquire("s", "cred", Opener("cred"), err);
    std::atomic<bool> got{false};
    std::thread t([&] {
        std::string e;
        auto c = pool.Acquire("s", "cred", Opener("cred"), e);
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
    auto x = pool.Acquire("other", "cred", Opener("cred"), err);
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
                auto lease = pool.Acquire("s", "cred", Opener("cred"), err);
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

static void TestBrokenIsClosed() {
    Pool pool(4);
    std::string err;
    auto a = pool.Acquire("s", "cred", Opener("cred"), err);
    auto b = pool.Acquire("s", "cred", Opener("cred"), err);
    pool.Release(b, false);
    const int alive = g_alive;
    pool.Release(a, true);
    Check("broken session closed", g_alive.load(), alive - 1);
    Check("its slot is free", (long long)pool.Open("s"), 1);
    Check("the healthy one stays idle", (long long)pool.Idle("s"), 1);
}

static void TestConnectFailureFreesTheSlot() {
    Pool pool(1);
    std::string err;
    auto a = pool.Acquire("s", "cred", Refuser("TCP connect failed"), err);
    Check("empty lease", (bool)a, false);
    Check("error from the connector", err, "TCP connect failed");
    Check("slot given back", (long long)pool.Open("s"), 0);
    auto b = pool.Acquire("s", "cred", Opener("cred"), err);
    Check("the next one can connect", (bool)b, true);
    pool.Release(b, false);
}

static void TestCredentialGeneration() {
    Pool pool(2);
    std::string err;
    auto a = pool.Acquire("s", "old", Opener("old"), err);
    auto b = pool.Acquire("s", "old", Opener("old"), err);
    pool.Release(b, false); // idle, opened with "old"
    const int alive = g_alive;

    // A replaced secret: the idle "old" session is closed, not reused.
    auto c = pool.Acquire("s", "new", Opener("new"), err);
    Check("new credential gets a new session", c.conn->credential, "new");
    Check("idle session of the old credential closed", g_alive.load(), alive);

    // The "old" session borrowed during the change is closed on release.
    pool.Release(a, false);
    Check("borrowed old session closed when given back", g_alive.load(), alive - 1);
    Check("its slot is free again", (long long)pool.Open("s"), 1);
    pool.Release(c, false);
    auto d = pool.Acquire("s", "new", Opener("new"), err);
    Check("new-credential session reused", d.conn->credential, "new");
    Check("and it is the same one", d.reused, true);
    pool.Release(d, false);

    // The limit holds across a change: no slot leaks.
    std::vector<Pool::Lease> leases;
    for (int i = 0; i < 2; i++)
        leases.push_back(pool.Acquire("s", "third", Opener("third"), err));
    Check("limit still 2 after changes", (long long)pool.Open("s"), 2);
    for (auto& l : leases)
        pool.Release(l, false);
}

// ─── SFTPRunPooled ───────────────────────────────────────────────────────────

static void TestRun() {
    Pool pool(4);
    std::string err;
    int prepared = 0;
    bool ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Opener("cred"), [&](FakeConn&) { prepared++; },
        [&](FakeConn&, std::string&) { return true; }, err);
    Check("runs", ok, true);
    Check("prepared", prepared, 1);
    Check("session back in the pool", (long long)pool.Idle("s"), 1);

    ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Opener("cred"), nullptr,
        [&](FakeConn& c, std::string& e) {
            c.broken = true;
            e = "timed out";
            return false;
        },
        err);
    Check("fails", ok, false);
    Check("error", err, "timed out");
    Check("broken session closed", (long long)pool.Open("s"), 0);

    std::atomic<int> connects{0};
    ok = SFTPRunPooled<FakeConn>(
        pool, "s", "cred", Refuser("TCP connect failed to h:22", &connects), nullptr,
        [&](FakeConn&, std::string&) { return true; }, err);
    Check("cannot connect", ok, false);
    Check("connect error", err, "TCP connect failed to h:22");
    Check("one attempt", connects.load(), 1);
    Check("no slot leaked", (long long)pool.Open("s"), 0);
}

int main() {
    TestReuse();
    TestConcurrentLeasesAreDistinct();
    TestLimitWaits();
    TestManyThreads();
    TestBrokenIsClosed();
    TestConnectFailureFreesTheSlot();
    TestCredentialGeneration();
    TestRun();
    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_sftp_pool: all passed\n");
    return 0;
}
