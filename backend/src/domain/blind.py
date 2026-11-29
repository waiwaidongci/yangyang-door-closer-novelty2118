"""Blind verification of a locked candidate against a sealed fault batch."""
import numpy as np

from src.domain import algorithm, decision
from src.domain.numeric import number


def score_blind(training_rows, params, blind_rows, fault_ids):
    """Re-fit the candidate's deterministic envelope, then score the blind batch.

    Labels are only read here, inside the worker, after the trial has occupied
    the sealed batch. Nothing about the labels influences the fitted envelope.
    """
    envelope = algorithm.fit_envelope(training_rows, params)
    records = algorithm.score_inspection(envelope, blind_rows)
    faults = set(fault_ids)
    blind_ids = [row["id"] for row in blind_rows]
    missing = sorted(faults - set(blind_ids))
    if missing:
        raise ValueError(f"Sealed fault labels reference unknown closers: {', '.join(missing[:5])}.")
    judged = {
        row["id"]: {"verdict": "manual_retest" if row["review"] else "inside_reference",
                    "novelty_margin": row["novelty_margin"],
                    "confirmed_fault": row["id"] in faults}
        for row in records
    }
    true_faults = faults
    flagged = {row["id"] for row in records if row["review"]}
    # The release rule: every confirmed fault must be sent to manual retest.
    missed_faults = sorted(true_faults - flagged)
    false_alarms = sorted(flagged - true_faults)
    passed = not missed_faults
    reference_acceptance = number(np.mean(envelope["controls"] >= 0))
    threshold_met = reference_acceptance >= decision.RULE["threshold"]
    return {
        "blind_row_count": len(records),
        "confirmed_fault_count": len(true_faults),
        "flagged_count": len(flagged),
        "metrics": {
            "reference_acceptance": reference_acceptance,
            "handoff_threshold": decision.RULE["threshold"],
            "handoff_threshold_met": threshold_met,
            "fault_recall": number(len(true_faults & flagged) / len(true_faults)),
            "false_alarm_count": len(false_alarms),
        },
        "gate": {
            "rule": "all_confirmed_faults_flagged_manual_retest",
            "passed": passed,
            "missed_fault_ids": missed_faults,
            "false_alarm_ids": false_alarms,
            "release_eligible": passed and threshold_met,
        },
        "records": [
            {"id": label_id, **judged[label_id]} for label_id in blind_ids
        ],
    }
