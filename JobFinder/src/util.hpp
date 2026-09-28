#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace jf {

std::string trim(const std::string& s);
std::string toLower(std::string s);
std::string toUpper(std::string s);
std::string collapseWhitespace(const std::string& s);
std::vector<std::string> split(const std::string& s, char delim);
bool startsWith(const std::string& s, const std::string& prefix);
bool contains(const std::string& haystack, const std::string& needle);
bool icontains(const std::string& haystack, const std::string& needle);

// Longest prefix of `s` that is at most `maxBytes` long and does not split a
// UTF-8 sequence.
std::string utf8Truncate(const std::string& s, size_t maxBytes);

std::string urlDecode(const std::string& s);
std::string urlEncode(const std::string& s);

// Host component of an http(s) URL, lowercased and without "www.".
std::string urlHost(const std::string& url);
// Value of a query parameter in a URL, URL-decoded ("" if absent).
std::string urlParam(const std::string& url, const std::string& key);

// Stable 64-bit content hash, rendered as 16 hex chars. Used for job ids.
std::string fingerprint(const std::string& s);

std::string nowIso8601();          // e.g. 2026-09-19T14:03:55Z
std::string todayDate();           // e.g. 2026-09-19
std::string isoFromUnix(int64_t unixSeconds);  // same format as nowIso8601()
int64_t nowUnix();

// Best-effort conversion of assorted date strings to YYYY-MM-DD ("" if unparseable).
std::string normalizeDate(const std::string& raw);

std::string readFile(const std::string& path, bool* ok = nullptr);
bool writeFile(const std::string& path, const std::string& content);

}  // namespace jf
