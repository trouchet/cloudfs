#include "providers/gdrive_backend.hpp"

#include "core/cloud_http.hpp"

#include <sstream>

namespace duckdb {

static const std::string kApiBase = "https://www.googleapis.com/drive/v3";

// A string literal in the Drive query language: single-quoted, with backslash
// and single quote escaped by a backslash.
static std::string DriveLiteral(const std::string& s) {
    std::string out = "'";
    for (char c : s) {
        if (c == '\\' || c == '\'')
            out += '\\';
        out += c;
    }
    return out + "'";
}

// URL for files.list with query `q`; every parameter is percent-encoded.
static std::string ListUrl(const std::string& q, const std::string& fields,
                           const std::string& page_token = "") {
    std::vector<std::pair<std::string, std::string>> params = {
        {"q", q},
        {"fields", fields},
        {"supportsAllDrives", "true"},
        {"includeItemsFromAllDrives", "true"},
        // Drive lets one folder hold several children with the same name, and
        // files.list has no defined order without orderBy. Fixing the order
        // makes "the file at this path" mean the same thing on every call, and
        // in particular makes a write land on the file a read would return.
        {"orderBy", "createdTime,name"},
        {"pageSize", "1000"}};
    if (!page_token.empty())
        params.push_back({"pageToken", page_token});
    return kApiBase + "/files?" + UrlUtil::BuildQuery(params);
}

static const char* const kItemFields = "files(id,name,size,mimeType,md5Checksum,modifiedTime)";
static const char* const kPageFields =
    "nextPageToken,files(id,name,size,mimeType,md5Checksum,modifiedTime)";

// URL: gdfs://MyDrive/path/to/file.parquet  or  gdfs://drive/DriveId/path
bool GDriveBackend::ParseUrl(const std::string& url, std::string& out_root, std::string& out_path,
                             std::string& err) const {
    const std::string pfx = "gdfs://";
    if (url.substr(0, pfx.size()) != pfx) {
        err = "not gdfs://";
        return false;
    }
    std::string rest = url.substr(pfx.size());
    auto slash = rest.find('/');
    out_root = (slash == std::string::npos) ? rest : rest.substr(0, slash);
    out_path = (slash == std::string::npos) ? "/" : rest.substr(slash);
    return true;
}

// root = "MyDrive" → use "root" as the folder ID (user's root)
// root = "drive/DriveId" → use shared drive ID
bool GDriveBackend::ResolveRoot(const std::string& root, const std::string& tok,
                                std::string& out_id, std::string& err) {
    if (root == "MyDrive" || root == "me" || root.empty()) {
        out_id = "root";
        return true; // "root" is the magic alias for user's root folder
    }
    // It's a shared drive ID directly
    out_id = root;
    return true;
}

bool GDriveBackend::ResolvePathWalk(const std::string& start_folder_id,
                                    const std::vector<std::string>& segments,
                                    const std::string& tok, CloudItem& out, std::string& err) {
    std::string current_id = start_folder_id;
    for (size_t i = 0; i < segments.size(); ++i) {
        const auto& seg = segments[i];
        bool is_last = (i + 1 == segments.size());

        // List children matching this name
        std::string q_url =
            ListUrl(DriveLiteral(current_id) + " in parents and name = " + DriveLiteral(seg) +
                        " and trashed = false",
                    kItemFields);
        auto resp = http_.Get(q_url, tok);
        if (!resp.ok()) {
            err = "walk failed at '" + seg + "': " + std::to_string(resp.status);
            return false;
        }

        auto files = JsonUtil::GetArray(resp.body, "files");
        if (files.empty()) {
            err = CloudError::NotFound("/" + seg);
            return false;
        }

        std::string id = JsonUtil::GetString(files[0], "id");
        std::string mime = JsonUtil::GetString(files[0], "mimeType");
        bool is_folder = (mime == "application/vnd.google-apps.folder");

        if (is_last) {
            out.id = id;
            out.name = seg;
            out.size = JsonUtil::GetInt64(files[0], "size");
            out.etag = JsonUtil::GetString(files[0], "md5Checksum");
            out.modified_time_ms = JsonUtil::GetTimestampMs(files[0], "modifiedTime");
            out.mime_type = mime;
            out.is_folder = is_folder;
        }
        current_id = id;
    }
    return true;
}

bool GDriveBackend::Stat(const std::string& root, const std::string& path, const std::string& tok,
                         CloudItem& out, std::string& err) {
    if (path == "/" || path.empty()) {
        out.id = root;
        out.name = "/";
        out.is_folder = true;
        return true;
    }
    // Split path into segments and walk
    std::vector<std::string> segs;
    std::istringstream ss(path);
    std::string seg;
    while (std::getline(ss, seg, '/'))
        if (!seg.empty())
            segs.push_back(seg);

    if (!ResolvePathWalk(root, segs, tok, out, err))
        return false;
    out.path = path;
    return true;
}

int64_t GDriveBackend::ReadRange(const CloudItem& item, const std::string&, const std::string& tok,
                                 int64_t off, int64_t len, char* buf, std::string& err) {
    return http_.ReadRange(DownloadUrl(item.id), tok, off, len, buf, err);
}

bool GDriveBackend::ListFolder(const std::string& root, const std::string& folder_id,
                               const std::string& tok,
                               const std::function<void(const CloudItem&)>& cb, std::string& cursor,
                               std::string& err) {
    // `cursor` is the nextPageToken of the previous page; the query must be
    // repeated unchanged alongside it.
    std::string url =
        ListUrl(DriveLiteral(folder_id) + " in parents and trashed = false", kPageFields, cursor);
    auto resp = http_.Get(url, tok);
    if (!resp.ok()) {
        err = "list failed " + std::to_string(resp.status);
        return false;
    }
    for (auto& j : JsonUtil::GetArray(resp.body, "files")) {
        CloudItem c;
        c.id = JsonUtil::GetString(j, "id");
        c.name = JsonUtil::GetString(j, "name");
        c.size = JsonUtil::GetInt64(j, "size");
        c.etag = JsonUtil::GetString(j, "md5Checksum");
        c.modified_time_ms = JsonUtil::GetTimestampMs(j, "modifiedTime");
        c.mime_type = JsonUtil::GetString(j, "mimeType");
        c.is_folder = (c.mime_type == "application/vnd.google-apps.folder");
        cb(c);
    }
    cursor = JsonUtil::GetString(resp.body, "nextPageToken");
    return true;
}

bool GDriveBackend::FindChildByName(const std::string& parent_id, const std::string& name,
                                    const std::string& tok, CloudItem& out, bool& found,
                                    std::string& err) {
    found = false;
    const std::string q_url =
        ListUrl(DriveLiteral(parent_id) + " in parents and name = " + DriveLiteral(name) +
                    " and trashed = false",
                kItemFields);
    auto resp = http_.Get(q_url, tok);
    if (!resp.ok()) {
        err = "lookup of '" + name + "' failed (" + resp.StatusLine() + ")";
        return false;
    }
    auto files = JsonUtil::GetArray(resp.body, "files");
    if (files.empty())
        return true; // no such child; the caller creates one

    out.id = JsonUtil::GetString(files[0], "id");
    out.name = name;
    out.size = JsonUtil::GetInt64(files[0], "size");
    out.etag = JsonUtil::GetString(files[0], "md5Checksum");
    out.mime_type = JsonUtil::GetString(files[0], "mimeType");
    out.is_folder = (out.mime_type == "application/vnd.google-apps.folder");
    found = true;
    return true;
}

bool GDriveBackend::CreateUploadSession(const std::string& root, const std::string& parent_id,
                                        const std::string& name, int64_t total_size,
                                        const std::string& tok, CloudUploadSession& out,
                                        std::string& err) {
    // Writing to a path that already exists must replace that file, the way
    // SharePoint and OneDrive do with conflictBehavior=replace and Dropbox
    // does with mode=overwrite. Drive has no such flag: POST /files always
    // creates, and a folder may hold several children with the same name, so
    // an unconditional POST leaves a duplicate behind and later reads may
    // return either copy. Look first, then update in place if it is there.
    CloudItem existing;
    bool exists = false;
    if (!FindChildByName(parent_id, name, tok, existing, exists, err))
        return false;
    if (exists && existing.is_folder) {
        err = "cannot write to '" + name + "': a folder of that name already exists";
        return false;
    }

    // Google resumable upload: initiation request
    const std::string kUploadBase = "https://www.googleapis.com/upload/drive/v3/files";
    std::string url;
    std::string body;
    if (exists) {
        // PATCH keeps the file id, so shared links and permissions survive the
        // overwrite. parents must not be sent on an update.
        url = kUploadBase + "/" + UrlUtil::Encode(existing.id) +
              "?uploadType=resumable&supportsAllDrives=true";
        body = "{\"name\":" + JsonUtil::Quote(name) + "}";
    } else {
        url = kUploadBase + "?uploadType=resumable&supportsAllDrives=true";
        body = "{\"name\":" + JsonUtil::Quote(name) + ",\"parents\":[" +
               JsonUtil::Quote(parent_id) + "]}";
    }

    HttpRequest req;
    req.method = exists ? "PATCH" : "POST";
    req.url = url;
    req.body = body;
    req.SetBearerAuth(tok);
    req.headers["Content-Type"] = "application/json";
    if (total_size > 0) {
        req.headers["X-Upload-Content-Length"] = std::to_string(total_size);
    }
    auto resp = http_.Execute(req);
    if (resp.status != 200) {
        err = std::string(exists ? "initiate overwrite failed (" : "initiate upload failed (") +
              resp.StatusLine() + ")";
        return false;
    }

    out.upload_url = resp.header("location");
    out.chunk_size_bytes = 256 * 1024 * 4; // 1 MiB (multiple of 256 KiB)
    out.total_size_bytes = total_size;
    return !out.upload_url.empty();
}

bool GDriveBackend::UploadChunk(const CloudUploadSession& s, const char* data, int64_t off,
                                int64_t sz, bool last, const std::string&, std::string& err) {
    std::unordered_map<std::string, std::string> hdrs;
    // Intermediate chunks may leave the total open ("/*"); the final chunk must
    // state it.  An empty final chunk has no byte range: "bytes */<total>".
    const int64_t total = last ? off + sz : -1;
    char cr[96];
    if (sz == 0)
        snprintf(cr, sizeof(cr), "bytes */%lld", (long long)(last ? off : 0));
    else
        snprintf(cr, sizeof(cr), "bytes %lld-%lld/%s", (long long)off, (long long)(off + sz - 1),
                 total >= 0 ? std::to_string(total).c_str() : "*");
    hdrs["Content-Range"] = cr;
    auto resp = http_.Put(s.upload_url, data, sz, hdrs);
    if (resp.status == 200 || resp.status == 201 || resp.status == 308)
        return true;
    err = "uploadChunk " + std::to_string(resp.status);
    return false;
}

bool GDriveBackend::DeleteItem(const std::string&, const std::string& id, const std::string& tok,
                               std::string& err) {
    auto resp = http_.Delete(kApiBase + "/files/" + id + "?supportsAllDrives=true", tok);
    if (resp.status != 204) {
        err = "delete failed " + std::to_string(resp.status);
        return false;
    }
    return true;
}

bool GDriveBackend::CreateFolder(const std::string&, const std::string& parent_id,
                                 const std::string& name, const std::string& tok, CloudItem& out,
                                 std::string& err) {
    // Same conflict blindness as the upload path: POST /files would happily
    // create a second folder with the same name. mkdir on an existing
    // directory should be a no-op, so hand back the one that is there.
    CloudItem existing;
    bool exists = false;
    if (!FindChildByName(parent_id, name, tok, existing, exists, err))
        return false;
    if (exists) {
        if (!existing.is_folder) {
            err = "cannot create folder '" + name + "': a file of that name already exists";
            return false;
        }
        out = existing;
        return true;
    }

    std::string url = kApiBase + "/files?supportsAllDrives=true";
    std::string body = "{\"name\":" + JsonUtil::Quote(name) +
                       ",\"mimeType\":\"application/vnd.google-apps.folder\",\"parents\":[" +
                       JsonUtil::Quote(parent_id) + "]}";
    auto resp = http_.Post(url, tok, body);
    if (!resp.ok()) {
        err = "createFolder failed (" + resp.StatusLine() + ")";
        return false;
    }
    out.id = JsonUtil::GetString(resp.body, "id");
    out.name = name;
    out.is_folder = true;
    return true;
}

bool GDriveBackend::CopyItem(const std::string&, const std::string& src_id,
                             const std::string& dst_parent_id, const std::string& dst_name,
                             const std::string& tok, std::string& err) {
    std::string url = kApiBase + "/files/" + src_id + "/copy?supportsAllDrives=true";
    std::string body = "{\"name\":" + JsonUtil::Quote(dst_name) + ",\"parents\":[" +
                       JsonUtil::Quote(dst_parent_id) + "]}";
    auto resp = http_.Post(url, tok, body);
    if (!resp.ok()) {
        err = "copy failed " + std::to_string(resp.status);
        return false;
    }
    return true;
}

bool GDriveBackend::MoveItem(const std::string&, const CloudItem& src_item,
                             const CloudItem& dst_parent, const std::string& dst_name,
                             const std::string& tok, std::string& err) {
    // Fetch current parents so we can remove ALL of them (avoids multi-parent artifacts).
    std::string meta_url =
        kApiBase + "/files/" + src_item.id + "?fields=parents&supportsAllDrives=true";
    auto meta_resp = http_.Get(meta_url, tok);
    if (!meta_resp.ok()) {
        err = "move: failed to fetch file metadata (" + std::to_string(meta_resp.status) + ")";
        return false;
    }
    std::string remove_parents;
    for (auto& parent : JsonUtil::GetStringArray(meta_resp.body, "parents"))
        remove_parents += (remove_parents.empty() ? "" : ",") + parent;

    std::string url = kApiBase + "/files/" + src_item.id + "?supportsAllDrives=true";
    if (!remove_parents.empty())
        url += "&" + UrlUtil::BuildQuery({{"removeParents", remove_parents}});
    url += "&" + UrlUtil::BuildQuery({{"addParents", dst_parent.id}});

    std::string body = "{\"name\":\"" + JsonUtil::EscapeJsonString(dst_name) + "\"}";
    auto resp = http_.Patch(url, tok, body);
    if (!resp.ok()) {
        err = "move failed (" + std::to_string(resp.status) + ")";
        return false;
    }
    return true;
}

bool GDriveBackend::AbortUpload(const CloudUploadSession& session, const std::string& tok,
                                std::string& err) {
    if (session.upload_url.empty())
        return true;
    // DELETE the resumable session URI to free server-side resources
    auto resp = http_.Delete(session.upload_url, tok);
    // 499 = session already completed/expired per Google API
    if (resp.status != 204 && resp.status != 499) {
        err = "abort upload failed (" + std::to_string(resp.status) + ")";
        return false;
    }
    return true;
}

bool GDriveBackend::ListFolderRecursive(const std::string&, const std::string& folder_id,
                                        const std::string& tok,
                                        const std::function<void(const CloudItem&)>& cb,
                                        std::string& err) {
    // Use Google Drive's `in ancestors` query: returns ALL descendants in a single paged call
    // This is O(1) API calls regardless of folder depth vs O(depth) for the default fallback.
    std::string page_token;
    do {
        std::string url = ListUrl(DriveLiteral(folder_id) + " in ancestors and trashed = false",
                                  kPageFields, page_token);

        auto resp = http_.Get(url, tok);
        if (!resp.ok()) {
            err = "list recursive failed (" + std::to_string(resp.status) + ")";
            return false;
        }
        for (auto& j : JsonUtil::GetArray(resp.body, "files")) {
            CloudItem c;
            c.id = JsonUtil::GetString(j, "id");
            c.name = JsonUtil::GetString(j, "name");
            c.size = JsonUtil::GetInt64(j, "size");
            c.etag = JsonUtil::GetString(j, "md5Checksum");
            c.modified_time_ms = JsonUtil::GetTimestampMs(j, "modifiedTime");
            c.mime_type = JsonUtil::GetString(j, "mimeType");
            c.is_folder = (c.mime_type == "application/vnd.google-apps.folder");
            cb(c);
        }
        page_token = JsonUtil::GetString(resp.body, "nextPageToken");
    } while (!page_token.empty());
    return true;
}
} // namespace duckdb
