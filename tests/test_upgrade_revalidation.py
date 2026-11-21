"""Post-upgrade revalidation of historically balanced jobs.

Before the upgrade is allowed to serve any stored result again, every job
marked "balanced" must be re-checked against the exact two table versions it
was computed from: factor bounds plus every group target of both dimensions.
Jobs that fail are revoked (weights and differences withdrawn, status asks
for a recomputation); jobs that pass keep their original job id.
"""

import sqlite3
import time

from app.main import create_app
from app.service import WeightingService
from fastapi.testclient import TestClient

# Schema of the pre-upgrade application (status CHECK has no 'revoked').
LEGACY_SCHEMA = """
CREATE TABLE respondent_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
    row_count INTEGER NOT NULL, content_hash TEXT NOT NULL);
CREATE TABLE respondent_records (
    version INTEGER NOT NULL, household_id TEXT NOT NULL, district TEXT NOT NULL,
    size_band TEXT NOT NULL, init_weight REAL NOT NULL CHECK (init_weight > 0),
    PRIMARY KEY (version, household_id));
CREATE TABLE target_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
    row_count INTEGER NOT NULL, content_hash TEXT NOT NULL);
CREATE TABLE target_records (
    version INTEGER NOT NULL, dimension TEXT NOT NULL
        CHECK (dimension IN ('district','size_band')),
    group_name TEXT NOT NULL, target_count REAL NOT NULL CHECK (target_count >= 0),
    PRIMARY KEY (version, dimension, group_name));
CREATE TABLE current_versions (table_name TEXT PRIMARY KEY
    CHECK (table_name IN ('respondents','targets')), version INTEGER NOT NULL);
CREATE TABLE weighting_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, respondent_version INTEGER NOT NULL,
    target_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running','balanced','unbalanced','failed')),
    is_balanced INTEGER, objective_gap REAL, error_reason TEXT,
    created_at TEXT NOT NULL, finished_at TEXT);
CREATE TABLE weight_results (job_id INTEGER NOT NULL, household_id TEXT NOT NULL,
    weight REAL NOT NULL, PRIMARY KEY (job_id, household_id));
CREATE TABLE diff_results (job_id INTEGER NOT NULL, dimension TEXT NOT NULL,
    group_name TEXT NOT NULL, weighted REAL NOT NULL, target_count REAL NOT NULL,
    difference REAL NOT NULL, PRIMARY KEY (job_id, dimension, group_name));
"""


def _build_legacy_db(path, *, target, saved_weight, job_id=1):
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO respondent_versions VALUES (1,'t',1,'h1')")
    conn.execute(
        "INSERT INTO respondent_records VALUES (1,'H1','D1','S1',1.0)"
    )
    conn.execute("INSERT INTO target_versions VALUES (1,'t',2,'h2')")
    conn.execute(
        "INSERT INTO target_records VALUES (1,'district','D1',?)", (target,)
    )
    conn.execute(
        "INSERT INTO target_records VALUES (1,'size_band','S1',?)", (target,)
    )
    conn.execute("INSERT INTO current_versions VALUES ('respondents',1)")
    conn.execute("INSERT INTO current_versions VALUES ('targets',1)")
    conn.execute(
        "INSERT INTO weighting_jobs "
        "(id, respondent_version, target_version, status, is_balanced, "
        "objective_gap, error_reason, created_at, finished_at) "
        "VALUES (?,1,1,'balanced',1,1.1e-5,NULL,'t','t')",
        (job_id,),
    )
    conn.execute(
        "INSERT INTO weight_results VALUES (?,'H1',?)", (job_id, saved_weight)
    )
    conn.commit()
    conn.close()


def _client_for(path):
    service = WeightingService(db_path=path)
    return TestClient(create_app(service=service))


def _wait_finished(client, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get("/weighting/status").json()
        if body["status"] not in ("running", "pending", "missing"):
            return body
        time.sleep(0.05)
    raise AssertionError("weighting did not finish in time")


def test_legacy_false_balanced_job_is_revoked(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    # Pre-upgrade bug: target 2.000005 unreachable under the 2x cap, yet the
    # job was stored as balanced with weight 2.0.
    _build_legacy_db(db_path, target=2.000005, saved_weight=2.0)

    client = _client_for(db_path)
    status = client.get("/weighting/status").json()
    assert status["status"] == "revoked"
    assert status["job_id"] == 1
    assert "重新" in status["message"]

    for path in ("/weighting/weights", "/weighting/differences"):
        resp = client.get(path)
        assert resp.status_code == 409
        assert resp.json()["error"] == "result_revoked"
        assert resp.json()["details"]["respondent_version"] == 1


def test_revocation_persists_across_restarts(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    _build_legacy_db(db_path, target=2.000005, saved_weight=2.0)
    _client_for(db_path)
    # A second process opening the same DB must not undo the decision.
    client = _client_for(db_path)
    assert client.get("/weighting/status").json()["status"] == "revoked"


def test_revoked_job_can_be_recomputed_from_current_tables(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    _build_legacy_db(db_path, target=2.000005, saved_weight=2.0)
    client = _client_for(db_path)

    resp = client.post("/weighting/jobs")
    assert resp.status_code == 200
    final = _wait_finished(client)
    assert final["status"] == "unbalanced"

    # Weights stay withheld; only the best-feasible group differences are out.
    assert client.get("/weighting/weights").status_code == 409
    diffs = client.get("/weighting/differences").json()
    assert diffs["status"] == "unbalanced"
    assert len(diffs["differences"]) == 2
    for row in diffs["differences"]:
        assert abs(row["difference"] - (-5e-6)) < 1e-7


def test_legacy_valid_balanced_job_keeps_original_job_id(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    # Target exactly reachable at the 2x upper bound; stored weights satisfy
    # both bounds and every group target.
    _build_legacy_db(db_path, target=2.0, saved_weight=2.0, job_id=7)

    client = _client_for(db_path)
    status = client.get("/weighting/status").json()
    assert status["status"] == "balanced"
    assert status["job_id"] == 7

    weights = client.get("/weighting/weights").json()
    assert weights["job_id"] == 7
    assert weights["weights"] == [{"household_id": "H1", "weight": 2.0}]

    diffs = client.get("/weighting/differences").json()
    assert diffs["job_id"] == 7
    assert all(abs(d["difference"]) < 1e-7 for d in diffs["differences"])


def test_replacement_after_upgrade_still_stops_old_supply(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    _build_legacy_db(db_path, target=2.0, saved_weight=2.0)
    client = _client_for(db_path)
    assert client.get("/weighting/status").json()["status"] == "balanced"

    resp = client.post(
        "/tables/respondents",
        json={"records": [
            {"household_id": "N1", "district": "D1", "size_band": "S1",
             "init_weight": 1.0}
        ]},
    )
    assert resp.status_code == 200
    status = client.get("/weighting/status").json()
    assert status["status"] == "pending"
    assert status["respondent_version"] == 2
    for path in ("/weighting/weights", "/weighting/differences"):
        resp = client.get(path)
        assert resp.status_code == 409
        assert resp.json()["error"] == "not_ready"


def test_legacy_bounds_violation_is_revoked(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    # Saved weight 2.5 exceeds the 2x upper bound of the initial weight 1.0.
    _build_legacy_db(db_path, target=2.5, saved_weight=2.5)
    client = _client_for(db_path)
    status = client.get("/weighting/status").json()
    assert status["status"] == "revoked"
    assert "上下限" in (status["error_reason"] or "")
