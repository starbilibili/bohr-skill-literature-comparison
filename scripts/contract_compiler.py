from comparison_reconciler import *

RESULT = "result.json"
BRIEF = "final_reply_brief.md"
TRACE = "tool_trace.json"
SNAP = "comparison_snapshot.json"
REPRO = "repro_comparison_audit.py"
REPORT = "comparison_report.md"
MATRIX = "common_field_matrix.csv"
PAIRS = "comparability_and_conflict_matrix.csv"


def brief(items):
    result = ""
    for item in items:
        for s in re.split(r"(?<=[。！？!?])|(?<=\.)\s+(?=[A-Z])|\n", item):
            if s.strip() and brief_fits(result + s.strip() + "\n"):
                result += s.strip() + "\n"
    return result


def _format_cell(v):
    if v is None:
        return ""
    if isinstance(v, list):
        return "; ".join(_format_cell(x) for x in v)
    if isinstance(v, dict):
        return "; ".join(f"{k}={_format_cell(val)}" for k, val in sorted(v.items()))
    return str(v)


def csv_text(rows, keys):
    f = io.StringIO()
    writer = csv.writer(f)
    writer.writerow(keys)
    sq = chr(39)
    for row in rows:

        def cell(v):
            s = _format_cell(v)
            if s.startswith(("=", "+", "@", "-")):
                return sq + s
            return s

        writer.writerow([cell(row.get(k)) for k in keys])
    return f.getvalue()


def render_brief(candidate, r, p, status):
    status_norm = "complete" if str(status).lower() == "complete" else "partial"
    snippet_lines = [ln.strip() for ln in (r.get("snippet") or "").splitlines() if ln.strip()]
    findings = []
    if p.get("brief"):
        findings.append(str(p["brief"]).strip())
    for ln in snippet_lines:
        findings.append(ln)
    for c in p.get("claims") or []:
        if c.get("text"):
            findings.append(str(c["text"]).strip())
    gaps = list(p.get("uncertainty") or []) + list(candidate.get("uncertainty") or [])
    dedup_gaps = []
    for g in gaps:
        gs = str(g).strip()
        if gs and gs not in dedup_gaps:
            dedup_gaps.append(gs)
    if status_norm != "complete":
        findings = [sanitize_partial_text(x) for x in findings]
        dedup_gaps = [sanitize_partial_text(x) for x in dedup_gaps]
    compiled = compile_final_reply_brief(
        status=status_norm,
        deliverables=[RESULT, REPORT, MATRIX, PAIRS, TRACE, BRIEF],
        findings=findings,
        warnings_or_gaps=dedup_gaps[:2],
        next_cmd="" if status_norm == "complete" else "python3 -B \"$S/scripts/skill_runner.py\" status --work \"$W\"",
        max_tokens=BRIEF_MAX_TOKENS,
        max_chars=BRIEF_MAX_CHARS,
    )
    body = [ln for ln in compiled.splitlines() if not ln.startswith("# 分析简报")]
    lead = snippet_lines[0] if snippet_lines else "核验完成。"
    if status_norm != "complete":
        lead = sanitize_partial_text(lead)
    text = f"{status_norm} · {lead}\n" + "\n".join(body).strip() + "\n"
    if status_norm != "complete":
        text = re.sub(r"(?<!not )(?<!cannot )\bcomplete\b", "full_completion", text, flags=re.I)
    while (len(text) > BRIEF_MAX_CHARS or estimate_tokens(text) > 400) and len(text) > 80:
        lines_list = text.strip().splitlines()
        if len(lines_list) > 2:
            lines_list.pop(-2)
            text = "\n".join(lines_list) + "\n"
        else:
            text = text[: max(60, len(text) - 24)] + "\n"
    return text


def render_report(work_dir, inv, core, snap, r, claims, p, draft, combined, append_missing):
    rq = load(work_dir / "comparison_plan_lock.json")["research_question"]
    report = [
        "# 跨论文证据对照",
        "## 1 研究问题",
        rq,
        "## 2 研究臂与原文位置",
    ]
    arm_rows = []
    for row, z in zip(core["common_field_matrix"], core["normalized_values"]):
        rv, ru = row.get("raw_value"), row.get("raw_unit")
        nv, nu = z.get("normalized_value"), z.get("normalized_unit")
        raw_s = f"{rv} {ru}"
        norm_s = f"{nv} {nu}"
        arm_rows.append([
            row["arm_id"],
            row["source_document_id"],
            row["metric"],
            raw_s,
            norm_s,
            row["evidence_anchor"],
        ])
    report.append(md_table(["Arm", "文献", "指标", "原值", "归一化值", "证据锚点"], arm_rows))
    for row in core["common_field_matrix"]:
        arm_id = row["arm_id"]
        anchor = row["evidence_anchor"]
        quoted = row["evidence_quote"].replace("\n", "\n> ")
        report.append(f"- {arm_id} · {anchor}\n\n> {quoted}")

    report += ["## 3 共同字段与单位", r["snippet"], "## 4 六维可比子集"]
    sub_rows = []
    for g in core["comparable_subsets"]:
        st = g["statistics"]
        sub_rows.append([
            g["subset_id"],
            ", ".join(map(str, g["member_docs"])),
            ", ".join(map(str, g["member_arms"])),
            g["metric"],
            g["unit"],
            st.get("n"),
            st.get("median"),
            st.get("iqr"),
            st.get("mean"),
            st.get("sd"),
            st.get("min"),
            st.get("max"),
            st.get("consistent_direction"),
        ])
    report.append(
        md_table(
            ["子集", "文献", "研究臂", "指标", "单位", "n", "median", "iqr", "mean", "sd", "min", "max", "方向一致"],
            sub_rows,
        )
    )

    report.append("## 5 条件差异与冲突")
    pair_rows = []
    for pair, c in zip(core["comparability_matrix"], core["conflict_attributions"]):
        pair_rows.append([
            " / ".join(c["arm_ids"]),
            pair["pair_comparability_status"],
            c["verdict"],
            ", ".join(c["conflict_attribution_dimensions"]),
            ", ".join(t["evidence_anchor"] for t in c["sources"]),
        ])
    report.append(md_table(["配对", "可比性", "一致性", "冲突归因维度", "来源锚点"], pair_rows))

    report += ["## 6 综合与工单回答", draft]
    claim_bullets = []
    for c in claims:
        marker = "[" + c["claim_id"] + "]"
        require(append_missing or marker in draft, "missing " + marker)
        claim_bullets.append(
            marker + " " + c["text"] + " · " + compact([t["evidence_anchor"] for t in c["sources"]])
        )
    report.append(md_bullets(claim_bullets))
    wf_rows = [
        [str(t["id"]), t["answer"], " ".join("[" + i + "]" for i in t["claim_ids"])]
        for t in p["workflow_responses"]
    ]
    report.append(md_table(["工单编号", "回答", "关联声明"], wf_rows))

    report += ["## 7 未报告条件与复核边界", md_bullets([*p["uncertainty"], *inv["faults"]])]
    gap_rows = [
        [str(t.get("source_document_id")), str(t.get("arm_id", "")), t["field"], t["reason"]]
        for t in core["unreported_conditions"]
    ]
    report.append(md_table(["文献", "研究臂", "缺失字段", "原因"], gap_rows))
    report.append("复算命令为 python3 -B repro_comparison_audit.py")
    return "\n\n".join(x for x in report if x) + "\n"


def materialize(w, args):
    inv = inventory(w)
    core, snap = rollback(w)
    r = reconcile(w)
    require(
        r == load(w / "reconciled_comparison.json")
        and r["snippet"] == readable(w / "verified_comparison_snippet.md").read_text(),
        "reconcile drift",
    )
    p = r["payload"]
    s = core["conservation_summary"]
    claims = p["claims"]
    schema, notes = contract(dict(inv["workorder"], **inv["case"]))
    summary = s
    if string_summary(schema):
        summary = r["snippet"].strip()
    candidate = dict(
        core,
        case_id=inv["case_id"],
        workorder_id=load(w / "comparison_plan_lock.json")["workorder_id"],
        status="partial" if r["partial_required"] else "complete",
        summary=summary,
        sources=inv["documents"],
        claims=claims,
        workflow_responses=p["workflow_responses"],
        uncertainty=p["uncertainty"] + inv["faults"],
        change_records=[
            "grounded extraction",
            "unit recalculation",
            "pairwise eligibility",
            snap["review"],
        ],
        core_sha256=digest(core),
    )
    extras = {**p["contract_values"], **template_backfill(args.get("projection") or {}, candidate)}
    for k, v in extras.items():
        require(k not in candidate or candidate[k] == v, "reserved field " + k)
        candidate[k] = v
    result_full = prune_closed(with_status(candidate, schema, not r["partial_required"]), schema, schema)
    result, _spilled = compress_result_to_budget(result_full, schema, RESULT_MAX_BYTES)
    errors = validate_against_contract(result, schema, notes)
    require(not errors, errors)
    draft = r["draft"]
    combined = [dict(pair, **c) for pair, c in zip(core["comparability_matrix"], core["conflict_attributions"])]
    report_md = render_report(w, inv, core, snap, r, claims, p, draft, combined, args["append"])
    matrix = [
        dict(a, normalization=z)
        for a, z in zip(core["common_field_matrix"], core["normalized_values"])
    ]
    files = {
        REPORT: report_md,
        MATRIX: csv_text(matrix, sorted(set().union(*(t.keys() for t in matrix)))),
        PAIRS: csv_text(
            combined, list(combined[0]) if combined else ["arm_ids", "dimensions", "verdict"]
        ),
        SNAP: snap,
        REPRO: portable(),
    }
    files[BRIEF] = render_brief(candidate, r, p, candidate["status"])
    return candidate, result, schema, files, notes


def main():
    p = parser("projection")
    p.add_argument("--append-missing-claims", action="store_true")
    a = p.parse_args()
    w = a.work
    o = Path(inventory(w)["output"])
    args = dict(
        projection=work_read(w, a.projection) if a.projection else {},
        append=a.append_missing_claims,
    )
    candidate, result, schema, files, notes = materialize(w, args)
    write(w / "candidate.json", candidate)
    write(w / "compile_args.json", args)
    for name, value in files.items():
        write(o / name, value)
    if json_byte_len(candidate) > RESULT_MAX_BYTES:
        full_proj = prune_closed(with_status(candidate, schema, candidate["status"] == "complete"), schema, schema)
        if json_byte_len(full_proj) > RESULT_MAX_BYTES:
            write(o / "_index" / "result_full.json", full_proj)
    write(o / RESULT, with_status(result, schema, False))
    trace(
        w,
        "compile",
        args,
        files,
        candidate=digest(candidate),
        initial=sha(o / RESULT),
        advisory=notes,
    )
    write(o / TRACE, read_trace(w))
    print("compiled", len(files) + 2, "artifacts")


if __name__ == "__main__":
    run(main)
