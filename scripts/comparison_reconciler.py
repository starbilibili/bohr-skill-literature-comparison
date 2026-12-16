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


def verify_comparison_numbers(text, counts, quotes=(), verified=()):
    total = counts.get("conservation_summary", counts)
    rows = counts.get("common_field_matrix") or []
    scopes = defaultdict(list)
    for r in rows:
        scopes[str(r["source_document_id"])].append(r)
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
                require(total.get(key) == int(m[1]), "global count " + m[0])
        for c in clauses(s):
            ids = [
                k
                for k in scopes
                if re.search(r"(?<![A-Za-z0-9_])" + re.escape(k) + r"(?![A-Za-z0-9_])", c)
            ]
            local = len(ids) == 1 and not re.search(
                r"共|合计|总计|总量|间|比较|对比|–|\bvs\b|/", c, re.I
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
            for m in re.finditer(r"提取\s*(\d+)\s*(?:项|条|个)", c):
                require(int(m[1]) in sizes, "extraction count " + m[0])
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
                r"(?<![a-zA-Z_])(p_adj_fdr_bh|p_adj_holm|p_raw|p_adj|p|mean|median|sd|iqr|n|min|max|normalized_value|raw_value|均值|中位数)\s*[=:：]\s*("
                + num
                + ")",
                c,
                re.I,
            ):
                k = {"均值": "mean", "中位数": "median"}.get(m[1], m[1].lower())
                if k == "min" and re.search(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?\s+$", c[: m.start()]):
                    continue
                keys = ["p", "p_raw", "p_adj", "p_adj_holm", "p_adj_fdr_bh"] if k == "p" else [k]
                options = set().union(*(pool[key] for key in keys))
                if k == "n":
                    options.update(x for x in sizes if x is not None)
                require(
                    any(abs(dec(m[2]) - x) <= dec("1e-9") for x in options), "unsupported " + m[0]
                )
            for pat in TAX["STRIP_PATTERNS"]:
                c = re.sub(pat, " ", c, flags=re.I)
            for k, v in re.findall(r"([a-zA-Z_]+)\s*=\s*(" + num + ")", c):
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
                    require(dec(v) in vals[k], "unknown number " + k)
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


def reconcile(w):
    core, snap = rollback(w)
    conserve(core)
    inv = inventory(w)
    payload = load(w / "comparison_payload.json")
    check_schema(payload, "comparison_payload")
    payload = template_backfill(payload, core)
    draft = readable(w / "draft.md").read_text()
    claims = payload["claims"]
    ids = {c["claim_id"] for c in claims}
    require(len(ids) == len(claims) and all(re.fullmatch(r"C[\w-]+", i) for i in ids), "claim ids")
    require(set(RULES["claims_categories"]) <= {c["category"] for c in claims}, "six categories")
    arms = {r["arm_id"]: r for r in core["common_field_matrix"]}
    for c in claims:
        c["sources"] = [{k: arms[i][k] for k in COORD} for i in c["arm_ids"]]
        if c.get("subset_id") or any(
            not negated(clause[: m.start()])
            for clause in clauses(c["text"])
            for m in re.finditer(
                r"\b(?:mean|median|pooled average|were pooled|were averaged)\b|均值|中位数|合并计算|合并平均|一起池化",
                clause,
                re.I,
            )
        ):
            require(
                any(
                    set(c["arm_ids"]) <= set(s["member_arms"])
                    and c.get("subset_id", s["subset_id"]) == s["subset_id"]
                    for s in core["comparable_subsets"]
                ),
                "unverified pooling",
            )
    for l in draft.splitlines():
        if l.strip() and not l.startswith("#"):
            refs = set(re.findall(r"\[(C[\w-]+)\]", l))
            require(refs and refs <= ids, "draft claim link")
            if any(
                not negated(clause[: m.start()])
                for clause in clauses(l)
                for m in re.finditer(
                    r"\b(?:mean|median|pooled average|were pooled)\s*(?:=|was|is)|均值为|中位数为|合并计算|一起池化",
                    clause,
                    re.I,
                )
            ):
                cited = {i for c in claims if c["claim_id"] in refs for i in c["arm_ids"]}
                require(
                    any(cited <= set(g["member_arms"]) for g in core["comparable_subsets"]),
                    "unverified draft pooling",
                )
    for item in inv["workorder"].get("workflow_items") or []:
        key = item if isinstance(item, str) else item.get("id") or item.get("item_id")
        require(
            any(
                r.get("id") == key
                and r.get("answer")
                and set(r.get("claim_ids") or []) <= ids
                and r.get("claim_ids")
                for r in payload["workflow_responses"]
            ),
            "workflow " + str(key),
        )
    s = core["conservation_summary"]
    partial = bool(
        inv["faults"]
        or s["unreadable_or_corrupt_docs"]
        or not s["multi_document_satisfied"]
        or any(g["reason"] == "not_compared" for g in core["unreported_conditions"])
    )
    require(
        s["multi_document_satisfied"]
        or (
            payload["status"] == "partial"
            and not re.search(
                r"多(?:篇|文献).{0,6}(?:比较完成|综合完成)|multi.paper comparison complete",
                draft,
                re.I,
            )
        ),
        "single paper",
    )
    snippet = f"比较文献总数 {s['distinct_docs']}，研究臂总数 {s['total_study_arms']}。\n"
    for sub in core["comparable_subsets"]:
        snippet += f"{sub['subset_id']} {sub['metric']} median={sub['statistics']['median']} {sub['unit']}\n"
    authored = [claims, payload["workflow_responses"], draft, payload.get("brief") or ""]
    for key, v in (payload["contract_values"] or {}).items():
        if key not in TAX["skip"] and key not in core:
            authored.append(v)
    for c in claims:
        for cited in re.findall(r"(?<![A-Za-z0-9_])SUB_\d+", c["text"]):
            require(
                any(
                    s["subset_id"] == cited and set(c["arm_ids"]) <= set(s["member_arms"])
                    for s in core["comparable_subsets"]
                ),
                "unlinked subset",
            )
    quotes = [c["evidence_quote"] for a in arms.values() for c in a["cells"].values()]
    require(not overclaim_scan(unquoted(authored, quotes)), "overclaim")
    verify_comparison_numbers(
        authored + [snippet],
        dict(core, tables=load(w / "tables_index.json")),
        [c["evidence_quote"] for a in arms.values() for c in a["cells"].values()],
    )
    return dict(
        payload=payload,
        draft=draft,
        partial_required=partial or payload["status"] == "partial",
        core_sha256=digest(core),
        snippet=snippet,
    )


def main():
    a = parser().parse_args()
    w = a.work
    r = reconcile(w)
    write(w / "reconciled_comparison.json", r)
    write(w / "verified_comparison_snippet.md", r["snippet"])
    trace(w, "reconcile", r["payload"], r)
    print("verified", r["core_sha256"])


if __name__ == "__main__":
    run(main)
