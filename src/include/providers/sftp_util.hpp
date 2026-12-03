#pragma once
// The parts of the SFTP backend that need neither libssh2 nor DuckDB: how a
// secret's options travel to the backend, how a URL's authority is read, how a
// host key fingerprint is written, and how a file is renamed over an existing
// one.
// Kept apart so that test/cpp/test_sftp_util.cpp can test them on their own.

#include <cctype>
#include <cstdlib>
#include <functional>
#include <map>
#include <string>

namespace duckdb {

// ─────────────────────────────────────────────────────────────────────────────
// SFTPCredential
// What an sftp secret gives the backend.  ICloudBackend passes credentials as
// one string, so the options are joined into it, each as
// "<name>=<length>:<value>".  The length prefix lets a value hold any byte: a
// Windows key path ("C:\Users\me\id_ed25519") or a passphrase with a ':' in it
// comes back exactly as it went in.
// ─────────────────────────────────────────────────────────────────────────────
struct SFTPCredential {
    // Field names.
    static constexpr const char* kMethod = "method"; // keyfile | agent | password
    static constexpr const char* kKeyPath = "key_path";
    static constexpr const char* kPassphrase = "passphrase";
    static constexpr const char* kPassword = "password"; // pragma: allowlist secret
    static constexpr const char* kUser = "user";
    static constexpr const char* kHost = "host";
    // Host key verification; see VerifyHostKey in sftp_backend.cpp.
    static constexpr const char* kKnownHosts = "known_hosts";
    static constexpr const char* kHostKeyFingerprint = "host_key_fingerprint";
    static constexpr const char* kHostKeyCheck = "host_key_check"; // strict (default) | off

    std::map<std::string, std::string> fields;

    std::string Get(const std::string& name) const {
        auto it = fields.find(name);
        return it == fields.end() ? std::string() : it->second;
    }
    // An empty value is the same as no value.
    void Set(const std::string& name, const std::string& value) {
        if (value.empty())
            fields.erase(name);
        else
            fields[name] = value;
    }

    std::string Join() const {
        std::string out;
        for (auto& field : fields)
            out += field.first + "=" + std::to_string(field.second.size()) + ":" + field.second;
        return out;
    }

    // False when the string was not made by Join().
    static bool Split(const std::string& joined, SFTPCredential& out) {
        out.fields.clear();
        size_t pos = 0;
        while (pos < joined.size()) {
            const auto eq = joined.find('=', pos);
            if (eq == std::string::npos || eq == pos)
                return false;
            const auto colon = joined.find(':', eq + 1);
            if (colon == std::string::npos || colon == eq + 1 || colon - eq - 1 > 18)
                return false;
            size_t length = 0;
            for (size_t i = eq + 1; i < colon; i++) {
                if (!std::isdigit((unsigned char)joined[i]))
                    return false;
                length = length * 10 + (size_t)(joined[i] - '0');
            }
            if (length > joined.size() - colon - 1)
                return false;
            out.fields[joined.substr(pos, eq - pos)] = joined.substr(colon + 1, length);
            pos = colon + 1 + length;
        }
        return true;
    }
};

// ─────────────────────────────────────────────────────────────────────────────
// SFTPAddress
// Where to connect and as whom: the URL's authority "[user@]host[:port]",
// completed with the secret's USER and checked against its HOST.
// ─────────────────────────────────────────────────────────────────────────────
struct SFTPAddress {
    std::string user;
    std::string host; // without the brackets of an IPv6 literal
    int port = 22;

    // "host:port", with brackets around an IPv6 literal.
    std::string HostPort() const {
        const bool v6 = host.find(':') != std::string::npos;
        return (v6 ? "[" + host + "]" : host) + ":" + std::to_string(port);
    }
    // The key of a cached connection.
    std::string Key() const { return user + "@" + HostPort(); }
};

inline std::string SFTPLower(std::string s) {
    for (auto& c : s)
        c = (char)std::tolower((unsigned char)c);
    return s;
}

// Reads "[user@]host[:port]".  The user may be empty: the secret can supply it.
inline bool ParseSFTPAuthority(const std::string& root, SFTPAddress& out, std::string& err) {
    out = SFTPAddress();
    std::string hostport = root;
    const auto at = root.rfind('@');
    if (at != std::string::npos) {
        out.user = root.substr(0, at);
        hostport = root.substr(at + 1);
    }

    // A bracketed IPv6 literal keeps its own colons: [::1]:2222.
    std::string port_text;
    bool has_port = false;
    if (!hostport.empty() && hostport.front() == '[') {
        const auto close = hostport.find(']');
        if (close == std::string::npos) {
            err = "sftp host '" + hostport + "' opens '[' without a closing ']'";
            return false;
        }
        out.host = hostport.substr(1, close - 1);
        const std::string after = hostport.substr(close + 1);
        if (!after.empty()) {
            if (after.front() != ':') {
                err = "sftp host '" + hostport + "' has text after ']' that is not ':port'";
                return false;
            }
            has_port = true;
            port_text = after.substr(1);
        }
    } else {
        const auto colon = hostport.find(':');
        out.host = hostport.substr(0, colon);
        if (colon != std::string::npos) {
            has_port = true;
            port_text = hostport.substr(colon + 1);
        }
    }

    if (has_port) {
        // Validated by hand: std::stoi throws on anything non-numeric, which
        // surfaced as a bare "Error: stoi" with no hint of what was wrong.
        if (port_text.empty() || port_text.size() > 5 ||
            port_text.find_first_not_of("0123456789") != std::string::npos) {
            err = "sftp port '" + port_text + "' is not a number (in '" + root + "')";
            return false;
        }
        const long port = std::strtol(port_text.c_str(), nullptr, 10);
        if (port < 1 || port > 65535) {
            err = "sftp port " + port_text + " is out of range 1-65535 (in '" + root + "')";
            return false;
        }
        out.port = (int)port;
    }
    if (out.host.empty()) {
        err = "sftp URL '" + root + "' has no host: sftp://[user@]host[:port]/path";
        return false;
    }
    return true;
}

// The URL's authority completed by the secret: USER when the URL names no
// user, and HOST, when set, as the only host the secret may be sent to.
inline bool ResolveSFTPAddress(const std::string& root, const SFTPCredential& cred,
                               SFTPAddress& out, std::string& err) {
    if (!ParseSFTPAuthority(root, out, err))
        return false;
    if (out.user.empty())
        out.user = cred.Get(SFTPCredential::kUser);
    if (out.user.empty()) {
        err = "sftp: no user for '" + root +
              "': put it in the URL (sftp://user@host/path) or set USER on the secret";
        return false;
    }
    std::string allowed = cred.Get(SFTPCredential::kHost);
    if (allowed.size() > 2 && allowed.front() == '[' && allowed.back() == ']')
        allowed = allowed.substr(1, allowed.size() - 2);
    if (!allowed.empty() && SFTPLower(allowed) != SFTPLower(out.host)) {
        err = "sftp: the secret is for HOST '" + allowed + "', not for '" + out.host +
              "'; give the secret a matching HOST, or a SCOPE per server";
        return false;
    }
    return true;
}

// ─────────────────────────────────────────────────────────────────────────────
// Host key fingerprints, written the way OpenSSH prints them
// (ssh-keygen -lf, ssh -v): "SHA256:" and the unpadded base64 of the digest.
// ─────────────────────────────────────────────────────────────────────────────
inline std::string SFTPFingerprint(const unsigned char* digest, size_t len) {
    static const char* const kAlphabet =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out = "SHA256:";
    for (size_t i = 0; i < len; i += 3) {
        const unsigned int b0 = digest[i];
        const unsigned int b1 = i + 1 < len ? digest[i + 1] : 0;
        const unsigned int b2 = i + 2 < len ? digest[i + 2] : 0;
        const unsigned int n = (b0 << 16) | (b1 << 8) | b2;
        out += kAlphabet[(n >> 18) & 63];
        out += kAlphabet[(n >> 12) & 63];
        if (i + 1 < len)
            out += kAlphabet[(n >> 6) & 63];
        if (i + 2 < len)
            out += kAlphabet[n & 63];
    }
    return out;
}

// A fingerprint as a user may paste it: with or without the "SHA256:" prefix
// (in any case) and base64 padding.  Empty when it is not a SHA256 digest in
// base64: 43 characters of the base64 alphabet.
inline std::string NormalizeSFTPFingerprint(std::string fp) {
    const std::string prefix = "sha256:";
    if (fp.size() >= prefix.size() && SFTPLower(fp.substr(0, prefix.size())) == prefix)
        fp = fp.substr(prefix.size());
    while (!fp.empty() && fp.back() == '=')
        fp.pop_back();
    if (fp.size() != 43)
        return "";
    for (char c : fp) {
        if (!std::isalnum((unsigned char)c) && c != '+' && c != '/')
            return "";
    }
    return "SHA256:" + fp;
}

// ─────────────────────────────────────────────────────────────────────────────
// ReplaceSFTPFile
// Renames src onto dst, replacing dst when it exists.  SFTP version 3, which
// OpenSSH speaks, has no "rename and overwrite": its rename fails when the
// destination exists.  The OpenSSH extension posix-rename@openssh.com does
// overwrite, atomically; when it is unavailable the existing file is moved
// aside first:
//
//   1. rename dst -> backup   (dst missing from here ...)
//   2. rename src -> dst      (... to here: readers get "not found")
//   3. remove backup
//
// A failure at 2 moves the backup back.  At every step either the original
// or the new file is reachable, under dst or, when even the move back fails,
// under the backup name that the error reports.
// ─────────────────────────────────────────────────────────────────────────────
struct SFTPRenameOps {
    // Each returns true on success; on failure it sets err.
    std::function<bool(const std::string& from, const std::string& to, std::string& err)> rename;
    std::function<bool(const std::string& path, std::string& err)> remove;
    // True when path exists; false when it does not or cannot be checked.
    std::function<bool(const std::string& path)> exists;
    // A name in dst's folder that is not in use, for the backup.
    std::function<std::string(const std::string& dst)> backup_name;
};

inline bool ReplaceSFTPFile(const SFTPRenameOps& ops, const std::string& src,
                            const std::string& dst, std::string& err) {
    std::string rename_err;
    if (ops.rename(src, dst, rename_err))
        return true;
    if (!ops.exists(dst)) {
        err = "sftp rename failed: " + src + " -> " + dst + " (" + rename_err + ")";
        return false;
    }

    const std::string backup = ops.backup_name(dst);
    std::string step_err;
    if (!ops.rename(dst, backup, step_err)) {
        err = "sftp rename failed: cannot move the existing " + dst + " aside to replace it (" +
              step_err + ")";
        return false;
    }
    if (!ops.rename(src, dst, step_err)) {
        std::string back_err;
        if (ops.rename(backup, dst, back_err)) {
            err = "sftp rename failed: " + src + " -> " + dst + " (" + step_err +
                  "); the existing file was kept";
        } else {
            err = "sftp rename failed: " + src + " -> " + dst + " (" + step_err +
                  "), and moving the existing file back failed too (" + back_err +
                  "): it is now at " + backup;
        }
        return false;
    }
    std::string remove_err;
    // The new file is in place; a backup that cannot be removed is left over
    // but the replace itself succeeded.
    ops.remove(backup, remove_err);
    return true;
}

} // namespace duckdb
