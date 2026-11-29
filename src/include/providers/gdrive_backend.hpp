#pragma once
#include "../core/cloud_backend.hpp"
#include "../core/cloud_http.hpp"

namespace duckdb {

// ─────────────────────────────────────────────────────────────────────────────
// GDriveBackend
// Scheme: gdfs://
// Auth:   OAuth2 PKCE (user) or Service Account JWT (server)
// API:    Google Drive API v3
//
// URL format:
//   gdfs://MyDrive/path/to/file.parquet           (personal drive)
//   gdfs://drive/CorpDrive/path/to/file.parquet   (Shared Drive)
//
// Key differences from Microsoft backends:
//   - No pre-authenticated download URLs: reading always goes through
//     the API with alt=media (uses auth header, no expiry issues)
//   - Google Drive does NOT support HTTP range requests on its download API.
//     ** We implement range reads via the X-Goog-Request-Params header
//        and the `alt=media` endpoint with the Range header, which IS
//        supported as of Drive API v3.
//   - Uploads use either simple upload (< 5 MB) or resumable upload sessions.
//   - Folders are just files with MIME type application/vnd.google-apps.folder
//   - Files have a unique `id`, not a path; path resolution is a tree walk.
//   - Shortcut files are transparently followed.
// ─────────────────────────────────────────────────────────────────────────────
class GDriveBackend : public ICloudBackend {
  public:
    explicit GDriveBackend(CloudHttpClient& http) : http_(http) {}

    std::string Scheme() const override { return "gdfs"; }
    std::string SecretType() const override { return "gdrive"; }
    std::string Name() const override { return "Google Drive"; }

    ProviderCapabilities Capabilities() const override {
        ProviderCapabilities caps;
        caps.supports_range_reads = true;       // via Range header on alt=media
        caps.supports_resumable_uploads = true; // resumable upload protocol
        caps.supports_server_side_copy = true;  // files.copy API
        caps.supports_recursive_list = false;   // ListFolderRecursive is optimised but items lack
                                                // c.path — GlobRecursive cannot use it yet
        caps.needs_total_size_upfront = false;
        caps.upload_chunk_alignment = 256 * 1024; // 256 KiB (Google requirement)
        caps.min_upload_chunk = 256 * 1024;
        caps.max_upload_chunk = 256 * 1024 * 1024;
        return caps;
    }

    bool ParseUrl(const std::string& url, std::string& out_root, std::string& out_path,
                  std::string& err) const override;

    bool ResolveRoot(const std::string& root, const std::string& token, std::string& out_id,
                     std::string& err) override;

    bool Stat(const std::string& root, const std::string& path, const std::string& token,
              CloudItem& out, std::string& err) override;

    int64_t ReadRange(const CloudItem& item, const std::string& root, const std::string& token,
                      int64_t off, int64_t len, char* buf, std::string& err) override;

    // GDrive does not issue pre-authenticated URLs (RefreshDownloadUrl returns false).
    // All reads go through the authenticated alt=media endpoint.
    bool RefreshDownloadUrl(const CloudItem&, const std::string&, const std::string&, std::string&,
                            std::string& err) override {
        err = "Google Drive: pre-authenticated URLs not supported; use ReadRange()";
        return false;
    }

    // Override with efficient single-query recursive list (in ancestors)
    bool ListFolderRecursive(const std::string& root, const std::string& folder_id,
                             const std::string& token,
                             const std::function<void(const CloudItem&)>& cb,
                             std::string& err) override;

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

    bool CopyItem(const std::string& root, const std::string& src_id,
                  const std::string& dst_parent_id, const std::string& dst_name,
                  const std::string& token, std::string& err) override;

    bool MoveItem(const std::string& root, const CloudItem& src_item, const CloudItem& dst_parent,
                  const std::string& dst_name, const std::string& token, std::string& err) override;

    bool AbortUpload(const CloudUploadSession& session, const std::string& token,
                     std::string& err) override;

  private:
    // Path resolution: Google Drive has no native path API.
    // We walk the tree: root → child named X → child named Y → …
    bool ResolvePathWalk(const std::string& start_folder_id,
                         const std::vector<std::string>& segments, const std::string& token,
                         CloudItem& out, std::string& err);

    // The non-trashed child of `parent_id` called `name`, if there is one.
    // Drive allows several children of a folder to share a name, so the query
    // is ordered; ResolvePathWalk() uses the same order, which is what makes
    // "overwrite the file this path resolves to" well defined.
    bool FindChildByName(const std::string& parent_id, const std::string& name,
                         const std::string& token, CloudItem& out, bool& found, std::string& err);

    // Build download URL for a given file ID
    std::string DownloadUrl(const std::string& file_id) const {
        return "https://www.googleapis.com/drive/v3/files/" + file_id +
               "?alt=media&supportsAllDrives=true";
    }

    CloudHttpClient& http_;
};

// ─────────────────────────────────────────────────────────────────────────────
// GDriveOAuthProvider
// Interactive login for Google Drive: the OAuth 2.0 flow for desktop apps with
// a loopback redirect and PKCE.  The user opens a URL in a browser, Google
// redirects back to a listener on 127.0.0.1, and the code is exchanged for
// tokens.  (Google's device flow cannot be used: it does not allow the Drive
// scope.)  Needs an OAuth client of type "Desktop app".
// ─────────────────────────────────────────────────────────────────────────────
class GDriveOAuthProvider : public OAuth2AuthBase {
  public:
    // redirect_port 0 lets the system pick a free port for the listener.
    GDriveOAuthProvider(std::string client_id, std::string client_secret, int redirect_port = 0)
        : OAuth2AuthBase("gdrive"), client_id_(std::move(client_id)),
          client_secret_(std::move(client_secret)), redirect_port_(redirect_port) {}

    // The URL the user opens to authorize.  Exposed for tests.
    static std::string BuildAuthUrl(const std::string& client_id, const std::string& redirect_uri,
                                    const std::string& state, const std::string& code_challenge);
    // PKCE S256 challenge for a verifier: BASE64URL(SHA256(verifier)), no padding.
    static std::string PkceChallenge(const std::string& code_verifier);
    // `bytes` random bytes, base64url encoded ("" if no randomness is available).
    static std::string RandomUrlToken(size_t bytes);

  protected:
    bool AcquireToken(std::string& err) override;
    bool RefreshToken(std::string& err) override;

  private:
    std::string client_id_, client_secret_;
    int redirect_port_;
    static constexpr const char* kScope = "https://www.googleapis.com/auth/drive";
    static constexpr const char* kAuthUrl = "https://accounts.google.com/o/oauth2/v2/auth";
    static constexpr const char* kTokenUrl = "https://oauth2.googleapis.com/token";
    // How long to wait for the user to finish in the browser.
    static constexpr int kAuthorizeTimeoutSeconds = 300;
};

// ─────────────────────────────────────────────────────────────────────────────
// GDriveServiceAccountAuth
// JWT-based auth for service accounts (Google ADC / key file).
// Best for server-side pipelines and CI/CD.
// ─────────────────────────────────────────────────────────────────────────────
class GDriveServiceAccountAuth : public OAuth2AuthBase {
  public:
    // key_json: contents of the service account JSON key file
    explicit GDriveServiceAccountAuth(std::string key_json);

    std::string ProviderName() const override { return "gdrive-sa"; }

  protected:
    bool AcquireToken(std::string& err) override;
    // Service account tokens cannot be refreshed; re-acquire via new JWT
    bool RefreshToken(std::string& err) override { return AcquireToken(err); }

  private:
    std::string SignJWT() const;

    std::string project_id_, client_email_, private_key_id_, private_key_;
};

} // namespace duckdb
