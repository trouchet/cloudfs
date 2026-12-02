// Unit tests for core/cloud_glob: segment-wise glob matching and expansion
// over an in-memory folder tree.
//
// Standalone on purpose (no DuckDB, no test framework), like test_http_util.
//
//   make -C test/cpp

#include "core/cloud_glob.hpp"

#include <algorithm>
#include <cstdio>
#include <map>
#include <string>
#include <vector>

using duckdb::GlobEntry;
using duckdb::GlobExpand;
using duckdb::GlobMatchName;
using duckdb::GlobSegments;

static int g_failures = 0;

static std::string Join(const std::vector<std::string>& v) {
    std::string out;
    for (auto& s : v)
        out += (out.empty() ? "" : ", ") + s;
    return "[" + out + "]";
}

static void Check(const char* what, bool got, bool want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %d\n  want: %d\n", what, got, want);
}

static void Check(const char* what, std::vector<std::string> got, std::vector<std::string> want) {
    std::sort(got.begin(), got.end());
    std::sort(want.begin(), want.end());
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %s\n  want: %s\n", what, Join(got).c_str(),
                 Join(want).c_str());
}

// Folder id -> children.  Ids are the folder's path, as in vfs:// and sftp://.
static std::map<std::string, std::vector<GlobEntry>> Tree() {
    return {
        {"/data",
         {{"a", "/data/a", true},
          {"b", "/data/b", true},
          {"x.csv", "/data/x.csv", false},
          {"ab1.csv", "/data/ab1.csv", false},
          {"c1.csv", "/data/c1.csv", false},
          {"br[1].csv", "/data/br[1].csv", false}}},
        {"/data/a",
         {{"x.csv", "/data/a/x.csv", false},
          {"y.json", "/data/a/y.json", false},
          {"sub", "/data/a/sub", true}}},
        {"/data/a/sub", {{"z.csv", "/data/a/sub/z.csv", false}}},
        {"/data/b", {{"x.csv", "/data/b/x.csv", false}, {"ano=2024", "/data/b/ano=2024", true}}},
        {"/data/b/ano=2024", {{"mes=01", "/data/b/ano=2024/mes=01", true}}},
        {"/data/b/ano=2024/mes=01", {{"p.parquet", "/data/b/ano=2024/mes=01/p.parquet", false}}},
    };
}

static std::vector<std::string> Expand(const std::string& pattern, int* listings = nullptr) {
    auto tree = Tree();
    std::map<std::string, int> calls;
    auto out = GlobExpand(GlobSegments(pattern), "/data", [&](const std::string& folder_id) {
        calls[folder_id]++;
        return tree[folder_id];
    });
    if (listings) {
        *listings = 0;
        for (auto& c : calls)
            *listings = std::max(*listings, c.second);
    }
    return out;
}

int main() {
    // ── GlobMatchName: one path segment ──────────────────────────────────────
    Check("star", GlobMatchName("*.csv", "x.csv"), true);
    Check("star no match", GlobMatchName("*.csv", "x.json"), false);
    Check("question", GlobMatchName("?.csv", "x.csv"), true);
    Check("class", GlobMatchName("[ab]*.csv", "ab1.csv"), true);
    Check("class miss", GlobMatchName("[ab]*.csv", "c1.csv"), false);
    Check("class range", GlobMatchName("[a-c]1.csv", "c1.csv"), true);
    Check("class negated !", GlobMatchName("[!a]*.csv", "c1.csv"), true);
    Check("class negated ^", GlobMatchName("[^a]*.csv", "ab1.csv"), false);
    Check("class ] first is literal", GlobMatchName("[]x]", "]"), true);
    // A name that really contains brackets is still found by its own name.
    Check("literal brackets", GlobMatchName("br[1].csv", "br[1].csv"), true);
    // An unterminated '[' is an ordinary character (as in POSIX fnmatch).
    Check("unterminated bracket literal", GlobMatchName("a[b", "a[b"), true);
    Check("unterminated bracket no class", GlobMatchName("a[b", "ab"), false);

    // ── GlobSegments ─────────────────────────────────────────────────────────
    Check("segments", GlobSegments("a/*/x.csv"), {"a", "*", "x.csv"});
    Check("segments drop empty", GlobSegments("/a//b/"), {"a", "b"});
    Check("segments collapse **", GlobSegments("**/**/x.csv"), {"**", "x.csv"});

    // ── GlobExpand: the four patterns of issue #49 ──────────────────────────
    Check("wildcard in the middle", Expand("*/x.csv"), {"a/x.csv", "b/x.csv"});
    Check("hive partitions", Expand("*/ano=*/mes=*/*.parquet"), {"b/ano=2024/mes=01/p.parquet"});
    Check("** then a folder", Expand("**/sub/*.csv"), {"a/sub/z.csv"});
    Check("class at top level", Expand("[ab]*.csv"), {"ab1.csv", "br[1].csv"});

    // ── GlobExpand: more shapes ──────────────────────────────────────────────
    Check("** matches zero folders", Expand("**/*.csv"),
          {"x.csv", "ab1.csv", "c1.csv", "br[1].csv", "a/x.csv", "a/sub/z.csv", "b/x.csv"});
    Check("trailing ** is every file below", Expand("a/**"),
          {"a/x.csv", "a/y.json", "a/sub/z.csv"});
    Check("? does not cross folders", Expand("?/x.csv"), {"a/x.csv", "b/x.csv"});
    Check("literal segment", Expand("a/*.json"), {"a/y.json"});
    Check("folders are not results", Expand("*"), {"x.csv", "ab1.csv", "c1.csv", "br[1].csv"});
    Check("no match is empty", Expand("*/nothing.csv"), {});

    int listings = 0;
    Expand("**/**/*.csv", &listings);
    Check("each folder listed once", listings == 1, true);
    Expand("**/x.csv/**", &listings);
    Check("each folder listed once with ** twice", listings == 1, true);

    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_glob: all passed\n");
    return 0;
}
