#pragma once
// Glob matching for cloudfs paths, one path segment at a time.
//
// Kept free of DuckDB so it can be unit-tested on its own (test/cpp/test_glob.cpp).
//
// Supported syntax, per segment (a segment never contains '/'):
//   *       any run of characters
//   ?       one character
//   [abc] [a-z] [!a] [^a]   a character class; ']' right after '[' (or '[!') is literal
//   **      as a whole segment: zero or more folders
// A segment also matches a name equal to it character for character, so a file
// whose name contains '[' or '?' can still be read by its own name.  An
// unterminated '[' is an ordinary character, as in POSIX fnmatch.

#include <functional>
#include <string>
#include <vector>

namespace duckdb {

struct GlobEntry {
    std::string name;
    std::string id;
    bool is_folder = false;
};

// True when `s` contains a character that makes it a pattern.
bool HasGlobChars(const std::string& s);

// Matches one segment pattern against one name.
bool GlobMatchName(const std::string& pattern, const std::string& name);

// Splits a pattern on '/', drops empty segments and collapses runs of "**".
std::vector<std::string> GlobSegments(const std::string& pattern);

// Lists the direct children of a folder.  Errors are reported by throwing.
using GlobLister = std::function<std::vector<GlobEntry>(const std::string& folder_id)>;

// Expands `segments` below the folder `folder_id` and returns the paths of the
// matching files relative to it ("a/b.csv").  Folders are never results.
// Each folder is listed at most once.
std::vector<std::string> GlobExpand(const std::vector<std::string>& segments,
                                    const std::string& folder_id, const GlobLister& list);

} // namespace duckdb
