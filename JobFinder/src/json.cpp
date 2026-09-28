#include "json.hpp"

#include <cmath>
#include <cstdio>
#include <cstdlib>

namespace jf {

namespace {
const Json kNull;

void appendUtf8(std::string& out, unsigned cp) {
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

class Parser {
public:
    Parser(const std::string& s) : s_(s) {}

    bool parse(Json& out) {
        skipWs();
        if (!value(out, 0)) return false;
        skipWs();
        return true;  // trailing content is tolerated (handy for embedded JSON)
    }

    std::string err;
    size_t pos() const { return i_; }

private:
    static constexpr int kMaxDepth = 200;

    void skipWs() {
        while (i_ < s_.size() && (s_[i_] == ' ' || s_[i_] == '\t' || s_[i_] == '\n' || s_[i_] == '\r')) i_++;
    }

    bool fail(const char* msg) {
        if (err.empty()) err = std::string(msg) + " at offset " + std::to_string(i_);
        return false;
    }

    bool value(Json& out, int depth) {
        if (depth > kMaxDepth) return fail("nesting too deep");
        if (i_ >= s_.size()) return fail("unexpected end of input");
        switch (s_[i_]) {
            case '{': return object(out, depth);
            case '[': return array(out, depth);
            case '"': {
                std::string str;
                if (!string(str)) return false;
                out = Json(str);
                return true;
            }
            case 't':
                if (s_.compare(i_, 4, "true") == 0) { i_ += 4; out = Json(true); return true; }
                return fail("invalid literal");
            case 'f':
                if (s_.compare(i_, 5, "false") == 0) { i_ += 5; out = Json(false); return true; }
                return fail("invalid literal");
            case 'n':
                if (s_.compare(i_, 4, "null") == 0) { i_ += 4; out = Json(); return true; }
                return fail("invalid literal");
            default: return number(out);
        }
    }

    bool object(Json& out, int depth) {
        out = Json::object();
        i_++;  // '{'
        skipWs();
        if (i_ < s_.size() && s_[i_] == '}') { i_++; return true; }
        while (true) {
            skipWs();
            if (i_ >= s_.size() || s_[i_] != '"') return fail("expected object key");
            std::string key;
            if (!string(key)) return false;
            skipWs();
            if (i_ >= s_.size() || s_[i_] != ':') return fail("expected ':'");
            i_++;
            skipWs();
            Json v;
            if (!value(v, depth + 1)) return false;
            out.set(key, std::move(v));
            skipWs();
            if (i_ >= s_.size()) return fail("unterminated object");
            if (s_[i_] == ',') { i_++; continue; }
            if (s_[i_] == '}') { i_++; return true; }
            return fail("expected ',' or '}'");
        }
    }

    bool array(Json& out, int depth) {
        out = Json::array();
        i_++;  // '['
        skipWs();
        if (i_ < s_.size() && s_[i_] == ']') { i_++; return true; }
        while (true) {
            skipWs();
            Json v;
            if (!value(v, depth + 1)) return false;
            out.push(std::move(v));
            skipWs();
            if (i_ >= s_.size()) return fail("unterminated array");
            if (s_[i_] == ',') { i_++; continue; }
            if (s_[i_] == ']') { i_++; return true; }
            return fail("expected ',' or ']'");
        }
    }

    bool string(std::string& out) {
        out.clear();
        i_++;  // opening quote
        while (i_ < s_.size()) {
            char c = s_[i_++];
            if (c == '"') return true;
            if (c != '\\') { out += c; continue; }
            if (i_ >= s_.size()) break;
            char e = s_[i_++];
            switch (e) {
                case '"': out += '"'; break;
                case '\\': out += '\\'; break;
                case '/': out += '/'; break;
                case 'b': out += '\b'; break;
                case 'f': out += '\f'; break;
                case 'n': out += '\n'; break;
                case 'r': out += '\r'; break;
                case 't': out += '\t'; break;
                case 'u': {
                    if (i_ + 4 > s_.size()) return fail("bad \\u escape");
                    unsigned cp = static_cast<unsigned>(strtoul(s_.substr(i_, 4).c_str(), nullptr, 16));
                    i_ += 4;
                    if (cp >= 0xD800 && cp <= 0xDBFF && i_ + 6 <= s_.size() && s_[i_] == '\\' && s_[i_ + 1] == 'u') {
                        unsigned lo = static_cast<unsigned>(strtoul(s_.substr(i_ + 2, 4).c_str(), nullptr, 16));
                        if (lo >= 0xDC00 && lo <= 0xDFFF) {
                            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                            i_ += 6;
                        }
                    }
                    appendUtf8(out, cp);
                    break;
                }
                default: return fail("bad escape");
            }
        }
        return fail("unterminated string");
    }

    bool number(Json& out) {
        const char* start = s_.c_str() + i_;
        char* end = nullptr;
        double d = strtod(start, &end);
        if (end == start) return fail("invalid value");
        i_ += static_cast<size_t>(end - start);
        out = Json(d);
        return true;
    }

    const std::string& s_;
    size_t i_ = 0;
};
}  // namespace

Json Json::array(std::vector<Json> v) {
    Json j;
    j.type_ = Type::Array;
    j.arr_ = std::move(v);
    return j;
}

Json Json::object(std::map<std::string, Json> m) {
    Json j;
    j.type_ = Type::Object;
    j.obj_ = std::move(m);
    return j;
}

std::string Json::asString(const std::string& def) const {
    if (type_ == Type::String) return str_;
    if (type_ == Type::Number || type_ == Type::Bool) return dump();
    return def;
}

double Json::asNumber(double def) const {
    if (type_ == Type::Number) return num_;
    if (type_ == Type::Bool) return bool_ ? 1 : 0;
    if (type_ == Type::String) {
        try { return std::stod(str_); } catch (...) { return def; }
    }
    return def;
}

long long Json::asInt(long long def) const {
    const double v = asNumber(static_cast<double>(def));
    // Casting a non-finite or out-of-range double to an integer is undefined behaviour.
    if (!std::isfinite(v) || v >= 9.2e18 || v <= -9.2e18) return def;
    return static_cast<long long>(v);
}

bool Json::asBool(bool def) const {
    switch (type_) {
        case Type::Bool: return bool_;
        case Type::Number: return num_ != 0;
        case Type::String: return str_ == "1" || str_ == "true" || str_ == "yes" || str_ == "on";
        case Type::Null: return def;
        default: return def;
    }
}

bool Json::has(const std::string& key) const { return type_ == Type::Object && obj_.count(key) > 0; }

const Json& Json::operator[](const std::string& key) const {
    if (type_ != Type::Object) return kNull;
    auto it = obj_.find(key);
    return it == obj_.end() ? kNull : it->second;
}

Json& Json::operator[](const std::string& key) {
    if (type_ != Type::Object) { type_ = Type::Object; }
    return obj_[key];
}

void Json::push(Json v) {
    if (type_ != Type::Array) { type_ = Type::Array; }
    arr_.push_back(std::move(v));
}

void Json::set(const std::string& key, Json v) {
    if (type_ != Type::Object) { type_ = Type::Object; }
    obj_[key] = std::move(v);
}

std::string jsonEscape(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out += static_cast<char>(c);
                }
        }
    }
    return out;
}

void Json::dumpTo(std::string& out, int indent, int depth) const {
    auto newline = [&](int d) {
        if (indent < 0) return;
        out += '\n';
        out.append(static_cast<size_t>(indent * d), ' ');
    };

    switch (type_) {
        case Type::Null: out += "null"; break;
        case Type::Bool: out += bool_ ? "true" : "false"; break;
        case Type::Number: {
            if (!std::isfinite(num_)) { out += "null"; break; }
            // Range-check before the cast: converting an out-of-range double is UB.
            if (std::fabs(num_) < 1e15 && num_ == std::trunc(num_)) {
                out += std::to_string(static_cast<long long>(num_));
            } else {
                char buf[40];
                snprintf(buf, sizeof(buf), "%.10g", num_);
                out += buf;
            }
            break;
        }
        case Type::String: out += '"'; out += jsonEscape(str_); out += '"'; break;
        case Type::Array: {
            if (arr_.empty()) { out += "[]"; break; }
            out += '[';
            for (size_t i = 0; i < arr_.size(); i++) {
                if (i) out += ',';
                newline(depth + 1);
                arr_[i].dumpTo(out, indent, depth + 1);
            }
            newline(depth);
            out += ']';
            break;
        }
        case Type::Object: {
            if (obj_.empty()) { out += "{}"; break; }
            out += '{';
            bool first = true;
            for (const auto& [k, v] : obj_) {
                if (!first) out += ',';
                first = false;
                newline(depth + 1);
                out += '"';
                out += jsonEscape(k);
                out += indent < 0 ? "\":" : "\": ";
                v.dumpTo(out, indent, depth + 1);
            }
            newline(depth);
            out += '}';
            break;
        }
    }
}

std::string Json::dump(int indent) const {
    std::string out;
    dumpTo(out, indent, 0);
    return out;
}

Json Json::parse(const std::string& text, std::string* err) {
    Parser p(text);
    Json out;
    if (!p.parse(out)) {
        if (err) *err = p.err;
        return Json();
    }
    if (err) err->clear();
    return out;
}

}  // namespace jf
