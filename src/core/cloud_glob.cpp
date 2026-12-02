#include "core/cloud_glob.hpp"

#include <algorithm>
#include <map>

namespace duckdb {

bool HasGlobChars(const std::string& s) {
    return s.find_first_of("*?[") != std::string::npos;
}

// Parses the class starting at p[i] == '['.  On success sets `matched` for `c`,
// advances `i` past the closing ']' and returns true.  Returns false when the
// class is unterminated: the caller then treats '[' as an ordinary character.
static bool MatchClass(const std::string& p, size_t& i, char c, bool& matched) {
    size_t j = i + 1;
    bool negate = false;
    if (j < p.size() && (p[j] == '!' || p[j] == '^')) {
        negate = true;
        ++j;
    }
    bool hit = false;
    bool first = true;
    while (j < p.size() && (first || p[j] != ']')) {
        first = false;
        char lo = p[j];
        if (j + 2 < p.size() && p[j + 1] == '-' && p[j + 2] != ']') {
            char hi = p[j + 2];
            if (lo <= c && c <= hi)
                hit = true;
            j += 3;
        } else {
            if (lo == c)
                hit = true;
            ++j;
        }
    }
    if (j >= p.size())
        return false; // no closing ']'
    matched = (hit != negate);
    i = j + 1;
    return true;
}

static bool MatchFrom(const std::string& p, size_t pi, const std::string& n, size_t ni) {
    while (pi < p.size()) {
        char pc = p[pi];
        if (pc == '*') {
            while (pi < p.size() && p[pi] == '*')
                ++pi;
            if (pi == p.size())
                return true;
            for (size_t k = ni; k <= n.size(); ++k)
                if (MatchFrom(p, pi, n, k))
                    return true;
            return false;
        }
        if (ni >= n.size())
            return false;
        if (pc == '?') {
            ++pi;
            ++ni;
            continue;
        }
        if (pc == '[') {
            bool matched = false;
            size_t next = pi;
            if (MatchClass(p, next, n[ni], matched)) {
                if (!matched)
                    return false;
                pi = next;
                ++ni;
                continue;
            }
            // Unterminated: fall through and compare '[' literally.
        }
        if (pc != n[ni])
            return false;
        ++pi;
        ++ni;
    }
    return ni == n.size();
}

bool GlobMatchName(const std::string& pattern, const std::string& name) {
    return pattern == name || MatchFrom(pattern, 0, name, 0);
}

std::vector<std::string> GlobSegments(const std::string& pattern) {
    std::vector<std::string> out;
    size_t start = 0;
    while (start <= pattern.size()) {
        size_t slash = pattern.find('/', start);
        if (slash == std::string::npos)
            slash = pattern.size();
        std::string seg = pattern.substr(start, slash - start);
        if (!seg.empty() && !(seg == "**" && !out.empty() && out.back() == "**"))
            out.push_back(seg);
        start = slash + 1;
    }
    return out;
}

namespace {

struct Expander {
    const std::vector<std::string>& segs;
    const GlobLister& list;
    std::map<std::string, std::vector<GlobEntry>> listed;
    std::vector<std::string> out;

    Expander(const std::vector<std::string>& segs_, const GlobLister& list_)
        : segs(segs_), list(list_) {}

    const std::vector<GlobEntry>& Children(const std::string& folder_id) {
        auto it = listed.find(folder_id);
        if (it == listed.end())
            it = listed.emplace(folder_id, list(folder_id)).first;
        return it->second;
    }

    static std::string Child(const std::string& rel, const std::string& name) {
        return rel.empty() ? name : rel + "/" + name;
    }

    void Walk(size_t i, const std::string& folder_id, const std::string& rel) {
        if (i == segs.size())
            return;
        const std::string& seg = segs[i];
        const bool last = (i + 1 == segs.size());
        if (seg == "**") {
            if (last) { // every file at any depth below this folder
                for (auto& c : Children(folder_id)) {
                    if (c.is_folder)
                        Walk(i, c.id, Child(rel, c.name));
                    else
                        out.push_back(Child(rel, c.name));
                }
                return;
            }
            Walk(i + 1, folder_id, rel); // zero folders
            for (auto& c : Children(folder_id))
                if (c.is_folder)
                    Walk(i, c.id, Child(rel, c.name)); // one more folder
            return;
        }
        for (auto& c : Children(folder_id)) {
            if (!GlobMatchName(seg, c.name))
                continue;
            if (last) {
                if (!c.is_folder)
                    out.push_back(Child(rel, c.name));
            } else if (c.is_folder) {
                Walk(i + 1, c.id, Child(rel, c.name));
            }
        }
    }
};

} // namespace

std::vector<std::string> GlobExpand(const std::vector<std::string>& segments,
                                    const std::string& folder_id, const GlobLister& list) {
    Expander e(segments, list);
    e.Walk(0, folder_id, "");
    // "**" can reach the same file along two routes ("**/a/**/x"): report it once.
    std::sort(e.out.begin(), e.out.end());
    e.out.erase(std::unique(e.out.begin(), e.out.end()), e.out.end());
    return e.out;
}

} // namespace duckdb
