#include <signal.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <iostream>
#include <thread>

#include "app.hpp"
#include "util.hpp"

namespace {

// Signal handlers may only touch lock-free atomics and async-signal-safe calls,
// so the handler just flags shutdown and pokes the server's wake pipe; the main
// thread does the rest (waking the refresher, joining) in normal context.
std::atomic<jf::HttpServer*> g_server{nullptr};
std::atomic<bool> g_shutdown{false};
static_assert(std::atomic<jf::HttpServer*>::is_always_lock_free && std::atomic<bool>::is_always_lock_free);

std::condition_variable g_wake;
std::mutex g_wakeMu;

void onSignal(int) {
    g_shutdown.store(true);
    if (jf::HttpServer* server = g_server.load()) server->stop();
}

void installSignalHandlers() {
    struct sigaction sa {};
    sa.sa_handler = onSignal;
    sigemptyset(&sa.sa_mask);
    ::sigaction(SIGINT, &sa, nullptr);
    ::sigaction(SIGTERM, &sa, nullptr);
}

// Called from normal context; takes the lock so the refresher cannot miss the wake-up.
void stopRefresher(std::thread& refresher) {
    {
        std::lock_guard<std::mutex> lock(g_wakeMu);
        g_shutdown.store(true);
    }
    g_wake.notify_all();
    if (refresher.joinable()) refresher.join();
}

void printUsage(const char* argv0) {
    std::cout << R"(JobFinder - a local job tracker with an applied/not-applied flag.

Usage: )" << argv0 << R"( [options]

Options:
  --port <n>            Port to listen on (default 8080)
  --host <addr>         Address to bind (default 127.0.0.1; use 0.0.0.0 for LAN)
  --db <path>           SQLite database file (default jobs.db)
  --links <path>        File of saved-search URLs, one per line (default link.txt)
  --web <dir>           Directory holding the web UI (auto-detected)
  --cookie <src>=<val>  Cookie header for a source, e.g.
                        --cookie handshake="_session_id=abc; other=def"
  --allow-host <host>   Extra Host header to accept, e.g. mybox.local:8080
                        (needed with --host 0.0.0.0; loopback names always work)
  --pages <n>           Pages to request per paginated source (default 2)
  --stale-days <n>      Mark postings inactive after n days missing from a
                        complete refresh of their source (default 3)
  --interval <minutes>  Re-run the refresh on a timer (default 0 = off)
  --no-refresh          Skip the refresh that normally runs at startup
  --once                Refresh, print a report, and exit without serving
  -h, --help            Show this help

Endpoints:
  GET    /                        Web UI
  GET    /api/jobs                Filter: q, company, location, source, status,
                                  applied, active, remote, employment_type,
                                  posted_after, seen_after, sort, order, limit, offset
  GET    /api/jobs/:id            One job
  POST   /api/jobs                Add a job manually (JSON body)
  POST   /api/import              Bulk ingest: [ {...} ] or {"source":"x","jobs":[...]}
  PATCH  /api/jobs/:id            Update applied / status / notes / tags / active
  POST   /api/jobs/:id/apply      Toggle the applied flag (?applied=1|0|toggle)
  DELETE /api/jobs/:id            Remove a job
  POST   /api/refresh             Re-run every link in the links file
  GET    /api/stats               Counts by status and source
  GET    /api/facets              Distinct values for filter controls
  GET    /api/sources             Links file contents and last refresh report
  GET    /api/export.csv          Filtered export (same query params as /api/jobs)

POST/PATCH/DELETE require Content-Type: application/json. Browser pages may
only call the API same-origin, except POST /api/import from https pages on
linkedin.com, joinhandshake.com and indeed.com (the bookmarklet).
)";
}

}  // namespace

int main(int argc, char** argv) {
    jf::Config config;

    for (int i = 1; i < argc; i++) {
        const std::string arg = argv[i];
        auto next = [&](const char* name) -> std::string {
            if (i + 1 >= argc) {
                std::cerr << "error: " << name << " needs a value\n";
                std::exit(2);
            }
            return argv[++i];
        };

        if (arg == "-h" || arg == "--help") {
            printUsage(argv[0]);
            return 0;
        } else if (arg == "--port") {
            config.port = std::atoi(next("--port").c_str());
        } else if (arg == "--host") {
            config.host = next("--host");
        } else if (arg == "--db") {
            config.dbPath = next("--db");
        } else if (arg == "--links") {
            config.linksPath = next("--links");
        } else if (arg == "--web") {
            config.webDir = next("--web");
        } else if (arg == "--pages") {
            config.maxPages = std::max(1, std::atoi(next("--pages").c_str()));
        } else if (arg == "--stale-days") {
            config.staleDays = std::max(0, std::atoi(next("--stale-days").c_str()));
        } else if (arg == "--allow-host") {
            config.extraHosts.push_back(next("--allow-host"));
        } else if (arg == "--interval") {
            config.refreshIntervalMinutes = std::atoi(next("--interval").c_str());
        } else if (arg == "--no-refresh") {
            config.refreshOnStart = false;
        } else if (arg == "--once") {
            config.serve = false;
            config.refreshOnStart = true;
        } else if (arg == "--cookie") {
            const std::string spec = next("--cookie");
            const size_t eq = spec.find('=');
            if (eq == std::string::npos) {
                std::cerr << "error: --cookie expects <source>=<cookie header>\n";
                return 2;
            }
            config.cookies[jf::toLower(jf::trim(spec.substr(0, eq)))] = jf::trim(spec.substr(eq + 1));
        } else {
            std::cerr << "error: unknown option " << arg << " (try --help)\n";
            return 2;
        }
    }

    if (config.webDir.empty()) config.webDir = jf::findWebDir(argv[0]);

    jf::App app(config);
    std::string err;
    if (!app.init(&err)) {
        std::cerr << "error: could not open database " << config.dbPath << ": " << err << "\n";
        return 1;
    }

    // The startup refresh runs with default signal handling: Ctrl-C simply
    // kills it, and SQLite's journal keeps the database consistent.
    if (config.refreshOnStart) {
        std::cout << "[jobfinder] refreshing from " << config.linksPath << " ...\n";
        jf::Json report = app.refresh();
        if (!config.serve) {
            std::cout << report.dump(2) << "\n";
            return 0;
        }
    }

    jf::HttpServer server;
    app.registerRoutes(server);
    g_server.store(&server);
    installSignalHandlers();

    std::thread refresher;
    if (config.refreshIntervalMinutes > 0) {
        refresher = std::thread([&app, &config] {
            while (!g_shutdown) {
                std::unique_lock<std::mutex> lock(g_wakeMu);
                g_wake.wait_for(lock, std::chrono::minutes(config.refreshIntervalMinutes),
                                [] { return g_shutdown.load(); });
                if (g_shutdown) break;
                lock.unlock();
                app.refresh();
            }
        });
    }

    jf::Json stats = app.db().stats();
    std::cout << "[jobfinder] " << stats["total"].asInt() << " jobs tracked, "
              << stats["applied"].asInt() << " marked applied\n"
              << "[jobfinder] listening on http://" << config.host << ":" << config.port << "\n";
    if (config.webDir.empty()) {
        std::cout << "[jobfinder] note: web UI assets not found; the JSON API still works\n";
    }

    const bool served = server.listenAndServe(config.host, config.port);
    g_server.store(nullptr);
    stopRefresher(refresher);
    if (!served) {
        std::cerr << "error: could not bind " << config.host << ":" << config.port << " (port in use?)\n";
        return 1;
    }
    std::cout << "\n[jobfinder] stopped\n";
    return 0;
}
