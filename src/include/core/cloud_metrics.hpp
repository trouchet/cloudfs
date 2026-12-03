#pragma once
// HTTP metrics for CloudHttpClient (BENCH-001A, #67), and the operations of
// CloudFileSystem that DuckDB asked for (BENCH-001C, #69), and the lookups of
// its metadata cache, CloudCache (BENCH-002, #70).
//
// Counts every logical request, every attempt and every response that goes
// through CloudHttpClient::Execute() and ReadRange(), plus the retry waits
// between attempts.  Collection is off by default; while off, the cost of an
// instrumented call is one relaxed atomic load.
//
// Thread safety: every counter is a fixed-size relaxed atomic, so recording
// from many threads needs no lock.  Snapshot() reads the counters one by one:
// taken while requests are in flight it is not a single point in time, but
// every value in it is exact.  Reset() is meant for when the client is idle
// (between benchmark samples); an attempt that is being recorded during a
// Reset() may leave part of its counts behind.
//
// Privacy: no URL, path, query string, header or token is ever stored.  The
// endpoint is reduced to a category from a fixed list (ClassifyEndpoint), and
// every other dimension is a number (HTTP status, CURLcode).
//
// No dependency on DuckDB or curl, so it can be tested on its own.

#include <array>
#include <atomic>
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

namespace duckdb {

// What an HTTP request was for.  The VFS agent's endpoints (/v1/<op>) each
// have one; every other URL, including all the cloud providers', is kOther.
enum class HttpEndpoint : uint8_t {
    kStat,
    kRead,
    kList,
    kUploadStart,
    kUploadChunk,
    kUploadFinish,
    kUploadAbort,
    kDelete,
    kMkdir,
    kMove,
    kPing,
    kOther,
};
constexpr size_t kHttpEndpointCount = static_cast<size_t>(HttpEndpoint::kOther) + 1;

// The name used in metric keys: "stat", "upload_start", "other", ...
const char* HttpEndpointName(HttpEndpoint e);

// The category of `url`: the path is cut at '?' and '#', and what follows its
// last "/v1/" must be one of the VFS endpoints exactly; anything else is kOther.
HttpEndpoint ClassifyEndpoint(const std::string& url);

// One attempt: one curl_easy_perform().  Times are in microseconds, -1 when
// curl could not tell.
struct HttpAttemptSample {
    HttpEndpoint endpoint = HttpEndpoint::kOther;
    int curl_code = 0; // CURLcode; 0 (CURLE_OK) when the transfer completed
    long status = 0;   // HTTP status, 0 when no response was received
    int64_t bytes_sent = 0;
    int64_t bytes_received = 0;
    int64_t new_connections = 0;
    int64_t connect_us = -1;
    int64_t time_to_first_byte_us = -1;
    int64_t total_us = -1;
};

// A CloudFileSystem operation, as DuckDB asked for it (#69).  Each counts its
// calls, failed ones included, and their total duration.
enum class FsOp : uint8_t {
    kOpen,
    kRead,
    kWrite,
    kFileExists,
    kDirectoryExists,
    kListFiles,
    kGlob,
    kMoveFile,
    kRemoveFile,
    kRemoveDirectory,
    kCreateDirectory,
    kUploadFinish,
    kUploadAbort,
};
constexpr size_t kFsOpCount = static_cast<size_t>(FsOp::kUploadAbort) + 1;

// The name used in metric keys: "open", "file_exists", "upload_finish", ...
const char* FsOpName(FsOp op);

// The caches of CloudCache (#70); none of them holds file contents.
enum class CacheKind : uint8_t {
    kMetadata,    // path -> CloudItem
    kDownloadUrl, // item -> pre-authenticated download URL
    kRoot,        // root -> internal root ID
};
constexpr size_t kCacheKindCount = static_cast<size_t>(CacheKind::kRoot) + 1;

// What happened to a cache lookup or entry.  An expired entry found by a
// lookup is both a kExpiration and a kMiss.  An entry dropped to make room is a
// kEviction; one dropped then because it had expired, a kExpiration.
enum class CacheEvent : uint8_t { kHit, kMiss, kExpiration, kEviction };
constexpr size_t kCacheEventCount = static_cast<size_t>(CacheEvent::kEviction) + 1;

// Entries dropped on request: CloudCache::InvalidateItem, InvalidatePrefix,
// ClearScheme, ClearAll.
enum class CacheInvalidation : uint8_t { kItem, kPrefix, kScheme, kAll };
constexpr size_t kCacheInvalidationCount = static_cast<size_t>(CacheInvalidation::kAll) + 1;

// Why RetryClock stopped retrying before running out of attempts.
// kNotIdempotent: the failure is retryable, but the request is not idempotent
// and the server may already have acted on it (#88).
enum class HttpRetryStop : uint8_t { kWaitTooLong, kElapsed, kNotIdempotent };

// Sizes of the fixed tables.
constexpr size_t kHttpStatusSlots = 600;       // status codes 0..599
constexpr size_t kCurlCodeSlots = 128;         // CURLcode values; larger ones share the last slot
constexpr size_t kDurationBuckets = 20;        // log2 buckets of attempt duration
constexpr int64_t kDurationFirstBucketUs = 64; // bucket 0: under 64 us

// Upper bound in microseconds of duration bucket `b` (exclusive); -1 for the
// last, unbounded bucket.  Bucket b < 19 holds [64·2^(b-1), 64·2^b) us.
int64_t DurationBucketUpperUs(size_t b);
size_t DurationBucket(int64_t us);

// A copy of every counter as plain integers.
struct HttpMetricsSnapshot {
    struct Endpoint {
        int64_t requests = 0;
        int64_t attempts = 0;
        int64_t duration_us_sum = 0; // over the attempts whose duration curl reported
        int64_t duration_count = 0;
        std::array<int64_t, kDurationBuckets> duration_buckets{};
    };

    int64_t requests = 0; // logical calls: one Execute() or ReadRange()
    int64_t attempts = 0; // curl_easy_perform() calls
    int64_t status_total = 0;
    int64_t status_429 = 0;
    int64_t status_503 = 0;
    int64_t status_5xx = 0;
    std::array<int64_t, kHttpStatusSlots> status{};
    int64_t transport_errors = 0;
    std::array<int64_t, kCurlCodeSlots> transport_errors_by_code{};
    int64_t bytes_sent = 0;
    int64_t bytes_received = 0;
    int64_t new_connections = 0;
    int64_t connect_us = 0;
    int64_t time_to_first_byte_us = 0;
    int64_t duration_us = 0;
    int64_t range_requests = 0;
    int64_t range_bytes_requested = 0;
    int64_t range_bytes_received = 0;
    int64_t retries = 0;
    int64_t retries_after_status = 0;
    int64_t retries_after_transport = 0;
    int64_t retry_after_received = 0;
    int64_t retry_after_wait_ms = 0;
    int64_t backoff_wait_ms = 0;
    int64_t retry_stopped_wait_too_long = 0;
    int64_t retry_stopped_elapsed = 0;
    int64_t retry_stopped_not_idempotent = 0;
    std::array<Endpoint, kHttpEndpointCount> endpoints{};

    struct FsOpCounts {
        int64_t calls = 0;
        int64_t duration_us = 0;
    };
    std::array<FsOpCounts, kFsOpCount> fs_ops{};
    int64_t fs_read_bytes = 0;    // bytes handed to DuckDB by Read()
    int64_t fs_upload_chunks = 0; // upload chunks the backend accepted
    // [kind][event] and [invalidation]
    std::array<std::array<int64_t, kCacheEventCount>, kCacheKindCount> cache{};
    std::array<int64_t, kCacheInvalidationCount> cache_invalidations{};

    // Every counter as (key, value), keys defined here only.  The aggregate
    // fs_ and cache_ keys are always present; the per-status, per-CURLcode and per-endpoint
    // keys only when non-zero, so the list stays short.
    std::vector<std::pair<std::string, int64_t>> Flatten() const;
};

// The version of the JSON that MetricsSnapshotJson() writes.  A new key does
// not change it; renaming or removing a key, or changing what one counts, does.
constexpr const char* kMetricsSchemaVersion = "1.0";

// The snapshot as one line of JSON, what SQL's cloudfs_metrics_snapshot()
// returns (#68):
//   {"schema_version":"1.0","metrics":{"http_requests_total":0,...}}
// `metrics` holds Flatten()'s keys in its order, every value an integer.
std::string MetricsSnapshotJson(const HttpMetricsSnapshot& s);

class HttpMetrics {
  public:
    HttpMetrics();
    HttpMetrics(const HttpMetrics&) = delete;
    HttpMetrics& operator=(const HttpMetrics&) = delete;

    bool Enabled() const { return enabled_.load(std::memory_order_relaxed); }
    void SetEnabled(bool on) { enabled_.store(on, std::memory_order_relaxed); }

    // Zeroes every counter; see the note on Reset() above.
    void Reset();
    HttpMetricsSnapshot Snapshot() const;

    // Each Record* does nothing while collection is off.
    void RecordRequest(HttpEndpoint e);
    void RecordAttempt(const HttpAttemptSample& s);
    // A ranged read of `length` bytes was asked for.
    void RecordRangeRequest(int64_t length);
    // A ranged read returned `bytes` bytes to its caller.
    void RecordRangeReceived(int64_t bytes);
    // A wait before retrying; `after_status` is false after a transport
    // error.  `retry_after` when the wait came from the server's Retry-After.
    void RecordRetry(bool after_status, bool retry_after, int64_t wait_ms);
    // The server sent a valid Retry-After on a response that may be retried.
    void RecordRetryAfterReceived();
    void RecordRetryStopped(HttpRetryStop why);

    // A CloudFileSystem operation that took `duration_us` (ignored when < 0).
    void RecordFsOp(FsOp op, int64_t duration_us);
    // Read() handed `bytes` bytes to DuckDB.
    void RecordFsReadBytes(int64_t bytes);
    // The backend accepted one upload chunk.
    void RecordFsUploadChunk();

    // `n` cache events of one kind.
    void RecordCache(CacheKind kind, CacheEvent event, int64_t n = 1);
    void RecordCacheInvalidation(CacheInvalidation what);

  private:
    using Counter = std::atomic<int64_t>;
    struct EndpointCounters {
        Counter requests{0};
        Counter attempts{0};
        Counter duration_us_sum{0};
        Counter duration_count{0};
        std::array<Counter, kDurationBuckets> duration_buckets{};
    };

    std::atomic<bool> enabled_{false};
    Counter requests_{0};
    Counter attempts_{0};
    Counter status_total_{0};
    Counter status_429_{0};
    Counter status_503_{0};
    Counter status_5xx_{0};
    std::array<Counter, kHttpStatusSlots> status_{};
    Counter transport_errors_{0};
    std::array<Counter, kCurlCodeSlots> transport_errors_by_code_{};
    Counter bytes_sent_{0};
    Counter bytes_received_{0};
    Counter new_connections_{0};
    Counter connect_us_{0};
    Counter time_to_first_byte_us_{0};
    Counter duration_us_{0};
    Counter range_requests_{0};
    Counter range_bytes_requested_{0};
    Counter range_bytes_received_{0};
    Counter retries_{0};
    Counter retries_after_status_{0};
    Counter retries_after_transport_{0};
    Counter retry_after_received_{0};
    Counter retry_after_wait_ms_{0};
    Counter backoff_wait_ms_{0};
    Counter retry_stopped_wait_too_long_{0};
    Counter retry_stopped_elapsed_{0};
    Counter retry_stopped_not_idempotent_{0};
    std::array<EndpointCounters, kHttpEndpointCount> endpoints_;
    struct FsOpCounters {
        Counter calls{0};
        Counter duration_us{0};
    };
    std::array<FsOpCounters, kFsOpCount> fs_ops_;
    Counter fs_read_bytes_{0};
    Counter fs_upload_chunks_{0};
    std::array<std::array<Counter, kCacheEventCount>, kCacheKindCount> cache_{};
    std::array<Counter, kCacheInvalidationCount> cache_invalidations_{};
};

} // namespace duckdb
