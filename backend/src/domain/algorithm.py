"""Learn a door-closing novelty envelope from commissioned bench devices."""
import numpy as np
from sklearn.metrics import pairwise_distances_argmin_min
from sklearn.preprocessing import RobustScaler
from sklearn.svm import OneClassSVM

from src.domain.numeric import matrix, number


CHANNELS = ("closing_ms", "rebound_deg", "latch_force_n")


def _reference_indices(rows):
    return np.array(sorted(
        (i for i, row in enumerate(rows) if row["baseline"]),
        key=lambda i: rows[i]["id"],
    ), dtype=int)


def fit_envelope(rows, params):
    """Fit the deterministic envelope once; reused for training and blind runs."""
    bench = matrix(rows, CHANNELS)
    reference = _reference_indices(rows)
    if len(reference) < 25:
        raise ValueError("At least 25 reference closers are required.")
    calibration_mask = np.arange(len(reference)) % 5 != 0
    fit = reference[calibration_mask]
    control = reference[~calibration_mask]
    if len(np.unique(bench[fit], axis=0)) < 8:
        raise ValueError("Reference closers have insufficient distinct measurements.")

    scale = RobustScaler().fit(bench[fit])
    transformed = scale.transform(bench)
    gamma = 1 / (4 * len(CHANNELS))
    model = OneClassSVM(kernel="rbf", nu=params.nu, gamma=gamma, max_iter=12_000).fit(transformed[fit])
    if model.fit_status_ != 0:
        raise ValueError("The reference envelope did not converge. Check the reference closer bench data.")
    controls = model.decision_function(transformed[control])
    return {
        "rows": rows,
        "bench": bench,
        "transformed": transformed,
        "scale": scale,
        "model": model,
        "fit": fit,
        "control": control,
        "controls": controls,
        "gamma": gamma,
    }


def _inspection_indices(rows):
    return np.array([i for i, row in enumerate(rows) if not row["baseline"]], dtype=int)


def score_inspection(envelope, rows):
    """Score non-baseline closers against an already fitted envelope."""
    bench = matrix(rows, CHANNELS)
    transformed = envelope["scale"].transform(bench)
    inspection = _inspection_indices(rows)
    if len(inspection) < 1:
        raise ValueError("At least one incoming closer is required.")
    model = envelope["model"]
    test = model.decision_function(transformed[inspection])
    nearest, distances = pairwise_distances_argmin_min(transformed[inspection], model.support_vectors_)
    support = envelope["fit"][model.support_]
    training_rows = envelope["rows"]
    return [
        {"id": rows[index]["id"], "novelty_margin": number(margin),
         "reference_closer_id": training_rows[support[anchor]]["id"],
         "reference_scaled_distance": number(distance),
         "bench_decision": "manual_retest" if margin < 0 else "inside_reference",
         "review": bool(margin < 0)}
        for index, margin, anchor, distance in zip(inspection, test, nearest, distances)
    ]


def evaluate(rows, params):
    inspection = _inspection_indices(rows)
    if len(inspection) < 3:
        raise ValueError("At least three incoming closers are required.")
    envelope = fit_envelope(rows, params)
    records = score_inspection(envelope, rows)
    return {
        "metrics": {
            "reference_acceptance": number(np.mean(envelope["controls"] >= 0)),
            "incoming_review_fraction": number(np.mean([row["review"] for row in records])),
            "support_vector_count": len(envelope["fit"][envelope["model"].support_]),
        },
        "diagnostics": {
            "commissioned_training_count": len(envelope["fit"]),
            "reference_control_count": len(envelope["control"]),
            "reference_control_margin": [number(value) for value in envelope["controls"]],
            "validation_plan": "deterministic one-in-five holdout sorted by reference closer ID",
            "gamma": envelope["gamma"],
            "reference_medians": dict(zip(CHANNELS, map(number, envelope["scale"].center_))),
            "reference_iqrs": dict(zip(CHANNELS, map(number, envelope["scale"].scale_))),
        },
        "records": records,
    }
