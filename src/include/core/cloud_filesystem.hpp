#pragma once
#include "duckdb/common/file_system.hpp"
#include "duckdb/common/open_file_info.hpp"

#include "cloud_auth.hpp"
#include "cloud_backend.hpp"
#include "cloud_cache.hpp"
#include "cloud_http.hpp"
#include "cloud_secret.hpp"

#include <memory>
#include <mutex>
#include <unordered_map>

// Windows SDK defines CreateDirectory/RemoveDirectory/MoveFile as macros
// that expand to CreateDirectoryA/W etc., breaking the override declarations.
#ifdef CreateDirectory
#undef CreateDirectory
#endif
#ifdef RemoveDirectory
#undef RemoveDirectory
#endif
#ifdef MoveFile
#undef MoveFile
#endif

namespace duckdb {

class CloudFileHandle;

// ─────────────────────────────────────────────────────────────────────────────
// CloudFileSystem
//
// Single DuckDB FileSystem subclass that drives ALL cloud storage backends.
// It is registered once with DuckDB's VirtualFileSystem and delegates every
// operation to whichever ICloudBackend matches the URL scheme.
//
// To add a new provider:
//   1. Write a class that inherits ICloudBackend.
//   2. Call CloudFileSystem::RegisterBackend(make_uniq<MyBackend>()).
//   3. Done — no changes needed here.
// ─────────────────────────────────────────────────────────────────────────────
class CloudFileSystem : public FileSystem {
  public:
    // The database setting with the seconds an HTTP request may go without
    // data (CloudHttpClient::SetStallTimeout).  Registered by the extension.
    static constexpr const char* kHttpTimeoutSetting = "cloudfs_http_timeout";
    // The database setting that turns the metrics on: the HTTP requests
    // (CloudHttpClient::SetMetricsSwitch), this file system's operations and
    // its cache's lookups.
    // Registered by the extension.
    static constexpr const char* kMetricsSetting = "cloudfs_metrics";

    explicit CloudFileSystem(DatabaseInstance& db);
    ~CloudFileSystem() override;

    // ── Backend registry ──────────────────────────────────────────────────────

    // Register a new provider. Thread-safe; can be called after Load().
    void RegisterBackend(unique_ptr<ICloudBackend> backend);

    // Secret types / providers and the auth providers built from secrets.
    CloudSecretRegistry& GetSecrets() { return secrets_; }

    // List all registered scheme names.
    std::vector<std::string> RegisteredSchemes() const;

    // ── Cache access (for utility SQL functions) ──────────────────────────────
    CloudCache& GetCache() { return cache_; }
    CloudHttpClient& GetHttpClient() { return http_; }

    // ── Public helpers for table functions ──────────────────────────────
    // Find backend for a URL without throwing
    ICloudBackend* BackendForPublic(const std::string& url) { return BackendForNoThrow(url); }
    // Resolve root_id for a URL's (backend, raw_root) pair, caching the result.
    // Also returns the access token of the secret matching `url`.
    bool GetRootIdPublic(ICloudBackend* b, const std::string& url, const std::string& raw_root,
                         std::string& out_token, std::string& out_root_id, std::string& out_err) {
        std::string identity;
        return GetToken(url, out_token, out_err) && CacheIdentity(*b, url, identity, out_err) &&
               RootIdFor(*b, url, identity, raw_root, out_root_id, out_err);
    }
    bool GetTokenPublic(const std::string& url, std::string& out_token, std::string& err) {
        return GetToken(url, out_token, err);
    }
    // The item `url` names, from the item cache or a Stat (ResolvePath).
    bool ResolvePathPublic(ICloudBackend& b, const std::string& url, CloudItem& out_item,
                           std::string& out_root_id, std::string& err) {
        return ResolvePath(b, url, out_item, out_root_id, err);
    }
    // Remember what a listing returned, each item under its URL, as a Stat of
    // it would have; only when the backend's listed items are complete
    // (ProviderCapabilities::list_items_complete).  Never throws.
    void RememberListed(ICloudBackend& b, const std::string& url, const std::string& root_id,
                        const std::vector<std::pair<std::string, CloudItem>>& items) noexcept;

    // ── DuckDB FileSystem interface ───────────────────────────────────────────

    unique_ptr<FileHandle> OpenFile(const string& path, FileOpenFlags flags,
                                    optional_ptr<FileOpener> opener = nullptr) override;

    void Read(FileHandle& h, void* buf, int64_t n, idx_t loc) override;
    void Write(FileHandle& h, void* buf, int64_t n, idx_t loc) override;
    int64_t Read(FileHandle& h, void* buf, int64_t n) override;
    int64_t Write(FileHandle& h, void* buf, int64_t n) override;

    int64_t GetFileSize(FileHandle& h) override;
    timestamp_t GetLastModifiedTime(FileHandle& h) override;
    FileType GetFileType(FileHandle& h) override;
    void Truncate(FileHandle& h, int64_t size) override;
    bool Trim(FileHandle& h, idx_t off, idx_t len) override;
    void FileSync(FileHandle& h) override;

    void CreateDirectory(const string& dir, optional_ptr<FileOpener> opener = nullptr) override;
    void RemoveDirectory(const string& dir, optional_ptr<FileOpener> opener = nullptr) override;
    bool DirectoryExists(const string& dir, optional_ptr<FileOpener> opener = nullptr) override;
    bool ListFiles(const string& dir, const std::function<void(const string&, bool)>& cb,
                   FileOpener* opener = nullptr) override;
    void MoveFile(const string& src, const string& dst,
                  optional_ptr<FileOpener> opener = nullptr) override;
    // Removing a file that a handle of this file system is still writing
    // abandons that write first, as on a local disk: DuckDB removes the
    // target of a failed COPY before it destroys the handle, which would
    // otherwise complete the upload and bring the file back (#102).
    void RemoveFile(const string& f, optional_ptr<FileOpener> opener = nullptr) override;
    bool TryRemoveFile(const string& f, optional_ptr<FileOpener> opener = nullptr) override;
    bool FileExists(const string& f, optional_ptr<FileOpener> opener = nullptr) override;

    vector<OpenFileInfo> Glob(const string& path, FileOpener* opener = nullptr) override;

    bool CanHandleFile(const string& path) override;
    bool CanSeek() override { return true; }
    bool OnDiskFile(FileHandle&) override { return false; }
    void Seek(FileHandle& h, idx_t loc) override;
    idx_t SeekPosition(FileHandle& h) override;
    string GetName() const override { return "CloudFileSystem"; }
    string PathSeparator(const string&) override { return "/"; }

  private:
    // Read() and Write() without counting the call in the metrics: the
    // overloads without a location call these, so that each counts once.
    void ReadAt(CloudFileHandle& h, void* buf, int64_t n, int64_t loc);
    // After a failed range read of `h` with token `tok` and error `err`: fix
    // what the failure says is wrong (renew the token, or the download URL)
    // and say whether to read once more.  May replace `tok`.
    bool PrepareReadRetry(CloudFileHandle& h, std::string& tok, const std::string& err);
    void WriteAt(CloudFileHandle& h, void* buf, int64_t n, int64_t loc);
    // FileExists() (folder = false) and DirectoryExists() (folder = true),
    // not counted in the metrics.
    bool ExistsAs(const string& path, bool folder);

    // Find the right backend for a URL (throws if none found)
    ICloudBackend& BackendFor(const std::string& path);
    ICloudBackend* BackendForNoThrow(const std::string& path);

    // Get an access token for a URL, using the secret whose scope matches it
    bool GetToken(const std::string& url, std::string& out_token, std::string& err);

    // The namespace of `url`'s cache entries: the identity of the secret that
    // serves it (CloudSecretRegistry::ResolveIdentity).  Fails, like GetToken,
    // when no secret matches, so a cached answer is never given without one.
    bool CacheIdentity(ICloudBackend& backend, const std::string& url, std::string& out_identity,
                       std::string& err);

    // The internal ID of `raw_root` as the secret `identity` sees it (OneDrive's
    // "me" is a different drive for every account), cached per identity.
    bool RootIdFor(ICloudBackend& backend, const std::string& url, const std::string& identity,
                   const std::string& raw_root, std::string& out_root_id, std::string& err);

    // Resolve path → CloudItem.  The item cache answers unless `revalidate`
    // is set, in which case the server is asked and the cache refreshed.
    bool ResolvePath(ICloudBackend& backend, const std::string& url, CloudItem& out_item,
                     std::string& out_root_id, std::string& err, bool revalidate = false);

    // The folder that holds the item `url` names, at `parent_path` under
    // `root_id`: from the item cache under the parent's URL, or a Stat whose
    // answer is cached there.
    bool ParentFolder(ICloudBackend& backend, const std::string& url, const std::string& identity,
                      const std::string& root_id, const std::string& parent_path,
                      const std::string& token, CloudItem& out, std::string& err);

    // Ensure download URL is fresh for a CloudItem of `url`
    bool EnsureDownloadUrl(ICloudBackend& backend, const std::string& url,
                           const std::string& root_id, CloudItem& item, const std::string& token,
                           std::string& err);

  public:
    // Complete the upload of a handle opened for writing.  Called from
    // CloudFileHandle::Close(); throws if the upload fails (after aborting it).
    void FinishUpload(CloudFileHandle& h);
    // Give up on an upload: release the server-side session and local spool.
    // Never throws.
    void AbortUpload(CloudFileHandle& h) noexcept;

  private:
    // Create the upload session if it does not exist yet.  total = -1 when the
    // final size is not known.  Sets the handle's chunk size.
    void EnsureUploadSession(CloudFileHandle& h, int64_t total);
    // Send one chunk, creating the upload session first if needed.
    void UploadChunk(CloudFileHandle& h, const char* data, int64_t size, bool last);
    // Streaming: upload every full chunk currently buffered, keeping at least
    // one byte back so the final chunk can be flagged as such on close.
    void UploadFullChunks(CloudFileHandle& h);

    // Glob fast path: one deep listing, filtered by file name.
    void GlobDeepList(ICloudBackend& backend, const std::string& root_id,
                      const std::string& folder_id, const std::string& scheme_prefix,
                      const std::string& name_pattern, vector<OpenFileInfo>& results,
                      const std::string& token);

    // Handles with an upload in progress, by URL: registered when opened for
    // writing, removed when the upload is finished or aborted.
    void TrackUpload(CloudFileHandle& h);
    void UntrackUpload(CloudFileHandle& h);
    // Abort every upload in progress to `url`.  True when there was one.
    bool AbortUploadsTo(const std::string& url) noexcept;

    std::unordered_map<std::string, unique_ptr<ICloudBackend>> backends_;
    CloudSecretRegistry secrets_;
    CloudCache cache_;
    CloudHttpClient http_; // shared HTTP client (all backends may use it)
    mutable std::mutex mu_;
    std::mutex uploads_mu_;
    std::unordered_multimap<std::string, CloudFileHandle*> uploads_;
};

// ─────────────────────────────────────────────────────────────────────────────
// CloudFileHandle
// ─────────────────────────────────────────────────────────────────────────────
class CloudFileHandle : public FileHandle {
  public:
    CloudFileHandle(CloudFileSystem& fs, const std::string& path, ICloudBackend& backend,
                    const CloudItem& item, const std::string& root_id, FileOpenFlags flags);
    ~CloudFileHandle() override;
    void Close() override;

    // Read state
    int64_t file_size = 0;
    int64_t position = 0;
    std::string root_id;      // resolved root/drive/bucket ID
    std::string download_url; // pre-authenticated (may be empty)
    CloudItem item;
    FileOpenFlags open_flags;

    // ── Write state ───────────────────────────────────────────────────────────
    // Writes are sequential and uploaded as they arrive, so memory use is
    // bounded by one chunk regardless of file size:
    //
    //   streaming  bytes accumulate in write_buffer and every full chunk is
    //              sent at once; the remainder goes out as the final chunk
    //              when the handle is closed.
    //   spooling   backends that must know the total size before the first
    //              chunk (ProviderCapabilities::needs_total_size_upfront)
    //              get the bytes written to a local temporary file, which is
    //              uploaded chunk by chunk on close.
    //
    // The upload session is created lazily with the first chunk, so a handle
    // that fails early leaves nothing behind on the server.
    bool upload_active = false;   // opened for writing and not yet finalized/aborted
    bool session_created = false; // CreateUploadSession succeeded
    std::string upload_parent_id; // destination folder
    std::string upload_file_name; // destination name
    CloudUploadSession upload_session;
    int64_t chunk_size = 0;         // bytes per non-final chunk (aligned)
    std::vector<char> write_buffer; // streaming: bytes not yet uploaded
    int64_t bytes_written = 0;      // total bytes accepted by Write()
    int64_t bytes_uploaded = 0;     // bytes handed to the backend so far
    int64_t declared_size = -1;
    bool spooling = false;
    std::string spool_dir; // where to create the spool file
    std::string spool_path;
    unique_ptr<FileSystem> spool_fs;
    unique_ptr<FileHandle> spool_file;

    // Back-reference to the backend that owns this handle
    ICloudBackend& backend;
};

} // namespace duckdb
