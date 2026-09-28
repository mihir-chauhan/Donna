#include "app.hpp"

#include <unistd.h>

#include <filesystem>
#include <iostream>
#include <map>
#include <sstream>

#include "util.hpp"

namespace fs = std::filesystem;

namespace jf {

namespace {

std::optional<bool> boolParam(const HttpRequest& req, const std::string& key) {
    if (!req.hasParam(key)) return std::nullopt;
    const std::string v = toLower(req.param(key));
    if (v == "any" || v == "all") return std::nullopt;
    return v == "1" || v == "true" || v == "yes";
}

std::string csvCell(const std::string& v) {
    if (v.find_first_of(",\"\n\r") == std::string::npos) return v;
    std::string out = "\"";
    for (char c : v) {
        if (c == '"') out += "\"\"";
        else out += c;
    }
    return out + "\"";
}

}  // namespace

std::string findWebDir(const std::string& argv0) {
    std::vector<fs::path> candidates;
    std::error_code ec;

    const fs::path exe = fs::weakly_canonical(fs::path(argv0), ec);
    if (!ec && exe.has_parent_path()) {
        candidates.push_back(exe.parent_path() / "web");
        candidates.push_back(exe.parent_path().parent_path() / "web");
    }
    candidates.push_back(fs::current_path(ec) / "web");

    for (const fs::path& p : candidates) {
        if (fs::exists(p / "index.html", ec)) return p.string();
    }
    return "";
}

App::App(Config config) : config_(std::move(config)) { sources_ = builtinSources(); }

bool App::init(std::string* err) {
    if (!db_.open(config_.dbPath, err)) return false;
    http_.setTimeoutSeconds(25);
    return true;
}

Json App::refresh() {
    std::lock_guard<std::mutex> lock(refreshMu_);

    Json report = Json::object();
    Json perSource = Json::array();
    const std::string startedAt = nowIso8601();

    const std::vector<std::string> links = readLinksFile(config_.linksPath);
    int inserted = 0, updated = 0, blocked = 0;

    if (links.empty()) {
        report.set("started_at", startedAt);
        report.set("error", "no usable links in " + config_.linksPath);
        report.set("sources", perSource);
        recordReport(report, "");
        return report;
    }

    // Retire vanished postings only for sources whose every link came back
    // complete; a rate-limited or broken fetch must not look like "all gone".
    const int64_t startedUnix = nowUnix();
    std::map<std::string, bool> sourceComplete;
    int failed = 0;

    for (const std::string& link : links) {
        const JobSource* source = sourceFor(sources_, link);
        if (!source) continue;

        SourceOptions opts;
        opts.maxPages = config_.maxPages;
        auto cookieIt = config_.cookies.find(source->name());
        if (cookieIt != config_.cookies.end()) opts.cookie = cookieIt->second;

        SourceResult result = source->fetch(link, http_, opts);
        for (Job& job : result.jobs) {
            if (job.source.empty()) job.source = source->name();
            job.normalize();
        }

        UpsertResult up = db_.upsert(result.jobs);
        inserted += up.inserted;
        updated += up.updated;
        if (result.blocked) blocked++;
        if (result.error) failed++;
        auto it = sourceComplete.try_emplace(toLower(result.source), true).first;
        it->second = it->second && result.complete();

        Json entry = result.toJson();
        entry.set("inserted", static_cast<long long>(up.inserted));
        entry.set("updated", static_cast<long long>(up.updated));
        perSource.push(entry);

        std::cout << "[refresh] " << result.source << ": " << result.jobs.size() << " found, +"
                  << up.inserted << " new, " << up.updated << " updated"
                  << (result.blocked || result.error || result.partial ? "  (" + result.message + ")" : "")
                  << std::endl;
    }

    const std::string cutoff = isoFromUnix(startedUnix - static_cast<int64_t>(config_.staleDays) * 86400);
    Json deactivated = Json::object();
    for (const auto& [source, complete] : sourceComplete) {
        if (!complete) continue;
        const int n = db_.deactivateStale(source, cutoff);
        deactivated.set(source, static_cast<long long>(n));
        if (n > 0) std::cout << "[refresh] " << source << ": " << n << " vanished postings marked inactive\n";
    }

    const std::string finishedAt = nowIso8601();
    report.set("started_at", startedAt);
    report.set("finished_at", finishedAt);
    report.set("links", static_cast<long long>(links.size()));
    report.set("inserted", static_cast<long long>(inserted));
    report.set("updated", static_cast<long long>(updated));
    report.set("blocked_sources", static_cast<long long>(blocked));
    report.set("failed_sources", static_cast<long long>(failed));
    report.set("deactivated", deactivated);
    report.set("sources", perSource);
    recordReport(report, finishedAt);
    return report;
}

void App::recordReport(const Json& report, const std::string& finishedAt) {
    std::lock_guard<std::mutex> lock(reportMu_);
    lastRefreshReport_ = report;
    if (!finishedAt.empty()) lastRefreshAt_ = finishedAt;
}

AccessPolicy App::accessPolicy() const {
    AccessPolicy p;
    const std::string port = ":" + std::to_string(config_.port);
    for (const std::string& name : {std::string("127.0.0.1"), std::string("localhost"), std::string("[::1]")}) {
        p.hosts.push_back(name + port);
        if (config_.port == 80) p.hosts.push_back(name);
    }
    if (config_.host != "0.0.0.0" && !config_.host.empty()) p.hosts.push_back(toLower(config_.host) + port);
    for (const std::string& h : config_.extraHosts) p.hosts.push_back(toLower(h));

    // The bookmarklet runs on these boards and may only push listings in.
    p.trustedDomains = {"linkedin.com", "joinhandshake.com", "indeed.com"};
    p.crossOriginRoutes = {{"POST", "/api/import"}};
    return p;
}

JobFilter App::filterFromRequest(const HttpRequest& req) const {
    JobFilter f;
    f.q = req.param("q");
    f.company = req.param("company");
    f.location = req.param("location");
    f.source = req.param("source");
    f.remote = req.param("remote");
    f.employmentType = req.param("employment_type", req.param("type"));
    f.applied = boolParam(req, "applied");
    f.active = boolParam(req, "active");
    f.postedAfter = req.param("posted_after");
    f.seenAfter = req.param("seen_after");
    f.sort = req.param("sort", "first_seen");
    f.descending = toLower(req.param("order", "desc")) != "asc";

    const std::string statusParam = req.param("status");
    if (!statusParam.empty()) {
        for (const std::string& s : split(statusParam, ',')) {
            const std::string t = trim(s);
            if (!t.empty()) f.statuses.push_back(t);
        }
    }

    try { f.limit = std::stoi(req.param("limit", "100")); } catch (...) { f.limit = 100; }
    try { f.offset = std::stoi(req.param("offset", "0")); } catch (...) { f.offset = 0; }
    f.limit = std::max(1, std::min(f.limit, 1000));
    return f;
}

HttpResponse App::serveStatic(const std::string& relativePath, const std::string& contentType) {
    if (config_.webDir.empty()) {
        return HttpResponse::text(404, "web assets not found; run from the project directory");
    }
    bool ok = false;
    const std::string body = readFile((fs::path(config_.webDir) / relativePath).string(), &ok);
    if (!ok) return HttpResponse::text(404, "not found: " + relativePath);

    HttpResponse res;
    res.contentType = contentType;
    res.body = body;
    return res;
}

void App::registerRoutes(HttpServer& server) {
    server.setAccessPolicy(accessPolicy());

    // ---- static assets -----------------------------------------------------
    server.route("GET", "/", [this](const HttpRequest&) {
        return serveStatic("index.html", "text/html; charset=utf-8");
    });
    server.route("GET", "/app.js", [this](const HttpRequest&) {
        return serveStatic("app.js", "application/javascript; charset=utf-8");
    });
    server.route("GET", "/styles.css", [this](const HttpRequest&) {
        return serveStatic("styles.css", "text/css; charset=utf-8");
    });
    server.route("GET", "/bookmarklet.js", [this](const HttpRequest&) {
        return serveStatic("bookmarklet.js", "application/javascript; charset=utf-8");
    });

    // ---- read --------------------------------------------------------------
    server.route("GET", "/api/health", [this](const HttpRequest&) {
        Json j = Json::object();
        j.set("status", "ok");
        j.set("db", config_.dbPath);
        j.set("links_file", config_.linksPath);
        std::lock_guard<std::mutex> lock(reportMu_);
        j.set("last_refresh", lastRefreshAt_);
        return HttpResponse::json(200, j.dump());
    });

    server.route("GET", "/api/jobs", [this](const HttpRequest& req) {
        JobFilter f = filterFromRequest(req);
        int total = 0;
        const std::vector<Job> jobs = db_.query(f, &total);

        Json arr = Json::array();
        for (const Job& job : jobs) arr.push(job.toJson());

        Json out = Json::object();
        out.set("total", static_cast<long long>(total));
        out.set("count", static_cast<long long>(jobs.size()));
        out.set("limit", static_cast<long long>(f.limit));
        out.set("offset", static_cast<long long>(f.offset));
        out.set("jobs", arr);
        return HttpResponse::json(200, out.dump());
    });

    server.route("GET", "/api/jobs/:id", [this](const HttpRequest& req) {
        auto job = db_.get(req.pathParams.at(0));
        if (!job) return HttpResponse::error(404, "job not found");
        return HttpResponse::json(200, job->toJson().dump());
    });

    server.route("GET", "/api/stats", [this](const HttpRequest&) {
        return HttpResponse::json(200, db_.stats().dump());
    });

    server.route("GET", "/api/facets", [this](const HttpRequest&) {
        return HttpResponse::json(200, db_.facets().dump());
    });

    server.route("GET", "/api/sources", [this](const HttpRequest&) {
        Json arr = Json::array();
        for (const std::string& link : readLinksFile(config_.linksPath)) {
            const JobSource* s = sourceFor(sources_, link);
            Json entry = Json::object();
            entry.set("url", link);
            entry.set("source", s ? s->name() : "unknown");
            entry.set("has_cookie", s && config_.cookies.count(s->name()) > 0);
            arr.push(entry);
        }
        Json out = Json::object();
        out.set("links_file", config_.linksPath);
        out.set("sources", arr);
        std::lock_guard<std::mutex> lock(reportMu_);
        out.set("last_refresh", lastRefreshAt_);
        out.set("last_report", lastRefreshReport_);
        return HttpResponse::json(200, out.dump());
    });

    server.route("GET", "/api/export.csv", [this](const HttpRequest& req) {
        JobFilter f = filterFromRequest(req);
        f.limit = 10000;
        std::ostringstream out;
        out << "id,source,title,company,location,url,remote,employment_type,salary,posted_at,status,"
               "applied,applied_at,notes,first_seen,active\n";
        for (const Job& j : db_.query(f)) {
            out << csvCell(j.id) << ',' << csvCell(j.source) << ',' << csvCell(j.title) << ','
                << csvCell(j.company) << ',' << csvCell(j.location) << ',' << csvCell(j.url) << ','
                << csvCell(j.remote) << ',' << csvCell(j.employmentType) << ',' << csvCell(j.salary) << ','
                << csvCell(j.postedAt) << ',' << csvCell(j.status) << ',' << (j.applied ? "yes" : "no") << ','
                << csvCell(j.appliedAt) << ',' << csvCell(j.notes) << ',' << csvCell(j.firstSeen) << ','
                << (j.active ? "yes" : "no") << '\n';
        }
        HttpResponse res;
        res.contentType = "text/csv; charset=utf-8";
        res.headers["Content-Disposition"] = "attachment; filename=\"jobs.csv\"";
        res.body = out.str();
        return res;
    });

    // ---- write -------------------------------------------------------------
    server.route("POST", "/api/refresh", [this](const HttpRequest&) {
        return HttpResponse::json(200, refresh().dump());
    });

    server.route("POST", "/api/jobs", [this](const HttpRequest& req) {
        std::string err;
        Json body = Json::parse(req.body, &err);
        if (!err.empty() || !body.isObject()) return HttpResponse::error(400, "invalid JSON body: " + err);

        Job job = Job::fromJson(body);
        if (job.title.empty()) return HttpResponse::error(400, "title is required");
        if (job.source.empty()) job.source = "manual";
        job.normalize();

        UpsertResult up = db_.upsert({job});
        Json out = Json::object();
        out.set("id", job.id);
        out.set("inserted", static_cast<long long>(up.inserted));
        out.set("updated", static_cast<long long>(up.updated));
        auto stored = db_.get(job.id);
        if (stored) out.set("job", stored->toJson());
        return HttpResponse::json(up.inserted ? 201 : 200, out.dump());
    });

    // Bulk ingest: accepts an array of jobs, or {"source": "...", "jobs": [...]}.
    server.route("POST", "/api/import", [this](const HttpRequest& req) {
        std::string err;
        Json body = Json::parse(req.body, &err);
        if (!err.empty()) return HttpResponse::error(400, "invalid JSON body: " + err);

        const Json& list = body.isArray() ? body : body["jobs"];
        if (!list.isArray()) return HttpResponse::error(400, "expected an array of jobs, or {\"jobs\": [...]}");

        const std::string defaultSource = body.isObject() ? body["source"].asString() : "";
        std::vector<Job> jobs;
        int skipped = 0;
        for (const Json& node : list.items()) {
            Job job = Job::fromJson(node);
            if (job.title.empty()) { skipped++; continue; }
            if (job.source.empty()) job.source = defaultSource.empty() ? "import" : defaultSource;
            job.normalize();
            jobs.push_back(std::move(job));
        }

        UpsertResult up = db_.upsert(jobs);
        Json out = Json::object();
        out.set("received", static_cast<long long>(list.items().size()));
        out.set("skipped_without_title", static_cast<long long>(skipped));
        out.set("inserted", static_cast<long long>(up.inserted));
        out.set("updated", static_cast<long long>(up.updated));
        return HttpResponse::json(200, out.dump());
    });

    server.route("PATCH", "/api/jobs/:id", [this](const HttpRequest& req) {
        std::string err;
        Json body = Json::parse(req.body, &err);
        if (!err.empty() || !body.isObject()) return HttpResponse::error(400, "invalid JSON body: " + err);

        JobPatch p;
        if (body.has("applied")) p.applied = body["applied"].asBool();
        if (body.has("status")) p.status = body["status"].asString();
        if (body.has("notes")) p.notes = body["notes"].asString();
        if (body.has("tags")) p.tags = body["tags"].asString();
        if (body.has("active")) p.active = body["active"].asBool();
        if (body.has("applied_at")) p.appliedAt = body["applied_at"].asString();

        const std::string id = req.pathParams.at(0);
        if (!db_.patch(id, p, &err)) {
            return HttpResponse::error(contains(err, "not found") ? 404 : 400, err);
        }
        auto job = db_.get(id);
        return HttpResponse::json(200, job ? job->toJson().dump() : "{}");
    });

    // Convenience: flip the applied flag without composing a PATCH body.
    server.route("POST", "/api/jobs/:id/apply", [this](const HttpRequest& req) {
        const std::string id = req.pathParams.at(0);
        JobPatch p;
        const std::string want = toLower(req.param("applied", "toggle"));
        if (want == "toggle") p.toggleApplied = true;
        else p.applied = (want == "1" || want == "true" || want == "yes");

        std::string err;
        if (!db_.patch(id, p, &err)) return HttpResponse::error(contains(err, "not found") ? 404 : 400, err);
        auto updated = db_.get(id);
        return HttpResponse::json(200, updated ? updated->toJson().dump() : "{}");
    });

    server.route("DELETE", "/api/jobs/:id", [this](const HttpRequest& req) {
        if (!db_.remove(req.pathParams.at(0))) return HttpResponse::error(404, "job not found");
        return HttpResponse::json(200, "{\"deleted\":true}");
    });

    server.setNotFound([](const HttpRequest& req) {
        return HttpResponse::error(404, "no route for " + req.method + " " + req.path);
    });
}

}  // namespace jf
