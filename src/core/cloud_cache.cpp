#include "core/cloud_cache.hpp"

#include <algorithm>
#include <cstring>
#include <vector>

namespace duckdb {

namespace {
template <typename Map> void StripPrefix(Map& map, const std::string& pfx) {
    for (auto it = map.begin(); it != map.end();)
        if (it->first.substr(0, pfx.size()) == pfx)
            it = map.erase(it);
        else
            ++it;
}

// The part of a key after "scheme:<n>:<identity>", or nullptr when the key
// does not belong to `scheme_pfx` ("scheme:") or is malformed.
const char* SubOf(const std::string& key, const std::string& scheme_pfx) {
    if (key.compare(0, scheme_pfx.size(), scheme_pfx) != 0)
        return nullptr;
    size_t colon = key.find(':', scheme_pfx.size());
    if (colon == std::string::npos)
        return nullptr;
    size_t start = colon + 1 + std::strtoul(key.c_str() + scheme_pfx.size(), nullptr, 10);
    return start <= key.size() ? key.c_str() + start : nullptr;
}

// Erase every entry of `scheme_pfx` whose sub-key satisfies `match`.
template <typename Map, typename Pred>
void EraseSubs(Map& map, const std::string& scheme_pfx, Pred match) {
    for (auto it = map.begin(); it != map.end();) {
        const char* sub = SubOf(it->first, scheme_pfx);
        if (sub && match(sub))
            it = map.erase(it);
        else
            ++it;
    }
}
} // namespace

// ── Shared paths ──────────────────────────────────────────────────────────────
template <typename V>
bool CloudCache::Lookup(Map<V>& map, CacheKind kind, const std::string& key, V& out) {
    HttpMetrics* m = Metrics();
    bool hit = false, expired = false;
    {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = map.find(key);
        if (it != map.end()) {
            if (Now() > it->second.expires_at) {
                map.erase(it);
                expired = true;
            } else {
                out = it->second.value;
                hit = true;
            }
        }
    }
    if (m) {
        if (expired)
            m->RecordCache(kind, CacheEvent::kExpiration);
        m->RecordCache(kind, hit ? CacheEvent::kHit : CacheEvent::kMiss);
    }
    return hit;
}

template <typename V>
void CloudCache::Store(Map<V>& map, CacheKind kind, const std::string& key, V value, int ttl,
                       size_t limit, size_t target) {
    HttpMetrics* m = Metrics();
    size_t expired = 0, evicted = 0;
    {
        std::lock_guard<std::mutex> lk(mu_);
        if (limit && map.size() >= limit) {
            expired = EvictExpired(map);
            evicted = EvictOldest(map, target);
        }
        map[key] = {std::move(value), Now() + std::chrono::seconds(ttl)};
    }
    if (m) {
        m->RecordCache(kind, CacheEvent::kExpiration, (int64_t)expired);
        m->RecordCache(kind, CacheEvent::kEviction, (int64_t)evicted);
    }
}

template <typename F> void CloudCache::Invalidate(CacheInvalidation what, F drop) {
    HttpMetrics* m = Metrics();
    {
        std::lock_guard<std::mutex> lk(mu_);
        drop();
    }
    if (m)
        m->RecordCacheInvalidation(what);
}

// ── Item cache ────────────────────────────────────────────────────────────────
bool CloudCache::GetItem(const std::string& scheme, const std::string& identity,
                         const std::string& path, CloudItem& out) {
    return Lookup(items_, CacheKind::kMetadata, MakeKey(scheme, identity, path), out);
}

void CloudCache::PutItem(const std::string& scheme, const std::string& identity,
                         const std::string& path, const CloudItem& item) {
    Store(items_, CacheKind::kMetadata, MakeKey(scheme, identity, path), item, kItemTtl, kMaxItems,
          kMaxItems * 3 / 4);
}

void CloudCache::InvalidateItem(const std::string& scheme, const std::string& path) {
    Invalidate(CacheInvalidation::kItem, [&]() {
        EraseSubs(items_, scheme + ":", [&](const char* sub) { return path == sub; });
    });
}

void CloudCache::InvalidatePrefix(const std::string& scheme, const std::string& prefix) {
    Invalidate(CacheInvalidation::kPrefix, [&]() {
        EraseSubs(items_, scheme + ":", [&](const char* sub) {
            return std::strncmp(sub, prefix.c_str(), prefix.size()) == 0;
        });
    });
}

// ── Download URL cache ────────────────────────────────────────────────────────
bool CloudCache::GetDownloadUrl(const std::string& scheme, const std::string& identity,
                                const std::string& item_id, std::string& out) {
    return Lookup(urls_, CacheKind::kDownloadUrl, MakeKey(scheme, identity, item_id), out);
}

void CloudCache::PutDownloadUrl(const std::string& scheme, const std::string& identity,
                                const std::string& item_id, const std::string& url, int ttl) {
    Store(urls_, CacheKind::kDownloadUrl, MakeKey(scheme, identity, item_id), url, ttl,
          kMaxItems * 2, kMaxItems);
}

// ── Root ID cache ─────────────────────────────────────────────────────────────
bool CloudCache::GetRootId(const std::string& scheme, const std::string& identity,
                           const std::string& key, std::string& out) {
    return Lookup(roots_, CacheKind::kRoot, MakeKey(scheme, identity, key), out);
}

void CloudCache::PutRootId(const std::string& scheme, const std::string& identity,
                           const std::string& key, const std::string& id) {
    // Few roots: no limit.
    Store(roots_, CacheKind::kRoot, MakeKey(scheme, identity, key), id, kRootTtl, 0, 0);
}

// ── Bulk ops ──────────────────────────────────────────────────────────────────
void CloudCache::ClearScheme(const std::string& scheme) {
    Invalidate(CacheInvalidation::kScheme, [&]() {
        std::string pfx = scheme + ":";
        StripPrefix(items_, pfx);
        StripPrefix(urls_, pfx);
        StripPrefix(roots_, pfx);
    });
}

void CloudCache::ClearAll() {
    Invalidate(CacheInvalidation::kAll, [&]() {
        items_.clear();
        urls_.clear();
        roots_.clear();
    });
}

CloudCache::Stats CloudCache::GetStats() const {
    std::lock_guard<std::mutex> lk(mu_);
    return {items_.size(), urls_.size(), roots_.size()};
}

// ── Eviction helpers ──────────────────────────────────────────────────────────
template <typename M> size_t CloudCache::EvictExpired(M& map) {
    const auto now = Now();
    size_t removed = 0;
    for (auto it = map.begin(); it != map.end();)
        if (now > it->second.expires_at) {
            it = map.erase(it);
            ++removed;
        } else
            ++it;
    return removed;
}

template <typename M> size_t CloudCache::EvictOldest(M& map, size_t target) {
    if (map.size() <= target)
        return 0;
    // The entries that expire first go.  One selection of the expiry time
    // that splits them off, O(n), rather than a scan per entry removed.
    const size_t remove = map.size() - target;
    std::vector<Clock::time_point> expiry;
    expiry.reserve(map.size());
    for (auto& kv : map)
        expiry.push_back(kv.second.expires_at);
    std::nth_element(expiry.begin(), expiry.begin() + (remove - 1), expiry.end());
    const auto cutoff = expiry[remove - 1];
    // Every entry before the cutoff, then entries at it until enough are gone.
    size_t removed = 0;
    for (auto it = map.begin(); it != map.end();)
        if (it->second.expires_at < cutoff) {
            it = map.erase(it);
            ++removed;
        } else
            ++it;
    for (auto it = map.begin(); it != map.end() && removed < remove;)
        if (it->second.expires_at == cutoff) {
            it = map.erase(it);
            ++removed;
        } else
            ++it;
    return removed;
}

} // namespace duckdb
