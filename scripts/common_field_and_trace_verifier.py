from common import *
import copy

COORD = "source_document_id paragraph_id evidence_anchor evidence_quote".split()


def names(items):
    return [
        x
        if isinstance(x, str)
        else x.get("field_id") or x.get("name") or x.get("field") or x.get("key") or x.get("id")
        for x in items or []
    ]


def binding(ref, doc, index):
    c = {k: ref[k] for k in COORD}
    r = index.get(c["evidence_anchor"])
    require(
        r
        and not r["in_references"]
        and doc == c["source_document_id"] == r["source_document_id"]
        and r["paragraph_id"] == c["paragraph_id"],
        "invalid source or reference: " + str(c["evidence_anchor"]),
    )
    require(quote_in_text(c["evidence_quote"], r["text"]), "quote mismatch " + c["evidence_anchor"])
    return c


NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"


def measured_values(q, unit):
    # Consume both unit labels in "94.2% ± 1.5%" but capture only the center.
    u = re.escape(unit)
    uncertainty = rf"(?:(?:{u}\s*)?(?:±|\+/-)\s*{NUMBER}\s*)?"
    return re.findall(rf"(?<![\d.])({NUMBER})\s*{uncertainty}\(?{u}(?![A-Za-z])", q)


def literal(value, q):
    try:
        n = Decimal(str(value))
        return n.is_finite() and any(
            Decimal(x) == n
            for x in re.findall(r"(?<![\d.])" + NUMBER, q)
        )
    except ArithmeticError:
        return quote_in_text(str(value), q)


def verify_with_accumulator(plan, inv, rows, acc=None):
    local_acc = acc if acc is not None else ErrorAccumulator("plan")

    def fail(code, msg, path="$", fix_hint=""):
        local_acc.add(code, msg, path=path, fix_hint=fix_hint)

    hits = has_placeholder_guard(plan)
    if hits:
        fail(
            "PLACEHOLDER_IN_PLAN",
            f"plan contains disallowed placeholder(s): {hits[:4]}",
            path="$.plan",
            fix_hint="Replace placeholder tokens with grounded values from the corpus.",
        )

    plan_schema = load(ROOT / "schemas/comparison_plan.schema.json")
    schema_errs = validate_against_contract(plan, plan_schema, root_schema=plan_schema, return_details=True)
    if schema_errs:
        local_acc.extend_from_schema_errors(schema_errs)

    if local_acc.has_errors and not isinstance(plan, dict):
        if acc is None:
            require(False, "; ".join(local_acc.blocking_issues(limit=5)))
        return []

    order = inv["workorder"]
    exp_wo = order.get("workorder_id", order.get("id", plan.get("workorder_id")))
    if plan.get("workorder_id") != exp_wo:
        fail("WORKORDER_ID_MISMATCH", f"workorder_id mismatch: expected {exp_wo!r}", path="$.workorder_id", fix_hint=f"Set workorder_id to {exp_wo!r}.")

    locks = as_dict(plan.get("anti_pooling_locks"))
    req_locks = set(as_dict(order.get("anti_pooling_locks")))
    if not (locks and all(v is True for v in locks.values()) and req_locks <= locks.keys()):
        expected_locks = sorted(req_locks or {"distinct_documents", "all_dimensions", "retain_gaps"})
        fail(
            "ANTI_POOLING_LOCKS",
            "anti_pooling_locks invalid or incomplete",
            path="$.anti_pooling_locks",
            fix_hint=f"Set all anti_pooling_locks ({expected_locks}) to true.",
        )

    fields = set(names(plan.get("common_field_schema")))
    req_fields = set(
        names(
            order.get("common_fields")
            or order.get("common_field_schema")
            or order.get("required_fields")
            or order.get("target_fields")
        )
    )
    if not (req_fields <= fields):
        missing_cf = sorted(req_fields - fields)
        fail(
            "MISSING_COMMON_FIELD",
            f"missing common field(s): {missing_cf}",
            path="$.common_field_schema",
            fix_hint=f"Include required workorder fields: {missing_cf}.",
        )

    index = {r["evidence_anchor"]: r for r in rows}
    if len(index) != len(rows):
        fail("AMBIGUOUS_ANCHORS", "ambiguous anchors in paragraph chunks", path="$")

    valid = {d["source_document_id"] for d in inv["documents"] if d["status"] != "unreadable"}
    arms = copy.deepcopy(as_list(plan.get("extracted_arms")))
    seen = set()

    for idx, a in enumerate(arms):
        if not isinstance(a, dict):
            fail("INVALID_ARM", f"arm at index {idx} is not an object", path=f"$.extracted_arms[{idx}]")
            continue
        key = a.get("arm_id")
        doc = a.get("source_document_id")
        arm_path = f"$.extracted_arms[{idx}]"
        if not key or key in seen or doc not in valid:
            fail(
                "DUPLICATE_OR_INVALID_ARM",
                f"duplicate arm or unavailable source: arm_id={key!r}, doc={doc!r}",
                path=arm_path,
                fix_hint="Use unique arm_id and readable source_document_id from corpus_inventory.json.",
            )
            continue
        seen.add(key)

        try:
            primary = binding(a, doc, index)
        except Exception as exc:
            fail("PRIMARY_EVIDENCE", str(exc), path=f"{arm_path}.evidence_anchor", fix_hint="Copy exact source_document_id, paragraph_id, evidence_anchor and verbatim quote from inspect output.")
            continue

        if a.get("anchor_quotes") or a.get("anchors") or a.get("evidence_anchors"):
            for ce in cite_errors(a, index, doc=doc):
                fail("MULTI_CITATION", f"{key} {ce}", path=f"{arm_path}.anchor_quotes", fix_hint="Fix only the cited anchor whose quote/binding failed.")

        cells = {}

        def add(k, v, unit=None):
            fe = (a.get("field_evidence") or {}).get(k)
            if fe and (fe.get("anchor_quotes") or fe.get("anchors") or fe.get("evidence_anchors")):
                for ce in cite_errors(fe, index, doc=doc):
                    fail("FIELD_MULTI_CITATION", f"{key} {k} {ce}", path=f"{arm_path}.field_evidence.{k}")
            try:
                ref = binding(fe or primary, doc, index)
            except Exception as exc:
                fail("FIELD_EVIDENCE", f"{key} {k}: {exc}", path=f"{arm_path}.field_evidence.{k}")
                return
            q = ref["evidence_quote"]
            implicit = k in ("raw_value", "raw_unit") and (
                a.get("raw_unit") == "1"
                or (
                    a.get("raw_unit") == "fraction"
                    and a.get("raw_value") is not None
                    and 0 <= Decimal(str(a["raw_value"])) <= 1
                    and literal(a["raw_value"], q)
                )
            )
            if k != "raw_unit" or not implicit:
                if not literal(v, q):
                    fail("UNSUPPORTED_VALUE", f"{key} {k} unsupported value {v}", path=f"{arm_path}.{k}", fix_hint=f"Ensure {v!r} appears verbatim in evidence_quote for {k}.")
                    return
            if k == "direction" and re.fullmatch("significant|显著", str(v), re.I):
                if re.search(TAX["significance_guard"], q, re.I):
                    fail("NEGATED_SIGNIFICANCE", f"{key} negated significance", path=f"{arm_path}.direction")
                    return
            if unit and unit not in ("pH", "1") and not implicit:
                if not quote_in_text(unit, q):
                    fail("UNIT_NOT_CITED", f"{key} {k} unit not cited", path=f"{arm_path}.{k}", fix_hint=f"Ensure unit {unit!r} is present in evidence_quote.")
                    return
                nums = measured_values(q, unit)
                if nums:
                    try:
                        if Decimal(str(v)) not in map(Decimal, nums):
                            fail("UNIT_VALUE_MISMATCH", f"{key} {k} unit-value mismatch", path=f"{arm_path}.{k}")
                            return
                    except Exception:
                        fail("UNIT_VALUE_MISMATCH", f"{key} {k} unit-value mismatch", path=f"{arm_path}.{k}")
                        return
            cells[k] = dict(ref, value=v, unit=unit)

        missing = set(as_list(a.get("unreported_fields")))
        if a.get("raw_value") is not None:
            try:
                if not Decimal(str(a["raw_value"])).is_finite():
                    fail("NON_FINITE_RAW", f"{key} non-finite raw_value", path=f"{arm_path}.raw_value")
            except Exception:
                fail("NON_FINITE_RAW", f"{key} non-finite raw_value", path=f"{arm_path}.raw_value")

        for k in ("task", "metric", "material", "pollutant", "raw_unit"):
            if str(a.get(k)).lower() in ("unreported", "unknown", "未报告", "未知"):
                a[k] = None

        for k in sorted(
            fields
            | {"task", "metric", "material", "pollutant", "raw_value", "raw_unit", "budget"}
            | set(a.get("fields") or {})
            | ({"dataset"} if "dataset" in a else set())
        ):
            v = a.get(k, (a.get("fields") or {}).get(k))
            if v in (None, "", {}, []):
                if k not in missing:
                    fail("MISSING_UNREPORTED_FIELD", f"{key} missing unreported_fields {k}", path=f"{arm_path}.unreported_fields", fix_hint=f"Add {k!r} to unreported_fields or supply a grounded value.")
                continue
            if k in missing:
                fail("REPORTED_AND_MISSING", f"{key} reported and missing {k}", path=f"{arm_path}.unreported_fields")
                continue
            if k == "budget":
                if not isinstance(v, dict):
                    fail("INVALID_BUDGET", f"{key} budget must be object", path=f"{arm_path}.budget")
                    continue
                for name, b in sorted(v.items()):
                    if not b or not isinstance(b, dict) or b.get("value") is None or not b.get("unit"):
                        if name not in missing:
                            fail("UNREPORTED_BUDGET_SUBKEY", f"unreported {name}", path=f"{arm_path}.budget.{name}")
                        a["budget"][name] = None
                        continue
                    add("budget." + name, b["value"], b["unit"])
            else:
                add(k, v, a.get("raw_unit") if k == "raw_value" else None)

        if a.get("raw_unit") == "fraction" and a.get("raw_value") is not None and "raw_value" in cells:
            percentages = measured_values(cells["raw_value"]["evidence_quote"], "%")
            if Decimal(str(a["raw_value"])) in map(Decimal, percentages):
                fail("FRACTION_MISLABELED", f"{key} fraction mislabeled", path=f"{arm_path}.raw_unit")

        if isinstance(a.get("budget"), dict) and set(a["budget"]).intersection(k for k in missing if a["budget"].get(k)):
            fail("INCONSISTENT_MISSING_BUDGET", f"{key} inconsistent missing budget", path=f"{arm_path}.budget")

        for k in order.get("budget_fields") or []:
            if k not in as_dict(a.get("budget")) and k not in missing:
                fail("UNREPORTED_BUDGET", f"{key} unreported budget {k}", path=f"{arm_path}.unreported_fields", fix_hint=f"Add budget.{k} or list {k!r} in unreported_fields.")

        if a.get("raw_unit") == "fraction" and a.get("value_scale_explicit") is not True:
            fail("FRACTION_SCALE", f"{key} fraction scale", path=f"{arm_path}.value_scale_explicit", fix_hint="Set value_scale_explicit: true for fraction units.")

        for k in (
            "molecular_weight",
            "direction",
            "sample",
            "method",
            "baseline",
            "split",
            "dataset_version",
            "dye",
        ):
            if a.get(k) is not None:
                add(k, a[k])
        a["cells"] = cells

    if acc is None and local_acc.has_errors:
        require(False, "; ".join(local_acc.blocking_issues(limit=5)))
    return arms


def verify(plan, inv, rows):
    return verify_with_accumulator(plan, inv, rows, acc=None)


def locked(w):
    inv = inventory(w)
    plan = load(w / "comparison_plan_lock.json")
    rows = lines(chunks_path(w, write_mode=False))
    require(
        digest(rows) == inv["chunks_sha256"] and plan == load(w / "comparison_plan.json"),
        "lock drift",
    )
    arms = verify(plan, inv, rows)
    require(arms == load(w / "verified_extraction_cells.json"), "cell drift")
    return inv, plan, rows, arms


def main():
    a = parser().parse_args()
    w = a.work
    inv = inventory(w)
    plan = load(w / "comparison_plan.json")
    rows = lines(chunks_path(w, write_mode=False))
    acc = ErrorAccumulator("verify")
    arms = verify_with_accumulator(plan, inv, rows, acc=acc)
    if acc.has_errors:
        write_json(w / "plan_errors.json", acc.to_dict())
        raise AccumulatedValidationError(acc)
    write(w / "comparison_plan_lock.json", plan)
    write(w / "verified_extraction_cells.json", arms)
    trace(w, "verify", plan, arms)
    print("verified arms", len(arms))


if __name__ == "__main__":
    run(main)
