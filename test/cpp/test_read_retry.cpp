// Tests for what CloudFileSystem does when a range read fails (#58):
//
//   401            the token is renewed (ICloudAuthProvider::Reauthenticate)
//                  and the read is tried again with the new one; a token that
//                  cannot change (a fixed TOKEN) is not tried again
//   403 / 410 on   the pre-authenticated download URL has expired: a new one
//   a download URL is asked for and the read is tried again
//   404            not tried again: the file is gone
//   403 via the    not tried again: the credentials lack permission, and
//   API            asking again changes nothing
//
// Driven through an in-memory backend that answers by access token, and real
// HTTP servers (scripted_server.hpp) for the download URLs.
//
// Needs a finished release build:  make release && make -C test/cpp read

#include "duckdb/main/extension/extension_loader.hpp"

#include "core/cloud_filesystem.hpp"

#include "duckdb.hpp"
#include "scripted_server.hpp"

#include <cstring>
#include <iostream>
using namespace duckdb;

static const std::string kData = "0123456789";

// An OAuth provider whose tokens are "oauth-1", "oauth-2", ...: each refresh
// hands out the next one.  The token in hand is valid for an hour, so only a
// forced renewal (Reauthenticate) replaces it.
struct CountingOAuth : OAuth2AuthBase {
    int refreshes = 0;
    CountingOAuth() : OAuth2AuthBase("counting") {
        token_.SetFromResponse("oauth-1", "refresh", 3600);
    }
    bool AcquireToken(std::string& err) override {
        err = "interactive login is not possible in a test";
        return false;
    }
    bool RefreshToken(std::string&) override {
        ++refreshes;
        token_.SetFromResponse("oauth-" + std::to_string(refreshes + 1), "refresh", 3600);
        return true;
    }
};

struct FakeBackend : ICloudBackend {
    // Token-authenticated reads (backend ReadRange), in order.
    std::vector<std::string> reads;
    int url_refreshes = 0;
    std::string first_url, renewed_url;

    std::string Scheme() const override { return "fake"; }
    std::string SecretType() const override { return "vfs"; }
    std::string Name() const override { return "fake"; }
    ProviderCapabilities Capabilities() const override { return ProviderCapabilities(); }
    bool ParseUrl(const std::string& url, std::string& r, std::string& p,
                  std::string&) const override {
        r = "r";
        p = url.substr(7);
        return true;
    }
    bool Stat(const std::string&, const std::string& path, const std::string&, CloudItem& out,
              std::string&) override {
        out.id = path;
        out.path = path;
        out.name = path.substr(path.rfind('/') + 1);
        out.size = (int64_t)kData.size();
        if (out.name.rfind("url-", 0) == 0)
            out.download_url = first_url;
        return true;
    }
    // A file's name says how it answers: "ok", "gone" (404), "denied" (403);
    // any of them answers 401 to a token the server no longer accepts.
    int64_t ReadRange(const CloudItem& item, const std::string&, const std::string& tok,
                      int64_t off, int64_t len, char* buf, std::string& err) override {
        reads.push_back(tok);
        if (tok == "oauth-1" || tok == "fixed") {
            err = "ReadRange HTTP 401";
            return -1;
        }
        if (item.name == "gone.bin") {
            err = "ReadRange HTTP 404";
            return -1;
        }
        if (item.name == "denied.bin") {
            err = "ReadRange HTTP 403";
            return -1;
        }
        std::memcpy(buf, kData.data() + off, (size_t)len);
        return len;
    }
    bool RefreshDownloadUrl(const CloudItem&, const std::string&, const std::string&,
                            std::string& out_url, std::string&) override {
        ++url_refreshes;
        out_url = renewed_url;
        return !out_url.empty();
    }
    bool ListFolder(const std::string&, const std::string&, const std::string&,
                    const std::function<void(const CloudItem&)>&, std::string&,
                    std::string&) override {
        return true;
    }
    bool CreateUploadSession(const std::string&, const std::string&, const std::string&, int64_t,
                             const std::string&, CloudUploadSession&, std::string&) override {
        return false;
    }
    bool UploadChunk(const CloudUploadSession&, const char*, int64_t, int64_t, bool,
                     const std::string&, std::string&) override {
        return false;
    }
    bool DeleteItem(const std::string&, const std::string&, const std::string&,
                    std::string&) override {
        return false;
    }
    bool CreateFolder(const std::string&, const std::string&, const std::string&,
                      const std::string&, CloudItem&, std::string&) override {
        return false;
    }
};

static int fails = 0;
#define CHECK(c)                                                   \
    do {                                                           \
        if (!(c)) {                                                \
            ++fails;                                               \
            std::cout << "FAIL line " << __LINE__ << ": " #c "\n"; \
        }                                                          \
    } while (0)

// Reads the whole file; the error message, or "" on success with the right bytes.
static std::string ReadAll(CloudFileSystem& cfs, const std::string& url) {
    try {
        auto h = cfs.OpenFile(url, FileFlags::FILE_FLAGS_READ);
        std::string buf(kData.size(), '\0');
        cfs.Read(*h, &buf[0], (int64_t)buf.size(), 0);
        return buf == kData ? "" : "wrong bytes: " + buf;
    } catch (std::exception& e) {
        const std::string message = e.what();
        return message;
    }
}

static void AddSecret(DatabaseInstance& db, const std::string& name, const std::string& scope,
                      const std::string& kind) {
    auto secret = make_uniq<KeyValueSecret>(vector<string>{scope}, "vfs", "token", name);
    secret->secret_map["token"] = Value(kind);
    SecretManager::Get(db).RegisterSecret(CatalogTransaction::GetSystemTransaction(db),
                                          std::move(secret), OnCreateConflict::ERROR_ON_CONFLICT,
                                          SecretPersistType::TEMPORARY);
}

int main() {
    DuckDB db(nullptr);
    Connection con(db);
    auto cfs_u = make_uniq<CloudFileSystem>(*db.instance);
    auto& cfs = *cfs_u;
    auto fb_u = make_uniq<FakeBackend>();
    auto& fb = *fb_u;
    cfs.RegisterBackend(std::move(fb_u));

    // fake://oauth/... is served by a renewable OAuth token, fake://fixed/...
    // by a fixed one.
    std::shared_ptr<CountingOAuth> oauth = std::make_shared<CountingOAuth>();
    AddSecret(*db.instance, "o", "fake://oauth/", "oauth");
    AddSecret(*db.instance, "f", "fake://fixed/", "fixed");
    cfs.GetSecrets().AddFactory(
        "vfs", "token", [oauth](const SecretParams& p) -> std::shared_ptr<ICloudAuthProvider> {
            if (p.Get("token") == "oauth")
                return oauth;
            return std::make_shared<StaticTokenAuth>("fake", p.Get("token"));
        });

    { // 1. 401: the token is renewed and the read tried again with the new one
        std::string err = ReadAll(cfs, "fake://oauth/ok.bin");
        CHECK(err.empty());
        if (!err.empty())
            std::cout << "  " << err << "\n";
        CHECK(oauth->refreshes == 1);
        CHECK(fb.reads.size() == 2);
        CHECK(fb.reads.size() == 2 && fb.reads[0] == "oauth-1" && fb.reads[1] == "oauth-2");
        // The renewed token is the one used from now on.
        fb.reads.clear();
        CHECK(ReadAll(cfs, "fake://oauth/ok.bin").empty());
        CHECK(fb.reads.size() == 1 && fb.reads[0] == "oauth-2");
        CHECK(oauth->refreshes == 1);
    }
    { // 2. 401 with a token that cannot be renewed: one attempt, the 401 reported
        fb.reads.clear();
        std::string err = ReadAll(cfs, "fake://fixed/ok.bin");
        CHECK(err.find("HTTP 401") != std::string::npos);
        CHECK(fb.reads.size() == 1);
    }
    { // 3. 404: not tried again
        fb.reads.clear();
        const int refreshes = oauth->refreshes;
        std::string err = ReadAll(cfs, "fake://oauth/gone.bin");
        CHECK(err.find("was removed while being read") != std::string::npos);
        CHECK(fb.reads.size() == 1);
        CHECK(oauth->refreshes == refreshes);
    }
    { // 4. 403 through the API: the credentials lack permission; not tried again
        fb.reads.clear();
        std::string err = ReadAll(cfs, "fake://oauth/denied.bin");
        CHECK(err.find("HTTP 403") != std::string::npos);
        CHECK(fb.reads.size() == 1);
    }
    // 5. 403 and 410 from an expired download URL: a new URL, one more attempt.
    for (int status : {403, 410}) {
        ScriptedServer expired({Response(status, "", "expired")});
        ScriptedServer fresh({Response(206, "Content-Range: bytes 0-9/10\r\n", kData)});
        fb.first_url = expired.Url();
        fb.renewed_url = fresh.Url();
        fb.url_refreshes = 0;
        fb.reads.clear();
        std::string err = ReadAll(cfs, "fake://oauth/url-" + std::to_string(status) + ".bin");
        CHECK(err.empty());
        if (!err.empty())
            std::cout << "  " << status << ": " << err << "\n";
        CHECK(expired.Requests() == 1);
        CHECK(fb.url_refreshes == 1);
        CHECK(fresh.Requests() == 1);
    }
    { // 6. 404 from a download URL: the file is gone; no new URL, no retry
        ScriptedServer gone({Response(404, "", "")});
        ScriptedServer fresh({Response(206, "Content-Range: bytes 0-9/10\r\n", kData)});
        fb.first_url = gone.Url();
        fb.renewed_url = fresh.Url();
        fb.url_refreshes = 0;
        std::string err = ReadAll(cfs, "fake://oauth/url-404.bin");
        CHECK(err.find("was removed while being read") != std::string::npos);
        CHECK(gone.Requests() == 1);
        CHECK(fb.url_refreshes == 0);
        CHECK(fresh.Requests() == 0);
    }
    { // 7. Reauthenticate() renews even a token that has not expired
        CountingOAuth auth;
        std::string tok, err;
        CHECK(auth.GetAccessToken(tok, err) && tok == "oauth-1");
        CHECK(auth.Reauthenticate(err));
        CHECK(auth.GetAccessToken(tok, err) && tok == "oauth-2");
        CHECK(auth.refreshes == 1);
    }
    std::cout << (fails ? "FAILED" : "test_read_retry: all checks passed") << "\n";
    return fails ? 1 : 0;
}
