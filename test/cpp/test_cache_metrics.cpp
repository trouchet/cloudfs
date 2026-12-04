// Unit tests for the CloudCache metrics (BENCH-002, #70): hits and misses per
// cache (item metadata, download URL, root ID), expirations, evictions and
// invalidations, with an injected clock so that nothing sleeps.  No network,
// no DuckDB.
//
//   make -C test/cpp

#include "core/cloud_cache.hpp"
#include "core/cloud_metrics.hpp"

#include <chrono>
#include <cstdio>
#include <string>

using duckdb::CloudCache;
using duckdb::CloudItem;
using duckdb::HttpMetrics;
using duckdb::HttpMetricsSnapshot;

static int g_failures = 0;

static void Check(const std::string& what, long long got, long long want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %lld\n  want: %lld\n", what.c_str(), got, want);
}

// -1 when `key` is not in the flattened snapshot.
static long long Value(const HttpMetricsSnapshot& s, const std::string& key) {
    for (auto& kv : s.Flatten())
        if (kv.first == key)
            return kv.second;
    return -1;
}

static long long Value(const HttpMetrics& m, const std::string& key) {
    return Value(m.Snapshot(), key);
}

// A cache that reports to `m` and reads the time from `now`.
struct Fixture {
    HttpMetrics m;
    CloudCache cache;
    std::chrono::system_clock::time_point now = std::chrono::system_clock::now();
    Fixture() {
        m.SetEnabled(true);
        cache.SetMetrics([this]() { return &m; });
        cache.SetClock([this]() { return now; });
    }
    void Advance(int seconds) { now += std::chrono::seconds(seconds); }
    void AdvanceMs(int ms) { now += std::chrono::milliseconds(ms); }
};

static CloudItem Item(const std::string& id) {
    CloudItem it;
    it.id = id;
    it.size = 1;
    return it;
}

int main() {
    // ── Every cache_ key is there from the start, at 0 ───────────────────────
    {
        HttpMetrics m;
        for (const char* key :
             {"cache_metadata_hits_total", "cache_metadata_misses_total",
              "cache_metadata_expirations_total", "cache_metadata_evictions_total",
              "cache_download_url_hits_total", "cache_download_url_misses_total",
              "cache_download_url_expirations_total", "cache_download_url_evictions_total",
              "cache_root_hits_total", "cache_root_misses_total", "cache_root_expirations_total",
              "cache_root_evictions_total", "cache_invalidate_item_total",
              "cache_invalidate_prefix_total", "cache_clear_scheme_total", "cache_clear_all_total"})
            Check(std::string("present at 0: ") + key, Value(m, key), 0);
    }

    // ── Hits and misses are counted per cache ────────────────────────────────
    {
        Fixture f;
        CloudItem item;
        std::string s;
        Check("item miss returns false", f.cache.GetItem("vfs", "id", "vfs://h/a", item), 0);
        f.cache.PutItem("vfs", "id", "vfs://h/a", Item("a"));
        Check("item hit returns true", f.cache.GetItem("vfs", "id", "vfs://h/a", item), 1);
        f.cache.GetItem("vfs", "id", "vfs://h/a", item);

        f.cache.GetDownloadUrl("vfs", "id", "a", s);
        f.cache.GetDownloadUrl("vfs", "id", "a", s);
        f.cache.PutDownloadUrl("vfs", "id", "a", "https://cdn/a");
        f.cache.GetDownloadUrl("vfs", "id", "a", s);

        f.cache.GetRootId("vfs", "id", "root", s);
        f.cache.GetRootId("vfs", "id", "root", s);
        f.cache.GetRootId("vfs", "id", "root", s);
        f.cache.PutRootId("vfs", "id", "root", "R");
        f.cache.GetRootId("vfs", "id", "root", s);

        Check("metadata hits", Value(f.m, "cache_metadata_hits_total"), 2);
        Check("metadata misses", Value(f.m, "cache_metadata_misses_total"), 1);
        Check("url hits", Value(f.m, "cache_download_url_hits_total"), 1);
        Check("url misses", Value(f.m, "cache_download_url_misses_total"), 2);
        Check("root hits", Value(f.m, "cache_root_hits_total"), 1);
        Check("root misses", Value(f.m, "cache_root_misses_total"), 3);
        Check("no expirations", Value(f.m, "cache_metadata_expirations_total"), 0);
    }

    // ── An expired entry is an expiration and a miss, never a hit ────────────
    {
        Fixture f;
        CloudItem item;
        std::string s;
        f.cache.PutItem("vfs", "id", "vfs://h/a", Item("a"));
        f.Advance(CloudCache::kItemTtl - 1);
        Check("item still fresh", f.cache.GetItem("vfs", "id", "vfs://h/a", item), 1);
        f.Advance(2);
        Check("item expired", f.cache.GetItem("vfs", "id", "vfs://h/a", item), 0);
        Check("expired: metadata hits", Value(f.m, "cache_metadata_hits_total"), 1);
        Check("expired: metadata misses", Value(f.m, "cache_metadata_misses_total"), 1);
        Check("expired: metadata expirations", Value(f.m, "cache_metadata_expirations_total"), 1);
        // Gone now: the next lookup is a plain miss.
        f.cache.GetItem("vfs", "id", "vfs://h/a", item);
        Check("after expiry: misses", Value(f.m, "cache_metadata_misses_total"), 2);
        Check("after expiry: expirations", Value(f.m, "cache_metadata_expirations_total"), 1);

        // A short TTL, as a backend may give a download URL.
        f.cache.PutDownloadUrl("vfs", "id", "a", "https://cdn/a", 1);
        f.Advance(2);
        Check("url expired", f.cache.GetDownloadUrl("vfs", "id", "a", s), 0);
        Check("url expirations", Value(f.m, "cache_download_url_expirations_total"), 1);
        Check("url misses", Value(f.m, "cache_download_url_misses_total"), 1);
        Check("url hits", Value(f.m, "cache_download_url_hits_total"), 0);

        f.cache.PutRootId("vfs", "id", "root", "R");
        f.Advance(CloudCache::kRootTtl + 1);
        Check("root expired", f.cache.GetRootId("vfs", "id", "root", s), 0);
        Check("root expirations", Value(f.m, "cache_root_expirations_total"), 1);
        Check("root misses", Value(f.m, "cache_root_misses_total"), 1);
        Check("root hits", Value(f.m, "cache_root_hits_total"), 0);
    }

    // ── More than kMaxItems items evicts the oldest ──────────────────────────
    {
        Fixture f;
        const size_t n = CloudCache::kMaxItems + 1;
        for (size_t i = 0; i < n; ++i) {
            f.cache.PutItem("vfs", "id", "vfs://h/" + std::to_string(i), Item(std::to_string(i)));
            // A distinct expiry for each, so "oldest" is well defined, and
            // all of them well inside kItemTtl.
            f.AdvanceMs(10);
        }
        // The (kMaxItems+1)-th put found the cache full and cut it to 3/4.
        const long long evicted =
            (long long)(CloudCache::kMaxItems - CloudCache::kMaxItems * 3 / 4);
        Check("evictions", Value(f.m, "cache_metadata_evictions_total"), evicted);
        Check("eviction is not expiration", Value(f.m, "cache_metadata_expirations_total"), 0);
        Check("entries left", (long long)f.cache.GetStats().item_entries,
              (long long)(n - (size_t)evicted));
        CloudItem item;
        Check("oldest is gone", f.cache.GetItem("vfs", "id", "vfs://h/0", item), 0);
        Check("newest is there",
              f.cache.GetItem("vfs", "id", "vfs://h/" + std::to_string(n - 1), item), 1);
    }

    // ── A full page of the agent's listing (1000 entries) fits (#203) ───────
    // Listings feed the cache, so a folder listed once must be answerable
    // from it entry by entry, without evicting its own first entries.
    {
        Fixture f;
        const size_t page = 1000;
        Check("kMaxItems holds several pages", CloudCache::kMaxItems >= 4 * page, 1);
        for (size_t i = 0; i < page; ++i)
            f.cache.PutItem("vfs", "id", "vfs://h/dir/" + std::to_string(i), Item("x"));
        Check("page: no eviction", Value(f.m, "cache_metadata_evictions_total"), 0);
        CloudItem item;
        Check("page: first entry still there", f.cache.GetItem("vfs", "id", "vfs://h/dir/0", item),
              1);
        Check("page: entries", (long long)f.cache.GetStats().item_entries, (long long)page);
    }

    // ── Entries already expired when the cache is full are expirations ───────
    {
        Fixture f;
        for (size_t i = 0; i < CloudCache::kMaxItems; ++i)
            f.cache.PutItem("vfs", "id", "vfs://h/" + std::to_string(i), Item("x"));
        f.Advance(CloudCache::kItemTtl + 1);
        f.cache.PutItem("vfs", "id", "vfs://h/new", Item("new"));
        Check("full of expired: expirations", Value(f.m, "cache_metadata_expirations_total"),
              (long long)CloudCache::kMaxItems);
        Check("full of expired: evictions", Value(f.m, "cache_metadata_evictions_total"), 0);
    }

    // ── Invalidations ────────────────────────────────────────────────────────
    {
        Fixture f;
        f.cache.InvalidateItem("vfs", "vfs://h/a");
        f.cache.InvalidatePrefix("vfs", "vfs://h/");
        f.cache.InvalidatePrefix("vfs", "vfs://h/b/");
        f.cache.ClearScheme("vfs");
        f.cache.ClearAll();
        Check("invalidate item", Value(f.m, "cache_invalidate_item_total"), 1);
        Check("invalidate prefix", Value(f.m, "cache_invalidate_prefix_total"), 2);
        Check("clear scheme", Value(f.m, "cache_clear_scheme_total"), 1);
        Check("clear all", Value(f.m, "cache_clear_all_total"), 1);
    }

    // ── Off: nothing is counted ──────────────────────────────────────────────
    {
        Fixture f;
        CloudItem item;
        f.m.SetEnabled(false);
        f.cache.GetItem("vfs", "id", "vfs://h/a", item);
        f.cache.ClearAll();
        Check("disabled: misses", Value(f.m, "cache_metadata_misses_total"), 0);
        Check("disabled: clear all", Value(f.m, "cache_clear_all_total"), 0);
        f.m.SetEnabled(true);
        f.cache.SetMetrics([]() -> HttpMetrics* { return nullptr; });
        f.cache.GetItem("vfs", "id", "vfs://h/a", item);
        Check("no collector: misses", Value(f.m, "cache_metadata_misses_total"), 0);
        // And a cache without a collector at all works as before.
        CloudCache plain;
        plain.PutItem("vfs", "id", "vfs://h/a", Item("a"));
        Check("plain cache hit", plain.GetItem("vfs", "id", "vfs://h/a", item), 1);
    }

    // ── Cold start: ClearAll() then Reset() is the same state every time ─────
    {
        Fixture f;
        auto run = [&f]() {
            CloudItem item;
            std::string s;
            if (!f.cache.GetRootId("vfs", "id", "root", s))
                f.cache.PutRootId("vfs", "id", "root", "R");
            if (!f.cache.GetItem("vfs", "id", "vfs://h/a", item))
                f.cache.PutItem("vfs", "id", "vfs://h/a", Item("a"));
            f.cache.GetItem("vfs", "id", "vfs://h/a", item);
        };
        run();
        run(); // warm: hits only
        Check("warm: root hits", Value(f.m, "cache_root_hits_total"), 1);
        f.cache.ClearAll();
        f.m.Reset();
        for (auto& kv : f.m.Snapshot().Flatten())
            if (kv.first.rfind("cache_", 0) == 0)
                Check("cold start: " + kv.first, kv.second, 0);
        run();
        const auto first = f.m.Snapshot().Flatten();
        f.cache.ClearAll();
        f.m.Reset();
        run();
        const auto second = f.m.Snapshot().Flatten();
        Check("cold runs: same keys", (long long)first.size(), (long long)second.size());
        for (size_t i = 0; i < first.size() && i < second.size(); ++i)
            if (first[i].first.rfind("cache_", 0) == 0)
                Check("cold runs equal: " + first[i].first, second[i].second, first[i].second);
        Check("cold: root misses", Value(f.m, "cache_root_misses_total"), 1);
        Check("cold: metadata misses", Value(f.m, "cache_metadata_misses_total"), 1);
        Check("cold: metadata hits", Value(f.m, "cache_metadata_hits_total"), 1);
    }

    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_cache_metrics: all passed\n");
    return 0;
}
