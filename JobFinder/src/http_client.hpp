#pragma once

#include <map>
#include <string>

namespace jf {

struct FetchResult {
    long status = 0;
    std::string body;
    std::string error;       // transport-level failure, empty on success
    std::string finalUrl;

    bool ok() const { return error.empty() && status >= 200 && status < 300; }
    // 401/403/429 (and LinkedIn's 999) mean "the board refused us". Any other
    // non-2xx status is a plain failure; neither may be read as "no results".
    bool refused() const { return error.empty() && (status == 401 || status == 403 || status == 429 || status == 999); }
};

class HttpClient {
public:
    HttpClient();
    ~HttpClient();

    FetchResult get(const std::string& url, const std::map<std::string, std::string>& headers = {},
                    const std::string& cookie = "");

    void setUserAgent(std::string ua) { userAgent_ = std::move(ua); }
    void setTimeoutSeconds(long s) { timeout_ = s; }

private:
    std::string userAgent_ =
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36";
    long timeout_ = 20;
};

}  // namespace jf
