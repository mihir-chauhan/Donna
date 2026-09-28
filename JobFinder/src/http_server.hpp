// A small, dependency-free HTTP/1.1 server: thread-per-connection, intended for
// local use (binds to 127.0.0.1 by default).
#pragma once

#include <atomic>
#include <condition_variable>
#include <functional>
#include <map>
#include <mutex>
#include <optional>
#include <string>
#include <utility>
#include <vector>

namespace jf {

struct HttpRequest {
    std::string method;
    std::string path;                             // decoded, no query string
    std::string rawTarget;                        // original request target
    std::map<std::string, std::string> query;     // decoded query params
    std::map<std::string, std::string> headers;   // lowercased keys
    std::string body;
    std::vector<std::string> pathParams;          // captures from the route pattern

    std::string param(const std::string& key, const std::string& def = "") const;
    bool hasParam(const std::string& key) const;
    std::string header(const std::string& key, const std::string& def = "") const;
};

struct HttpResponse {
    int status = 200;
    std::string contentType = "application/json; charset=utf-8";
    std::string body;
    std::map<std::string, std::string> headers;

    static HttpResponse json(int status, const std::string& payload);
    static HttpResponse text(int status, const std::string& payload);
    static HttpResponse html(const std::string& payload);
    static HttpResponse error(int status, const std::string& message);
};

// Who may talk to the server. A local server with no authentication is still
// reachable from any web page the user visits, so the browser-facing rules are:
//  - the Host header must name this server (defeats DNS rebinding);
//  - a request carrying an Origin must be same-origin, or come from an https
//    page on a trusted domain and target one of `crossOriginRoutes`;
//  - mutating requests must be application/json, which a plain HTML form cannot
//    send and which forces a CORS preflight for any cross-origin fetch.
// Clients without an Origin header (curl, scripts) are not browsers and pass
// the origin rule, but still need a valid Host and a JSON content type.
struct AccessPolicy {
    std::vector<std::string> hosts;               // accepted Host values, lowercase ("127.0.0.1:8080")
    std::vector<std::string> trustedDomains;      // e.g. "linkedin.com" also admits "www.linkedin.com"
    std::vector<std::pair<std::string, std::string>> crossOriginRoutes;  // {method, exact path}
};

class HttpServer {
public:
    using Handler = std::function<HttpResponse(const HttpRequest&)>;

    HttpServer();
    ~HttpServer();
    HttpServer(const HttpServer&) = delete;
    HttpServer& operator=(const HttpServer&) = delete;

    // Pattern segments may be literals or ":name" wildcards, e.g. "/api/jobs/:id".
    void route(const std::string& method, const std::string& pattern, Handler handler);
    void setNotFound(Handler handler) { notFound_ = std::move(handler); }
    void setAccessPolicy(AccessPolicy policy) { policy_ = std::move(policy); }

    // Blocks until stop() is called, then waits for in-flight connections to
    // finish before returning. Returns false if the socket could not be bound.
    bool listenAndServe(const std::string& host, int port);
    // Async-signal-safe: only stores an atomic flag and writes to a pipe.
    void stop();

private:
    struct Route {
        std::string method;
        std::vector<std::string> segments;
        Handler handler;
    };

    void handleConnection(int fd);
    HttpResponse dispatch(HttpRequest& req);
    // Returns a rejection when `req` violates the access policy. On success,
    // `corsOrigin` is set to the Origin to echo back ("" for same-origin / none).
    std::optional<HttpResponse> checkAccess(const HttpRequest& req, std::string* corsOrigin) const;
    bool isTrustedOrigin(const std::string& origin) const;
    bool isCrossOriginRoute(const std::string& method, const std::string& path) const;

    std::vector<Route> routes_;
    Handler notFound_;
    AccessPolicy policy_;

    std::atomic<bool> stopping_{false};
    int wakePipe_[2] = {-1, -1};   // stop() writes here to break the accept loop
    int listenFd_ = -1;

    std::mutex connMu_;
    std::condition_variable connCv_;
    int activeConnections_ = 0;
};

}  // namespace jf
