#include "providers/vfs_backend.hpp"

#include "core/cloud_http.hpp"

namespace duckdb {

// "<what> failed (<status>): <agent message>".  The agent answers errors with a
// one-line plain-text reason (http.Error), which is what the user needs to see.
static std::string AgentError(const std::string& what, const HttpResponse& resp) {
    std::string msg = what + " failed (" + resp.StatusLine() + ")";
    std::string reason = resp.body.substr(0, 200);
    while (!reason.empty() &&
           (reason.back() == '\n' || reason.back() == '\r' || reason.back() == ' '))
        reason.pop_back();
    if (!reason.empty())
        msg += ": " + reason;
    return msg;
}

// ─── Requests ─────────────────────────────────────────────────────────────────
HttpResponse VFSBackend::Send(HttpRequest req, const std::string& credential) {
    const auto cred = VFSCredential::Split(credential);
    req.SetBearerAuth(cred.token);
    req.ca_info = cred.ca_cert;
    auto resp = http_.Execute(req);
    if (resp.status == 0 && resp.error.find("certificate") != std::string::npos)
        resp.error +=
            cred.ca_cert.empty()
                ? "; if the agent's certificate is self-signed or from a private CA, "
                  "give the vfs secret CA_CERT '<path to its PEM>'"
                : "; the agent's certificate is not signed by CA_CERT '" + cred.ca_cert + "'";
    return resp;
}

static HttpRequest Request(const std::string& method, const std::string& url,
                           const std::string& json_body = "") {
    HttpRequest r;
    r.method = method;
    r.url = url;
    if (!json_body.empty()) {
        r.body = json_body;
        r.headers["Content-Type"] = "application/json";
    }
    return r;
}

// ─── URL parsing ──────────────────────────────────────────────────────────────
bool VFSBackend::ParseUrl(const std::string& url, std::string& out_root, std::string& out_path,
                          std::string& err) const {
    bool tls = (url.substr(0, 10) == "vfs+tls://");
    const std::string pfx = tls ? "vfs+tls://" : "vfs://";
    if (url.substr(0, pfx.size()) != pfx) {
        err = "not vfs://";
        return false;
    }

    std::string rest = url.substr(pfx.size()); // "host:port/path"
    auto slash = rest.find('/');
    std::string authority = (slash == std::string::npos) ? rest : rest.substr(0, slash);
    out_path = (slash == std::string::npos) ? "/" : rest.substr(slash);
    out_root = (tls ? "https://" : "http://") + authority;
    return true;
}

// ─── Item parsing ─────────────────────────────────────────────────────────────
CloudItem VFSBackend::ParseItem(const std::string& json) const {
    CloudItem c;
    c.id = JsonUtil::GetString(json, "path");
    c.path = c.id;
    c.name = JsonUtil::GetString(json, "name");
    c.size = JsonUtil::GetInt64(json, "size");
    c.etag = JsonUtil::GetString(json, "etag");
    c.is_folder = JsonUtil::GetBool(json, "is_dir");
    c.modified_time_ms = JsonUtil::GetInt64(json, "mtime_ms");
    return c;
}

// ─── Stat ─────────────────────────────────────────────────────────────────────
bool VFSBackend::Stat(const std::string& root, const std::string& path, const std::string& token,
                      CloudItem& out, std::string& err) {
    std::string url = root + "/v1/stat?" + UrlUtil::BuildQuery({{"path", path}});
    auto resp = Send(Request("GET", url), token);
    if (resp.status == 404) {
        err = CloudError::NotFound(path);
        return false;
    }
    if (!resp.ok()) {
        err = "stat failed (" + resp.StatusLine() + ")";
        return false;
    }
    out = ParseItem(resp.body);
    return true;
}

// ─── ReadRange ────────────────────────────────────────────────────────────────
int64_t VFSBackend::ReadRange(const CloudItem& item, const std::string& root,
                              const std::string& token, int64_t off, int64_t len, char* buf,
                              std::string& err) {
    std::string url = root + "/v1/read?" + UrlUtil::BuildQuery({{"path", item.path}});
    const auto cred = VFSCredential::Split(token);
    return http_.ReadRange(url, cred.token, off, len, buf, err, CloudRetryPolicy(), cred.ca_cert);
}

// ─── ListFolder ───────────────────────────────────────────────────────────────
bool VFSBackend::ListFolder(const std::string& root, const std::string& folder_id,
                            const std::string& token,
                            const std::function<void(const CloudItem&)>& cb, std::string& cursor,
                            std::string& err) {
    std::vector<std::pair<std::string, std::string>> params = {{"path", folder_id}};
    if (!cursor.empty())
        params.push_back({"cursor", cursor});
    std::string url = root + "/v1/list?" + UrlUtil::BuildQuery(params);

    auto resp = Send(Request("GET", url), token);
    if (!resp.ok()) {
        err = AgentError("list", resp);
        return false;
    }

    for (auto& j : JsonUtil::GetArray(resp.body, "items"))
        cb(ParseItem(j));
    cursor = JsonUtil::GetString(resp.body, "next_cursor");
    return true;
}

// ─── Upload session ───────────────────────────────────────────────────────────
bool VFSBackend::CreateUploadSession(const std::string& root, const std::string& parent_id,
                                     const std::string& name, int64_t total_size,
                                     const std::string& token, CloudUploadSession& out,
                                     std::string& err) {
    std::string path = parent_id + "/" + name;
    std::string body = JsonUtil::MakeObject({{"path", path}, {"size", std::to_string(total_size)}});
    auto resp = Send(Request("POST", root + "/v1/upload/start", body), token);
    if (!resp.ok()) {
        err = AgentError("upload start", resp);
        return false;
    }
    out.upload_url = root; // agent base URL
    out.item_id = JsonUtil::GetString(resp.body, "session_id");
    out.chunk_size_bytes = 8 * 1024 * 1024; // 8 MiB
    out.total_size_bytes = total_size;
    return !out.item_id.empty();
}

bool VFSBackend::UploadChunk(const CloudUploadSession& s, const char* data, int64_t off,
                             int64_t size, bool last, const std::string& token, std::string& err) {
    std::string endpoint;
    if (last) {
        endpoint =
            s.upload_url + "/v1/upload/finish?" + UrlUtil::BuildQuery({{"session", s.item_id}});
    } else {
        endpoint = s.upload_url + "/v1/upload/chunk?" +
                   UrlUtil::BuildQuery({{"session", s.item_id}, {"offset", std::to_string(off)}});
    }
    HttpRequest req = Request("PUT", endpoint);
    req.body_data = data;
    req.body_size = size;
    req.headers["Content-Length"] = std::to_string(size);
    auto resp = Send(req, token);
    if (resp.status == 202 || resp.status == 201 || resp.status == 200)
        return true;
    err = AgentError("upload chunk", resp);
    return false;
}

// ─── Delete / CreateFolder ────────────────────────────────────────────────────
bool VFSBackend::DeleteItem(const std::string& root, const std::string& id,
                            const std::string& token, std::string& err) {
    std::string url = root + "/v1/delete?" + UrlUtil::BuildQuery({{"path", id}});
    auto resp = Send(Request("DELETE", url), token);
    if (resp.status == 204 || resp.status == 200)
        return true;
    err = AgentError("delete", resp);
    return false;
}

bool VFSBackend::CreateFolder(const std::string& root, const std::string& parent_id,
                              const std::string& name, const std::string& token, CloudItem& out,
                              std::string& err) {
    std::string path = parent_id + "/" + name;
    std::string body = JsonUtil::MakeObject({{"path", path}});
    auto resp = Send(Request("POST", root + "/v1/mkdir", body), token);
    if (!resp.ok()) {
        err = AgentError("mkdir", resp);
        return false;
    }
    out.id = path;
    out.path = path;
    out.name = name;
    out.is_folder = true;
    return true;
}

bool VFSBackend::MoveItem(const std::string& root, const CloudItem& src_item,
                          const CloudItem& dst_parent, const std::string& dst_name,
                          const std::string& token, std::string& err) {
    std::string dst_path = dst_parent.id + "/" + dst_name;
    std::string body = JsonUtil::MakeObject({{"from", src_item.id}, {"to", dst_path}});
    auto resp = Send(Request("POST", root + "/v1/move", body), token);
    if (!resp.ok()) {
        err = "move failed (" + std::to_string(resp.status) + ")";
        return false;
    }
    return true;
}

bool VFSBackend::ListFolderRecursive(const std::string& root, const std::string& folder_id,
                                     const std::string& token,
                                     const std::function<void(const CloudItem&)>& cb,
                                     std::string& err) {
    // The agent lists all descendants with ?recursive=true.  Every page repeats
    // path and recursive; the cursor is only an offset into that listing.
    std::string cursor;
    bool first_page = true;
    do {
        std::vector<std::pair<std::string, std::string>> params = {{"path", folder_id},
                                                                   {"recursive", "true"}};
        if (!cursor.empty())
            params.push_back({"cursor", cursor});
        auto resp = Send(Request("GET", root + "/v1/list?" + UrlUtil::BuildQuery(params)), token);
        if (!resp.ok()) {
            err = AgentError("list recursive", resp);
            return false;
        }
        // Agents older than the recursive listing ignore the parameter and
        // return immediate children only.  They do not echo "recursive":true,
        // so fall back to walking the tree folder by folder.
        if (first_page && !JsonUtil::GetBool(resp.body, "recursive"))
            return ICloudBackend::ListFolderRecursive(root, folder_id, token, cb, err);
        first_page = false;

        for (auto& j : JsonUtil::GetArray(resp.body, "items"))
            cb(ParseItem(j));
        cursor = JsonUtil::GetString(resp.body, "next_cursor");
    } while (!cursor.empty());
    return true;
}

bool VFSBackend::AbortUpload(const CloudUploadSession& session, const std::string& token,
                             std::string& err) {
    if (session.item_id.empty() || session.upload_url.empty())
        return true;
    // upload_url = agent root, item_id = session_id
    std::string url = session.upload_url + "/v1/upload/abort?" +
                      UrlUtil::BuildQuery({{"session", session.item_id}});
    auto resp = Send(Request("DELETE", url), token);
    if (resp.status != 204 && resp.status != 200 && resp.status != 404) {
        err = "abort upload failed (" + std::to_string(resp.status) + ")";
        return false;
    }
    return true;
}

bool VFSBackend::Ping(const std::string& root, const std::string& token, std::string& out_version,
                      std::string& err) {
    auto resp = Send(Request("GET", root + "/v1/ping"), token);
    if (!resp.ok()) {
        err = "agent unreachable at " + root;
        return false;
    }
    out_version = JsonUtil::GetString(resp.body, "version");
    return true;
}

} // namespace duckdb
