"""Create the three local accounts, deterministic observations and a sealed
blind batch once."""
import json

from src.config import settings
from src.database import pool
from src.domain.blind_fixture import sample_blind_rows
from src.domain.contract import SAMPLE_FILE
from src.domain.fixture import sample_rows
from src.enums import Role
from src.models import blind, datasets, users
from src.schemas.blind import BlindBatchInput
from src.schemas.datasets import DatasetInput
from src.security import password_digest
from src.services.blind import _blind_checksum
from src.services.datasets import prepare


BLIND_SAMPLE_FILE = "closer-spring-R9-blind.csv"


def seed():
    if len(settings.demo_password) < 12:
        raise RuntimeError("Set DEMO_PASSWORD before seeding.")
    rows, checksum = prepare(DatasetInput(name=SAMPLE_FILE, rows=sample_rows()))
    blind_rows, fault_ids = sample_blind_rows()
    blind_input = BlindBatchInput(name=BLIND_SAMPLE_FILE, rows=blind_rows, fault_ids=fault_ids)
    blind_rows_dump = [row.model_dump() for row in blind_input.rows]
    blind_checksum = _blind_checksum(blind_rows_dump, fault_ids)
    with pool.connection() as conn:
        for role in Role:
            if users.by_username(conn, role.value) is None:
                users.insert(conn, role.value, role.value, password_digest(settings.demo_password))
        datasets.insert(conn, SAMPLE_FILE, checksum, rows, None)
        reviewer = users.by_username(conn, Role.REVIEWER.value)
        blind.insert_batch(
            conn, BLIND_SAMPLE_FILE, blind_checksum, blind_rows_dump, fault_ids, reviewer["id"],
        )
        return conn.execute(
            "SELECT (SELECT count(*) FROM users) AS users, "
            "(SELECT count(*) FROM datasets) AS datasets, "
            "(SELECT count(*) FROM blind_batches) AS blind_batches"
        ).fetchone()


if __name__ == "__main__":
    pool.open(wait=True)
    try:
        print(json.dumps(seed()))
    finally:
        pool.close()
