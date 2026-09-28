// Minimal JSON value / parser / serializer. No external dependencies.
#pragma once

#include <initializer_list>
#include <map>
#include <string>
#include <vector>

namespace jf {

class Json {
public:
    enum class Type { Null, Bool, Number, String, Array, Object };

    Json() = default;
    Json(std::nullptr_t) {}
    Json(bool b) : type_(Type::Bool), bool_(b) {}
    Json(int n) : type_(Type::Number), num_(n) {}
    Json(long long n) : type_(Type::Number), num_(static_cast<double>(n)) {}
    Json(double n) : type_(Type::Number), num_(n) {}
    Json(const char* s) : type_(Type::String), str_(s ? s : "") {}
    Json(std::string s) : type_(Type::String), str_(std::move(s)) {}

    static Json array(std::vector<Json> v = {});
    static Json object(std::map<std::string, Json> m = {});

    Type type() const { return type_; }
    bool isNull() const { return type_ == Type::Null; }
    bool isObject() const { return type_ == Type::Object; }
    bool isArray() const { return type_ == Type::Array; }
    bool isString() const { return type_ == Type::String; }
    bool isNumber() const { return type_ == Type::Number; }
    bool isBool() const { return type_ == Type::Bool; }

    // Accessors with defaults; never throw.
    std::string asString(const std::string& def = "") const;
    double asNumber(double def = 0) const;
    long long asInt(long long def = 0) const;
    bool asBool(bool def = false) const;

    const std::vector<Json>& items() const { return arr_; }
    const std::map<std::string, Json>& fields() const { return obj_; }

    bool has(const std::string& key) const;
    const Json& operator[](const std::string& key) const;  // returns null Json if absent
    Json& operator[](const std::string& key);              // creates if absent (object)

    void push(Json v);
    void set(const std::string& key, Json v);

    std::string dump(int indent = -1) const;

    // Returns a Null Json on parse failure; `err` receives a message when non-null.
    static Json parse(const std::string& text, std::string* err = nullptr);

private:
    void dumpTo(std::string& out, int indent, int depth) const;

    Type type_ = Type::Null;
    bool bool_ = false;
    double num_ = 0;
    std::string str_;
    std::vector<Json> arr_;
    std::map<std::string, Json> obj_;
};

std::string jsonEscape(const std::string& s);

}  // namespace jf
