// Tests for the provider error messages (#64): parsing each provider's error
// body, the message format, the 401/403 hints, and the body of a failed range
// read reaching the message.
//
// The bodies below are the examples from each provider's public API
// documentation (cited at each fixture), so the parser is checked against the
// shapes the providers document.  They have not been replayed against the live
// services: no credentials are available to the tests.
//
//   make -C test/cpp

#include "core/provider_error.hpp"

#include "scripted_server.hpp"

#include <cstdio>
#include <string>

using namespace duckdb;

static int g_failures = 0;

static void Check(const char* what, const std::string& got, const std::string& want) {
    if (got == want)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:  %s\n  want: %s\n", what, got.c_str(), want.c_str());
}

static void CheckHas(const char* what, const std::string& got, const std::string& part) {
    if (got.find(part) != std::string::npos)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:     %s\n  missing: %s\n", what, got.c_str(),
                 part.c_str());
}

static void CheckLacks(const char* what, const std::string& got, const std::string& part) {
    if (got.find(part) == std::string::npos)
        return;
    ++g_failures;
    std::fprintf(stderr, "FAIL %s\n  got:        %s\n  unexpected: %s\n", what, got.c_str(),
                 part.c_str());
}

static HttpResponse Resp(long status, const std::string& body) {
    HttpResponse r;
    r.status = status;
    r.body = body;
    return r;
}

static const std::string kDocs =
    "https://github.com/trouchet/cloudfs/blob/main/docs/CREDENTIALS.md";

// ── Fixtures ─────────────────────────────────────────────────────────────────

// Microsoft Graph, "Microsoft Graph error responses and resource types",
// https://learn.microsoft.com/en-us/graph/errors (the example error response).
static const char* const kGraphBadRequest = R"({
  "error": {
    "code": "badRequest",
    "message": "Uploaded fragment overlaps with existing data.",
    "innerError": {
      "code": "invalidRange",
      "request-id": "request-id",
      "date": "date-time"
    }
  }
})";
// The same envelope (same page, "Error resource type") with the codes Graph
// answers an expired token and a missing permission with.  These two bodies
// are reconstructed, not quoted: the page no longer lists the codes.
static const char* const kGraph401 =
    R"({"error":{"code":"InvalidAuthenticationToken","message":"Access token has expired or is not yet valid.","innerError":{"date":"2026-12-03T10:00:00","request-id":"7c6f-…","client-request-id":"7c6f-…"}}})";
static const char* const kGraph403 =
    R"({"error":{"code":"accessDenied","message":"Access denied","innerError":{"date":"2026-12-03T10:00:00","request-id":"r","client-request-id":"c"}}})";

// Google Drive API, "Resolve errors",
// https://developers.google.com/drive/api/guides/handle-errors
// ("403: The user doesn't have sufficient permissions for file").
static const char* const kGoogle403 = R"({
  "error": {
    "errors": [
      {
        "domain": "global",
        "reason": "insufficientFilePermissions",
        "message": "The user does not have sufficient permissions for file {fileId}."
      }
    ],
    "code": 403,
    "message": "The user does not have sufficient permissions for file {fileId}."
  }
})";
// Same page, "401: Invalid credentials".
static const char* const kGoogle401 = R"({
  "error": {
    "errors": [
      {
        "domain": "global",
        "reason": "authError",
        "message": "Invalid Credentials",
        "locationType": "header",
        "location": "Authorization",
      }
    ],
    "code": 401,
    "message": "Invalid Credentials"
  }
})";
// Same page, "403: User rate limit exceeded".
static const char* const kGoogleRateLimit = R"({
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "userRateLimitExceeded",
    "message": "User Rate Limit Exceeded"
   }
  ],
  "code": 403,
  "message": "User Rate Limit Exceeded"
 }
})";
// Same page, "404: File not found: {fileId}".
static const char* const kGoogle404 = R"({
  "error": {
    "errors": [
      {
        "domain": "global",
        "reason": "notFound",
        "message": "File not found {fileId}",
        "locationType": "parameter",
        "location": "fileId"
      }
    ],
    "code": 404,
    "message": "File not found: {fileId}"
  }
})";

// Dropbox, "Error Handling Guide",
// https://docs.dropboxapi.com/dropbox-api/docs/error-handling: a 409 body
// "contains error, error_summary, and an optional user_message"; the summary
// concatenates the union tags, can be prefix-matched, and ends in random
// periods.  The guide shows no complete body, so these are built from that
// description, the files/get_metadata LookupError tags, and the AuthError tags
// of https://github.com/dropbox/dropbox-api-spec/blob/master/auth.stone
// (expired_access_token: "The access token has expired.").  A 400 (malformed
// request) is plain text.
static const char* const kDropbox409 =
    R"({"error_summary": "path/not_found/..", "error": {".tag": "path", "path": {".tag": "not_found"}}})";
static const char* const kDropbox409Restricted =
    R"({"error_summary": "path/restricted_content/.", "error": {".tag": "path", "path": {".tag": "restricted_content"}}})";
static const char* const kDropbox409UserMessage =
    R"({"error_summary": "path/restricted_content/..", "error": {".tag": "path", "path": {".tag": "restricted_content"}}, "user_message": {"locale": "en", "text": "This file can't be shared."}})";
static const char* const kDropbox401 =
    R"({"error_summary": "expired_access_token/", "error": {".tag": "expired_access_token"}})";
static const char* const kDropbox400 =
    "Error in call to API function \"files/get_metadata\": request body: path: 'x' did not "
    "match pattern '(/(.|[\\r\\n])*|id:.*)|(rev:[0-9a-f]{9,})|(ns:[0-9]+(/.*)?)'";

// OAuth 2.0 (RFC 6749 §5.2) error response, as the Microsoft identity
// platform, Google and Dropbox token endpoints answer.
static const char* const kOAuthError =
    R"({"error":"invalid_grant","error_description":"The refresh token has expired."})";

int main() {
    // ── ProviderErrorCode ────────────────────────────────────────────────────
    Check("code: graph with innerError", ProviderErrorCode(kGraphBadRequest),
          "badRequest (invalidRange)");
    Check("code: graph", ProviderErrorCode(kGraph401), "InvalidAuthenticationToken");
    Check("code: google reason", ProviderErrorCode(kGoogle403), "insufficientFilePermissions");
    Check("code: dropbox error_summary", ProviderErrorCode(kDropbox409), "path/not_found/..");
    // Dropbox Stat tells "not found" from other 409s by this prefix.
    Check("code: dropbox other 409", ProviderErrorCode(kDropbox409Restricted),
          "path/restricted_content/.");
    Check("code: oauth", ProviderErrorCode(kOAuthError), "invalid_grant");
    Check("code: plain text has none", ProviderErrorCode(kDropbox400), "");
    Check("code: empty body", ProviderErrorCode(""), "");

    // ── ProviderErrorDetail ──────────────────────────────────────────────────
    Check("detail: graph", ProviderErrorDetail(kGraphBadRequest),
          "badRequest (invalidRange): Uploaded fragment overlaps with existing data.");
    Check("detail: graph 403", ProviderErrorDetail(kGraph403), "accessDenied: Access denied");
    Check("detail: google", ProviderErrorDetail(kGoogle403),
          "insufficientFilePermissions: The user does not have sufficient permissions for file "
          "{fileId}.");
    Check("detail: google 404", ProviderErrorDetail(kGoogle404),
          "notFound: File not found: {fileId}");
    // Google's 401 sample has a trailing comma, which a JSON parser rejects:
    // the text is still shown rather than dropped.
    CheckHas("detail: google 401 (invalid JSON) keeps the text", ProviderErrorDetail(kGoogle401),
             "Invalid Credentials");
    Check(
        "detail: google newer shape without errors[]",
        ProviderErrorDetail(
            R"({"error":{"code":403,"message":"Request had insufficient authentication scopes.","status":"PERMISSION_DENIED"}})"),
        "PERMISSION_DENIED: Request had insufficient authentication scopes.");
    Check("detail: dropbox", ProviderErrorDetail(kDropbox409), "path/not_found/..");
    Check("detail: dropbox user_message", ProviderErrorDetail(kDropbox409UserMessage),
          "path/restricted_content/..: This file can't be shared.");
    Check("detail: dropbox 401", ProviderErrorDetail(kDropbox401), "expired_access_token/");
    Check("detail: dropbox plain text", ProviderErrorDetail(kDropbox400, 60),
          std::string(kDropbox400).substr(0, 60) + "\xe2\x80\xa6");
    Check("detail: oauth", ProviderErrorDetail(kOAuthError),
          "invalid_grant: The refresh token has expired.");
    Check("detail: agent plain text", ProviderErrorDetail("Forbidden\n"), "Forbidden");
    Check("detail: html collapses",
          ProviderErrorDetail("<html>\n  <body>502 Bad Gateway</body>\n</html>\n"),
          "<html> <body>502 Bad Gateway</body> </html>");
    Check("detail: empty", ProviderErrorDetail(""), "");
    Check("detail: whitespace only", ProviderErrorDetail(" \r\n "), "");
    Check("detail: long message trimmed",
          ProviderErrorDetail(
              R"({"error":{"code":"x","message":")" + std::string(500, 'm') + R"("}})", 20),
          "x: " + std::string(17, 'm') + "\xe2\x80\xa6");

    // ── ProviderError: the message format ────────────────────────────────────
    Check(
        "error: graph 404 list",
        ProviderError(
            "onedrive", "list",
            Resp(
                404,
                R"({"error":{"code":"itemNotFound","message":"The resource could not be found."}})")),
        "onedrive list failed (HTTP 404): itemNotFound: The resource could not be found.");
    Check("error: no body", ProviderError("sharepoint", "get drive", Resp(500, "")),
          "sharepoint get drive failed (HTTP 500)");
    Check("error: dropbox 409", ProviderError("dropbox", "create_folder", Resp(409, kDropbox409)),
          "dropbox create_folder failed (HTTP 409): path/not_found/..");
    {
        HttpResponse r;
        r.status = 0;
        r.error = "Couldn't connect to server";
        Check("error: no response", ProviderError("vfs", "list", r),
              "vfs list failed (no response: Couldn't connect to server)");
        r.status = 503;
        r.error.clear();
        r.retry_note = "gave up: the server asked to wait 600 s";
        Check("error: retry note", ProviderError("gdrive", "list", r),
              "gdrive list failed (HTTP 503; gave up: the server asked to wait 600 s)");
    }

    // ── 401 / 403 say what to do ─────────────────────────────────────────────
    {
        auto m = ProviderError("sharepoint", "stat", Resp(401, kGraph401));
        CheckHas("hint: graph 401 keeps the code", m,
                 "sharepoint stat failed (HTTP 401): InvalidAuthenticationToken: Access token has "
                 "expired or is not yet valid.");
        CheckHas("hint: graph 401 says what to do", m, "expired");
        CheckHas("hint: graph 401 links the docs", m, kDocs + "#microsoft-sharepoint-and-onedrive");

        m = ProviderError("onedrive", "createUploadSession", Resp(403, kGraph403));
        CheckHas("hint: graph 403 keeps the code", m,
                 "onedrive createUploadSession failed (HTTP 403): accessDenied: Access denied");
        CheckHas("hint: graph 403 names consent", m, "consent");
        CheckHas("hint: graph 403 names Sites.Selected", m, "Sites.Selected");
        CheckHas("hint: graph 403 links the docs", m, kDocs + "#microsoft-sharepoint-and-onedrive");

        m = ProviderError("gdrive", "lookup of 'x'", Resp(403, kGoogle403));
        CheckHas("hint: google 403 keeps the reason", m,
                 "gdrive lookup of 'x' failed (HTTP 403): insufficientFilePermissions:");
        CheckHas("hint: google 403 says share it", m, "share");
        CheckHas("hint: google 403 links the docs", m, kDocs + "#google-drive");

        // Google throttles with 403: that is not a permission problem.
        m = ProviderError("gdrive", "list", Resp(403, kGoogleRateLimit));
        CheckHas("hint: google rate limit keeps the reason", m,
                 "(HTTP 403): userRateLimitExceeded: User Rate Limit Exceeded");
        CheckLacks("hint: google rate limit is not a permission problem", m, "share");
        CheckLacks("hint: google rate limit no credentials link", m, kDocs);

        m = ProviderError("dropbox", "list_folder", Resp(401, kDropbox401));
        CheckHas("hint: dropbox 401 keeps the summary", m,
                 "dropbox list_folder failed (HTTP 401): expired_access_token/");
        CheckHas("hint: dropbox 401 links the docs", m, kDocs + "#dropbox");

        m = ProviderError("vfs", "stat", Resp(403, "Forbidden\n"));
        Check("hint: vfs 403", m.substr(0, m.find(" \xe2\x80\x94 ")),
              "vfs stat failed (HTTP 403): Forbidden");
        CheckHas("hint: vfs 403 names the token", m, "--token");
        CheckHas("hint: vfs 403 links the docs", m, kDocs + "#vfs-agent");

        // Statuses other than 401/403, and providers without a section, get none.
        CheckLacks("hint: none for 404", ProviderError("gdrive", "x", Resp(404, kGoogle404)),
                   kDocs);
        Check("hint: none for unknown provider", CredentialHint("sftp", 403, ""), "");
        Check("hint: none for 500", CredentialHint("dropbox", 500, ""), "");
    }

    // ── HttpStatusOf ─────────────────────────────────────────────────────────
    Check("status: provider error",
          std::to_string(HttpStatusOf("cloudfs: dropbox stat failed (HTTP 409): x")), "409");
    Check("status: read error", std::to_string(HttpStatusOf("ReadRange HTTP 401")), "401");
    Check("status: none", std::to_string(HttpStatusOf("curl: Couldn't connect")), "0");
    Check("status: not a number", std::to_string(HttpStatusOf("HTTP abc")), "0");

    // ── A failed range read keeps the provider's code ───────────────────────
    {
        ScriptedServer server({Response(403, "Content-Type: application/json\r\n", kGoogle403)});
        CloudHttpClient http;
        char buf[4096];
        std::string err;
        int64_t n = http.ReadRange(server.Url(), "tok", 0, sizeof(buf), buf, err);
        Check("read: fails", std::to_string(n), "-1");
        Check("read: status and code", err,
              "ReadRange HTTP 403: insufficientFilePermissions: The user does not have sufficient "
              "permissions for file {fileId}.");
    }
    {
        // A body larger than the range asked for: what fits is enough.
        ScriptedServer server({Response(401, "", kGraph401)});
        CloudHttpClient http;
        char buf[60];
        std::string err;
        http.ReadRange(server.Url(), "tok", 0, sizeof(buf), buf, err);
        CheckHas("read: truncated body still reported", err, "ReadRange HTTP 401: ");
    }

    if (g_failures) {
        std::fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    std::printf("test_provider_error: all passed\n");
    return 0;
}
