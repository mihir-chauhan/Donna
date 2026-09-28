#include "job.hpp"

#include <algorithm>

#include "util.hpp"

namespace jf {

bool isValidStatus(const std::string& s) {
    const std::vector<std::string> all = allStatuses();
    return std::find(all.begin(), all.end(), s) != all.end();
}

std::vector<std::string> allStatuses() {
    return {status::kNew,   status::kInterested,   status::kApplied, status::kInterviewing,
            status::kOffer, status::kRejected, status::kSkipped};
}

std::string Job::computeId() const {
    if (!source.empty() && !externalId.empty()) return fingerprint(toLower(source) + "|" + externalId);
    if (!url.empty()) {
        // Strip the query string so tracking params don't create duplicates.
        std::string canonical = url.substr(0, url.find('?'));
        return fingerprint(toLower(canonical));
    }
    return fingerprint(toLower(collapseWhitespace(company + "|" + title + "|" + location)));
}

void Job::normalize() {
    title = collapseWhitespace(title);
    company = collapseWhitespace(company);
    location = collapseWhitespace(location);
    url = trim(url);
    source = toLower(trim(source));
    externalId = trim(externalId);
    remote = toLower(trim(remote));
    employmentType = toLower(trim(employmentType));
    salary = collapseWhitespace(salary);
    tags = collapseWhitespace(tags);
    postedAt = normalizeDate(postedAt);
    if (source.empty()) source = "manual";
    if (!isValidStatus(status)) status = status::kNew;

    // Keep the boolean flag and the richer status in agreement.
    const bool statusImpliesApplied = status == status::kApplied || status == status::kInterviewing ||
                                      status == status::kOffer;
    if (statusImpliesApplied) applied = true;
    if (applied && !statusImpliesApplied && status != status::kRejected) status = status::kApplied;
    if (applied && appliedAt.empty()) appliedAt = todayDate();
    if (!applied) appliedAt.clear();

    if (id.empty()) id = computeId();
    if (firstSeen.empty()) firstSeen = nowIso8601();
    if (lastSeen.empty()) lastSeen = firstSeen;
}

Json Job::toJson() const {
    Json j = Json::object();
    j.set("id", id);
    j.set("source", source);
    j.set("external_id", externalId);
    j.set("title", title);
    j.set("company", company);
    j.set("location", location);
    j.set("url", url);
    j.set("remote", remote);
    j.set("employment_type", employmentType);
    j.set("salary", salary);
    j.set("description", description);
    j.set("posted_at", postedAt);
    j.set("tags", tags);
    j.set("applied", applied);
    j.set("status", status);
    j.set("applied_at", appliedAt);
    j.set("notes", notes);
    j.set("first_seen", firstSeen);
    j.set("last_seen", lastSeen);
    j.set("active", active);
    return j;
}

Job Job::fromJson(const Json& j) {
    Job job;
    job.id = j["id"].asString();
    job.source = j["source"].asString();
    // Accept both snake_case and camelCase from clients / bookmarklet payloads.
    job.externalId = j.has("external_id") ? j["external_id"].asString() : j["externalId"].asString();
    job.title = j["title"].asString();
    job.company = j["company"].asString();
    job.location = j["location"].asString();
    job.url = j["url"].asString();
    job.remote = j["remote"].asString();
    job.employmentType = j.has("employment_type") ? j["employment_type"].asString() : j["employmentType"].asString();
    job.salary = j["salary"].asString();
    job.description = j["description"].asString();
    job.postedAt = j.has("posted_at") ? j["posted_at"].asString() : j["postedAt"].asString();
    if (j["tags"].isArray()) {
        std::string joined;
        for (const Json& t : j["tags"].items()) {
            if (!joined.empty()) joined += ", ";
            joined += t.asString();
        }
        job.tags = joined;
    } else {
        job.tags = j["tags"].asString();
    }
    job.applied = j["applied"].asBool(false);
    if (j.has("status")) job.status = j["status"].asString(status::kNew);
    job.appliedAt = j.has("applied_at") ? j["applied_at"].asString() : j["appliedAt"].asString();
    job.notes = j["notes"].asString();
    if (j.has("active")) job.active = j["active"].asBool(true);
    return job;
}

}  // namespace jf
