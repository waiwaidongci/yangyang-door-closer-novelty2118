import json
import logging

from src.database import pool
from src.domain import algorithm, blind, decision
from src.domain.contract import Parameters
from src.models import audit, blind as blind_model, datasets, runs


logger = logging.getLogger(__name__)


def process_one():
    with pool.connection() as conn:
        job = runs.claim(conn)
        if job is None:
            return process_blind_one()
        dataset = datasets.retrieve(conn, job["dataset_id"])
    report = None
    failure = None
    try:
        parameters = Parameters.model_validate(job["parameters"])
        result = algorithm.evaluate(dataset["rows"], parameters)
        records = result["records"]
        if not records or any(set(record) != set(records[0]) for record in records):
            raise ValueError("Calculation returned inconsistent output rows.")
        report = {
            "dataset_sha256": dataset["checksum"],
            "observations": dataset["row_count"],
            "metrics": result["metrics"],
            "diagnostics": result["diagnostics"],
            "handoff": decision.handoff(result),
            "artifact": {"columns": list(records[0]), "records": records},
        }
        json.dumps(report, allow_nan=False)
    except ValueError as error:
        failure = str(error)[:300]
        report = None
    except Exception:
        logger.exception("Run %s failed", job["id"])
        failure = "Calculation failed. Review the runtime log and submit a new run."
        report = None
    with pool.connection() as conn:
        saved = runs.finish(conn, job["id"], job["claim_token"], report, failure)
        if saved:
            audit.record(conn, job["created_by"], "run.failed" if failure else "run.succeeded", job["id"], {"attempt": job["attempts"]})
    return True


def process_blind_one():
    with pool.connection() as conn:
        job = blind_model.claim_trial(conn)
        if job is None:
            return False
        run = runs.retrieve(conn, job["candidate_run_id"])
        training = datasets.retrieve(conn, run["dataset_id"])
        batch = blind_model.retrieve_batch(conn, job["blind_batch_id"])
    report = None
    failure = None
    try:
        parameters = Parameters.model_validate(run["parameters"])
        result = blind.score_blind(
            training["rows"], parameters, batch["rows"], batch["fault_ids"],
        )
        report = {
            "candidate_run_id": str(run["id"]),
            "training_dataset_sha256": training["checksum"],
            "blind_batch_id": str(batch["id"]),
            "blind_checksum": batch["checksum"],
            **result,
        }
        json.dumps(report, allow_nan=False)
    except ValueError as error:
        failure = str(error)[:300]
    except Exception:
        logger.exception("Blind trial %s failed", job["id"])
        failure = "Blind verification failed. Review the runtime log and retry the trial."
    with pool.connection() as conn:
        saved = blind_model.finish_trial(conn, job["id"], job["claim_token"], report, failure)
        if saved:
            audit.record(
                conn, job["created_by"],
                "blind.failed" if failure else "blind.succeeded", job["id"],
                {"attempt": job["attempts"], "passed": None if failure else report["gate"]["passed"]},
            )
    return True
