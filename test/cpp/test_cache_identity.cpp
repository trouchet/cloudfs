// Tests that CloudFileSystem's metadata cache is keyed by the secret that
// produced each entry (issue #59): two secrets scoped to different paths under
// the same storage root ("fake://me/a" and "fake://me/b", as odfs://me does for
// two OneDrive accounts) get their own root IDs, a dropped secret is not
// bypassed by a cache hit, a replaced secret does not reuse the old entries,
// and a write drops the path for every secret.
//
// Needs a finished release build:  make release && make -C test/cpp cache

#include "duckdb/main/extension/extension_loader.hpp"

#include "core/cloud_filesystem.hpp"

#include "duckdb.hpp"

#include <iostream>
#include <map>
using namespace duckdb;

// Every URL "fake://me/<path>" lives in the root "me"; the internal root ID
// depends on whose token resolves it, as a OneDrive drive_id does.
struct FakeBackend : ICloudBackend {
    std::map<std::string, int> resolves; // token → ResolveRoot calls
    std::map<std::string, int> stats;    // root_id → Stat calls
    int deletes = 0;
    std::string Scheme() const override { return "fake"; }
    std::string SecretType() const override { return "vfs"; }
    std::string Name() const override { return "fake"; }
    ProviderCapabilities Capabilities() const override { return ProviderCapabilities(); }
    bool ParseUrl(const std::string& url, std::string& r, std::string& p,
                  std::string&) const override {
        // "fake://me/a/x.csv" → root "me", path "/a/x.csv"
        auto rest = url.substr(7);
        auto slash = rest.find('/');
        r = rest.substr(0, slash);
        p = slash == std::string::npos ? "/" : rest.substr(slash);
        return true;
    }
    bool ResolveRoot(const std::string& root, const std::string& tok, std::string& out,
                     std::string&) override {
        ++resolves[tok];
        out = root + "-drive-of-" + tok;
        return true;
    }
    bool Stat(const std::string& root_id, const std::string& path, const std::string&,
              CloudItem& out, std::string&) override {
        ++stats[root_id];
        out.id = root_id + path;
        out.name = path.substr(path.rfind('/') + 1);
        out.size = 1;
        return true;
    }
    int64_t ReadRange(const CloudItem&, const std::string&, const std::string&, int64_t, int64_t,
                      char*, std::string&) override {
        return -1;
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
        ++deletes;
        return true;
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

static void PutSecret(DatabaseInstance& db, const std::string& name, const std::string& scope,
                      const std::string& token) {
    vector<string> scopes;
    scopes.push_back(scope);
    auto secret = make_uniq<KeyValueSecret>(scopes, "vfs", "token", name);
    secret->secret_map["token"] = Value(token);
    SecretManager::Get(db).RegisterSecret(CatalogTransaction::GetSystemTransaction(db),
                                          std::move(secret), OnCreateConflict::REPLACE_ON_CONFLICT,
                                          SecretPersistType::TEMPORARY);
}

static void DropSecret(DatabaseInstance& db, const std::string& name) {
    SecretManager::Get(db).DropSecretByName(CatalogTransaction::GetSystemTransaction(db), name,
                                            OnEntryNotFound::THROW_EXCEPTION,
                                            SecretPersistType::TEMPORARY);
}

// Whether FileExists raises an error that contains `needle`.
static bool ExistsFailsWith(CloudFileSystem& cfs, const std::string& url,
                            const std::string& needle) {
    try {
        cfs.FileExists(url);
    } catch (std::exception& e) {
        std::cout << "FileExists('" << url << "') raised: " << e.what() << "\n";
        return std::string(e.what()).find(needle) != std::string::npos;
    }
    std::cout << "FileExists('" << url << "') returned\n";
    return false;
}

int main() {
    DuckDB db(nullptr);
    Connection con(db);
    auto& inst = *db.instance;
    CloudFileSystem cfs(inst);
    auto fb_u = make_uniq<FakeBackend>();
    auto* fb = fb_u.get();
    cfs.RegisterBackend(std::move(fb_u));
    // The build links cloudfs statically, so the "vfs" secret type exists; add
    // a factory for it on this test's own registry.
    cfs.GetSecrets().AddFactory(
        "vfs", "token", [](const SecretParams& p) -> std::shared_ptr<ICloudAuthProvider> {
            return std::make_shared<StaticTokenAuth>("fake", p.Get("token"));
        });
    PutSecret(inst, "a", "fake://me/a", "A");
    PutSecret(inst, "b", "fake://me/b", "B");

    { // 1. same raw root, two secrets → two root IDs (acceptance criterion 1)
        CHECK(cfs.FileExists("fake://me/a/x.csv"));
        CHECK(cfs.FileExists("fake://me/b/x.csv"));
        CHECK(fb->resolves["A"] == 1);
        CHECK(fb->resolves["B"] == 1);
        CHECK(fb->stats["me-drive-of-A"] == 1);
        CHECK(fb->stats["me-drive-of-B"] == 1);

        std::string tok, root_a, root_b, err;
        auto* b = cfs.BackendForPublic("fake://me/a/x.csv");
        CHECK(cfs.GetRootIdPublic(b, "fake://me/a/x.csv", "me", tok, root_a, err));
        CHECK(cfs.GetRootIdPublic(b, "fake://me/b/x.csv", "me", tok, root_b, err));
        CHECK(root_a == "me-drive-of-A");
        CHECK(root_b == "me-drive-of-B");
    }
    { // 2. the cache still answers for the same secret
        CHECK(cfs.FileExists("fake://me/a/x.csv"));
        CHECK(fb->stats["me-drive-of-A"] == 1);
        CHECK(fb->resolves["A"] == 1);
    }
    { // 3. DROP SECRET: a cached entry must not answer without a secret
        DropSecret(inst, "a");
        CHECK(ExistsFailsWith(cfs, "fake://me/a/x.csv", "no secret matches"));
    }
    { // 4. a recreated secret with other credentials starts from scratch
        PutSecret(inst, "a", "fake://me/a", "C");
        CHECK(cfs.FileExists("fake://me/a/x.csv"));
        CHECK(fb->resolves["C"] == 1);
        CHECK(fb->stats["me-drive-of-C"] == 1);
    }
    { // 5. a write through one secret drops the path for every secret
        PutSecret(inst, "a", "fake://me/a", "A"); // back to the first credentials
        CHECK(cfs.FileExists("fake://me/a/x.csv"));
        CHECK(fb->stats["me-drive-of-A"] == 1); // still cached under "a" with token A
        PutSecret(inst, "a", "fake://me/a", "D");
        cfs.RemoveFile("fake://me/a/x.csv");
        CHECK(fb->deletes == 1);
        PutSecret(inst, "a", "fake://me/a", "A");
        CHECK(cfs.FileExists("fake://me/a/x.csv"));
        CHECK(fb->stats["me-drive-of-A"] == 2); // asked the server again
    }
    { // 6. cloudfs_clear_cache('fake') still clears every secret's entries
        cfs.GetCache().ClearScheme("fake");
        CHECK(cfs.FileExists("fake://me/b/x.csv"));
        CHECK(fb->stats["me-drive-of-B"] == 2);
    }
    std::cout << (fails ? "FAILED" : "test_cache_identity: all checks passed") << "\n";
    return fails ? 1 : 0;
}
