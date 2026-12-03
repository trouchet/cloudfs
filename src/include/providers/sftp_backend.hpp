#pragma once
#include "../core/cloud_backend.hpp"
#include "../core/cloud_http.hpp"
#include "sftp_pool.hpp"

#include <functional>
#include <memory>

#include <libssh2.h>
#include <libssh2_sftp.h>

namespace duckdb {

// ─────────────────────────────────────────────────────────────────────────────
// SFTPBackend
// Scheme: sftp://
// Auth:   SSH private key file, SSH agent, or password
// Library: libssh2
//
// URL format:
//   sftp://user@hostname/absolute/path/to/file.parquet
//   sftp://user@hostname:2222/path/to/file.parquet   (custom port)
//   sftp://hostname/path/to/file.parquet             (user from the secret's USER)
//   sftp://ec2-user@54.123.0.1/home/ec2-user/data/*.parquet
//
// Works on any Linux/BSD VPS with sshd running — no extra software.
//
// Range reads: SFTP has no native Range concept.  We implement it via
//   libssh2_sftp_seek64() + libssh2_sftp_read() which reads from an
//   arbitrary offset without downloading the whole file.  This gives
//   O(1) random access identical to HTTP 206 Partial Content.
//
// Uploads: SFTP write is already streaming — no upload session needed.
//   We open a remote file handle, write chunks, close.  chunk_alignment=1.
//
// Concurrency: a libssh2 session must not be used by two threads at once,
//   and DuckDB reads from many threads (#94).  Each server has a pool of up to
//   kMaxConnectionsPerServer sessions (see providers/sftp_pool.hpp); every
//   operation borrows one for its whole duration.
//
// Reconnecting: a session whose connection was lost (the server restarted, a
//   NAT dropped it) is closed, and the operation runs once more on a new
//   session when running it twice is harmless (#101).  Reads, listings, stats
//   and upload chunks (the same bytes written at the same offset) are; a
//   rename is not, and is retried only when the connection was found lost
//   before the rename was sent.  A timeout is never retried.
// ─────────────────────────────────────────────────────────────────────────────

struct SSHConnection {
    libssh2_socket_t socket_fd = LIBSSH2_INVALID_SOCKET;
    LIBSSH2_SESSION* session = nullptr;
    LIBSSH2_SFTP* sftp = nullptr;
    int64_t timeout_s = 30; // cloudfs_sftp_timeout when last used
    // The session failed (the connection was lost or the server stopped
    // answering) and is closed instead of going back to the pool.
    bool broken = false;
    // Set by the operation that ran on the session; see SFTPShouldRetry.
    bool timed_out = false;
    bool committed = false;

    SSHConnection() = default;
    SSHConnection(const SSHConnection&) = delete;
    SSHConnection& operator=(const SSHConnection&) = delete;
    ~SSHConnection() { Close(); }

    bool IsValid() const { return session && sftp && !broken; }
    void Close();
    void Abandon();
};

class SFTPBackend : public ICloudBackend {
  public:
    // SET cloudfs_sftp_timeout: seconds a connection may wait for the server,
    // connecting included, before the operation fails (#104).
    static constexpr const char* kTimeoutSetting = "cloudfs_sftp_timeout";
    static constexpr int64_t kDefaultTimeoutS = 30;
    // Sessions open at once per server, user and port.
    static constexpr size_t kMaxConnectionsPerServer = 4;

    // timeout_s returns the current cloudfs_sftp_timeout; it is read every
    // time a connection is used.
    explicit SFTPBackend(std::function<int64_t()> timeout_s = nullptr)
        : timeout_s_(std::move(timeout_s)), pool_(kMaxConnectionsPerServer) {}
    ~SFTPBackend() override = default;

    std::string Scheme() const override { return "sftp"; }
    std::string SecretType() const override { return "sftp"; }
    std::string Name() const override { return "SFTP"; }

    ProviderCapabilities Capabilities() const override {
        ProviderCapabilities caps;
        caps.supports_recursive_list = false;
        caps.needs_total_size_upfront = false;
        caps.upload_chunk_alignment = 1;
        caps.min_upload_chunk = 1;
        caps.max_upload_chunk = 32 * 1024 * 1024;
        return caps;
    }

    // sftp://[user@]host[:port]/path  →  root="[user@]host[:port]"  path="/path"
    bool ParseUrl(const std::string& url, std::string& out_root, std::string& out_path,
                  std::string& err) const override;

    // The root stays as written; WithConnection() completes it with the secret.
    bool ResolveRoot(const std::string& root, const std::string&, std::string& out_id,
                     std::string& err) override {
        out_id = root;
        return true;
    }

    bool Stat(const std::string& root, const std::string& path, const std::string& token,
              CloudItem& out, std::string& err) override;

    int64_t ReadRange(const CloudItem& item, const std::string& root, const std::string& token,
                      int64_t off, int64_t len, char* buf, std::string& err) override;

    bool ListFolder(const std::string& root, const std::string& folder_id, const std::string& token,
                    const std::function<void(const CloudItem&)>& cb, std::string& cursor,
                    std::string& err) override;

    bool CreateUploadSession(const std::string& root, const std::string& parent_id,
                             const std::string& name, int64_t total_size, const std::string& token,
                             CloudUploadSession& out, std::string& err) override;

    bool UploadChunk(const CloudUploadSession& s, const char* data, int64_t off, int64_t size,
                     bool last, const std::string& token, std::string& err) override;

    bool DeleteItem(const std::string& root, const std::string& id, const std::string& token,
                    std::string& err) override;

    bool CreateFolder(const std::string& root, const std::string& parent_id,
                      const std::string& name, const std::string& token, CloudItem& out,
                      std::string& err) override;

    bool MoveItem(const std::string& root, const CloudItem& src_item, const CloudItem& dst_parent,
                  const std::string& dst_name, const std::string& token, std::string& err) override;

    bool AbortUpload(const CloudUploadSession& session, const std::string& token,
                     std::string& err) override;

  private:
    // Runs `op` on a session for a root ("[user@]host[:port]") and a
    // credential (an SFTPCredential joined into a string), borrowed from the
    // pool or opened for it; and once more on a new session when the first
    // one broke and SFTPShouldRetry allows it.  `op` sets the session's
    // `committed` before sending a request that must not be sent twice.
    bool WithConnection(const std::string& root, const std::string& token, std::string& err,
                        const std::function<bool(SSHConnection&, std::string&)>& op);

    std::function<int64_t()> timeout_s_;
    // Keyed by user@host:port; the credential selects the generation.
    SFTPSessionPool<SSHConnection> pool_;
};

// ─────────────────────────────────────────────────────────────────────────────
// SFTPAuth
// Hands the backend the secret's options, an SFTPCredential joined into one
// string (see providers/sftp_util.hpp).
// ─────────────────────────────────────────────────────────────────────────────
class SFTPAuth : public ICloudAuthProvider {
  public:
    explicit SFTPAuth(std::string auth_string) : auth_(std::move(auth_string)) {}

    bool GetAccessToken(std::string& out, std::string& err) override {
        out = auth_;
        return !auth_.empty();
    }
    std::string ProviderName() const override { return "sftp"; }

  private:
    std::string auth_;
};

} // namespace duckdb
