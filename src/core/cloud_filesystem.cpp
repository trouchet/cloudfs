#include "core/cloud_filesystem.hpp"

#include "duckdb/common/exception.hpp"
#include "duckdb/common/file_opener.hpp"
#include "duckdb/common/types/timestamp.hpp"
#include "duckdb/common/types/uuid.hpp"
#include "duckdb/main/config.hpp"

#include "core/cloud_glob.hpp"
#include "core/provider_error.hpp"

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <filesystem>

namespace duckdb {

static void Throw(const std::string& msg) {
    if (!msg.empty())
        throw IOException(msg);
}

// A lookup failed.  "Does not exist" is a normal answer for existence checks
// and globs; anything else (auth, network, permissions) must not be reported
// as "no such file", so it is raised.
static void ThrowUnlessNotFound(const std::string& url, const std::string& err) {
    if (CloudError::IsNotFound(err))
        return;
    throw IOException("cloudfs: cannot access '" + url + "': " + err);
}

// Counts one operation and its duration in the metrics (#69), however it
// ends, when they are on as it starts.
class FsOpScope {
  public:
    FsOpScope(CloudHttpClient& http, FsOp op) noexcept : op_(op) {
        try {
            if (http.MetricsOn()) {
                metrics_ = &http.Metrics();
                start_ = std::chrono::steady_clock::now();
            }
        } catch (...) {
            metrics_ = nullptr; // reading the setting failed: count nothing
        }
    }
    ~FsOpScope() {
        if (!metrics_)
            return;
        const auto us = std::chrono::duration_cast<std::chrono::microseconds>(
                            std::chrono::steady_clock::now() - start_)
                            .count();
        metrics_->RecordFsOp(op_, (int64_t)us);
    }
    FsOpScope(const FsOpScope&) = delete;
    FsOpScope& operator=(const FsOpScope&) = delete;

  private:
    FsOp op_;
    HttpMetrics* metrics_ = nullptr;
    std::chrono::steady_clock::time_point start_;
};

// ─── CloudFileHandle ──────────────────────────────────────────────────────────
CloudFileHandle::CloudFileHandle(CloudFileSystem& fs, const std::string& path,
                                 ICloudBackend& backend_, const CloudItem& item_,
                                 const std::string& root_id_, FileOpenFlags flags)
    : FileHandle(fs, path, flags), file_size(item_.size), root_id(root_id_), item(item_),
      open_flags(flags), backend(backend_) {}

CloudFileHandle::~CloudFileHandle() {
    if (!upload_active)
        return;
    // Reached without an explicit Close().  A destructor must not throw, so
    // the upload is completed only on the normal path and any failure turns
    // into an abort; during stack unwinding the write was interrupted and the
    // partial upload is discarded.
    auto& cfs = dynamic_cast<CloudFileSystem&>(file_system);
    if (std::uncaught_exceptions() > 0) {
        cfs.AbortUpload(*this);
        return;
    }
    try {
        cfs.FinishUpload(*this);
    } catch (...) {
        // Nobody is left to report the failure to; do not leave a session behind.
        cfs.AbortUpload(*this);
    }
}

void CloudFileHandle::Close() {
    if (upload_active)
        dynamic_cast<CloudFileSystem&>(file_system).FinishUpload(*this);
}

// ─── CloudFileSystem ──────────────────────────────────────────────────────────
CloudFileSystem::CloudFileSystem(DatabaseInstance& db) : secrets_(db) {
    // The database owns this file system, so it outlives the client.
    DatabaseInstance* instance = &db;
    http_.SetStallTimeout([instance]() -> int64_t {
        Value v;
        if (!DBConfig::GetConfig(*instance).TryGetCurrentSetting(kHttpTimeoutSetting, v) ||
            v.IsNull())
            return 0; // the client's default
        return v.GetValue<int64_t>();
    });
    http_.SetMetricsSwitch([instance]() -> bool {
        Value v;
        return DBConfig::GetConfig(*instance).TryGetCurrentSetting(kMetricsSetting, v) &&
               !v.IsNull() && v.GetValue<bool>();
    });
    // The cache's lookups count under the same switch (#70).  The cache is
    // only used through this file system, while both members are alive.
    cache_.SetMetrics([this]() -> HttpMetrics* {
        try {
            return http_.MetricsOn() ? &http_.Metrics() : nullptr;
        } catch (...) {
            return nullptr; // reading the setting failed: count nothing
        }
    });
}
CloudFileSystem::~CloudFileSystem() = default;

void CloudFileSystem::RegisterBackend(unique_ptr<ICloudBackend> b) {
    std::lock_guard<std::mutex> lk(mu_);
    backends_[b->Scheme()] = std::move(b);
}

std::vector<std::string> CloudFileSystem::RegisteredSchemes() const {
    std::lock_guard<std::mutex> lk(mu_);
    std::vector<std::string> v;
    for (auto& [k, _] : backends_)
        v.push_back(k);
    std::sort(v.begin(), v.end());
    return v;
}

bool CloudFileSystem::CanHandleFile(const string& path) {
    std::lock_guard<std::mutex> lk(mu_);
    for (auto& [_, b] : backends_)
        if (b->CanHandle(path))
            return true;
    return false;
}

ICloudBackend& CloudFileSystem::BackendFor(const std::string& path) {
    auto* b = BackendForNoThrow(path);
    if (!b)
        Throw("cloudfs: no backend registered for URL: " + path);
    return *b;
}

ICloudBackend* CloudFileSystem::BackendForNoThrow(const std::string& path) {
    std::lock_guard<std::mutex> lk(mu_);
    for (auto& [_, b] : backends_)
        if (b->CanHandle(path))
            return b.get();
    return nullptr;
}

bool CloudFileSystem::GetToken(const std::string& url, std::string& out, std::string& err) {
    auto* backend = BackendForNoThrow(url);
    if (!backend) {
        err = "cloudfs: no backend registered for URL: " + url;
        return false;
    }
    return secrets_.GetAccessToken(url, backend->SecretType(), out, err);
}

bool CloudFileSystem::CacheIdentity(ICloudBackend& backend, const std::string& url,
                                    std::string& out_identity, std::string& err) {
    return secrets_.ResolveIdentity(url, backend.SecretType(), out_identity, err);
}

bool CloudFileSystem::RootIdFor(ICloudBackend& backend, const std::string& url,
                                const std::string& identity, const std::string& raw_root,
                                std::string& out_root_id, std::string& err) {
    if (cache_.GetRootId(backend.Scheme(), identity, raw_root, out_root_id))
        return true;
    std::string tok;
    if (!GetToken(url, tok, err))
        return false;
    if (!backend.ResolveRoot(raw_root, tok, out_root_id, err))
        return false;
    cache_.PutRootId(backend.Scheme(), identity, raw_root, out_root_id);
    return true;
}

// ─── ResolvePath ──────────────────────────────────────────────────────────────
bool CloudFileSystem::ResolvePath(ICloudBackend& backend, const std::string& url,
                                  CloudItem& out_item, std::string& out_root_id, std::string& err,
                                  bool revalidate) {
    // 1. Check path cache, under the secret that serves the URL now
    std::string identity;
    if (!CacheIdentity(backend, url, identity, err))
        return false;
    if (!revalidate && cache_.GetItem(backend.Scheme(), identity, url, out_item)) {
        out_root_id = out_item.parent_id; // we stash root_id in parent_id for cache
        return true;
    }

    // 2. Parse URL
    std::string raw_root, path;
    if (!backend.ParseUrl(url, raw_root, path, err))
        return false;

    // 3. Resolve root (cached separately)
    std::string root_id;
    if (!RootIdFor(backend, url, identity, raw_root, root_id, err))
        return false;
    out_root_id = root_id;

    // 4. Stat the item
    std::string tok;
    if (!GetToken(url, tok, err))
        return false;
    if (!backend.Stat(root_id, path, tok, out_item, err))
        return false;

    // Stash root_id for cache retrieval
    out_item.parent_id = root_id;
    cache_.PutItem(backend.Scheme(), identity, url, out_item);
    return true;
}

void CloudFileSystem::RememberListed(
    ICloudBackend& backend, const std::string& url, const std::string& root_id,
    const std::vector<std::pair<std::string, CloudItem>>& items) noexcept {
    try {
        if (items.empty() || !backend.Capabilities().list_items_complete)
            return;
        // Under the secret that serves the listed URL, as ResolvePath stores.
        std::string identity, err;
        if (!CacheIdentity(backend, url, identity, err))
            return;
        for (auto& entry : items) {
            if (entry.second.name.empty())
                continue;
            CloudItem item = entry.second;
            item.parent_id = root_id; // as ResolvePath stashes it
            cache_.PutItem(backend.Scheme(), identity, entry.first, item);
        }
    } catch (...) {
        // Remembering is an optimisation: the listing itself succeeded.
    }
}

bool CloudFileSystem::ParentFolder(ICloudBackend& backend, const std::string& url,
                                   const std::string& identity, const std::string& root_id,
                                   const std::string& parent_path, const std::string& token,
                                   CloudItem& out, std::string& err) {
    const auto parent_url = url.substr(0, url.rfind('/'));
    if (cache_.GetItem(backend.Scheme(), identity, parent_url, out) && out.is_folder)
        return true;
    if (!backend.Stat(root_id, parent_path, token, out, err))
        return false;
    out.parent_id = root_id; // as ResolvePath stashes it
    cache_.PutItem(backend.Scheme(), identity, parent_url, out);
    return true;
}

bool CloudFileSystem::EnsureDownloadUrl(ICloudBackend& backend, const std::string& url,
                                        const std::string& root_id, CloudItem& item,
                                        const std::string& token, std::string& err) {
    std::string identity;
    if (!CacheIdentity(backend, url, identity, err)) {
        item.download_url.clear(); // no secret: nothing may come from the cache
        return false;
    }
    // Check cache first.  An empty entry is a URL evicted after it failed
    // (PrepareReadRetry): a miss, so that a new one is asked for.
    if (cache_.GetDownloadUrl(backend.Scheme(), identity, item.id, item.download_url) &&
        !item.download_url.empty())
        return true;
    // Use pre-fetched URL from Stat() if fresh
    if (!item.download_url.empty()) {
        cache_.PutDownloadUrl(backend.Scheme(), identity, item.id, item.download_url);
        return true;
    }
    // Ask backend to refresh
    if (!backend.RefreshDownloadUrl(item, root_id, token, item.download_url, err)) {
        item.download_url.clear(); // backend doesn't support pre-auth URLs — use ReadRange()
        return true;               // still OK: ReadRange() will use token directly
    }
    cache_.PutDownloadUrl(backend.Scheme(), identity, item.id, item.download_url);
    return true;
}

// ─── OpenFile ─────────────────────────────────────────────────────────────────
unique_ptr<FileHandle> CloudFileSystem::OpenFile(const string& path, FileOpenFlags flags,
                                                 optional_ptr<FileOpener> opener) {
    FsOpScope op(http_, FsOp::kOpen);
    auto& backend = BackendFor(path);
    std::string err;

    if (flags.OpenForWriting()) {
        // Resolve parent folder
        std::string raw_root, item_path;
        Throw(!backend.ParseUrl(path, raw_root, item_path, err) ? err : "");

        std::string identity, root_id;
        Throw(!CacheIdentity(backend, path, identity, err) ? "cloudfs: " + err : "");
        Throw(!RootIdFor(backend, path, identity, raw_root, root_id, err) ? "cloudfs: " + err : "");

        // Resolve parent
        auto parent_path = item_path.substr(0, item_path.rfind('/'));
        auto file_name = item_path.substr(item_path.rfind('/') + 1);
        if (parent_path.empty())
            parent_path = "/";

        std::string tok;
        Throw(!GetToken(path, tok, err) ? "cloudfs: " + err : "");

        CloudItem parent;
        if (!ParentFolder(backend, path, identity, root_id, parent_path, tok, parent, err)) {
            // Only report the folder as missing when that is what the backend
            // said. An auth failure, a network error or a throttle reported as
            // "parent not found" sends the user looking for a folder that is
            // there.
            Throw(CloudError::IsNotFound(err)
                      ? "cloudfs: parent folder does not exist: " + parent_path
                      : "cloudfs: cannot write to '" + path + "': " + err);
        }

        CloudItem placeholder;
        placeholder.name = file_name;
        placeholder.size = 0;
        auto h = make_uniq<CloudFileHandle>(*this, path, backend, placeholder, root_id, flags);
        h->upload_active = true;
        TrackUpload(*h);
        h->upload_parent_id = parent.id;
        h->upload_file_name = file_name;

        auto caps = backend.Capabilities();
        h->spooling = caps.needs_total_size_upfront;
        if (h->spooling) {
            // Prefer DuckDB's temp_directory; fall back to the system one.
            Value temp_dir;
            if (FileOpener::TryGetCurrentSetting(opener, "temp_directory", temp_dir) &&
                !temp_dir.IsNull() && !temp_dir.ToString().empty())
                h->spool_dir = temp_dir.ToString();
        }
        return std::move(h);
    }

    // Read mode.  The size read here bounds every read of the handle, so it
    // must be the file's current size: a cached item can be up to kItemTtl
    // old, and a file rewritten on the server since then would be read short
    // (silently) or past its end (HTTP 416).  Opening a file therefore always
    // asks the server; the cache still serves existence checks and listings.
    CloudItem item;
    std::string root_id;
    Throw(!ResolvePath(backend, path, item, root_id, err, true) ? "cloudfs: " + err : "");
    Throw(item.is_folder ? "cloudfs: cannot open folder as file: " + path : "");

    auto h = make_uniq<CloudFileHandle>(*this, path, backend, item, root_id, flags);

    std::string tok;
    if (GetToken(path, tok, err))
        EnsureDownloadUrl(backend, path, root_id, h->item, tok, err);

    return std::move(h);
}

// ─── Read ─────────────────────────────────────────────────────────────────────
// What a failed range read of an open file means for the user.  The file was
// there, with the size the handle holds, when it was opened: a 416 (no bytes
// at that offset) or a 404 now means it changed or went away since.
static std::string DescribeReadError(const CloudFileHandle& h, int64_t off,
                                     const std::string& err) {
    const std::string file = "cloudfs read: '" + h.path + "' ";
    if (err.find("HTTP 416") != std::string::npos)
        return file + "changed while being read: the server has no bytes at offset " +
               std::to_string(off) + " of a file that was " + std::to_string(h.file_size) +
               " bytes when opened (" + err + ")";
    if (err.find("HTTP 404") != std::string::npos)
        return file + "was removed while being read (" + err + ")";
    // A 401 or 403 says what to do about it, as the other requests do (#64).
    const std::string hint = CredentialHint(h.backend.SecretType(), HttpStatusOf(err), err);
    return "cloudfs read: '" + h.path + "': " + err + (hint.empty() ? "" : " \xe2\x80\x94 " + hint);
}

// The status in a message that says "HTTP <status>", as CloudHttpClient's
// ReadRange() writes them; 0 when there is none (a transport error, or a
// backend that does not speak HTTP).
static long HttpStatusIn(const std::string& message) {
    static const std::string kMark = "HTTP ";
    for (size_t at = message.find(kMark); at != std::string::npos;
         at = message.find(kMark, at + 1)) {
        const size_t start = at + kMark.size();
        size_t end = start;
        while (end < message.size() && std::isdigit((unsigned char)message[end]))
            ++end;
        if (end - start == 3)
            return std::strtol(message.c_str() + start, nullptr, 10);
    }
    return 0;
}

// What a failed read is worth another attempt for (#58).  The HTTP client
// has already retried 429, 5xx and transport errors; what is left here is
// what only this layer can fix:
//   401           the access token was rejected: renew it (and the download
//                 URL, when reading through one); try again if either changed
//   403 / 410     from a pre-authenticated download URL: it expired; get a
//                 new one and try again.  From the API, 403 is a permission
//                 problem that asking again does not fix
//   no status     a failure without an HTTP answer (connection, a short
//                 Content-Range, a backend that is not HTTP): once more, with
//                 a fresh download URL, as before
//   anything else no: 404 (the file is gone), 416 (it changed), other 4xx,
//                 and 5xx the client already retried
bool CloudFileSystem::PrepareReadRetry(CloudFileHandle& h, std::string& tok,
                                       const std::string& err) {
    const long status = HttpStatusIn(err);
    const bool via_url = !h.item.download_url.empty();
    bool again = false;
    if (status == 401) {
        // Another thread may have renewed the token already: use that one.
        std::string current, ignored;
        if (GetToken(h.path, current, ignored) && current != tok) {
            tok = current;
            again = true;
        } else if (secrets_.RenewAccessToken(h.path, h.backend.SecretType(), current, ignored) &&
                   current != tok) {
            tok = current;
            again = true;
        }
        again = again || via_url;
    } else if (status == 403 || status == 410) {
        again = via_url;
    } else if (status == 0) {
        again = true;
    }
    if (again && (via_url || status == 0)) {
        // Evict the URL and ask for a new one.
        std::string identity, ignored;
        if (CacheIdentity(h.backend, h.path, identity, ignored))
            cache_.PutDownloadUrl(h.backend.Scheme(), identity, h.item.id, "");
        h.item.download_url.clear();
        EnsureDownloadUrl(h.backend, h.path, h.root_id, h.item, tok, ignored);
    }
    return again;
}

void CloudFileSystem::Read(FileHandle& handle, void* buf, int64_t nr, idx_t loc) {
    FsOpScope op(http_, FsOp::kRead);
    ReadAt(dynamic_cast<CloudFileHandle&>(handle), buf, nr, (int64_t)loc);
}

void CloudFileSystem::ReadAt(CloudFileHandle& h, void* buf, int64_t nr, int64_t off) {
    // DuckDB expects exactly nr bytes.  The file has file_size bytes (asked
    // of the server when it was opened), so a request past its end can never
    // be met.
    if (nr <= 0) {
        h.position = off;
        return;
    }
    if (off < 0 || nr > h.file_size - off)
        Throw("cloudfs read: '" + h.path + "': cannot read " + std::to_string(nr) +
              " bytes at offset " + std::to_string(off) + " of a " + std::to_string(h.file_size) +
              "-byte file");

    std::string err, tok;
    Throw(!GetToken(h.path, tok, err) ? "cloudfs read: " + err : "");

    auto try_read = [&](int64_t at, int64_t len, char* out) -> int64_t {
        if (!h.item.download_url.empty())
            // Pre-authenticated URL: the credential is in the URL itself, and it
            // points at a CDN host rather than the provider's API. Sending the
            // bearer token would hand it to that host — and, because the HTTP
            // client follows redirects, to every host in the chain. The backends
            // that produce these URLs already read them with an empty token.
            return http_.ReadRange(h.item.download_url, "", at, len, out, err);
        return h.backend.ReadRange(h.item, h.root_id, tok, at, len, out, err);
    };

    // A server may answer a range with fewer bytes than asked for (HTTP allows
    // it; SFTP stops at end of file): ask again for the rest.  A response
    // with no bytes means the file is shorter than when it was opened.
    char* out = static_cast<char*>(buf);
    int64_t got = 0;
    while (got < nr) {
        int64_t n = try_read(off + got, nr - got, out + got);
        if (n < 0 && PrepareReadRetry(h, tok, err))
            n = try_read(off + got, nr - got, out + got);
        if (n < 0)
            Throw(DescribeReadError(h, off + got, err));
        if (n == 0)
            break;
        got += std::min(n, nr - got);
    }
    if (got < nr)
        Throw("cloudfs read: '" + h.path + "' returned " + std::to_string(got) + " of " +
              std::to_string(nr) + " bytes at offset " + std::to_string(off) + " (file size " +
              std::to_string(h.file_size) + "); the file changed while being read");
    h.position = off + nr;
    http_.Metrics().RecordFsReadBytes(nr);
}

int64_t CloudFileSystem::Read(FileHandle& handle, void* buf, int64_t nr) {
    FsOpScope op(http_, FsOp::kRead);
    auto& h = dynamic_cast<CloudFileHandle&>(handle);
    const int64_t start = h.position;
    int64_t rem = h.file_size - start;
    if (rem <= 0)
        return 0; // end of file: DuckDB stops reading on 0
    // Reads exactly this many bytes or throws, and moves position past them.
    ReadAt(h, buf, std::min(nr, rem), start);
    return h.position - start;
}

// ─── Write ────────────────────────────────────────────────────────────────────
// Chunk size for non-final chunks: what the backend asked for in its session,
// rounded down to its alignment and clamped to its limits.
static int64_t AlignedChunkSize(const ProviderCapabilities& caps, int64_t requested) {
    int64_t chunk = requested > 0 ? requested : caps.upload_chunk_alignment * 4;
    chunk = std::max(chunk, caps.min_upload_chunk);
    chunk = std::min(chunk, caps.max_upload_chunk);
    if (caps.upload_chunk_alignment > 1) {
        chunk = (chunk / caps.upload_chunk_alignment) * caps.upload_chunk_alignment;
        chunk = std::max(chunk, caps.upload_chunk_alignment);
    }
    return std::max<int64_t>(chunk, 1);
}

// Default chunk size before the session exists (the backend may refine it).
static constexpr int64_t kDefaultChunk = 8LL * 1024 * 1024;

void CloudFileSystem::Write(FileHandle& handle, void* buf, int64_t nr, idx_t loc) {
    FsOpScope op(http_, FsOp::kWrite);
    WriteAt(dynamic_cast<CloudFileHandle&>(handle), buf, nr, (int64_t)loc);
}

void CloudFileSystem::WriteAt(CloudFileHandle& h, void* buf, int64_t nr, int64_t loc) {
    Throw(!h.upload_active ? "cloudfs: write on a handle that is not open for writing" : "");
    // Upload sessions are append-only: there is no way to rewrite bytes that
    // were already sent, so only sequential writes can be supported.
    if (loc != h.bytes_written)
        throw NotImplementedException(
            "cloudfs: non-sequential write to '%s' (offset %llu, expected %lld); cloud uploads "
            "are append-only",
            h.path, (unsigned long long)loc, (long long)h.bytes_written);
    if (nr <= 0)
        return;

    if (h.spooling) {
        if (!h.spool_file) {
            h.spool_fs = FileSystem::CreateLocal();
            std::string dir = h.spool_dir;
            if (dir.empty())
                dir = std::filesystem::temp_directory_path().string();
            else if (!h.spool_fs->DirectoryExists(dir))
                h.spool_fs->CreateDirectory(dir);
            h.spool_path = h.spool_fs->JoinPath(
                dir, "cloudfs_upload_" + UUID::ToString(UUID::GenerateRandomUUID()) + ".tmp");
            h.spool_file = h.spool_fs->OpenFile(
                h.spool_path, FileFlags::FILE_FLAGS_WRITE | FileFlags::FILE_FLAGS_READ |
                                  FileFlags::FILE_FLAGS_FILE_CREATE_NEW);
        }
        h.spool_fs->Write(*h.spool_file, buf, nr, (idx_t)h.bytes_written);
        h.bytes_written += nr;
        h.position = h.bytes_written;
        return;
    }

    auto* src = static_cast<const char*>(buf);
    h.write_buffer.insert(h.write_buffer.end(), src, src + nr);
    h.bytes_written += nr;
    h.position = h.bytes_written;
    UploadFullChunks(h);
}

int64_t CloudFileSystem::Write(FileHandle& handle, void* buf, int64_t nr) {
    FsOpScope op(http_, FsOp::kWrite);
    auto& h = dynamic_cast<CloudFileHandle&>(handle);
    WriteAt(h, buf, nr, h.bytes_written);
    return nr;
}

void CloudFileSystem::EnsureUploadSession(CloudFileHandle& h, int64_t total) {
    if (h.session_created)
        return;
    std::string err, tok;
    Throw(!GetToken(h.path, tok, err) ? "cloudfs upload: " + err : "");
    h.upload_session.total_size_bytes = total;
    Throw(!h.backend.CreateUploadSession(h.root_id, h.upload_parent_id, h.upload_file_name, total,
                                         tok, h.upload_session, err)
              ? "cloudfs upload: " + err
              : "");
    h.session_created = true;
    // The backend states its preferred chunk size in the session.
    h.chunk_size = AlignedChunkSize(h.backend.Capabilities(), h.upload_session.chunk_size_bytes);
}

void CloudFileSystem::UploadChunk(CloudFileHandle& h, const char* data, int64_t size, bool last) {
    // The total is known up front only when spooling or for a single-chunk file.
    EnsureUploadSession(h, (h.spooling || last) ? h.bytes_written : -1);
    // Backends that put the total in each request read it from the session.
    if (h.spooling || last)
        h.upload_session.total_size_bytes = h.bytes_written;

    std::string err, tok;
    // Fetch the token per chunk: long uploads outlive an access token.
    Throw(!GetToken(h.path, tok, err) ? "cloudfs upload: " + err : "");
    if (!h.backend.UploadChunk(h.upload_session, data, h.bytes_uploaded, size, last, tok, err))
        Throw("cloudfs upload: " + (err.empty() ? std::string("chunk rejected") : err));
    h.bytes_uploaded += size;
    http_.Metrics().RecordFsUploadChunk();
}

void CloudFileSystem::UploadFullChunks(CloudFileHandle& h) {
    if (h.chunk_size <= 0)
        h.chunk_size = AlignedChunkSize(h.backend.Capabilities(), kDefaultChunk);
    if ((int64_t)h.write_buffer.size() <= h.chunk_size)
        return;
    // More than one chunk's worth is buffered, so the file needs a session
    // with an open-ended total; creating it also settles the chunk size.
    EnsureUploadSession(h, -1);

    size_t consumed = 0;
    // Strictly greater: the last byte(s) stay buffered until FinishUpload(),
    // because only then do we know which chunk is the final one.
    while ((int64_t)(h.write_buffer.size() - consumed) > h.chunk_size) {
        UploadChunk(h, h.write_buffer.data() + consumed, h.chunk_size, false);
        consumed += (size_t)h.chunk_size;
    }
    if (consumed > 0)
        h.write_buffer.erase(h.write_buffer.begin(), h.write_buffer.begin() + (ptrdiff_t)consumed);
}

void CloudFileSystem::FinishUpload(CloudFileHandle& h) {
    if (!h.upload_active)
        return;
    FsOpScope op(http_, FsOp::kUploadFinish);
    try {
        if (h.spooling) {
            const int64_t total = h.bytes_written;
            EnsureUploadSession(h, total); // also settles h.chunk_size
            std::vector<char> chunk;
            do {
                const int64_t want = std::min(h.chunk_size, total - h.bytes_uploaded);
                chunk.resize((size_t)want);
                if (want > 0)
                    h.spool_file->Read(chunk.data(), (idx_t)want, (idx_t)h.bytes_uploaded);
                const bool last = h.bytes_uploaded + want >= total;
                UploadChunk(h, chunk.data(), want, last);
            } while (h.bytes_uploaded < total);
        } else {
            UploadFullChunks(h);
            // Whatever is left (possibly nothing, for an empty file) is the final chunk.
            UploadChunk(h, h.write_buffer.data(), (int64_t)h.write_buffer.size(), true);
        }
    } catch (...) {
        AbortUpload(h);
        throw;
    }

    h.upload_active = false;
    UntrackUpload(h);
    h.write_buffer.clear();
    h.write_buffer.shrink_to_fit();
    h.file_size = h.bytes_written;
    if (h.spool_file) {
        h.spool_file.reset();
        try {
            h.spool_fs->RemoveFile(h.spool_path);
        } catch (...) {
            // leftover temp file: not worth failing a completed upload
        }
    }
    cache_.InvalidateItem(h.backend.Scheme(), h.path);
}

void CloudFileSystem::AbortUpload(CloudFileHandle& h) noexcept {
    if (!h.upload_active)
        return;
    FsOpScope op(http_, FsOp::kUploadAbort);
    h.upload_active = false;
    UntrackUpload(h);
    try {
        if (h.session_created) {
            std::string err, tok;
            if (GetToken(h.path, tok, err))
                h.backend.AbortUpload(h.upload_session, tok, err);
        }
    } catch (...) {}
    try {
        h.write_buffer.clear();
        if (h.spool_file) {
            h.spool_file.reset();
            h.spool_fs->RemoveFile(h.spool_path);
        }
    } catch (...) {}
    cache_.InvalidateItem(h.backend.Scheme(), h.path);
}

// A resumable upload cannot be made durable part-way: the object only exists
// once the session is completed, which happens on Close().  Full chunks are
// already on their way, so there is nothing more to do here.
void CloudFileSystem::FileSync(FileHandle&) {}

// ─── Metadata ─────────────────────────────────────────────────────────────────
int64_t CloudFileSystem::GetFileSize(FileHandle& h) {
    auto& cfh = dynamic_cast<CloudFileHandle&>(h);
    return cfh.upload_active ? cfh.bytes_written : cfh.file_size;
}
timestamp_t CloudFileSystem::GetLastModifiedTime(FileHandle& h) {
    auto& cfh = dynamic_cast<CloudFileHandle&>(h);
    if (cfh.item.modified_time_ms > 0) {
        // Convert Unix milliseconds to DuckDB timestamp
        return Timestamp::FromEpochMs(cfh.item.modified_time_ms);
    }
    // Fallback: if no modification time available, use current time
    return Timestamp::GetCurrentTimestamp();
}
FileType CloudFileSystem::GetFileType(FileHandle& h) {
    return dynamic_cast<CloudFileHandle&>(h).item.is_folder ? FileType::FILE_TYPE_DIR
                                                            : FileType::FILE_TYPE_REGULAR;
}
void CloudFileSystem::Truncate(FileHandle& h, int64_t sz) {
    dynamic_cast<CloudFileHandle&>(h).declared_size = sz;
}
bool CloudFileSystem::Trim(FileHandle&, idx_t, idx_t) {
    return false;
}

void CloudFileSystem::Seek(FileHandle& h, idx_t loc) {
    dynamic_cast<CloudFileHandle&>(h).position = (int64_t)loc;
}
idx_t CloudFileSystem::SeekPosition(FileHandle& h) {
    return (idx_t) dynamic_cast<CloudFileHandle&>(h).position;
}

// ─── Existence ────────────────────────────────────────────────────────────────
bool CloudFileSystem::FileExists(const string& path, optional_ptr<FileOpener>) {
    FsOpScope op(http_, FsOp::kFileExists);
    return ExistsAs(path, false);
}

bool CloudFileSystem::DirectoryExists(const string& path, optional_ptr<FileOpener>) {
    FsOpScope op(http_, FsOp::kDirectoryExists);
    return ExistsAs(path, true);
}

bool CloudFileSystem::ExistsAs(const string& path, bool folder) {
    auto* b = BackendForNoThrow(path);
    if (!b)
        return false;
    CloudItem item;
    std::string root_id, err;
    if (!ResolvePath(*b, path, item, root_id, err)) {
        ThrowUnlessNotFound(path, err);
        return false;
    }
    return item.is_folder == folder;
}

// ─── Directory ops ────────────────────────────────────────────────────────────
void CloudFileSystem::CreateDirectory(const string& path, optional_ptr<FileOpener>) {
    FsOpScope op(http_, FsOp::kCreateDirectory);
    auto& b = BackendFor(path);
    std::string raw_root, item_path, err;
    Throw(!b.ParseUrl(path, raw_root, item_path, err) ? err : "");

    std::string identity, root_id;
    Throw(!CacheIdentity(b, path, identity, err) ? err : "");
    Throw(!RootIdFor(b, path, identity, raw_root, root_id, err) ? err : "");
    std::string tok;
    Throw(!GetToken(path, tok, err) ? err : "");

    auto parent_path = item_path.substr(0, item_path.rfind('/'));
    auto name = item_path.substr(item_path.rfind('/') + 1);
    if (parent_path.empty())
        parent_path = "/";

    CloudItem parent;
    if (!b.Stat(root_id, parent_path, tok, parent, err)) {
        Throw(CloudError::IsNotFound(err) ? "cloudfs: parent folder does not exist: " + parent_path
                                          : "cloudfs: cannot create '" + path + "': " + err);
    }

    CloudItem created;
    Throw(!b.CreateFolder(root_id, parent.id, name, tok, created, err) ? err : "");
}

void CloudFileSystem::RemoveDirectory(const string& path, optional_ptr<FileOpener>) {
    FsOpScope op(http_, FsOp::kRemoveDirectory);
    auto& b = BackendFor(path);
    CloudItem item;
    std::string root_id, err;
    Throw(!ResolvePath(b, path, item, root_id, err) ? err : "");
    Throw(!item.is_folder ? "not a directory: " + path : "");
    std::string tok;
    Throw(!GetToken(path, tok, err) ? err : "");
    Throw(!b.DeleteItem(root_id, item.id, tok, err) ? err : "");
    cache_.InvalidatePrefix(b.Scheme(), path);
}

void CloudFileSystem::TrackUpload(CloudFileHandle& h) {
    std::lock_guard<std::mutex> lk(uploads_mu_);
    uploads_.emplace(h.path, &h);
}

void CloudFileSystem::UntrackUpload(CloudFileHandle& h) {
    std::lock_guard<std::mutex> lk(uploads_mu_);
    auto range = uploads_.equal_range(h.path);
    for (auto it = range.first; it != range.second; ++it) {
        if (it->second == &h) {
            uploads_.erase(it);
            return;
        }
    }
}

bool CloudFileSystem::AbortUploadsTo(const std::string& url) noexcept {
    std::vector<CloudFileHandle*> writing;
    {
        std::lock_guard<std::mutex> lk(uploads_mu_);
        auto range = uploads_.equal_range(url);
        for (auto it = range.first; it != range.second; ++it)
            writing.push_back(it->second);
    }
    // AbortUpload() untracks the handle, so it runs outside the lock.
    for (auto* h : writing)
        AbortUpload(*h);
    return !writing.empty();
}

bool CloudFileSystem::TryRemoveFile(const string& path, optional_ptr<FileOpener> opener) {
    // A file being written exists, as on a local disk, even before its first
    // byte reached the server.
    if (AbortUploadsTo(path)) {
        // The abort may already have removed it.
        if (ExistsAs(path, false))
            RemoveFile(path, opener);
        return true;
    }
    return FileSystem::TryRemoveFile(path, opener);
}

void CloudFileSystem::RemoveFile(const string& path, optional_ptr<FileOpener>) {
    FsOpScope op(http_, FsOp::kRemoveFile);
    const bool was_writing = AbortUploadsTo(path);
    auto& b = BackendFor(path);
    CloudItem item;
    std::string root_id, err;
    if (!ResolvePath(b, path, item, root_id, err)) {
        // Aborting the upload removed what it had written, and there was no
        // earlier file under that name: nothing is left to remove.
        if (was_writing && CloudError::IsNotFound(err))
            return;
        Throw(err);
    }
    std::string tok;
    Throw(!GetToken(path, tok, err) ? err : "");
    Throw(!b.DeleteItem(root_id, item.id, tok, err) ? err : "");
    cache_.InvalidateItem(b.Scheme(), path);
}

void CloudFileSystem::MoveFile(const string& src_url, const string& dst_url,
                               optional_ptr<FileOpener>) {
    FsOpScope op(http_, FsOp::kMoveFile);
    auto& b = BackendFor(src_url);
    if (!b.CanHandle(dst_url))
        Throw("cloudfs: move across providers is not supported");

    std::string src_raw, src_path, dst_raw, dst_path, err;
    Throw(!b.ParseUrl(src_url, src_raw, src_path, err) ? err : "");
    Throw(!b.ParseUrl(dst_url, dst_raw, dst_path, err) ? err : "");
    if (src_raw != dst_raw)
        Throw("cloudfs: cross-root move not supported; source and destination must share the same "
              "storage root");

    // Resolve root (with cache)
    std::string identity, root_id;
    Throw(!CacheIdentity(b, src_url, identity, err) ? err : "");
    Throw(!RootIdFor(b, src_url, identity, src_raw, root_id, err) ? err : "");
    std::string tok;
    Throw(!GetToken(src_url, tok, err) ? err : "");

    // Decompose destination into parent path + filename
    auto last_slash = dst_path.rfind('/');
    std::string dst_name =
        (last_slash == std::string::npos) ? dst_path : dst_path.substr(last_slash + 1);
    Throw(dst_name.empty() ? "cloudfs: destination must include a filename" : "");
    std::string dst_parent_path =
        (last_slash == std::string::npos || last_slash == 0) ? "/" : dst_path.substr(0, last_slash);

    if (dst_name.empty())
        Throw("cloudfs: destination path must include a filename, not a directory path");

    CloudItem src_item, dst_parent;
    if (b.Capabilities().item_ids_are_paths) {
        // Items are named by path: nothing to ask before the move, and the
        // backend's answer says which end is missing.
        src_item.id = src_path;
        dst_parent.id = dst_parent_path;
        dst_parent.is_folder = true;
    } else {
        // Both ends from the item cache when a listing or an earlier Stat
        // left them there.
        std::string src_root;
        Throw(!ResolvePath(b, src_url, src_item, src_root, err) ? "source not found: " + err : "");
        if (!ParentFolder(b, dst_url, identity, root_id, dst_parent_path, tok, dst_parent, err)) {
            Throw(CloudError::IsNotFound(err)
                      ? "cloudfs: destination folder does not exist: " + dst_parent_path
                      : "cloudfs: cannot move to '" + dst_url + "': " + err);
        }
    }

    // Perform server-side move
    Throw(!b.MoveItem(root_id, src_item, dst_parent, dst_name, tok, err) ? err : "");

    // Cached metadata is keyed by URL.  Both ends are stale now: the source is
    // gone and the destination may have replaced an item of a different size.
    // The prefix form also covers everything beneath a moved directory.
    cache_.InvalidatePrefix(b.Scheme(), src_url);
    cache_.InvalidatePrefix(b.Scheme(), dst_url);
}

bool CloudFileSystem::ListFiles(const string& dir,
                                const std::function<void(const string&, bool)>& cb, FileOpener*) {
    FsOpScope op(http_, FsOp::kListFiles);
    auto* b = BackendForNoThrow(dir);
    if (!b)
        return false;
    CloudItem folder;
    std::string root_id, err;
    if (!ResolvePath(*b, dir, folder, root_id, err)) {
        ThrowUnlessNotFound(dir, err);
        return false;
    }
    if (!folder.is_folder)
        return false;
    std::string tok;
    if (!GetToken(dir, tok, err))
        throw IOException("cloudfs: cannot list '" + dir + "': " + err);
    // Collect first: a failure on a later page must not leave the caller with
    // a partial listing it already acted on.
    std::vector<std::pair<std::string, CloudItem>> entries;
    std::string base = dir;
    while (!base.empty() && base.back() == '/')
        base.pop_back();
    std::string cursor;
    do {
        if (!b->ListFolder(
                root_id, folder.id, tok,
                [&](const CloudItem& c) { entries.emplace_back(base + "/" + c.name, c); }, cursor,
                err))
            throw IOException("cloudfs: cannot list '" + dir + "': " + err);
    } while (!cursor.empty());
    // DuckDB asks about what it listed next (a partitioned overwrite removes
    // every file): answered from the cache, not one Stat per entry.
    RememberListed(*b, dir, root_id, entries);
    for (auto& e : entries)
        cb(e.second.name, e.second.is_folder);
    return true;
}

// ─── Glob ─────────────────────────────────────────────────────────────────────
static GlobEntry ToGlobEntry(const CloudItem& c) {
    GlobEntry e;
    e.name = c.name;
    e.id = c.id;
    e.is_folder = c.is_folder;
    return e;
}

// Fast path for "<prefix>/**/<name pattern>" on backends with a native deep
// listing: one call instead of one per folder.  Items carry their full path, so
// result URLs are built from the scheme root ("scheme://authority").
void CloudFileSystem::GlobDeepList(ICloudBackend& backend, const std::string& root_id,
                                   const std::string& folder_id, const std::string& scheme_prefix,
                                   const std::string& name_pattern, vector<OpenFileInfo>& results,
                                   const std::string& tok) {
    const std::string pfx = backend.Scheme() + "://";
    size_t auth_end = scheme_prefix.find('/', pfx.size());
    std::string scheme_base =
        (auth_end != std::string::npos) ? scheme_prefix.substr(0, auth_end) : scheme_prefix;
    std::string err;
    std::vector<std::pair<std::string, CloudItem>> listed;
    if (!backend.ListFolderRecursive(
            root_id, folder_id, tok,
            [&](const CloudItem& c) {
                if (c.path.empty())
                    return;
                listed.emplace_back(scheme_base + c.path, c);
                if (!c.is_folder && GlobMatchName(name_pattern, c.name))
                    results.emplace_back(scheme_base + c.path);
            },
            err))
        throw IOException("cloudfs: cannot list '" + scheme_prefix + "': " + err);
    RememberListed(backend, scheme_prefix, root_id, listed);
}

vector<OpenFileInfo> CloudFileSystem::Glob(const string& path, FileOpener*) {
    FsOpScope op(http_, FsOp::kGlob);
    vector<OpenFileInfo> results;
    auto* b = BackendForNoThrow(path);
    if (!b)
        return results;

    // No glob chars — just test existence
    bool has_glob = path.find_first_of("*?[") != std::string::npos;
    if (!has_glob) {
        if (ExistsAs(path, false))
            results.emplace_back(path);
        return results;
    }

    const std::string fail = "cloudfs: cannot expand '" + path + "': ";
    std::string raw_root, item_path, err;
    if (!b->ParseUrl(path, raw_root, item_path, err))
        throw IOException(fail + err);

    // Resolve root (with cache)
    std::string identity, root_id;
    if (!CacheIdentity(*b, path, identity, err) ||
        !RootIdFor(*b, path, identity, raw_root, root_id, err))
        throw IOException(fail + err);

    // Get access token
    std::string tok;
    if (!GetToken(path, tok, err))
        throw IOException(fail + err);

    // Split item_path into the folder before the first wildcard and the
    // pattern after it, which is matched one path segment at a time.
    auto star_pos = item_path.find_first_of("*?[");
    auto slash_before = item_path.rfind('/', star_pos);
    std::string static_prefix =
        (slash_before == std::string::npos) ? "/" : item_path.substr(0, slash_before);
    const auto segments = GlobSegments(
        (slash_before == std::string::npos) ? item_path : item_path.substr(slash_before + 1));
    if (segments.empty())
        return results;

    // Resolve starting folder
    CloudItem start_folder;
    if (!b->Stat(root_id, static_prefix, tok, start_folder, err)) {
        if (CloudError::IsNotFound(err))
            return results; // the folder does not exist: no matches
        throw IOException(fail + err);
    }

    // Build the result URL prefix from the original path
    auto star_pos_in_path = path.find_first_of("*?[");
    std::string scheme_url_prefix = path.substr(0, path.rfind('/', star_pos_in_path));

    // "**/<name>" (or a bare "**") only filters names, which a deep listing can do.
    const bool deep_name_only =
        segments[0] == "**" &&
        (segments.size() == 1 || (segments.size() == 2 && segments[1] != "**"));
    if (deep_name_only && b->Capabilities().supports_recursive_list) {
        GlobDeepList(*b, root_id, start_folder.id, scheme_url_prefix,
                     segments.size() == 2 ? segments[1] : "*", results, tok);
    } else {
        // With path IDs a folder's URL is known from its ID, so what each
        // listing returned can be remembered under its URL.
        const bool paths = b->Capabilities().item_ids_are_paths;
        const auto scheme_end = path.find("://");
        const auto auth_end = path.find('/', scheme_end == std::string::npos ? 0 : scheme_end + 3);
        const std::string scheme_base =
            auth_end == std::string::npos ? path : path.substr(0, auth_end);
        auto list = [&](const std::string& folder_id) {
            std::vector<GlobEntry> entries;
            std::vector<std::pair<std::string, CloudItem>> listed;
            const std::string folder_url = scheme_base + (folder_id == "/" ? "" : folder_id);
            auto add = [&](const CloudItem& c) {
                entries.push_back(ToGlobEntry(c));
                if (paths)
                    listed.emplace_back(folder_url + "/" + c.name, c);
            };
            std::string cursor;
            do {
                if (!b->ListFolder(root_id, folder_id, tok, add, cursor, err))
                    throw IOException("cloudfs: cannot list '" + scheme_url_prefix + "': " + err);
            } while (!cursor.empty());
            RememberListed(*b, path, root_id, listed);
            return entries;
        };
        for (auto& rel : GlobExpand(segments, start_folder.id, list))
            results.emplace_back(scheme_url_prefix + "/" + rel);
    }

    std::sort(results.begin(), results.end());
    results.erase(std::unique(results.begin(), results.end(),
                              [](const OpenFileInfo& a, const OpenFileInfo& b_) {
                                  return a.path == b_.path;
                              }),
                  results.end());
    return results;
}

} // namespace duckdb
