#include "http_client.hpp"

#include <curl/curl.h>

#include <mutex>

namespace jf {

namespace {

std::once_flag g_curlInit;

size_t writeCb(char* ptr, size_t size, size_t nmemb, void* userdata) {
    auto* out = static_cast<std::string*>(userdata);
    out->append(ptr, size * nmemb);
    return size * nmemb;
}

}  // namespace

HttpClient::HttpClient() {
    std::call_once(g_curlInit, [] { curl_global_init(CURL_GLOBAL_DEFAULT); });
}

HttpClient::~HttpClient() = default;

FetchResult HttpClient::get(const std::string& url, const std::map<std::string, std::string>& headers,
                            const std::string& cookie) {
    FetchResult result;
    CURL* curl = curl_easy_init();
    if (!curl) {
        result.error = "could not initialise curl";
        return result;
    }

    curl_slist* headerList = nullptr;
    headerList = curl_slist_append(headerList, "Accept: text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8");
    headerList = curl_slist_append(headerList, "Accept-Language: en-US,en;q=0.9");
    for (const auto& [k, v] : headers) {
        headerList = curl_slist_append(headerList, (k + ": " + v).c_str());
    }

    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headerList);
    curl_easy_setopt(curl, CURLOPT_USERAGENT, userAgent_.c_str());
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 1L);
    curl_easy_setopt(curl, CURLOPT_MAXREDIRS, 5L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, timeout_);
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 10L);
    curl_easy_setopt(curl, CURLOPT_ACCEPT_ENCODING, "");  // let curl negotiate gzip
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, writeCb);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &result.body);
    if (!cookie.empty()) curl_easy_setopt(curl, CURLOPT_COOKIE, cookie.c_str());

    const CURLcode rc = curl_easy_perform(curl);
    if (rc != CURLE_OK) {
        result.error = curl_easy_strerror(rc);
    } else {
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &result.status);
        char* effective = nullptr;
        if (curl_easy_getinfo(curl, CURLINFO_EFFECTIVE_URL, &effective) == CURLE_OK && effective) {
            result.finalUrl = effective;
        }
    }

    curl_slist_free_all(headerList);
    curl_easy_cleanup(curl);
    return result;
}

}  // namespace jf
