// A stand-in for an OAuth token endpoint: wraps a real auth provider class,
// records every form it POSTs and answers from a script, so the request bodies
// of the real flows can be checked without the network.
#pragma once

#include "core/cloud_auth.hpp"

#include <deque>
#include <map>
#include <string>
#include <vector>

namespace cloudfs_test {

struct FormRequest {
    std::string url;
    std::string body;
};

// application/x-www-form-urlencoded decoding: '+' is a space, %XX a byte.
inline std::map<std::string, std::string> DecodeForm(const std::string& body) {
    auto unescape = [](const std::string& s) {
        std::string out;
        for (size_t i = 0; i < s.size(); ++i) {
            if (s[i] == '+') {
                out += ' ';
            } else if (s[i] == '%' && i + 2 < s.size()) {
                out += static_cast<char>(std::stoi(s.substr(i + 1, 2), nullptr, 16));
                i += 2;
            } else {
                out += s[i];
            }
        }
        return out;
    };
    std::map<std::string, std::string> fields;
    size_t start = 0;
    while (start <= body.size()) {
        size_t amp = body.find('&', start);
        if (amp == std::string::npos)
            amp = body.size();
        auto pair = body.substr(start, amp - start);
        auto eq = pair.find('=');
        if (!pair.empty())
            fields[unescape(pair.substr(0, eq))] =
                eq == std::string::npos ? "" : unescape(pair.substr(eq + 1));
        start = amp + 1;
    }
    return fields;
}

template <class Provider> class OAuthSpy : public Provider {
  public:
    using Provider::AcquireToken;
    using Provider::Provider;
    using Provider::RefreshToken;

    std::vector<FormRequest> requests;
    std::deque<std::string> responses; // "" stands for a transport failure

    // Sets the token state as a test needs it: `expires_in` seconds from now.
    void SetToken(const std::string& access, const std::string& refresh, int expires_in) {
        this->token_.SetFromResponse(access, refresh, expires_in);
    }
    std::string RefreshTokenValue() const { return this->token_.refresh_token; }

  protected:
    std::string PostForm(const std::string& url, const std::string& body,
                         std::string& err) override {
        requests.push_back({url, body});
        if (responses.empty()) {
            err = "spy: no scripted response";
            return "";
        }
        auto resp = responses.front();
        responses.pop_front();
        if (resp.empty())
            err = "spy: connection refused";
        return resp;
    }
};

} // namespace cloudfs_test
