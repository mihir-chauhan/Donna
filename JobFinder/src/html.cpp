#include "html.hpp"

#include <cctype>
#include <cstdlib>

#include "util.hpp"

namespace jf {

namespace {
void appendCodepoint(std::string& out, unsigned cp) {
    if (cp == 0) return;
    if (cp <= 0x7F) {
        out += static_cast<char>(cp);
    } else if (cp <= 0x7FF) {
        out += static_cast<char>(0xC0 | (cp >> 6));
        out += static_cast<char>(0x80 | (cp & 0x3F));
    } else if (cp <= 0xFFFF) {
        out += static_cast<char>(0xE0 | (cp >> 12));
        out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
        out += static_cast<char>(0x80 | (cp & 0x3F));
    } else {
        out += static_cast<char>(0xF0 | (cp >> 18));
        out += static_cast<char>(0x80 | ((cp >> 12) & 0x3F));
        out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
        out += static_cast<char>(0x80 | (cp & 0x3F));
    }
}
}  // namespace

std::string decodeEntities(const std::string& s) {
    static const std::pair<const char*, const char*> kNamed[] = {
        {"&amp;", "&"},   {"&lt;", "<"},     {"&gt;", ">"},    {"&quot;", "\""}, {"&apos;", "'"},
        {"&#39;", "'"},   {"&nbsp;", " "},   {"&mdash;", "-"}, {"&ndash;", "-"}, {"&hellip;", "..."},
        {"&rsquo;", "'"}, {"&lsquo;", "'"},  {"&ldquo;", "\""},{"&rdquo;", "\""},{"&middot;", "."}};

    std::string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size();) {
        if (s[i] != '&') {
            out += s[i++];
            continue;
        }
        bool matched = false;
        for (const auto& [name, repl] : kNamed) {
            const size_t n = std::string(name).size();
            if (s.compare(i, n, name) == 0) {
                out += repl;
                i += n;
                matched = true;
                break;
            }
        }
        if (matched) continue;

        if (i + 2 < s.size() && s[i + 1] == '#') {
            size_t semi = s.find(';', i);
            if (semi != std::string::npos && semi - i <= 10) {
                std::string digits = s.substr(i + 2, semi - i - 2);
                unsigned cp = 0;
                if (!digits.empty() && (digits[0] == 'x' || digits[0] == 'X')) {
                    cp = static_cast<unsigned>(strtoul(digits.c_str() + 1, nullptr, 16));
                } else {
                    cp = static_cast<unsigned>(strtoul(digits.c_str(), nullptr, 10));
                }
                if (cp) {
                    appendCodepoint(out, cp);
                    i = semi + 1;
                    continue;
                }
            }
        }
        out += s[i++];
    }
    return out;
}

std::string stripTags(const std::string& html) {
    std::string out;
    out.reserve(html.size());
    bool inTag = false;
    for (size_t i = 0; i < html.size(); i++) {
        if (html[i] == '<') {
            inTag = true;
            out += ' ';
        } else if (html[i] == '>') {
            inTag = false;
        } else if (!inTag) {
            out += html[i];
        }
    }
    return collapseWhitespace(decodeEntities(out));
}

std::string textOfClass(const std::string& html, const std::string& className) {
    size_t pos = html.find(className);
    if (pos == std::string::npos) return "";

    // Walk back to the opening '<' to learn the tag name, so nested markup
    // (job boards wrap company names in an inner <a>) is included, not cut off.
    size_t tagStart = html.rfind('<', pos);
    if (tagStart == std::string::npos) return "";
    size_t nameStart = tagStart + 1;
    size_t nameEnd = nameStart;
    while (nameEnd < html.size() && (std::isalnum(static_cast<unsigned char>(html[nameEnd])) || html[nameEnd] == '-')) {
        nameEnd++;
    }
    const std::string tag = toLower(html.substr(nameStart, nameEnd - nameStart));

    size_t gt = html.find('>', pos);
    if (gt == std::string::npos || tag.empty()) return "";
    if (gt > 0 && html[gt - 1] == '/') return "";  // self-closing: no text content

    const std::string openTag = "<" + tag;
    const std::string closeTag = "</" + tag;
    int depth = 1;
    size_t i = gt + 1;
    while (i < html.size() && depth > 0) {
        const size_t nextOpen = html.find(openTag, i);
        const size_t nextClose = html.find(closeTag, i);
        if (nextClose == std::string::npos) break;
        if (nextOpen != std::string::npos && nextOpen < nextClose) {
            depth++;
            i = nextOpen + openTag.size();
        } else {
            depth--;
            if (depth == 0) return trim(stripTags(html.substr(gt + 1, nextClose - gt - 1)));
            i = nextClose + closeTag.size();
        }
    }
    // Unbalanced markup: fall back to the text up to the next tag.
    const size_t end = html.find('<', gt);
    return trim(stripTags(html.substr(gt + 1, (end == std::string::npos ? html.size() : end) - gt - 1)));
}

std::string attrValue(const std::string& html, const std::string& attr, size_t fromPos) {
    const std::string needle = attr + "=\"";
    size_t pos = html.find(needle, fromPos);
    if (pos == std::string::npos) {
        const std::string alt = attr + "='";
        pos = html.find(alt, fromPos);
        if (pos == std::string::npos) return "";
        size_t start = pos + alt.size();
        size_t end = html.find('\'', start);
        if (end == std::string::npos) return "";
        return decodeEntities(html.substr(start, end - start));
    }
    size_t start = pos + needle.size();
    size_t end = html.find('"', start);
    if (end == std::string::npos) return "";
    return decodeEntities(html.substr(start, end - start));
}

std::string attrOfClass(const std::string& html, const std::string& className, const std::string& attr) {
    size_t pos = html.find(className);
    if (pos == std::string::npos) return "";
    size_t tagStart = html.rfind('<', pos);
    size_t tagEnd = html.find('>', pos);
    if (tagStart == std::string::npos || tagEnd == std::string::npos) return "";
    return attrValue(html.substr(tagStart, tagEnd - tagStart + 1), attr);
}

std::vector<Json> extractJsonLd(const std::string& html) {
    std::vector<Json> out;
    size_t pos = 0;
    while ((pos = html.find("application/ld+json", pos)) != std::string::npos) {
        size_t gt = html.find('>', pos);
        if (gt == std::string::npos) break;
        size_t end = html.find("</script", gt);
        if (end == std::string::npos) break;
        const std::string payload = trim(html.substr(gt + 1, end - gt - 1));
        Json parsed = Json::parse(payload);
        if (!parsed.isNull()) out.push_back(std::move(parsed));
        pos = end;
    }
    return out;
}

std::string extractJsonAfter(const std::string& html, const std::string& marker) {
    size_t pos = html.find(marker);
    if (pos == std::string::npos) return "";
    size_t start = html.find('{', pos);
    if (start == std::string::npos) return "";

    int depth = 0;
    bool inString = false, escaped = false;
    for (size_t i = start; i < html.size(); i++) {
        const char c = html[i];
        if (escaped) { escaped = false; continue; }
        if (c == '\\' && inString) { escaped = true; continue; }
        if (c == '"') { inString = !inString; continue; }
        if (inString) continue;
        if (c == '{') depth++;
        else if (c == '}' && --depth == 0) return html.substr(start, i - start + 1);
    }
    return "";
}

std::vector<std::string> chunksAt(const std::string& html, const std::string& delimiter) {
    std::vector<std::string> out;
    size_t pos = html.find(delimiter);
    while (pos != std::string::npos) {
        size_t next = html.find(delimiter, pos + delimiter.size());
        out.push_back(html.substr(pos, next == std::string::npos ? std::string::npos : next - pos));
        pos = next;
    }
    return out;
}

}  // namespace jf
