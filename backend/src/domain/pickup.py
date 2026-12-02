"""Concurrent picking-order allocation for the paper-splicing station.

The shift instruction (领样交接) defines the operating rules implemented here:

* Both orders draw from the same released batch. Each order declares two
  *different* template series and takes one fitting sample per series.
  Trial splicing destroys the samples, so every already-collected piece
  (已领, locked) and every proposed piece (拟领) is removed from the
  original OPTICS fitting group before the families are re-extracted.
* Approved parameters are reused unchanged (``xi`` from the approved run,
  the same OPTICS/support constants) and the original gate stays
  ``holdout_supported_share >= 0.70``.
* An order is issuable only when its two pieces are assigned to the same
  re-clustered family (每对仍同族) and the original retained/holdout sample
  family-return rate (原留样归族率) reaches the original threshold.
* The two orders are checked jointly as a concurrent pair. When the original
  configuration (原配法) is not jointly valid, the non-collected slots are
  re-paired by deterministic exhaustive search. Already-collected pieces are
  never swapped; one paper-pattern id is issued at most once.
* If both orders cannot be issued together, orders are resolved in
  registration order and only the earlier qualified order is issued.
* The picking ledger is idempotent per request key: retries replay the same
  allocation and never deduct a paper pattern twice; a second claim of an
  already-issued pattern is rejected.

The module is pure (no database / network) so the exact shift calculation can
be replayed from the deterministic batch rows and unit-tested offline.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from itertools import product
from typing import Any

import numpy as np
from scipy.spatial.distance import cdist
from sklearn.cluster import OPTICS
from sklearn.preprocessing import RobustScaler

from src.domain.algorithm import (
    FIELDS,
    MIN_NEIGHBORS,
    REF_LIMIT,
    REACHABILITY_CEILING,
    SEED,
    evaluate,
)
from src.domain.contract import Parameters
from src.domain.decision import RULE, handoff
from src.domain.numeric import matrix, number

APPROVED_XI: float = Parameters().xi
GATE_METRIC: str = RULE["metric"]
GATE_THRESHOLD: float = float(RULE["threshold"])

FAMILY_RULE_VERSION = "pickup-recluster-v1"


class PickupError(ValueError):
    """The picking register or allocation request violates the handoff contract."""


class PieceAlreadyIssued(PickupError):
    """A paper pattern was already deducted by another picking request."""


# ---------------------------------------------------------------------------
# Batch identity and the removal-aware re-clustering
# ---------------------------------------------------------------------------


def batch_sha256(rows: list[dict[str, Any]]) -> str:
    """SHA-256 over the canonical JSON encoding used by the dataset service."""
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _split_indices(rows: list[dict[str, Any]]):
    """Reproduce algorithm.evaluate's deterministic holdout/reference split."""
    ordered = np.array(sorted(range(len(rows)), key=lambda i: rows[i]["id"]))
    shuffled = np.random.default_rng(SEED).permutation(ordered)
    holdout = shuffled[::5]
    reference = np.delete(shuffled, np.s_[::5])[:REF_LIMIT]
    return holdout, reference


def recluster(
    rows: list[dict[str, Any]],
    removed_ids: tuple[str, ...] | list[str] = (),
    xi: float = APPROVED_XI,
) -> dict[str, Any]:
    """Re-run the approved OPTICS pipeline after pulling pieces out of the fit group.

    The split seed, scaler, OPTICS settings, support-radius formula and the
    ratio ``<= 1`` family rule are identical to ``algorithm.evaluate``. The only
    difference is that ``removed_ids`` (已领 + 拟领) are excluded from the
    reference/fitting rows used to fit the scaler and OPTICS. The removed
    pieces are still scored against the new families so their post-removal
    family membership can be verified.
    """
    measurements = matrix(rows, FIELDS)
    span, collapsed, arc, offset = measurements.T
    values = np.column_stack(
        (span, 100 * collapsed / span, 100 * (arc - span) / span, offset)
    )

    holdout_idx, reference_idx = _split_indices(rows)
    removed_set = {str(pid) for pid in removed_ids}
    unknown = removed_set - {row["id"] for row in rows}
    if unknown:
        raise PickupError(f"removed piece ids not in batch: {sorted(unknown)}")

    fit_idx = np.array([i for i in reference_idx if rows[i]["id"] not in removed_set])
    if len(np.unique(values[fit_idx], axis=0)) < 2 * MIN_NEIGHBORS:
        raise PickupError("not enough distinct fitting signatures after removal")

    scaled = RobustScaler().fit(values[fit_idx]).transform(values)
    optics = OPTICS(
        min_samples=MIN_NEIGHBORS,
        max_eps=REACHABILITY_CEILING,
        min_cluster_size=0.11,
        cluster_method="xi",
        xi=xi,
    )
    optics.fit(scaled[fit_idx])
    core_labels = sorted(
        (int(label) for label in set(optics.labels_) if label >= 0),
        key=lambda label: (np.median(values[fit_idx[optics.labels_ == label], 0]), label),
    )
    if len(core_labels) < 2:
        raise PickupError("re-clustering after removal did not separate two families")

    families: list[dict[str, Any]] = []
    support_columns: list[np.ndarray] = []
    for ordinal, label in enumerate(core_labels, 1):
        members = fit_idx[optics.labels_ == label]
        radius = max(
            0.075,
            float(np.quantile(optics.core_distances_[optics.labels_ == label], 0.9) * 1.45),
        )
        nearest = cdist(scaled, scaled[members]).min(axis=1)
        support_columns.append(nearest / radius)
        center = np.median(scaled[members], axis=0)
        exemplar = int(members[np.linalg.norm(scaled[members] - center, axis=1).argmin()])
        families.append({
            "fold_family": f"F{ordinal}",
            "optics_label": label,
            "fit_members": int(len(members)),
            "radius": number(radius),
            "radius_raw": float(radius),
            "exemplar_id": rows[exemplar]["id"],
            "span_median_mm": number(np.median(span[members])),
        })

    ratios = np.column_stack(support_columns)
    assigned = ratios.argmin(axis=1)
    deviations = ratios.min(axis=1)

    assignment: dict[str, dict[str, Any]] = {}
    for i, row in enumerate(rows):
        family = families[assigned[i]]["fold_family"]
        on_family = bool(deviations[i] <= 1.0)
        assignment[row["id"]] = {
            "fold_family": family if on_family else "unassigned",
            "closest_family": family,
            "support_ratio": number(deviations[i]),
            "support_ratio_raw": float(deviations[i]),
        }

    holdout_share = float(np.mean(deviations[holdout_idx] <= 1.0))
    holdout_ids = [rows[i]["id"] for i in holdout_idx]
    holdout_removed = sorted(removed_set & set(holdout_ids))
    share_remaining = holdout_share
    if holdout_removed:
        kept = [i for i in holdout_idx if rows[i]["id"] not in removed_set]
        share_remaining = float(np.mean(deviations[kept] <= 1.0)) if kept else 0.0

    return {
        "rule_version": FAMILY_RULE_VERSION,
        "xi": xi,
        "seed": SEED,
        "min_neighbors": MIN_NEIGHBORS,
        "reachability_ceiling": REACHABILITY_CEILING,
        "removed_ids": sorted(removed_set),
        "reference_rows": int(len(reference_idx)),
        "reference_ids": [rows[i]["id"] for i in reference_idx],
        "fit_rows_after_removal": int(len(fit_idx)),
        "fit_ids_after_removal": [rows[i]["id"] for i in fit_idx],
        "holdout_rows": int(len(holdout_idx)),
        "holdout_ids": holdout_ids,
        "holdout_removed_ids": holdout_removed,
        "holdout_supported_share": number(holdout_share),
        "holdout_supported_share_raw": float(holdout_share),
        "holdout_supported_share_remaining": number(share_remaining),
        "optics_fit_noise_share": number(float(np.mean(optics.labels_ < 0))),
        "extracted_families": len(core_labels),
        "families": families,
        "assignment": assignment,
    }


# ---------------------------------------------------------------------------
# Register validation and configuration checks
# ---------------------------------------------------------------------------


def validate_register(rows: list[dict[str, Any]], register: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate the two 领样单 register and return normalized orders in registration order."""
    if not isinstance(register, dict) or not isinstance(register.get("orders"), list):
        raise PickupError("register must contain an 'orders' list")
    if len(register["orders"]) != 2:
        raise PickupError("this shift handles exactly two concurrent picking orders")

    ids = {row["id"] for row in rows}
    series_of = {row["id"]: row["template_series"] for row in rows}
    orders: list[dict[str, Any]] = []
    for raw in register["orders"]:
        if not isinstance(raw, dict):
            raise PickupError("each order must be an object")
        order_id = str(raw.get("order_id", "")).strip()
        if not order_id:
            raise PickupError("order_id is required")
        sequence = raw.get("sequence")
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            raise PickupError(f"{order_id}: sequence must be an integer registration rank")
        pair = raw.get("series_pair")
        if not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(s, str) for s in pair):
            raise PickupError(f"{order_id}: series_pair must list exactly two series")
        if pair[0] == pair[1]:
            raise PickupError(f"{order_id}: the two reported template series must differ")
        original = raw.get("original_picks")
        if not isinstance(original, dict) or set(original) != set(pair):
            raise PickupError(f"{order_id}: original_picks must cover exactly {pair}")
        collected = raw.get("already_collected", {}) or {}
        if not isinstance(collected, dict):
            raise PickupError(f"{order_id}: already_collected must be an object")
        for series, piece_id in original.items():
            if piece_id not in ids:
                raise PickupError(f"{order_id}: original piece {piece_id} is not in the batch")
            if series_of[piece_id] != series:
                raise PickupError(
                    f"{order_id}: {piece_id} belongs to {series_of[piece_id]}, not {series}"
                )
        for series, piece_id in collected.items():
            if series not in pair:
                raise PickupError(f"{order_id}: collected series {series} is not on the order")
            if original.get(series) != piece_id:
                raise PickupError(
                    f"{order_id}: already-collected {piece_id} must equal the original pick; "
                    "已领样不换 (collected pieces cannot be swapped)"
                )
        orders.append({
            "order_id": order_id,
            "sequence": sequence,
            "registered_at": raw.get("registered_at"),
            "series_pair": list(pair),
            "original_picks": {s: str(p) for s, p in original.items()},
            "already_collected": {s: str(p) for s, p in collected.items()},
        })

    ranks = sorted(o["sequence"] for o in orders)
    if ranks != [1, 2]:
        raise PickupError("the two orders must carry registration sequences 1 and 2")
    orders.sort(key=lambda o: o["sequence"])

    # A collected paper pattern cannot be claimed by the other order either.
    collected_pieces = [pid for o in orders for pid in o["already_collected"].values()]
    if len(set(collected_pieces)) != len(collected_pieces):
        raise PickupError("the same paper pattern is marked already-collected by two orders")
    return orders


def _pair_check(order: dict[str, Any], picks: dict[str, str], rc: dict[str, Any]) -> dict[str, Any]:
    s_a, s_b = order["series_pair"]
    pid_a, pid_b = picks[s_a], picks[s_b]
    a = rc["assignment"][pid_a]
    b = rc["assignment"][pid_b]
    same_family = (
        a["fold_family"] != "unassigned"
        and b["fold_family"] != "unassigned"
        and a["fold_family"] == b["fold_family"]
    )
    return {
        "order_id": order["order_id"],
        "series_pair": [s_a, s_b],
        "pieces": [
            {"series": s_a, "piece_id": pid_a, **a},
            {"series": s_b, "piece_id": pid_b, **b},
        ],
        "family_a": a["fold_family"],
        "family_b": b["fold_family"],
        "same_family": same_family,
    }


def check_configuration(
    rows: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    assignment: dict[str, dict[str, str]],
    xi: float = APPROVED_XI,
    threshold: float = GATE_THRESHOLD,
) -> dict[str, Any]:
    """Verify one joint assignment against the removal-aware re-cluster."""
    slot_pieces = [
        assignment[o["order_id"]][series]
        for o in orders
        for series in o["series_pair"]
    ]
    duplicate_pieces = sorted({p for p in slot_pieces if slot_pieces.count(p) > 1})
    rc = recluster(rows, slot_pieces, xi=xi)
    gate_passed = _gate_passes(rc, threshold)

    pair_checks = [_pair_check(o, assignment[o["order_id"]], rc) for o in orders]
    reasons: list[str] = []
    if duplicate_pieces:
        reasons.append(f"duplicate_paper_pattern:{','.join(duplicate_pieces)}")
    if not gate_passed:
        reasons.append(
            f"{GATE_METRIC}={rc['holdout_supported_share']:.4f} < original threshold {threshold:.2f}"
        )
    for check in pair_checks:
        if not check["same_family"]:
            reasons.append(
                f"{check['order_id']} pair not same family: "
                f"{check['family_a']} / {check['family_b']}"
            )
    return {
        "qualified": not reasons,
        "reasons": reasons,
        "duplicate_pieces": duplicate_pieces,
        "gate_metric": GATE_METRIC,
        "gate_threshold": threshold,
        "gate_observed": rc["holdout_supported_share"],
        "gate_passed": gate_passed,
        "pair_checks": pair_checks,
        "recluster": rc,
    }


def _gate_passes(rc: dict[str, Any], threshold: float) -> bool:
    """Gate on the raw statistic when available, otherwise the rounded evidence."""
    raw = rc.get("holdout_supported_share_raw")
    return (raw if raw is not None else rc["holdout_supported_share"]) >= threshold


# ---------------------------------------------------------------------------
# Deterministic re-pair search and registration-order fallback
# ---------------------------------------------------------------------------


def _score(check: dict[str, Any], assignment: dict[str, dict[str, str]]) -> float:
    rc = check["recluster"]
    return float(sum(rc["assignment"][pid]["support_ratio_raw"] for picks in assignment.values() for pid in picks.values()))


def search_joint(
    rows: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    xi: float = APPROVED_XI,
    threshold: float = GATE_THRESHOLD,
    fit_only: bool = True,
) -> dict[str, Any] | None:
    """Exhaustively re-pair the non-collected slots while locks stay fixed.

    With ``fit_only`` (the shift rule: each order takes a 拟合样) candidates are
    restricted to the original reference/fitting group; the selected pieces are
    then exactly the samples removed from that group before re-clustering.
    """
    fixed: dict[tuple[str, str], str] = {}
    free_slots: list[tuple[str, str]] = []
    for order in orders:
        for series in order["series_pair"]:
            collected = order["already_collected"].get(series)
            if collected is not None:
                fixed[(order["order_id"], series)] = collected
            else:
                free_slots.append((order["order_id"], series))

    locked_ids = set(fixed.values())
    _, reference_idx = _split_indices(rows)
    reference_ids = {rows[i]["id"] for i in reference_idx}
    candidates: dict[tuple[str, str], list[str]] = {}
    for key in free_slots:
        _, series = key
        candidates[key] = [
            row["id"] for row in rows
            if row["template_series"] == series
            and row["id"] not in locked_ids
            and (not fit_only or row["id"] in reference_ids)
        ]

    best: tuple[tuple[float, tuple[str, ...]], dict[str, dict[str, str]], dict[str, Any]] | None = None
    combos = 0
    feasible = 0
    for combo in product(*(candidates[key] for key in free_slots)):
        combos += 1
        assignment = {o["order_id"]: dict(o["already_collected"]) for o in orders}
        for key, piece_id in zip(free_slots, combo):
            assignment[key[0]][key[1]] = piece_id
        all_pieces = [pid for picks in assignment.values() for pid in picks.values()]
        if len(set(all_pieces)) != len(all_pieces):
            continue
        check = check_configuration(rows, orders, assignment, xi, threshold)
        if not check["qualified"]:
            continue
        feasible += 1
        score = _score(check, assignment)
        tie = tuple(sorted(all_pieces))
        rank = (score, tie)
        if best is None or rank < best[0]:
            best = (rank, assignment, check)

    stats = {
        "candidate_scope": "original_fit_group" if fit_only else "all_batch_rows",
        "free_slots": [{"order_id": oid, "series": s} for oid, s in free_slots],
        "candidate_counts": {f"{oid}|{s}": len(candidates[(oid, s)]) for oid, s in free_slots},
        "combinations_evaluated": combos,
        "feasible_configurations": feasible,
        "objective": "minimize sum of post-removal support ratios, then lexicographic sorted piece ids",
    }
    if best is None:
        return {"stats": stats, "best": None}
    (rank, assignment, check) = best
    return {
        "stats": stats,
        "best": {
            "assignment": assignment,
            "score": number(rank[0]),
            "piece_id_tuple": list(rank[1]),
            "check": check,
        },
    }


def resolve_priority(
    rows: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    xi: float = APPROVED_XI,
    threshold: float = GATE_THRESHOLD,
    fit_only: bool = True,
) -> dict[str, Any]:
    """Fallback: issue qualified orders in registration order under global uniqueness."""
    all_collected = sorted({pid for o in orders for pid in o["already_collected"].values()})
    used = set(all_collected)
    _, reference_idx = _split_indices(rows)
    reference_ids = {rows[i]["id"] for i in reference_idx}
    issued: dict[str, dict[str, str]] = {}
    outcomes: list[dict[str, Any]] = []

    for order in orders:
        oid = order["order_id"]
        fixed = {s: pid for s, pid in order["already_collected"].items()}
        free_series = [s for s in order["series_pair"] if s not in fixed]
        candidate_lists = [
            [
                r["id"] for r in rows
                if r["template_series"] == s
                and r["id"] not in used
                and (not fit_only or r["id"] in reference_ids)
            ]
            for s in free_series
        ]
        best = None
        combos = 0
        for combo in product(*candidate_lists) if candidate_lists else [()]:
            combos += 1
            picks = dict(fixed)
            picks.update(dict(zip(free_series, combo)))
            removed = sorted(used | set(picks.values()))
            rc = recluster(rows, removed, xi=xi)
            gate_passed = _gate_passes(rc, threshold)
            pair = _pair_check(order, picks, rc)
            if gate_passed and pair["same_family"]:
                score = sum(rc["assignment"][pid]["support_ratio_raw"] for pid in picks.values())
                rank = (score, tuple(sorted(picks.values())))
                if best is None or rank < best[0]:
                    best = (rank, picks, rc, pair)
        if best is None:
            outcomes.append({
                "order_id": oid,
                "sequence": order["sequence"],
                "status": "deferred",
                "combos_evaluated": combos,
                "reason": "no same-family pair reaching the gate under the uniqueness ledger",
            })
            continue
        rank, picks, rc, pair = best
        used.update(picks.values())
        issued[oid] = picks
        outcomes.append({
            "order_id": oid,
            "sequence": order["sequence"],
            "status": "issued",
            "mode": "registration_priority",
            "assignment": picks,
            "score": number(rank[0]),
            "pair_check": pair,
            "gate_observed": rc["holdout_supported_share"],
            "gate_passed": True,
            "recluster_families": rc["families"],
            "recluster_removed_ids": rc["removed_ids"],
            "combos_evaluated": combos,
        })

    return {
        "mode": "priority_sequential",
        "outcomes": outcomes,
        "issued_order_ids": [o["order_id"] for o in outcomes if o["status"] == "issued"],
        "deferred_order_ids": [o["order_id"] for o in outcomes if o["status"] == "deferred"],
        "deducted_piece_ids": sorted(used),
    }


def run_pickup(
    rows: list[dict[str, Any]], register: dict[str, Any]
) -> dict[str, Any]:
    """Execute the full two-order procedure and return the machine-readable readback."""
    orders = validate_register(rows, register)
    xi = float(register.get("approved_parameters", {}).get("xi", APPROVED_XI))
    threshold = float(register.get("gate_threshold", GATE_THRESHOLD))
    candidate_scope = str(register.get("candidate_scope", "original_fit_group"))
    fit_only = candidate_scope in ("original_fit_group", "fit_group", "fit")

    # Exact approved-pipeline recomputation on the untouched batch.
    approved = evaluate(rows, Parameters.model_validate({"xi": xi}))
    baseline_handoff = handoff(approved)

    original_assignment = {o["order_id"]: dict(o["original_picks"]) for o in orders}
    original_check = check_configuration(rows, orders, original_assignment, xi, threshold)

    resolution: dict[str, Any]
    if original_check["qualified"]:
        resolution = {
            "mode": "original_accepted",
            "assignment": original_assignment,
            "check": original_check,
            "search": None,
            "priority": None,
        }
    else:
        repaired = search_joint(rows, orders, xi, threshold, fit_only=fit_only)
        if repaired is not None and repaired["best"] is not None:
            resolution = {
                "mode": "repaired_joint",
                "assignment": repaired["best"]["assignment"],
                "check": repaired["best"]["check"],
                "search": repaired["stats"],
                "repair_score": repaired["best"]["score"],
                "priority": None,
            }
        else:
            priority = resolve_priority(rows, orders, xi, threshold, fit_only=fit_only)
            final_assignment = {
                outcome["order_id"]: outcome["assignment"]
                for outcome in priority["outcomes"]
                if outcome["status"] == "issued"
            }
            resolution = {
                "mode": "priority_partial" if priority["deferred_order_ids"] else "priority_all",
                "assignment": final_assignment,
                "check": None,
                "search": repaired["stats"] if repaired else None,
                "priority": priority,
            }

    return {
        "schema": "xianyue-paperfold-pickup-readback/v1",
        "batch_file": register.get("batch_file", "xianyue-paperfold-S12.csv"),
        "dataset_sha256": batch_sha256(rows),
        "row_count": len(rows),
        "approved_parameters": {"xi": xi, "pydantic_default_xi": APPROVED_XI},
        "candidate_scope": candidate_scope,
        "gate": {
            "metric": GATE_METRIC,
            "threshold": threshold,
            "approved_baseline_observed": approved["metrics"][GATE_METRIC],
            "baseline_metrics": approved["metrics"],
            "baseline_handoff": baseline_handoff,
            "baseline_families": approved["diagnostics"]["families"],
        },
        "registration": [
            {"order_id": o["order_id"], "sequence": o["sequence"], "registered_at": o.get("registered_at")}
            for o in orders
        ],
        "orders": orders,
        "original_configuration": {
            "assignment": original_assignment,
            "qualified": original_check["qualified"],
            "reasons": original_check["reasons"],
            "gate_observed": original_check["gate_observed"],
            "pair_checks": original_check["pair_checks"],
            "recluster": _public_recluster(original_check["recluster"]),
        },
        "resolution": _public_resolution(resolution),
    }


def _public_recluster(rc: dict[str, Any]) -> dict[str, Any]:
    """Strip raw numpy-adjacent fields that are redundant for the report."""
    return {
        key: value
        for key, value in rc.items()
        if key not in ("assignment",)
    } | {"assignment": rc["assignment"]}


def _public_resolution(resolution: dict[str, Any]) -> dict[str, Any]:
    out = dict(resolution)
    if resolution.get("check") is not None:
        check = dict(resolution["check"])
        check["recluster"] = _public_recluster(resolution["check"]["recluster"])
        out["check"] = check
    return out


# ---------------------------------------------------------------------------
# Idempotent picking ledger (重试不重复扣片 / 同一张纸样只发一次)
# ---------------------------------------------------------------------------


@dataclass
class LedgerEvent:
    seq: int
    at: str | None
    request_key: str
    order_id: str
    series: str
    piece_id: str
    kind: str  # prior_collection | issued | retry_replay | duplicate_rejected
    deducted: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            "request_key": self.request_key,
            "order_id": self.order_id,
            "series": self.series,
            "piece_id": self.piece_id,
            "kind": self.kind,
            "deducted": self.deducted,
            "detail": self.detail,
        }


class PickupLedger:
    """One deduction per paper pattern; one cached outcome per request key."""

    def __init__(self) -> None:
        self._events: list[LedgerEvent] = []
        self._by_key: dict[str, dict[str, Any]] = {}
        self._deducted: dict[str, str] = {}  # piece_id -> request_key

    def _record(self, **kwargs: Any) -> LedgerEvent:
        event = LedgerEvent(seq=len(self._events) + 1, **kwargs)
        self._events.append(event)
        return event

    def prior_collection(
        self, request_key: str, order_id: str, series: str, piece_id: str, at: str | None = None
    ) -> dict[str, Any]:
        """Record an already-collected (已领) piece whose deduction happened earlier."""
        if request_key in self._by_key:
            return self.pick(request_key, order_id, series, piece_id, at=at)
        if piece_id in self._deducted:
            self._record(
                at=at, request_key=request_key, order_id=order_id, series=series,
                piece_id=piece_id, kind="duplicate_rejected", deducted=False,
                detail=f"piece already deducted by {self._deducted[piece_id]}",
            )
            raise PieceAlreadyIssued(f"{piece_id} already issued")
        self._deducted[piece_id] = request_key
        outcome = {"request_key": request_key, "order_id": order_id, "series": series,
                   "piece_id": piece_id, "status": "collected_before_run", "deducted": True}
        self._by_key[request_key] = outcome
        self._record(
            at=at, request_key=request_key, order_id=order_id, series=series,
            piece_id=piece_id, kind="prior_collection", deducted=True,
            detail="已领样：前期领料已扣片，本轮锁定不换",
        )
        return dict(outcome)

    def pick(
        self, request_key: str, order_id: str, series: str, piece_id: str, at: str | None = None
    ) -> dict[str, Any]:
        """Issue (or replay idempotently) one slot pick."""
        if request_key in self._by_key:
            cached = dict(self._by_key[request_key])
            self._record(
                at=at, request_key=request_key, order_id=order_id, series=series,
                piece_id=cached["piece_id"], kind="retry_replay", deducted=False,
                detail="同一领样请求重试：回读原配片，不重复扣片",
            )
            return cached
        if piece_id in self._deducted:
            self._record(
                at=at, request_key=request_key, order_id=order_id, series=series,
                piece_id=piece_id, kind="duplicate_rejected", deducted=False,
                detail=f"同一张纸样只发一次；已由 {self._deducted[piece_id]} 扣片",
            )
            raise PieceAlreadyIssued(f"{piece_id} already issued by {self._deducted[piece_id]}")
        self._deducted[piece_id] = request_key
        outcome = {"request_key": request_key, "order_id": order_id, "series": series,
                   "piece_id": piece_id, "status": "issued", "deducted": True}
        self._by_key[request_key] = outcome
        self._record(
            at=at, request_key=request_key, order_id=order_id, series=series,
            piece_id=piece_id, kind="issued", deducted=True,
            detail="重配合格后发片并扣片",
        )
        return dict(outcome)

    def snapshot(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for event in self._events:
            counts[event.kind] = counts.get(event.kind, 0) + 1
        return {
            "deducted_piece_ids": sorted(self._deducted),
            "distinct_pieces_deducted": len(self._deducted),
            "deduction_events": sum(1 for e in self._events if e.deducted),
            "request_keys_seen": len(self._by_key),
            "event_counts": counts,
            "events": [e.as_dict() for e in self._events],
        }
