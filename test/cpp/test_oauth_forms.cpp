// The form bodies the interactive and client_credentials logins POST to the
// token endpoints (#60): every value is form-encoded, and the Microsoft
// interactive logins always ask for offline_access, so that a refresh token is
// issued.  The endpoints are replaced by OAuthSpy; no network.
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

// Values with every character that means something in a form body.
static const std::string kClientId = "id&x=1+2 /%";
static const std::string kSecret = "s3&c=r+e t/%";    // pragma: allowlist secret
static const std::string kRefresh = "M.R3_b+/x&y=z%"; // pragma: allowlist secret
static const std::string kDeviceCode = "dc&a=b+c/";

static const char* const kTokenResponse =
    R"({"access_token":"AT","refresh_token":"RT","expires_in":3600})";

static bool EndsWith(const std::string& s, const std::string& suffix) {
    return s.size() >= suffix.size() &&
           s.compare(s.size() - suffix.size(), suffix.size(), suffix) == 0;
}

static bool HasWord(const std::string& scope, const std::string& word) {
    std::istringstream words(scope);
    std::string w;
    while (words >> w)
        if (w == word)
            return true;
    return false;
}

static int CountWord(const std::string& scope, const std::string& word) {
    std::istringstream words(scope);
    std::string w;
    int n = 0;
    while (words >> w)
        n += w == word;
    return n;
}

// The scope the device-code request of a Microsoft interactive login asks for.
template <class Auth> static std::string DeviceCodeScope(OAuthSpy<Auth>& spy) {
    spy.responses = {"{}"}; // no device_code: the login stops after one request
    std::string err;
    CHECK(!spy.AcquireToken(err));
    if (spy.requests.size() != 1)
        return "<" + std::to_string(spy.requests.size()) + " requests>";
    CHECK(EndsWith(spy.requests[0].url, "/oauth2/v2.0/devicecode"));
    return DecodeForm(spy.requests[0].body)["scope"];
}

static void MicrosoftScopes() {
    { // SharePoint's default scope yields a refresh token
        OAuthSpy<SharePointDeviceCodeAuth> sp("tenant", "client", "");
        auto scope = DeviceCodeScope(sp);
        CHECK(HasWord(scope, "https://graph.microsoft.com/.default"));
        CHECK(HasWord(scope, "offline_access"));
    }
    { // a scope of the user's own is completed with offline_access
        OAuthSpy<SharePointDeviceCodeAuth> sp("tenant", "client",
                                              "https://graph.microsoft.com/Sites.Read.All");
        auto scope = DeviceCodeScope(sp);
        CHECK(HasWord(scope, "https://graph.microsoft.com/Sites.Read.All"));
        CHECK(HasWord(scope, "offline_access"));
    }
    { // ... and not twice
        OAuthSpy<SharePointDeviceCodeAuth> sp(
            "tenant", "client", "offline_access https://graph.microsoft.com/Files.Read");
        CHECK(CountWord(DeviceCodeScope(sp), "offline_access") == 1);
    }
    { // OneDrive: the same default as before, and a scope of the user's own
        OAuthSpy<OneDriveAuth> od("tenant", "client", "");
        auto scope = DeviceCodeScope(od);
        CHECK(HasWord(scope, "https://graph.microsoft.com/Files.ReadWrite"));
        CHECK(HasWord(scope, "offline_access"));

        OAuthSpy<OneDriveAuth> mine("tenant", "client", "https://graph.microsoft.com/Files.Read");
        scope = DeviceCodeScope(mine);
        CHECK(HasWord(scope, "https://graph.microsoft.com/Files.Read"));
        CHECK(!HasWord(scope, "https://graph.microsoft.com/Files.ReadWrite"));
        CHECK(HasWord(scope, "offline_access"));
    }
}

// The device-code flows: the first request and the poll that follows it.
// The poll waits the 5 s minimum interval, once per provider.
template <class Auth> static void DeviceCodeForms(const char* name) {
    OAuthSpy<Auth> spy("tenant", kClientId, "");
    spy.responses = {R"({"device_code":"dc&a=b+c/","user_code":"U","verification_uri":"https://v",)"
                     R"("expires_in":60,"interval":1})",
                     kTokenResponse};
    std::string err;
    bool ok = spy.AcquireToken(err);
    if (!ok)
        std::cout << name << ": " << err << "\n";
    CHECK(ok);
    CHECK(spy.requests.size() == 2);
    if (spy.requests.size() != 2)
        return;
    auto first = DecodeForm(spy.requests[0].body);
    CHECK(first["client_id"] == kClientId);
    auto poll = DecodeForm(spy.requests[1].body);
    CHECK(EndsWith(spy.requests[1].url, "/oauth2/v2.0/token"));
    CHECK(poll["client_id"] == kClientId);
    CHECK(poll["device_code"] == kDeviceCode);
    CHECK(poll["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code");
    CHECK(spy.RefreshTokenValue() == "RT");
}

// A refresh request carries the refresh token and the client back verbatim.
template <class Auth, class... Args>
static std::map<std::string, std::string> RefreshForm(Args&&... args) {
    OAuthSpy<Auth> spy(std::forward<Args>(args)...);
    spy.SetToken("", kRefresh, 0);
    spy.responses = {kTokenResponse};
    std::string err;
    CHECK(spy.RefreshToken(err));
    CHECK(spy.requests.size() == 1);
    if (spy.requests.size() != 1)
        return {};
    auto form = DecodeForm(spy.requests[0].body);
    CHECK(form["refresh_token"] == kRefresh);
    CHECK(form["grant_type"] == "refresh_token");
    return form;
}

static void RefreshForms() {
    auto sp = RefreshForm<SharePointDeviceCodeAuth>("tenant", kClientId, "");
    CHECK(sp["client_id"] == kClientId);
    CHECK(HasWord(sp["scope"], "offline_access"));

    auto od = RefreshForm<OneDriveAuth>("tenant", kClientId, "");
    CHECK(od["client_id"] == kClientId);
    CHECK(HasWord(od["scope"], "offline_access"));

    auto gd = RefreshForm<GDriveOAuthProvider>(kClientId, kSecret, 0);
    CHECK(gd["client_id"] == kClientId);
    CHECK(gd["client_secret"] == kSecret);

    auto dbx = RefreshForm<DropboxOAuthProvider>(kClientId, kSecret);
    CHECK(dbx["client_id"] == kClientId);
    CHECK(dbx["client_secret"] == kSecret);
}

// Dropbox reads the authorization code from the terminal.
static void DropboxCodeForm() {
    const std::string code = "c0de&grant_type=x+y/%";
    std::istringstream typed(code + "\n");
    auto* saved = std::cin.rdbuf(typed.rdbuf());
    OAuthSpy<DropboxOAuthProvider> spy(kClientId, kSecret);
    spy.responses = {kTokenResponse};
    std::string err;
    CHECK(spy.AcquireToken(err));
    std::cin.rdbuf(saved);
    CHECK(spy.requests.size() == 1);
    if (spy.requests.size() != 1)
        return;
    auto form = DecodeForm(spy.requests[0].body);
    CHECK(form["code"] == code);
    CHECK(form["grant_type"] == "authorization_code");
    CHECK(form["client_id"] == kClientId);
    CHECK(form["client_secret"] == kSecret);
}

template <class Auth> static void ClientCredentialsForm() {
    OAuthSpy<Auth> spy("tenant", kClientId, kSecret, "https://graph.microsoft.com/.default");
    spy.responses = {kTokenResponse};
    std::string err;
    CHECK(spy.AcquireToken(err));
    CHECK(spy.requests.size() == 1);
    if (spy.requests.size() != 1)
        return;
    auto form = DecodeForm(spy.requests[0].body);
    CHECK(form["client_id"] == kClientId);
    CHECK(form["client_secret"] == kSecret);
    CHECK(form["scope"] == "https://graph.microsoft.com/.default");
    CHECK(form["grant_type"] == "client_credentials");
}

int main() {
    MicrosoftScopes();
    RefreshForms();
    DropboxCodeForm();
    ClientCredentialsForm<SharePointClientCredentialsAuth>();
    ClientCredentialsForm<OneDriveClientCredentialsAuth>();
    DeviceCodeForms<SharePointDeviceCodeAuth>("sharepoint");
    DeviceCodeForms<OneDriveAuth>("onedrive");

    if (g_failures) {
        std::cout << "test_oauth_forms: " << g_failures << " check(s) failed\n";
        return 1;
    }
    std::cout << "test_oauth_forms: all checks passed\n";
    return 0;
}
