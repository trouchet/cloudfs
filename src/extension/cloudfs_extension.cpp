#define DUCKDB_EXTENSION_MAIN
#include "cloudfs_extension.hpp"

#include "duckdb/common/string_util.hpp"
#include "duckdb/main/config.hpp"
#include "duckdb/main/database.hpp"
#include "duckdb/main/extension/extension_loader.hpp"

#include "core/cloud_filesystem.hpp"
#include "core/cloud_secret.hpp"
#include "core/cloud_table_functions.hpp"

#include "providers/dropbox_backend.hpp"
#include "providers/gdrive_backend.hpp"
#include "providers/onedrive_backend.hpp"
#include "providers/sftp_backend.hpp"
#include "providers/sftp_util.hpp"
#include "providers/sharepoint_backend.hpp"
#include "providers/vfs_backend.hpp"

#include <algorithm>
#include <fstream>

namespace duckdb {

// cloudfs_clear_cache(scheme): a registered scheme, or "all" / "*" for every
// cache.  Anything else is a mistake that would otherwise clear nothing.
static std::string ClearCacheFor(CloudFileSystem& cfs, const Value& arg) {
    if (arg.IsNull())
        throw InvalidInputException("cloudfs_clear_cache: scheme must not be NULL");
    auto scheme = arg.ToString();
    if (scheme == "*" || scheme == "all") {
        cfs.GetCache().ClearAll();
        return "OK: all caches cleared";
    }
    auto schemes = cfs.RegisteredSchemes();
    if (std::find(schemes.begin(), schemes.end(), scheme) == schemes.end()) {
        std::string valid;
        for (auto& known : schemes)
            valid += (valid.empty() ? "" : ", ") + known;
        throw InvalidInputException(
            "cloudfs_clear_cache: unknown scheme '%s' (expected one of: %s, or 'all')", scheme,
            valid);
    }
    cfs.GetCache().ClearScheme(scheme);
    return "OK: cache cleared for '" + scheme + "'";
}

// Reject a missing required option with a uniform message.
static std::string Require(const SecretParams& p, const char* key, const char* what) {
    auto v = p.Get(key);
    if (v.empty())
        throw InvalidInputException("%s: %s required", what, StringUtil::Upper(key));
    return v;
}

// vfs secret: TOKEN, and CA_CERT, a PEM file of the certificates to trust for
// vfs+tls:// agents with a self-signed or private-CA certificate.  The file is
// checked here so that a wrong path fails CREATE SECRET, not the first query.
static std::shared_ptr<ICloudAuthProvider> MakeVFSAuth(const SecretParams& p) {
    VFSCredential cred;
    cred.token = Require(p, "token", "vfs");
    if (cred.token.find_first_of("\r\n") != std::string::npos)
        throw InvalidInputException("vfs: TOKEN must not contain a line break");
    cred.ca_cert = p.Get("ca_cert");
    if (!cred.ca_cert.empty()) {
        std::ifstream pem(cred.ca_cert);
        if (!pem)
            throw InvalidInputException("vfs: CA_CERT '%s' cannot be read", cred.ca_cert);
    }
    return std::make_shared<VFSAuth>(std::move(cred));
}

// The options every sftp provider accepts, checked here so that a mistake
// fails CREATE SECRET rather than the first query.
static SFTPCredential SFTPCommonCredential(const SecretParams& p, const char* method) {
    SFTPCredential cred;
    cred.Set(SFTPCredential::kMethod, method);
    cred.Set(SFTPCredential::kUser, p.Get("user"));
    cred.Set(SFTPCredential::kHost, p.Get("host"));

    const auto check = StringUtil::Lower(p.Get("host_key_check"));
    if (!check.empty() && check != "strict" && check != "off")
        throw InvalidInputException("sftp: HOST_KEY_CHECK must be 'strict' (the default) or 'off'");
    const auto pinned = p.Get("host_key_fingerprint");
    const auto known_hosts = p.Get("known_hosts");
    if (check == "off" && (!pinned.empty() || !known_hosts.empty()))
        throw InvalidInputException(
            "sftp: HOST_KEY_CHECK 'off' contradicts HOST_KEY_FINGERPRINT and KNOWN_HOSTS");
    if (!pinned.empty() && NormalizeSFTPFingerprint(pinned).empty())
        throw InvalidInputException("sftp: HOST_KEY_FINGERPRINT '%s' is not a SHA256 fingerprint "
                                    "such as 'SHA256:<43 base64 characters>' (ssh-keygen -lf)",
                                    pinned);
    if (!known_hosts.empty() && !std::ifstream(known_hosts))
        throw InvalidInputException("sftp: KNOWN_HOSTS '%s' cannot be read", known_hosts);
    cred.Set(SFTPCredential::kHostKeyCheck, check);
    cred.Set(SFTPCredential::kHostKeyFingerprint, NormalizeSFTPFingerprint(pinned));
    cred.Set(SFTPCredential::kKnownHosts, known_hosts);
    return cred;
}

// Fallback client for the Microsoft device-code login when CLIENT_ID is not
// given: Microsoft's first-party Azure CLI application (AZURE_CLI_CLIENT_ID in
// azure-cli-core).  Its Graph permissions are Microsoft's to define and a
// tenant may block device code for it, so docs/CREDENTIALS.md recommends
// registering your own app and passing its CLIENT_ID.
static const char* const kAzureCliClientId = "04b07795-8ddb-461a-bbee-02f9e1bf7b46";
static const char* const kGraphDefaultScope = "https://graph.microsoft.com/.default";

// The OAuth scope requested from Microsoft.  The option cannot be SCOPE: DuckDB
// takes SCOPE for itself, as the path prefix a secret applies to, and never
// passes it on.  The interactive providers fill in their default scope and
// always add offline_access; see SharePointDeviceCodeAuth.
static const char* const kOAuthScopeKey = "oauth_scope";

// ─────────────────────────────────────────────────────────────────────────────
// Secret types and providers
//
// Each entry maps CREATE SECRET (TYPE t, PROVIDER p, ...) to a factory that
// turns the secret's options into an auth provider.  Factories run when the
// secret is created (to validate it) and again, lazily, the first time a path
// matching the secret is accessed; see CloudSecretRegistry.
// The first provider registered for a type is its default.
//
// The interactive "oauth" providers also accept PERSIST_TOKEN (BOOLEAN, default
// true): when the secret is PERSISTENT, the refresh token obtained at login is
// stored in it so later processes do not prompt again.  PERSIST_TOKEN false
// keeps that token in memory only.
//
// A provider accepts only the options it uses, so that a mistaken option fails
// CREATE SECRET instead of being ignored, and options without which the login
// cannot even start are required here rather than at the first query.
// ─────────────────────────────────────────────────────────────────────────────
static void RegisterSecretProviders(ExtensionLoader& loader, CloudSecretRegistry& secrets) {
    using AuthPtr = std::shared_ptr<ICloudAuthProvider>;

    // ── SharePoint ────────────────────────────────────────────────────────────
    secrets.Register(loader, "sharepoint", "oauth",
                     {"tenant_id", "client_id", kOAuthScopeKey, "persist_token"},
                     [](const SecretParams& p) -> AuthPtr {
                         return std::make_shared<SharePointDeviceCodeAuth>(
                             p.GetOr("tenant_id", "common"),
                             p.GetOr("client_id", kAzureCliClientId), p.Get(kOAuthScopeKey));
                     });
    secrets.Register(loader, "sharepoint", "token", {"token"},
                     [](const SecretParams& p) -> AuthPtr {
                         return std::make_shared<StaticTokenAuth>(
                             "sharepoint", Require(p, "token", "sharepoint token"));
                     });
    secrets.Register(loader, "sharepoint", "client_credentials",
                     {"tenant_id", "client_id", "client_secret", kOAuthScopeKey},
                     [](const SecretParams& p) -> AuthPtr {
                         const char* what = "sharepoint client_credentials";
                         auto tenant = Require(p, "tenant_id", what);
                         auto client = Require(p, "client_id", what);
                         auto secret = Require(p, "client_secret", what);
                         return std::make_shared<SharePointClientCredentialsAuth>(
                             tenant, client, secret, p.GetOr(kOAuthScopeKey, kGraphDefaultScope));
                     });

    // ── OneDrive ──────────────────────────────────────────────────────────────
    secrets.Register(loader, "onedrive", "oauth",
                     {"tenant_id", "client_id", kOAuthScopeKey, "persist_token"},
                     [](const SecretParams& p) -> AuthPtr {
                         return std::make_shared<OneDriveAuth>(
                             p.GetOr("tenant_id", "common"),
                             p.GetOr("client_id", kAzureCliClientId), p.Get(kOAuthScopeKey));
                     });
    secrets.Register(loader, "onedrive", "token", {"token"}, [](const SecretParams& p) -> AuthPtr {
        return std::make_shared<StaticTokenAuth>("onedrive", Require(p, "token", "onedrive token"));
    });
    secrets.Register(loader, "onedrive", "client_credentials",
                     {"tenant_id", "client_id", "client_secret", kOAuthScopeKey},
                     [](const SecretParams& p) -> AuthPtr {
                         const char* what = "onedrive client_credentials";
                         auto tenant = Require(p, "tenant_id", what);
                         auto client = Require(p, "client_id", what);
                         auto secret = Require(p, "client_secret", what);
                         return std::make_shared<OneDriveClientCredentialsAuth>(
                             tenant, client, secret, p.GetOr(kOAuthScopeKey, kGraphDefaultScope));
                     });

    // ── Google Drive ──────────────────────────────────────────────────────────
    secrets.Register(
        loader, "gdrive", "oauth", {"client_id", "client_secret", "redirect_port", "persist_token"},
        [](const SecretParams& p) -> AuthPtr {
            auto client_id = Require(p, "client_id", "gdrive oauth");
            // 0 (the default) lets the system pick a free port.
            int port = 0;
            auto port_text = p.Get("redirect_port");
            if (!port_text.empty()) {
                bool digits = port_text.size() <= 5;
                for (char c : port_text)
                    digits = digits && c >= '0' && c <= '9';
                port = digits ? std::stoi(port_text) : -1;
                if (port < 0 || port > 65535)
                    throw InvalidInputException(
                        "gdrive oauth: REDIRECT_PORT must be a port number (0-65535)");
            }
            return std::make_shared<GDriveOAuthProvider>(client_id, p.Get("client_secret"), port);
        });
    secrets.Register(loader, "gdrive", "service_account", {"key_json"},
                     [](const SecretParams& p) -> AuthPtr {
                         return std::make_shared<GDriveServiceAccountAuth>(
                             Require(p, "key_json", "gdrive service_account"));
                     });
    secrets.Register(loader, "gdrive", "token", {"token"}, [](const SecretParams& p) -> AuthPtr {
        return std::make_shared<StaticTokenAuth>("gdrive", Require(p, "token", "gdrive token"));
    });

    // ── Dropbox ───────────────────────────────────────────────────────────────
    secrets.Register(loader, "dropbox", "oauth", {"app_key", "app_secret", "persist_token"},
                     [](const SecretParams& p) -> AuthPtr {
                         // The code flow without PKCE: the token requests carry the secret.
                         auto key = Require(p, "app_key", "dropbox oauth");
                         auto secret = Require(p, "app_secret", "dropbox oauth");
                         return std::make_shared<DropboxOAuthProvider>(key, secret);
                     });
    secrets.Register(loader, "dropbox", "token", {"token"}, [](const SecretParams& p) -> AuthPtr {
        return std::make_shared<StaticTokenAuth>("dropbox", Require(p, "token", "dropbox token"));
    });

    // ── SFTP ──────────────────────────────────────────────────────────────────
    // The SFTP backend receives the secret's options joined into one string;
    // see SFTPCredential.  USER is the user for URLs that name none, and HOST,
    // when set, is the only host the secret's credentials are sent to.  The
    // server's host key is checked against HOST_KEY_FINGERPRINT or KNOWN_HOSTS
    // (default ~/.ssh/known_hosts) unless HOST_KEY_CHECK is 'off'.
    secrets.Register(loader, "sftp", "keyfile",
                     {"host", "user", "key_path", "passphrase", "known_hosts",
                      "host_key_fingerprint", "host_key_check"},
                     [](const SecretParams& p) -> AuthPtr {
                         auto cred = SFTPCommonCredential(p, "keyfile");
                         cred.Set(SFTPCredential::kKeyPath, Require(p, "key_path", "sftp keyfile"));
                         cred.Set(SFTPCredential::kPassphrase, p.Get("passphrase"));
                         return std::make_shared<SFTPAuth>(cred.Join());
                     });
    secrets.Register(loader, "sftp", "agent",
                     {"host", "user", "known_hosts", "host_key_fingerprint", "host_key_check"},
                     [](const SecretParams& p) -> AuthPtr {
                         return std::make_shared<SFTPAuth>(SFTPCommonCredential(p, "agent").Join());
                     });
    secrets.Register(
        loader, "sftp", "password",
        {"host", "user", "password", "known_hosts", "host_key_fingerprint", "host_key_check"},
        [](const SecretParams& p) -> AuthPtr {
            auto cred = SFTPCommonCredential(p, "password");
            cred.Set(SFTPCredential::kPassword, Require(p, "password", "sftp password"));
            return std::make_shared<SFTPAuth>(cred.Join());
        });

    // ── VFS (cloudfs-agent) ───────────────────────────────────────────────────
    secrets.Register(loader, "vfs", "token", {"token", "ca_cert"}, MakeVFSAuth);
}

// SET cloudfs_http_timeout and cloudfs_sftp_timeout.  The HTTP client and the
// SFTP connections are shared by every session of the database and read the
// database-wide value, so a session-only value would show in
// current_setting() and do nothing: it is refused.  A plain RESET only resets
// the session's copy, so the database's is written here too.
static void SetDatabaseSeconds(const char* name, ClientContext& context, SetScope scope,
                               Value& parameter) {
    if (scope == SetScope::SESSION || scope == SetScope::LOCAL)
        throw InvalidInputException("%s applies to the whole database: use SET or SET GLOBAL",
                                    name);
    if (parameter.IsNull() || parameter.GetValue<int64_t>() < 1)
        throw InvalidInputException("%s must be at least 1 (seconds)", name);
    DBConfig::GetConfig(context).SetOption(name, parameter);
}

static void SetHttpTimeout(ClientContext& context, SetScope scope, Value& parameter) {
    SetDatabaseSeconds(CloudFileSystem::kHttpTimeoutSetting, context, scope, parameter);
}

static void SetSftpTimeout(ClientContext& context, SetScope scope, Value& parameter) {
    SetDatabaseSeconds(SFTPBackend::kTimeoutSetting, context, scope, parameter);
}

// SET cloudfs_metrics.  Like cloudfs_http_timeout: the HTTP client, and so its
// counters, are shared by every session of the database.
static void SetMetrics(ClientContext& context, SetScope scope, Value& parameter) {
    if (scope == SetScope::SESSION || scope == SetScope::LOCAL)
        throw InvalidInputException("%s applies to the whole database: use SET or SET GLOBAL",
                                    CloudFileSystem::kMetricsSetting);
    DBConfig::GetConfig(context).SetOption(CloudFileSystem::kMetricsSetting, parameter);
}

// ─────────────────────────────────────────────────────────────────────────────
// LoadInternal
// Wires together the CloudFileSystem, its backends, the secret providers and
// the SQL functions.  Everything is owned by the database being loaded into:
// there is no process-global state, so several databases can load the
// extension side by side.
// ─────────────────────────────────────────────────────────────────────────────
static void LoadInternal(ExtensionLoader& loader) {
    auto& db = loader.GetDatabaseInstance();

    // ── 1. Create the CloudFileSystem ─────────────────────────────────────────
    // The database's VirtualFileSystem owns it; the raw pointer captured by the
    // functions below stays valid for as long as those functions exist.
    auto cfs_uptr = make_uniq<CloudFileSystem>(db);
    CloudFileSystem* cfs = cfs_uptr.get();
    db.GetFileSystem().RegisterSubSystem(std::move(cfs_uptr));

    // ── 2. Register all built-in backends ────────────────────────────────────
    // Each backend shares the CloudFileSystem's internal HTTP client.
    cfs->RegisterBackend(make_uniq<SharePointBackend>(cfs->GetHttpClient()));
    cfs->RegisterBackend(make_uniq<OneDriveBackend>(cfs->GetHttpClient()));
    cfs->RegisterBackend(make_uniq<GDriveBackend>(cfs->GetHttpClient()));
    cfs->RegisterBackend(make_uniq<DropboxBackend>(cfs->GetHttpClient()));
    // The database owns the file system and so outlives the backend.
    DatabaseInstance* instance = &db;
    cfs->RegisterBackend(make_uniq<SFTPBackend>([instance]() -> int64_t {
        Value v;
        if (!DBConfig::GetConfig(*instance).TryGetCurrentSetting(SFTPBackend::kTimeoutSetting, v) ||
            v.IsNull())
            return SFTPBackend::kDefaultTimeoutS;
        return v.GetValue<int64_t>();
    }));
    cfs->RegisterBackend(make_uniq<VFSBackend>(cfs->GetHttpClient()));

    DBConfig::GetConfig(db).AddExtensionOption(
        CloudFileSystem::kHttpTimeoutSetting,
        "Seconds an HTTP request (vfs://, spfs://, odfs://, gdfs://, dbxfs://) may go without "
        "receiving data, connecting included, before it fails with a timeout",
        LogicalType::BIGINT, Value::BIGINT(CloudHttpClient::kDefaultStallTimeoutS), SetHttpTimeout,
        SetScope::GLOBAL);
    DBConfig::GetConfig(db).AddExtensionOption(
        SFTPBackend::kTimeoutSetting,
        "Seconds an sftp:// connection may wait for the server (connecting, the SSH handshake, "
        "each SFTP request) before the operation fails with a timeout",
        LogicalType::BIGINT, Value::BIGINT(SFTPBackend::kDefaultTimeoutS), SetSftpTimeout,
        SetScope::GLOBAL);
    DBConfig::GetConfig(db).AddExtensionOption(
        CloudFileSystem::kMetricsSetting,
        "Count the HTTP requests of every scheme, the file system operations and the metadata "
        "cache lookups (experimental, for benchmarks): read them with cloudfs_metrics_snapshot(), "
        "zero them with cloudfs_metrics_reset()",
        LogicalType::BOOLEAN, Value::BOOLEAN(false), SetMetrics, SetScope::GLOBAL);

    // ── 3. Register secret types for each provider ────────────────────────────
    RegisterSecretProviders(loader, cfs->GetSecrets());

    // ── 4. Utility scalar functions ───────────────────────────────────────────

    // cloudfs_version() keeps prefix — version() is a DuckDB built-in
    loader.RegisterFunction(ScalarFunction(
        "cloudfs_version", {}, LogicalType::VARCHAR, [](DataChunk&, ExpressionState&, Vector& r) {
            r.SetValue(0, Value("cloudfs " + CloudfsExtension().Version()));
        }));

    // cloudfs_providers()
    {
        ScalarFunctionSet s("cloudfs_providers");
        s.AddFunction(ScalarFunction({}, LogicalType::VARCHAR,
                                     [cfs](DataChunk&, ExpressionState&, Vector& r) {
                                         std::string out;
                                         for (auto& sc : cfs->RegisteredSchemes())
                                             out += (out.empty() ? "" : ", ") + sc;
                                         r.SetValue(0, Value(out));
                                     }));
        loader.RegisterFunction(s);
    }

    // cloudfs_clear_cache() and cloudfs_clear_cache(scheme)
    {
        ScalarFunctionSet s("cloudfs_clear_cache");
        s.AddFunction(ScalarFunction({}, LogicalType::VARCHAR,
                                     [cfs](DataChunk&, ExpressionState&, Vector& r) {
                                         cfs->GetCache().ClearAll();
                                         r.SetValue(0, Value("OK: all caches cleared"));
                                     }));
        ScalarFunction one({LogicalType::VARCHAR}, LogicalType::VARCHAR,
                           [cfs](DataChunk& args, ExpressionState&, Vector& r) {
                               r.SetValue(0, Value(ClearCacheFor(*cfs, args.data[0].GetValue(0))));
                           });
        // NULL reaches the function, which rejects it, instead of yielding NULL.
        one.SetNullHandling(FunctionNullHandling::SPECIAL_HANDLING);
        s.AddFunction(one);
        loader.RegisterFunction(s);
    }

    // Experimental, for the benchmarks (#68); see README "Metrics".  Volatile,
    // so that a query never reuses a value computed before its reads.  One
    // value per chunk: a constant vector.
    {
        ScalarFunction snapshot(
            "cloudfs_metrics_snapshot", {}, LogicalType::VARCHAR,
            [cfs](DataChunk&, ExpressionState&, Vector& r) {
                r.Reference(Value(MetricsSnapshotJson(cfs->GetHttpClient().Metrics().Snapshot())));
            });
        snapshot.SetVolatile();
        loader.RegisterFunction(snapshot);
        ScalarFunction reset("cloudfs_metrics_reset", {}, LogicalType::VARCHAR,
                             [cfs](DataChunk&, ExpressionState&, Vector& r) {
                                 cfs->GetHttpClient().Metrics().Reset();
                                 r.Reference(Value("OK: metrics reset"));
                             });
        reset.SetVolatile();
        loader.RegisterFunction(reset);
    }

    // Table functions: ls(), stat(), du()
    RegisterCloudTableFunctions(loader, cfs);
}

// ─────────────────────────────────────────────────────────────────────────────
void CloudfsExtension::Load(ExtensionLoader& loader) {
    LoadInternal(loader);
}
std::string CloudfsExtension::Name() {
    return "cloudfs";
}
std::string CloudfsExtension::Version() const {
#ifdef EXT_VERSION_CLOUDFS
    return EXT_VERSION_CLOUDFS;
#else
    return "v0.2.0";
#endif
}

} // namespace duckdb

extern "C" {
DUCKDB_EXTENSION_API void cloudfs_duckdb_cpp_init(duckdb::ExtensionLoader& loader) {
    duckdb::LoadInternal(loader);
}
DUCKDB_EXTENSION_API const char* cloudfs_version() {
    return duckdb::DuckDB::LibraryVersion();
}
} // extern "C"
