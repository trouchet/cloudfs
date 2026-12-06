// Tests that listings feed CloudFileSystem's metadata cache (issue #203): what
// a listing returned is answered from the cache, without a Stat per entry,
// when the backend says its listed items are complete; writes still drop what
// they change; and MoveFile and OpenFile for writing resolve what they need
// through the cache too.
//
// Needs a finished release build:  make release && make -C test/cpp cache

#include "duckdb/main/extension/extension_loader.hpp"

#include "core/cloud_filesystem.hpp"

#include "duckdb.hpp"

#include <iostream>
#include <map>
#include <set>
using namespace duckdb;

// A tree under "fake://me": folders and files by path, listed 1000 entries a
// page as the VFS agent does.  Item IDs are paths, as on the agent.
struct TreeBackend : ICloudBackend {
    bool complete = true; // Capabilities().list_items_complete
    bool paths = true;    // Capabilities().item_ids_are_paths
    std::set<std::string> folders = {"/"};
    std::map<std::string, int64_t> files; // path → size
    int stats = 0, lists = 0, deletes = 0, moves = 0, uploads = 0;

    std::string Scheme() const override { return "fake"; }
    std::string SecretType() const override { return "vfs"; }
    std::string Name() const override { return "fake"; }
    ProviderCapabilities Capabilities() const override {
        ProviderCapabilities caps;
        caps.list_items_complete = complete;
        caps.item_ids_are_paths = paths;
        return caps;
    }
    bool ParseUrl(const std::string& url, std::string& r, std::string& p,
                  std::string&) const override {
        auto rest = url.substr(7); // "fake://"
        auto slash = rest.find('/');
        r = rest.substr(0, slash);
        p = slash == std::string::npos ? "/" : rest.substr(slash);
        // The agent cleans paths: "/dir/" is the folder "/dir".
        while (p.size() > 1 && p.back() == '/')
            p.pop_back();
        return true;
    }
    bool ResolveRoot(const std::string& root, const std::string&, std::string& out,
                     std::string&) override {
        out = root;
        return true;
    }
    static std::string Join(const std::string& folder, const std::string& name) {
        return folder == "/" ? "/" + name : folder + "/" + name;
    }
    static std::string Parent(const std::string& path) {
        auto slash = path.rfind('/');
        return slash == 0 ? "/" : path.substr(0, slash);
    }
    CloudItem ItemOf(const std::string& path) const {
        CloudItem c;
        c.id = path;
        c.path = path;
        c.name = path == "/" ? "" : path.substr(path.rfind('/') + 1);
        c.is_folder = folders.count(path) > 0;
        c.size = c.is_folder ? 0 : files.at(path);
        c.etag = "e";
        c.modified_time_ms = 1;
        return c;
    }
    bool Stat(const std::string&, const std::string& path, const std::string&, CloudItem& out,
              std::string& err) override {
        ++stats;
        if (!folders.count(path) && !files.count(path)) {
            err = CloudError::NotFound(path);
            return false;
        }
        out = ItemOf(path);
        return true;
    }
    int64_t ReadRange(const CloudItem&, const std::string&, const std::string&, int64_t, int64_t,
                      char*, std::string&) override {
        return -1;
    }
    bool ListFolder(const std::string&, const std::string& folder_id, const std::string&,
                    const std::function<void(const CloudItem&)>& cb, std::string& cursor,
                    std::string& err) override {
        ++lists;
        if (!folders.count(folder_id)) {
            err = CloudError::NotFound(folder_id);
            return false;
        }
        std::vector<std::string> children;
        for (auto& f : folders)
            if (f != "/" && Parent(f) == folder_id)
                children.push_back(f);
        for (auto& f : files)
            if (Parent(f.first) == folder_id)
                children.push_back(f.first);
        size_t start = cursor.empty() ? 0 : std::stoul(cursor);
        size_t end = std::min(children.size(), start + 1000);
        for (size_t i = start; i < end; ++i)
            cb(ItemOf(children[i]));
        cursor = end < children.size() ? std::to_string(end) : "";
        return true;
    }
    bool CreateUploadSession(const std::string&, const std::string& parent_id,
                             const std::string& name, int64_t, const std::string&,
                             CloudUploadSession& out, std::string&) override {
        out.item_id = Join(parent_id, name);
        out.chunk_size_bytes = 1 << 20;
        return true;
    }
    bool UploadChunk(const CloudUploadSession& s, const char*, int64_t off, int64_t size, bool last,
                     const std::string&, std::string&) override {
        if (last) {
            files[s.item_id] = off + size;
            ++uploads;
        }
        return true;
    }
    bool DeleteItem(const std::string&, const std::string& id, const std::string&,
                    std::string& err) override {
        ++deletes;
        if (!files.erase(id) && !folders.erase(id)) {
            err = CloudError::NotFound(id);
            return false;
        }
        return true;
    }
    bool CreateFolder(const std::string&, const std::string&, const std::string&,
                      const std::string&, CloudItem&, std::string&) override {
        return false;
    }
    bool MoveItem(const std::string&, const CloudItem& src, const CloudItem& dst_parent,
                  const std::string& dst_name, const std::string&, std::string& err) override {
        ++moves;
        if (!files.count(src.id)) {
            err = "not found";
            return false;
        }
        if (!folders.count(dst_parent.id)) {
            err = "destination folder not found";
            return false;
        }
        files[Join(dst_parent.id, dst_name)] = files[src.id];
        files.erase(src.id);
        return true;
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

static void PutSecret(DatabaseInstance& db) {
    vector<string> scopes;
    scopes.push_back("fake://me");
    auto secret = make_uniq<KeyValueSecret>(scopes, "vfs", "token", "s");
    secret->secret_map["token"] = Value("T");
    SecretManager::Get(db).RegisterSecret(CatalogTransaction::GetSystemTransaction(db),
                                          std::move(secret), OnCreateConflict::REPLACE_ON_CONFLICT,
                                          SecretPersistType::TEMPORARY);
}

// A CloudFileSystem over a fresh TreeBackend; `tree` points at the backend.
struct Fs {
    unique_ptr<CloudFileSystem> cfs;
    TreeBackend* tree;
    explicit Fs(DatabaseInstance& db) : cfs(make_uniq<CloudFileSystem>(db)) {
        auto b = make_uniq<TreeBackend>();
        tree = b.get();
        cfs->RegisterBackend(std::move(b));
        cfs->GetSecrets().AddFactory(
            "vfs", "token", [](const SecretParams& p) -> std::shared_ptr<ICloudAuthProvider> {
                return std::make_shared<StaticTokenAuth>("fake", p.Get("token"));
            });
    }
};

static std::string FileUrl(int i) {
    return "fake://me/dir/f" + std::to_string(i);
}

static size_t ListCount(CloudFileSystem& cfs, const std::string& url) {
    size_t n = 0;
    cfs.ListFiles(url, [&](const string&, bool) { ++n; });
    return n;
}

// The message of what `f` throws, or "" if it does not throw.
template <typename F> static std::string Raised(F f) {
    try {
        f();
    } catch (std::exception& e) {
        std::string msg = e.what();
        return msg;
    }
    return "";
}

int main() {
    DuckDB db(nullptr);
    Connection con(db);
    auto& inst = *db.instance;
    PutSecret(inst);
    const int n = 1500; // two pages of the listing

    { // 1. A listing answers existence and removal of every entry: no Stat per file
        Fs fs(inst);
        auto& t = *fs.tree;
        t.folders.insert("/dir");
        for (int i = 0; i < n; ++i)
            t.files["/dir/f" + std::to_string(i)] = i;
        CHECK(ListCount(*fs.cfs, "fake://me/dir") == (size_t)n);
        CHECK(t.lists == 2); // ceil(1500 / 1000) pages
        CHECK(t.stats == 1); // the folder itself
        for (int i = 0; i < n; ++i)
            CHECK(fs.cfs->FileExists(FileUrl(i)));
        CHECK(t.stats == 1);
        for (int i = 0; i < n; ++i)
            fs.cfs->RemoveFile(FileUrl(i));
        CHECK(t.deletes == n);
        CHECK(t.stats == 1);
        // A removed file is asked about again, and is gone.
        CHECK(!fs.cfs->FileExists(FileUrl(0)));
        CHECK(t.stats == 2);
    }
    { // 2. A trailing slash on the listed folder gives the same URLs
        Fs fs(inst);
        auto& t = *fs.tree;
        t.folders.insert("/dir");
        t.files["/dir/f0"] = 5;
        ListCount(*fs.cfs, "fake://me/dir/");
        const int before = t.stats;
        CHECK(fs.cfs->FileExists(FileUrl(0)));
        CHECK(t.stats == before);
    }
    { // 3. A backend whose listed items are not complete keeps asking per file
        Fs fs(inst);
        auto& t = *fs.tree;
        t.complete = false;
        t.folders.insert("/dir");
        for (int i = 0; i < 10; ++i)
            t.files["/dir/f" + std::to_string(i)] = i;
        ListCount(*fs.cfs, "fake://me/dir");
        for (int i = 0; i < 10; ++i)
            CHECK(fs.cfs->FileExists(FileUrl(i)));
        CHECK(t.stats == 1 + 10);
    }
    { // 4. A write after a listing is seen: the new file and the overwritten size
        Fs fs(inst);
        auto& t = *fs.tree;
        t.folders.insert("/dir");
        t.files["/dir/f0"] = 5;
        ListCount(*fs.cfs, "fake://me/dir");
        {
            auto h = fs.cfs->OpenFile(FileUrl(0), FileFlags::FILE_FLAGS_WRITE |
                                                      FileFlags::FILE_FLAGS_FILE_CREATE_NEW);
            char data[7] = {0};
            h->Write(data, 7);
            h->Close();
        }
        CHECK(t.uploads == 1);
        CHECK(t.files["/dir/f0"] == 7);
        auto stats_before = t.stats;
        CHECK(fs.cfs->FileExists(FileUrl(0)));
        CHECK(t.stats == stats_before + 1); // the upload dropped the listed entry
    }
    { // 5. OpenFile for writing finds a listed parent folder in the cache
        Fs fs(inst);
        auto& t = *fs.tree;
        t.folders.insert("/dir");
        ListCount(*fs.cfs, "fake://me"); // lists /dir
        const int before = t.stats;
        {
            auto h = fs.cfs->OpenFile("fake://me/dir/new.csv",
                                      FileFlags::FILE_FLAGS_WRITE |
                                          FileFlags::FILE_FLAGS_FILE_CREATE_NEW);
            h->Close();
        }
        CHECK(t.stats == before);
        CHECK(t.files.count("/dir/new.csv") == 1);
        // A missing parent is still reported as such.
        auto msg = Raised([&]() {
            fs.cfs->OpenFile("fake://me/nope/x.csv",
                             FileFlags::FILE_FLAGS_WRITE | FileFlags::FILE_FLAGS_FILE_CREATE_NEW);
        });
        CHECK(msg.find("parent folder does not exist") != std::string::npos);
    }
    { // 6. MoveFile needs no Stat when item IDs are paths, and drops both ends
        Fs fs(inst);
        auto& t = *fs.tree;
        t.folders.insert("/dir");
        t.folders.insert("/dir2");
        t.files["/dir/f0"] = 3;
        fs.cfs->MoveFile(FileUrl(0), "fake://me/dir2/g");
        CHECK(t.moves == 1);
        CHECK(t.stats == 0);
        CHECK(t.files.count("/dir2/g") == 1);
        CHECK(!fs.cfs->FileExists(FileUrl(0)));
        CHECK(fs.cfs->FileExists("fake://me/dir2/g"));
        // The agent's answer still says what is missing.
        auto msg = Raised([&]() { fs.cfs->MoveFile(FileUrl(9), "fake://me/dir2/h"); });
        CHECK(msg.find("not found") != std::string::npos);
        msg = Raised([&]() { fs.cfs->MoveFile("fake://me/dir2/g", "fake://me/nope/h"); });
        CHECK(msg.find("destination folder") != std::string::npos);
    }
    { // 7. Without path IDs, MoveFile resolves both ends through the cache
        Fs fs(inst);
        auto& t = *fs.tree;
        t.paths = false;
        t.folders.insert("/dir");
        t.folders.insert("/dir2");
        t.files["/dir/f0"] = 3;
        ListCount(*fs.cfs, "fake://me");     // lists /dir and /dir2
        ListCount(*fs.cfs, "fake://me/dir"); // lists /dir/f0
        const int before = t.stats;
        fs.cfs->MoveFile(FileUrl(0), "fake://me/dir2/g");
        CHECK(t.moves == 1);
        CHECK(t.stats == before);
    }
    std::cout << (fails ? "FAILED" : "test_cache_listing: all checks passed") << "\n";
    return fails ? 1 : 0;
}
