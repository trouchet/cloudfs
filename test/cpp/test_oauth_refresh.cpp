// When OAuth2AuthBase::GetAccessToken() refreshes and when it signs in again
// (#44): a refresh token is used as soon as the access token is close to
// expiry, and a refresh that fails says why.  Uses a fake provider and
// OAuthSpy in place of the token endpoints; no network.
//
// Needs a finished release build:  make release && make -C test/cpp oauth

#include "providers/dropbox_backend.hpp"
#include "providers/gdrive_backend.hpp"
#include "providers/onedrive_backend.hpp"
#include "providers/sharepoint_backend.hpp"

#include "oauth_spy.hpp"

#include <iostream>
#include <sstream>
#include <string>

using namespace duckdb;
using namespace cloudfs_test;

static int g_failures = 0;
#define CHECK(cond)                                                   \
    do {                                                              \
        if (!(cond)) {                                                \
            ++g_failures;                                             \
            std::cout << "FAIL line " << __LINE__ << ": " #cond "\n"; \
        }                                                             \
    } while (0)

static bool Contains(const std::string& s, const std::string& part) {
    return s.find(part) != std::string::npos;
}

// AcquireToken() stands for the interactive login, RefreshToken() for the
// token endpoint; both are scripted.
class FakeOAuth : public OAuth2AuthBase {
  public:
    FakeOAuth() : OAuth2AuthBase("fake") {}

    int acquired = 0, refreshed = 0;
    bool refresh_ok = true, acquire_ok = true;

    void SetToken(const std::string& access, const std::string& refresh, int expires_in) {
        token_.SetFromResponse(access, refresh, expires_in);
    }

  protected:
    bool AcquireToken(std::string& err) override {
        ++acquired;
        if (!acquire_ok) {
            err = "fake: authorization timed out";
            return false;
        }
        token_.SetFromResponse("AT-login", "RT-login", 3600);
        return true;
    }
    bool RefreshToken(std::string& err) override {
        ++refreshed;
        if (!refresh_ok) {
            err = "fake refresh: invalid_grant — AADSTS70008: the refresh token has expired";
            return false;
        }
        token_.SetFromResponse("AT-refreshed", token_.refresh_token, 3600);
        return true;
    }
};

// Runs GetAccessToken() with stderr captured.
static bool Get(FakeOAuth& auth, std::string& token, std::string& err, std::string& printed) {
    std::ostringstream captured;
    auto* saved = std::cerr.rdbuf(captured.rdbuf());
    bool ok = auth.GetAccessToken(token, err);
    std::cerr.rdbuf(saved);
    printed = captured.str();
    return ok;
}

static void RefreshWindow() {
    std::string token, err, printed;
    { // fresh token: used as is
        FakeOAuth auth;
        auth.SetToken("AT-0", "RT-0", 3600);
        CHECK(Get(auth, token, err, printed) && token == "AT-0");
        CHECK(auth.refreshed == 0 && auth.acquired == 0);
    }
    { // valid but expiring in under 5 minutes: refreshed, no new login (#44)
        FakeOAuth auth;
        auth.SetToken("AT-0", "RT-0", 120);
        CHECK(Get(auth, token, err, printed));
        CHECK(token == "AT-refreshed");
        CHECK(auth.refreshed == 1);
        CHECK(auth.acquired == 0);
    }
    { // expired: refreshed, no new login
        FakeOAuth auth;
        auth.SetToken("AT-0", "RT-0", -10);
        CHECK(Get(auth, token, err, printed) && token == "AT-refreshed");
        CHECK(auth.refreshed == 1 && auth.acquired == 0);
    }
    { // expiring soon and the refresh fails: the token still valid is used
        FakeOAuth auth;
        auth.refresh_ok = false;
        auth.SetToken("AT-0", "RT-0", 120);
        CHECK(Get(auth, token, err, printed) && token == "AT-0");
        CHECK(auth.refreshed == 1 && auth.acquired == 0);
    }
    { // no refresh token (client_credentials and the like): acquired again
        FakeOAuth auth;
        auth.SetToken("AT-0", "", 120);
        CHECK(Get(auth, token, err, printed) && token == "AT-login");
        CHECK(auth.refreshed == 0 && auth.acquired == 1);
    }
}

static void RefreshFailure() {
    std::string token, err, printed;
    { // expired, the refresh fails, the new login succeeds: the cause is shown first
        FakeOAuth auth;
        auth.refresh_ok = false;
        auth.SetToken("AT-0", "RT-0", -10);
        CHECK(Get(auth, token, err, printed) && token == "AT-login");
        CHECK(auth.refreshed == 1 && auth.acquired == 1);
        CHECK(Contains(printed, "invalid_grant"));
        CHECK(Contains(printed, "sign in again"));
    }
    { // ... and the new login fails as well: the error names both causes
        FakeOAuth auth;
        auth.refresh_ok = false;
        auth.acquire_ok = false;
        auth.SetToken("AT-0", "RT-0", -10);
        CHECK(!Get(auth, token, err, printed));
        CHECK(Contains(err, "authorization timed out"));
        CHECK(Contains(err, "invalid_grant"));
        CHECK(Contains(err, "AADSTS70008"));
    }
}

// Every provider's RefreshToken() says why it failed.
template <class Auth, class... Args> static void RefreshErrors(const char* name, Args... args) {
    const char* rejected =
        R"({"error":"invalid_grant","error_description":"Token has been expired or revoked."})";
    struct Case {
        std::string response, expect1, expect2;
    } cases[] = {
        {rejected, "invalid_grant", "expired or revoked"},
        {"", "connection refused", "refresh"},             // transport failure
        {R"({"expires_in":3600})", "no access_token", ""}, // malformed answer
    };
    for (auto& c : cases) {
        OAuthSpy<Auth> spy(args...);
        spy.SetToken("", "RT-0", 0);
        spy.responses = {c.response};
        std::string err;
        bool ok = spy.RefreshToken(err);
        CHECK(!ok);
        bool named = Contains(err, c.expect1) && Contains(err, c.expect2);
        if (!named)
            std::cout << "  " << name << " refresh err for '" << c.response << "': \"" << err
                      << "\"\n";
        CHECK(named);
    }
}

int main() {
    RefreshWindow();
    RefreshFailure();
    RefreshErrors<SharePointDeviceCodeAuth>("sharepoint", "t", "c", "");
    RefreshErrors<OneDriveAuth>("onedrive", "t", "c", "");
    RefreshErrors<GDriveOAuthProvider>("gdrive", "c", "s", 0);
    RefreshErrors<DropboxOAuthProvider>("dropbox", "k", "s");

    if (g_failures) {
        std::cout << "test_oauth_refresh: " << g_failures << " check(s) failed\n";
        return 1;
    }
    std::cout << "test_oauth_refresh: all checks passed\n";
    return 0;
}
