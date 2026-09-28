#include "sources.hpp"

#include <sstream>

#include "html.hpp"
#include "util.hpp"

namespace jf {

Json SourceResult::toJson() const {
    Json j = Json::object();
    j.set("source", source);
    j.set("url", url);
    j.set("found", static_cast<long long>(jobs.size()));
    j.set("blocked", blocked);
    j.set("error", error);
    j.set("partial", partial);
    j.set("http_status", static_cast<long long>(httpStatus));
    j.set("message", message);
    return j;
}

namespace {

// A page that sends us to a login/challenge screen is "blocked" even at HTTP 200.
bool looksLikeWall(const std::string& body, const std::string& finalUrl) {
    const std::string low = toLower(body.substr(0, 40000));
    const std::string url = toLower(finalUrl);
    if (contains(url, "/login") || contains(url, "/authwall") || contains(url, "/checkpoint") ||
        contains(url, "signin") || contains(url, "captcha")) {
        return true;
    }
    return contains(low, "verify you are a human") || contains(low, "unusual traffic") ||
           contains(low, "cf-challenge") || contains(low, "please enable javascript and cookies") ||
           contains(low, "just a moment...") || contains(low, "sign in to continue") ||
           contains(low, "additional verification required");
}

// True when a response cannot be trusted as a list of results.
bool unusable(const FetchResult& res) { return !res.ok() || looksLikeWall(res.body, res.finalUrl); }

// Classifies an unusable response: a refusal or login/bot wall is "blocked"
// (the hint says what to do); a transport failure or other HTTP status is an error.
SourceResult failedResult(const std::string& name, const std::string& url, const FetchResult& res,
                          const std::string& hint) {
    SourceResult out;
    out.source = name;
    out.url = url;
    out.httpStatus = res.status;
    if (!res.error.empty()) {
        out.error = true;
        out.message = "fetch failed: " + res.error;
    } else if (res.refused() || res.ok()) {  // ok() here means a wall served with HTTP 200
        out.blocked = true;
        out.message = "blocked by " + name + " (HTTP " + std::to_string(res.status) + "). " + hint;
    } else {
        out.error = true;
        out.message = name + " answered HTTP " + std::to_string(res.status) + "; treating the search as failed.";
    }
    return out;
}

// Maps each comma-separated filter code through `lookup` and returns the value
// only when every selected code agrees; a mixed selection says nothing per card.
template <typename Lookup>
std::string singleValueFilter(const std::string& codes, Lookup lookup) {
    std::string value;
    for (const std::string& raw : split(codes, ',')) {
        const std::string code = trim(raw);
        if (code.empty()) continue;
        const std::string mapped = lookup(code);
        if (mapped.empty() || (!value.empty() && mapped != value)) return "";
        value = mapped;
    }
    return value;
}

std::string firstNonEmpty(std::initializer_list<std::string> values) {
    for (const std::string& v : values) {
        if (!trim(v).empty()) return trim(v);
    }
    return "";
}

// ---------------------------------------------------------------- LinkedIn

// LinkedIn's guest job-search endpoint returns plain HTML job cards without a
// session. It is rate limited, so a refused response is normal and reported as
// such rather than treated as "no results".
class LinkedInSource : public JobSource {
public:
    std::string name() const override { return "linkedin"; }

    bool handles(const std::string& url) const override { return contains(urlHost(url), "linkedin.com"); }

    SourceResult fetch(const std::string& searchUrl, HttpClient& http,
                       const SourceOptions& opts) const override {
        SourceResult out;
        out.source = name();
        out.url = searchUrl;

        // Carry the user's filters over to the guest endpoint.
        static const char* kPassThrough[] = {"keywords", "location", "geoId", "f_E",   "f_WT",
                                             "f_TPR",    "f_JT",      "f_SB2", "sortBy", "distance"};
        std::string query;
        for (const char* key : kPassThrough) {
            const std::string v = urlParam(searchUrl, key);
            if (v.empty()) continue;
            if (!query.empty()) query += "&";
            query += std::string(key) + "=" + urlEncode(v);
        }
        if (urlParam(searchUrl, "keywords").empty()) {
            // A saved search with only filter chips still needs a term.
            query = (query.empty() ? "" : query + "&") + "keywords=" + urlEncode("software engineer intern");
        }

        const std::string employmentType = employmentTypeFromFilter(urlParam(searchUrl, "f_JT"));
        const std::string remote = remoteFromFilter(urlParam(searchUrl, "f_WT"));

        // The guest endpoint pages by result offset and returns 10 cards per
        // call, so advance by what actually arrived rather than a fixed stride.
        int start = 0;
        for (int page = 0; page < std::max(1, opts.maxPages); page++) {
            const std::string url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?" +
                                    query + "&start=" + std::to_string(start);
            FetchResult res = http.get(url, {{"Referer", "https://www.linkedin.com/jobs/"}}, opts.cookie);
            out.httpStatus = res.status;
            if (unusable(res)) {
                if (out.jobs.empty()) {
                    return failedResult(name(), searchUrl, res,
                                        "LinkedIn rate-limits the guest endpoint; retry later, or use the "
                                        "bookmarklet / POST /api/import to push listings from your browser.");
                }
                out.partial = true;
                out.message = "partial: page " + std::to_string(page + 1) + " failed (" +
                              (res.error.empty() ? "HTTP " + std::to_string(res.status) : res.error) + ")";
                break;
            }

            const std::vector<std::string> cards = chunksAt(res.body, "data-entity-urn=\"urn:li:jobPosting:");
            if (cards.empty()) break;  // past the last page
            start += static_cast<int>(cards.size());
            for (const std::string& card : cards) {
                Job job;
                job.source = name();

                const size_t idStart = std::string("data-entity-urn=\"urn:li:jobPosting:").size();
                const size_t idEnd = card.find('"', idStart);
                if (idEnd != std::string::npos) job.externalId = card.substr(idStart, idEnd - idStart);

                job.title = firstNonEmpty({textOfClass(card, "base-search-card__title"),
                                           textOfClass(card, "sr-only")});
                job.company = textOfClass(card, "base-search-card__subtitle");
                job.location = textOfClass(card, "job-search-card__location");
                job.url = attrOfClass(card, "base-card__full-link", "href");
                if (job.url.empty()) job.url = attrValue(card, "href");
                job.url = job.url.substr(0, job.url.find('?'));
                job.postedAt = attrOfClass(card, "job-search-card__listdate", "datetime");
                if (job.postedAt.empty()) job.postedAt = textOfClass(card, "job-search-card__listdate");
                job.salary = textOfClass(card, "job-search-card__salary-info");
                job.employmentType = employmentType;
                job.remote = remote;

                if (job.title.empty() || job.externalId.empty()) continue;
                out.jobs.push_back(std::move(job));
            }
        }

        if (out.jobs.empty() && out.message.empty()) {
            out.message = "LinkedIn returned no parseable job cards (markup may have changed).";
        } else if (out.message.empty()) {
            out.message = "ok";
        }
        return out;
    }

private:
    // LinkedIn encodes workplace type as f_WT=1 (on-site), 2 (remote), 3 (hybrid),
    // comma-separated when several are selected.
    static std::string remoteFromFilter(const std::string& f) {
        return singleValueFilter(f, [](const std::string& c) -> std::string {
            if (c == "1") return "onsite";
            if (c == "2") return "remote";
            if (c == "3") return "hybrid";
            return "";
        });
    }
    // f_JT=I internship, F full-time, P part-time, C contract, T temporary, V volunteer.
    static std::string employmentTypeFromFilter(const std::string& f) {
        return singleValueFilter(f, [](const std::string& c) -> std::string {
            if (c == "I") return "internship";
            if (c == "F") return "full-time";
            if (c == "P") return "part-time";
            if (c == "C") return "contract";
            if (c == "T") return "temporary";
            if (c == "V") return "volunteer";
            return "";
        });
    }
};

// ---------------------------------------------------------------- Indeed

// Indeed serves job cards inside a JSON blob on the search page, but fronts
// everything with a bot challenge. Without a session cookie this usually
// reports blocked; with one it parses the embedded mosaic payload.
class IndeedSource : public JobSource {
public:
    std::string name() const override { return "indeed"; }

    bool handles(const std::string& url) const override { return contains(urlHost(url), "indeed.com"); }

    SourceResult fetch(const std::string& searchUrl, HttpClient& http,
                       const SourceOptions& opts) const override {
        SourceResult out;
        out.source = name();
        out.url = searchUrl;

        FetchResult res = http.get(searchUrl, {{"Referer", "https://www.indeed.com/"}}, opts.cookie);
        if (unusable(res)) {
            return failedResult(name(), searchUrl, res,
                                "Indeed fronts search with a bot challenge. Supply a session cookie via "
                                "--cookie indeed=..., or push listings with the bookmarklet.");
        }
        out.httpStatus = res.status;

        const std::string blob = extractJsonAfter(res.body, "\"mosaic-provider-jobcards\"");
        if (!blob.empty()) {
            Json parsed = Json::parse(blob);
            collectMosaic(parsed, out);
        }
        if (out.jobs.empty()) {
            // Fall back to schema.org data if the page carries any.
            for (const Json& node : extractJsonLd(res.body)) {
                Job job;
                if (jobFromJsonLd(node, searchUrl, name(), job)) out.jobs.push_back(std::move(job));
            }
        }

        out.message = out.jobs.empty() ? "Indeed returned no parseable job cards." : "ok";
        return out;
    }

private:
    void collectMosaic(const Json& node, SourceResult& out) const {
        if (node.isArray()) {
            for (const Json& child : node.items()) collectMosaic(child, out);
            return;
        }
        if (!node.isObject()) return;

        if (node.has("jobkey") && node.has("title")) {
            Job job;
            job.source = name();
            job.externalId = node["jobkey"].asString();
            job.title = node["title"].asString();
            job.company = firstNonEmpty({node["company"].asString(), node["companyName"].asString()});
            job.location = firstNonEmpty({node["formattedLocation"].asString(),
                                          node["jobLocationCity"].asString()});
            job.url = "https://www.indeed.com/viewjob?jk=" + job.externalId;
            job.salary = node["salarySnippet"]["text"].asString();
            job.postedAt = firstNonEmpty({node["formattedRelativeTime"].asString()});
            job.remote = node["remoteLocation"].asBool(false) ? "remote" : "";
            if (!job.title.empty()) out.jobs.push_back(std::move(job));
        }
        for (const auto& [key, child] : node.fields()) {
            (void)key;
            collectMosaic(child, out);
        }
    }
};

// ---------------------------------------------------------------- Handshake

// Handshake is student-authenticated end to end. With a session cookie its
// JSON search API works; without one we say so plainly.
class HandshakeSource : public JobSource {
public:
    std::string name() const override { return "handshake"; }

    bool handles(const std::string& url) const override { return contains(urlHost(url), "joinhandshake.com"); }

    SourceResult fetch(const std::string& searchUrl, HttpClient& http,
                       const SourceOptions& opts) const override {
        SourceResult out;
        out.source = name();
        out.url = searchUrl;

        if (opts.cookie.empty()) {
            out.blocked = true;
            out.message =
                "Handshake requires a signed-in session. Pass --cookie handshake=\"<cookie header>\", or "
                "push listings from the browser with the bookmarklet / POST /api/import.";
            return out;
        }

        // Re-point the human URL at the JSON search API, keeping the filters.
        const size_t q = searchUrl.find('?');
        const std::string query = q == std::string::npos ? "" : searchUrl.substr(q);
        const std::string apiUrl = "https://app.joinhandshake.com/stu/postings" + query;

        FetchResult res = http.get(apiUrl,
                                   {{"Accept", "application/json"},
                                    {"X-Requested-With", "XMLHttpRequest"},
                                    {"Referer", searchUrl}},
                                   opts.cookie);
        if (unusable(res)) {
            return failedResult(name(), searchUrl, res, "The Handshake session cookie looks expired.");
        }
        out.httpStatus = res.status;

        std::string parseErr;
        Json parsed = Json::parse(res.body, &parseErr);
        if (!parseErr.empty() || !parsed.isObject()) {
            out.error = true;
            out.message = "Handshake did not return JSON (" + (parseErr.empty() ? "unexpected shape" : parseErr) +
                          "); the API or session may have changed.";
            return out;
        }
        const Json& list = parsed.has("jobs") ? parsed["jobs"] : parsed["postings"];
        for (const Json& node : list.items()) {
            Job job;
            job.source = name();
            job.externalId = node.has("id") ? node["id"].asString() : node["job_id"].asString();
            job.title = firstNonEmpty({node["title"].asString(), node["job_title"].asString()});
            job.company = firstNonEmpty({node["employer"]["name"].asString(), node["employer_name"].asString()});
            job.location = firstNonEmpty({node["location"]["name"].asString(), node["location_name"].asString()});
            job.url = job.externalId.empty() ? searchUrl
                                             : "https://app.joinhandshake.com/job-search/" + job.externalId;
            job.employmentType = node["employment_type_name"].asString();
            job.postedAt = node["created_at"].asString();
            job.salary = node["salary"].asString();
            if (!job.title.empty()) out.jobs.push_back(std::move(job));
        }

        out.message = out.jobs.empty() ? "Handshake returned no postings for this search." : "ok";
        return out;
    }
};

// ---------------------------------------------------------------- Generic

// Works on any career page that publishes schema.org JobPosting data, which
// covers Greenhouse, Lever, Ashby, Workday and most company boards.
class JsonLdSource : public JobSource {
public:
    std::string name() const override { return "web"; }

    bool handles(const std::string&) const override { return true; }

    SourceResult fetch(const std::string& pageUrl, HttpClient& http,
                       const SourceOptions& opts) const override {
        SourceResult out;
        out.source = urlHost(pageUrl).empty() ? name() : urlHost(pageUrl);
        out.url = pageUrl;

        FetchResult res = http.get(pageUrl, {}, opts.cookie);
        if (unusable(res)) {
            return failedResult(out.source, pageUrl, res, "The page refused an automated request.");
        }
        out.httpStatus = res.status;

        for (const Json& node : extractJsonLd(res.body)) {
            collect(node, pageUrl, out);
        }
        out.message = out.jobs.empty()
                          ? "No schema.org JobPosting data on this page; add a source adapter or import "
                            "listings manually."
                          : "ok";
        return out;
    }

private:
    void collect(const Json& node, const std::string& pageUrl, SourceResult& out) const {
        if (node.isArray()) {
            for (const Json& child : node.items()) collect(child, pageUrl, out);
            return;
        }
        if (!node.isObject()) return;

        Job job;
        if (jobFromJsonLd(node, pageUrl, out.source, job)) {
            out.jobs.push_back(std::move(job));
            return;
        }
        // Walk containers like @graph / itemListElement.
        for (const auto& [key, child] : node.fields()) {
            if (child.isArray() || child.isObject()) collect(child, pageUrl, out);
            (void)key;
        }
    }
};

}  // namespace

bool jobFromJsonLd(const Json& node, const std::string& pageUrl, const std::string& sourceName, Job& out) {
    if (!node.isObject()) return false;
    const std::string type = toLower(node["@type"].asString());
    if (!contains(type, "jobposting")) return false;

    out.source = sourceName;
    out.title = stripTags(node["title"].asString());
    if (out.title.empty()) return false;

    out.company = stripTags(node["hiringOrganization"]["name"].asString());
    out.description = utf8Truncate(stripTags(node["description"].asString()), 4000);
    out.postedAt = node["datePosted"].asString();
    out.employmentType = toLower(node["employmentType"].isArray() && !node["employmentType"].items().empty()
                                     ? node["employmentType"].items()[0].asString()
                                     : node["employmentType"].asString());
    if (contains(out.employmentType, "intern")) out.employmentType = "internship";
    else if (contains(out.employmentType, "full")) out.employmentType = "full-time";
    else if (contains(out.employmentType, "part")) out.employmentType = "part-time";
    else if (contains(out.employmentType, "contract")) out.employmentType = "contract";

    const Json& loc = node["jobLocation"].isArray() && !node["jobLocation"].items().empty()
                          ? node["jobLocation"].items()[0]
                          : node["jobLocation"];
    const Json& addr = loc["address"];
    std::string city = addr["addressLocality"].asString();
    std::string region = addr["addressRegion"].asString();
    out.location = city.empty() ? region : (region.empty() ? city : city + ", " + region);
    if (toLower(node["jobLocationType"].asString()) == "telecommute") out.remote = "remote";

    const Json& salary = node["baseSalary"]["value"];
    if (!salary.isNull()) {
        const std::string min = salary["minValue"].asString();
        const std::string max = salary["maxValue"].asString();
        const std::string unit = salary["unitText"].asString();
        if (!min.empty()) out.salary = min + (max.empty() || max == min ? "" : "-" + max) +
                                       (unit.empty() ? "" : " " + toLower(unit));
    }

    out.url = node["url"].asString();
    if (out.url.empty()) out.url = pageUrl;
    out.externalId = node["identifier"]["value"].asString();
    if (out.externalId.empty()) out.externalId = node["identifier"].asString();
    return true;
}

std::vector<std::unique_ptr<JobSource>> builtinSources() {
    std::vector<std::unique_ptr<JobSource>> sources;
    sources.push_back(std::make_unique<LinkedInSource>());
    sources.push_back(std::make_unique<HandshakeSource>());
    sources.push_back(std::make_unique<IndeedSource>());
    sources.push_back(std::make_unique<JsonLdSource>());  // must stay last: matches everything
    return sources;
}

const JobSource* sourceFor(const std::vector<std::unique_ptr<JobSource>>& sources, const std::string& url) {
    for (const auto& s : sources) {
        if (s->handles(url)) return s.get();
    }
    return sources.empty() ? nullptr : sources.back().get();
}

std::vector<std::string> readLinksFile(const std::string& path) {
    std::vector<std::string> links;
    bool ok = false;
    const std::string content = readFile(path, &ok);
    if (!ok) return links;

    std::istringstream in(content);
    std::string line;
    while (std::getline(in, line)) {
        line = trim(line);
        if (line.empty() || line[0] == '#') continue;
        if (!startsWith(line, "http://") && !startsWith(line, "https://")) continue;
        links.push_back(line);
    }
    return links;
}

}  // namespace jf
