#include "db.hpp"

#include <sqlite3.h>

#include <algorithm>

#include "util.hpp"

namespace jf {

namespace {

const char* kSchema = R"SQL(
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    source          TEXT NOT NULL DEFAULT '',
    external_id     TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    company         TEXT NOT NULL DEFAULT '',
    location        TEXT NOT NULL DEFAULT '',
    url             TEXT NOT NULL DEFAULT '',
    remote          TEXT NOT NULL DEFAULT '',
    employment_type TEXT NOT NULL DEFAULT '',
    salary          TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    posted_at       TEXT NOT NULL DEFAULT '',
    tags            TEXT NOT NULL DEFAULT '',
    applied         INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'new',
    applied_at      TEXT NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',
    first_seen      TEXT NOT NULL DEFAULT '',
    last_seen       TEXT NOT NULL DEFAULT '',
    active          INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_jobs_source     ON jobs(source);
CREATE INDEX IF NOT EXISTS idx_jobs_applied    ON jobs(applied);
CREATE INDEX IF NOT EXISTS idx_jobs_status     ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_company    ON jobs(company);
CREATE INDEX IF NOT EXISTS idx_jobs_first_seen ON jobs(first_seen);
)SQL";

void bindText(sqlite3_stmt* st, int idx, const std::string& v) {
    sqlite3_bind_text(st, idx, v.c_str(), static_cast<int>(v.size()), SQLITE_TRANSIENT);
}

std::string colText(sqlite3_stmt* st, int idx) {
    const unsigned char* p = sqlite3_column_text(st, idx);
    return p ? reinterpret_cast<const char*>(p) : "";
}

Job readRow(sqlite3_stmt* st) {
    Job j;
    j.id = colText(st, 0);
    j.source = colText(st, 1);
    j.externalId = colText(st, 2);
    j.title = colText(st, 3);
    j.company = colText(st, 4);
    j.location = colText(st, 5);
    j.url = colText(st, 6);
    j.remote = colText(st, 7);
    j.employmentType = colText(st, 8);
    j.salary = colText(st, 9);
    j.description = colText(st, 10);
    j.postedAt = colText(st, 11);
    j.tags = colText(st, 12);
    j.applied = sqlite3_column_int(st, 13) != 0;
    j.status = colText(st, 14);
    j.appliedAt = colText(st, 15);
    j.notes = colText(st, 16);
    j.firstSeen = colText(st, 17);
    j.lastSeen = colText(st, 18);
    j.active = sqlite3_column_int(st, 19) != 0;
    return j;
}

// Escapes LIKE wildcards so user text matches literally (paired with ESCAPE '\\' in SQL).
std::string likePattern(const std::string& value) {
    std::string out = "%";
    for (char c : toLower(value)) {
        if (c == '%' || c == '_' || c == '\\') out += '\\';
        out += c;
    }
    return out + "%";
}

constexpr const char* kSelectCols =
    "id, source, external_id, title, company, location, url, remote, employment_type, salary, "
    "description, posted_at, tags, applied, status, applied_at, notes, first_seen, last_seen, active";

}  // namespace

Database::~Database() { close(); }

bool Database::open(const std::string& path, std::string* err) {
    std::lock_guard<std::mutex> lock(mu_);
    if (sqlite3_open(path.c_str(), &db_) != SQLITE_OK) {
        lastError_ = db_ ? sqlite3_errmsg(db_) : "could not open database";
        if (err) *err = lastError_;
        return false;
    }
    sqlite3_busy_timeout(db_, 5000);

    char* msg = nullptr;
    if (sqlite3_exec(db_, kSchema, nullptr, nullptr, &msg) != SQLITE_OK) {
        lastError_ = msg ? msg : "schema error";
        if (msg) sqlite3_free(msg);
        if (err) *err = lastError_;
        return false;
    }
    return true;
}

void Database::close() {
    std::lock_guard<std::mutex> lock(mu_);
    if (db_) {
        sqlite3_close(db_);
        db_ = nullptr;
    }
}

bool Database::exec(const std::string& sql, std::string* err) {
    char* msg = nullptr;
    if (sqlite3_exec(db_, sql.c_str(), nullptr, nullptr, &msg) != SQLITE_OK) {
        lastError_ = msg ? msg : "sql error";
        if (msg) sqlite3_free(msg);
        if (err) *err = lastError_;
        return false;
    }
    return true;
}

UpsertResult Database::upsert(const std::vector<Job>& jobs) {
    std::lock_guard<std::mutex> lock(mu_);
    UpsertResult result;
    if (!db_ || jobs.empty()) return result;

    exec("BEGIN IMMEDIATE");

    // Listing data is refreshed on conflict; the user-owned columns (applied,
    // status, applied_at, notes) and first_seen are deliberately untouched.
    const char* sql =
        "INSERT INTO jobs (id, source, external_id, title, company, location, url, remote, "
        "employment_type, salary, description, posted_at, tags, applied, status, applied_at, "
        "notes, first_seen, last_seen, active) "
        "VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18,?19,1) "
        "ON CONFLICT(id) DO UPDATE SET "
        "  title = CASE WHEN excluded.title != '' THEN excluded.title ELSE jobs.title END,"
        "  company = CASE WHEN excluded.company != '' THEN excluded.company ELSE jobs.company END,"
        "  location = CASE WHEN excluded.location != '' THEN excluded.location ELSE jobs.location END,"
        "  url = CASE WHEN excluded.url != '' THEN excluded.url ELSE jobs.url END,"
        "  remote = CASE WHEN excluded.remote != '' THEN excluded.remote ELSE jobs.remote END,"
        "  employment_type = CASE WHEN excluded.employment_type != '' THEN excluded.employment_type "
        "      ELSE jobs.employment_type END,"
        "  salary = CASE WHEN excluded.salary != '' THEN excluded.salary ELSE jobs.salary END,"
        "  description = CASE WHEN excluded.description != '' THEN excluded.description "
        "      ELSE jobs.description END,"
        "  posted_at = CASE WHEN excluded.posted_at != '' THEN excluded.posted_at ELSE jobs.posted_at END,"
        "  tags = CASE WHEN excluded.tags != '' THEN excluded.tags ELSE jobs.tags END,"
        "  external_id = CASE WHEN excluded.external_id != '' THEN excluded.external_id "
        "      ELSE jobs.external_id END,"
        "  last_seen = excluded.last_seen,"
        "  active = 1";

    sqlite3_stmt* st = nullptr;
    sqlite3_stmt* existsSt = nullptr;
    if (sqlite3_prepare_v2(db_, sql, -1, &st, nullptr) != SQLITE_OK ||
        sqlite3_prepare_v2(db_, "SELECT 1 FROM jobs WHERE id = ?1", -1, &existsSt, nullptr) != SQLITE_OK) {
        lastError_ = sqlite3_errmsg(db_);
        sqlite3_finalize(st);
        sqlite3_finalize(existsSt);
        exec("ROLLBACK");
        return result;
    }

    const std::string seenAt = nowIso8601();
    for (Job job : jobs) {
        job.firstSeen = seenAt;  // only applied on insert; the UPSERT keeps the stored value
        job.lastSeen = seenAt;
        job.normalize();

        sqlite3_reset(existsSt);
        sqlite3_clear_bindings(existsSt);
        bindText(existsSt, 1, job.id);
        const bool alreadyPresent = sqlite3_step(existsSt) == SQLITE_ROW;

        sqlite3_reset(st);
        sqlite3_clear_bindings(st);
        bindText(st, 1, job.id);
        bindText(st, 2, job.source);
        bindText(st, 3, job.externalId);
        bindText(st, 4, job.title);
        bindText(st, 5, job.company);
        bindText(st, 6, job.location);
        bindText(st, 7, job.url);
        bindText(st, 8, job.remote);
        bindText(st, 9, job.employmentType);
        bindText(st, 10, job.salary);
        bindText(st, 11, job.description);
        bindText(st, 12, job.postedAt);
        bindText(st, 13, job.tags);
        sqlite3_bind_int(st, 14, job.applied ? 1 : 0);
        bindText(st, 15, job.status);
        bindText(st, 16, job.appliedAt);
        bindText(st, 17, job.notes);
        bindText(st, 18, job.firstSeen);
        bindText(st, 19, job.lastSeen);

        if (sqlite3_step(st) != SQLITE_DONE) {
            lastError_ = sqlite3_errmsg(db_);
            continue;
        }
        if (alreadyPresent) result.updated++; else result.inserted++;
    }

    sqlite3_finalize(st);
    sqlite3_finalize(existsSt);
    exec("COMMIT");
    return result;
}

std::vector<Job> Database::query(const JobFilter& f, int* total) {
    std::lock_guard<std::mutex> lock(mu_);
    std::vector<Job> out;
    if (!db_) return out;

    std::string where = " WHERE 1=1";
    std::vector<std::string> binds;

    auto addLike = [&](const std::string& column, const std::string& value) {
        if (value.empty()) return;
        where += " AND LOWER(" + column + ") LIKE ? ESCAPE '\\'";
        binds.push_back(likePattern(value));
    };

    if (!f.q.empty()) {
        where +=
            " AND (LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(company) LIKE ? ESCAPE '\\'"
            " OR LOWER(location) LIKE ? ESCAPE '\\' OR LOWER(description) LIKE ? ESCAPE '\\'"
            " OR LOWER(tags) LIKE ? ESCAPE '\\')";
        for (int i = 0; i < 5; i++) binds.push_back(likePattern(f.q));
    }
    addLike("company", f.company);
    addLike("location", f.location);

    if (!f.source.empty()) {
        where += " AND LOWER(source) = ?";
        binds.push_back(toLower(f.source));
    }
    if (!f.remote.empty()) {
        where += " AND LOWER(remote) = ?";
        binds.push_back(toLower(f.remote));
    }
    if (!f.employmentType.empty()) {
        where += " AND LOWER(employment_type) = ?";
        binds.push_back(toLower(f.employmentType));
    }
    if (!f.statuses.empty()) {
        where += " AND status IN (";
        for (size_t i = 0; i < f.statuses.size(); i++) {
            where += (i ? ",?" : "?");
            binds.push_back(f.statuses[i]);
        }
        where += ")";
    }
    if (f.applied.has_value()) where += std::string(" AND applied = ") + (*f.applied ? "1" : "0");
    if (f.active.has_value()) where += std::string(" AND active = ") + (*f.active ? "1" : "0");
    if (!f.postedAfter.empty()) {
        where += " AND posted_at != '' AND posted_at >= ?";
        binds.push_back(f.postedAfter);
    }
    if (!f.seenAfter.empty()) {
        where += " AND first_seen >= ?";
        binds.push_back(f.seenAfter);
    }

    if (total) {
        sqlite3_stmt* cst = nullptr;
        const std::string csql = "SELECT COUNT(*) FROM jobs" + where;
        if (sqlite3_prepare_v2(db_, csql.c_str(), -1, &cst, nullptr) == SQLITE_OK) {
            for (size_t i = 0; i < binds.size(); i++) bindText(cst, static_cast<int>(i + 1), binds[i]);
            *total = (sqlite3_step(cst) == SQLITE_ROW) ? sqlite3_column_int(cst, 0) : 0;
            sqlite3_finalize(cst);
        } else {
            *total = 0;
        }
    }

    // Whitelisted to keep the sort key out of string interpolation risk.
    static const std::map<std::string, std::string> kSortColumns = {
        {"first_seen", "first_seen"}, {"last_seen", "last_seen"}, {"posted_at", "posted_at"},
        {"company", "company"},       {"title", "title"},         {"status", "status"},
        {"location", "location"},     {"source", "source"},       {"applied", "applied"}};
    auto sortIt = kSortColumns.find(toLower(f.sort));
    const std::string sortCol = sortIt == kSortColumns.end() ? "first_seen" : sortIt->second;

    std::string sql = std::string("SELECT ") + kSelectCols + " FROM jobs" + where + " ORDER BY " + sortCol +
                      (f.descending ? " DESC" : " ASC") + ", company ASC, title ASC LIMIT ? OFFSET ?";

    sqlite3_stmt* st = nullptr;
    if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &st, nullptr) != SQLITE_OK) {
        lastError_ = sqlite3_errmsg(db_);
        return out;
    }
    int idx = 1;
    for (const std::string& b : binds) bindText(st, idx++, b);
    sqlite3_bind_int(st, idx++, f.limit <= 0 ? 100 : f.limit);
    sqlite3_bind_int(st, idx, std::max(0, f.offset));

    while (sqlite3_step(st) == SQLITE_ROW) out.push_back(readRow(st));
    sqlite3_finalize(st);
    return out;
}

std::optional<Job> Database::get(const std::string& id) {
    std::lock_guard<std::mutex> lock(mu_);
    return getLocked(id);
}

std::optional<Job> Database::getLocked(const std::string& id) {
    if (!db_) return std::nullopt;
    const std::string sql = std::string("SELECT ") + kSelectCols + " FROM jobs WHERE id = ?1";
    sqlite3_stmt* st = nullptr;
    if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &st, nullptr) != SQLITE_OK) return std::nullopt;
    bindText(st, 1, id);
    std::optional<Job> out;
    if (sqlite3_step(st) == SQLITE_ROW) out = readRow(st);
    sqlite3_finalize(st);
    return out;
}

bool Database::patch(const std::string& id, const JobPatch& p, std::string* err) {
    // One lock across read-modify-write so concurrent PATCHes cannot lose updates.
    std::lock_guard<std::mutex> lock(mu_);
    std::optional<Job> existing = getLocked(id);
    if (!existing) {
        if (err) *err = "job not found: " + id;
        return false;
    }

    Job job = *existing;
    const bool wasApplied = job.applied;
    if (p.status) {
        if (!isValidStatus(*p.status)) {
            if (err) *err = "invalid status: " + *p.status;
            return false;
        }
        job.status = *p.status;
        // An explicit status wins over the derived flag for non-applied states.
        if (*p.status == status::kNew || *p.status == status::kInterested || *p.status == status::kSkipped) {
            job.applied = false;
        }
    }
    if (p.applied || p.toggleApplied) {
        job.applied = p.toggleApplied ? !wasApplied : *p.applied;
        // Clearing the flag has to walk the status back too, otherwise
        // normalize() would re-derive applied = true from the old status.
        if (!job.applied && (job.status == status::kApplied || job.status == status::kInterviewing ||
                             job.status == status::kOffer)) {
            job.status = status::kNew;
        }
    }
    if (p.notes) job.notes = *p.notes;
    if (p.tags) job.tags = *p.tags;
    if (p.active) job.active = *p.active;
    if (p.appliedAt) job.appliedAt = *p.appliedAt;
    if (job.applied && !wasApplied && !p.appliedAt) job.appliedAt = todayDate();
    job.normalize();

    const char* sql =
        "UPDATE jobs SET applied = ?1, status = ?2, applied_at = ?3, notes = ?4, tags = ?5, active = ?6 "
        "WHERE id = ?7";
    sqlite3_stmt* st = nullptr;
    if (sqlite3_prepare_v2(db_, sql, -1, &st, nullptr) != SQLITE_OK) {
        if (err) *err = sqlite3_errmsg(db_);
        return false;
    }
    sqlite3_bind_int(st, 1, job.applied ? 1 : 0);
    bindText(st, 2, job.status);
    bindText(st, 3, job.appliedAt);
    bindText(st, 4, job.notes);
    bindText(st, 5, job.tags);
    sqlite3_bind_int(st, 6, job.active ? 1 : 0);
    bindText(st, 7, id);
    const bool ok = sqlite3_step(st) == SQLITE_DONE;
    if (!ok && err) *err = sqlite3_errmsg(db_);
    sqlite3_finalize(st);
    return ok;
}

bool Database::remove(const std::string& id) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!db_) return false;
    sqlite3_stmt* st = nullptr;
    if (sqlite3_prepare_v2(db_, "DELETE FROM jobs WHERE id = ?1", -1, &st, nullptr) != SQLITE_OK) return false;
    bindText(st, 1, id);
    const bool ok = sqlite3_step(st) == SQLITE_DONE && sqlite3_changes(db_) > 0;
    sqlite3_finalize(st);
    return ok;
}

int Database::deactivateStale(const std::string& source, const std::string& cutoffIso) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!db_) return 0;
    sqlite3_stmt* st = nullptr;
    const char* sql =
        "UPDATE jobs SET active = 0 WHERE LOWER(source) = ?1 AND last_seen < ?2 AND active = 1 AND applied = 0";
    if (sqlite3_prepare_v2(db_, sql, -1, &st, nullptr) != SQLITE_OK) return 0;
    bindText(st, 1, toLower(source));
    bindText(st, 2, cutoffIso);
    int changed = 0;
    if (sqlite3_step(st) == SQLITE_DONE) changed = sqlite3_changes(db_);
    sqlite3_finalize(st);
    return changed;
}

Json Database::stats() {
    std::lock_guard<std::mutex> lock(mu_);
    Json out = Json::object();
    if (!db_) return out;

    auto scalar = [&](const char* sql) -> long long {
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db_, sql, -1, &st, nullptr) != SQLITE_OK) return 0;
        long long v = (sqlite3_step(st) == SQLITE_ROW) ? sqlite3_column_int64(st, 0) : 0;
        sqlite3_finalize(st);
        return v;
    };

    out.set("total", scalar("SELECT COUNT(*) FROM jobs"));
    out.set("active", scalar("SELECT COUNT(*) FROM jobs WHERE active = 1"));
    out.set("applied", scalar("SELECT COUNT(*) FROM jobs WHERE applied = 1"));
    out.set("not_applied", scalar("SELECT COUNT(*) FROM jobs WHERE applied = 0 AND active = 1"));
    out.set("added_today", scalar("SELECT COUNT(*) FROM jobs WHERE first_seen >= date('now')"));

    auto group = [&](const char* sql) {
        Json m = Json::object();
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db_, sql, -1, &st, nullptr) != SQLITE_OK) return m;
        while (sqlite3_step(st) == SQLITE_ROW) {
            m.set(colText(st, 0), static_cast<long long>(sqlite3_column_int64(st, 1)));
        }
        sqlite3_finalize(st);
        return m;
    };
    out.set("by_status", group("SELECT status, COUNT(*) FROM jobs GROUP BY status"));
    out.set("by_source", group("SELECT source, COUNT(*) FROM jobs GROUP BY source"));
    return out;
}

Json Database::facets() {
    std::lock_guard<std::mutex> lock(mu_);
    Json out = Json::object();
    if (!db_) return out;

    auto distinct = [&](const char* sql) {
        Json arr = Json::array();
        sqlite3_stmt* st = nullptr;
        if (sqlite3_prepare_v2(db_, sql, -1, &st, nullptr) != SQLITE_OK) return arr;
        while (sqlite3_step(st) == SQLITE_ROW) {
            std::string v = colText(st, 0);
            if (!v.empty()) arr.push(v);
        }
        sqlite3_finalize(st);
        return arr;
    };

    out.set("sources", distinct("SELECT DISTINCT source FROM jobs ORDER BY source"));
    out.set("companies", distinct("SELECT DISTINCT company FROM jobs ORDER BY company LIMIT 500"));
    out.set("locations", distinct("SELECT DISTINCT location FROM jobs ORDER BY location LIMIT 500"));
    out.set("remote", distinct("SELECT DISTINCT remote FROM jobs ORDER BY remote"));
    out.set("employment_types", distinct("SELECT DISTINCT employment_type FROM jobs ORDER BY employment_type"));
    Json statuses = Json::array();
    for (const std::string& s : allStatuses()) statuses.push(s);
    out.set("statuses", statuses);
    return out;
}

}  // namespace jf
