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


def csv_text(rows, keys):
    f = io.StringIO()
    writer = csv.writer(f)
    writer.writerow(keys)
    for row in rows:

        def cell(v):
            if isinstance(v, (dict, list)):
                return dump(v)
            if isinstance(v, str) and v.startswith(("=", "+", "@", "-")):
                return "'" + v
            return v

        writer.writerow([cell(row.get(k)) for k in keys])
    return f.getvalue()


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
    result = prune_closed(with_status(candidate, schema, not r["partial_required"]), schema, schema)
    errors = validate_against_contract(result, schema, notes)
    require(not errors, errors)
    draft = r["draft"]
    report = [
        "# 跨论文证据对照",
        "## 1 研究问题",
        load(w / "comparison_plan_lock.json")["research_question"],
        "## 2 研究臂与原文位置",
    ]
    for row, z in zip(core["common_field_matrix"], core["normalized_values"]):
        report.append(
            f"- {row['arm_id']} · {row['evidence_anchor']} · {row['metric']} {row['raw_value']} {row['raw_unit']} → {z['normalized_value']} {z['normalized_unit']}\n\n> "
            + row["evidence_quote"].replace("\n", "\n> ")
        )
    report += ["## 3 共同字段与单位", r["snippet"], "## 4 六维可比子集"]
    for g in core["comparable_subsets"]:
        report.append(
            "- "
            + g["subset_id"]
            + " · "
            + ", ".join(map(str, g["member_docs"]))
            + " · "
            + dump(g["statistics"])
        )
    report.append("## 5 条件差异与冲突")
    combined = []
    for pair, c in zip(core["comparability_matrix"], core["conflict_attributions"]):
        combined.append(dict(pair, **c))
        report.append(
            "- "
            + " / ".join(c["arm_ids"])
            + " · "
            + pair["pair_comparability_status"]
            + " · "
            + c["verdict"]
            + " · "
            + ", ".join(c["conflict_attribution_dimensions"])
            + " · "
            + ", ".join(t["evidence_anchor"] for t in c["sources"])
        )
    report += ["## 6 综合与工单回答", draft]
    for c in claims:
        marker = "[" + c["claim_id"] + "]"
        require(args["append"] or marker in draft, "missing " + marker)
        report.append(
            marker + " " + c["text"] + " · " + compact([t["evidence_anchor"] for t in c["sources"]])
        )
    report.extend(
        str(t["id"]) + " " + t["answer"] + " " + " ".join("[" + i + "]" for i in t["claim_ids"])
        for t in p["workflow_responses"]
    )
    report += ["## 7 未报告条件与复核边界", *p["uncertainty"], *inv["faults"]]
    report.extend(
        "- "
        + str(t.get("source_document_id"))
        + " · "
        + str(t.get("arm_id", ""))
        + " · "
        + t["field"]
        + " · "
        + t["reason"]
        for t in core["unreported_conditions"]
    )
    report.append("复算命令为 python3 -B repro_comparison_audit.py")
    matrix = [
        dict(a, normalization=z)
        for a, z in zip(core["common_field_matrix"], core["normalized_values"])
    ]
    files = {
        REPORT: "\n\n".join(report) + "\n",
        MATRIX: csv_text(matrix, sorted(set().union(*(t.keys() for t in matrix)))),
        PAIRS: csv_text(
            combined, list(combined[0]) if combined else ["arm_ids", "dimensions", "verdict"]
        ),
        SNAP: dump(snap) + "\n",
        REPRO: portable(),
    }
    files[BRIEF] = brief(
        [
            candidate["status"],
            " · ".join([RESULT, REPORT, MATRIX, PAIRS, TRACE, BRIEF]),
            p["uncertainty"][0],
            r["snippet"],
            p.get("brief") or "",
            *[c["text"] for c in claims],
        ]
    )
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
    write(o / TRACE, lines(w / "tool_trace.jsonl"))
    print("compiled", len(files) + 2, "artifacts")


if __name__ == "__main__":
    run(main)
