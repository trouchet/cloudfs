#include "core/cloud_table_functions.hpp"

#include "duckdb/common/exception.hpp"
#include "duckdb/common/types/timestamp.hpp"
#include "duckdb/function/table_function.hpp"

#include "core/cloud_backend.hpp"
#include "core/cloud_filesystem.hpp"
#include "core/cloud_glob.hpp"

#include <algorithm>
#include <cstdio>
#include <cstring>

namespace duckdb {

// ─── CloudFSInfo: TableFunctionInfo holding CloudFileSystem pointer ──────────
struct CloudFSInfo : public TableFunctionInfo {
    CloudFileSystem* cfs;
    explicit CloudFSInfo(CloudFileSystem* cfs_) : cfs(cfs_) {}
};

static CloudFileSystem* GetCFS(optional_ptr<TableFunctionInfo> info) {
    if (!info) {
        throw InternalException("CloudFS table function called without TableFunctionInfo");
    }
    auto* cfs_info = dynamic_cast<CloudFSInfo*>(info.get());
    if (!cfs_info) {
        throw InternalException("TableFunctionInfo is not CloudFSInfo");
    }
    return cfs_info->cfs;
}

// ─── Schema shared by ls() and stat() ────────────────────────────────────────
static void AddLsColumns(vector<LogicalType>& types, vector<string>& names) {
    names.emplace_back("url");
    types.emplace_back(LogicalType::VARCHAR);
    names.emplace_back("name");
    types.emplace_back(LogicalType::VARCHAR);
    names.emplace_back("type");
    types.emplace_back(LogicalType::VARCHAR);
    names.emplace_back("size");
    types.emplace_back(LogicalType::BIGINT);
    names.emplace_back("size_pretty");
    types.emplace_back(LogicalType::VARCHAR);
    names.emplace_back("modified");
    types.emplace_back(LogicalType::TIMESTAMP);
    names.emplace_back("etag");
    types.emplace_back(LogicalType::VARCHAR);
}

static std::string PrettySizeImpl(int64_t bytes) {
    if (bytes < 0)
        return "";
    if (bytes < 1024)
        return std::to_string(bytes) + " B";
    if (bytes < 1024 * 1024)
        return std::to_string(bytes / 1024) + " KiB";
    if (bytes < 1024 * 1024 * 1024) {
        char buf[32];
        snprintf(buf, sizeof(buf), "%.1f MiB", (double)bytes / (1024.0 * 1024));
        return buf;
    }
    char buf[32];
    snprintf(buf, sizeof(buf), "%.1f GiB", (double)bytes / (1024.0 * 1024 * 1024));
    return buf;
}

// ─── Argument and target resolution shared by ls(), stat() and du() ──────────

// The URL argument; NULL is an invalid argument, not a URL named "NULL".
static std::string UrlArgument(const TableFunctionBindInput& input, const char* fn) {
    auto& value = input.inputs[0];
    if (value.IsNull())
        throw InvalidInputException("%s: URL must not be NULL", fn);
    return value.ToString();
}

// A URL that cannot be reached is an I/O failure, worded as the filesystem
// words it; the provider's message is kept as is.
[[noreturn]] static void ThrowCannotAccess(const std::string& url, const std::string& err) {
    throw IOException("cloudfs: cannot access '" + url + "': " + err);
}

// The access token for `url`, fetched when it is needed rather than at bind
// time, so a long scan or a prepared statement uses the current credential.
static std::string CurrentToken(CloudFileSystem* cfs, const std::string& url) {
    std::string token, err;
    if (!cfs->GetTokenPublic(url, token, err))
        ThrowCannotAccess(url, err);
    return token;
}

struct CloudTarget {
    ICloudBackend* backend = nullptr;
    std::string root_id;
    CloudItem item;
};

// Find the backend for `url` and stat what it names, through the item cache
// (a listing may already have answered).  A URL no backend can handle is an
// invalid argument; anything that fails talking to the server (credentials,
// network, not found) is an I/O error.
static CloudTarget ResolveTarget(CloudFileSystem* cfs, const std::string& url) {
    CloudTarget target;
    target.backend = cfs->BackendForPublic(url);
    if (!target.backend)
        throw InvalidInputException("No backend registered for URL: %s", url);

    std::string raw_root, item_path, token, err;
    if (!target.backend->ParseUrl(url, raw_root, item_path, err))
        throw InvalidInputException("Failed to parse URL '%s': %s", url, err);
    if (!cfs->GetRootIdPublic(target.backend, url, raw_root, token, target.root_id, err))
        ThrowCannotAccess(url, err);
    std::string resolved_root;
    if (!cfs->ResolvePathPublic(*target.backend, url, target.item, resolved_root, err))
        ThrowCannotAccess(url, err);
    return target;
}

static std::string WithoutTrailingSlash(std::string url) {
    while (!url.empty() && url.back() == '/')
        url.pop_back();
    return url;
}

// ─── ls() ─────────────────────────────────────────────────────────────────────

struct LsBindData : public FunctionData {
    CloudFileSystem* cfs; // tokens are fetched per page, not kept here
    ICloudBackend* backend;
    std::string root_id;
    std::string url_prefix; // base URL without trailing slash
    bool recursive;
    std::string pattern; // fnmatch pattern
    CloudItem target;    // the initial file or folder to list
    bool is_single_file; // true if target is a file (return 1 row)

    LsBindData(CloudFileSystem* fs, ICloudBackend* b, std::string rid, std::string url_pre,
               bool rec, std::string pat, CloudItem tgt, bool file)
        : cfs(fs), backend(b), root_id(std::move(rid)), url_prefix(std::move(url_pre)),
          recursive(rec), pattern(std::move(pat)), target(std::move(tgt)), is_single_file(file) {}

    unique_ptr<FunctionData> Copy() const override {
        return make_uniq<LsBindData>(cfs, backend, root_id, url_prefix, recursive, pattern, target,
                                     is_single_file);
    }
    bool Equals(const FunctionData& other) const override {
        auto& o = other.Cast<LsBindData>();
        return root_id == o.root_id && url_prefix == o.url_prefix && recursive == o.recursive &&
               pattern == o.pattern;
    }
};

struct LsScanState : public GlobalTableFunctionState {
    // Stack of (folder_id, url_prefix) pairs to visit
    std::vector<std::pair<std::string, std::string>> folder_stack;
    std::string current_cursor; // pagination cursor for current folder
    // Subfolders seen so far in the folder being paged through; pushed onto
    // folder_stack once its last page has been read.
    std::vector<std::pair<std::string, std::string>> pending_folders;
    std::vector<std::pair<std::string, CloudItem>> buffer; // pending items to emit
    idx_t buffer_offset = 0;
    bool finished = false;
};

// Fetch one page of items from the current folder and populate buffer/stack
static void FetchNextBatch(const LsBindData& bind, LsScanState& state) {
    if (state.folder_stack.empty()) {
        state.finished = true;
        return;
    }

    // Copy: the stack is modified below.
    const auto frame = state.folder_stack.back();
    const std::string& folder_id = frame.first;
    const std::string& url_prefix = frame.second;
    std::string err;
    std::vector<CloudItem> batch;
    const std::string token = CurrentToken(bind.cfs, url_prefix);

    if (!bind.backend->ListFolder(
            bind.root_id, folder_id, token, [&](const CloudItem& c) { batch.push_back(c); },
            state.current_cursor, err))
        throw IOException("cloudfs: cannot list '" + url_prefix + "': " + err);

    std::vector<std::pair<std::string, CloudItem>> listed;
    listed.reserve(batch.size());
    for (auto& item : batch)
        listed.emplace_back(url_prefix + "/" + item.name, item);
    bind.cfs->RememberListed(*bind.backend, url_prefix, bind.root_id, listed);

    for (auto& item : batch) {
        std::string item_url = url_prefix + "/" + item.name;
        bool name_matches =
            (bind.pattern.empty() || bind.pattern == "*" || GlobMatchName(bind.pattern, item.name));

        // The pattern applies to folders too; the walk still descends into
        // folders whose name does not match (like `find -name`).
        if (name_matches)
            state.buffer.emplace_back(item_url, item);

        if (item.is_folder && bind.recursive)
            state.pending_folders.emplace_back(item.id, item_url);
    }

    // Last page of this folder: replace it on the stack with its subfolders,
    // in reverse so they are visited in listing order (depth-first).
    if (state.current_cursor.empty()) {
        state.folder_stack.pop_back();
        for (auto it = state.pending_folders.rbegin(); it != state.pending_folders.rend(); ++it)
            state.folder_stack.push_back(*it);
        state.pending_folders.clear();
    }
}

static unique_ptr<FunctionData> LsBind(ClientContext& ctx, TableFunctionBindInput& input,
                                       vector<LogicalType>& ret_types, vector<string>& names) {
    AddLsColumns(ret_types, names);

    auto* cfs = GetCFS(input.info);
    std::string url = UrlArgument(input, "ls");
    bool recursive = false;
    std::string pat = "*";

    for (auto& kv : input.named_parameters) {
        if (kv.first == "recursive")
            recursive = kv.second.GetValue<bool>();
        if (kv.first == "pattern")
            pat = kv.second.ToString();
    }

    // Stat the target to determine if it's a file or folder (no walk yet)
    auto target = ResolveTarget(cfs, url);
    bool is_single_file = !target.item.is_folder;
    return make_uniq<LsBindData>(cfs, target.backend, target.root_id, WithoutTrailingSlash(url),
                                 recursive, pat, target.item, is_single_file);
}

static unique_ptr<GlobalTableFunctionState> LsInit(ClientContext&, TableFunctionInitInput& input) {
    auto& bind = input.bind_data->Cast<LsBindData>();
    auto state = make_uniq<LsScanState>();

    if (bind.is_single_file) {
        // Single file: add it to buffer directly
        state->buffer.emplace_back(bind.url_prefix, bind.target);
        state->finished = true;
    } else {
        // Directory: push to stack to start iteration
        state->folder_stack.emplace_back(bind.target.id, bind.url_prefix);
    }

    return std::move(state);
}

static void LsScan(ClientContext& context, TableFunctionInput& data_p, DataChunk& output) {
    auto& bind = data_p.bind_data->Cast<LsBindData>();
    auto& state = data_p.global_state->Cast<LsScanState>();

    idx_t count = 0;

    // Fill the chunk, fetching further pages and folders as the buffer drains.
    // An empty folder or page yields no rows but is not the end of the scan,
    // and returning zero rows would be read as end-of-scan by DuckDB.
    while (count < STANDARD_VECTOR_SIZE) {
        if (state.buffer_offset >= state.buffer.size()) {
            if (state.finished)
                break;
            state.buffer.clear();
            state.buffer_offset = 0;
            FetchNextBatch(bind, state);
            continue;
        }
        auto& [item_url, item] = state.buffer[state.buffer_offset];

        output.data[0].SetValue(count, Value(item_url));
        output.data[1].SetValue(count, Value(item.name));
        output.data[2].SetValue(count, Value(item.is_folder ? "directory" : "file"));

        if (item.is_folder) {
            output.data[3].SetValue(count, Value());
            output.data[4].SetValue(count, Value());
        } else {
            output.data[3].SetValue(count, Value::BIGINT(item.size));
            output.data[4].SetValue(count, Value(PrettySizeImpl(item.size)));
        }

        if (item.modified_time_ms > 0) {
            output.data[5].SetValue(
                count, Value::TIMESTAMP(Timestamp::FromEpochMs(item.modified_time_ms)));
        } else {
            output.data[5].SetValue(count, Value());
        }

        output.data[6].SetValue(count, Value(item.etag));

        ++count;
        ++state.buffer_offset;
    }

    output.SetCardinality(count);
}

TableFunction LsTableFunction(CloudFileSystem* cfs) {
    TableFunction tf("ls", {LogicalType::VARCHAR}, LsScan, LsBind, LsInit);
    tf.named_parameters["recursive"] = LogicalType::BOOLEAN;
    tf.named_parameters["pattern"] = LogicalType::VARCHAR;
    tf.function_info = make_shared_ptr<CloudFSInfo>(cfs);
    return tf;
}

// ─── stat() ───────────────────────────────────────────────────────────────────

struct StatBindData : public FunctionData {
    CloudFileSystem* cfs;
    std::string url;
    CloudItem item;
    std::string item_url;
    bool found = false;

    StatBindData(CloudFileSystem* cfs_, std::string url_) : cfs(cfs_), url(std::move(url_)) {}
    unique_ptr<FunctionData> Copy() const override {
        auto c = make_uniq<StatBindData>(cfs, url);
        c->item = item;
        c->item_url = item_url;
        c->found = found;
        return std::move(c);
    }
    bool Equals(const FunctionData& other) const override {
        return url == other.Cast<StatBindData>().url;
    }
};

struct StatScanState : public GlobalTableFunctionState {
    bool emitted = false;
};

static unique_ptr<FunctionData> StatBind(ClientContext&, TableFunctionBindInput& input,
                                         vector<LogicalType>& ret_types, vector<string>& names) {
    AddLsColumns(ret_types, names);

    auto* cfs = GetCFS(input.info);
    std::string url = UrlArgument(input, "stat");
    auto data = make_uniq<StatBindData>(cfs, url);
    data->item = ResolveTarget(cfs, url).item;
    data->item_url = url;
    data->found = true;
    return std::move(data);
}

static unique_ptr<GlobalTableFunctionState> StatInit(ClientContext&, TableFunctionInitInput&) {
    return make_uniq<StatScanState>();
}

static void StatScan(ClientContext&, TableFunctionInput& data_p, DataChunk& output) {
    auto& data = data_p.bind_data->Cast<StatBindData>();
    auto& state = data_p.global_state->Cast<StatScanState>();
    if (state.emitted || !data.found) {
        output.SetCardinality(0);
        return;
    }
    state.emitted = true;

    auto& item = data.item;
    output.data[0].SetValue(0, Value(data.item_url));
    output.data[1].SetValue(0, Value(item.name));
    output.data[2].SetValue(0, Value(item.is_folder ? "directory" : "file"));
    if (item.is_folder) {
        output.data[3].SetValue(0, Value());
        output.data[4].SetValue(0, Value());
    } else {
        output.data[3].SetValue(0, Value::BIGINT(item.size));
        output.data[4].SetValue(0, Value(PrettySizeImpl(item.size)));
    }
    if (item.modified_time_ms > 0) {
        output.data[5].SetValue(0, Value::TIMESTAMP(Timestamp::FromEpochMs(item.modified_time_ms)));
    } else {
        output.data[5].SetValue(0, Value());
    }
    output.data[6].SetValue(0, Value(item.etag));
    output.SetCardinality(1);
}

TableFunction StatTableFunction(CloudFileSystem* cfs) {
    TableFunction tf("stat", {LogicalType::VARCHAR}, StatScan, StatBind, StatInit);
    tf.function_info = make_shared_ptr<CloudFSInfo>(cfs);
    return tf;
}

// ─── du() ─────────────────────────────────────────────────────────────────────

struct DuRow {
    std::string directory;
    int64_t file_count = 0;
    int64_t total_size = 0;
};

struct DuBindData : public FunctionData {
    CloudFileSystem* cfs; // tokens are fetched per page, not kept here
    ICloudBackend* backend;
    std::string root_id;
    std::string url_prefix;
    CloudItem target; // root folder to scan

    DuBindData(CloudFileSystem* cfs_, ICloudBackend* b, std::string rid, std::string url_pre,
               CloudItem tgt)
        : cfs(cfs_), backend(b), root_id(std::move(rid)), url_prefix(std::move(url_pre)),
          target(std::move(tgt)) {}

    unique_ptr<FunctionData> Copy() const override {
        return make_uniq<DuBindData>(cfs, backend, root_id, url_prefix, target);
    }
    bool Equals(const FunctionData& other) const override {
        auto& o = other.Cast<DuBindData>();
        return root_id == o.root_id && url_prefix == o.url_prefix;
    }
};

struct DuScanState : public GlobalTableFunctionState {
    // Stack: (folder_id, folder_url, subfolder_ids_to_visit)
    struct FolderFrame {
        std::string folder_id;
        std::string folder_url;
        DuRow accumulated;                                        // counts for this folder
        std::vector<std::pair<std::string, std::string>> subdirs; // (id, url) pairs
        idx_t subdir_index = 0;
        std::string cursor;  // pagination cursor
        bool listed = false; // true when ListFolder completed
    };

    std::vector<FolderFrame> stack;
    std::vector<DuRow> results_buffer; // completed folders ready to emit
    idx_t results_offset = 0;
    bool finished = false;
};

// Process next folder in the du() scan
static void ProcessDuFolder(const DuBindData& bind, DuScanState& state) {
    if (state.stack.empty()) {
        state.finished = true;
        return;
    }

    auto& frame = state.stack.back();

    // If not yet listed, fetch items from this folder
    if (!frame.listed) {
        std::string err;
        std::vector<CloudItem> batch;
        const std::string token = CurrentToken(bind.cfs, frame.folder_url);

        if (!bind.backend->ListFolder(
                bind.root_id, frame.folder_id, token,
                [&](const CloudItem& c) { batch.push_back(c); }, frame.cursor, err))
            throw IOException("cloudfs: cannot list '" + frame.folder_url + "': " + err);

        std::vector<std::pair<std::string, CloudItem>> listed;
        listed.reserve(batch.size());
        for (auto& item : batch)
            listed.emplace_back(frame.folder_url + "/" + item.name, item);
        bind.cfs->RememberListed(*bind.backend, frame.folder_url, bind.root_id, listed);

        // Accumulate files and collect subdirs
        for (auto& item : batch) {
            if (item.is_folder) {
                std::string subdir_url = frame.folder_url + "/" + item.name;
                frame.subdirs.emplace_back(item.id, subdir_url);
            } else {
                frame.accumulated.file_count++;
                frame.accumulated.total_size += item.size;
            }
        }

        // If pagination done, mark as listed
        if (frame.cursor.empty()) {
            frame.listed = true;
        }
        return; // Continue pagination or move to subdirs
    }

    // Folder fully listed - process subdirs
    if (frame.subdir_index < frame.subdirs.size()) {
        auto [subdir_id, subdir_url] = frame.subdirs[frame.subdir_index];
        frame.subdir_index++;

        // Push subdir to stack
        DuScanState::FolderFrame child;
        child.folder_id = subdir_id;
        child.folder_url = subdir_url;
        child.accumulated.directory = subdir_url;
        state.stack.push_back(child);
        return;
    }

    // All subdirs processed - emit this folder, roll its totals up into the
    // parent (du reports everything beneath a directory) and pop.
    frame.accumulated.directory = frame.folder_url;
    DuRow done = frame.accumulated;
    state.results_buffer.push_back(done);
    state.stack.pop_back();
    if (!state.stack.empty()) {
        state.stack.back().accumulated.file_count += done.file_count;
        state.stack.back().accumulated.total_size += done.total_size;
    }
}

static unique_ptr<FunctionData> DuBind(ClientContext&, TableFunctionBindInput& input,
                                       vector<LogicalType>& ret_types, vector<string>& names) {
    names.emplace_back("directory");
    ret_types.emplace_back(LogicalType::VARCHAR);
    names.emplace_back("file_count");
    ret_types.emplace_back(LogicalType::BIGINT);
    names.emplace_back("total_size");
    ret_types.emplace_back(LogicalType::BIGINT);
    names.emplace_back("size_pretty");
    ret_types.emplace_back(LogicalType::VARCHAR);

    auto* cfs = GetCFS(input.info);
    std::string url = UrlArgument(input, "du");

    // Stat the target (no walk yet): du() sums a folder, not a file.
    auto target = ResolveTarget(cfs, url);
    if (!target.item.is_folder)
        throw InvalidInputException("du: '%s' is a file, not a directory", url);
    return make_uniq<DuBindData>(cfs, target.backend, target.root_id, WithoutTrailingSlash(url),
                                 target.item);
}

static unique_ptr<GlobalTableFunctionState> DuInit(ClientContext&, TableFunctionInitInput& input) {
    auto& bind = input.bind_data->Cast<DuBindData>();
    auto state = make_uniq<DuScanState>();

    // Push root folder to stack
    DuScanState::FolderFrame root;
    root.folder_id = bind.target.id;
    root.folder_url = bind.url_prefix;
    root.accumulated.directory = bind.url_prefix;
    state->stack.push_back(root);

    return std::move(state);
}

static void DuScan(ClientContext&, TableFunctionInput& data_p, DataChunk& output) {
    auto& bind = data_p.bind_data->Cast<DuBindData>();
    auto& state = data_p.global_state->Cast<DuScanState>();

    idx_t count = 0;

    // Fill the chunk.  Each ProcessDuFolder call advances the traversal by one
    // step (a page, a descent or a completed folder), so this terminates; most
    // steps complete no folder, and returning zero rows before the traversal
    // is done would be read as end-of-scan by DuckDB.
    while (count < STANDARD_VECTOR_SIZE) {
        if (state.results_offset >= state.results_buffer.size()) {
            if (state.finished)
                break;
            state.results_buffer.clear();
            state.results_offset = 0;
            ProcessDuFolder(bind, state);
            continue;
        }
        auto& row = state.results_buffer[state.results_offset];
        output.data[0].SetValue(count, Value(row.directory));
        output.data[1].SetValue(count, Value::BIGINT(row.file_count));
        output.data[2].SetValue(count, Value::BIGINT(row.total_size));
        output.data[3].SetValue(count, Value(PrettySizeImpl(row.total_size)));
        ++count;
        ++state.results_offset;
    }

    output.SetCardinality(count);
}

TableFunction DuTableFunction(CloudFileSystem* cfs) {
    TableFunction tf("du", {LogicalType::VARCHAR}, DuScan, DuBind, DuInit);
    tf.function_info = make_shared_ptr<CloudFSInfo>(cfs);
    return tf;
}

// ─── Registration ─────────────────────────────────────────────────────────────
void RegisterCloudTableFunctions(ExtensionLoader& loader, CloudFileSystem* cfs) {
    loader.RegisterFunction(LsTableFunction(cfs));
    loader.RegisterFunction(StatTableFunction(cfs));
    loader.RegisterFunction(DuTableFunction(cfs));
}

} // namespace duckdb
