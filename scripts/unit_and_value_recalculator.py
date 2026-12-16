from common_field_and_trace_verifier import *


# BEGIN PORTABLE
def dec(x):
    d = Decimal(str(x))
    require(d.is_finite(), "nonfinite")
    return d


def fmt(d):
    return format(d.normalize(), "f") if d else "0"


def unit_name(u):
    return {
        "°C": "degC",
        "C": "degC",
        "µg/mL": "ug/mL",
        "μg/mL": "ug/mL",
        "1/h": "h^-1",
        "1/min": "min^-1",
        "h⁻¹": "h^-1",
        "min⁻¹": "min^-1",
        "1/s": "s^-1",
        "min−1": "min^-1",
        "min-1": "min^-1",
        "h−1": "h^-1",
        "h-1": "h^-1",
        "% removal": "%",
    }.get(u, u)


def convert(value, unit, target=None, delta=False, molecular_weight=None):
    if value is None or not unit:
        return dict(
            normalized_value=None, normalized_unit=None, unit_conversion_status="unreported"
        )
    rules = RULES["unit_conversions"]
    u = unit_name(unit)
    x = dec(value)
    if u == "fraction":
        require(0 <= x <= 1, "fraction bounds")

    def spec(k):
        return rules.get(k, [k, 1, 1])

    fam, m, n, *offset = spec(u)
    t = unit_name(target) if target else fam
    dest, a, b, *bias = spec(t)
    z = x * dec(m) / dec(n) + (dec(offset[0]) if offset and not delta else 0)
    status = "ok"
    if fam != dest:
        if {fam, dest} == {"mmol/L", "g/L"}:
            if molecular_weight is None:
                status = "unconvertible_missing_mw"
            else:
                mw = dec(molecular_weight)
                require(mw > 0, "invalid mw")
                z = z * mw / 1000 if fam == "mmol/L" else z * 1000 / mw
        else:
            status = "incompatible_dimension"
    z = (z - (dec(bias[0]) if bias and not delta else 0)) * dec(b) / dec(a)
    return dict(
        normalized_value=fmt(z) if status == "ok" else None,
        normalized_unit=t,
        unit_conversion_status=status,
    )


def check_value(actual, reported):
    if reported is not None:
        require(
            actual is not None and abs(dec(actual) - dec(reported)) <= dec("1e-9"),
            "value_tampering_mismatch",
        )


def recalc(arms):
    values = []
    for a in arms:

        def norm(v, u, node):
            t = node.get("target_unit") or ("g/L" if u == "mmol/L" else None)
            z = convert(v, u, t, node.get("delta") is True, a.get("molecular_weight"))
            check_value(
                z["normalized_value"],
                node.get("reported_normalized_value", node.get("normalized_value")),
            )
            return z

        z = norm(a["raw_value"], a["raw_unit"], a)
        budget = {k: norm(b["value"], b["unit"], b) for k, b in a["budget"].items() if b}
        values.append(dict(z, arm_id=a["arm_id"], budget=budget))
    return values


# END PORTABLE


def main():
    a = parser().parse_args()
    w = a.work
    inv, plan, rows, arms = locked(w)
    vals = recalc(arms)
    write(w / "normalized_values.json", vals)
    write(
        w / "unit_audit_report.json",
        dict(unit_recalculation_mismatches_count=0, sha256=digest(vals), precision=28),
    )
    trace(w, "recalc", arms, vals)
    print("recomputed", len(vals))


if __name__ == "__main__":
    run(main)
