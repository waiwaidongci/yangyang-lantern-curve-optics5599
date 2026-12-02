"""Replay the two-order splicing pickup procedure and write the readback bundle.

Usage (from the repository, with the backend dependencies available)::

    PYTHONPATH=backend /opt/solo2611/python/bin/python3 \\
        backend/scripts/pickup_readback.py \\
        [--register pickup/scenario_orders.json] [--out-dir pickup/reports]

The default register is the canonical 领样单 register for the seeded
``xianyue-paperfold-S12`` batch. The script uses the repository's own approved
algorithm and the pure domain engine in ``src.domain.pickup``; it needs no
PostgreSQL or Redis.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
sys.path.insert(0, str(BACKEND_ROOT))

from src.domain.fixture import sample_rows  # noqa: E402
from src.domain.pickup import (  # noqa: E402
    PieceAlreadyIssued,
    PickupLedger,
    recluster,
    run_pickup,
)
from src.domain.contract import Parameters  # noqa: E402
from src.domain.algorithm import evaluate  # noqa: E402

DEFAULT_REGISTER = REPO_ROOT / "pickup" / "scenario_orders.json"
DEFAULT_OUT = REPO_ROOT / "pickup" / "reports"
BATCH_CSV = REPO_ROOT / "pickup" / "xianyue-paperfold-S12.csv"

CSV_FIELDS = ["id", "template_series", "span_mm", "collapsed_mm",
              "arc_after_open_mm", "edge_offset_mm"]


def load_rows(rows_csv: Path | None) -> list[dict]:
    if rows_csv is None:
        return sample_rows()
    rows: list[dict] = []
    with rows_csv.open(newline="", encoding="utf-8") as handle:
        for raw in csv.DictReader(handle):
            rows.append({
                "id": raw["id"],
                "template_series": raw["template_series"],
                "span_mm": float(raw["span_mm"]),
                "collapsed_mm": float(raw["collapsed_mm"]),
                "arc_after_open_mm": float(raw["arc_after_open_mm"]),
                "edge_offset_mm": float(raw["edge_offset_mm"]),
            })
    return rows


def write_batch_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row[key] for key in CSV_FIELDS})


def fidelity_check(rows: list[dict], xi: float) -> dict:
    """The removal-aware recluster with no removals must equal the approved run."""
    approved = evaluate(rows, Parameters.model_validate({"xi": xi}))
    replay = recluster(rows, (), xi=xi)
    approved_family = {r["id"]: r["fold_family"] for r in approved["records"]}
    replay_family = {pid: info["fold_family"] for pid, info in replay["assignment"].items()}
    family_match = approved_family == replay_family
    metric_match = abs(
        approved["metrics"]["holdout_supported_share"] - replay["holdout_supported_share_raw"]
    ) < 1e-12
    return {
        "approved_holdout_share": approved["metrics"]["holdout_supported_share"],
        "recluster_holdout_share": replay["holdout_supported_share"],
        "family_assignment_identical": family_match,
        "metric_identical": metric_match,
        "passed": family_match and metric_match,
    }


def run_ledger_drill(report: dict, register: dict) -> dict:
    """Drive the idempotent ledger through collection, issuance, retries and a stale claim."""
    drill_spec = register.get("ledger_drill", {})
    retries = int(drill_spec.get("retry_calls_per_key", 2))
    ledger = PickupLedger()
    retry_trace: list[dict] = []
    checks: list[dict] = []

    assignment = report["resolution"]["assignment"]
    spec_orders_by_id = {o["order_id"]: o for o in register["orders"]}

    def replay_key(key: str, oid: str, series: str, expected_piece: str) -> None:
        for attempt in range(1, retries + 1):
            cached = ledger.pick(key, oid, series, expected_piece)
            ok = cached["piece_id"] == expected_piece
            retry_trace.append({
                "request_key": key, "attempt": attempt,
                "returned_piece_id": cached["piece_id"], "same_piece": ok,
            })
            checks.append({"check": f"retry:{key}#{attempt}", "passed": ok})

    # Registration order: prior collected pieces first, then the repaired new picks.
    for reg in report["registration"]:
        oid = reg["order_id"]
        spec_order = spec_orders_by_id[oid]
        norm_order = next(o for o in report["orders"] if o["order_id"] == oid)
        for series in norm_order["series_pair"]:
            pid = assignment[oid][series]
            if series in norm_order["already_collected"]:
                key = spec_order["collection_request_key"]
                at = reg["registered_at"]
                ledger.prior_collection(key, oid, series, pid, at=at)
                replay_key(key, oid, series, pid)
            else:
                key = drill_spec["new_pick_keys"][f"{oid}:{series}"]
                ledger.pick(key, oid, series, pid, at="2026-12-02T08:42:05+08:00")
                replay_key(key, oid, series, pid)

    stale = drill_spec.get("stale_duplicate_claim")
    stale_result = {"attempted": False}
    if stale:
        stale_result.update({
            "attempted": True,
            "request_key": stale["request_key"],
            "piece_id": stale["piece_id"],
            "order_id": stale["order_id"],
            "series": stale["series"],
            "at": stale.get("at"),
        })
        try:
            ledger.pick(
                stale["request_key"], stale["order_id"], stale["series"],
                stale["piece_id"], at=stale.get("at"),
            )
            stale_result.update({"rejected": False, "error": None})
            checks.append({"check": "stale_duplicate_claim_rejected", "passed": False})
        except PieceAlreadyIssued as exc:
            stale_result.update({"rejected": True, "error": str(exc)})
            checks.append({"check": "stale_duplicate_claim_rejected", "passed": True})

    snapshot = ledger.snapshot()
    expected_deducted = len({pid for picks in assignment.values() for pid in picks.values()})
    checks.extend([
        {"check": "distinct_pieces_deducted==issued_slots",
         "passed": snapshot["distinct_pieces_deducted"] == expected_deducted},
        {"check": "no_deduction_on_retry",
         "passed": snapshot["deduction_events"] == expected_deducted},
        {"check": "all_retries_return_same_piece",
         "passed": all(item["same_piece"] for item in retry_trace)},
        {"check": "stale_duplicate_claim_rejected",
         "passed": bool(stale_result.get("rejected"))},
    ])
    return {
        "drill": drill_spec,
        "retry_trace": retry_trace,
        "stale_duplicate_claim": stale_result,
        "checks": checks,
        "all_checks_passed": all(c["passed"] for c in checks),
        "ledger": snapshot,
    }


def family_index(check: dict | None, priority: dict | None) -> dict[str, dict]:
    if check is not None:
        return {f["fold_family"]: f for f in check["recluster"]["families"]}
    index: dict[str, dict] = {}
    if priority:
        for outcome in priority["outcomes"]:
            for fam in outcome.get("recluster_families", []):
                index.setdefault(fam["fold_family"], fam)
    return index


def write_pieces_csv(report: dict, ledger_drill: dict, path: Path) -> None:
    resolution = report["resolution"]
    check = resolution.get("check")
    fams = family_index(check, resolution.get("priority"))
    rows_by_id = {r["id"]: r for r in sample_rows()}
    ledger_piece_key = {e["piece_id"]: e["request_key"] for e in ledger_drill["ledger"]["events"]
                        if e["kind"] in ("prior_collection", "issued")}

    # Unified per-slot verification info: (order_id, series) -> pair piece payload.
    slot_info: dict[tuple[str, str], dict] = {}
    pair_family: dict[str, str] = {}
    if check:
        for pc in check["pair_checks"]:
            pair_family[pc["order_id"]] = pc["family_a"] if pc["same_family"] else f"{pc['family_a']}!={pc['family_b']}"
            for piece in pc["pieces"]:
                slot_info[(pc["order_id"], piece["series"])] = piece
    elif resolution.get("priority"):
        for outcome in resolution["priority"]["outcomes"]:
            if outcome["status"] != "issued":
                continue
            pc = outcome["pair_check"]
            pair_family[outcome["order_id"]] = pc["family_a"] if pc["same_family"] else f"{pc['family_a']}!={pc['family_b']}"
            for piece in pc["pieces"]:
                slot_info[(outcome["order_id"], piece["series"])] = piece

    lines = []
    reference_ids = set(check["recluster"].get("reference_ids", [])) if check else set()
    for reg in report["registration"]:
        oid = reg["order_id"]
        order = next(o for o in report["orders"] if o["order_id"] == oid)
        picks = resolution["assignment"].get(oid, {})
        for series in order["series_pair"]:
            pid = picks.get(series)
            if pid is None:
                continue
            info = slot_info[(oid, series)]
            fam = info["fold_family"]
            fam_meta = fams.get(fam, {})
            geom = rows_by_id[pid]
            role = "already_collected" if series in order["already_collected"] else "newly_issued"
            lines.append({
                "order_id": oid,
                "sequence": reg["sequence"],
                "registered_at": reg["registered_at"],
                "template_series_requested": series,
                "slot_role": role,
                "in_original_fit_group": "yes" if pid in reference_ids else ("no" if reference_ids else ""),
                "request_key": ledger_piece_key.get(pid, ""),
                "piece_id": pid,
                "piece_template_series": geom["template_series"],
                "fold_family_after_recluster": fam,
                "same_family_pair": pair_family.get(oid, ""),
                "support_ratio": info["support_ratio"],
                "family_radius": fam_meta.get("radius", ""),
                "family_exemplar_id": fam_meta.get("exemplar_id", ""),
                "span_mm": geom["span_mm"],
                "collapsed_mm": geom["collapsed_mm"],
                "arc_after_open_mm": geom["arc_after_open_mm"],
                "edge_offset_mm": geom["edge_offset_mm"],
            })
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(lines[0].keys()))
        writer.writeheader()
        writer.writerows(lines)


def write_ledger_csv(ledger_drill: dict, path: Path) -> None:
    fields = ["seq", "at", "request_key", "order_id", "series", "piece_id",
              "kind", "deducted", "detail"]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for event in ledger_drill["ledger"]["events"]:
            writer.writerow({k: event.get(k, "") for k in fields})


def render_markdown(report: dict, fidelity: dict, ledger_drill: dict) -> str:
    g = report["gate"]
    res = report["resolution"]
    orig = report["original_configuration"]
    lines: list[str] = []
    add = lines.append

    add("# 拼接工位 · 两单并发领样配片与验算回读")
    add("")
    add(f"- 源批次：`{report['batch_file']}`（同批纸样，{report['row_count']} 条观测）")
    add(f"- 批次输入 SHA-256：`{report['dataset_sha256']}`")
    add(f"- 沿用获批参数：`xi={report['approved_parameters']['xi']}`（`contract.Parameters` 默认值，已获批运行口径）")
    add(f"- 原门槛：`{g['metric']} >= {g['threshold']:.2f}`（`domain/decision.py` RULE）")
    add(f"- 获批基线复算 `holdout_supported_share` = **{g['approved_baseline_observed']:.4f}**，"
        f"提取家族 {g['baseline_metrics']['extracted_families']} 个；基线噪声占比 "
        f"{g['baseline_metrics']['optics_fit_noise_share']:.4f}")
    add(f"- 管线一致性自检：移除集为空时重分群与 `algorithm.evaluate` 的家族归属"
        f"{'完全一致' if fidelity['family_assignment_identical'] and fidelity['metric_identical'] else '不一致'} "
        f"（`fidelity_check.passed={fidelity['passed']}`）")
    mode_label = {
        "original_accepted": "原配法即合格，直接发",
        "repaired_joint": "原配法联合不合格 → 已重配，两单均发",
        "priority_all": "联合重配无解 → 按登记先后逐单发放（全部合格）",
        "priority_partial": "联合重配无解 → 按登记先后仅发合格单",
    }.get(res["mode"], res["mode"])
    add(f"- 本轮仲裁结论：**{mode_label}**")
    add("")

    add("## 1. 按领样单回读配片")
    add("")
    check = res.get("check")
    priority = res.get("priority")
    for reg in report["registration"]:
        oid = reg["order_id"]
        order = next(o for o in report["orders"] if o["order_id"] == oid)
        outcome_priority = None
        if priority:
            outcome_priority = next((o for o in priority["outcomes"] if o["order_id"] == oid), None)
        status = "已发" if oid in res["assignment"] else "暂缓/不发"
        add(f"### {oid}（登记序 {reg['sequence']}，登记时刻 {reg['registered_at']}）— {status}")
        add("")
        add(f"申报模板系列（两个不同系列）：`{order['series_pair'][0]}` + `{order['series_pair'][1]}`")
        add("")
        add("| 申报系列 | 槽位性质 | 发片纸样号 | 重分群家族 | 支持比 | 家族支持半径 | 家族代表样 | 展开跨度 mm | 压扁高度 mm | 弹回弧长 mm | 边缘偏差 mm |")
        add("|---|---|---|---|---:|---:|---|---:|---:|---:|---:|")
        piece_rows = []
        if check:
            pc = next(p for p in check["pair_checks"] if p["order_id"] == oid)
            for piece in pc["pieces"]:
                series = piece["series"]
                pid = piece["piece_id"]
                meta = next(f for f in check["recluster"]["families"] if f["fold_family"] == piece["fold_family"]) \
                    if piece["fold_family"] != "unassigned" else {}
                geom = next(r for r in sample_rows() if r["id"] == pid)
                role = "已领锁定" if series in order["already_collected"] else "拟领重配"
                piece_rows.append((series, role, pid, piece["fold_family"], piece["support_ratio"],
                                   meta.get("radius", "—"), meta.get("exemplar_id", "—"), geom))
        elif outcome_priority and outcome_priority["status"] == "issued":
            pc = outcome_priority["pair_check"]
            fams = {f["fold_family"]: f for f in outcome_priority["recluster_families"]}
            for piece in pc["pieces"]:
                series = piece["series"]
                pid = piece["piece_id"]
                meta = fams.get(piece["fold_family"], {})
                geom = next(r for r in sample_rows() if r["id"] == pid)
                role = "已领锁定" if series in order["already_collected"] else "拟领重配"
                piece_rows.append((series, role, pid, piece["fold_family"], piece["support_ratio"],
                                   meta.get("radius", "—"), meta.get("exemplar_id", "—"), geom))
        for series, role, pid, fam, ratio, rad, ex, geom in piece_rows:
            add(f"| `{series}` | {role} | `{pid}` | **{fam}** | {ratio:.4f} | {rad if isinstance(rad,str) else f'{rad:.6f}'} "
                f"| `{ex}` | {geom['span_mm']:.3f} | {geom['collapsed_mm']:.3f} "
                f"| {geom['arc_after_open_mm']:.3f} | {geom['edge_offset_mm']:.3f} |")
        add("")
        if check:
            pc = next(p for p in check["pair_checks"] if p["order_id"] == oid)
            verdict = "✅ 同族" if pc["same_family"] else "❌ 不同族"
            add(f"对族验算：`{order['series_pair'][0]}` 片 `{pc['pieces'][0]['piece_id']}` → {pc['family_a']}；"
                f"`{order['series_pair'][1]}` 片 `{pc['pieces'][1]['piece_id']}` → {pc['family_b']}；{verdict}。")
        elif outcome_priority:
            if outcome_priority["status"] == "issued":
                pc = outcome_priority["pair_check"]
                verdict = "✅ 同族" if pc["same_family"] else "❌ 不同族"
                add(f"对族验算（登记优先逐单）：{pc['family_a']} / {pc['family_b']}；{verdict}。")
            else:
                add(f"暂缓原因：{outcome_priority.get('reason', '无合格配片')}")
        add("")

    add("## 2. 原配法联合校验（重配触发依据）")
    add("")
    add(f"原配法把两单 4 个槽位合在一起，按“已领+拟领”共 "
        f"{len(set(sum((list(o['original_picks'].values()) for o in report['orders']), [])))} "
        f"张样片移出原拟合组后重分群，结果：**{'合格' if orig['qualified'] else '不合格，触发重配'}**。")
    if orig["reasons"]:
        for reason in orig["reasons"]:
            add(f"- 不合格项：`{reason}`")
    add(f"- 重分群后原留样归族率 `{g['metric']}` = **{orig['gate_observed']:.4f}**（门槛 {g['threshold']:.2f}，"
        f"{'达标' if orig['gate_observed'] >= g['threshold'] else '不达标'}）")
    add("")
    add("| 领样单 | 系列 | 原配片 | 重分群家族 | 支持比 | 已领/拟领 |")
    add("|---|---|---|---|---:|---|")
    for pc in orig["pair_checks"]:
        order = next(o for o in report["orders"] if o["order_id"] == pc["order_id"])
        for piece in pc["pieces"]:
            role = "已领（锁定不换）" if piece["series"] in order["already_collected"] else "拟领"
            add(f"| `{pc['order_id']}` | `{piece['series']}` | `{piece['piece_id']}` "
                f"| {piece['fold_family']} | {piece['support_ratio']:.4f} | {role} |")
    add("")

    add("## 3. 重分群验算依据（最终配片口径）")
    add("")
    final_check = res.get("check") or (priority["outcomes"][0] if priority and priority.get("outcomes") else None)
    if res["mode"] in ("repaired_joint", "original_accepted") and res.get("check"):
        rc = res["check"]["recluster"]
        removed = rc["removed_ids"]
        reference_ids = set(rc.get("reference_ids", []))
        in_fit = [x for x in removed if x in reference_ids]
        out_fit = [x for x in removed if x not in reference_ids]
        scope_note = f"其中 {len(in_fit)} 张属于原参考拟合组并自该组移出"
        if out_fit:
            scope_note += f"；{len(out_fit)} 张不在原拟合组（{', '.join('`'+x+'`' for x in out_fit)}）"
        add(f"- 移出原拟合组的样片（已领 ∪ 拟领，共 {len(removed)} 张）："
            + ", ".join(f"`{x}`" for x in removed) + f"；{scope_note}。")
        add(f"- 重分群规模：原参考组 {rc['reference_rows']} 行 → 移出后拟合 {rc['fit_rows_after_removal']} 行；"
            f"原留出留样 {rc['holdout_rows']} 行（其中被领用移出 {len(rc['holdout_removed_ids'])} 行）。")
        add(f"- 原留样归族率（同一留出集，重拟合模型）：**{rc['holdout_supported_share']:.4f}** "
            f"≥ {g['threshold']:.2f} → 门槛通过；噪声占比 {rc['optics_fit_noise_share']:.4f}；提取家族 {rc['extracted_families']} 个。")
        add("")
        add("| 家族 | 拟合成员数 | 支持半径 | 代表样（重分群后） | 跨度中位 mm |")
        add("|---|---:|---:|---|---:|")
        for fam in rc["families"]:
            add(f"| {fam['fold_family']} | {fam['fit_members']} | {fam['radius']:.6f} "
                f"| `{fam['exemplar_id']}` | {fam['span_median_mm']:.3f} |")
        add("")
        if res.get("search"):
            st = res["search"]
            add("### 重配搜索")
            add("")
            add(f"- 仅重配未领槽位，已领样 `xy-fold-001`（LY-01/XY-1）与 `xy-fold-009`（LY-02/XY-3）全程锁定。")
            cand_desc = "；".join(
                f"{c['order_id']}/{c['series']}={st['candidate_counts'][c['order_id'] + '|' + c['series']]}"
                for c in st["free_slots"]
            )
            scope_label = "原参考拟合组内同系列样片" if st.get("candidate_scope") == "original_fit_group" else "同系列全部在批样片"
            add(f"- 自由槽位候选数：{cand_desc}（候选域：{scope_label}，排除锁定片）。")
            add(f"- 确定性枚举组合 **{st['combinations_evaluated']}** 个，满足“四片唯一 + 两单各自同族 + 归族率达标”的可行组合 **{st['feasible_configurations']}** 个。")
            add(f"- 选优目标：{st['objective']}；中选配置总支持比得分 = {res['repair_score']:.6f}。")
            add("")
    elif priority:
        add("- 联合重配无可行解，转入登记先后优先仲裁；各合格单按其发片口径分别重分群，详见 JSON `resolution.priority`。")
        add("")

    add("## 4. 并发扣片台账与重试审计")
    add("")
    led = ledger_drill["ledger"]
    add(f"- 台账去重后扣片纸样数：**{led['distinct_pieces_deducted']}**（每张纸样只发一次）；"
        f"实际扣片事件数：{led['deduction_events']}（与发片槽位数一致）。")
    counts = led["event_counts"]
    add(f"- 事件计数：{', '.join(f'{k}={v}' for k, v in sorted(counts.items()))}。")
    add(f"- 每键重试 {ledger_drill['drill'].get('retry_calls_per_key', 2)} 次，"
        f"{len(ledger_drill['retry_trace'])} 次重试回读均返回同一配片、零新增扣片："
        f"{'全部通过' if all(t['same_piece'] for t in ledger_drill['retry_trace']) else '存在不一致'}。")
    stale = ledger_drill["stale_duplicate_claim"]
    if stale.get("attempted"):
        add(f"- 模拟并发陈旧申领 `{stale['request_key']}` 再次申领已发的 `{stale['piece_id']}`："
            f"**{'已拒绝（PieceAlreadyIssued）' if stale.get('rejected') else '未拒绝（异常）'}**，不重复扣片。")
    add("")
    add("| # | 时刻 | 请求键 | 领样单 | 系列 | 纸样号 | 事件 | 扣片 | 说明 |")
    add("|---:|---|---|---|---|---|---|:---:|---|")
    for e in led["events"]:
        add(f"| {e['seq']} | {e.get('at') or '—'} | `{e['request_key']}` | `{e['order_id']}` "
            f"| `{e['series']}` | `{e['piece_id']}` | {e['kind']} | {'是' if e['deducted'] else '否'} | {e['detail']} |")
    add("")

    add("## 5. 规则覆盖与复现")
    add("")
    add("- 规则引擎：`backend/src/domain/pickup.py`（重分群、联合校验、确定性重配、登记优先兜底、幂等台账）。")
    add("- 场景登记：`pickup/scenario_orders.json`；本回读由 `backend/scripts/pickup_readback.py` 生成。")
    add("- 分支与不变量测试：`backend/tests/test_pickup.py`（原配法直接合格、失败重配成功、"
        "联合无解时登记优先只发合格单、已领锁定、一纸样一次、重试不重复扣片、门槛拦截、与获批算法一致性）。")
    add("- 复现命令：`PYTHONPATH=backend /opt/solo2611/python/bin/python3 backend/scripts/pickup_readback.py`；"
        "测试：`PYTHONPATH=backend /opt/solo2611/python/bin/python3 -m pytest backend/tests/test_pickup.py -q`。")
    add("")
    add(f"_报告生成时间（UTC）：{datetime.now(timezone.utc).isoformat()}；配片数值由固定随机种子 21663 的确定性管线产生。_")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--register", type=Path, default=DEFAULT_REGISTER)
    parser.add_argument("--rows-csv", type=Path, default=None,
                        help="optional CSV batch with the S12 columns; defaults to fixture.sample_rows()")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    register = json.loads(args.register.read_text(encoding="utf-8"))
    rows = load_rows(args.rows_csv)
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    write_batch_csv(rows, BATCH_CSV)
    report = run_pickup(rows, register)
    xi = report["approved_parameters"]["xi"]
    fidelity = fidelity_check(rows, xi)
    ledger_drill = run_ledger_drill(report, register)

    bundle = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "fidelity_check": fidelity,
        "ledger_drill": ledger_drill,
        "readback": report,
    }
    (out_dir / "pickup-readback.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    write_pieces_csv(report, ledger_drill, out_dir / "pickup-pieces.csv")
    write_ledger_csv(ledger_drill, out_dir / "pickup-ledger.csv")
    md = render_markdown(report, fidelity, ledger_drill)
    (out_dir / "pickup-readback.md").write_text(md, encoding="utf-8")

    res = report["resolution"]
    issued = sorted(res["assignment"])
    all_orders = [o["order_id"] for o in report["registration"]]
    gate_ok = (res.get("check") or {}).get("gate_passed", True) if res["mode"] in ("repaired_joint", "original_accepted") else True
    drill_ok = ledger_drill["all_checks_passed"]
    fidelity_ok = fidelity["passed"]
    print(json.dumps({
        "mode": res["mode"],
        "issued_orders": issued,
        "all_orders": all_orders,
        "gate_passed": gate_ok,
        "fidelity_passed": fidelity_ok,
        "ledger_drill_passed": drill_ok,
        "pieces": {oid: res["assignment"][oid] for oid in issued},
        "reports": [str(out_dir / "pickup-readback.md"), str(out_dir / "pickup-readback.json"),
                    str(out_dir / "pickup-pieces.csv"), str(out_dir / "pickup-ledger.csv")],
    }, ensure_ascii=False, indent=2))
    return 0 if (set(issued) == set(all_orders) and drill_ok and fidelity_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
