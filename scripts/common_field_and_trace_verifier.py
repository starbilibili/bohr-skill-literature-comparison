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


def verify(plan, inv, rows):
    check_schema(plan, "comparison_plan")
    order = inv["workorder"]
    require(
        plan["workorder_id"] == order.get("workorder_id", order.get("id", plan["workorder_id"])),
        "workorder_id",
    )
    locks = plan["anti_pooling_locks"]
    require(
        locks
        and all(v is True for v in locks.values())
        and set(as_dict(order.get("anti_pooling_locks"))) <= locks.keys(),
        "anti_pooling_locks",
    )
    fields = set(names(plan["common_field_schema"]))
    require(
        set(
            names(
                order.get("common_fields")
                or order.get("common_field_schema")
                or order.get("required_fields")
                or order.get("target_fields")
            )
        )
        <= fields,
        "missing common field",
    )
    index = {r["evidence_anchor"]: r for r in rows}
    require(len(index) == len(rows), "ambiguous anchors")
    valid = {d["source_document_id"] for d in inv["documents"] if d["status"] != "unreadable"}
    arms = copy.deepcopy(plan["extracted_arms"])
    seen = set()
    for a in arms:
        key = a["arm_id"]
        doc = a["source_document_id"]
        require(key not in seen and doc in valid, "duplicate arm or unavailable source")
        seen.add(key)
        primary = binding(a, doc, index)
        cells = {}

        def add(k, v, unit=None):
            ref = binding((a.get("field_evidence") or {}).get(k) or primary, doc, index)
            q = ref["evidence_quote"]
            implicit = k in ("raw_value", "raw_unit") and (
                a["raw_unit"] == "1"
                or (
                    a["raw_unit"] == "fraction"
                    and a["raw_value"] is not None
                    and 0 <= Decimal(str(a["raw_value"])) <= 1
                    and literal(a["raw_value"], q)
                )
            )
            if k != "raw_unit" or not implicit:
                require(literal(v, q), f"{key} {k} unsupported value {v}")
            if k == "direction" and re.fullmatch("significant|显著", str(v), re.I):
                require(not re.search(TAX["significance_guard"], q, re.I), "negated significance")
            if unit and unit not in ("pH", "1") and not implicit:
                require(quote_in_text(unit, q), f"{key} {k} unit not cited")
                nums = measured_values(q, unit)
                if nums:
                    require(Decimal(str(v)) in map(Decimal, nums), f"{key} {k} unit-value mismatch")
            cells[k] = dict(ref, value=v, unit=unit)

        missing = set(a["unreported_fields"])
        if a["raw_value"] is not None:
            require(Decimal(str(a["raw_value"])).is_finite(), "non-finite raw_value")
        for k in ("task", "metric", "material", "pollutant", "raw_unit"):
            if str(a[k]).lower() in ("unreported", "unknown", "未报告", "未知"):
                a[k] = None
        for k in sorted(
            fields
            | {"task", "metric", "material", "pollutant", "raw_value", "raw_unit", "budget"}
            | set(a.get("fields") or {})
            | ({"dataset"} if "dataset" in a else set())
        ):
            v = a.get(k, (a.get("fields") or {}).get(k))
            if v in (None, "", {}, []):
                require(k in missing, key + " missing unreported_fields " + k)
                continue
            require(k not in missing, key + " reported and missing " + k)
            if k == "budget":
                for name, b in sorted(v.items()):
                    if not b or b.get("value") is None or not b.get("unit"):
                        require(name in missing, "unreported " + name)
                        a["budget"][name] = None
                        continue
                    add("budget." + name, b["value"], b["unit"])
            else:
                add(k, v, a["raw_unit"] if k == "raw_value" else None)
        if a["raw_unit"] == "fraction" and a["raw_value"] is not None:
            percentages = measured_values(cells["raw_value"]["evidence_quote"], "%")
            require(
                Decimal(str(a["raw_value"])) not in map(Decimal, percentages),
                "fraction mislabeled",
            )
        require(
            not set(a["budget"]).intersection(k for k in missing if a["budget"].get(k)),
            "inconsistent missing budget",
        )
        for k in order.get("budget_fields") or []:
            require(k in a["budget"] or k in missing, "unreported budget " + k)
        if a["raw_unit"] == "fraction":
            require(a.get("value_scale_explicit") is True, "fraction scale")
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
    return arms


def locked(w):
    inv = inventory(w)
    plan = load(w / "comparison_plan_lock.json")
    rows = lines(w / "paragraph_chunks.jsonl")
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
    arms = verify(plan, inv, lines(w / "paragraph_chunks.jsonl"))
    write(w / "comparison_plan_lock.json", plan)
    write(w / "verified_extraction_cells.json", arms)
    trace(w, "verify", plan, arms)
    print("verified arms", len(arms))


if __name__ == "__main__":
    run(main)
