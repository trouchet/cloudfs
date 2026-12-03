#include "providers/sftp_backend.hpp"

#include "providers/sftp_util.hpp"

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <memory>
#include <random>
#include <sstream>
#include <vector>

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
using socket_fd_t = SOCKET;
static const socket_fd_t kInvalidSocket = INVALID_SOCKET;
static void close_socket(socket_fd_t fd) {
    closesocket(fd);
}
#ifndef SHUT_RDWR
#define SHUT_RDWR SD_BOTH
#endif
#else
#include <cerrno>

#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>
using socket_fd_t = int;
static const socket_fd_t kInvalidSocket = -1;
static void close_socket(socket_fd_t fd) {
    ::close(fd);
}
#endif

namespace duckdb {

// ─── libssh2 one-time init ────────────────────────────────────────────────────
struct Libssh2Init {
    Libssh2Init() { libssh2_init(0); }
    ~Libssh2Init() { libssh2_exit(); }
};
static Libssh2Init g_ssh2_init;

// ─── SSHConnection::Close ─────────────────────────────────────────────────────
void SSHConnection::Close() {
    // A broken session's goodbye would only wait for a server that is gone or
    // not answering: with the socket shut down it fails at once.
    if (broken && socket_fd != kInvalidSocket)
        ::shutdown(socket_fd, SHUT_RDWR);
    if (sftp) {
        libssh2_sftp_shutdown(sftp);
        sftp = nullptr;
    }
    if (session) {
        libssh2_session_disconnect(session, "Bye");
        libssh2_session_free(session);
        session = nullptr;
    }
    if (socket_fd != kInvalidSocket) {
        close_socket(socket_fd);
        socket_fd = kInvalidSocket;
    }
    broken = false;
}

// The server stopped answering: whatever libssh2 was waiting for may still
// arrive, so the session cannot be used again.  Shutting the socket down makes
// the goodbye messages of the later Close() fail at once instead of waiting
// for the server a second time.
void SSHConnection::Abandon() {
    if (socket_fd != kInvalidSocket)
        ::shutdown(socket_fd, SHUT_RDWR);
    broken = true;
}

static std::string TimeoutText(int64_t seconds) {
    return "timed out: no answer from the server for " + std::to_string(seconds) + " s (" +
           SFTPBackend::kTimeoutSetting + ")";
}

// After a failed libssh2 call: true, with err set and the connection
// abandoned, when the call gave up waiting for the server.
static bool TimedOut(SSHConnection& conn, const std::string& what, std::string& err) {
    if (!conn.session || libssh2_session_last_errno(conn.session) != LIBSSH2_ERROR_TIMEOUT)
        return false;
    err = what + ": " + TimeoutText(conn.timeout_s);
    conn.timed_out = true;
    conn.Abandon();
    return true;
}

// After a failed libssh2 call: true, with err set and the connection
// abandoned, when the session itself failed: the server stopped answering
// (TimedOut) or the connection was lost.  False when the server answered with
// a status (no such file, permission denied, ...): the session is fine, and
// the caller reports the status.
static bool SessionFailed(SSHConnection& conn, const std::string& what, std::string& err) {
    if (TimedOut(conn, what, err))
        return true;
    const int code = conn.session ? libssh2_session_last_errno(conn.session) : 0;
    if (code == 0 || code == LIBSSH2_ERROR_SFTP_PROTOCOL || code == LIBSSH2_ERROR_BUFFER_TOO_SMALL)
        return false;
    char* msg = nullptr;
    libssh2_session_last_error(conn.session, &msg, nullptr, 0);
    err = what + " (connection lost: " +
          (msg && *msg ? std::string(msg) : "libssh2 error " + std::to_string(code)) + ")";
    conn.Abandon();
    return true;
}

// ─── URL parsing ──────────────────────────────────────────────────────────────
// sftp://user@host:port/path
bool SFTPBackend::ParseUrl(const std::string& url, std::string& out_root, std::string& out_path,
                           std::string& err) const {
    const std::string pfx = "sftp://";
    if (url.substr(0, pfx.size()) != pfx) {
        err = "not sftp://";
        return false;
    }
    std::string rest = url.substr(pfx.size());

    // Find first '/' that separates authority from path
    auto slash = rest.find('/');
    out_root = (slash == std::string::npos) ? rest : rest.substr(0, slash);
    out_path = (slash == std::string::npos) ? "/" : rest.substr(slash);
    return true;
}

// ─── Connection management ────────────────────────────────────────────────────
// libssh2 reports SFTP failures as a numeric status. "(sftp error 3)" tells a
// user nothing; the common ones are worth spelling out, and permission denied
// in particular was being reported as if the server had not explained itself.
static std::string SftpErrorText(unsigned long code) {
    switch (code) {
    case LIBSSH2_FX_NO_SUCH_FILE:
        return "no such file";
    case LIBSSH2_FX_NO_SUCH_PATH:
        return "no such path";
    case LIBSSH2_FX_PERMISSION_DENIED:
        return "permission denied";
    case LIBSSH2_FX_FAILURE:
        return "the server rejected the operation";
    case LIBSSH2_FX_OP_UNSUPPORTED:
        return "operation not supported by the server";
    case LIBSSH2_FX_FILE_ALREADY_EXISTS:
        return "already exists";
    case LIBSSH2_FX_WRITE_PROTECT:
        return "write protected";
    case LIBSSH2_FX_NO_SPACE_ON_FILESYSTEM:
        return "no space left on the server";
    case LIBSSH2_FX_QUOTA_EXCEEDED:
        return "quota exceeded";
    case LIBSSH2_FX_DIR_NOT_EMPTY:
        return "directory not empty";
    case LIBSSH2_FX_NOT_A_DIRECTORY:
        return "not a directory";
    case LIBSSH2_FX_INVALID_FILENAME:
        return "invalid file name";
    default:
        return "sftp status " + std::to_string(code);
    }
}

static bool SetNonBlocking(socket_fd_t fd, bool on) {
#ifdef _WIN32
    u_long mode = on ? 1 : 0;
    return ioctlsocket(fd, FIONBIO, &mode) == 0;
#else
    const int flags = fcntl(fd, F_GETFL, 0);
    return flags >= 0 && fcntl(fd, F_SETFL, on ? (flags | O_NONBLOCK) : (flags & ~O_NONBLOCK)) == 0;
#endif
}

// Connects within timeout_s: a host that drops the SYN would otherwise keep
// connect() waiting for the system's limit, minutes on Linux.
static bool ConnectWithTimeout(socket_fd_t fd, const struct addrinfo* ai, int64_t timeout_s,
                               bool& timed_out) {
    if (!SetNonBlocking(fd, true))
        return false;
    if (::connect(fd, ai->ai_addr, (int)ai->ai_addrlen) != 0) {
#ifdef _WIN32
        if (WSAGetLastError() != WSAEWOULDBLOCK)
            return false;
        fd_set writable, failed;
        FD_ZERO(&writable);
        FD_ZERO(&failed);
        FD_SET(fd, &writable);
        FD_SET(fd, &failed);
        timeval tv;
        tv.tv_sec = (long)timeout_s;
        tv.tv_usec = 0;
        const int ready = select(0, nullptr, &writable, &failed, &tv);
#else
        if (errno != EINPROGRESS)
            return false;
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        int ready;
        do {
            ready = poll(&pfd, 1, (int)(timeout_s * 1000));
        } while (ready < 0 && errno == EINTR);
#endif
        if (ready == 0)
            timed_out = true;
        if (ready <= 0)
            return false;
        int so_error = 0;
        socklen_t so_len = sizeof(so_error);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, (char*)&so_error, &so_len) != 0 || so_error != 0)
            return false;
    }
    return SetNonBlocking(fd, false);
}

static socket_fd_t ConnectSocket(const std::string& host, int port, int64_t timeout_s,
                                 std::string& err) {
    struct addrinfo hints = {};
    struct addrinfo* res = nullptr;
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    std::string port_str = std::to_string(port);
    if (getaddrinfo(host.c_str(), port_str.c_str(), &hints, &res) != 0) {
        err = "DNS resolution failed for: " + host;
        return kInvalidSocket;
    }
    // Every address of the host in turn, as ssh does.
    bool timed_out = false;
    for (auto* ai = res; ai; ai = ai->ai_next) {
        socket_fd_t fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (fd == kInvalidSocket)
            continue;
        if (ConnectWithTimeout(fd, ai, timeout_s, timed_out)) {
            freeaddrinfo(res);
            return fd;
        }
        close_socket(fd);
    }
    freeaddrinfo(res);
    err = "TCP connect failed to " + host + ":" + port_str;
    if (timed_out)
        err += ": " + TimeoutText(timeout_s);
    return kInvalidSocket;
}

// ─── Host key verification ────────────────────────────────────────────────────
// The server's key is checked right after the handshake, before any
// credential is sent: against HOST_KEY_FINGERPRINT when the secret pins one,
// otherwise against a known_hosts file (KNOWN_HOSTS, or ~/.ssh/known_hosts).
// An unknown or different key fails the connection.  HOST_KEY_CHECK 'off'
// skips the check, for throwaway test servers only.

static std::string DefaultKnownHostsPath() {
#ifdef _WIN32
    const char* home = std::getenv("USERPROFILE");
#else
    const char* home = std::getenv("HOME");
#endif
    return home && *home ? std::string(home) + "/.ssh/known_hosts" : std::string();
}

static const char* HostKeyAlgorithm(int type) {
    switch (type) {
    case LIBSSH2_HOSTKEY_TYPE_RSA:
        return "ssh-rsa";
    case LIBSSH2_HOSTKEY_TYPE_DSS:
        return "ssh-dss";
    case LIBSSH2_HOSTKEY_TYPE_ECDSA_256:
        return "ecdsa-sha2-nistp256";
    case LIBSSH2_HOSTKEY_TYPE_ECDSA_384:
        return "ecdsa-sha2-nistp384";
    case LIBSSH2_HOSTKEY_TYPE_ECDSA_521:
        return "ecdsa-sha2-nistp521";
    case LIBSSH2_HOSTKEY_TYPE_ED25519:
        return "ssh-ed25519";
    default:
        return "unknown";
    }
}

static int KnownHostKeyType(int type) {
    switch (type) {
    case LIBSSH2_HOSTKEY_TYPE_RSA:
        return LIBSSH2_KNOWNHOST_KEY_SSHRSA;
    case LIBSSH2_HOSTKEY_TYPE_DSS:
        return LIBSSH2_KNOWNHOST_KEY_SSHDSS;
    case LIBSSH2_HOSTKEY_TYPE_ECDSA_256:
        return LIBSSH2_KNOWNHOST_KEY_ECDSA_256;
    case LIBSSH2_HOSTKEY_TYPE_ECDSA_384:
        return LIBSSH2_KNOWNHOST_KEY_ECDSA_384;
    case LIBSSH2_HOSTKEY_TYPE_ECDSA_521:
        return LIBSSH2_KNOWNHOST_KEY_ECDSA_521;
    case LIBSSH2_HOSTKEY_TYPE_ED25519:
        return LIBSSH2_KNOWNHOST_KEY_ED25519;
    default:
        return LIBSSH2_KNOWNHOST_KEY_UNKNOWN;
    }
}

static bool VerifyHostKey(LIBSSH2_SESSION* session, const SFTPAddress& addr,
                          const SFTPCredential& cred, std::string& err) {
    if (cred.Get(SFTPCredential::kHostKeyCheck) == "off")
        return true;

    size_t key_len = 0;
    int key_type = LIBSSH2_HOSTKEY_TYPE_UNKNOWN;
    const char* key = libssh2_session_hostkey(session, &key_len, &key_type);
    const char* digest = libssh2_hostkey_hash(session, LIBSSH2_HOSTKEY_HASH_SHA256);
    if (!key || !digest) {
        err = "sftp: cannot read the host key of " + addr.HostPort();
        return false;
    }
    const std::string fingerprint = SFTPFingerprint((const unsigned char*)digest, 32);
    const std::string presented = std::string(HostKeyAlgorithm(key_type)) + " key " + fingerprint;

    const std::string pinned = cred.Get(SFTPCredential::kHostKeyFingerprint);
    if (!pinned.empty()) {
        if (NormalizeSFTPFingerprint(pinned) == fingerprint)
            return true;
        err = "sftp: the host key of " + addr.HostPort() +
              " does not match HOST_KEY_FINGERPRINT: the server presented the " + presented +
              ", the secret expects " + pinned +
              ". If the server's key was replaced on purpose, update HOST_KEY_FINGERPRINT; "
              "otherwise something may be impersonating the server.";
        return false;
    }

    std::string path = cred.Get(SFTPCredential::kKnownHosts);
    const bool explicit_path = !path.empty();
    if (!explicit_path)
        path = DefaultKnownHostsPath();

    LIBSSH2_KNOWNHOSTS* hosts = libssh2_knownhost_init(session);
    if (!hosts) {
        err = "sftp: cannot check the host key of " + addr.HostPort() + " (out of memory)";
        return false;
    }
    // A missing default file means no host is known yet: the check fails below
    // with the instructions to trust this one.
    if (!path.empty() &&
        libssh2_knownhost_readfile(hosts, path.c_str(), LIBSSH2_KNOWNHOST_FILE_OPENSSH) < 0 &&
        explicit_path) {
        libssh2_knownhost_free(hosts);
        err = "sftp: cannot read KNOWN_HOSTS '" + path + "'";
        return false;
    }
    struct libssh2_knownhost* found = nullptr;
    const int check = libssh2_knownhost_checkp(
        hosts, addr.host.c_str(), addr.port, key, key_len,
        LIBSSH2_KNOWNHOST_TYPE_PLAIN | LIBSSH2_KNOWNHOST_KEYENC_RAW | KnownHostKeyType(key_type),
        &found);
    libssh2_knownhost_free(hosts);

    const std::string file = path.empty() ? std::string("~/.ssh/known_hosts") : path;
    const std::string entry =
        addr.port == 22 ? addr.host : "[" + addr.host + "]:" + std::to_string(addr.port);
    const std::string scan = "ssh-keyscan " +
                             (addr.port == 22 ? "" : "-p " + std::to_string(addr.port) + " ") +
                             addr.host + " >> " + file;
    switch (check) {
    case LIBSSH2_KNOWNHOST_CHECK_MATCH:
        return true;
    case LIBSSH2_KNOWNHOST_CHECK_MISMATCH:
        err = "sftp: the host key of " + addr.HostPort() +
              " has CHANGED: the server presented the " + presented + ", which is not the key " +
              file + " has for " + entry +
              ". Either the server's key was replaced, or something is impersonating the "
              "server. If the change is expected, remove the old entry (ssh-keygen -R '" +
              entry + "' -f " + file + ") and add the new one, or set HOST_KEY_FINGERPRINT '" +
              fingerprint + "' on the secret.";
        return false;
    case LIBSSH2_KNOWNHOST_CHECK_NOTFOUND:
        err = "sftp: the host key of " + addr.HostPort() +
              " is not known: the server presented the " + presented + ", and " + file +
              " has no entry for " + entry +
              ". If that is the server's key (ssh-keygen -lf on its host key, or ask its "
              "administrator), trust it with: " +
              scan + ", or set HOST_KEY_FINGERPRINT '" + fingerprint + "' on the secret.";
        return false;
    default:
        err = "sftp: cannot check the host key of " + addr.HostPort() + " against " + file;
        return false;
    }
}

// Opens and authenticates a session; nullptr, with err set, when it cannot.
static std::unique_ptr<SSHConnection> Connect(const SFTPAddress& addr, const SFTPCredential& cred,
                                              int64_t timeout_s, std::string& err) {
    const std::string& user = addr.user;
    std::unique_ptr<SSHConnection> conn(new SSHConnection());
    conn->timeout_s = timeout_s;
    conn->socket_fd = ConnectSocket(addr.host, addr.port, timeout_s, err);
    if (conn->socket_fd == kInvalidSocket)
        return nullptr;

    conn->session = libssh2_session_init();
    if (!conn->session) {
        err = "libssh2_session_init failed";
        return nullptr;
    }

    libssh2_session_set_blocking(conn->session, 1);
    // Every blocking libssh2 call (handshake, authentication, each SFTP
    // request) fails with LIBSSH2_ERROR_TIMEOUT after this long.
    libssh2_session_set_timeout(conn->session, (long)(timeout_s * 1000));
    if (libssh2_session_handshake(conn->session, conn->socket_fd) != 0) {
        const std::string what = "SSH handshake with " + addr.HostPort() + " failed";
        if (TimedOut(*conn, what, err))
            return nullptr;
        char* msg;
        libssh2_session_last_error(conn->session, &msg, nullptr, 0);
        err = what + ": " + std::string(msg);
        return nullptr;
    }

    // Before any credential is sent.
    if (!VerifyHostKey(conn->session, addr, cred, err))
        return nullptr;

    // Authenticate
    const std::string method = cred.Get(SFTPCredential::kMethod);
    int rc = -1;
    if (method == "keyfile") {
        const std::string keyfile = cred.Get(SFTPCredential::kKeyPath);
        const std::string passphrase = cred.Get(SFTPCredential::kPassphrase);
        // libssh2 derives the public key from the private one when given no
        // file for it, so <KEY_PATH>.pub is optional.  It is still passed when
        // present, for libssh2 builds whose crypto backend cannot derive it.
        std::string pubkey = keyfile + ".pub";
        if (!std::ifstream(pubkey))
            pubkey.clear();
        rc = libssh2_userauth_publickey_fromfile(
            conn->session, user.c_str(), pubkey.empty() ? nullptr : pubkey.c_str(), keyfile.c_str(),
            passphrase.empty() ? nullptr : passphrase.c_str());
    } else if (method == "agent") {
        LIBSSH2_AGENT* agent = libssh2_agent_init(conn->session);
        libssh2_agent_connect(agent);
        libssh2_agent_list_identities(agent);
        struct libssh2_agent_publickey *identity = nullptr, *prev = nullptr;
        while (!libssh2_agent_get_identity(agent, &identity, prev)) {
            if (libssh2_agent_userauth(agent, user.c_str(), identity) == 0) {
                rc = 0;
                break;
            }
            prev = identity;
        }
        libssh2_agent_free(agent);
    } else if (method == "password") {
        const std::string pw = cred.Get(SFTPCredential::kPassword);
        rc = libssh2_userauth_password(conn->session, user.c_str(), pw.c_str());
    }

    if (rc != 0) {
        if (TimedOut(*conn, "SSH auth failed for user '" + user + "'", err))
            return nullptr;
        char* msg;
        libssh2_session_last_error(conn->session, &msg, nullptr, 0);
        err = "SSH auth failed for user '" + user + "': " + std::string(msg);
        return nullptr;
    }

    conn->sftp = libssh2_sftp_init(conn->session);
    if (!conn->sftp) {
        if (!TimedOut(*conn, "SFTP init failed", err))
            err = "SFTP init failed";
        return nullptr;
    }
    return conn;
}

bool SFTPBackend::WithConnection(const std::string& root, const std::string& token,
                                 std::string& err,
                                 const std::function<bool(SSHConnection&, std::string&)>& op) {
    SFTPCredential cred;
    if (!SFTPCredential::Split(token, cred)) {
        err = "sftp: the credential is not in the expected format";
        return false;
    }
    SFTPAddress addr;
    if (!ResolveSFTPAddress(root, cred, addr, err))
        return false;
    // Read on every call, so that a changed setting applies to open sessions.
    const int64_t timeout_s = std::max<int64_t>(1, timeout_s_ ? timeout_s_() : kDefaultTimeoutS);
    // Sessions are pooled per server and user; the credential selects the
    // generation, so two secrets for one server never share a session.
    return SFTPRunPooled<SSHConnection>(
        pool_, addr.Key(), token, [&](std::string& e) { return Connect(addr, cred, timeout_s, e); },
        [&](SSHConnection& c) {
            c.timeout_s = timeout_s;
            libssh2_session_set_timeout(c.session, (long)(timeout_s * 1000));
        },
        op, err);
}

// ─── Stat ─────────────────────────────────────────────────────────────────────
bool SFTPBackend::Stat(const std::string& root, const std::string& path, const std::string& token,
                       CloudItem& out, std::string& err) {
    return WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        LIBSSH2_SFTP_ATTRIBUTES attrs{};
        if (libssh2_sftp_stat(conn.sftp, path.c_str(), &attrs) != 0) {
            if (SessionFailed(conn, "sftp stat failed: " + path, e))
                return false;
            auto sftp_err = libssh2_sftp_last_error(conn.sftp);
            if (sftp_err == LIBSSH2_FX_NO_SUCH_FILE || sftp_err == LIBSSH2_FX_NO_SUCH_PATH)
                e = CloudError::NotFound(path);
            else
                e = "sftp stat failed: " + path + " (" + SftpErrorText(sftp_err) + ")";
            return false;
        }
        out.id = path; // SFTP uses paths as IDs
        out.path = path;
        out.name = path.substr(path.rfind('/') + 1);
        out.size = (int64_t)attrs.filesize;
        out.is_folder = LIBSSH2_SFTP_S_ISDIR(attrs.permissions);
        out.modified_time_ms = (int64_t)attrs.mtime * 1000;
        return true;
    });
}

// ─── ReadRange ────────────────────────────────────────────────────────────────
int64_t SFTPBackend::ReadRange(const CloudItem& item, const std::string& root,
                               const std::string& token, int64_t off, int64_t len, char* buf,
                               std::string& err) {
    int64_t total_read = 0;
    const bool ok = WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        total_read = 0; // a retry reads the whole range again
        LIBSSH2_SFTP_HANDLE* fh =
            libssh2_sftp_open(conn.sftp, item.path.c_str(), LIBSSH2_FXF_READ, 0);
        if (!fh) {
            if (SessionFailed(conn, "sftp open failed: " + item.path, e))
                return false;
            e = "sftp open failed: " + item.path + " (" +
                SftpErrorText(libssh2_sftp_last_error(conn.sftp)) + ")";
            return false;
        }

        libssh2_sftp_seek64(fh, (libssh2_uint64_t)off);

        while (total_read < len) {
            auto n = libssh2_sftp_read(fh, buf + total_read, (size_t)(len - total_read));
            if (n == 0)
                break; // EOF
            if (n < 0) {
                if (!SessionFailed(conn, "sftp read failed: " + item.path, e))
                    e = "sftp read failed: " + item.path + " (" +
                        SftpErrorText(libssh2_sftp_last_error(conn.sftp)) + ")";
                libssh2_sftp_close(fh);
                return false;
            }
            total_read += n;
        }
        // The data is in; a close that fails only tells whether the session
        // is still good for the next operation.
        std::string ignored;
        if (libssh2_sftp_close(fh) != 0)
            SessionFailed(conn, "sftp close failed", ignored);
        return true;
    });
    return ok ? total_read : -1;
}

// ─── ListFolder ───────────────────────────────────────────────────────────────
bool SFTPBackend::ListFolder(const std::string& root, const std::string& folder_id,
                             const std::string& token,
                             const std::function<void(const CloudItem&)>& cb, std::string& cursor,
                             std::string& err) {
    if (!cursor.empty()) {
        cursor.clear();
        return true;
    } // SFTP has no pagination

    // Entries are collected first and handed to `cb` once the listing is
    // complete, so that a retry on a new session cannot report one twice.
    std::vector<CloudItem> items;
    const bool ok = WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        items.clear();
        LIBSSH2_SFTP_HANDLE* dh = libssh2_sftp_opendir(conn.sftp, folder_id.c_str());
        if (!dh) {
            if (SessionFailed(conn, "sftp opendir failed: " + folder_id, e))
                return false;
            e = "sftp opendir failed: " + folder_id + " (" +
                SftpErrorText(libssh2_sftp_last_error(conn.sftp)) + ")";
            return false;
        }

        char name_buf[512];
        char longentry[512];
        LIBSSH2_SFTP_ATTRIBUTES attrs{};

        while (true) {
            int rc = libssh2_sftp_readdir_ex(dh, name_buf, sizeof(name_buf), longentry,
                                             sizeof(longentry), &attrs);
            if (rc < 0 && SessionFailed(conn, "sftp listing failed: " + folder_id, e)) {
                libssh2_sftp_closedir(dh);
                return false;
            }
            if (rc <= 0)
                break;
            std::string name(name_buf);
            if (name == "." || name == "..")
                continue;

            CloudItem c;
            c.name = name;
            c.path = folder_id + (folder_id.back() == '/' ? "" : "/") + name;
            c.id = c.path;
            c.size = (int64_t)attrs.filesize;
            c.is_folder = LIBSSH2_SFTP_S_ISDIR(attrs.permissions);
            c.modified_time_ms = (int64_t)attrs.mtime * 1000;
            items.push_back(std::move(c));
        }
        libssh2_sftp_closedir(dh);
        return true;
    });
    if (!ok)
        return false;
    for (auto& item : items)
        cb(item);
    cursor.clear();
    return true;
}

// ─── Write (streaming, no session needed) ────────────────────────────────────
bool SFTPBackend::CreateUploadSession(const std::string& root, const std::string& parent_id,
                                      const std::string& name, int64_t, const std::string& token,
                                      CloudUploadSession& out, std::string& err) {
    // Encode destination path in upload_url; store root in item_id so AbortUpload can reconnect.
    out.upload_url = parent_id + "/" + name;
    out.item_id = root;
    out.chunk_size_bytes = 4 * 1024 * 1024; // 4 MiB
    out.total_size_bytes = -1;
    return true;
}

bool SFTPBackend::UploadChunk(const CloudUploadSession& s, const char* data, int64_t off,
                              int64_t size, bool last, const std::string& token, std::string& err) {
    // Each chunk opens the file, writes at its offset and closes it, on
    // whichever pooled session is free: no remote handle outlives a chunk.
    // That also makes a chunk safe to run again on a new session after the
    // connection was lost: it writes the same bytes at the same offset, and
    // the first chunk truncates the file again before any later one is sent.
    // (A lost connection is noticed when the server's side has closed, so the
    // old session sends nothing after the retry starts; a timeout, where that
    // is not certain, is not retried.)
    const std::string& root = s.item_id.empty() ? "" : s.item_id; // set by filesystem layer
    return WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        // Only the first chunk creates the file.  A later chunk whose file is
        // gone (removed by DuckDB after a failed COPY, or by someone else)
        // must fail: recreating it and seeking to the chunk's offset left a
        // file of the full size whose first bytes were all NUL (#102).
        unsigned long open_flags = LIBSSH2_FXF_WRITE;
        if (off == 0)
            open_flags |= LIBSSH2_FXF_CREAT | LIBSSH2_FXF_TRUNC;
        LIBSSH2_SFTP_HANDLE* fh =
            libssh2_sftp_open(conn.sftp, s.upload_url.c_str(), open_flags, 0644);
        if (!fh) {
            if (SessionFailed(conn, "sftp open for write failed: " + s.upload_url, e))
                return false;
            const auto status = libssh2_sftp_last_error(conn.sftp);
            if (off > 0 && status == LIBSSH2_FX_NO_SUCH_FILE)
                e = "sftp upload failed: " + s.upload_url + " was removed while being written";
            else
                e = "sftp open for write failed: " + s.upload_url + " (" + SftpErrorText(status) +
                    ")";
            return false;
        }

        libssh2_sftp_seek64(fh, (libssh2_uint64_t)off);
        int64_t written = 0;
        while (written < size) {
            auto n = libssh2_sftp_write(fh, data + written, (size_t)(size - written));
            if (n < 0) {
                if (!SessionFailed(conn, "sftp write failed: " + s.upload_url, e))
                    e = "sftp write failed: " + s.upload_url + " (" +
                        SftpErrorText(libssh2_sftp_last_error(conn.sftp)) + ")";
                libssh2_sftp_close(fh);
                return false;
            }
            written += n;
        }
        if (libssh2_sftp_close(fh) != 0) {
            if (!SessionFailed(conn, "sftp write failed: " + s.upload_url, e))
                e = "sftp close after write failed: " + s.upload_url + " (" +
                    SftpErrorText(libssh2_sftp_last_error(conn.sftp)) + ")";
            return false;
        }
        return true;
    });
}

// ─── Delete / CreateFolder ────────────────────────────────────────────────────
static bool IsNoSuchFile(unsigned long status) {
    return status == LIBSSH2_FX_NO_SUCH_FILE || status == LIBSSH2_FX_NO_SUCH_PATH;
}

bool SFTPBackend::DeleteItem(const std::string& root, const std::string& id,
                             const std::string& token, std::string& err) {
    int attempt = 0;
    return WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        const bool retrying = attempt++ > 0;
        // Try file first, then directory
        if (libssh2_sftp_unlink(conn.sftp, id.c_str()) == 0)
            return true;
        if (SessionFailed(conn, "sftp delete failed: " + id, e))
            return false;
        if (libssh2_sftp_rmdir(conn.sftp, id.c_str()) == 0)
            return true;
        if (SessionFailed(conn, "sftp delete failed: " + id, e))
            return false;
        const auto status = libssh2_sftp_last_error(conn.sftp);
        // Run again because the connection was lost: the first attempt may
        // have removed it before the connection went, and gone is what was
        // asked for.
        if (retrying && IsNoSuchFile(status))
            return true;
        e = "sftp delete failed: " + id + " (" + SftpErrorText(status) + ")";
        return false;
    });
}

bool SFTPBackend::CreateFolder(const std::string& root, const std::string& parent_id,
                               const std::string& name, const std::string& token, CloudItem& out,
                               std::string& err) {
    std::string path = parent_id + "/" + name;
    int attempt = 0;
    return WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        const bool retrying = attempt++ > 0;
        if (libssh2_sftp_mkdir(conn.sftp, path.c_str(),
                               LIBSSH2_SFTP_S_IRWXU | LIBSSH2_SFTP_S_IRGRP |
                                   LIBSSH2_SFTP_S_IXGRP) != 0) {
            if (SessionFailed(conn, "sftp mkdir failed: " + path, e))
                return false;
            const auto status = libssh2_sftp_last_error(conn.sftp);
            // Run again because the connection was lost: the first attempt
            // may have made the folder before the connection went.
            LIBSSH2_SFTP_ATTRIBUTES attrs{};
            if (!(retrying && libssh2_sftp_lstat(conn.sftp, path.c_str(), &attrs) == 0 &&
                  LIBSSH2_SFTP_S_ISDIR(attrs.permissions))) {
                e = "sftp mkdir failed: " + path + " (" + SftpErrorText(status) + ")";
                return false;
            }
        }
        out.id = path;
        out.path = path;
        out.name = name;
        out.is_folder = true;
        return true;
    });
}

bool SFTPBackend::MoveItem(const std::string& root, const CloudItem& src_item,
                           const CloudItem& dst_parent, const std::string& dst_name,
                           const std::string& token, std::string& err) {
    const std::string& src_path = src_item.id;
    const std::string dst_dir = dst_parent.id == "/" ? "" : dst_parent.id;
    const std::string dst_path = dst_dir + "/" + dst_name;
    const std::string what = "sftp rename failed: " + src_path + " -> " + dst_path;

    return WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        LIBSSH2_SFTP* sftp = conn.sftp;
        // A rename must not be sent twice: if the connection is lost after
        // it was sent, whether it took effect is unknown, and running it again
        // could fail on a source that is already gone or, in the swap below,
        // move the new file aside.  So the session is first checked with a
        // request that is harmless to repeat; a session the server dropped
        // while it sat in the pool is found here, and the move runs on a new
        // one.
        LIBSSH2_SFTP_ATTRIBUTES probe{};
        if (libssh2_sftp_lstat(sftp, src_path.c_str(), &probe) != 0 && SessionFailed(conn, what, e))
            return false;
        conn.committed = true;

        bool ok = false;
        bool done = false;
#ifdef libssh2_sftp_posix_rename
        // libssh2 1.11.1 and later: OpenSSH's posix-rename@openssh.com
        // replaces the destination atomically.  libssh2 refuses it without a
        // round trip when the server does not offer the extension; the swap
        // below follows.
        if (libssh2_sftp_posix_rename_ex(sftp, src_path.data(), src_path.size(), dst_path.data(),
                                         dst_path.size()) == 0) {
            ok = done = true;
        } else if (SessionFailed(conn, what, e)) {
            done = true;
        }
#endif
        if (!done) {
            SFTPRenameOps ops;
            SSHConnection* c = &conn;
            ops.rename = [sftp, c](const std::string& from, const std::string& to,
                                   std::string& re) {
                // SFTP version 3 has no rename flags: an existing destination
                // makes OpenSSH fail the rename, whatever is asked here.
                if (libssh2_sftp_rename_ex(sftp, from.data(), (unsigned int)from.size(), to.data(),
                                           (unsigned int)to.size(),
                                           LIBSSH2_SFTP_RENAME_OVERWRITE |
                                               LIBSSH2_SFTP_RENAME_ATOMIC |
                                               LIBSSH2_SFTP_RENAME_NATIVE) == 0)
                    return true;
                if (!SessionFailed(*c, "rename", re))
                    re = SftpErrorText(libssh2_sftp_last_error(sftp));
                return false;
            };
            ops.remove = [sftp, c](const std::string& path, std::string& re) {
                if (libssh2_sftp_unlink(sftp, path.c_str()) == 0)
                    return true;
                if (!SessionFailed(*c, "remove", re))
                    re = SftpErrorText(libssh2_sftp_last_error(sftp));
                return false;
            };
            ops.exists = [sftp](const std::string& path) {
                LIBSSH2_SFTP_ATTRIBUTES attrs{};
                return libssh2_sftp_lstat(sftp, path.c_str(), &attrs) == 0;
            };
            ops.backup_name = [dst_dir, dst_name](const std::string&) {
                std::random_device rd;
                char suffix[17];
                snprintf(suffix, sizeof(suffix), "%08x%08x", rd(), rd());
                return dst_dir + "/." + dst_name + ".cloudfs-old-" + suffix;
            };
            ok = ReplaceSFTPFile(ops, src_path, dst_path, e);
        }
        if (!ok && conn.broken)
            e += "; the connection was lost during the rename, so whether " + dst_path +
                 " was replaced is unknown";
        return ok;
    });
}

bool SFTPBackend::AbortUpload(const CloudUploadSession& session, const std::string& token,
                              std::string& err) {
    // upload_url contains the remote file path; item_id is used as root (user@host:port)
    if (session.upload_url.empty())
        return true;
    const std::string& root = session.item_id.empty() ? "" : session.item_id;
    const std::string what = "sftp: cannot remove the partial file " + session.upload_url;
    bool ran = false;
    const bool ok = WithConnection(root, token, err, [&](SSHConnection& conn, std::string& e) {
        ran = true;
        // The upload writes the destination itself, so aborting it removes
        // what was written.  A file that is already gone is what we want,
        // which also makes this safe to run again on a new session.
        if (libssh2_sftp_unlink(conn.sftp, session.upload_url.c_str()) == 0)
            return true;
        if (SessionFailed(conn, what, e))
            return false;
        const auto status = libssh2_sftp_last_error(conn.sftp);
        if (!IsNoSuchFile(status)) {
            e = what + " (" + SftpErrorText(status) + ")";
            return false;
        }
        return true;
    });
    if (!ok && !ran)
        err = what + ": " + err;
    return ok;
}

} // namespace duckdb
