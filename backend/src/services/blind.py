import hashlib
import json

from psycopg.errors import UniqueViolation

from src.database import pool
from src.domain.contract import normalize
from src.enums import RunState, TrialState
from src.errors import Problem
from src.models import audit, blind, datasets, runs


def _blind_checksum(rows, fault_ids):
    # Labels are part of the sealed checksum: changing a fault label changes
    # the sample identity even when the measured rows are byte-identical.
    payload = json.dumps(
        {"rows": rows, "fault_ids": sorted(fault_ids)},
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def seal(data, reviewer_id):
    rows = [row.model_dump() for row in data.rows]
    try:
        normalize(rows)
    except ValueError as error:
        raise Problem(422, "invalid_observations", str(error)) from None
    if any(row["baseline"] for row in rows):
        raise Problem(422, "blind_not_incoming", "Blind samples must be incoming closers (baseline=0).")
    identifiers = [row["id"] for row in rows]
    identifier_set = set(identifiers)
    fault_ids = list(dict.fromkeys(data.fault_ids))  # de-duplicate, keep order
    unknown = sorted(set(fault_ids) - identifier_set)
    if unknown:
        raise Problem(422, "fault_label_unknown", "Every fault label must identify a sealed closer.")
    checksum = _blind_checksum(rows, fault_ids)
    with pool.connection() as conn:
        same_checksum = blind.batch_by_checksum(conn, checksum)
        if same_checksum is not None:
            # The physical sample (rows + sealed labels) already exists under
            # another name. Renaming cannot create a fresh blind sample.
            raise Problem(409, "blind_sample_sealed",
                          "These exact closers and fault labels are already sealed under another batch name.")
        item, created = blind.insert_batch(conn, data.name, checksum, rows, fault_ids, reviewer_id)
        if item["checksum"] != checksum:
            raise Problem(409, "blind_name_conflict", "That name already identifies a different sealed batch.")
        if not created:
            return item
        audit.record(conn, reviewer_id, "blind.sealed", item["id"],
                     {"rows": len(rows), "fault_count": len(fault_ids), "checksum": checksum})
    return item


def _batch_detail(conn, item):
    batch = blind.retrieve_batch(conn, item["id"])
    return {**item, "preview": batch["rows"][:5]}


def batch_detail(batch_id):
    with pool.connection() as conn:
        item = blind.retrieve_batch(conn, batch_id)
        if item is None:
            raise Problem(404, "blind_batch_missing", "Sealed blind batch was not found.")
        return _batch_detail(conn, item)


def list_batches(limit, offset):
    with pool.connection() as conn:
        return blind.latest_batches(conn, limit, offset)


def open_trial(candidate_run_id, blind_batch_id, actor_id):
    with pool.connection() as conn:
        run = runs.retrieve(conn, candidate_run_id)
        if run is None:
            raise Problem(404, "run_missing", "Candidate run was not found.")
        if run["created_by"] != actor_id:
            raise Problem(403, "forbidden", "Only the candidate owner may open its blind envelope.")
        if run["state"] != RunState.SUCCEEDED:
            raise Problem(409, "candidate_not_ready", "A candidate must be a succeeded training run.")
        existing = blind.trial_by_candidate(conn, candidate_run_id)
        if existing is not None:
            # Same candidate re-calling open returns its existing occupation;
            # it can never switch to another blind batch.
            return existing, False

        batch = blind.retrieve_batch(conn, blind_batch_id, lock=True)
        if batch is None:
            raise Problem(404, "blind_batch_missing", "Sealed blind batch was not found.")
        occupant = blind.trial_by_checksum(conn, batch["checksum"])
        if occupant is not None:
            raise Problem(409, "blind_sample_occupied",
                          "This physical blind sample is already occupied by another candidate.")

        # Training / blind physical disjointness, checked on actual closer IDs.
        training = datasets.retrieve(conn, run["dataset_id"])
        training_ids = {row["id"] for row in training["rows"]}
        blind_ids = {row["id"] for row in batch["rows"]}
        overlap = sorted(training_ids & blind_ids)
        if overlap:
            raise Problem(422, "training_blind_overlap",
                          "A physical closer cannot be used for both training and blind verification.")

        try:
            trial = blind.insert_trial(conn, candidate_run_id, batch, actor_id)
        except UniqueViolation:
            # Lost a concurrent race on either unique constraint. Nothing was
            # occupied by this caller; surface the precise reason on re-read.
            conn.rollback()
            with pool.connection() as reread:
                other = blind.trial_by_checksum(reread, batch["checksum"])
                mine = blind.trial_by_candidate(reread, candidate_run_id)
            if mine is not None:
                return mine, False
            code = "blind_sample_occupied" if other is not None else "blind_open_conflict"
            raise Problem(409, code,
                          "Another candidate committed first; the blind sample was not occupied for you.") from None
        if trial is None:
            raise Problem(409, "blind_open_conflict",
                          "Another candidate committed first; the blind sample was not occupied for you.")
        audit.record(conn, actor_id, "blind.opened", trial["id"],
                     {"candidate_run_id": str(candidate_run_id),
                      "blind_batch_id": str(batch["id"]),
                      "blind_checksum": batch["checksum"]})
    return trial, True


def trial_detail(trial_id):
    with pool.connection() as conn:
        trial = blind.retrieve_trial(conn, trial_id)
        if trial is None:
            raise Problem(404, "blind_trial_missing", "Blind trial was not found.")
        return trial


def candidate_trial(candidate_run_id):
    with pool.connection() as conn:
        trial = blind.trial_by_candidate(conn, candidate_run_id)
        if trial is None:
            raise Problem(404, "blind_trial_missing", "This candidate has not opened a blind envelope.")
        return trial


def list_trials(limit, offset):
    with pool.connection() as conn:
        return blind.latest_trials(conn, limit, offset)


def readback(trial_id):
    """Full lineage: which locked candidate produced which blind result."""
    with pool.connection() as conn:
        trial = blind.retrieve_trial(conn, trial_id)
        if trial is None:
            raise Problem(404, "blind_trial_missing", "Blind trial was not found.")
        run = runs.retrieve(conn, trial["candidate_run_id"])
        training = datasets.retrieve(conn, run["dataset_id"])
        batch_item = conn.execute(
            "SELECT id, name, checksum, row_count, fault_count, sealed_by, sealed_at "
            "FROM blind_batches WHERE id=%s", (trial["blind_batch_id"],),
        ).fetchone()
    return {
        "trial": trial,
        "candidate": {
            "candidate_run_id": run["id"],
            "training_dataset_id": run["dataset_id"],
            "training_dataset_sha256": training["checksum"],
            "parameters": run["parameters"],
            "run_state": run["state"],
        },
        "blind_batch": batch_item,
    }


def retry_trial(trial_id, actor_id):
    """Recover an interrupted/failed trial without re-occupying the blind sample."""
    with pool.connection() as conn:
        trial = blind.retrieve_trial(conn, trial_id)
        if trial is None:
            raise Problem(404, "blind_trial_missing", "Blind trial was not found.")
        run = runs.retrieve(conn, trial["candidate_run_id"])
        if run["created_by"] != actor_id:
            raise Problem(403, "forbidden", "Only the candidate owner may retry its blind trial.")
        if trial["state"] == TrialState.SUCCEEDED:
            raise Problem(409, "blind_trial_complete", "A completed blind trial cannot be retried.")
        if trial["state"] == TrialState.QUEUED:
            return trial
        reset = blind.reset_trial(conn, trial_id)
        if reset is None:
            raise Problem(409, "blind_trial_busy", "Trial is currently running.")
        audit.record(conn, actor_id, "blind.retried", trial_id,
                     {"blind_checksum": trial["blind_checksum"]})
        return blind.retrieve_trial(conn, trial_id)
