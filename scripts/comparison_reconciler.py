from comparability_and_synthesis_engine import *


def template_backfill(v, core):
    def lookup(path):
        x = core
        for k in path.split("."):
            x = x[int(k)] if isinstance(x, list) else x[k]
        return x

    if isinstance(v, list):
        return [template_backfill(x, core) for x in v]
    if isinstance(v, dict):
        return {k: template_backfill(x, core) for k, x in v.items()}
    if not isinstance(v, str):
        return v
    pat = r"\{\{([\w.]+)\}\}"
    m = re.fullmatch(pat, v)
    return lookup(m[1]) if m else re.sub(pat, lambda m: str(lookup(m[1])), v)


def numbers(data):
    vals = defaultdict(set)

    def visit(x, k):
        if isinstance(x, list):
            for v in x:
                visit(v, k)
        elif isinstance(x, dict):
            for key, v in x.items():
                if key not in TAX["skip"]:
                    visit(v, key)
        elif re.fullmatch(r"[-+.\deE]+", str(x)):
            try:
                vals[k].add(dec(x))
            except ArithmeticError:
                pass

    visit(data, "")
    return vals


_S18_YEAR_RANGE_RX = re.compile(r"(?i)(?<!\d)(?:19|20)\d{2}\s*(?:[-–—至]|vs\.?)\s*(?:19|20)\d{2}(?!\d)")
_S18_LIST_RX = re.compile(r"(?m)(?:^|(?<=[;；\s]))\d{1,3}[.)][ \t]+")
_S18_RATIO_RX = re.compile(r"(?<![A-Za-z0-9_])(?:OR|RR|HR|AUC)[ \t]+(?:\d+(?:\.\d+)?|\.\d+)(?![\d.])")
_S18_MODEL_RX = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]{2,}(?:(?:-[A-Za-z0-9]+)*-\d+[A-Za-z0-9_-]*|\d+[A-Za-z0-9_-]*)(?![A-Za-z0-9_])"
)
_S18_DURATION_RX = re.compile(
    r"(?i)\d+(?:\.\d+)?\s*(?:days?|mg/L|ug/mL|mmol/L|mg/g|g/L|weeks?|hours?|h|mins?|minutes?|secs?|seconds?|s|kg|degC|°C|K|天|小时|分钟)\b"
)


def comparison_number_errors(text, counts, quotes=(), verified=()):
    errors = []
    total = counts.get("conservation_summary", counts)
    rows = counts.get("common_field_matrix") or []
    scopes = defaultdict(list)
    for r in rows:
        scopes[str(r["source_document_id"])].append(r)
        if r.get("arm_id") and r["arm_id"] not in scopes:
            scopes[str(r["arm_id"])] = [r]
    for k, v in (counts.get("doc_counts") or {}).items():
        scopes[str(k)] = {"n": v}
    for t in counts.get("tables") or []:
        scopes[t["table_id"]] = t
    for s in counts.get("comparable_subsets") or []:
        scopes[s["subset_id"]] = s
    vals = numbers(counts)
    num = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"

    for s in prose(text):
        for q in quotes:
            if q:
                s = s.replace(q, " ")
        for label, key in [
            (r"比较文献总数|比较文献共|distinct_docs", "distinct_docs"),
            (r"语料总数|(?<!比较)文献总数|total_corpus_docs", "total_corpus_docs"),
            (r"研究臂总数|total_study_arms", "total_study_arms"),
            (r"跨文献配对数|total_cross_doc_pairs", "total_cross_doc_pairs"),
        ]:
            for m in re.finditer(r"(?:" + label + r")\s*[共为=:：]?\s*(\d+)", s):
                if total.get(key) != int(m[1]):
                    errors.append("global count " + m[0])
        for c in clauses(s):
            sub_clauses = (
                re.split(r"[,，](?=\s*(?:SUB_\d+|DOC_[A-Za-z0-9_]+)\b)", c)
                if len(re.findall(r"(?<![A-Za-z0-9_])(?:SUB_\d+|DOC_[A-Za-z0-9_]+)(?![A-Za-z0-9_])", c)) > 1
                and not re.search(r"\bvs\b|/|–|—", c, re.I)
                else [c]
            )
            for sub_c in sub_clauses:
                ids = [
                    k
                    for k in scopes
                    if re.search(r"(?<![A-Za-z0-9_])" + re.escape(k) + r"(?![A-Za-z0-9_])", sub_c)
                ]
                local = len(ids) == 1 and not re.search(
                    r"共|合计|总计|总量|间|比较|对比|–|\bvs\b|/", sub_c, re.I
                )
                scope = scopes[ids[0]] if local else None
                if scope:
                    if isinstance(scope, list):
                        sizes = {
                            len(scope),
                            sum(len(x.get("cells") or {}) for x in scope),
                            sum(
                                1
                                for x in scope
                                for f in ("raw_value", "raw_unit")
                                if x.get(f) is not None
                            ),
                        }
                    else:
                        sizes = {scope.get("n", len(scope.get("member_arms", scope.get("rows", []))))}
                else:
                    sizes = {
                        total.get("total_study_arms"),
                        total.get("verified_grounded_cells"),
                        total.get("distinct_docs"),
                    }
                for m in re.finditer(r"提取\s*(\d+)\s*(?:项|条|个)", sub_c):
                    if int(m[1]) not in sizes:
                        errors.append("extraction count " + m[0])
                pool = numbers(scope) if scope else vals
                if scope and isinstance(scope, list):
                    matching = {x["arm_id"] for x in scope if "arm_id" in x}
                    pool = numbers(
                        scope
                        + [x for x in counts.get("normalized_values") or [] if x["arm_id"] in matching]
                    )
                for q in quotes:
                    if q and (not scope or q in dump(scope)):
                        for key, v in re.findall(
                            r"(?i)\b(p(?:_raw|_adj(?:_holm|_fdr_bh)?)?)\s*=\s*(" + num + ")", q
                        ):
                            pool[key.lower()].add(dec(v))
                for m in re.finditer(
                    r"(?<![a-zA-Z_])(p_adj_fdr_bh|p_adj_holm|p_raw|p_adj|p|mean|median|sd|iqr|n|min|max|normalized_value|raw_value|均值|中位数)\s*(?:[=:：]|[为是]\s*)\s*("
                    + num
                    + ")",
                    sub_c,
                    re.I,
                ):
                    k = {"均值": "mean", "中位数": "median"}.get(m[1], m[1].lower())
                    if k == "min" and re.search(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?\s+$", sub_c[: m.start()]):
                        continue
                    keys = ["p", "p_raw", "p_adj", "p_adj_holm", "p_adj_fdr_bh"] if k == "p" else [k]
                    options = set().union(*(pool[key] for key in keys))
                    if k == "n":
                        options.update(x for x in sizes if x is not None)
                    if not any(abs(dec(m[2]) - x) <= dec("1e-9") for x in options):
                        errors.append("unsupported " + m[0])
                stripped = sub_c
                for pat in TAX["STRIP_PATTERNS"]:
                    stripped = re.sub(pat, " ", stripped, flags=re.I)
                for rx in (_S18_YEAR_RANGE_RX, _S18_LIST_RX, _S18_RATIO_RX, _S18_DURATION_RX, _S18_MODEL_RX):
                    stripped = rx.sub(" ", stripped)
                for k, v in re.findall(r"([a-zA-Z_]+)\s*=\s*(" + num + ")", stripped):
                    if k in vals and k not in (
                        "p",
                        "n",
                        "p_adj",
                        "p_raw",
                        "p_adj_holm",
                        "p_adj_fdr_bh",
                        "mean",
                        "median",
                        "sd",
                        "iqr",
                        "min",
                        "max",
                        "normalized_value",
                        "raw_value",
                    ):
                        if dec(v) not in vals[k]:
                            errors.append("unknown number " + k)
    return errors


def verify_comparison_numbers(text, counts, quotes=(), verified=()):
    errs = comparison_number_errors(text, counts, quotes=quotes, verified=verified)
    require(not errs, errs[0] if errs else "")
    return True


def unquoted(obj, quotes):
    result = []
    for line in prose(obj):
        for q in quotes:
            if q:
                line = line.replace(q, " ")
        result.append(line)
    return result


def conserve(core):
    s = core["conservation_summary"]
    for key, parts in [
        ("total_corpus_docs", "readable_corpus_docs partial_glyph_docs unreadable_or_corrupt_docs"),
        ("total_extracted_cells", "verified_grounded_cells unreported_cells missing_anchor_cells"),
        (
            "total_cross_doc_pairs",
            "comparable_pairs_count partially_comparable_pairs_count noncomparable_pairs_count",
        ),
        ("total_study_arms", "arms_in_comparable_subsets arms_excluded_noncomparable_or_singleton"),
        (
            "total_compared_findings",
            "consistent_findings_count partially_consistent_findings_count conflicting_findings_count indeterminate_findings_count",
        ),
    ]:
        require(s[key] == sum(s[k] for k in parts.split()), key)
    require(
        not any(
            s[k]
            for k in (
                "missing_anchor_cells",
                "unit_recalculation_mismatches_count",
                "anti_pooling_violations_count",
            )
        ),
        "invalid conservation",
    )
    for k in ("noncomparable_conditions", "unreported_conditions"):
        require(len(core[k]) == s[k + "_count"], k)
    require(s["multi_document_satisfied"] == (s["distinct_docs"] >= 2), "single paper")
    for c in core["conflict_attributions"]:
        if c["verdict"] in ("conflicting", "partially_consistent"):
            require(
                c["conflict_attribution_dimensions"] and len(c["sources"]) == 2,
                "conflict attribution",
            )


def reconcile_with_accumulator(w, acc=None):
    local_acc = acc if acc is not None else ErrorAccumulator("reconcile")
    core, snap = rollback(w)
    conserve(core)
    inv = inventory(w)
    payload = load(w / "comparison_payload.json")

    ph_hits = has_placeholder_guard(payload)
    if ph_hits:
        local_acc.add(
            "PLACEHOLDER_IN_PAYLOAD",
            f"payload contains disallowed placeholder(s): {ph_hits[:4]}",
            path="$.payload",
            fix_hint="Remove TODO/TBD/FIXME/PLACEHOLDER strings from comparison_payload.json.",
        )

    payload_schema = load(ROOT / "schemas/comparison_payload.schema.json")
    schema_errs = validate_against_contract(payload, payload_schema, root_schema=payload_schema, return_details=True)
    if schema_errs:
        local_acc.extend_from_schema_errors(schema_errs)
        if acc is None:
            require(False, "; ".join(local_acc.blocking_issues(limit=5)))
        return dict(payload=payload, draft="", partial_required=True, core_sha256=digest(core), snippet="")

    payload = template_backfill(payload, core)
    draft = readable(w / "draft.md").read_text("utf-8")
    draft_ph = has_placeholder_guard(draft)
    if draft_ph:
        local_acc.add(
            "PLACEHOLDER_IN_DRAFT",
            f"draft.md contains disallowed placeholder(s): {draft_ph[:4]}",
            path="$.draft",
            fix_hint="Replace placeholders in draft.md with grounded comparison conclusions.",
        )

    claims = payload["claims"]
    ids = {c["claim_id"] for c in claims}
    if len(ids) != len(claims) or not all(re.fullmatch(r"C[\w-]+", i) for i in ids):
        local_acc.add("CLAIM_IDS", "claim ids invalid or duplicated", path="$.claims", fix_hint="Use unique C1, C2... claim_ids.")
    if not (set(RULES["claims_categories"]) <= {c["category"] for c in claims}):
        missing_cats = sorted(set(RULES["claims_categories"]) - {c["category"] for c in claims})
        local_acc.add(
            "MISSING_CLAIM_CATEGORIES",
            f"missing six categories: {missing_cats}",
            path="$.claims",
            fix_hint=f"Cover all 6 claim categories: {missing_cats}.",
        )

    arms = {r["arm_id"]: r for r in core["common_field_matrix"]}
    chunk_rows = lines(chunks_path(w, write_mode=False))
    chunk_index = {r["evidence_anchor"]: r for r in chunk_rows}

    for idx, c in enumerate(claims):
        cid = c["claim_id"]
        bad_arms = [i for i in c["arm_ids"] if i not in arms]
        if bad_arms:
            local_acc.add("UNKNOWN_ARM_ID", f"claim {cid} unknown arm_ids {bad_arms}", path=f"$.claims[{idx}].arm_ids")
            continue
        if not c.get("sources"):
            c["sources"] = [{k: arms[i][k] for k in COORD} for i in c["arm_ids"]]
        if c.get("evidence_anchor") or c.get("anchor_quotes") or c.get("anchors") or c.get("evidence_anchors"):
            for ce in cite_errors(c, chunk_index):
                local_acc.add("CLAIM_CITATION", f"{cid} {ce}", path=f"$.claims[{idx}]")
        if c.get("subset_id") or any(
            not negated(clause[: m.start()])
            for clause in clauses(c["text"])
            for m in re.finditer(
                r"\b(?:mean|median|pooled average|were pooled|were averaged)\b|均值|中位数|合并计算|合并平均|一起池化",
                clause,
                re.I,
            )
        ):
            if not any(
                set(c["arm_ids"]) <= set(s["member_arms"])
                and c.get("subset_id", s["subset_id"]) == s["subset_id"]
                for s in core["comparable_subsets"]
            ):
                local_acc.add(
                    "UNVERIFIED_POOLING",
                    f"unverified pooling in claim {cid}",
                    path=f"$.claims[{idx}]",
                    fix_hint="Reference arm_ids belonging to a verified comparable subset and matching subset_id.",
                )

    for ln_no, l in enumerate(draft.splitlines(), 1):
        if l.strip() and not l.startswith("#"):
            refs = set(re.findall(r"\[(C[\w-]+)\]", l))
            if not (refs and refs <= ids):
                local_acc.add("DRAFT_CLAIM_LINK", f"draft claim link missing or invalid at line {ln_no}", path=f"$.draft[{ln_no}]")
            if any(
                not negated(clause[: m.start()])
                for clause in clauses(l)
                for m in re.finditer(
                    r"\b(?:mean|median|pooled average|were pooled)\s*(?:=|was|is)|均值为|中位数为|合并计算|一起池化",
                    clause,
                    re.I,
                )
            ):
                cited = {i for c in claims if c["claim_id"] in refs for i in c["arm_ids"] if i in arms}
                if not any(cited <= set(g["member_arms"]) for g in core["comparable_subsets"]):
                    local_acc.add("UNVERIFIED_DRAFT_POOLING", f"unverified draft pooling at line {ln_no}", path=f"$.draft[{ln_no}]")

    for item in inv["workorder"].get("workflow_items") or []:
        key = item if isinstance(item, str) else item.get("id") or item.get("item_id")
        if not any(
            r.get("id") == key
            and r.get("answer")
            and set(r.get("claim_ids") or []) <= ids
            and r.get("claim_ids")
            for r in payload["workflow_responses"]
        ):
            local_acc.add(
                "MISSING_WORKFLOW",
                f"workflow {key}",
                path="$.workflow_responses",
                fix_hint=f"Provide workflow_responses item with id={key!r}, non-empty answer, and valid claim_ids.",
            )

    for idx, wr in enumerate(payload["workflow_responses"]):
        if isinstance(wr, dict) and (wr.get("evidence_anchor") or wr.get("anchor_quotes") or wr.get("anchors") or wr.get("evidence_anchors")):
            wid = wr.get("id")
            for ce in cite_errors(wr, chunk_index):
                local_acc.add("WORKFLOW_CITATION", f"{wid} {ce}", path=f"$.workflow_responses[{idx}]")

    s = core["conservation_summary"]
    partial = bool(
        inv["faults"]
        or s["unreadable_or_corrupt_docs"]
        or not s["multi_document_satisfied"]
        or any(g["reason"] == "not_compared" for g in core["unreported_conditions"])
    )
    if not (
        s["multi_document_satisfied"]
        or (
            payload["status"] == "partial"
            and not re.search(
                r"多(?:篇|文献).{0,6}(?:比较完成|综合完成)|multi.paper comparison complete",
                draft,
                re.I,
            )
        )
    ):
        local_acc.add("SINGLE_PAPER_STATUS", "single paper requires status=partial and honest draft wording", path="$.status")

    n_docs = s["distinct_docs"]
    n_arms = s["total_study_arms"]
    snippet = f"比较文献总数 {n_docs}，研究臂总数 {n_arms}。\n"
    for sub in core["comparable_subsets"]:
        sid = sub["subset_id"]
        met = sub["metric"]
        med = sub["statistics"]["median"]
        unit = sub["unit"]
        snippet += f"{sid} {met} median={med} {unit}\n"
    authored = [claims, payload["workflow_responses"], draft, payload.get("brief") or ""]
    for key, v in (payload["contract_values"] or {}).items():
        if key not in TAX["skip"] and key not in core:
            authored.append(v)

    for idx, c in enumerate(claims):
        cid = c["claim_id"]
        for cited in re.findall(r"(?<![A-Za-z0-9_])SUB_\d+", c["text"]):
            matching_subs = [sub for sub in core["comparable_subsets"] if sub["subset_id"] == cited]
            if not matching_subs or (
                c.get("category") != "conservation_and_boundaries"
                and not any(set(c["arm_ids"]) <= set(sub["member_arms"]) for sub in matching_subs)
            ):
                local_acc.add("UNLINKED_SUBSET", f"unlinked subset {cited} in {cid}", path=f"$.claims[{idx}]")

    quotes = [c["evidence_quote"] for a in arms.values() for c in a["cells"].values()]
    oc_hits = overclaim_scan(unquoted(authored, quotes))
    if oc_hits:
        local_acc.add("OVERCLAIM", f"overclaim detected: {oc_hits[:3]}", path="$.claims", fix_hint="Qualify scope or remove unsupported universal/causal/pooling wording.")

    num_errs = comparison_number_errors(
        authored + [snippet],
        dict(core, tables=load(w / "tables_index.json")),
        quotes,
    )
    for ne in num_errs:
        local_acc.add("NUMERIC_MISMATCH", ne, path="$.claims", fix_hint="Use exact conservation and verified statistics values.")

    if acc is None and local_acc.has_errors:
        require(False, "; ".join(local_acc.blocking_issues(limit=5)))

    return dict(
        payload=payload,
        draft=draft,
        partial_required=partial or payload["status"] == "partial",
        core_sha256=digest(core),
        snippet=snippet,
    )


def reconcile(w):
    return reconcile_with_accumulator(w, acc=None)


def main():
    a = parser().parse_args()
    w = a.work
    acc = ErrorAccumulator("reconcile")
    try:
        r = reconcile_with_accumulator(w, acc=acc)
    except Exception as exc:
        acc.add("RECONCILE_EXCEPTION", str(exc)[:300], path="$")
        r = None
    if acc.has_errors or r is None:
        write_json(w / "reconcile_errors.json", acc.to_dict())
        raise AccumulatedValidationError(acc)
    write(w / "reconciled_comparison.json", r)
    write(w / "verified_comparison_snippet.md", r["snippet"])
    trace(w, "reconcile", r["payload"], r)
    print("verified", r["core_sha256"])


if __name__ == "__main__":
    run(main)
