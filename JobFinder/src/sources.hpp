// Pluggable job sources. Each source knows how to turn one saved-search URL
// into a list of Jobs. Sources report *why* they came back empty so the server
// can tell "no new jobs" apart from "the board blocked us".
#pragma once

#include <memory>
#include <string>
#include <vector>

#include "http_client.hpp"
#include "job.hpp"

namespace jf {

struct SourceOptions {
    // Cookie header value for boards that need a signed-in session
    // (Handshake always; LinkedIn for anything beyond the guest endpoint).
    std::string cookie;
    int maxPages = 2;
};

struct SourceResult {
    std::string source;
    std::string url;
    std::vector<Job> jobs;
    bool blocked = false;      // the board refused or served a login/bot wall
    bool error = false;        // transport failure or a non-2xx status other than a refusal
    bool partial = false;      // an early page worked but a later one failed
    long httpStatus = 0;       // status of the last request made
    std::string message;

    // True only when every page came back and yielded postings, i.e. the result
    // is trustworthy enough to retire postings that are no longer listed.
    bool complete() const { return !blocked && !error && !partial && !jobs.empty(); }

    Json toJson() const;
};

class JobSource {
public:
    virtual ~JobSource() = default;
    virtual std::string name() const = 0;
    virtual bool handles(const std::string& url) const = 0;
    virtual SourceResult fetch(const std::string& searchUrl, HttpClient& http,
                               const SourceOptions& opts) const = 0;
};

// Registry of every built-in source, in match order. The generic JSON-LD source
// is last and matches anything.
std::vector<std::unique_ptr<JobSource>> builtinSources();

// Picks the first source that handles `url`; never null (generic source is the
// fallback).
const JobSource* sourceFor(const std::vector<std::unique_ptr<JobSource>>& sources, const std::string& url);

// Parses a schema.org JobPosting object into a Job. Returns false if the object
// is not a JobPosting or has no title.
bool jobFromJsonLd(const Json& node, const std::string& pageUrl, const std::string& sourceName, Job& out);

// Reads non-empty, non-comment lines from a links file.
std::vector<std::string> readLinksFile(const std::string& path);

}  // namespace jf
