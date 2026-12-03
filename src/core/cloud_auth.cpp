#include "core/cloud_auth.hpp"

#include "core/cloud_http.hpp"

#include <algorithm>
#include <cstring>
#include <iostream>
#include <sstream>

#include <curl/curl.h>

namespace duckdb {

// ─── Token lifecycle ──────────────────────────────────────────────────────────
bool OAuth2AuthBase::GetAccessToken(std::string& out, std::string& err) {
    std::lock_guard<std::mutex> lk(mu_);
    if (token_.IsValid() && !token_.IsExpiringSoon()) {
        out = token_.access_token;
        return true;
    }
    // Expired or expiring within 5 minutes: refresh, which never prompts.
    std::string refresh_err;
    if (!token_.refresh_token.empty()) {
        if (RefreshToken(refresh_err)) {
            out = token_.access_token;
            return true;
        }
        // Still valid for a few minutes: use it, and try again next time.
        if (token_.IsValid()) {
            out = token_.access_token;
            return true;
        }
        std::cerr << "\n[cloudfs " << provider_
                  << "] The access token expired and could not be refreshed: " << refresh_err
                  << "\nYou need to sign in again.\n";
    }
    if (!AcquireToken(err)) {
        if (!refresh_err.empty())
            err += " (after the refresh failed: " + refresh_err + ")";
        return false;
    }
    out = token_.access_token;
    return true;
}

bool OAuth2AuthBase::TakeRefreshResponse(const std::string& resp, int min_expires_in,
                                         std::string& err) {
    const std::string what = provider_ + " refresh: ";
    if (resp.empty()) {
        err = what + "token request failed: " + err;
        return false;
    }
    std::string ec = JsonGet(resp, "error");
    if (!ec.empty()) {
        std::string description = JsonGet(resp, "error_description");
        err = what + ec + (description.empty() ? "" : " — " + description);
        return false;
    }
    std::string at = JsonGet(resp, "access_token");
    if (at.empty()) {
        err = what + "no access_token in the response";
        return false;
    }
    std::string rt = JsonGet(resp, "refresh_token");
    token_.SetFromResponse(at, rt.empty() ? token_.refresh_token : rt,
                           std::max(JsonGetInt(resp, "expires_in"), min_expires_in));
    return true;
}

// ─── Shared HTTP POST helper ──────────────────────────────────────────────────
static size_t WriteCb(char* p, size_t s, size_t n, void* ud) {
    static_cast<std::string*>(ud)->append(p, s * n);
    return s * n;
}

std::string OAuth2AuthBase::PostForm(const std::string& url, const std::string& body,
                                     std::string& err) {
    std::string resp;
    CURL* c = curl_easy_init();
    curl_easy_setopt(c, CURLOPT_URL, url.c_str());
    curl_easy_setopt(c, CURLOPT_POST, 1L);
    curl_easy_setopt(c, CURLOPT_POSTFIELDS, body.c_str());
    curl_easy_setopt(c, CURLOPT_POSTFIELDSIZE, (long)body.size());
    curl_easy_setopt(c, CURLOPT_WRITEFUNCTION, WriteCb);
    curl_easy_setopt(c, CURLOPT_WRITEDATA, &resp);
    curl_easy_setopt(c, CURLOPT_TIMEOUT, 30L);
    curl_easy_setopt(c, CURLOPT_SSL_VERIFYPEER, 1L);
    UseTrustStore(c);
    struct curl_slist* h =
        curl_slist_append(nullptr, "Content-Type: application/x-www-form-urlencoded");
    curl_easy_setopt(c, CURLOPT_HTTPHEADER, h);
    CURLcode rc = curl_easy_perform(c);
    curl_slist_free_all(h);
    curl_easy_cleanup(c);
    if (rc != CURLE_OK) {
        err = curl_easy_strerror(rc);
        return "";
    }
    return resp;
}

std::string OAuth2AuthBase::AddScope(const std::string& scope, const std::string& word) {
    std::istringstream words(scope);
    std::string w;
    while (words >> w)
        if (w == word)
            return scope;
    return scope.empty() ? word : scope + " " + word;
}

// Token endpoints answer with a flat JSON object; these are thin wrappers kept
// for the auth providers' convenience.
std::string OAuth2AuthBase::JsonGet(const std::string& json, const std::string& key) {
    return JsonUtil::GetString(json, key);
}

int OAuth2AuthBase::JsonGetInt(const std::string& json, const std::string& key) {
    return (int)JsonUtil::GetInt64(json, key);
}

} // namespace duckdb
