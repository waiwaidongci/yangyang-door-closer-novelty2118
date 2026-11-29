"""Deterministic sealed blind observations for the documented workflow.

Five of the forty incoming closers carry confirmed faults injected outside the
reference envelope. The reviewer seals labels before any candidate opens them.
"""
import numpy as np


FAULT_SLOTS = (3, 11, 19, 27, 35)


def sample_blind_rows():
    rng = np.random.default_rng(811)
    rows = []
    for i in range(40):
        spring_shift = rng.normal(0, 1)
        closing = 5230 + 350 * spring_shift + rng.normal(0, 105)
        rebound = max(0.05, 2.15 - 0.52 * spring_shift + rng.normal(0, 0.31))
        force = 33.0 + 2.2 * spring_shift + rng.normal(0, 1.10)
        if i in FAULT_SLOTS:
            closing += rng.uniform(1500, 2300)
            rebound += rng.uniform(4.5, 7.0)
        rows.append({
            "id": f"blind-close-{i + 1:03d}",
            "closing_ms": round(float(closing), 3),
            "rebound_deg": round(float(rebound), 3),
            "latch_force_n": round(float(force), 3),
            "baseline": 0,
        })
    fault_ids = [rows[slot]["id"] for slot in FAULT_SLOTS]
    return rows, fault_ids
