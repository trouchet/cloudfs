#include "core/provider_error.hpp"

#include <algorithm>
#include <cctype>
#include <cstdlib>

namespace duckdb {

static const char* const kCredentialsDoc =
    "https://github.com/trouchet/cloudfs/blob/main/docs/CREDENTIALS.md";

// `s` on one line: runs of whitespace become one space, ends trimmed.
static std::string Collapse(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    bool in_space = false;
    for (char c : s) {
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
            in_space = true;
            continue;
        }
        if (in_space && !out.empty())
            out += ' ';
        in_space = false;
        out += c;
    }
    return out;
}

// At most max_len bytes of `s`, cut on a UTF-8 character boundary, with "…"
// when something was cut.
static std::string Trim(const std::string& s, size_t max_len) {
    if (s.size() <= max_len)
        return s;
    size_t cut = max_len;
    while (cut > 0 && (static_cast<unsigned char>(s[cut]) & 0xC0) == 0x80)
        --cut; // do not split a multi-byte character
    return s.substr(0, cut) + "\xe2\x80\xa6";
}

static bool IsNumber(const std::string& s) {
    return !s.empty() &&
           std::all_of(s.begin(), s.end(), [](unsigned char c) { return std::isdigit(c) != 0; });
}

// "a: b", or whichever of the two is not empty.
static std::string Join(const std::string& a, const std::string& b) {
    if (a.empty())
        return b;
    if (b.empty() || b == a)
        return a;
    return a + ": " + b;
}

namespace {
// The code and message of a JSON error body, in any of the shapes listed in
// provider_error.hpp.  Both empty when the body is not one of them.
struct ParsedError {
    std::string code;
    std::string message;
};
} // namespace

static ParsedError Parse(const std::string& body) {
    ParsedError out;
    // Dropbox: error_summary, plus an optional user_message meant for people.
    const std::string summary = JsonUtil::GetString(body, "error_summary");
    if (!summary.empty()) {
        out.code = summary;
        out.message = JsonUtil::GetString(JsonUtil::GetString(body, "user_message"), "text");
        return out;
    }
    if (JsonUtil::HasObject(body, "error")) {
        const std::string error = JsonUtil::GetString(body, "error");
        out.message = JsonUtil::GetString(error, "message");
        // Google: the reasons say what went wrong; error.code is the HTTP status.
        std::string reasons;
        for (auto& e : JsonUtil::GetArray(error, "errors")) {
            const std::string reason = JsonUtil::GetString(e, "reason");
            if (!reason.empty() && reasons.find(reason) == std::string::npos)
                reasons += (reasons.empty() ? "" : ", ") + reason;
        }
        if (!reasons.empty()) {
            out.code = reasons;
            return out;
        }
        std::string code = JsonUtil::GetString(error, "code");
        if (IsNumber(code))
            code = JsonUtil::GetString(error, "status"); // Google without errors[]
        // Graph: innerError may hold a more specific code (both spellings occur).
        std::string inner = JsonUtil::GetString(error, "innerError");
        if (inner.empty())
            inner = JsonUtil::GetString(error, "innererror");
        const std::string inner_code = JsonUtil::GetString(inner, "code");
        if (!code.empty() && !inner_code.empty() && inner_code != code)
            code += " (" + inner_code + ")";
        out.code = code;
        return out;
    }
    // OAuth 2.0 (RFC 6749 §5.2): {"error": "invalid_grant", "error_description": ...}
    out.code = JsonUtil::GetString(body, "error");
    if (!out.code.empty())
        out.message = JsonUtil::GetString(body, "error_description");
    return out;
}

std::string ProviderErrorCode(const std::string& body) {
    return Parse(body).code;
}

std::string ProviderErrorDetail(const std::string& body, size_t max_len) {
    const ParsedError parsed = Parse(body);
    std::string detail = Join(parsed.code, parsed.message);
    if (detail.empty())
        detail = body; // not a JSON error: plain text, HTML, invalid JSON
    return Trim(Collapse(detail), max_len);
}

std::string CredentialHint(const std::string& provider, long status, const std::string& detail) {
    if (status != 401 && status != 403)
        return "";
    std::string anchor, denied;
    if (provider == "sharepoint" || provider == "onedrive") {
        anchor = "microsoft-sharepoint-and-onedrive";
        denied = "the app or user lacks permission for this item: grant the app the Microsoft "
                 "Graph permission it needs, with admin consent, and with Sites.Selected also "
                 "give it access to this site";
    } else if (provider == "gdrive") {
        anchor = "google-drive";
        denied = "the account cannot access this item: share the file or folder with it (for a "
                 "service account, its client_email) and check that the Drive API is enabled";
    } else if (provider == "dropbox") {
        anchor = "dropbox";
        denied = "the account or app may not do this: check the app's permissions (scopes) in "
                 "the App Console, then authorize again";
    } else if (provider == "vfs") {
        anchor = "vfs-agent";
        denied = "the agent refused the request: the secret's TOKEN must match the agent's "
                 "--token, and the path must be inside its --root";
    } else {
        return "";
    }
    std::string lower = detail;
    std::transform(lower.begin(), lower.end(), lower.begin(),
                   [](unsigned char c) { return (char)std::tolower(c); });
    // Google answers rate and quota limits with 403 (rateLimitExceeded,
    // userRateLimitExceeded, dailyLimitExceeded, ...): not a permission problem.
    if (status == 403 && lower.find("limitexceeded") != std::string::npos)
        return "the provider is limiting the request rate; retry later";
    std::string what = denied;
    if (status == 401 && provider == "vfs")
        what = "the agent did not accept the credentials: give the vfs secret the agent's TOKEN";
    else if (status == 401)
        what = "the credentials were rejected or have expired: recreate the " + provider +
               " secret or authorize again";
    return what + "; see " + kCredentialsDoc + "#" + anchor;
}

std::string ProviderError(const std::string& provider, const std::string& operation,
                          const HttpResponse& resp) {
    std::string msg = provider + " " + operation + " failed (";
    if (resp.status == 0)
        msg += resp.error.empty() ? "no response" : "no response: " + resp.error;
    else
        msg += "HTTP " + std::to_string(resp.status);
    if (!resp.retry_note.empty())
        msg += "; " + resp.retry_note;
    msg += ")";
    const std::string detail = ProviderErrorDetail(resp.body);
    if (!detail.empty())
        msg += ": " + detail;
    const std::string hint = CredentialHint(provider, resp.status, detail);
    if (!hint.empty())
        msg += " \xe2\x80\x94 " + hint;
    return msg;
}

long HttpStatusOf(const std::string& message) {
    static const std::string kMark = "HTTP ";
    for (size_t at = message.find(kMark); at != std::string::npos;
         at = message.find(kMark, at + 1)) {
        const size_t start = at + kMark.size();
        size_t end = start;
        while (end < message.size() && std::isdigit((unsigned char)message[end]))
            ++end;
        if (end - start == 3)
            return std::strtol(message.c_str() + start, nullptr, 10);
    }
    return 0;
}

} // namespace duckdb
