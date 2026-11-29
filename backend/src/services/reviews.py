from src.database import pool
from src.enums import RunState, TrialState, Verdict
from src.errors import Problem
from src.models import audit, blind, reviews, runs


def read(run_id):
    with pool.connection() as conn:
        review = reviews.retrieve(conn, run_id)
    if review is None:
        raise Problem(404, "review_missing", "The run has no final review.")
    return review


def decide(run_id, actor_id, data):
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id, lock=True)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        existing = reviews.retrieve(conn, run_id)
        if existing is not None:
            if existing["verdict"] == data.verdict and existing["note"] == data.note:
                return existing
            raise Problem(409, "review_finalized", "This run already has a final review.")
        if run["state"] != RunState.SUCCEEDED:
            raise Problem(409, "run_not_complete", "Review requires a successful run.")
        if data.verdict == Verdict.APPROVE and not run["report"]["handoff"]["eligible"]:
            raise Problem(409, "gate_not_met", "The reported value did not meet the handoff rule.")
        if data.verdict == Verdict.APPROVE:
            trial = blind.trial_by_candidate(conn, run_id)
            if trial is None or trial["state"] != TrialState.SUCCEEDED:
                raise Problem(409, "blind_verification_missing",
                              "Release requires a successful blind verification for this candidate.")
            if not trial["report"]["gate"]["release_eligible"]:
                raise Problem(409, "blind_gate_failed",
                              "Blind verification did not flag every confirmed fault for manual retest.")
        review = reviews.create(conn, run_id, actor_id, data)
        audit.record(conn, actor_id, "review.finalized", run_id, {"verdict": data.verdict.value})
        return review
