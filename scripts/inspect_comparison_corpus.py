from common import *


def main():
    p = parser()
    for k in "list workorder tables metrics conditions faults workflows skeleton-hints contract state case task".split():
        p.add_argument("--" + k, action="store_true")
    for k in "doc para search regex cursor".split():
        p.add_argument("--" + k)
    for k, n in [("limit", 20), ("offset", 0), ("max-chars", INSPECT_MAX_CHARS)]:
        p.add_argument("--" + k, type=int, default=n)
    a = p.parse_args()
    w = a.work
    inv = inventory(w)
    order = inv["workorder"]
    start = max(0, a.offset)
    if a.cursor and start == 0:
        try:
            start = max(0, int(a.cursor))
        except ValueError:
            pass
    cap = max(80, min(INSPECT_MAX_CHARS, a.max_chars))

    if a.skeleton_hints:
        hp = w / "skeleton_hints.json"
        rows = [load(hp)] if hp.is_file() else [{"warning": "skeleton_hints.json not emitted yet"}]
    elif a.contract:
        schema, notes = contract(dict(order, **inv["case"]))
        rows = [dict(output_contract=schema, notes=notes)]
    elif a.state:
        sp = w / "state.json"
        rows = [load(sp)] if sp.is_file() else [{"status": "not_initialized"}]
    elif a.case:
        rows = [inv["case"]]
    elif a.task:
        rows = [dict(task_line=line) for line in inv.get("task", "").splitlines() if line.strip()]
    elif a.list:
        rows = inv["documents"]
    elif a.faults:
        rows = inv["faults"] + [
            r for r in inv["documents"] if r["issues"] or r["status"] != "readable"
        ]
    elif a.workflows:
        rows = order.get("workflow_items") or []
    elif a.workorder:
        rows = [{k: v} for k, v in order.items()]
    elif a.tables:
        rows = [dict(t, rows=row) for t in load(w / "tables_index.json") for row in t["rows"]]
    else:
        rows = lines(chunks_path(w, write_mode=False))
        rows = [
            {k: v for k, v in r.items() if k != "raw"}
            for r in rows
            if (not a.doc or str(r["source_document_id"]) == a.doc)
            and (not a.para or str(r["paragraph_id"]) == a.para)
        ]

    pat = a.regex or (
        r"%|rate|precision|yield|efficiency|率|指标|accuracy"
        if a.metrics
        else r"budget|dose|pH|mg|split|temperature|条件|样本"
        if a.conditions
        else ""
    )
    items = []
    for r in rows:
        s = dump(r)
        if a.search and a.search.casefold() not in s.casefold() or (pat and not re.search(pat, s, re.I)):
            continue
        items.extend(s[j : j + cap - 80] for j in range(0, len(s), max(40, cap - 80)))
    out = ""
    for j, s in enumerate(items[start : start + max(1, min(50, a.limit))], start):
        if len(out) + len(s) + 48 > cap:
            break
        out += s + "\n"
    end = start + out.count("\n")
    rendered = (out + f"--offset {end} / {len(items)}")[: cap]
    print(rendered)
    trace(w, "inspect", inventory_hash(inv), out)


if __name__ == "__main__":
    run(main)
