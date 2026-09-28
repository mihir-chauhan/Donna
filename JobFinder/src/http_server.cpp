#include "http_server.hpp"

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <sstream>
#include <thread>

#include "json.hpp"
#include "util.hpp"

namespace jf {

namespace {

constexpr size_t kMaxBodyBytes = 8 * 1024 * 1024;   // generous: bulk imports go through POST bodies
constexpr size_t kMaxHeaderBytes = 64 * 1024;
constexpr int kSocketTimeoutSeconds = 15;            // a stalled client cannot pin a thread (or shutdown)

static_assert(std::atomic<bool>::is_always_lock_free, "stop() must be async-signal-safe");

const char* statusText(int status) {
    switch (status) {
        case 200: return "OK";
        case 201: return "Created";
        case 204: return "No Content";
        case 400: return "Bad Request";
        case 403: return "Forbidden";
        case 404: return "Not Found";
        case 405: return "Method Not Allowed";
        case 409: return "Conflict";
        case 413: return "Payload Too Large";
        case 415: return "Unsupported Media Type";
        case 500: return "Internal Server Error";
        default: return "OK";
    }
}

bool sendAll(int fd, const char* data, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = ::send(fd, data + sent, len - sent, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return false;
        }
        sent += static_cast<size_t>(n);
    }
    return true;
}

std::vector<std::string> splitPath(const std::string& path) {
    std::vector<std::string> segs;
    for (const std::string& s : split(path, '/')) {
        if (!s.empty()) segs.push_back(s);
    }
    return segs;
}

bool isMutating(const std::string& method) {
    return method == "POST" || method == "PUT" || method == "PATCH" || method == "DELETE";
}

bool endsWith(const std::string& s, const std::string& suffix) {
    return s.size() >= suffix.size() && s.compare(s.size() - suffix.size(), suffix.size(), suffix) == 0;
}

void setNonBlockingCloexec(int fd) {
    ::fcntl(fd, F_SETFL, ::fcntl(fd, F_GETFL) | O_NONBLOCK);
    ::fcntl(fd, F_SETFD, FD_CLOEXEC);
}

void parseQuery(const std::string& query, std::map<std::string, std::string>& out) {
    for (const std::string& pair : split(query, '&')) {
        if (pair.empty()) continue;
        size_t eq = pair.find('=');
        if (eq == std::string::npos) {
            out[urlDecode(pair)] = "";
        } else {
            out[urlDecode(pair.substr(0, eq))] = urlDecode(pair.substr(eq + 1));
        }
    }
}

}  // namespace

std::string HttpRequest::param(const std::string& key, const std::string& def) const {
    auto it = query.find(key);
    return (it == query.end() || it->second.empty()) ? def : it->second;
}

bool HttpRequest::hasParam(const std::string& key) const {
    auto it = query.find(key);
    return it != query.end() && !it->second.empty();
}

std::string HttpRequest::header(const std::string& key, const std::string& def) const {
    auto it = headers.find(toLower(key));
    return it == headers.end() ? def : it->second;
}

HttpResponse HttpResponse::json(int status, const std::string& payload) {
    HttpResponse r;
    r.status = status;
    r.contentType = "application/json; charset=utf-8";
    r.body = payload;
    return r;
}

HttpResponse HttpResponse::text(int status, const std::string& payload) {
    HttpResponse r;
    r.status = status;
    r.contentType = "text/plain; charset=utf-8";
    r.body = payload;
    return r;
}

HttpResponse HttpResponse::html(const std::string& payload) {
    HttpResponse r;
    r.contentType = "text/html; charset=utf-8";
    r.body = payload;
    return r;
}

HttpResponse HttpResponse::error(int status, const std::string& message) {
    Json j = Json::object();
    j.set("error", message);
    return json(status, j.dump());
}

HttpServer::HttpServer() {
    if (::pipe(wakePipe_) == 0) {
        setNonBlockingCloexec(wakePipe_[0]);
        setNonBlockingCloexec(wakePipe_[1]);
    } else {
        wakePipe_[0] = wakePipe_[1] = -1;
    }
}

HttpServer::~HttpServer() {
    for (int& fd : wakePipe_) {
        if (fd >= 0) ::close(fd);
        fd = -1;
    }
}

void HttpServer::route(const std::string& method, const std::string& pattern, Handler handler) {
    routes_.push_back(Route{method, splitPath(pattern), std::move(handler)});
}

HttpResponse HttpServer::dispatch(HttpRequest& req) {
    std::vector<std::string> segs = splitPath(req.path);
    bool pathMatched = false;

    for (const Route& r : routes_) {
        if (r.segments.size() != segs.size()) continue;
        std::vector<std::string> captures;
        bool match = true;
        for (size_t i = 0; i < segs.size(); i++) {
            if (!r.segments[i].empty() && r.segments[i][0] == ':') {
                captures.push_back(segs[i]);
            } else if (r.segments[i] != segs[i]) {
                match = false;
                break;
            }
        }
        if (!match) continue;
        pathMatched = true;
        if (r.method != req.method) continue;
        req.pathParams = std::move(captures);
        return r.handler(req);
    }

    if (pathMatched) return HttpResponse::error(405, "method not allowed: " + req.method + " " + req.path);
    if (notFound_) return notFound_(req);
    return HttpResponse::error(404, "no route for " + req.path);
}

bool HttpServer::isTrustedOrigin(const std::string& origin) const {
    const std::string prefix = "https://";
    if (!startsWith(origin, prefix)) return false;
    std::string host = origin.substr(prefix.size());
    host = host.substr(0, host.find_first_of(":/"));
    for (const std::string& domain : policy_.trustedDomains) {
        if (host == domain || endsWith(host, "." + domain)) return true;
    }
    return false;
}

bool HttpServer::isCrossOriginRoute(const std::string& method, const std::string& path) const {
    return std::any_of(policy_.crossOriginRoutes.begin(), policy_.crossOriginRoutes.end(),
                       [&](const auto& r) { return r.first == method && r.second == path; });
}

std::optional<HttpResponse> HttpServer::checkAccess(const HttpRequest& req, std::string* corsOrigin) const {
    const std::string host = toLower(req.header("host"));
    if (!policy_.hosts.empty() &&
        std::find(policy_.hosts.begin(), policy_.hosts.end(), host) == policy_.hosts.end()) {
        return HttpResponse::error(403, "host not allowed: " + (host.empty() ? std::string("(none)") : host));
    }

    const std::string origin = toLower(req.header("origin"));
    if (!origin.empty() && origin != "http://" + host) {
        // A preflight asks about the method it is about to send.
        const std::string method =
            req.method == "OPTIONS" ? toUpper(req.header("access-control-request-method")) : req.method;
        if (!isTrustedOrigin(origin) || !isCrossOriginRoute(method, req.path)) {
            return HttpResponse::error(403, "cross-origin request refused from " + origin);
        }
        *corsOrigin = req.header("origin");
    }

    if (isMutating(req.method)) {
        const std::string contentType = req.header("content-type");
        if (toLower(trim(contentType.substr(0, contentType.find(';')))) != "application/json") {
            return HttpResponse::error(415, "mutating requests must send Content-Type: application/json");
        }
    }
    return std::nullopt;
}

void HttpServer::handleConnection(int fd) {
    int one = 1;
    ::setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    timeval tv{};
    tv.tv_sec = kSocketTimeoutSeconds;
    ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    ::setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    std::string buffer;
    char chunk[8192];

    // Read until end of headers.
    size_t headerEnd = std::string::npos;
    while (true) {
        headerEnd = buffer.find("\r\n\r\n");
        if (headerEnd != std::string::npos) break;
        if (buffer.size() > kMaxHeaderBytes) { ::close(fd); return; }
        ssize_t n = ::recv(fd, chunk, sizeof(chunk), 0);
        if (n <= 0) { ::close(fd); return; }
        buffer.append(chunk, static_cast<size_t>(n));
    }

    HttpRequest req;
    std::istringstream headerStream(buffer.substr(0, headerEnd));
    std::string line;
    if (!std::getline(headerStream, line)) { ::close(fd); return; }
    {
        std::istringstream rl(trim(line));
        std::string version;
        rl >> req.method >> req.rawTarget >> version;
    }
    while (std::getline(headerStream, line)) {
        line = trim(line);
        if (line.empty()) continue;
        size_t colon = line.find(':');
        if (colon == std::string::npos) continue;
        req.headers[toLower(trim(line.substr(0, colon)))] = trim(line.substr(colon + 1));
    }

    size_t q = req.rawTarget.find('?');
    req.path = urlDecode(q == std::string::npos ? req.rawTarget : req.rawTarget.substr(0, q));
    if (q != std::string::npos) parseQuery(req.rawTarget.substr(q + 1), req.query);

    size_t contentLength = 0;
    auto clIt = req.headers.find("content-length");
    if (clIt != req.headers.end()) {
        try { contentLength = static_cast<size_t>(std::stoull(clIt->second)); } catch (...) { contentLength = 0; }
    }

    HttpResponse res;
    std::string corsOrigin;
    if (auto denied = checkAccess(req, &corsOrigin)) {
        res = std::move(*denied);
    } else if (contentLength > kMaxBodyBytes) {
        res = HttpResponse::error(413, "request body too large");
    } else {
        req.body = buffer.substr(headerEnd + 4);
        while (req.body.size() < contentLength) {
            ssize_t n = ::recv(fd, chunk, sizeof(chunk), 0);
            if (n <= 0) break;
            req.body.append(chunk, static_cast<size_t>(n));
        }
        if (req.body.size() > contentLength) req.body.resize(contentLength);

        if (req.method == "OPTIONS") {
            // Only reached by an allowed preflight (or a non-browser client).
            res.status = 204;
            res.body.clear();
            if (!corsOrigin.empty()) {
                res.headers["Access-Control-Allow-Methods"] = toUpper(req.header("access-control-request-method"));
                res.headers["Access-Control-Allow-Headers"] = "Content-Type";
                res.headers["Access-Control-Max-Age"] = "600";
                // Chrome's Private Network Access: public page -> loopback needs an explicit opt-in.
                if (toLower(req.header("access-control-request-private-network")) == "true") {
                    res.headers["Access-Control-Allow-Private-Network"] = "true";
                }
            }
        } else {
            try {
                res = dispatch(req);
            } catch (const std::exception& e) {
                res = HttpResponse::error(500, std::string("internal error: ") + e.what());
            } catch (...) {
                res = HttpResponse::error(500, "internal error");
            }
        }
    }

    std::ostringstream out;
    out << "HTTP/1.1 " << res.status << ' ' << statusText(res.status) << "\r\n"
        << "Content-Type: " << res.contentType << "\r\n"
        << "Content-Length: " << res.body.size() << "\r\n"
        << "Vary: Origin\r\n"
        << "Connection: close\r\n";
    if (!corsOrigin.empty()) out << "Access-Control-Allow-Origin: " << corsOrigin << "\r\n";
    for (const auto& [k, v] : res.headers) out << k << ": " << v << "\r\n";
    out << "\r\n" << res.body;

    const std::string payload = out.str();
    sendAll(fd, payload.data(), payload.size());
    ::shutdown(fd, SHUT_WR);
    ::close(fd);
}

bool HttpServer::listenAndServe(const std::string& host, int port) {
    ::signal(SIGPIPE, SIG_IGN);

    listenFd_ = ::socket(AF_INET, SOCK_STREAM, 0);
    if (listenFd_ < 0) return false;

    int one = 1;
    ::setsockopt(listenFd_, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(static_cast<uint16_t>(port));
    if (host == "0.0.0.0" || host.empty()) {
        addr.sin_addr.s_addr = INADDR_ANY;
    } else if (::inet_pton(AF_INET, host.c_str(), &addr.sin_addr) != 1) {
        ::close(listenFd_);
        listenFd_ = -1;
        return false;
    }

    if (::bind(listenFd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 ||
        ::listen(listenFd_, 64) != 0) {
        ::close(listenFd_);
        listenFd_ = -1;
        return false;
    }

    while (!stopping_.load()) {
        pollfd fds[2] = {{listenFd_, POLLIN, 0}, {wakePipe_[0], POLLIN, 0}};
        const int ready = ::poll(fds, wakePipe_[0] >= 0 ? 2 : 1, wakePipe_[0] >= 0 ? -1 : 500);
        if (ready < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (stopping_.load()) break;
        if (!(fds[0].revents & POLLIN)) continue;

        const int fd = ::accept(listenFd_, nullptr, nullptr);
        if (fd < 0) continue;  // EINTR, or the client went away before we accepted
        {
            std::lock_guard<std::mutex> lock(connMu_);
            activeConnections_++;
        }
        std::thread([this, fd] {
            handleConnection(fd);
            // Notify under the lock so the server cannot be destroyed between the
            // decrement and the notify.
            std::lock_guard<std::mutex> lock(connMu_);
            activeConnections_--;
            connCv_.notify_all();
        }).detach();
    }

    ::close(listenFd_);
    listenFd_ = -1;

    // Handlers reference the App; let them finish before the caller tears it down.
    std::unique_lock<std::mutex> lock(connMu_);
    connCv_.wait(lock, [this] { return activeConnections_ == 0; });
    return true;
}

void HttpServer::stop() {
    stopping_.store(true);
    if (wakePipe_[1] >= 0) {
        const char byte = 1;
        const ssize_t n = ::write(wakePipe_[1], &byte, 1);
        (void)n;  // a full pipe already holds a wake-up
    }
}

}  // namespace jf
