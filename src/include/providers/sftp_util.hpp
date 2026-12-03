#pragma once
// The parts of the SFTP backend that need neither libssh2 nor DuckDB: how a
// secret's options travel to the backend, and how a URL's authority is read.
// Kept apart so that test/cpp/test_sftp_util.cpp can test them on their own.

#include <cctype>
#include <cstdlib>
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

    // The key of a cached connection.
    std::string Key() const {
        const bool v6 = host.find(':') != std::string::npos;
        return user + "@" + (v6 ? "[" + host + "]" : host) + ":" + std::to_string(port);
    }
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

} // namespace duckdb
