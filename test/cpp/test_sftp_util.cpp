// Unit tests for providers/sftp_util.hpp: how an sftp secret's options
// travel to the backend, and how the URL's authority is read (#103).
//
// Standalone on purpose (no DuckDB, no libssh2, no test framework).
//
//   make -C test/cpp

#include "providers/sftp_util.hpp"

#include <cstdio>
#include <string>

using duckdb::ParseSFTPAuthority;
using duckdb::ResolveSFTPAddress;
using duckdb::SFTPAddress;
using duckdb::SFTPCredential;

static int g_failures = 0;

static void Check(const std::string& what, const std::string& got, const std::string& want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %s\n  want: %s\n", what.c_str(), got.c_str(),
                 want.c_str());
}

static void Check(const std::string& what, bool got, bool want) {
    Check(what, std::string(got ? "true" : "false"), std::string(want ? "true" : "false"));
}

static void Contains(const std::string& what, const std::string& text, const std::string& part) {
    if (text.find(part) != std::string::npos)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  '%s' does not contain '%s'\n", what.c_str(), text.c_str(),
                 part.c_str());
}

static void RoundTrip(const std::string& key_path, const std::string& passphrase) {
    SFTPCredential in;
    in.Set(SFTPCredential::kMethod, "keyfile");
    in.Set(SFTPCredential::kKeyPath, key_path);
    in.Set(SFTPCredential::kPassphrase, passphrase);
    SFTPCredential out;
    Check("split " + key_path, SFTPCredential::Split(in.Join(), out), true);
    Check("key path " + key_path, out.Get(SFTPCredential::kKeyPath), key_path);
    Check("passphrase of " + key_path, out.Get(SFTPCredential::kPassphrase), passphrase);
    Check("method of " + key_path, out.Get(SFTPCredential::kMethod), "keyfile");
}

static void TestCredential() {
    RoundTrip("/home/me/.ssh/id_ed25519", "");
    RoundTrip("C:\\Users\\me\\.ssh\\id_ed25519", "");
    RoundTrip("C:\\Users\\me\\.ssh\\id_ed25519", "pass:with:colons");
    RoundTrip("/keys:with:colons/id", "x=1:2");
    RoundTrip("/k", "line\nbreak and = and 12:");

    SFTPCredential empty;
    Check("empty joins to nothing", empty.Join(), "");
    SFTPCredential out;
    Check("empty splits", SFTPCredential::Split("", out), true);
    Check("no field", out.Get(SFTPCredential::kUser), "");

    Check("garbage is refused", SFTPCredential::Split("keyfile:/x", out), false);
    Check("short value is refused", SFTPCredential::Split("user=9:abc", out), false);
    Check("bad length is refused", SFTPCredential::Split("user=x:abc", out), false);
}

static SFTPAddress Parse(const std::string& root, std::string& err) {
    SFTPAddress a;
    err.clear();
    if (!ParseSFTPAuthority(root, a, err))
        a.host = "<error>";
    return a;
}

static void TestAuthority() {
    std::string err;
    auto a = Parse("me@host.example", err);
    Check("user", a.user, "me");
    Check("host", a.host, "host.example");
    Check("default port", std::to_string(a.port), "22");

    a = Parse("host.example:2222", err);
    Check("no user", a.user, "");
    Check("host without user", a.host, "host.example");
    Check("port", std::to_string(a.port), "2222");

    a = Parse("me@[::1]:2222", err);
    Check("ipv6 host loses its brackets", a.host, "::1");
    Check("ipv6 port", std::to_string(a.port), "2222");
    Check("ipv6 key", a.Key(), "me@[::1]:2222");

    a = Parse("me@[::1]", err);
    Check("ipv6 without port", a.host, "::1");

    a = Parse("me@host:abc", err);
    Check("letters in the port fail", a.host, "<error>");
    Contains("the error names the port", err, "port 'abc'");

    a = Parse("me@host:70000", err);
    Check("port out of range fails", a.host, "<error>");
    Contains("the error names the out-of-range port", err, "70000");

    a = Parse("me@host:", err);
    Check("empty port fails", a.host, "<error>");

    a = Parse("me@host:99999999999999999999", err);
    Check("huge port fails", a.host, "<error>");

    a = Parse("me@", err);
    Check("no host fails", a.host, "<error>");
    Contains("the error says the host is missing", err, "no host");

    a = Parse("me@[::1", err);
    Check("unclosed bracket fails", a.host, "<error>");
}

static void TestResolve() {
    SFTPCredential cred;
    SFTPAddress a;
    std::string err;

    Check("no user anywhere fails", ResolveSFTPAddress("host:22", cred, a, err), false);
    Contains("the error mentions USER", err, "USER");

    cred.Set(SFTPCredential::kUser, "fromsecret");
    Check("user from the secret", ResolveSFTPAddress("host:2222", cred, a, err), true);
    Check("secret user", a.user, "fromsecret");
    Check("key", a.Key(), "fromsecret@host:2222");

    Check("user in the URL wins", ResolveSFTPAddress("url@host", cred, a, err), true);
    Check("url user", a.user, "url");

    cred.Set(SFTPCredential::kHost, "Host");
    Check("HOST matches whatever the case", ResolveSFTPAddress("host", cred, a, err), true);
    Check("HOST restricts", ResolveSFTPAddress("other", cred, a, err), false);
    Contains("the error names the secret's host", err, "'Host'");
    Contains("the error names the URL's host", err, "'other'");

    cred.Set(SFTPCredential::kHost, "[::1]");
    Check("bracketed HOST matches", ResolveSFTPAddress("u@[::1]:22", cred, a, err), true);
}

int main() {
    TestCredential();
    TestAuthority();
    TestResolve();
    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_sftp_util: all passed\n");
    return 0;
}
