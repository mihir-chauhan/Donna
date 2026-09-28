#pragma once

#include <map>
#include <mutex>
#include <optional>
#include <string>
#include <vector>

#include "job.hpp"

struct sqlite3;

namespace jf {

struct JobFilter {
    std::string q;             // free text over title/company/location/description/tags
    std::string company;       // substring match
    std::string location;      // substring match
    std::string source;        // exact (case-insensitive)
    std::string remote;        // exact
    std::string employmentType;// exact
    std::vector<std::string> statuses;
    std::optional<bool> applied;
    std::optional<bool> active;
    std::string postedAfter;   // YYYY-MM-DD
    std::string seenAfter;     // YYYY-MM-DD, matched against first_seen
    std::string sort = "first_seen";  // first_seen | posted_at | company | title | status
    bool descending = true;
    int limit = 100;
    int offset = 0;
};

struct UpsertResult {
    int inserted = 0;
    int updated = 0;
};

// Fields a PATCH may change. Unset fields are left alone.
struct JobPatch {
    std::optional<bool> applied;
    std::optional<std::string> status;
    std::optional<std::string> notes;
    std::optional<std::string> appliedAt;
    std::optional<bool> active;
    std::optional<std::string> tags;
    bool toggleApplied = false;  // flip the stored flag atomically (overrides `applied`)
};

class Database {
public:
    ~Database();

    bool open(const std::string& path, std::string* err = nullptr);
    void close();

    // Inserts new jobs and refreshes listing data on existing ones. User-owned
    // fields (applied, status, notes, applied_at) are never overwritten.
    UpsertResult upsert(const std::vector<Job>& jobs);

    std::vector<Job> query(const JobFilter& filter, int* total = nullptr);
    std::optional<Job> get(const std::string& id);
    bool patch(const std::string& id, const JobPatch& p, std::string* err);
    bool remove(const std::string& id);

    // Marks active, unapplied jobs of `source` whose last_seen is older than
    // `cutoffIso` as inactive. Returns how many rows changed.
    int deactivateStale(const std::string& source, const std::string& cutoffIso);

    Json stats();
    Json facets();

    std::string lastError() const { return lastError_; }

private:
    bool exec(const std::string& sql, std::string* err = nullptr);
    std::optional<Job> getLocked(const std::string& id);  // caller holds mu_

    sqlite3* db_ = nullptr;
    std::mutex mu_;
    std::string lastError_;
};

}  // namespace jf
