// Unit tests for providers/sftp_util.hpp: how an sftp secret's options
// travel to the backend, how the URL's authority is read (#103), how a host
// key fingerprint is written (#95), and how a file is renamed over an existing
// one (#100).
//
// Standalone on purpose (no DuckDB, no libssh2, no test framework).
//
//   make -C test/cpp

#include "providers/sftp_util.hpp"

#include <cstdio>
#include <map>
#include <string>

using duckdb::NormalizeSFTPFingerprint;
using duckdb::ParseSFTPAuthority;
using duckdb::ReplaceSFTPFile;
using duckdb::ResolveSFTPAddress;
using duckdb::SFTPAddress;
using duckdb::SFTPCredential;
using duckdb::SFTPFingerprint;
using duckdb::SFTPRenameOps;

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

// An in-memory folder whose rename fails like OpenSSH's (the destination
// exists) and whose operations can be made to fail one by one.
struct FakeFolder {
    std::map<std::string, std::string> files;
    int calls = 0;
    int fail_call = -1; // the n-th rename/remove call (from 0) fails

    bool Fail() { return calls++ == fail_call; }

    SFTPRenameOps Ops() {
        SFTPRenameOps ops;
        ops.rename = [this](const std::string& from, const std::string& to, std::string& err) {
            if (Fail() || !files.count(from) || files.count(to)) {
                err = "the server rejected the operation";
                return false;
            }
            files[to] = files[from];
            files.erase(from);
            return true;
        };
        ops.remove = [this](const std::string& path, std::string& err) {
            if (Fail() || !files.erase(path)) {
                err = "no such file";
                return false;
            }
            return true;
        };
        ops.exists = [this](const std::string& path) { return files.count(path) > 0; };
        ops.backup_name = [](const std::string& dst) { return dst + ".old"; };
        return ops;
    }
};

static void TestReplace() {
    std::string err;
    { // no destination: a plain rename
        FakeFolder f;
        f.files = {{"tmp_a", "new"}};
        Check("rename to a new name", ReplaceSFTPFile(f.Ops(), "tmp_a", "a", err), true);
        Check("new name holds the data", f.files["a"], "new");
        Check("only the new name is left", std::to_string(f.files.size()), "1");
    }
    { // destination exists: replaced, nothing left over
        FakeFolder f;
        f.files = {{"tmp_a", "new"}, {"a", "old"}};
        Check("replace", ReplaceSFTPFile(f.Ops(), "tmp_a", "a", err), true);
        Check("replaced content", f.files["a"], "new");
        Check("no tmp or backup left", std::to_string(f.files.size()), "1");
    }
    { // missing source, no destination: the rename's error is reported
        FakeFolder f;
        Check("missing source fails", ReplaceSFTPFile(f.Ops(), "tmp_a", "a", err), false);
        Contains("error names both paths", err, "tmp_a -> a");
    }
    // A failure at any step leaves the original or the new file, never neither.
    for (int fail = 0; fail < 5; fail++) {
        FakeFolder f;
        f.files = {{"tmp_a", "new"}, {"a", "old"}};
        f.fail_call = fail;
        const bool ok = ReplaceSFTPFile(f.Ops(), "tmp_a", "a", err);
        const std::string step = "failure at call " + std::to_string(fail);
        const bool has_new = f.files["a"] == "new" || f.files["tmp_a"] == "new";
        const bool has_old = f.files["a"] == "old" || f.files["a.old"] == "old";
        Check(step + ": the original or the new file survives", has_new || has_old, true);
        if (ok)
            Check(step + ": success means the new content", f.files["a"], "new");
        else
            // Only one call fails, so moving the original back succeeds.
            Check(step + ": failure keeps the original in place", f.files["a"], "old");
    }
    { // step 2 fails and so does moving back: the error says where the original is
        FakeFolder f;
        f.files = {{"tmp_a", "new"}, {"a", "old"}};
        auto ops = f.Ops();
        int renames = 0;
        auto base = ops.rename;
        ops.rename = [&](const std::string& from, const std::string& to, std::string& e) {
            if (renames++ >= 2) {
                e = "the server rejected the operation";
                return false;
            }
            return base(from, to, e);
        };
        Check("double failure fails", ReplaceSFTPFile(ops, "tmp_a", "a", err), false);
        Contains("error says where the original is", err, "a.old");
        Check("original kept under the backup name", f.files["a.old"], "old");
    }
}

static void TestFingerprint() {
    unsigned char digest[32];
    for (int i = 0; i < 32; i++)
        digest[i] = (unsigned char)i;
    const std::string want = "SHA256:AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8";
    Check("fingerprint as OpenSSH prints it", SFTPFingerprint(digest, 32), want);
    unsigned char ff[32];
    for (auto& b : ff)
        b = 0xff;
    Check("all ones", SFTPFingerprint(ff, 32), "SHA256:" + std::string(42, '/') + "8");

    Check("normalized as given", NormalizeSFTPFingerprint(want), want);
    Check("without prefix", NormalizeSFTPFingerprint(want.substr(7)), want);
    Check("lower-case prefix and padding",
          NormalizeSFTPFingerprint("sha256:" + want.substr(7) + "="), want);
    Check("too short", NormalizeSFTPFingerprint("SHA256:abc"), "");
    Check("MD5 form", NormalizeSFTPFingerprint("MD5:12:34"), "");
    Check("not base64", NormalizeSFTPFingerprint("SHA256:" + std::string(42, 'A') + "!"), "");
}

int main() {
    TestCredential();
    TestAuthority();
    TestResolve();
    TestReplace();
    TestFingerprint();
    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_sftp_util: all passed\n");
    return 0;
}
