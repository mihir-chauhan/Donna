#include "util.hpp"

#include <algorithm>
#include <cctype>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <sstream>

namespace jf {

std::string trim(const std::string& s) {
    size_t b = s.find_first_not_of(" \t\r\n\f\v");
    if (b == std::string::npos) return "";
    size_t e = s.find_last_not_of(" \t\r\n\f\v");
    return s.substr(b, e - b + 1);
}

std::string toLower(std::string s) {
    std::transform(s.begin(), s.end(), s.begin(),
                   [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return s;
}

std::string toUpper(std::string s) {
    std::transform(s.begin(), s.end(), s.begin(),
                   [](unsigned char c) { return static_cast<char>(std::toupper(c)); });
    return s;
}

std::string collapseWhitespace(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    bool inSpace = false;
    for (unsigned char c : s) {
        if (std::isspace(c)) {
            inSpace = true;
        } else {
            if (inSpace && !out.empty()) out += ' ';
            inSpace = false;
            out += static_cast<char>(c);
        }
    }
    return out;
}

std::vector<std::string> split(const std::string& s, char delim) {
    std::vector<std::string> parts;
    std::string cur;
    std::istringstream is(s);
    while (std::getline(is, cur, delim)) parts.push_back(cur);
    return parts;
}

bool startsWith(const std::string& s, const std::string& prefix) {
    return s.size() >= prefix.size() && s.compare(0, prefix.size(), prefix) == 0;
}

bool contains(const std::string& haystack, const std::string& needle) {
    return haystack.find(needle) != std::string::npos;
}

bool icontains(const std::string& haystack, const std::string& needle) {
    if (needle.empty()) return true;
    return toLower(haystack).find(toLower(needle)) != std::string::npos;
}

std::string urlDecode(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size(); i++) {
        if (s[i] == '+') {
            out += ' ';
        } else if (s[i] == '%' && i + 2 < s.size() && std::isxdigit(static_cast<unsigned char>(s[i + 1])) &&
                   std::isxdigit(static_cast<unsigned char>(s[i + 2]))) {
            out += static_cast<char>(std::stoi(s.substr(i + 1, 2), nullptr, 16));
            i += 2;
        } else {
            out += s[i];
        }
    }
    return out;
}

std::string urlEncode(const std::string& s) {
    static const char* hex = "0123456789ABCDEF";
    std::string out;
    for (unsigned char c : s) {
        if (std::isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') {
            out += static_cast<char>(c);
        } else {
            out += '%';
            out += hex[c >> 4];
            out += hex[c & 0xF];
        }
    }
    return out;
}

std::string urlHost(const std::string& url) {
    size_t start = url.find("://");
    start = (start == std::string::npos) ? 0 : start + 3;
    size_t end = url.find_first_of("/?#", start);
    std::string host = toLower(url.substr(start, end == std::string::npos ? std::string::npos : end - start));
    size_t at = host.find('@');
    if (at != std::string::npos) host = host.substr(at + 1);
    size_t colon = host.find(':');
    if (colon != std::string::npos) host = host.substr(0, colon);
    if (startsWith(host, "www.")) host = host.substr(4);
    return host;
}

std::string urlParam(const std::string& url, const std::string& key) {
    size_t q = url.find('?');
    if (q == std::string::npos) return "";
    std::string query = url.substr(q + 1);
    size_t hash = query.find('#');
    if (hash != std::string::npos) query = query.substr(0, hash);
    for (const std::string& pair : split(query, '&')) {
        size_t eq = pair.find('=');
        if (eq == std::string::npos) continue;
        if (urlDecode(pair.substr(0, eq)) == key) return urlDecode(pair.substr(eq + 1));
    }
    return "";
}

std::string fingerprint(const std::string& s) {
    uint64_t h = 1469598103934665603ULL;  // FNV-1a 64
    for (unsigned char c : s) {
        h ^= c;
        h *= 1099511628211ULL;
    }
    char buf[17];
    snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(h));
    return std::string(buf);
}

int64_t nowUnix() { return static_cast<int64_t>(std::time(nullptr)); }

static std::string formatUtc(const char* fmt, std::time_t t = std::time(nullptr)) {
    std::tm tm{};
    gmtime_r(&t, &tm);
    char buf[64];
    std::strftime(buf, sizeof(buf), fmt, &tm);
    return std::string(buf);
}

std::string nowIso8601() { return formatUtc("%Y-%m-%dT%H:%M:%SZ"); }
std::string todayDate() { return formatUtc("%Y-%m-%d"); }
std::string isoFromUnix(int64_t unixSeconds) {
    return formatUtc("%Y-%m-%dT%H:%M:%SZ", static_cast<std::time_t>(unixSeconds));
}

std::string utf8Truncate(const std::string& s, size_t maxBytes) {
    if (s.size() <= maxBytes) return s;
    size_t cut = maxBytes;
    // Back off over continuation bytes (10xxxxxx) so the cut lands on a code point boundary.
    while (cut > 0 && (static_cast<unsigned char>(s[cut]) & 0xC0) == 0x80) cut--;
    return s.substr(0, cut);
}

std::string normalizeDate(const std::string& raw) {
    std::string s = trim(raw);
    if (s.empty()) return "";

    // Already ISO-ish: 2026-09-19 or 2026-09-19T12:00:00Z
    if (s.size() >= 10 && s[4] == '-' && s[7] == '-' && std::isdigit(static_cast<unsigned char>(s[0]))) {
        return s.substr(0, 10);
    }

    // Relative phrasing used by job boards: "3 days ago", "Posted 2 weeks ago", "today".
    std::string low = toLower(s);
    int amount = 0;
    bool haveAmount = false;
    for (size_t i = 0; i < low.size(); i++) {
        if (std::isdigit(static_cast<unsigned char>(low[i]))) {
            amount = amount * 10 + (low[i] - '0');
            haveAmount = true;
        } else if (haveAmount) {
            break;
        }
    }
    int days = -1;
    if (contains(low, "today") || contains(low, "just posted") || contains(low, "hour") ||
        contains(low, "minute")) {
        days = 0;
    } else if (contains(low, "yesterday")) {
        days = 1;
    } else if (haveAmount && contains(low, "day")) {
        days = amount;
    } else if (haveAmount && contains(low, "week")) {
        days = amount * 7;
    } else if (haveAmount && contains(low, "month")) {
        days = amount * 30;
    }
    if (days >= 0) {
        std::time_t t = std::time(nullptr) - static_cast<std::time_t>(days) * 86400;
        std::tm tm{};
        gmtime_r(&t, &tm);
        char buf[16];
        std::strftime(buf, sizeof(buf), "%Y-%m-%d", &tm);
        return std::string(buf);
    }
    return "";
}

std::string readFile(const std::string& path, bool* ok) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        if (ok) *ok = false;
        return "";
    }
    std::ostringstream ss;
    ss << in.rdbuf();
    if (ok) *ok = true;
    return ss.str();
}

bool writeFile(const std::string& path, const std::string& content) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) return false;
    out << content;
    return out.good();
}

}  // namespace jf
