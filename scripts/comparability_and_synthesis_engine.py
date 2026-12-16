from unit_and_value_recalculator import *
import itertools, statistics


# BEGIN PORTABLE
def canonical(k, v):
    s = " ".join(str(v).casefold().split())
    if s in ("", "none", "unknown", "na", "n/a", "unreported", "未报告", "未知"):
        return None
    return RULES.get(("pollutant_and_dataset" if k == "pollutant" else k) + "_aliases", {}).get(
        s, s
    )


def compare(a, b, x, y, policy, required):
    tests = {}
    details = {}
    reasons = []
    miss = "unreported_one_or_both"
    bad = "incompatible"

    def test(k, l, r, equal):
        return (
            miss
            if l is None or r is None
            else bad
            if not equal
            else "exact_match"
            if a.get(k) == b.get(k)
            else "compatible_after_normalization"
        )

    for k in ("task", "metric", "material", "pollutant"):
        l, r = canonical(k, a[k]), canonical(k, b[k])
        tests[k] = test(k, l, r, l == r)
    for k, target in [
        ("dataset", "pollutant"),
        ("dye", "pollutant"),
        ("dataset_version", "pollutant"),
        ("split", "budget"),
        ("baseline", "budget"),
        ("sample", "budget"),
        ("method", "task"),
    ]:
        if k not in a and k not in b:
            continue
        l, r = canonical(k, a.get(k)), canonical(k, b.get(k))
        if l != r or l is None:
            reasons.append(k)
            if tests.get(target) != bad:
                tests[target] = test(k, l, r, False)
    l, r = x["normalized_unit"], y["normalized_unit"]
    ok = all(z["unit_conversion_status"] == "ok" for z in (x, y))
    tests["units"] = test(
        "raw_unit", l, r, ok and l == r and bool(a.get("delta")) == bool(b.get("delta"))
    )
    dims = set(x["budget"]) | set(y["budget"]) | set(required)
    for k in sorted(dims):
        u, v = x["budget"].get(k), y["budget"].get(k)
        if not u or not v:
            details[k] = miss
            continue
        if u["normalized_unit"] != v["normalized_unit"] or any(
            t["unit_conversion_status"] != "ok" for t in (u, v)
        ):
            details[k] = bad
            continue
        left, right = dec(u["normalized_value"]), dec(v["normalized_value"])
        tol = (
            dec(policy["pH_abs_tol"])
            if k.lower() == "ph"
            else dec(policy["temp_abs_tol_K"])
            if u["normalized_unit"] == "K"
            else dec(policy.get(k, policy["relative"])) * max(abs(left), abs(right))
        )
        require(tol >= 0, "tolerance")
        details[k] = test("budget", left, right, abs(left - right) <= tol)
    states = list(details.values()) + [tests.get("budget", "exact_match")]
    tests["budget"] = (
        bad
        if bad in states
        else miss
        if not dims or miss in states
        else "compatible_after_normalization"
        if "compatible_after_normalization" in states
        else "exact_match"
    )
    blocked = [k for k, v in tests.items() if v in (bad, miss)]
    if "budget" in blocked:
        reasons.append("BUDGET_MISMATCH" if tests["budget"] == bad else "MISSING_BUDGET")
    if "pollutant" in blocked:
        reasons.append("ANTI_POOL_UNLIKE_POLLUTANT_OR_DATASET")
    status = (
        "noncomparable"
        if bad in tests.values()
        else "partially_comparable"
        if blocked
        else "comparable"
    )
    return dict(
        arm_ids=[a["arm_id"], b["arm_id"]],
        dimensions=tests,
        budget_checks=details,
        blocked_dimensions=blocked,
        reasons=reasons,
        pair_comparability_status=status,
        anti_pooling_blocked=bool(blocked),
    )


def stats(nums):
    v = sorted(map(dec, nums))
    n = len(v)
    m = sum(v) / n
    q = statistics.quantiles(v, n=4, method="inclusive")
    ss = sum((x - m) ** 2 for x in v)
    return dict(
        n=n,
        min=fmt(v[0]),
        max=fmt(v[-1]),
        median=fmt(statistics.median(v)),
        mean=fmt(m),
        sd=fmt((ss / (n - 1)).sqrt()),
        iqr=fmt(q[2] - q[0]),
        range=fmt(v[-1] - v[0]),
        heterogeneity_Q_equal_weight=fmt(ss),
    )


def contrast(x, y):
    x, y = list(map(dec, x)), list(map(dec, y))

    def ranks(v):
        s = sorted(v)
        return [dec(s.index(t) + 1) + dec(s.count(t) - 1) / 2 for t in v]

    se2 = statistics.variance(x) / len(x) + statistics.variance(y) / len(y)
    rho = None
    if len(x) == len(y) and min(len(set(x)), len(set(y))) > 1:
        u, v = ranks(x), ranks(y)
        m = statistics.mean(u)
        rho = fmt(
            sum((a - m) * (b - m) for a, b in zip(u, v))
            / ((len(u) - 1) * statistics.stdev(u) * statistics.stdev(v))
        )
    return dict(
        welch_t=fmt((statistics.mean(x) - statistics.mean(y)) / se2.sqrt()) if se2 else None,
        mwu=fmt(sum(ranks(x + y)[: len(x)]) - dec(len(x) * (len(x) + 1)) / 2),
        spearman=rho,
    )


def compute(data):
    data = strip_private_raw_fields(data)
    arms = data["arms"]
    docs = data["documents"]
    norm = recalc(arms)
    by = {a["arm_id"]: a for a in arms}
    values = {z["arm_id"]: z for z in norm}
    pairs = []
    gaps = []
    conflicts = []
    edges = set()
    for doc in docs:
        if doc["status"] != "readable" or doc["source_document_id"] not in [
            a["source_document_id"] for a in arms
        ]:
            gaps.append(
                dict(
                    doc,
                    field="source",
                    reason=doc["status"] if doc["status"] != "readable" else "not_compared",
                )
            )
    for a, z in zip(arms, norm):
        src = {k: a[k] for k in COORD}
        for k in sorted(
            set(a["unreported_fields"]) | set(data["budget_fields"]) - set(z["budget"])
        ):
            gaps.append(dict(src, arm_id=a["arm_id"], field=k, reason="unreported"))
        for k, t in [("units", z), *z["budget"].items()]:
            if t["unit_conversion_status"] != "ok":
                gaps.append(
                    dict(src, arm_id=a["arm_id"], field=k, reason=t["unit_conversion_status"])
                )
    for a, b in itertools.combinations(arms, 2):
        if a["source_document_id"] == b["source_document_id"]:
            continue
        i, j = a["arm_id"], b["arm_id"]
        p = compare(a, b, values[i], values[j], data["policy"], data["budget_fields"])
        pairs.append(p)
        if not p["anti_pooling_blocked"]:
            edges.add(frozenset((i, j)))
        bad = p["blocked_dimensions"]
        tags = {
            "task": "method_or_baseline",
            "units": "metric_or_units",
            "metric": "metric_or_units",
            "material": "material",
            "pollutant": "pollutant_or_target",
            "budget": "budget_or_conditions",
        }
        dims = {tags[k] for k in bad}
        if set(p["reasons"]) & {"dataset", "sample", "split", "dataset_version"}:
            dims.add("sample_or_dataset")
        if "baseline" in p["reasons"]:
            dims.add("method_or_baseline")
        verdict = "indeterminate"
        if all(
            str(t.get("direction")).lower()
            not in ("none", "unclear", "unknown", "indeterminate", "unreported", "")
            for t in (a, b)
        ) and not set(bad) & {"task", "metric", "pollutant", "units"}:
            verdict = (
                ("partially_consistent" if bad else "consistent")
                if a["direction"] == b["direction"]
                else "conflicting"
            )
            if verdict == "conflicting" and not dims:
                dims.add("method_or_baseline")
        conflicts.append(
            dict(
                arm_ids=[i, j],
                verdict=verdict,
                conflict_attribution_dimensions=sorted(dims),
                observed_differences={
                    k: [a.get(k), b.get(k)] for k in bad + p["reasons"] if k in a or k in b
                },
                interpretation="conditions differ; causality unresolved"
                if bad
                else "matched dimensions; mechanism unresolved",
                sources=[{k: t[k] for k in COORD} for t in (a, b)],
            )
        )
    # Cover each eligible edge with a complete subgraph. Tolerance is not transitive.
    covered = set()
    subsets = []
    included = set()
    for p in pairs:
        ids = p["arm_ids"]
        if p["anti_pooling_blocked"] or frozenset(ids) in covered:
            continue
        group = list(ids)
        for k in by:
            if all(frozenset((k, j)) in edges for j in group):
                group.append(k)
        covered.update(frozenset(t) for t in itertools.combinations(group, 2))
        included.update(group)
        nums = [values[k]["normalized_value"] for k in group]
        dirs = [by[k].get("direction") for k in group]
        st = stats(nums)
        st["direction_agreement"] = (
            fmt(dec(max(Counter(dirs).values())) / len(dirs)) if all(dirs) else None
        )
        subsets.append(
            dict(
                subset_id=f"SUB_{len(subsets) + 1:02}",
                member_arms=group,
                member_docs=[by[k]["source_document_id"] for k in group],
                subset_comparability_verified=True,
                metric=by[group[0]]["metric"],
                unit=values[group[0]]["normalized_unit"],
                statistics=st,
            )
        )
    for req in data["numeric_claims"]:
        group = req["arm_ids"]
        require(
            len(group) >= 2
            and all(frozenset(t) in edges for t in itertools.combinations(group, 2)),
            "anti_pooling_blocked",
        )
        nums = [dec(values[k]["normalized_value"]) for k in group]
        op = req["operation"]
        if op in ("difference", "ratio"):
            require(len(nums) == 2, "two arms required")
            val = nums[0] - nums[1] if op == "difference" else nums[0] / nums[1]
        else:
            val = stats(nums)[op]
        check_value(val, req["value"])
    excluded = [p for p in pairs if p["anti_pooling_blocked"]]
    matrix = [dict(a, pooled_blocked=a["arm_id"] not in included) for a in arms]
    distinct = len({a["source_document_id"] for a in arms})
    n = sum(len(a["cells"]) for a in arms)
    s = dict(
        total_corpus_docs=len(docs),
        readable_corpus_docs=sum(d["status"] == "readable" for d in docs),
        partial_glyph_docs=sum(d["status"] == "partial_glyph" for d in docs),
        unreadable_or_corrupt_docs=sum(d["status"] == "unreadable" for d in docs),
        distinct_docs=distinct,
        multi_document_satisfied=distinct >= 2,
        total_extracted_cells=n + len(gaps),
        verified_grounded_cells=n,
        unreported_cells=len(gaps),
        missing_anchor_cells=0,
        unit_recalculation_mismatches_count=0,
        total_cross_doc_pairs=len(pairs),
        total_study_arms=len(arms),
        arms_in_comparable_subsets=len(included),
        arms_excluded_noncomparable_or_singleton=len(arms) - len(included),
        anti_pooling_violations_count=len(covered ^ edges),
        total_compared_findings=len(conflicts),
        noncomparable_conditions_count=len(excluded),
        unreported_conditions_count=len(gaps),
    )
    for k in ("comparable", "partially_comparable", "noncomparable"):
        s[k + "_pairs_count"] = sum(p["pair_comparability_status"] == k for p in pairs)
    for k in RULES["consistency_verdicts"]:
        s[k + "_findings_count"] = sum(c["verdict"] == k for c in conflicts)
    return dict(
        common_field_matrix=matrix,
        normalized_values=norm,
        comparability_matrix=pairs,
        comparable_subsets=subsets,
        noncomparable_conditions=excluded,
        unreported_conditions=gaps,
        conflict_attributions=conflicts,
        conservation_summary=s,
    )


# END PORTABLE


def portable():
    def block(name):
        return (
            (ROOT / "scripts" / (name + ".py"))
            .read_text()
            .split("# BEGIN PORTABLE\n", 1)[1]
            .split("# END PORTABLE", 1)[0]
            .split("def many(", 1)[0]
        )

    return (
        '''"""Run next to comparison_snapshot.json. Pipeline variables are "$S" "$I" "$W" "$O"."""
import itertools,statistics,json,hashlib,sys
from decimal import Decimal,getcontext
from collections import Counter
from pathlib import Path
getcontext().prec=28
def require(ok,msg):
    if not ok: raise ValueError(msg)
'''
        + "RULES="
        + repr(RULES)
        + "\nCOORD="
        + repr(COORD)
        + "\n"
        + block("common")
        + block("unit_and_value_recalculator")
        + block("comparability_and_synthesis_engine")
        + """
s=json.loads(Path(__file__).with_name("comparison_snapshot.json").read_text("utf8"))
v=compute(strip_private_raw_fields(s["inputs"]))
h=hashlib.sha256(json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
if h!=s["core_sha256"]:sys.exit("replay mismatch")
print("verified",h)
"""
    )


def generate(w, overlay):
    inv, plan, rows, original = locked(w)
    require(recalc(original) == load(w / "normalized_values.json"), "normalization drift")
    plan = copy.deepcopy(plan)
    overlay = copy.deepcopy(overlay)
    by = {a["arm_id"]: a for a in plan["extracted_arms"]}
    reviews = overlay.get("reviews") or []
    for r in reviews:
        patch = r.get("replace") or {}
        require(
            set(patch) <= set(COORD) - {"source_document_id"}
            and r["decision"] in ("agree", "replace"),
            "review",
        )
        require(bool(patch) == (r["decision"] == "replace"), "review decision")
        by[r["arm_id"]].update(patch)
    arms = verify(plan, inv, rows)
    order = inv["workorder"]
    policy = dict(RULES["budget_tolerance"], **(order.get("budget_tolerance") or {}))
    require(
        all(
            str(policy[k]) == str(v) or dec(policy[k]) == dec(v)
            for k, v in plan["budget_tolerance_policy"].items()
        ),
        "unauthorized tolerance",
    )
    docs = [
        {k: r[k] for k in ("source_document_id", "status", "issues", "sha256") if k in r}
        for r in inv["documents"]
    ]
    data = strip_private_raw_fields(
        dict(
            arms=arms,
            documents=docs,
            budget_fields=order.get("budget_fields") or [],
            policy=policy,
            numeric_claims=(plan.get("numeric_claims") or [])
            + [c for a in arms for c in a.get("numeric_claims") or []],
        )
    )
    core = compute(data)
    review = dict(
        reviews=reviews,
        adjudication_agreement_rate=sum(r["decision"] == "agree" for r in reviews) / len(reviews)
        if reviews
        else None,
    )
    return core, dict(
        inputs=data, core_sha256=digest(core), review=review, inventory_sha256=inventory_hash(inv)
    )


def rollback(w):
    overlay = copy.deepcopy(load(w / "review_overlay_lock.json"))
    core, snap = generate(w, overlay)
    require(
        core == load(w / "comparison_results.json")
        and snap == load(w / "comparison_snapshot.json"),
        "replay mismatch",
    )
    return core, snap


def main():
    p = parser("review-overlay")
    p.add_argument("--rollback-verify", action="store_true")
    a = p.parse_args()
    w = a.work
    if a.rollback_verify:
        core, snap = rollback(w)
        write(w / "rollback_verification.json", dict(agreement_rate=1.0, core_sha256=digest(core)))
        trace(w, "rollback", snap, core)
        print("rollback agreement 1.0", digest(core))
        return
    overlay = copy.deepcopy(work_read(w, a.review_overlay) if a.review_overlay else {})
    core, snap = generate(w, overlay)
    extra = {}
    if not a.stdlib_only:
        try:
            from scipy.stats import iqr

            vals = {z["arm_id"]: z["normalized_value"] for z in core["normalized_values"]}
            extra["scipy_crosscheck_max_diff"] = max(
                [
                    abs(
                        float(iqr([float(vals[i]) for i in s["member_arms"]]))
                        - float(s["statistics"]["iqr"])
                    )
                    for s in core["comparable_subsets"]
                ],
                default=0,
            )
        except Exception:
            extra["scipy"] = "unavailable"
    write(w / "review_overlay_lock.json", overlay)
    write(w / "comparison_results.json", core)
    write(w / "comparison_snapshot.json", snap)
    write(w / "repro_comparison_audit.py", portable())
    trace(w, "synthesize", snap, core, **extra)
    print("subsets", len(core["comparable_subsets"]), digest(core))


if __name__ == "__main__":
    run(main)
