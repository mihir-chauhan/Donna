#pragma once

#include <string>
#include <vector>

#include "json.hpp"

namespace jf {

// Application lifecycle. `applied` on a Job is the simple boolean flag the user
// asked for; `status` carries the finer-grained state and the two are kept
// consistent by Job::normalize().
namespace status {
inline constexpr const char* kNew = "new";
inline constexpr const char* kInterested = "interested";
inline constexpr const char* kApplied = "applied";
inline constexpr const char* kInterviewing = "interviewing";
inline constexpr const char* kOffer = "offer";
inline constexpr const char* kRejected = "rejected";
inline constexpr const char* kSkipped = "skipped";
}  // namespace status

bool isValidStatus(const std::string& s);
std::vector<std::string> allStatuses();

struct Job {
    std::string id;             // stable fingerprint; primary key
    std::string source;         // linkedin | handshake | indeed | manual | import | ...
    std::string externalId;     // board-native id when known
    std::string title;
    std::string company;
    std::string location;
    std::string url;
    std::string remote;         // onsite | hybrid | remote | ""
    std::string employmentType; // internship | full-time | part-time | contract | ""
    std::string salary;
    std::string description;
    std::string postedAt;       // YYYY-MM-DD
    std::string tags;           // comma-separated

    // User-owned fields. Never overwritten by a refresh.
    bool applied = false;
    std::string status = status::kNew;
    std::string appliedAt;
    std::string notes;

    // Bookkeeping.
    std::string firstSeen;
    std::string lastSeen;
    bool active = true;

    // Fills in id/status consistency and trims text fields.
    void normalize();
    // Recomputes `id` from source+externalId, falling back to url, then to
    // company+title+location.
    std::string computeId() const;

    Json toJson() const;
    static Job fromJson(const Json& j);
};

}  // namespace jf
