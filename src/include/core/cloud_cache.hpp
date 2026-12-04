#pragma once
#include "cloud_item.hpp"
#include "cloud_metrics.hpp"

#include <chrono>
#include <functional>
#include <mutex>
#include <string>
#include <unordered_map>

namespace duckdb {

// ─────────────────────────────────────────────────────────────────────────────
// CloudCache
// Provider-agnostic LRU-TTL cache shared by all backends.
//
// Keys are namespaced by scheme so multiple providers can coexist, and by the
// identity of the secret that produced the entry (see
// CloudSecretRegistry::ResolveIdentity), so two secrets that reach the same
// URL never share an answer: "odfs://me" is a different drive for each
// account, and a secret replaced with other credentials starts afresh.
// Entries of a secret that no longer exists are never looked up again and age
// out with their TTL.
//
// Metadata only: item metadata, download URLs and root IDs.  No file content
// is ever cached here.
// ─────────────────────────────────────────────────────────────────────────────
class CloudCache {
  public:
    // Tunable TTLs (seconds)
    static constexpr int kItemTtl = 900;         // 15 min: path → CloudItem
    static constexpr int kDownloadUrlTtl = 3000; // 50 min: pre-auth URL
    static constexpr int kRootTtl = 86400;       // 24 h:  root → internal ID
    // Listings feed the item cache (#203), so it holds a few pages of the
    // VFS agent's listing (1000 entries each).
    static constexpr size_t kMaxItems = 4096;

    using Clock = std::chrono::system_clock;

    // Where hits, misses, expirations, evictions and invalidations are counted
    // (#70): `source` is called once per cache call, outside the cache's lock,
    // and returns nullptr when they are not to be counted.  Unset, nothing is.
    // Set before the cache is shared between threads.
    void SetMetrics(std::function<HttpMetrics*()> source) { metrics_ = std::move(source); }
    // The clock the TTLs run on; tests inject one.  Unset, the system clock.
    // Set before the cache is shared between threads.
    void SetClock(std::function<Clock::time_point()> now) { now_ = std::move(now); }

    // ── Item (path → CloudItem) ───────────────────────────────────────────────
    bool GetItem(const std::string& scheme, const std::string& identity,
                 const std::string& full_path, CloudItem& out);
    void PutItem(const std::string& scheme, const std::string& identity,
                 const std::string& full_path, const CloudItem& item);
    // A write changes the server for every secret, so these drop the path
    // under every identity.
    void InvalidateItem(const std::string& scheme, const std::string& full_path);
    void InvalidatePrefix(const std::string& scheme, const std::string& prefix);

    // ── Pre-authenticated download URL ────────────────────────────────────────
    bool GetDownloadUrl(const std::string& scheme, const std::string& identity,
                        const std::string& item_id, std::string& out);
    void PutDownloadUrl(const std::string& scheme, const std::string& identity,
                        const std::string& item_id, const std::string& url,
                        int ttl = kDownloadUrlTtl);

    // ── Root ID (bucket/site → drive_id / team_drive_id) ──────────────────────
    bool GetRootId(const std::string& scheme, const std::string& identity,
                   const std::string& root_key, std::string& out);
    void PutRootId(const std::string& scheme, const std::string& identity,
                   const std::string& root_key, const std::string& id);

    // ── Bulk operations ───────────────────────────────────────────────────────
    void ClearScheme(const std::string& scheme); // evict everything for one provider
    void ClearAll();

    // Stats for diagnostics
    struct Stats {
        size_t item_entries;
        size_t url_entries;
        size_t root_entries;
    };
    Stats GetStats() const;

  private:
    template <typename V> struct Entry {
        V value;
        Clock::time_point expires_at;
    };
    template <typename V> using Map = std::unordered_map<std::string, Entry<V>>;

    // "scheme:<length of identity>:<identity><sub>".  The length prefix lets
    // InvalidateItem/InvalidatePrefix find `sub` whatever the identity holds.
    static std::string MakeKey(const std::string& scheme, const std::string& identity,
                               const std::string& sub) {
        return scheme + ":" + std::to_string(identity.size()) + ":" + identity + sub;
    }

    HttpMetrics* Metrics() const { return metrics_ ? metrics_() : nullptr; }
    Clock::time_point Now() const { return now_ ? now_() : Clock::now(); }

    // The value under `key` if there and fresh; an expired entry is dropped.
    // Counts the hit, or the miss (and the expiration), as `kind`.
    template <typename V> bool Lookup(Map<V>& map, CacheKind kind, const std::string& key, V& out);
    // Store `value` under `key` for `ttl` seconds, first cutting the map to
    // `target` entries when it holds `limit` or more (limit 0: no limit).
    template <typename V>
    void Store(Map<V>& map, CacheKind kind, const std::string& key, V value, int ttl, size_t limit,
               size_t target);
    // An invalidation: `drop` runs under the lock.
    template <typename F> void Invalidate(CacheInvalidation what, F drop);

    // Each returns how many entries it removed.
    template <typename M> size_t EvictExpired(M& map);
    template <typename M> size_t EvictOldest(M& map, size_t target_size);

    Map<CloudItem> items_;
    Map<std::string> urls_;
    Map<std::string> roots_;
    mutable std::mutex mu_;
    std::function<HttpMetrics*()> metrics_;
    std::function<Clock::time_point()> now_;
};

} // namespace duckdb
