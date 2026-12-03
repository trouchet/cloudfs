#pragma once
// Error messages for failed provider requests (#64).
//
// Every HTTP backend reports a failed request the same way:
//
//     <provider> <operation> failed (HTTP <status>): <provider code>: <message>
//
// followed, for 401 and 403, by what to do about it and a link to
// docs/CREDENTIALS.md.  The provider's own code and message come from the
// response body, whose shape differs per provider:
//
//   Microsoft Graph  {"error":{"code":"accessDenied","message":"...",
//                     "innerError":{"code":"..."}}}
//   Google Drive     {"error":{"code":403,"message":"...",
//                     "errors":[{"reason":"insufficientFilePermissions",...}]}}
//   Dropbox          {"error_summary":"path/not_found/..","error":{...}}
//                    or plain text for a malformed request (HTTP 400)
//   OAuth endpoints  {"error":"invalid_grant","error_description":"..."}
//   cloudfs-agent    plain text (Go's http.Error)

#include "core/cloud_http.hpp"

#include <string>

namespace duckdb {

// The provider's error code from an error body: Graph error.code (with
// innerError.code), Google error.errors[].reason (else error.status), Dropbox
// error_summary, OAuth error.  Empty when the body has none.
std::string ProviderErrorCode(const std::string& body);

// "<code>: <message>" from an error body, the parts that exist.  A body that
// is not a known JSON error shape is returned as is, with whitespace
// collapsed.  Never longer than max_len characters plus "…".
std::string ProviderErrorDetail(const std::string& body, size_t max_len = 300);

// What to do about a 401 or 403 from `provider` (a secret type: "sharepoint",
// "onedrive", "gdrive", "dropbox", "vfs"), with a link to the provider's
// section of docs/CREDENTIALS.md.  Empty for other statuses, for unknown
// providers, and for a 403 that is really a rate limit (Google answers
// rateLimitExceeded with 403).  `detail` is the ProviderErrorDetail().
std::string CredentialHint(const std::string& provider, long status, const std::string& detail);

// "<provider> <operation> failed (HTTP <status>): <detail> — <hint>".
// A request that got no response at all says "(no response: <curl error>)".
std::string ProviderError(const std::string& provider, const std::string& operation,
                          const HttpResponse& resp);

// The status in a message that says "HTTP <status>", as ProviderError() and
// CloudHttpClient::ReadRange() write them; 0 when there is none.
long HttpStatusOf(const std::string& message);

} // namespace duckdb
