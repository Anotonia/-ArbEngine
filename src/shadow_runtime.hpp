#pragma once

#include "shadow_types.hpp"

#include <iosfwd>
#include <optional>
#include <string_view>
#include <unordered_map>

namespace arb::live {

enum class ShadowMode { live, replay, stress };
enum class CapturePath { poll, websocket_hint, backfill };
enum class DataEvidence { unclassified, loopback_fixture, endpoint_snapshot };
struct ShadowDecision;
std::string_view evidence_label(DataEvidence evidence);

struct ArchivedSnapshot {
    Snapshot snapshot;
    DataEvidence evidence;
};

// The caller owns the streams. An archive contains only distinct admitted snapshots.
class ShadowSession {
public:
    ShadowSession(const LiveConfig& config, ShadowMode mode, std::ostream& evidence,
                  std::ostream* archive = nullptr,
                  DataEvidence data_evidence = DataEvidence::unclassified);

    // Returns false for an exact live duplicate. Invalid input makes the session sticky-halted.
    bool ingest(Snapshot snapshot, std::optional<DataEvidence> archived_evidence = std::nullopt,
                CapturePath capture_path = CapturePath::poll, ShadowDecision* decision_out = nullptr,
                QuoteWork* work_out = nullptr);
    const Snapshot& last_snapshot() const { return previous_.value(); }
    bool halted() const noexcept { return halted_; }

private:
    void validate_and_order(Snapshot& snapshot) const;
    bool check_continuity(const Snapshot& snapshot) const;
    void seed_engine(const Snapshot& snapshot);

    LiveConfig config_;
    ShadowMode mode_;
    std::ostream& evidence_;
    std::ostream* archive_;
    DataEvidence data_evidence_;
    std::unordered_map<std::string, std::size_t> pool_indices_;
    std::optional<Snapshot> previous_;
    std::optional<Engine> engine_;
    U engine_sequence_ = 0;
    bool halted_ = false;
};

std::optional<ArchivedSnapshot> read_snapshot(std::istream& archive);
void write_shadow_failure(std::ostream& evidence, ShadowMode mode, std::string_view reason);

}  // namespace arb::live
