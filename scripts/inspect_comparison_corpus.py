from common import *


def main():
    p = parser()
    for k in "list workorder tables metrics conditions faults workflows".split():
        p.add_argument("--" + k, action="store_true")
    for k in "doc para search regex".split():
        p.add_argument("--" + k)
    for k, n in [("limit", 20), ("offset", 0), ("max-chars", 6000)]:
        p.add_argument("--" + k, type=int, default=n)
    a = p.parse_args()
    w = a.work
    inv = inventory(w)
    order = inv["workorder"]
    rows = lines(w / "paragraph_chunks.jsonl")
    if a.list:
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
    cap = max(80, min(6000, a.max_chars))
    for r in rows:
        s = dump(r)
        if a.search and a.search.casefold() not in s.casefold() or not re.search(pat, s, re.I):
            continue
        items.extend(s[j : j + cap - 50] for j in range(0, len(s), cap - 50))
    start = max(0, a.offset)
    out = ""
    for j, s in enumerate(items[start : start + max(1, min(50, a.limit))], start):
        if len(out) + len(s) + 48 > cap:
            break
        out += s + "\n"
    end = start + out.count("\n")
    print((out + f"--offset {end} / {len(items)}")[: max(0, a.max_chars - 1)])
    trace(w, "inspect", inventory_hash(inv), out)


if __name__ == "__main__":
    run(main)
