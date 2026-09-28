#pragma once

#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#include "db.hpp"
#include "http_client.hpp"
#include "http_server.hpp"
#include "sources.hpp"

namespace jf {

struct Config {
    std::string host = "127.0.0.1";
    int port = 8080;
    std::string dbPath = "jobs.db";
    std::string linksPath = "link.txt";
    std::string webDir;                             // resolved at startup
    std::map<std::string, std::string> cookies;     // source name -> Cookie header
    bool refreshOnStart = true;
    int refreshIntervalMinutes = 0;                 // 0 disables the background refresh
    bool serve = true;                              // false = refresh once and exit
    int maxPages = 2;
    // A posting missing from every refresh for this long is marked inactive
    // (0 = as soon as one complete refresh of its source misses it).
    int staleDays = 3;
    std::vector<std::string> extraHosts;            // additional Host headers to accept (--allow-host)
};

class App {
public:
    explicit App(Config config);

    bool init(std::string* err);
    void registerRoutes(HttpServer& server);

    // Runs every link in the links file through its source and upserts results.
    // Postings whose source fetched completely but no longer lists them (for
    // staleDays) are marked inactive; a blocked or failed source retires nothing.
    Json refresh();

    const Config& config() const { return config_; }
    Database& db() { return db_; }

private:
    HttpResponse serveStatic(const std::string& relativePath, const std::string& contentType);
    JobFilter filterFromRequest(const HttpRequest& req) const;
    AccessPolicy accessPolicy() const;
    void recordReport(const Json& report, const std::string& finishedAt);

    Config config_;
    Database db_;
    HttpClient http_;
    std::vector<std::unique_ptr<JobSource>> sources_;
    std::mutex refreshMu_;        // serialises refresh() runs

    mutable std::mutex reportMu_; // guards the two fields below (read by HTTP threads)
    std::string lastRefreshAt_;
    Json lastRefreshReport_;
};

// Locates the bundled web assets next to the binary, in the source tree, or in
// the current directory. Returns "" when nothing is found.
std::string findWebDir(const std::string& argv0);

}  // namespace jf
