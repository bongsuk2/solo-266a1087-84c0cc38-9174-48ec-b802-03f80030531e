"""End-to-end API regression for the reported false-balanced batch."""

import time


def _wait_finished(client, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get("/weighting/status").json()
        if body["status"] not in ("running", "pending", "missing"):
            return body
        time.sleep(0.05)
    raise AssertionError("weighting did not finish in time")


def test_single_household_unreachable_target_serves_no_weights(client):
    # The exact scenario from the bug report: one household, initial weight
    # 1, both dimension targets 2.000005 while the 2x factor caps the weight
    # at 2.  The old flat 1e-5 tolerance reported "balanced" and handed out
    # weights that never hit the targets.
    roster = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
    ]
    targets = [
        {"dimension": "district", "group_name": "D1",
         "target_count": 2.000005},
        {"dimension": "size_band", "group_name": "S1",
         "target_count": 2.000005},
    ]
    assert client.post(
        "/tables/respondents", json={"records": roster}
    ).status_code == 200
    assert client.post(
        "/tables/targets", json={"records": targets}
    ).status_code == 200

    assert client.post("/weighting/jobs").status_code == 200
    final = _wait_finished(client)
    assert final["status"] == "unbalanced"
    assert final["objective_gap"] > 0

    weights = client.get("/weighting/weights")
    assert weights.status_code == 409
    assert weights.json()["error"] == "result_unavailable"

    diffs = client.get("/weighting/differences").json()
    assert diffs["status"] == "unbalanced"
    assert len(diffs["differences"]) == 2
    for row in diffs["differences"]:
        # Best feasible weighted count is the 2x upper bound.
        assert abs(row["weighted_count"] - 2.0) < 1e-7
        assert abs(row["difference"] - (-5e-6)) < 1e-7
        assert (
            abs((row["weighted_count"] - row["target_count"])
                - row["difference"])
            < 1e-12
        )


def test_single_household_exact_target_still_balanced(client):
    roster = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
    ]
    targets = [
        {"dimension": "district", "group_name": "D1", "target_count": 2.0},
        {"dimension": "size_band", "group_name": "S1", "target_count": 2.0},
    ]
    client.post("/tables/respondents", json={"records": roster})
    client.post("/tables/targets", json={"records": targets})
    client.post("/weighting/jobs")
    final = _wait_finished(client)
    assert final["status"] == "balanced"

    weights = client.get("/weighting/weights").json()
    assert weights["total_count"] == 1
    assert abs(weights["weights"][0]["weight"] - 2.0) < 1e-7

    diffs = client.get("/weighting/differences").json()
    assert diffs["is_balanced"] is True
    assert all(abs(d["difference"]) < 1e-7 for d in diffs["differences"])


def test_mixed_magnitude_six_decimal_inputs_balance(client):
    # Micro and million magnitude households in one batch: every target is
    # reachable within the 0.5x..2x factor box, so strict per-group checking
    # must still declare the batch balanced.
    roster = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 0.000001},
        {"household_id": "H2", "district": "D1", "size_band": "S2",
         "init_weight": 1000000.0},
    ]
    targets = [
        {"dimension": "district", "group_name": "D1",
         "target_count": 1000000.000002},
        {"dimension": "size_band", "group_name": "S1",
         "target_count": 0.000002},
        {"dimension": "size_band", "group_name": "S2",
         "target_count": 1000000.0},
    ]
    assert client.post(
        "/tables/respondents", json={"records": roster}
    ).status_code == 200
    assert client.post(
        "/tables/targets", json={"records": targets}
    ).status_code == 200
    client.post("/weighting/jobs")
    final = _wait_finished(client)
    assert final["status"] == "balanced"

    body = client.get("/weighting/weights").json()
    by_id = {r["household_id"]: r["weight"] for r in body["weights"]}
    for hh in roster:
        weight = by_id[hh["household_id"]]
        assert (
            0.5 * hh["init_weight"] - 1e-12
            <= weight
            <= 2.0 * hh["init_weight"] + 1e-6
        )
