#!/usr/bin/env python3
"""Single-entry CLI orchestrator for cross-paper-evidence-comparison (Card A)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from decimal import Decimal
from common import (
    BRIEF_MAX_CHARS,
    BRIEF_MAX_TOKENS,
    HARD_MAX_CHARS,
    INSPECT_MAX_CHARS,
    ROOT,
    RULES,
    AccumulatedValidationError,
    ErrorAccumulator,
    absolute,
    as_dict,
    as_list,
    chunks_path,
    compile_final_reply_brief,
    contract,
    decode,
    digest,
    early_partial_result,
    estimate_tokens,
    has_placeholder_guard,
    inventory,
    lines,
    load,
    now,
    paginate_items,
    quote_in_text,
    readable,
    read_trace,
    sanitize_partial_text,
    schema_choices,
    set_batch_roots,
    truncate_text_bounded,
    write,
    write_json,
)
from harness_core.skill_runner import STEPS, StateManager, normalize_step_name

ENTRY = "python3 -B \"$S/scripts/skill_runner.py\""

STEP_FILES = {
    "bootstrap": ["state.json", "partial_diagnostics.json"],
    "inventory": ["corpus_inventory.json", "paragraph_chunks.json", "paragraph_chunks.jsonl", "tables_index.json", "corpus_digest.md"],
    "plan": ["plan_skeleton.json", "payload_skeleton.json", "skeleton_hints.json", "comparison_plan_lock.json", "verified_extraction_cells.json", "plan_errors.json"],
    "execute": ["normalized_values.json", "unit_audit_report.json", "review_overlay_lock.json", "comparison_results.json", "comparison_snapshot.json", "rollback_verification.json", "repro_comparison_audit.py", "payload_template.json", "draft_scaffold.md"],
    "reconcile": ["reconciled_comparison.json", "verified_comparison_snippet.md", "reconcile_errors.json"],
    "compile": ["candidate.json", "compile_args.json"],
    "audit": ["gate_report.json", "audit_errors.json"],
}


def _safe_load_json(path: Path, default=None):
    if path.is_file():
        try:
            return json.loads(decode(readable(path).read_bytes())[0])
        except Exception:
            return {} if default is None else default
    return {} if default is None else default


def _resolve(args) -> dict:
    w = absolute(args.work)
    w.mkdir(parents=True, exist_ok=True)
    inv_file = w / "corpus_inventory.json"
    inv_data = _safe_load_json(inv_file, {}) if inv_file.is_file() else {}
    mgr = StateManager(w)
    st_data = mgr.load() if mgr.exists() else {}

    raw_i = getattr(args, "input", None) or inv_data.get("input") or st_data.get("paths", {}).get("input") or "/input"
    raw_o = getattr(args, "output", None) or inv_data.get("output") or st_data.get("paths", {}).get("output") or "/app/output"
    i = absolute(raw_i)
    o = absolute(raw_o)
    set_batch_roots(w, i, o)

    raw_case = getattr(args, "case", None)
    case_path = absolute(raw_case) if isinstance(raw_case, (str, Path)) and raw_case else (i / "case.json")
    raw_task = getattr(args, "task", None)
    task_path = absolute(raw_task) if isinstance(raw_task, (str, Path)) and raw_task else (i / "task.md")
    raw_wo = getattr(args, "workorder", None)
    wo_path = absolute(raw_wo) if isinstance(raw_wo, (str, Path)) and raw_wo else (i / "comparison-workorder.json")

    return {
        "w": w,
        "i": i,
        "o": o,
        "case": case_path,
        "task": task_path,
        "workorder": wo_path,
        "mgr": mgr,
    }


def _redact(ctx: dict, items: list[str]) -> list[str]:
    repl = [
        (str(ROOT), "$S"),
        (str(ctx["i"]), "$I"),
        (str(ctx["w"]), "$W"),
        (str(ctx["o"]), "$O"),
    ]
    out = []
    for item in items:
        s = str(item)
        for src, dst in repl:
            if src:
                s = s.replace(src, dst)
        out.append(s)
    return out


def _runner_trace(ctx: dict, step: str, status: str, code: int) -> None:
    p = ctx["w"] / "runner_trace.json"
    rows = lines(p) if p.is_file() else []
    rows.append(
        {
            "step": step,
            "status": status,
            "exit_code": code,
            "replay_args": _redact(ctx, sys.argv[1:]),
            "timestamp": now(),
        }
    )
    write_json(p, rows)


def _merge_stage_errors(work: Path, acc: ErrorAccumulator, filename: str) -> None:
    p = work / filename
    if not p.is_file():
        return
    obj = _safe_load_json(p, {})
    details = as_list(obj.get("error_details"))
    if details:
        for item in details:
            acc.add(
                item.get("code", "STAGE_ERROR"),
                item.get("message", ""),
                path=item.get("path", "$"),
                fix_hint=item.get("fix_hint", ""),
            )
    else:
        for msg in as_list(obj.get("blocking_issues")):
            acc.add(
                "STAGE_BLOCKED",
                str(msg)[:300],
                fix_hint="Resolve the reported blocker and resume from this step.",
            )


def _run_script(ctx: dict, name: str, args: list, acc: ErrorAccumulator, error_file: str | None = None):
    cmd = [sys.executable, "-B", str(SCRIPTS / (name + ".py")), *map(str, args)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        if error_file:
            _merge_stage_errors(ctx["w"], acc, error_file)
        _merge_stage_errors(ctx["w"], acc, "blocking_issues.json")
        if not acc.has_errors:
            detail = (proc.stderr or proc.stdout).strip()
            acc.add(
                name.upper() + "_FAILED",
                detail[:320] or f"{name}.py exited {proc.returncode}",
                path="$",
                fix_hint=f"Inspect $W/state.json and re-run {name}.",
            )
        return False, proc
    return True, proc


def _load_context_case(ctx: dict) -> tuple[dict, dict]:
    case_obj = _safe_load_json(ctx["case"], {"case_id": "unknown"})
    wo_obj = _safe_load_json(ctx["workorder"], {})
    if ctx["task"].is_file():
        t_txt = decode(readable(ctx["task"]).read_bytes())[0]
        for s in re.findall(r"```json\s*(.*?)```", t_txt, re.S | re.I):
            try:
                for k, v in as_dict(json.loads(s)).items():
                    case_obj.setdefault(k, v)
            except ValueError:
                pass
    return case_obj, wo_obj


def _do_bootstrap(ctx: dict) -> dict:
    ctx["o"].mkdir(parents=True, exist_ok=True)
    case_obj, wo_obj = _load_context_case(ctx)
    case_id = case_obj.get("case_id") or wo_obj.get("case_id") or "unknown"
    schema, _ = contract({**wo_obj, **case_obj})

    ctx["mgr"].init_or_load(
        skill_dir=ROOT,
        input_dir=ctx["i"] if ctx["i"].exists() else None,
        output_dir=ctx["o"],
        case_id=case_id,
    )

    req_fields = set()
    for group in schema_choices(schema, schema):
        for s in group:
            if isinstance(s, dict):
                req_fields.update(as_list(s.get("required")))
    uncomputed = sorted(
        req_fields - {"case_id", "status", "sources", "uncertainty", "change_records"}
    )

    if not (ctx["w"] / "candidate.json").is_file():
        result = early_partial_result(
            case_id,
            schema,
            [],
            ["comparison bootstrapped; corpus inventory and synthesis pending"],
        )
        if "workorder_id" in result:
            result["workorder_id"] = wo_obj.get("workorder_id") or wo_obj.get("id") or case_id
        write(ctx["o"] / "result.json", result)

    next_cmd = f"{ENTRY} inventory --work \"$W\" --input \"$I\" --output \"$O\" --bootstrap"
    diag = {
        "stage": "bootstrap",
        "case_id": case_id,
        "status": "partial",
        "pipeline_status": "in_progress",
        "blocking_issues": [],
        "uncomputed_required_fields": uncomputed,
        "bootstrap_only": True,
        "bootstrap_placeholder_only": True,
        "result_fallback": False,
        "next_cmd": next_cmd,
        "timestamp": now(),
    }
    write_json(ctx["w"] / "partial_diagnostics.json", diag)
    missing_label = ", ".join(uncomputed[:6]) or "pending_inventory"
    brief = compile_final_reply_brief(
        status="partial",
        deliverables=["result.json", "final_reply_brief.md"],
        findings=[f"已完成 bootstrap 阶段（case_id={case_id}），已初始化契约合法的阶段性 result.json 与 state.json。"],
        warnings_or_gaps=[f"待盘点与核验字段: {missing_label}"],
        next_cmd=next_cmd,
        max_tokens=BRIEF_MAX_TOKENS,
        max_chars=BRIEF_MAX_CHARS,
    )
    write(ctx["o"] / "final_reply_brief.md", brief)
    ctx["mgr"].record_step_ok(
        "bootstrap",
        artifacts={"result": "result.json", "partial_diagnostics": "partial_diagnostics.json"},
        next_cmd=next_cmd,
        status="bootstrapped",
        case_id=case_id,
    )
    _runner_trace(ctx, "bootstrap", "ok", 0)
    return {
        "step": "bootstrap",
        "case_id": case_id,
        "status": "partial",
        "uncomputed_required_fields": uncomputed,
        "next_cmd": next_cmd,
    }


def _emit_comparison_skeletons(ctx: dict) -> dict:
    inv = inventory(ctx["w"])
    order = inv["workorder"]
    case_obj = inv["case"]
    schema, _ = contract({**order, **case_obj})
    rows = lines(chunks_path(ctx["w"], write_mode=False))

    wo_id = order.get("workorder_id") or order.get("id") or inv["case_id"]
    rq = order.get("research_question") or case_obj.get("research_question")
    if not rq:
        for ln in (inv.get("task") or "").splitlines():
            s = ln.strip().lstrip("# ").strip()
            if s and not s.startswith("|") and not s.startswith("```"):
                rq = s
                break
    rq = rq or "Cross-paper evidence comparison on workorder question"

    cf_raw = (
        order.get("common_fields")
        or order.get("common_field_schema")
        or order.get("required_fields")
        or order.get("target_fields")
        or ["task", "metric", "raw_value", "raw_unit", "material", "pollutant"]
    )
    common_fields = [
        x if isinstance(x, str) else x.get("field_id") or x.get("name") or x.get("field") or x.get("key") or x.get("id")
        for x in cf_raw
    ]
    locks = {
        **{k: True for k in as_dict(order.get("anti_pooling_locks"))},
        "distinct_documents": True,
        "all_dimensions": True,
        "retain_gaps": True,
    }
    policy = as_dict(order.get("budget_tolerance"))

    plan_skel = {
        "workorder_id": wo_id,
        "research_question": rq,
        "common_field_schema": common_fields,
        "anti_pooling_locks": locks,
        "budget_tolerance_policy": policy,
        "extracted_arms": [],
        "numeric_claims": [],
    }

    payload_skel = {
        "claims": [],
        "workflow_responses": [
            {
                "id": item if isinstance(item, str) else (item.get("id") or item.get("item_id")),
                "answer": "",
                "claim_ids": [],
            }
            for item in (order.get("workflow_items") or [])
        ],
        "uncertainty": [
            "Conclusions reflect only verified conditions in the provided local corpus snapshot."
        ],
        "contract_values": {},
        "status": "partial" if (inv.get("faults") or sum(d["status"] != "unreadable" for d in inv["documents"]) < 2) else "complete",
    }

    doc_hints = []
    for d in inv["documents"]:
        did = str(d["source_document_id"])
        sample_anchors = [
            {
                "paragraph_id": r["paragraph_id"],
                "evidence_anchor": r["evidence_anchor"],
                "preview": r["text"][:140],
            }
            for r in rows
            if str(r["source_document_id"]) == did and not r.get("in_references") and r.get("kind") == "paragraph"
        ][:3]
        doc_hints.append(
            {
                "source_document_id": d["source_document_id"],
                "status": d["status"],
                "issues": d.get("issues", []),
                "sample_anchors": sample_anchors,
            }
        )

    req_contract = set()
    for group in schema_choices(schema, schema):
        for s in group:
            if isinstance(s, dict):
                req_contract.update(as_list(s.get("required")))

    hints = {
        "case_id": inv["case_id"],
        "workorder_id": wo_id,
        "research_question": rq,
        "documents": doc_hints,
        "common_field_schema": common_fields,
        "budget_fields": order.get("budget_fields") or [],
        "budget_tolerance_policy": policy,
        "anti_pooling_locks": locks,
        "workflow_items": order.get("workflow_items") or [],
        "required_contract_fields": sorted(req_contract),
        "claims_categories": load(ROOT / "config/comparability_and_unit_rules.yaml")["claims_categories"],
        "arm_item_schema": {
            "arm_id": "<A1>",
            "source_document_id": "<DOC_ID>",
            "paragraph_id": "<PARA_ID>",
            "evidence_anchor": "<DOC_ID:PARA_ID:p1:l1-1>",
            "evidence_quote": "<verbatim shortest sufficient quote>",
            "task": "<task_label>",
            "metric": "<metric_label>",
            "raw_value": "<decimal_string>",
            "raw_unit": "<unit_or_fraction>",
            "material": "<material_label>",
            "pollutant": "<pollutant_or_target>",
            "budget": {"dose": {"value": "<val>", "unit": "<unit>"}},
            "unreported_fields": ["<missing_field_or_budget_key>"],
            "value_scale_explicit": True,
        },
    }

    if has_placeholder_guard(plan_skel) or has_placeholder_guard(payload_skel) or has_placeholder_guard(hints):
        raise ValueError("Skeleton unexpectedly contained disallowed placeholder token")

    write_json(ctx["w"] / "plan_skeleton.json", plan_skel)
    write_json(ctx["w"] / "payload_skeleton.json", payload_skel)
    write_json(ctx["w"] / "skeleton_hints.json", hints)
    return {
        "skeleton_written": True,
        "plan_skeleton": "plan_skeleton.json",
        "payload_skeleton": "payload_skeleton.json",
        "skeleton_hints": "skeleton_hints.json",
    }


def _populate_contract_values(schema: dict, core: dict, unc: list[str], inv: dict) -> dict:
    known = set(core.keys()) | {
        "case_id",
        "workorder_id",
        "status",
        "summary",
        "sources",
        "claims",
        "workflow_responses",
        "uncertainty",
        "change_records",
        "core_sha256",
    }
    out = {}
    for grp in schema_choices(schema, schema):
        for s in grp:
            if not isinstance(s, dict):
                continue
            props = as_dict(s.get("properties"))
            for req in as_list(s.get("required")):
                if req in known or req in out:
                    continue
                pspec = as_dict(props.get(req))
                ptype = pspec.get("type")
                if ptype == "array":
                    out[req] = list(unc) if unc else ["Conclusions apply only to verified local corpus conditions."]
                elif ptype == "string":
                    out[req] = "; ".join(unc[:2]) if unc else "Verified local corpus comparison."
                elif ptype == "object":
                    out[req] = {}
                elif ptype in ("integer", "number"):
                    out[req] = 0
                elif ptype == "boolean":
                    out[req] = True
                else:
                    out[req] = list(unc)
    return out


def _generate_payload_and_scaffold(ctx: dict) -> tuple[dict, str]:
    inv = inventory(ctx["w"])
    core = load(ctx["w"] / "comparison_results.json")
    norm_vals = core["normalized_values"]
    s = core["conservation_summary"]
    matrix = core["common_field_matrix"]
    subsets = core["comparable_subsets"]
    conflicts = core["conflict_attributions"]
    gaps = core["unreported_conditions"]
    noncomp = core["noncomparable_conditions"]
    rules = load(ROOT / "config/comparability_and_unit_rules.yaml")
    cats = rules["claims_categories"]
    schema, _ = contract({**inv["workorder"], **inv["case"]})

    all_arms = [r["arm_id"] for r in matrix] or ["A1"]
    rep_arms = []
    _seen_rep_docs = set()
    for r in matrix:
        did_r = r.get("source_document_id")
        if did_r not in _seen_rep_docs:
            _seen_rep_docs.add(did_r)
            rep_arms.append(r["arm_id"])
        if len(rep_arms) >= 2:
            break
    if not rep_arms:
        rep_arms = all_arms[:2]
    sub0 = subsets[0] if subsets else None
    sub_arms = sub0["member_arms"] if sub0 else rep_arms[:2]
    conflict_arms = conflicts[0]["arm_ids"] if conflicts else rep_arms[:2]
    gap_arms = sorted({g["arm_id"] for g in gaps if g.get("arm_id")})[:2] or rep_arms[:1]
    missing_mw_arms = [nv["arm_id"] for nv in norm_vals if nv.get("unit_conversion_status") == "unconvertible_missing_mw"]

    partial_needed = bool(
        inv["faults"]
        or s["unreadable_or_corrupt_docs"]
        or not s["multi_document_satisfied"]
        or any(g["reason"] == "not_compared" for g in gaps)
    )

    n_docs = s["distinct_docs"]
    n_arms = s["total_study_arms"]
    n_pairs = s["total_cross_doc_pairs"]
    n_noncomp = s["noncomparable_pairs_count"]
    n_gaps = s["unreported_conditions_count"]
    n_grounded = s["verified_grounded_cells"]
    n_comp_pairs = s["comparable_pairs_count"]
    n_conf_dir = s["conflicting_findings_count"]
    n_indet = s["indeterminate_findings_count"]
    n_corpus_docs = s["total_corpus_docs"]

    if not s["multi_document_satisfied"]:
        c_texts = {
            cats[0]: f"仅核对单篇有效文献（比较文献总数 {n_docs}，研究臂总数 {n_arms}）的共同字段与原文非参考文献段落锚点。",
            cats[1]: "单篇研究臂数值与单位已按原文显式标度重算复核，缺失分子量等不可换算项保留原单位。",
            cats[2]: "仅单一有效文献，不满足多篇（>=2 独立文献）六维可比门槛，未组建可比子集。",
            cats[3]: "仅单篇研究臂数据，未进行跨文献合并或池化，保持状态为 partial。",
            cats[4]: f"已保留全部 {n_gaps} 项未报告或缺失文献披露，供后续补充完整语料核对。",
            cats[5]: "账本守恒已通过核对，当前结论仅反映本地单篇可读证据快照。",
        }
    else:
        sub_summaries = []
        for s_idx, sb in enumerate(subsets[:3]):
            st = sb["statistics"]
            sid, sn, smet, smed, smin, smax, sunit = sb["subset_id"], st["n"], sb["metric"], st["median"], st["min"], st["max"], sb["unit"]
            prefix = f"{sid}" if s_idx == 0 else "另有同质子集"
            sub_summaries.append(f"{prefix}（n={sn}，指标 {smet}，median={smed} {sunit}，区间 {smin}–{smax} {sunit}）")
        mw_joined = ", ".join(missing_mw_arms[:4])
        mw_note = f"；其中 {mw_joined} 因缺分子量保留原单位（unconvertible_missing_mw）" if missing_mw_arms else ""
        c1_txt = f"比较文献总数 {n_docs}，研究臂总数 {n_arms}，已验证 {n_grounded} 个共同字段并全部绑定非参考文献段落锚点与原句。"
        c2_txt = f"全部研究臂定量指标与预算条件已按显式标度与换算规则重算复核（误差<=1e-9）{mw_note}。"
        noncomp_reasons = sorted({r for nc in noncomp for r in nc.get("reasons", [])})
        reasons_joined = ", ".join(noncomp_reasons[:4])
        reason_tail = f"（阻断原因: {reasons_joined}）" if noncomp_reasons else ""
        c3_txt = f"对 {n_pairs} 组跨文献配对逐对核验 task/metric/units/material/pollutant/budget 六维，确认 {n_comp_pairs} 组可比配对与 {n_noncomp} 组不可比配对{reason_tail}。"
        if sub0:
            sub_joined = "; ".join(sub_summaries)
            c4_txt = f"同质可比子集 {sub_joined}；异质材料、染料、数据集、指标或超容差预算严格隔离不混合池化。"
        else:
            c4_txt = f"各研究臂在六维条件上存在差异（{n_noncomp} 组不可比配对），未合并形成同质可比子集。"
        conf_txt = (
            f"发现 {n_conf_dir} 组方向冲突与 {n_indet} 组未决差异，均保留双方原文依据且不作无证据因果外推"
            if conflicts
            else "跨臂差异已按六维条件单列"
        )
        c5_txt = f"{conf_txt}；共记录 {n_gaps} 项未报告/未纳入比对条件供人工复核。"
        c6_txt = f"语料 {n_corpus_docs} 篇、研究臂 {n_arms} 个、可比子集 {len(subsets)} 个、不可比配对 {n_noncomp} 组与未报告条件 {n_gaps} 项全部守恒闭合，结论仅限当前本地离线语料快照。"
        c_texts = {
            cats[0]: c1_txt,
            cats[1]: c2_txt,
            cats[2]: c3_txt,
            cats[3]: c4_txt,
            cats[4]: c5_txt,
            cats[5]: c6_txt,
        }

    claims = []
    for idx, cat in enumerate(cats, 1):
        cid = f"C{idx}"
        if cat == "anti_pooling_and_subset_synthesis" and sub0:
            item = {
                "claim_id": cid,
                "category": cat,
                "text": c_texts[cat],
                "arm_ids": list(sub_arms),
                "subset_id": sub0["subset_id"],
            }
        elif cat == "conflict_attribution_and_gaps":
            item = {
                "claim_id": cid,
                "category": cat,
                "text": c_texts[cat],
                "arm_ids": list(dict.fromkeys(conflict_arms + gap_arms))[:2] or rep_arms[:1],
            }
        elif cat == "conservation_and_boundaries":
            item = {
                "claim_id": cid,
                "category": cat,
                "text": c_texts[cat],
                "arm_ids": list(rep_arms[:1]),
            }
        elif cat == "unit_normalization_and_recalc":
            conv_arms = [nv["arm_id"] for nv in core.get("normalized_values", []) if nv.get("unit_conversion_status") not in ("identity", "")]
            item = {
                "claim_id": cid,
                "category": cat,
                "text": c_texts[cat],
                "arm_ids": (conv_arms[:1] or rep_arms[:1]),
            }
        else:
            item = {
                "claim_id": cid,
                "category": cat,
                "text": c_texts[cat],
                "arm_ids": list(sub_arms[:2] if (sub0 and idx == 3) else rep_arms[:2]),
            }
        claims.append(item)

    wf_items = inv["workorder"].get("workflow_items") or []
    wf_responses = []
    excluded_docs = sorted({r["source_document_id"] for r in matrix if r.get("pooled_blocked")})
    for item in wf_items:
        key = item if isinstance(item, str) else (item.get("id") or item.get("item_id"))
        if s["multi_document_satisfied"] and sub0:
            sub_parts = []
            for sb in subsets[:3]:
                sid, docs_j, smet, smed, sunit = sb["subset_id"], ",".join(map(str, sb["member_docs"])), sb["metric"], sb["statistics"]["median"], sb["unit"]
                sub_parts.append(f"{sid}({docs_j}; {smet} median={smed} {sunit})")
            sub_str = ", ".join(sub_parts)
            excl_j = ", ".join(map(str, excluded_docs[:6]))
            excl_str = f"；被隔离未池化文献包括 {excl_j}" if excluded_docs else ""
            ans = f"仅同质满足六维可比门槛的子集纳入合并统计：{sub_str}{excl_str}，未报告或冲突条件已单列。"
        elif not s["multi_document_satisfied"]:
            ans = "仅存在单篇可读文献，不满足多文献对比条件（>=2 独立文献），保留单篇证据与缺口，保持 partial。"
        else:
            ans = f"各研究臂均未同时通过六维可比门槛（{n_noncomp} 组不可比配对），不进行跨文献定量池化，保留各自证据与缺口。"
        wf_responses.append({"id": key, "answer": ans, "claim_ids": ["C3", "C4", "C5"]})

    unc = []
    if gaps:
        gap_summary = ", ".join(str(g.get("source_document_id")) + ":" + str(g.get("field")) for g in gaps[:5])
        unc.append(f"存在未报告或未参与可比合并的条件共 {len(gaps)} 项（如 {gap_summary}），不得外推分离单因素因果。")
    if missing_mw_arms:
        mw_j = ", ".join(missing_mw_arms[:4])
        unc.append(f"研究臂 {mw_j} 缺少分子量，保留原单位（unconvertible_missing_mw），不与摩尔浓度强制换算。")
    if conflicts:
        conf_pairs = [c for c in conflicts if c.get("verdict") == "conflicting"]
        if conf_pairs:
            cp = conf_pairs[0]
            cp_arms = "/".join(cp["arm_ids"])
            cp_dims = ", ".join(cp.get("conflict_attribution_dimensions", [])[:3])
            unc.append(f"研究臂 {cp_arms} 存在方向冲突（{cp_dims}），保留双方证据与混杂条件。")
    if inv["faults"]:
        faults_j = ", ".join(inv["faults"][:3])
        unc.append(f"语料控制或文件存在故障记录（{faults_j}），已作为局部边界披露。")
    if not unc:
        unc.append("结论仅反映当前本地离线语料快照在已核对实验条件下的局部结果，不包含未报告协变量。")

    contract_vals = _populate_contract_values(schema, core, unc, inv)

    payload_tpl = {
        "claims": claims,
        "workflow_responses": wf_responses,
        "uncertainty": unc,
        "contract_values": contract_vals,
        "status": "partial" if partial_needed else "complete",
    }

    title_line = "# 跨论文证据对照（单篇局部快照）" if not s["multi_document_satisfied"] else "# 跨论文证据对照（本地语料快照）"
    draft_lines = [title_line] + [f"- {c_texts[cats[idx]]} [C{idx + 1}]" for idx in range(len(cats))]
    draft_txt = "\n".join(draft_lines) + "\n"

    write_json(ctx["w"] / "payload_template.json", payload_tpl)
    write(ctx["w"] / "draft_scaffold.md", draft_txt)
    return payload_tpl, draft_txt
def _cmd_bootstrap(ctx: dict, args) -> int:
    res = _do_bootstrap(ctx)
    print(truncate_text_bounded(json.dumps(res, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_inventory(ctx: dict, args) -> int:
    acc = ErrorAccumulator("inventory")
    ctx["o"].mkdir(parents=True, exist_ok=True)
    if args.bootstrap and not ctx["mgr"].exists():
        _do_bootstrap(ctx)
    inv_args = ["--work", ctx["w"], "--input", ctx["i"], "--output", ctx["o"]]
    if args.workorder:
        inv_args += ["--workorder", args.workorder]
    if getattr(args, "materials_dir", None):
        inv_args += ["--materials-dir", args.materials_dir]
    if args.stdlib_only:
        inv_args += ["--stdlib-only"]
    ok, _ = _run_script(ctx, "corpus_and_workorder_inventory", inv_args, acc)
    if not ok:
        if ctx["mgr"].exists():
            ctx["mgr"].record_step_fail("inventory", acc)
        _runner_trace(ctx, "inventory", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    inv = inventory(ctx["w"])
    if args.bootstrap or not ctx["mgr"].exists():
        ctx["mgr"].init_or_load(
            skill_dir=ROOT,
            input_dir=ctx["i"],
            output_dir=ctx["o"],
            case_id=inv["case_id"],
        )
    if args.bootstrap:
        _emit_comparison_skeletons(ctx)

    next_cmd = f"{ENTRY} plan --work \"$W\" --emit-skeleton"
    diag = {
        "stage": "inventory",
        "case_id": inv["case_id"],
        "status": "partial",
        "pipeline_status": "in_progress",
        "blocking_issues": [],
        "advisory_issues": inv.get("faults", []),
        "uncomputed_required_fields": ["common_field_matrix", "comparable_subsets"],
        "bootstrap_only": False,
        "bootstrap_placeholder_only": False,
        "result_fallback": False,
        "next_cmd": next_cmd,
        "timestamp": now(),
    }
    write_json(ctx["w"] / "partial_diagnostics.json", diag)
    if not (ctx["o"] / "final_reply_brief.md").is_file() or args.bootstrap:
        brief = compile_final_reply_brief(
            status="partial",
            deliverables=["result.json", "final_reply_brief.md"],
            findings=[
                "已完成语料盘点（case_id=" + str(inv["case_id"]) + "），识别文献 " + str(len(inv["documents"])) + " 篇。",
            ],
            warnings_or_gaps=inv.get("faults", [])[:2] or ["待执行研究臂抽取与可比性核验"],
            next_cmd=next_cmd,
            max_tokens=BRIEF_MAX_TOKENS,
            max_chars=BRIEF_MAX_CHARS,
        )
        write(ctx["o"] / "final_reply_brief.md", brief)

    ctx["mgr"].record_step_ok(
        "inventory",
        artifacts={"inventory": "corpus_inventory.json", "chunks": chunks_path(ctx["w"], write_mode=False).name},
        next_cmd=next_cmd,
        advisory_issues=inv.get("faults", []),
        case_id=inv["case_id"],
    )
    _runner_trace(ctx, "inventory", "ok", 0)
    out = {
        "step": "inventory",
        "case_id": inv["case_id"],
        "documents": len(inv["documents"]),
        "readable_documents": sum(d["status"] != "unreadable" for d in inv["documents"]),
        "faults": len(inv.get("faults", [])),
        "skeleton_emitted": bool(args.bootstrap),
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_inspect(ctx: dict, args) -> int:
    cmd = [sys.executable, "-B", str(SCRIPTS / "inspect_comparison_corpus.py"), "--work", str(ctx["w"])]
    for flag in ("list", "workorder", "tables", "metrics", "conditions", "faults", "workflows", "skeleton_hints", "contract", "state", "case", "task"):
        if getattr(args, flag, False):
            cmd.append("--" + flag.replace("_", "-"))
    for opt in ("doc", "para", "search", "regex", "cursor"):
        val = getattr(args, opt, None)
        if val is not None:
            cmd += ["--" + opt, str(val)]
    cmd += ["--limit", str(max(1, min(50, args.limit))), "--offset", str(max(0, args.offset)), "--max-chars", str(max(80, min(INSPECT_MAX_CHARS, args.max_chars)))]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        err_out = (proc.stderr or proc.stdout).strip()
        print(truncate_text_bounded(err_out or "BLOCKED inspect failed", HARD_MAX_CHARS), file=sys.stderr)
        return proc.returncode
    _runner_trace(ctx, "inspect", "ok", 0)
    print(truncate_text_bounded(proc.stdout.rstrip("\n"), INSPECT_MAX_CHARS))
    return 0


def _cmd_plan(ctx: dict, args) -> int:
    acc = ErrorAccumulator("plan")
    if not ctx["mgr"].exists():
        inv = inventory(ctx["w"])
        ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=Path(inv["input"]), output_dir=Path(inv["output"]), case_id=inv["case_id"])

    if args.emit_skeleton:
        res = _emit_comparison_skeletons(ctx)
        _runner_trace(ctx, "plan_emit_skeleton", "ok", 0)
        next_cmd = f"{ENTRY} plan --work \"$W\" --plan \"$W/comparison_plan.json\""
        print(truncate_text_bounded(json.dumps({"step": "plan_emit_skeleton", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
        return 0

    plan_path = Path(args.plan) if args.plan else (ctx["w"] / "comparison_plan.json")
    if not plan_path.is_file():
        acc.add("PLAN_MISSING", f"Plan file not found: {plan_path}", path="$", fix_hint="Run `plan --emit-skeleton`, write grounded $W/comparison_plan.json, and re-run.")
        write_json(ctx["w"] / "plan_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("plan", acc, next_cmd=f"{ENTRY} plan --work \"$W\" --plan \"$W/comparison_plan.json\"")
        _runner_trace(ctx, "plan", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    target_plan = ctx["w"] / "comparison_plan.json"
    if plan_path.resolve() != target_plan.resolve():
        write(target_plan, _safe_load_json(plan_path, {}))

    ver_args = ["--work", ctx["w"]]
    if args.stdlib_only:
        ver_args += ["--stdlib-only"]
    ok, _ = _run_script(ctx, "common_field_and_trace_verifier", ver_args, acc, error_file="plan_errors.json")
    if not ok or acc.has_errors:
        write_json(ctx["w"] / "plan_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("plan", acc, next_cmd=f"{ENTRY} plan --work \"$W\" --plan \"$W/comparison_plan.json\"")
        _runner_trace(ctx, "plan", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    arms = load(ctx["w"] / "verified_extraction_cells.json")
    next_cmd = f"{ENTRY} execute --work \"$W\" --rollback-verify"
    ctx["mgr"].record_step_ok(
        "plan",
        artifacts={"plan_lock": "comparison_plan_lock.json", "cells": "verified_extraction_cells.json"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "plan", "ok", 0)
    print(truncate_text_bounded(json.dumps({"step": "plan", "plan_valid": True, "verified_arms": len(arms), "next_cmd": next_cmd}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_execute(ctx: dict, args) -> int:
    if args.rollback_to:
        target = normalize_step_name(args.rollback_to)
        idx = STEPS.index(target)
        for sname in STEPS[idx:]:
            for fname in STEP_FILES.get(sname, []):
                fp = ctx["w"] / fname
                if fp.is_file():
                    fp.unlink()
        if not ctx["mgr"].exists():
            inv = inventory(ctx["w"])
            ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=Path(inv["input"]), output_dir=Path(inv["output"]), case_id=inv["case_id"])
        st = ctx["mgr"].rollback_to(target)
        _runner_trace(ctx, "rollback", "ok", 0)
        print(truncate_text_bounded(json.dumps({"rolled_back_to": target, "completed_steps": st["completed_steps"], "resume_from_hint": st.get("resume_from_hint")}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
        return 0

    acc = ErrorAccumulator("execute")
    if not ctx["mgr"].exists():
        inv = inventory(ctx["w"])
        ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=Path(inv["input"]), output_dir=Path(inv["output"]), case_id=inv["case_id"])

    recalc_args = ["--work", ctx["w"]]
    if args.stdlib_only:
        recalc_args += ["--stdlib-only"]
    ok1, _ = _run_script(ctx, "unit_and_value_recalculator", recalc_args, acc)
    ok2 = False
    if ok1:
        synth_args = ["--work", ctx["w"]]
        if args.review_overlay:
            synth_args += ["--review-overlay", args.review_overlay]
        if args.stdlib_only:
            synth_args += ["--stdlib-only"]
        ok2, _ = _run_script(ctx, "comparability_and_synthesis_engine", synth_args, acc)
    ok3 = True
    if ok1 and ok2 and args.rollback_verify:
        rb_args = ["--work", ctx["w"], "--rollback-verify"]
        if args.stdlib_only:
            rb_args += ["--stdlib-only"]
        ok3, _ = _run_script(ctx, "comparability_and_synthesis_engine", rb_args, acc)

    if not (ok1 and ok2 and ok3) or acc.has_errors:
        write_json(ctx["w"] / "execute_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("execute", acc, next_cmd=f"{ENTRY} execute --work \"$W\" --rollback-verify")
        _runner_trace(ctx, "execute", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    _generate_payload_and_scaffold(ctx)
    core = load(ctx["w"] / "comparison_results.json")
    next_cmd = f"{ENTRY} reconcile --work \"$W\" --scaffold-draft --payload \"$W/comparison_payload.json\""
    ctx["mgr"].record_step_ok(
        "execute",
        artifacts={
            "normalized_values": "normalized_values.json",
            "comparison_results": "comparison_results.json",
            "payload_template": "payload_template.json",
            "draft_scaffold": "draft_scaffold.md",
        },
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "execute", "ok", 0)
    out = {
        "step": "execute",
        "comparable_subsets": len(core["comparable_subsets"]),
        "noncomparable_conditions": len(core["noncomparable_conditions"]),
        "unreported_conditions": len(core["unreported_conditions"]),
        "core_sha256": digest(core),
        "rollback_verified": bool(args.rollback_verify),
        "payload_template": "payload_template.json",
        "draft_scaffold": "draft_scaffold.md",
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_reconcile(ctx: dict, args) -> int:
    acc = ErrorAccumulator("reconcile")
    if not ctx["mgr"].exists():
        inv = inventory(ctx["w"])
        ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=Path(inv["input"]), output_dir=Path(inv["output"]), case_id=inv["case_id"])

    if args.scaffold_draft:
        if not (ctx["w"] / "draft_scaffold.md").is_file() and (ctx["w"] / "comparison_results.json").is_file():
            _generate_payload_and_scaffold(ctx)
        if (ctx["w"] / "draft_scaffold.md").is_file() and not (ctx["w"] / "draft.md").is_file():
            write(ctx["w"] / "draft.md", (ctx["w"] / "draft_scaffold.md").read_text("utf-8"))

    if args.draft:
        dp = Path(args.draft)
        if dp.is_file() and dp.resolve() != (ctx["w"] / "draft.md").resolve():
            write(ctx["w"] / "draft.md", readable(dp).read_text("utf-8"))

    payload_src = Path(args.payload) if args.payload else (ctx["w"] / "comparison_payload.json")
    if not payload_src.is_file() and (ctx["w"] / "payload_template.json").is_file():
        payload_src = ctx["w"] / "payload_template.json"
    if not payload_src.is_file():
        acc.add("PAYLOAD_MISSING", f"Payload file not found: {payload_src}", path="$", fix_hint="Run execute or provide --payload $W/comparison_payload.json.")
        write_json(ctx["w"] / "reconcile_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("reconcile", acc, next_cmd=f"{ENTRY} reconcile --work \"$W\" --scaffold-draft --payload \"$W/comparison_payload.json\"")
        _runner_trace(ctx, "reconcile", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    target_payload = ctx["w"] / "comparison_payload.json"
    if payload_src.resolve() != target_payload.resolve():
        write(target_payload, _safe_load_json(payload_src, {}))

    ok, _ = _run_script(ctx, "comparison_reconciler", ["--work", ctx["w"]], acc, error_file="reconcile_errors.json")
    if not ok or acc.has_errors:
        write_json(ctx["w"] / "reconcile_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("reconcile", acc, next_cmd=f"{ENTRY} reconcile --work \"$W\" --payload \"$W/comparison_payload.json\"")
        _runner_trace(ctx, "reconcile", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    rec = load(ctx["w"] / "reconciled_comparison.json")
    next_cmd = f"{ENTRY} compile --work \"$W\" --append-missing-claims"
    ctx["mgr"].record_step_ok(
        "reconcile",
        artifacts={"reconciled": "reconciled_comparison.json", "snippet": "verified_comparison_snippet.md"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "reconcile", "ok", 0)
    print(truncate_text_bounded(json.dumps({"step": "reconcile", "partial_required": rec["partial_required"], "core_sha256": rec["core_sha256"], "next_cmd": next_cmd}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_compile(ctx: dict, args) -> int:
    acc = ErrorAccumulator("compile")
    if not ctx["mgr"].exists():
        inv = inventory(ctx["w"])
        ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=Path(inv["input"]), output_dir=Path(inv["output"]), case_id=inv["case_id"])

    if args.draft_report:
        dp = Path(args.draft_report)
        if dp.is_file() and dp.resolve() != (ctx["w"] / "draft.md").resolve():
            write(ctx["w"] / "draft.md", readable(dp).read_text("utf-8"))

    comp_args = ["--work", ctx["w"]]
    if args.projection:
        comp_args += ["--projection", args.projection]
    if args.append_missing_claims:
        comp_args += ["--append-missing-claims"]
    if args.stdlib_only:
        comp_args += ["--stdlib-only"]

    ok, _ = _run_script(ctx, "contract_compiler", comp_args, acc)
    if not ok or acc.has_errors:
        write_json(ctx["w"] / "compile_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("compile", acc, next_cmd=f"{ENTRY} compile --work \"$W\" --append-missing-claims")
        _runner_trace(ctx, "compile", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    cand = load(ctx["w"] / "candidate.json")
    next_cmd = f"{ENTRY} audit --work \"$W\""
    ctx["mgr"].record_step_ok(
        "compile",
        artifacts={"candidate": "candidate.json", "result": "result.json", "report": "comparison_report.md"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "compile", "ok", 0)
    print(truncate_text_bounded(json.dumps({"step": "compile", "candidate_status": cand.get("status"), "core_sha256": cand.get("core_sha256"), "next_cmd": next_cmd}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_audit(ctx: dict, args) -> int:
    acc = ErrorAccumulator("audit")
    ok, _ = _run_script(ctx, "consistency_auditor", ["--work", ctx["w"]], acc)
    gate = _safe_load_json(ctx["w"] / "gate_report.json", {})
    if not ok or acc.has_errors or not gate.get("audit_passed"):
        for item in as_list(gate.get("error_details")):
            acc.add(item.get("code", "AUDIT_GATE_FAILED"), item.get("message", ""), path=item.get("path", "$"), fix_hint=item.get("fix_hint", ""))
        if not acc.has_errors:
            acc.add("AUDIT_FAILED", "Consistency audit gates failed", path="$", fix_hint="Inspect $W/gate_report.json.")
        write_json(ctx["w"] / "audit_errors.json", acc.to_dict())
        _runner_trace(ctx, "audit", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    repro_p = ctx["o"] / "repro_comparison_audit.py"
    repro_proc = subprocess.run([sys.executable, "-B", "-I", str(repro_p)], capture_output=True, text=True, timeout=60)
    res = load(ctx["o"] / "result.json")
    brief_txt = (ctx["o"] / "final_reply_brief.md").read_text("utf-8")
    jsonl_cnt = len(list(ctx["w"].rglob("*.jsonl"))) + len(list(ctx["o"].rglob("*.jsonl")))

    _runner_trace(ctx, "audit", "ok", 0)
    summary = {
        "step": "audit",
        "gate_status": gate.get("status"),
        "gates_passed": gate.get("gates_passed"),
        "result_status": res.get("status"),
        "brief_tokens": round(estimate_tokens(brief_txt), 2),
        "repro_ok": repro_proc.returncode == 0 and res.get("core_sha256", "") in repro_proc.stdout,
        "jsonl_count": jsonl_cnt,
    }
    print(truncate_text_bounded(json.dumps(summary, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_status(ctx: dict, args) -> int:
    st = ctx["mgr"].load() if ctx["mgr"].exists() else {"status": "uninitialized"}
    diag = _safe_load_json(ctx["w"] / "partial_diagnostics.json", {})
    gate = _safe_load_json(ctx["w"] / "gate_report.json", {})
    view = {
        "case_id": st.get("case_id"),
        "status": st.get("status"),
        "current_step": st.get("current_step"),
        "completed_steps": st.get("completed_steps", []),
        "failed_step": st.get("failed_step"),
        "blocking_issues": st.get("blocking_issues", [])[:10],
        "resume_from_hint": st.get("resume_from_hint"),
        "next_cmd": st.get("next_cmd"),
        "gate_status": gate.get("status"),
        "gates_passed": gate.get("gates_passed"),
        "uncomputed_required_fields": diag.get("uncomputed_required_fields", []),
    }
    print(truncate_text_bounded(json.dumps(view, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_probe(ctx: dict, args) -> int:
    rest = list(args.probe_cmd or [])
    if rest and rest[0] == "--":
        rest = rest[1:]
    cmd = [sys.executable, "-B", str(SCRIPTS / "tool_runner.py"), "--work", str(ctx["w"]), *rest]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(5, args.timeout))
    if proc.returncode != 0:
        print(truncate_text_bounded((proc.stderr or proc.stdout).strip() or "BLOCKED probe", HARD_MAX_CHARS), file=sys.stderr)
        return proc.returncode
    print(truncate_text_bounded(proc.stdout.strip(), HARD_MAX_CHARS))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skill_runner.py", description="Card A single-entry runner for cross-paper-evidence-comparison")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp, with_io=True):
        sp.add_argument("--work", required=True)
        if with_io:
            sp.add_argument("--input")
            sp.add_argument("--output")
            sp.add_argument("--case")
            sp.add_argument("--task")
            sp.add_argument("--workorder")
            sp.add_argument("--materials-dir")
        sp.add_argument("--stdlib-only", action="store_true")

    add_common(sub.add_parser("bootstrap", help="Initialize contract-valid partial outputs and state.json"))

    inv_p = sub.add_parser("inventory", help="Inventory corpus and workorder")
    add_common(inv_p)
    inv_p.add_argument("--bootstrap", action="store_true")

    ins_p = sub.add_parser("inspect", help="Bounded <=2800-char corpus/workorder inspection")
    add_common(ins_p, with_io=False)
    for flag in "list workorder tables metrics conditions faults workflows skeleton-hints contract state case task".split():
        ins_p.add_argument("--" + flag, action="store_true")
    for opt in "doc para search regex cursor".split():
        ins_p.add_argument("--" + opt)
    ins_p.add_argument("--limit", type=int, default=20)
    ins_p.add_argument("--offset", type=int, default=0)
    ins_p.add_argument("--max-chars", type=int, default=INSPECT_MAX_CHARS)

    pl_p = sub.add_parser("plan", help="Emit skeletons or verify grounded comparison_plan.json")
    add_common(pl_p, with_io=False)
    pl_p.add_argument("--emit-skeleton", action="store_true")
    pl_p.add_argument("--plan")

    ex_p = sub.add_parser("execute", help="Run unit recalculation, comparability/anti-pooling synthesis, and rollback")
    add_common(ex_p, with_io=False)
    ex_p.add_argument("--review-overlay")
    ex_p.add_argument("--rollback-verify", action="store_true")
    ex_p.add_argument("--rollback-to")

    rc_p = sub.add_parser("reconcile", help="Scaffold draft and verify conservation/overclaims/numbers")
    add_common(rc_p, with_io=False)
    rc_p.add_argument("--payload")
    rc_p.add_argument("--draft")
    rc_p.add_argument("--scaffold-draft", action="store_true")

    cp_p = sub.add_parser("compile", help="Compile report, CSVs, snapshot, brief and contract result")
    add_common(cp_p)
    cp_p.add_argument("--draft-report")
    cp_p.add_argument("--projection")
    cp_p.add_argument("--append-missing-claims", action="store_true")

    au_p = sub.add_parser("audit", help="Run 8 consistency gates and refresh final outputs")
    add_common(au_p)

    st_p = sub.add_parser("status", help="Show bounded pipeline state and next_cmd")
    add_common(st_p, with_io=False)

    ra_p = sub.add_parser("run-auto", help="Run end-to-end or resume from a specified step")
    add_common(ra_p)
    ra_p.add_argument("--plan")
    ra_p.add_argument("--payload")
    ra_p.add_argument("--review-overlay")
    ra_p.add_argument("--projection")
    ra_p.add_argument("--resume-from")

    pr_p = sub.add_parser("probe", help="Bounded read-only probe via tool_runner")
    add_common(pr_p, with_io=False)
    pr_p.add_argument("--timeout", type=int, default=15)
    pr_p.add_argument("--retries", type=int, default=1)
    pr_p.add_argument("probe_cmd", nargs=argparse.REMAINDER)

    return p



_AUTO_UNITS = [
    "% removal", "min^-1", "h^-1", "s^-1", "1/min", "1/h", "1/s",
    "min⁻¹", "h⁻¹", "s⁻¹", "min-1", "h-1", "min−1", "h−1",
    "ug/mL", "µg/mL", "μg/mL", "mmol/L", "mg/L", "mg/g", "g/L",
    "degC", "°C", "fraction", "%", "min", "h", "s", "K", "pH",
    "mM", "uM", "ppm", "ppb", "m^2/g", "m2/g", "mA/cm2", "kJ/mol", "eV", "V",
]
_AUTO_UNIT_RX = "|".join(re.escape(u) for u in _AUTO_UNITS)
_AUTO_NUM_RX = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_AUTO_BUDGET_ALIAS = {
    "dosage": "dose",
    "loading": "dose",
    "catalyst_loading": "dose",
    "initial_concentration": "C0",
    "c0": "C0",
    "duration": "time",
    "reaction_time": "time",
    "temp": "temperature",
    "ph": "pH",
}
_AUTO_BUDGET_KEYS = (
    "dose", "dosage", "loading", "catalyst_loading", "C0", "initial_concentration",
    "time", "duration", "reaction_time", "temperature", "temp", "pH",
    "light_intensity", "wavelength", "epochs", "batch_size", "lr", "learning_rate",
)
_AUTO_NON_METRIC = frozenset({
    *(k.lower() for k in _AUTO_BUDGET_KEYS),
    "molecular_weight", "mw", "p", "n", "sd", "iqr", "min", "max", "mean", "median",
    "fig", "eq", "tab", "table", "ref", "pmid", "doi", "year", "version", "split",
    "page", "line", "arm", "id", "control", "replicate", "signal", "criterion",
    "weight", "study", "paper", "conditions", "condition", "scale", "explicit",
    "direction", "achieved", "gave", "showed", "yielded", "reached", "at", "of", "with",
})
_AUTO_METRIC_HINT_RX = re.compile(
    r"(?:efficiency|rate|constant|capacity|yield|selectivity|accuracy|precision|recall|"
    r"f1|auc|rmse|mae|conversion|removal|concentration|ic50|ec50|flux|activity|"
    r"score|metric|performance|retention|recovery|k_?app|qe|top1|top5)$",
    re.I,
)


def _norm_budget_key(k: str, req_budget: set[str]) -> str:
    kl = k.lower()
    if k in req_budget:
        return k
    for rk in req_budget:
        if rk.lower() == kl:
            return rk
    alias = _AUTO_BUDGET_ALIAS.get(kl, k)
    for rk in req_budget:
        if rk.lower() == alias.lower():
            return rk
    return alias


def _extract_budget_from_text(text: str, extra_keys: list[str], req_budget: set[str]) -> dict:
    budget = {}
    keys = list(dict.fromkeys([*extra_keys, *_AUTO_BUDGET_KEYS]))
    for bk in keys:
        rx = re.compile(
            rf"(?i)(?<![A-Za-z0-9_]){re.escape(bk)}(?:\s+(?:of|is|was|at|=|:)\s+|\s+|[:=]\s*)({_AUTO_NUM_RX})(?:\s*({_AUTO_UNIT_RX})(?![A-Za-z0-9_]))?"
        )
        m = rx.search(text)
        if not m:
            continue
        val = m.group(1)
        unit = m.group(2)
        if not unit:
            if bk.lower() == "ph":
                unit = "pH"
            elif bk.lower() in ("epochs", "batch_size", "steps", "samples"):
                unit = "1"
            else:
                continue
        if unit not in ("pH", "1") and not quote_in_text(unit, text):
            continue
        if not quote_in_text(val, text):
            continue
        ck = _norm_budget_key(bk, req_budget)
        if ck not in budget:
            budget[ck] = {"value": val, "unit": unit}
    return budget


def _extract_direction_from_text(text: str) -> str | None:
    m = re.search(
        r"(?i)(?:direction(?:\s+vs\s+internal\s+control)?|trend)\s*[:=]?\s*(increase|decrease|unclear|no_change|increased|decreased|positive|negative)",
        text,
    )
    if m and quote_in_text(m.group(1), text):
        return m.group(1)
    for tok in ("increase", "decrease", "unclear"):
        if re.search(rf"(?i)\b{tok}\b", text) and quote_in_text(tok, text):
            return tok
    return None


def _extract_context_labels(text: str) -> dict:
    out = {}
    for key, pat_keys in [
        ("task", r"task|reaction|process|application"),
        ("material", r"material|catalyst|adsorbent|model|system"),
        ("pollutant", r"pollutant|target|analyte|reactant|substrate|dye|dataset"),
        ("dataset", r"dataset|benchmark"),
        ("dye", r"dye"),
        ("dataset_version", r"dataset_version|version"),
        ("split", r"split"),
        ("baseline", r"baseline"),
        ("method", r"method"),
    ]:
        m = re.search(
            rf"(?i)(?<![A-Za-z0-9_])(?:{pat_keys})\s*[:=]\s*([A-Za-z0-9_/.+-]+(?:\s+[A-Za-z0-9_/.+-]+){{0,2}})",
            text,
        )
        if m:
            cand = m.group(1).strip().rstrip(".,;")
            if cand and quote_in_text(cand, text):
                out[key] = cand

    m_scis = list(re.finditer(
        r"(?i)\b([A-Za-z][A-Za-z0-9_-]{2,40})\s+of\s+([A-Za-z0-9][A-Za-z0-9_ /.-]{1,40}?)\s+(?:with|using|over|by)\s+([A-Za-z0-9][A-Za-z0-9_ /.-]{1,40}?)(?=[.,;\n]|\s+(?:achieved|gave|showed|yielded|reached|at|in|under|dose|C0|time|temp|pH)|$)",
        text,
    ))
    m_sci = m_scis[-1] if m_scis else None
    if m_sci:
        t_v, p_v, m_v = [x.strip(" .,:;") for x in m_sci.groups()]
        if "task" not in out and quote_in_text(t_v, text):
            out["task"] = t_v
        if "pollutant" not in out and quote_in_text(p_v, text):
            out["pollutant"] = p_v
        if "material" not in out and quote_in_text(m_v, text):
            out["material"] = m_v

    if "dataset" in out and "pollutant" not in out:
        out["pollutant"] = out["dataset"]
    if "dye" in out and "pollutant" not in out:
        out["pollutant"] = out["dye"]
    return out


def _extract_metrics_from_text(text: str) -> list[dict]:
    found = []
    seen_spans = set()
    pat1 = re.compile(
        rf"(?i)(?<![A-Za-z0-9_/.-])([A-Za-z][A-Za-z0-9_-]{{1,45}})(?:\s+(?:of|is|was|=|:|achieved|gave|showed|yielded|reached)\s+|\s+|[:=]\s*)({_AUTO_NUM_RX})(?:\s*\(\s*(fraction)\s+scale\s+explicit\s*\)|\s*(?:±|\+/-)\s*{_AUTO_NUM_RX}(?:\s*(?:{_AUTO_UNIT_RX}))?\s*)?(?:\s*({_AUTO_UNIT_RX})(?![A-Za-z0-9_]))?"
    )
    for m in pat1.finditer(text):
        label, val, frac_paren, unit = m.group(1), m.group(2), m.group(3), m.group(4)
        ll = label.lower()
        if ll in _AUTO_NON_METRIC:
            continue
        if not unit and frac_paren:
            unit = "fraction"
        if not unit:
            if _AUTO_METRIC_HINT_RX.search(label):
                unit = "1"
            else:
                continue
        if unit != "1" and not quote_in_text(unit, text):
            continue
        try:
            dval = Decimal(val)
            if not dval.is_finite():
                continue
            if unit == "fraction" and not (Decimal("0") <= dval <= Decimal("1")):
                continue
        except Exception:
            continue
        span = (label, val, unit)
        if span not in seen_spans:
            seen_spans.add(span)
            found.append({"metric": label, "raw_value": val, "raw_unit": unit, "value_scale_explicit": True if unit in ("fraction", "1") else None})
    return found


def _auto_extract_plan(ctx: dict, inv: dict, rows: list[dict]) -> dict | None:
    order = inv["workorder"]
    case_obj = inv["case"]
    wo_id = order.get("workorder_id") or order.get("id") or inv["case_id"]
    rq = order.get("research_question") or case_obj.get("research_question") or "Cross-paper evidence comparison"
    cf_raw = (
        order.get("common_fields")
        or order.get("common_field_schema")
        or order.get("required_fields")
        or order.get("target_fields")
        or ["task", "metric", "raw_value", "raw_unit", "material", "pollutant"]
    )
    common_fields = [
        x if isinstance(x, str) else x.get("field_id") or x.get("name") or x.get("field") or x.get("key") or x.get("id")
        for x in cf_raw
    ]
    req_budget = list(as_list(order.get("budget_fields")))
    req_budget_set = set(req_budget)
    locks = {
        **{k: True for k in as_dict(order.get("anti_pooling_locks"))},
        "distinct_documents": True,
        "all_dimensions": True,
        "retain_gaps": True,
    }
    policy = as_dict(order.get("budget_tolerance"))
    readable_docs = {d["source_document_id"] for d in inv["documents"] if d["status"] != "unreadable"}
    para_rows = [
        r for r in rows
        if r.get("kind") == "paragraph" and not r.get("in_references") and r.get("source_document_id") in readable_docs
    ]

    doc_ctx: dict[str, dict] = {}
    doc_budget_fe: dict[str, dict] = {}
    doc_ctx_fe: dict[str, dict] = {}
    for r in para_rows:
        did = str(r["source_document_id"])
        txt_r = r["text"]
        ref_obj = {
            "source_document_id": did,
            "paragraph_id": r["paragraph_id"],
            "evidence_anchor": r["evidence_anchor"],
            "evidence_quote": txt_r,
        }
        ctx_r = _extract_context_labels(txt_r)
        for ck, cv in ctx_r.items():
            if ck not in doc_ctx.setdefault(did, {}):
                doc_ctx[did][ck] = cv
                doc_ctx_fe.setdefault(did, {})[ck] = ref_obj
        b_r = _extract_budget_from_text(txt_r, req_budget, req_budget_set)
        for bk, bv in b_r.items():
            if bk not in doc_budget_fe.setdefault(did, {}):
                doc_budget_fe[did][bk] = (bv, ref_obj)

    arms = []
    seen_doc_sigs = set()
    arm_counter = 0

    for r in para_rows:
        did = str(r["source_document_id"])
        txt_r = r["text"]
        if not txt_r.strip():
            continue
        raw_obj = r.get("raw") if isinstance(r.get("raw"), dict) else None
        if raw_obj is None and r.get("table"):
            try:
                parsed = json.loads(txt_r)
                if isinstance(parsed, dict):
                    raw_obj = parsed
            except Exception:
                raw_obj = None
        if isinstance(raw_obj, dict) and any(k in raw_obj for k in ("metric", "raw_value", "value")):
            m_name = raw_obj.get("metric")
            rv = raw_obj.get("raw_value", raw_obj.get("value"))
            ru = raw_obj.get("raw_unit", raw_obj.get("unit"))
            if m_name and rv is not None and ru and quote_in_text(str(m_name), txt_r) and quote_in_text(str(rv), txt_r) and (ru in ("1", "pH") or quote_in_text(str(ru), txt_r)):
                arm_counter += 1
                aid = str(raw_obj.get("arm_id") or f"A{arm_counter}")
                while any(a["arm_id"] == aid for a in arms):
                    arm_counter += 1
                    aid = f"A{arm_counter}"
                labels = {}
                for k in ("task", "material", "pollutant", "dataset", "dye", "dataset_version", "split", "baseline", "sample", "method"):
                    v = raw_obj.get(k)
                    if v is not None and str(v).strip() and quote_in_text(str(v), txt_r):
                        labels[k] = str(v)
                budget = _extract_budget_from_text(txt_r, req_budget, req_budget_set)
                unrep = []
                for f_req in set(common_fields) | {"task", "material", "pollutant"}:
                    if f_req in ("raw_value", "raw_unit", "metric"):
                        continue
                    if not labels.get(f_req):
                        unrep.append(f_req)
                if not budget:
                    unrep.append("budget")
                for bk in req_budget:
                    if bk not in budget:
                        unrep.append(bk)
                arm_d = {
                    "arm_id": aid,
                    "source_document_id": did,
                    "paragraph_id": r["paragraph_id"],
                    "evidence_anchor": r["evidence_anchor"],
                    "evidence_quote": txt_r,
                    "task": labels.get("task"),
                    "metric": str(m_name),
                    "raw_value": str(rv),
                    "raw_unit": str(ru),
                    "material": labels.get("material"),
                    "pollutant": labels.get("pollutant") or labels.get("dataset") or labels.get("dye"),
                    "budget": budget,
                    "unreported_fields": sorted(set(unrep)),
                }
                if arm_d["raw_unit"] in ("fraction", "1"):
                    arm_d["value_scale_explicit"] = True
                for optk in ("dataset", "dye", "dataset_version", "split", "baseline", "sample", "method"):
                    if optk in labels:
                        arm_d[optk] = labels[optk]
                arms.append(arm_d)
                continue

        sub_blocks = re.split(r"(?m)(?=^(?:A\d+|Arm\s*\d+)\s*[:：])", txt_r)
        sub_blocks = [b.strip() for b in sub_blocks if b.strip()] or [txt_r]
        for blk in sub_blocks:
            metrics = _extract_metrics_from_text(blk)
            if not metrics:
                continue
            labels = _extract_context_labels(blk)
            budget = _extract_budget_from_text(blk, req_budget, req_budget_set)
            fe = {}
            for ck in ("task", "material", "pollutant"):
                if ck not in labels and ck in doc_ctx.get(did, {}):
                    labels[ck] = doc_ctx[did][ck]
                    fe[ck] = doc_ctx_fe[did][ck]
            for bk in req_budget:
                if bk not in budget and bk in doc_budget_fe.get(did, {}):
                    bv, bref = doc_budget_fe[did][bk]
                    budget[bk] = bv
                    fe["budget." + bk] = bref
            direction = _extract_direction_from_text(blk)
            mw_m = re.search(rf"(?i)\b(?:molecular_weight|MW)\s*(?:of|is|was|=|:)?\s*({_AUTO_NUM_RX})", blk)
            mw_val = mw_m.group(1) if (mw_m and quote_in_text(mw_m.group(1), blk)) else None

            for m_info in metrics:
                sig = (
                    did,
                    labels.get("task"),
                    m_info["metric"],
                    m_info["raw_value"],
                    m_info["raw_unit"],
                    labels.get("material"),
                    labels.get("pollutant"),
                )
                if sig in seen_doc_sigs:
                    continue
                seen_doc_sigs.add(sig)
                arm_counter += 1
                aid_m = re.match(r"^(A\d+)\s*[:：]", blk)
                aid = aid_m.group(1) if (aid_m and len(metrics) == 1 and not any(a["arm_id"] == aid_m.group(1) for a in arms)) else f"A{arm_counter}"
                while any(a["arm_id"] == aid for a in arms):
                    arm_counter += 1
                    aid = f"A{arm_counter}"
                unrep = []
                for f_req in set(common_fields) | {"task", "material", "pollutant"}:
                    if f_req in ("raw_value", "raw_unit", "metric"):
                        continue
                    if not labels.get(f_req):
                        unrep.append(f_req)
                if not budget:
                    unrep.append("budget")
                for bk in req_budget:
                    if bk not in budget:
                        unrep.append(bk)
                arm_d = {
                    "arm_id": aid,
                    "source_document_id": did,
                    "paragraph_id": r["paragraph_id"],
                    "evidence_anchor": r["evidence_anchor"],
                    "evidence_quote": blk,
                    "task": labels.get("task"),
                    "metric": m_info["metric"],
                    "raw_value": m_info["raw_value"],
                    "raw_unit": m_info["raw_unit"],
                    "material": labels.get("material"),
                    "pollutant": labels.get("pollutant"),
                    "budget": budget,
                    "unreported_fields": sorted(set(unrep)),
                }
                if m_info.get("value_scale_explicit"):
                    arm_d["value_scale_explicit"] = True
                if direction:
                    arm_d["direction"] = direction
                if mw_val:
                    arm_d["molecular_weight"] = mw_val
                if fe:
                    arm_d["field_evidence"] = fe
                for optk in ("dataset", "dye", "dataset_version", "split", "baseline", "sample", "method"):
                    if optk in labels:
                        arm_d[optk] = labels[optk]
                arms.append(arm_d)

    if not arms:
        return None

    return {
        "workorder_id": wo_id,
        "research_question": rq,
        "common_field_schema": common_fields,
        "anti_pooling_locks": locks,
        "budget_tolerance_policy": policy,
        "extracted_arms": arms,
        "numeric_claims": [],
    }

def main(argv=None) -> int:
    p = build_parser()
    args = p.parse_args(argv)
    cmd = args.cmd
    try:
        ctx = _resolve(args)
    except Exception as exc:
        print(f"BLOCKED {exc}", file=sys.stderr)
        return 2

    if cmd == "bootstrap":
        return _cmd_bootstrap(ctx, args)
    if cmd == "inventory":
        return _cmd_inventory(ctx, args)
    if cmd == "inspect":
        return _cmd_inspect(ctx, args)
    if cmd == "plan":
        return _cmd_plan(ctx, args)
    if cmd == "execute":
        return _cmd_execute(ctx, args)
    if cmd == "reconcile":
        return _cmd_reconcile(ctx, args)
    if cmd == "compile":
        return _cmd_compile(ctx, args)
    if cmd == "audit":
        return _cmd_audit(ctx, args)
    if cmd == "status":
        return _cmd_status(ctx, args)
    if cmd == "probe":
        return _cmd_probe(ctx, args)

    if cmd == "run-auto":
        st = ctx["mgr"].load() if ctx["mgr"].exists() else {}
        start_step = normalize_step_name(args.resume_from) if args.resume_from else None
        if start_step is None and st.get("completed_steps"):
            done = set(st["completed_steps"])
            start_step = next((s for s in STEPS if s not in done), "audit")
        start_idx = STEPS.index(start_step) if start_step else 0
        plan_file = args.plan or (str(ctx["w"] / "comparison_plan.json") if (ctx["w"] / "comparison_plan.json").is_file() else str(ctx["w"] / "plan_skeleton.json"))
        payload_file = args.payload or (str(ctx["w"] / "comparison_payload.json") if (ctx["w"] / "comparison_payload.json").is_file() else str(ctx["w"] / "payload_template.json"))
        steps_seq = [
            ("bootstrap", ["bootstrap", "--work", str(ctx["w"]), "--input", str(ctx["i"]), "--output", str(ctx["o"]), "--case", str(ctx["case"]), "--task", str(ctx["task"]), *(["--materials-dir", args.materials_dir] if getattr(args, "materials_dir", None) else [])]),
            ("inventory", ["inventory", "--work", str(ctx["w"]), "--input", str(ctx["i"]), "--output", str(ctx["o"]), *(["--workorder", str(ctx["workorder"])] if args.workorder else []), *(["--materials-dir", args.materials_dir] if getattr(args, "materials_dir", None) else []), "--bootstrap", *(["--stdlib-only"] if args.stdlib_only else [])]),
            ("plan", ["plan", "--work", str(ctx["w"]), "--emit-skeleton"]),
            ("plan", ["plan", "--work", str(ctx["w"]), "--plan", plan_file, *(["--stdlib-only"] if args.stdlib_only else [])]),
            ("execute", ["execute", "--work", str(ctx["w"]), "--rollback-verify", *(["--review-overlay", args.review_overlay] if args.review_overlay else []), *(["--stdlib-only"] if args.stdlib_only else [])]),
            ("reconcile", ["reconcile", "--work", str(ctx["w"]), "--scaffold-draft", "--payload", payload_file]),
            ("compile", ["compile", "--work", str(ctx["w"]), "--append-missing-claims", *(["--projection", args.projection] if args.projection else []), *(["--stdlib-only"] if args.stdlib_only else [])]),
            ("audit", ["audit", "--work", str(ctx["w"])]),
        ]
        for sname, sub_argv in steps_seq:
            if STEPS.index(sname) < start_idx:
                continue
            if sname == "plan" and "--emit-skeleton" in sub_argv and (ctx["w"] / "plan_skeleton.json").is_file():
                continue
            if sname == "plan" and "--emit-skeleton" not in sub_argv and not args.plan:
                target_plan_p = ctx["w"] / "comparison_plan.json"
                if not target_plan_p.is_file():
                    inv_now = inventory(ctx["w"])
                    rows_now = lines(chunks_path(ctx["w"], write_mode=False))
                    auto_plan = _auto_extract_plan(ctx, inv_now, rows_now)
                    if auto_plan:
                        write_json(target_plan_p, auto_plan)
                    else:
                        cid_now = inv_now["case_id"]
                        brief_p = compile_final_reply_brief(
                            status="partial",
                            deliverables=["result.json", "final_reply_brief.md"],
                            findings=[f"已完成语料盘点（case_id={cid_now}），未抽取到可验证定量研究臂，保留局部 partial 结果。"],
                            warnings_or_gaps=inv_now.get("faults", [])[:2] or ["未识别出可验证定量研究臂或有效全文。"],
                            next_cmd=f"{ENTRY} inspect --work \"$W\" --list --limit 20 --offset 0",
                            max_tokens=BRIEF_MAX_TOKENS,
                            max_chars=BRIEF_MAX_CHARS,
                        )
                        write(ctx["o"] / "final_reply_brief.md", brief_p)
                        return 0
                sub_argv = ["plan", "--work", str(ctx["w"]), "--plan", str(target_plan_p), *(["--stdlib-only"] if args.stdlib_only else [])]
            if sname == "reconcile" and not args.payload:
                sub_argv = ["reconcile", "--work", str(ctx["w"]), "--scaffold-draft", "--payload", str(ctx["w"] / "comparison_payload.json") if (ctx["w"] / "comparison_payload.json").is_file() else str(ctx["w"] / "payload_template.json")]
            rc = main(sub_argv)
            if rc != 0:
                return rc
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
