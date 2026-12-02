"""Tests for the two-order splicing pickup allocation rules.

These tests exercise the pure domain engine against the deterministic S12
fixture (the same rows seeded as ``xianyue-paperfold-S12.csv``) and the
idempotent picking ledger. They need no PostgreSQL or Redis.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from src.domain.algorithm import evaluate
from src.domain.contract import Parameters
from src.domain.decision import RULE
from src.domain.fixture import sample_rows
from src.domain.pickup import (
    GATE_THRESHOLD,
    PickupError,
    PickupLedger,
    PieceAlreadyIssued,
    batch_sha256,
    check_configuration,
    recluster,
    run_pickup,
    validate_register,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTER_PATH = REPO_ROOT / "pickup" / "scenario_orders.json"
SCRIPT_PATH = REPO_ROOT / "backend" / "scripts" / "pickup_readback.py"

ROWS = sample_rows()
CANONICAL_REGISTER = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
# The deterministic repaired answer produced by the canonical register.
CANONICAL_ANSWER = {
    "LY-20261202-01": {"XY-1": "xy-fold-001", "XY-2": "xy-fold-104"},
    "LY-20261202-02": {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"},
}


def _register(orders, **extra):
    payload = {"batch_file": "xianyue-paperfold-S12.csv",
              "approved_parameters": {"xi": 0.07}, "gate_threshold": 0.7,
              "candidate_scope": "original_fit_group", "orders": orders}
    payload.update(extra)
    return payload


def _order(oid, seq, pair, original, collected=None, at=None):
    return {
        "order_id": oid, "sequence": seq, "registered_at": at or f"2026-12-02T08:40:0{seq}+08:00",
        "series_pair": pair, "original_picks": original,
        "already_collected": collected or {},
    }


# ---------------------------------------------------------------------------
# Approved parameter / pipeline fidelity
# ---------------------------------------------------------------------------


def test_approved_gate_matches_reviewer_rule_and_demo_passes():
    assert RULE["metric"] == "holdout_supported_share"
    assert RULE["threshold"] == 0.70
    assert GATE_THRESHOLD == 0.70
    result = evaluate(ROWS, Parameters())
    assert result["metrics"]["holdout_supported_share"] >= 0.70
    assert result["metrics"]["extracted_families"] >= 2


def test_recluster_without_removal_is_the_approved_pipeline():
    approved = evaluate(ROWS, Parameters())
    replay = recluster(ROWS, (), xi=0.07)
    approved_family = {r["id"]: r["fold_family"] for r in approved["records"]}
    replay_family = {pid: info["fold_family"] for pid, info in replay["assignment"].items()}
    assert replay_family == approved_family
    assert replay["holdout_supported_share_raw"] == pytest.approx(
        approved["metrics"]["holdout_supported_share"], abs=1e-12)
    assert replay["extracted_families"] == approved["metrics"]["extracted_families"]
    assert batch_sha256(ROWS) == (
        "a0971042fafb5e7385edcec5fdb0ca126a41b9b0cbb641b7a0bedfe18fed8cee"
    )


# ---------------------------------------------------------------------------
# Canonical two-order scenario: original fails, joint repair issues both
# ---------------------------------------------------------------------------


def test_canonical_register_repairs_and_issues_both_orders():
    report = run_pickup(ROWS, CANONICAL_REGISTER)
    resolution = report["resolution"]

    assert resolution["mode"] == "repaired_joint"
    assert resolution["assignment"] == CANONICAL_ANSWER
    assert sorted(resolution["assignment"]) == ["LY-20261202-01", "LY-20261202-02"]

    # Locked 已领 pieces are exactly the register's collected pieces and never moved.
    for order in report["orders"]:
        for series, pid in order["already_collected"].items():
            assert resolution["assignment"][order["order_id"]][series] == pid

    check = resolution["check"]
    assert check["qualified"] is True
    assert check["gate_passed"] is True
    assert check["gate_observed"] >= 0.70
    assert check["duplicate_pieces"] == []
    assert {pc["order_id"]: pc["same_family"] for pc in check["pair_checks"]} == {
        "LY-20261202-01": True, "LY-20261202-02": True}
    families = {pc["order_id"]: (pc["family_a"], pc["family_b"]) for pc in check["pair_checks"]}
    assert families == {
        "LY-20261202-01": ("F3", "F3"),
        "LY-20261202-02": ("F1", "F1"),
    }

    # Every issued piece is an original fitting-group sample and the four ids are unique.
    rc = check["recluster"]
    reference = set(rc["reference_ids"])
    issued = [pid for picks in CANONICAL_ANSWER.values() for pid in picks.values()]
    assert len(set(issued)) == 4
    assert all(pid in reference for pid in issued)
    assert rc["removed_ids"] == sorted(issued)
    assert rc["fit_rows_after_removal"] == rc["reference_rows"] - 4
    assert rc["holdout_removed_ids"] == []

    # The original combined configuration genuinely failed and triggered repair.
    original = report["original_configuration"]
    assert original["qualified"] is False
    assert any("duplicate_paper_pattern" in reason for reason in original["reasons"])
    assert any("not same family" in reason for reason in original["reasons"])

    stats = resolution["search"]
    assert stats["candidate_scope"] == "original_fit_group"
    assert stats["combinations_evaluated"] == 576
    assert stats["feasible_configurations"] == 46


def test_already_valid_original_configuration_is_accepted_without_search():
    register = _register([
        _order("O1", 1, ["XY-1", "XY-2"],
               {"XY-1": "xy-fold-001", "XY-2": "xy-fold-104"}),
        _order("O2", 2, ["XY-2", "XY-3"],
               {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ])
    report = run_pickup(ROWS, register)
    assert report["resolution"]["mode"] == "original_accepted"
    assert report["resolution"]["assignment"] == {
        "O1": {"XY-1": "xy-fold-001", "XY-2": "xy-fold-104"},
        "O2": {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"},
    }
    assert report["resolution"]["search"] is None
    assert report["resolution"]["check"]["qualified"] is True


# ---------------------------------------------------------------------------
# Registration-order fallback when both orders cannot be issued together
# ---------------------------------------------------------------------------


def test_priority_fallback_issues_only_qualified_earlier_order():
    # Both slots of each order are already collected (locked). O1's pair sits in
    # F3 after removal; O2's locked pair straddles F1/F3, so the joint
    # configuration has no feasible repair. The priority fallback must still
    # issue registration rank 1 and defer rank 2.
    register = _register([
        _order("LY-PRIO-1", 1, ["XY-1", "XY-2"],
               {"XY-1": "xy-fold-001", "XY-2": "xy-fold-104"},
               collected={"XY-1": "xy-fold-001", "XY-2": "xy-fold-104"}),
        _order("LY-PRIO-2", 2, ["XY-2", "XY-3"],
               {"XY-2": "xy-fold-032", "XY-3": "xy-fold-003"},
               collected={"XY-2": "xy-fold-032", "XY-3": "xy-fold-003"}),
    ])
    report = run_pickup(ROWS, register)
    resolution = report["resolution"]
    assert resolution["mode"] == "priority_partial"
    assert list(resolution["assignment"]) == ["LY-PRIO-1"]

    priority = resolution["priority"]
    by_id = {o["order_id"]: o for o in priority["outcomes"]}
    assert by_id["LY-PRIO-1"]["status"] == "issued"
    assert by_id["LY-PRIO-1"]["pair_check"]["same_family"] is True
    assert by_id["LY-PRIO-2"]["status"] == "deferred"
    assert priority["issued_order_ids"] == ["LY-PRIO-1"]
    assert priority["deferred_order_ids"] == ["LY-PRIO-2"]
    # All four physical patterns are distinct and each is deducted at most once.
    assert priority["deducted_piece_ids"] == sorted(
        ["xy-fold-001", "xy-fold-104", "xy-fold-032", "xy-fold-003"])


# ---------------------------------------------------------------------------
# Register contract validation
# ---------------------------------------------------------------------------


def test_register_validation_rejects_bad_orders():
    good = [
        _order("O1", 1, ["XY-1", "XY-2"], {"XY-1": "xy-fold-001", "XY-2": "xy-fold-008"}),
        _order("O2", 2, ["XY-2", "XY-3"], {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ]

    def expect_error(orders, **extra):
        with pytest.raises(PickupError):
            validate_register(ROWS, _register(orders, **extra))

    expect_error(good[:1])  # exactly two orders
    expect_error([
        _order("O1", 1, ["XY-1", "XY-1"], {"XY-1": "xy-fold-001"}),
        _order("O2", 2, ["XY-2", "XY-3"], {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ])  # two reported series must differ
    expect_error([
        _order("O1", 1, ["XY-1", "XY-2"], {"XY-1": "xy-fold-999", "XY-2": "xy-fold-008"}),
        _order("O2", 2, ["XY-2", "XY-3"], {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ])  # unknown piece id
    expect_error([
        _order("O1", 1, ["XY-1", "XY-2"], {"XY-1": "xy-fold-008", "XY-2": "xy-fold-001"}),
        _order("O2", 2, ["XY-2", "XY-3"], {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ])  # piece series does not match requested series
    expect_error([
        _order("O1", 1, ["XY-1", "XY-2"], {"XY-1": "xy-fold-001", "XY-2": "xy-fold-008"},
               collected={"XY-1": "xy-fold-157"}),
        _order("O2", 2, ["XY-2", "XY-3"], {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ])  # collected piece must equal the original pick (no swapping)
    expect_error([
        _order("O1", 1, ["XY-1", "XY-2"], {"XY-1": "xy-fold-001", "XY-2": "xy-fold-008"}),
        _order("O2", 3, ["XY-2", "XY-3"], {"XY-2": "xy-fold-008", "XY-3": "xy-fold-009"}),
    ])  # registration ranks must be exactly 1 and 2 (ordering in the list itself is irrelevant)
    expect_error([
        _order("O1", 1, ["XY-1", "XY-2"],
               {"XY-1": "xy-fold-001", "XY-2": "xy-fold-008"},
               collected={"XY-1": "xy-fold-001"}),
        _order("O2", 2, ["XY-2", "XY-3"],
               {"XY-2": "xy-fold-008", "XY-3": "xy-fold-001"},
               collected={"XY-3": "xy-fold-001"}),
    ])  # same pattern marked collected by both orders


# ---------------------------------------------------------------------------
# Gate enforcement
# ---------------------------------------------------------------------------


def test_gate_below_threshold_invalidates_configuration(monkeypatch):
    fake_rc = {
        "holdout_supported_share": 0.60,
        "holdout_supported_share_raw": 0.60,
        "assignment": {
            "p1": {"fold_family": "F1", "support_ratio": 0.2},
            "p2": {"fold_family": "F1", "support_ratio": 0.2},
        },
    }
    monkeypatch.setattr("src.domain.pickup.recluster", lambda rows, ids, xi=0.07: fake_rc)
    orders = [{"order_id": "O1", "sequence": 1, "series_pair": ["A", "B"]}]
    check = check_configuration(ROWS, orders, {"O1": {"A": "p1", "B": "p2"}}, 0.07, 0.70)
    assert check["qualified"] is False
    assert check["gate_passed"] is False
    assert any("threshold 0.70" in reason for reason in check["reasons"])
    assert check["pair_checks"][0]["same_family"] is True  # family match alone is not enough


# ---------------------------------------------------------------------------
# Idempotent ledger
# ---------------------------------------------------------------------------


def test_ledger_retries_replay_without_duplicate_deduction():
    ledger = PickupLedger()
    ledger.prior_collection("key-collect-1", "O1", "XY-1", "xy-fold-001", at="t0")
    first = ledger.pick("key-collect-1", "O1", "XY-1", "xy-fold-001")
    second = ledger.pick("key-collect-1", "O1", "XY-1", "xy-fold-001")
    assert first["piece_id"] == second["piece_id"] == "xy-fold-001"

    snapshot = ledger.snapshot()
    assert snapshot["distinct_pieces_deducted"] == 1
    assert snapshot["deduction_events"] == 1
    assert snapshot["event_counts"]["retry_replay"] == 2

    with pytest.raises(PieceAlreadyIssued):
        ledger.pick("key-stale", "O2", "XY-1", "xy-fold-001")
    ledger.pick("key-pick-2", "O1", "XY-2", "xy-fold-104")

    snapshot = ledger.snapshot()
    assert snapshot["distinct_pieces_deducted"] == 2
    assert snapshot["deduction_events"] == 2
    assert snapshot["event_counts"]["duplicate_rejected"] == 1
    assert [e["piece_id"] for e in snapshot["events"] if e["kind"] == "issued"] == ["xy-fold-104"]


# ---------------------------------------------------------------------------
# CLI bundle end-to-end
# ---------------------------------------------------------------------------


def test_cli_script_produces_complete_readback_bundle(tmp_path):
    out_dir = tmp_path / "reports"
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), "--out-dir", str(out_dir)],
        capture_output=True, text=True, timeout=240,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    bundle = json.loads((out_dir / "pickup-readback.json").read_text(encoding="utf-8"))
    assert bundle["fidelity_check"]["passed"] is True
    assert bundle["ledger_drill"]["all_checks_passed"] is True
    readback = bundle["readback"]
    assert readback["resolution"]["mode"] == "repaired_joint"
    assert readback["resolution"]["assignment"] == CANONICAL_ANSWER

    pieces_csv = (out_dir / "pickup-pieces.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(pieces_csv) == 5  # header + four slot rows
    ledger_csv = (out_dir / "pickup-ledger.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(ledger_csv) == 14  # header + thirteen ledger events
    md = (out_dir / "pickup-readback.md").read_text(encoding="utf-8")
    for needle in ("LY-20261202-01", "LY-20261202-02", "xy-fold-104", "xy-fold-008",
                   "holdout_supported_share", "台账", "验算"):
        assert needle in md
