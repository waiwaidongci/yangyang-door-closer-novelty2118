import csv
import io

from src.database import pool
from src.domain.contract import PRIMARY_OUTPUT, RESOURCE
from src.enums import TrialState, Verdict
from src.errors import Problem
from src.models import blind, reviews, runs


def publication(run_id):
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        review = reviews.retrieve(conn, run_id)
        trial = blind.trial_by_candidate(conn, run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "release_not_approved", "Publication requires reviewer approval.")
    if trial is None or trial["state"] != TrialState.SUCCEEDED:
        raise Problem(409, "blind_verification_missing",
                      "Publication requires a successful blind verification for this candidate.")
    if not trial["report"]["gate"]["release_eligible"]:
        raise Problem(409, "blind_gate_failed",
                      "Blind verification did not flag every confirmed fault for manual retest.")
    return {
        "release_id": run_id,
        "resource": RESOURCE,
        "dataset_id": run["dataset_id"],
        "dataset_sha256": run["report"]["dataset_sha256"],
        "handoff": run["report"]["handoff"],
        "diagnostics": run["report"]["diagnostics"],
        "artifact": run["report"]["artifact"],
        "blind_verification": {
            "trial_id": trial["id"],
            "blind_checksum": trial["blind_checksum"],
            "gate": trial["report"]["gate"],
            "metrics": trial["report"]["metrics"],
            "confirmed_fault_count": trial["report"]["confirmed_fault_count"],
        },
        "review": review,
    }


def render_csv(release):
    artifact = release["artifact"]
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=artifact["columns"])
    writer.writeheader()
    for row in artifact["records"]:
        # Untrusted sample IDs and categories must not become spreadsheet formulas.
        safe = {
            key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
            for key, value in row.items()
        }
        writer.writerow(safe)
    return buffer.getvalue()


def artifact_slice(run_id, mode, limit, offset):
    """Read a release's lineage and matching rows in their published order."""
    release = publication(run_id)
    artifact = release["artifact"]
    rows = artifact["records"]
    if mode == "review":
        rows = [row for row in rows if row["review"]]
    elif mode == "routine":
        rows = [row for row in rows if not row["review"]]
    return release, artifact["columns"], rows, rows[offset:offset + limit]


def view_metadata(release, total, offset):
    return {"run_id": release["release_id"], "dataset_sha256": release["dataset_sha256"],
            "action": release["handoff"]["action"], "total": total, "offset": offset}

def workflow_view(run_id, mode, limit, offset, selecting):
    """Summarize detected patterns and return the requested inspection slice."""
    release, _, rows, page = artifact_slice(run_id, mode, limit, offset)
    if selecting and selecting != PRIMARY_OUTPUT:
        raise Problem(422, "invalid_pattern_field", "Use this workflow's primary pattern or score.")
    all_records = release["artifact"]["records"]
    values = [row[PRIMARY_OUTPUT] for row in all_records if row[PRIMARY_OUTPUT] is not None]
    concentrations = {}
    for row in all_records:
        value = row[PRIMARY_OUTPUT]
        # Integral IDs are group labels. Continuous scores use descriptive summaries.
        if isinstance(value, int) or isinstance(value, str):
            key = str(value)
            group = concentrations.setdefault(key, {"count": 0, "review": 0})
            group["count"] += 1
            group["review"] += int(row["review"])
    summary = None
    if values and not concentrations:
        values.sort()
        middle = len(values) // 2
        median = values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2
        summary = {"minimum": values[0], "median": median, "maximum": values[-1]}
    return {**view_metadata(release, len(rows), offset), "pattern_field": PRIMARY_OUTPUT,
            "groups": concentrations, "score_summary": summary,
            "unscored_count": len(all_records) - len(values),
            "pattern_diagnostics": release["diagnostics"], "items": page}
