// Small helpers for pulling fields out of job-board HTML. Deliberately
// tolerant: boards change markup constantly, so every helper returns "" rather
// than failing when it cannot find what it wants.
#pragma once

#include <string>
#include <vector>

#include "json.hpp"

namespace jf {

std::string decodeEntities(const std::string& s);
std::string stripTags(const std::string& html);

// Text content of the first element carrying `className`, tags stripped.
std::string textOfClass(const std::string& html, const std::string& className);
// Value of `attr` on the first tag that appears at/after `fromPos`.
std::string attrValue(const std::string& html, const std::string& attr, size_t fromPos = 0);
// Value of `attr` on the first element carrying `className`.
std::string attrOfClass(const std::string& html, const std::string& className, const std::string& attr);

// Every <script type="application/ld+json"> payload, parsed.
std::vector<Json> extractJsonLd(const std::string& html);
// JSON object literal starting at the first '{' at/after `marker`.
std::string extractJsonAfter(const std::string& html, const std::string& marker);

// Splits a document into chunks that each begin at an occurrence of `delimiter`.
std::vector<std::string> chunksAt(const std::string& html, const std::string& delimiter);

}  // namespace jf
