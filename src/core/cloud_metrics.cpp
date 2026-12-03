#include "core/cloud_metrics.hpp"

namespace duckdb {

// ─── Endpoint categories ──────────────────────────────────────────────────────
// Indexed by HttpEndpoint.  The VFS path after "/v1/", and the key name.
struct EndpointInfo {
    const char* path;
    const char* name;
};
static const EndpointInfo kEndpoints[kHttpEndpointCount] = {
    {"stat", "stat"},
    {"read", "read"},
    {"list", "list"},
    {"upload/start", "upload_start"},
    {"upload/chunk", "upload_chunk"},
    {"upload/finish", "upload_finish"},
    {"upload/abort", "upload_abort"},
    {"delete", "delete"},
    {"mkdir", "mkdir"},
    {"move", "move"},
    {"ping", "ping"},
    {nullptr, "other"},
};

const char* HttpEndpointName(HttpEndpoint e) {
    const auto i = static_cast<size_t>(e);
    return i < kHttpEndpointCount ? kEndpoints[i].name : "other";
}

HttpEndpoint ClassifyEndpoint(const std::string& url) {
    // The path: after "scheme://authority", up to the query or fragment.
    size_t start = url.find("://");
    start = start == std::string::npos ? 0 : start + 3;
    start = url.find('/', start);
    if (start == std::string::npos)
        return HttpEndpoint::kOther;
    size_t end = url.find_first_of("?#", start);
    if (end == std::string::npos)
        end = url.size();
    const std::string path = url.substr(start, end - start);
    const size_t v1 = path.rfind("/v1/");
    if (v1 == std::string::npos)
        return HttpEndpoint::kOther;
    const std::string op = path.substr(v1 + 4);
    for (size_t i = 0; i + 1 < kHttpEndpointCount; ++i)
        if (op == kEndpoints[i].path)
            return static_cast<HttpEndpoint>(i);
    return HttpEndpoint::kOther;
}

// ─── File system operations ───────────────────────────────────────────────────
static const char* const kFsOpNames[kFsOpCount] = {
    "open",
    "read",
    "write",
    "file_exists",
    "directory_exists",
    "list_files",
    "glob",
    "move_file",
    "remove_file",
    "remove_directory",
    "create_directory",
    "upload_finish",
    "upload_abort",
};

const char* FsOpName(FsOp op) {
    const auto i = static_cast<size_t>(op);
    return i < kFsOpCount ? kFsOpNames[i] : "other";
}

// ─── Cache ────────────────────────────────────────────────────────────────────
static const char* const kCacheKindNames[kCacheKindCount] = {"metadata", "download_url", "root"};
static const char* const kCacheEventNames[kCacheEventCount] = {"hits", "misses", "expirations",
                                                               "evictions"};
static const char* const kCacheInvalidationNames[kCacheInvalidationCount] = {
    "invalidate_item", "invalidate_prefix", "clear_scheme", "clear_all"};

// ─── Duration buckets ─────────────────────────────────────────────────────────
int64_t DurationBucketUpperUs(size_t b) {
    if (b + 1 >= kDurationBuckets)
        return -1;
    return kDurationFirstBucketUs << b;
}

size_t DurationBucket(int64_t us) {
    size_t b = 0;
    for (int64_t v = us < 0 ? 0 : us / kDurationFirstBucketUs; v > 0 && b + 1 < kDurationBuckets;
         v >>= 1)
        ++b;
    return b;
}

// ─── Snapshot ─────────────────────────────────────────────────────────────────
std::vector<std::pair<std::string, int64_t>> HttpMetricsSnapshot::Flatten() const {
    std::vector<std::pair<std::string, int64_t>> out;
    auto add = [&out](std::string key, int64_t v) { out.emplace_back(std::move(key), v); };

    // Always present.
    add("http_requests_total", requests);
    add("http_attempts_total", attempts);
    add("http_status_total", status_total);
    add("http_429_total", status_429);
    add("http_503_total", status_503);
    add("http_5xx_total", status_5xx);
    add("http_transport_errors_total", transport_errors);
    add("http_retries_total", retries);
    add("http_retries_after_status_total", retries_after_status);
    add("http_retries_after_transport_total", retries_after_transport);
    add("retry_after_received_total", retry_after_received);
    add("retry_after_wait_ms_total", retry_after_wait_ms);
    add("backoff_wait_ms_total", backoff_wait_ms);
    add("retry_stopped_wait_too_long_total", retry_stopped_wait_too_long);
    add("retry_stopped_elapsed_total", retry_stopped_elapsed);
    add("retry_stopped_not_idempotent_total", retry_stopped_not_idempotent);
    add("request_bytes_sent", bytes_sent);
    add("response_bytes_received", bytes_received);
    add("range_requests_total", range_requests);
    add("range_bytes_requested", range_bytes_requested);
    add("range_bytes_received", range_bytes_received);
    add("new_connections_total", new_connections);
    add("connection_time_us_total", connect_us);
    add("time_to_first_byte_us_total", time_to_first_byte_us);
    add("request_duration_us_total", duration_us);
    for (size_t i = 0; i < kFsOpCount; ++i) {
        const std::string prefix = std::string("fs_") + kFsOpNames[i] + "_";
        add(prefix + "total", fs_ops[i].calls);
        add(prefix + "duration_us_total", fs_ops[i].duration_us);
    }
    add("fs_read_bytes", fs_read_bytes);
    add("fs_upload_chunks_total", fs_upload_chunks);
    for (size_t k = 0; k < kCacheKindCount; ++k)
        for (size_t e = 0; e < kCacheEventCount; ++e)
            add(std::string("cache_") + kCacheKindNames[k] + "_" + kCacheEventNames[e] + "_total",
                cache[k][e]);
    for (size_t i = 0; i < kCacheInvalidationCount; ++i)
        add(std::string("cache_") + kCacheInvalidationNames[i] + "_total", cache_invalidations[i]);

    // Only when non-zero.
    for (size_t code = 0; code < kHttpStatusSlots; ++code)
        if (status[code])
            add("http_status_" + std::to_string(code) + "_total", status[code]);
    for (size_t code = 0; code < kCurlCodeSlots; ++code)
        if (transport_errors_by_code[code])
            add("http_transport_errors_curl_" + std::to_string(code) + "_total",
                transport_errors_by_code[code]);
    for (size_t i = 0; i < kHttpEndpointCount; ++i) {
        const Endpoint& e = endpoints[i];
        if (!e.requests && !e.attempts)
            continue;
        const std::string prefix = std::string("endpoint_") + kEndpoints[i].name + "_";
        add(prefix + "requests_total", e.requests);
        add(prefix + "attempts_total", e.attempts);
        add(prefix + "duration_us_sum", e.duration_us_sum);
        add(prefix + "duration_count", e.duration_count);
        for (size_t b = 0; b < kDurationBuckets; ++b) {
            if (!e.duration_buckets[b])
                continue;
            const int64_t upper = DurationBucketUpperUs(b);
            const std::string bound = upper < 0 ? "lt_inf" : "lt_" + std::to_string(upper);
            add(prefix + "duration_us_" + bound, e.duration_buckets[b]);
        }
    }
    return out;
}

std::string MetricsSnapshotJson(const HttpMetricsSnapshot& s) {
    // The keys are made of [a-z0-9_] only (see Flatten), so need no escaping.
    std::string out =
        std::string("{\"schema_version\":\"") + kMetricsSchemaVersion + "\",\"metrics\":{";
    bool first = true;
    for (auto& kv : s.Flatten()) {
        if (!first)
            out += ',';
        first = false;
        out += '"';
        out += kv.first;
        out += "\":";
        out += std::to_string(kv.second);
    }
    out += "}}";
    return out;
}

// ─── HttpMetrics ──────────────────────────────────────────────────────────────
static inline void Add(std::atomic<int64_t>& c, int64_t v) {
    c.fetch_add(v, std::memory_order_relaxed);
}
static inline int64_t Load(const std::atomic<int64_t>& c) {
    return c.load(std::memory_order_relaxed);
}
static inline void Zero(std::atomic<int64_t>& c) {
    c.store(0, std::memory_order_relaxed);
}

HttpMetrics::HttpMetrics() {
    Reset();
}

void HttpMetrics::Reset() {
    for (Counter* c : {&requests_,
                       &attempts_,
                       &status_total_,
                       &status_429_,
                       &status_503_,
                       &status_5xx_,
                       &transport_errors_,
                       &bytes_sent_,
                       &bytes_received_,
                       &new_connections_,
                       &connect_us_,
                       &time_to_first_byte_us_,
                       &duration_us_,
                       &range_requests_,
                       &range_bytes_requested_,
                       &range_bytes_received_,
                       &retries_,
                       &retries_after_status_,
                       &retries_after_transport_,
                       &retry_after_received_,
                       &retry_after_wait_ms_,
                       &backoff_wait_ms_,
                       &retry_stopped_wait_too_long_,
                       &retry_stopped_elapsed_,
                       &retry_stopped_not_idempotent_,
                       &fs_read_bytes_,
                       &fs_upload_chunks_})
        Zero(*c);
    for (auto& c : status_)
        Zero(c);
    for (auto& c : transport_errors_by_code_)
        Zero(c);
    for (auto& e : endpoints_) {
        Zero(e.requests);
        Zero(e.attempts);
        Zero(e.duration_us_sum);
        Zero(e.duration_count);
        for (auto& c : e.duration_buckets)
            Zero(c);
    }
    for (auto& op : fs_ops_) {
        Zero(op.calls);
        Zero(op.duration_us);
    }
    for (auto& kind : cache_)
        for (auto& c : kind)
            Zero(c);
    for (auto& c : cache_invalidations_)
        Zero(c);
}

HttpMetricsSnapshot HttpMetrics::Snapshot() const {
    HttpMetricsSnapshot s;
    s.requests = Load(requests_);
    s.attempts = Load(attempts_);
    s.status_total = Load(status_total_);
    s.status_429 = Load(status_429_);
    s.status_503 = Load(status_503_);
    s.status_5xx = Load(status_5xx_);
    for (size_t i = 0; i < kHttpStatusSlots; ++i)
        s.status[i] = Load(status_[i]);
    s.transport_errors = Load(transport_errors_);
    for (size_t i = 0; i < kCurlCodeSlots; ++i)
        s.transport_errors_by_code[i] = Load(transport_errors_by_code_[i]);
    s.bytes_sent = Load(bytes_sent_);
    s.bytes_received = Load(bytes_received_);
    s.new_connections = Load(new_connections_);
    s.connect_us = Load(connect_us_);
    s.time_to_first_byte_us = Load(time_to_first_byte_us_);
    s.duration_us = Load(duration_us_);
    s.range_requests = Load(range_requests_);
    s.range_bytes_requested = Load(range_bytes_requested_);
    s.range_bytes_received = Load(range_bytes_received_);
    s.retries = Load(retries_);
    s.retries_after_status = Load(retries_after_status_);
    s.retries_after_transport = Load(retries_after_transport_);
    s.retry_after_received = Load(retry_after_received_);
    s.retry_after_wait_ms = Load(retry_after_wait_ms_);
    s.backoff_wait_ms = Load(backoff_wait_ms_);
    s.retry_stopped_wait_too_long = Load(retry_stopped_wait_too_long_);
    s.retry_stopped_elapsed = Load(retry_stopped_elapsed_);
    s.retry_stopped_not_idempotent = Load(retry_stopped_not_idempotent_);
    for (size_t i = 0; i < kHttpEndpointCount; ++i) {
        const EndpointCounters& from = endpoints_[i];
        HttpMetricsSnapshot::Endpoint& to = s.endpoints[i];
        to.requests = Load(from.requests);
        to.attempts = Load(from.attempts);
        to.duration_us_sum = Load(from.duration_us_sum);
        to.duration_count = Load(from.duration_count);
        for (size_t b = 0; b < kDurationBuckets; ++b)
            to.duration_buckets[b] = Load(from.duration_buckets[b]);
    }
    for (size_t i = 0; i < kFsOpCount; ++i) {
        s.fs_ops[i].calls = Load(fs_ops_[i].calls);
        s.fs_ops[i].duration_us = Load(fs_ops_[i].duration_us);
    }
    s.fs_read_bytes = Load(fs_read_bytes_);
    s.fs_upload_chunks = Load(fs_upload_chunks_);
    for (size_t k = 0; k < kCacheKindCount; ++k)
        for (size_t e = 0; e < kCacheEventCount; ++e)
            s.cache[k][e] = Load(cache_[k][e]);
    for (size_t i = 0; i < kCacheInvalidationCount; ++i)
        s.cache_invalidations[i] = Load(cache_invalidations_[i]);
    return s;
}

void HttpMetrics::RecordRequest(HttpEndpoint e) {
    if (!Enabled())
        return;
    Add(requests_, 1);
    Add(endpoints_[static_cast<size_t>(e)].requests, 1);
}

void HttpMetrics::RecordAttempt(const HttpAttemptSample& s) {
    if (!Enabled())
        return;
    EndpointCounters& ep = endpoints_[static_cast<size_t>(s.endpoint)];
    Add(attempts_, 1);
    Add(ep.attempts, 1);
    if (s.curl_code != 0) {
        Add(transport_errors_, 1);
        const size_t slot = s.curl_code > 0 && (size_t)s.curl_code < kCurlCodeSlots
                                ? (size_t)s.curl_code
                                : kCurlCodeSlots - 1;
        Add(transport_errors_by_code_[slot], 1);
    }
    if (s.status > 0) {
        Add(status_total_, 1);
        if (s.status < (long)kHttpStatusSlots)
            Add(status_[(size_t)s.status], 1);
        if (s.status == 429)
            Add(status_429_, 1);
        if (s.status == 503)
            Add(status_503_, 1);
        if (s.status >= 500 && s.status < 600)
            Add(status_5xx_, 1);
    }
    Add(bytes_sent_, s.bytes_sent);
    Add(bytes_received_, s.bytes_received);
    Add(new_connections_, s.new_connections);
    if (s.connect_us > 0)
        Add(connect_us_, s.connect_us);
    if (s.time_to_first_byte_us > 0)
        Add(time_to_first_byte_us_, s.time_to_first_byte_us);
    if (s.total_us >= 0) {
        Add(duration_us_, s.total_us);
        Add(ep.duration_us_sum, s.total_us);
        Add(ep.duration_count, 1);
        Add(ep.duration_buckets[DurationBucket(s.total_us)], 1);
    }
}

void HttpMetrics::RecordRangeRequest(int64_t length) {
    if (!Enabled())
        return;
    Add(range_requests_, 1);
    Add(range_bytes_requested_, length);
}

void HttpMetrics::RecordRangeReceived(int64_t bytes) {
    if (!Enabled())
        return;
    Add(range_bytes_received_, bytes);
}

void HttpMetrics::RecordRetry(bool after_status, bool retry_after, int64_t wait_ms) {
    if (!Enabled())
        return;
    Add(retries_, 1);
    Add(after_status ? retries_after_status_ : retries_after_transport_, 1);
    Add(retry_after ? retry_after_wait_ms_ : backoff_wait_ms_, wait_ms);
}

void HttpMetrics::RecordRetryAfterReceived() {
    if (!Enabled())
        return;
    Add(retry_after_received_, 1);
}

void HttpMetrics::RecordRetryStopped(HttpRetryStop why) {
    if (!Enabled())
        return;
    switch (why) {
    case HttpRetryStop::kWaitTooLong:
        Add(retry_stopped_wait_too_long_, 1);
        break;
    case HttpRetryStop::kElapsed:
        Add(retry_stopped_elapsed_, 1);
        break;
    case HttpRetryStop::kNotIdempotent:
        Add(retry_stopped_not_idempotent_, 1);
        break;
    }
}

void HttpMetrics::RecordFsOp(FsOp op, int64_t duration_us) {
    const auto i = static_cast<size_t>(op);
    if (!Enabled() || i >= kFsOpCount)
        return;
    Add(fs_ops_[i].calls, 1);
    if (duration_us > 0)
        Add(fs_ops_[i].duration_us, duration_us);
}

void HttpMetrics::RecordFsReadBytes(int64_t bytes) {
    if (!Enabled())
        return;
    Add(fs_read_bytes_, bytes);
}

void HttpMetrics::RecordFsUploadChunk() {
    if (!Enabled())
        return;
    Add(fs_upload_chunks_, 1);
}

void HttpMetrics::RecordCache(CacheKind kind, CacheEvent event, int64_t n) {
    if (!Enabled() || n <= 0)
        return;
    Add(cache_[static_cast<size_t>(kind)][static_cast<size_t>(event)], n);
}

void HttpMetrics::RecordCacheInvalidation(CacheInvalidation what) {
    if (!Enabled())
        return;
    Add(cache_invalidations_[static_cast<size_t>(what)], 1);
}

} // namespace duckdb
