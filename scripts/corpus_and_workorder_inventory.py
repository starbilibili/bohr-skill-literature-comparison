"""Build the read-only corpus index before model extraction."""

from common import *


ISOLATED_DIRS = frozenset({".git", "work", "output", "_index", "__pycache__", ".venv", "node_modules", "local_tests", "submission", "CARD_A_HARNESS"})


def snapshot(root):
    result = {}
    for folder, dirs, files in os.walk(root, followlinks=False):
        for d in dirs[:]:
            if d in ISOLATED_DIRS or d.startswith(("test_", "eval_")):
                dirs.remove(d)
            elif (Path(folder) / d).is_symlink():
                files.append(d)
                dirs.remove(d)
        for f in sorted(files):
            if f == ".DS_Store" or f.endswith(".pyc"):
                continue
            if f.startswith(("test_", "eval_", "run_bench_")):
                continue
            p = Path(folder) / f
            try:
                h = sha(p)
            except (ValueError, OSError):
                h = None
            result[p.relative_to(root).as_posix()] = h
    return result


def paragraph_chunks(pages):
    refs = fence = False
    for page, ls in pages:
        buf = []
        for i, line in enumerate(ls + [""], 1):
            t = line.strip()
            heading = re.sub(r"^[#\s\d.IVX-]+", "", t).rstrip(":：")
            mark = re.match(r"^(?:<!--\s*para:([^>]+?)\s*-->|\[(P[\w.-]+)\])\s*", t)
            boundary = not fence and (
                not t
                or mark
                or t.startswith(("#", "~~~", "```"))
                or re.fullmatch(r"References|Bibliography|参考文献", heading, re.I)
                or BODY_HEADING.fullmatch(t)
            )
            if buf and (boundary or i > len(ls)):
                yield dict(
                    page=page,
                    start=start,
                    end=i - 1,
                    text="\n".join(buf),
                    paragraph_id=pid,
                    in_references=refs,
                )
                buf = []
            if not t and not fence:
                continue
            if not fence:
                if re.fullmatch(r"References|Bibliography|参考文献", heading, re.I):
                    refs = True
                elif BODY_HEADING.fullmatch(t) and leaves_references(t, t):
                    refs = False
            if t.startswith(("~~~", "```")):
                fence = not fence
            if not buf:
                start = i
                pid = None
            if mark:
                pid = mark[1] or mark[2]
                line = t[mark.end() :]
            buf.append(line)


def bridges(rows, cross):
    for x, y in zip(rows, rows[1:]):
        if (
            any(z["in_references"] for z in (x, y))
            or x["source_document_id"] != y["source_document_id"]
            or y["page"] - x["page"] != int(cross)
        ):
            continue
        yield dict(
            x,
            text=x["text"] + ("\f" if cross else "\n") + y["text"],
            evidence_anchor=x["evidence_anchor"] + "+" + y["evidence_anchor"],
            through_paragraph_id=y["paragraph_id"],
            kind="cross_page" if cross else "same_page",
        )


def same_page_chunks(rows):
    return bridges(rows, False)


def cross_page_chunks(rows):
    return bridges(rows, True)


def table_rows(text):
    rows = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith(("#", "%"))]
    if not rows:
        return []
    for d in "\t,;|":
        if d in rows[0]:
            return list(csv.reader(rows, delimiter=d))
    return [l.split() for l in rows]


def records(obj, doc, refs=False):
    if isinstance(obj, list):
        for r in obj:
            yield from records(r, doc, refs)
        return
    r = as_dict(obj)
    doc = r.get("source_document_id", r.get("doc_id", doc))
    refs = refs or bool(
        re.fullmatch("references|bibliography|ref-list", str(r.get("section", "")), re.I)
    )
    keys = [
        k
        for k in (
            "documents",
            "papers",
            "paragraphs",
            "sections",
            "content",
            "body",
            "records",
            "references",
            "passages",
            "data",
            "tables",
            "chunks",
        )
        if isinstance(r.get(k), (list, dict))
    ]
    txt = r.get("text") or r.get("paragraph_text") or r.get("full_text") or r.get("content")
    if not keys or (isinstance(txt, str) and txt):
        yield dict(
            source_document_id=doc,
            paragraph_id=r.get("paragraph_id", r.get("para_id")),
            page=r.get("page") or 1,
            text=txt
            if isinstance(txt, str) and txt
            else obj
            if isinstance(obj, str)
            else dump(obj),
            in_references=refs,
            raw=obj,
        )
    for k in keys:
        yield from records(r[k], doc, refs or k == "references")


def parse(p, doc, stdlib):
    ext = p.suffix.lower()
    issues = []
    tables = []
    rows = []
    if ext == ".pdf":
        o = extract_pdf(p, stdlib)
        issues = o["issues"]
        if o["status"] != "ok":
            issues.append(o["status"])
        rows = list(paragraph_chunks(o["pages"]))
    elif ext in (".xlsx", ".db", ".sqlite", ".sqlite3"):
        tables = list((xlsx if ext == ".xlsx" else sqltables)(p))
    elif ext == ".docx":
        with office(p) as z:
            xml = parse_xml(z.read("word/document.xml").decode())
            rows = list(
                paragraph_chunks([(1, "\n\n".join(content(e) for e in xml.iter("p")).splitlines())])
            )
    else:
        text, enc = decode(readable(p).read_bytes())
        require("\x00" not in text, "binary")
        if ext in (".json", ".jsonl", ".ndjson"):
            obj = (
                json.loads(text)
                if ext == ".json"
                else [json.loads(l) for l in text.splitlines() if l.strip()]
            )
            rows = list(records(obj, doc))
            if as_dict(obj).get("isWithdrawn") is True:
                issues.append("withdrawn")
            if as_dict(obj).get("availability") in ("abstract_only", "unavailable_fulltext"):
                issues.append("unavailable_fulltext")
            if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
                tables = [("records", obj)]
            if any(as_dict(r.get("raw")).get("isWithdrawn") is True for r in rows):
                issues.append("withdrawn")
        elif ext in (".xml", ".nxml"):
            root = parse_xml(text)

            def walk(e, d, ref=False):
                d = e.get("source_document_id", e.get("doc_id", d))
                if e.tag in ("article", "document", "result"):
                    d = e.findtext("source_document_id") or e.findtext("doc_id") or d
                if e.findtext("isWithdrawn", "").lower() == "true":
                    issues.append("withdrawn")
                ref = (
                    ref
                    or e.tag in ("ref-list", "ref", "references")
                    or e.get("sec-type") == "references"
                )
                if e.tag in (
                    "abstractText",
                    "p",
                    "paragraph",
                    "article-title",
                    "title",
                    "tr",
                    "abstract-text",
                    "ref",
                ):
                    t = " | ".join(content(c) for c in e) if e.tag == "tr" else content(e)
                    if t:
                        rows.append(
                            dict(
                                source_document_id=d,
                                paragraph_id=e.get("paragraph_id", e.get("id"))
                                or e.findtext("paragraph_id"),
                                text=t,
                                in_references=ref,
                            )
                        )
                else:
                    for c in e:
                        walk(c, d, ref)

            walk(root, doc)
        elif ext == ".nbib":
            items = list(nbib_entries(text))
            rows = []
            for idx_n, rec in enumerate(items, 1):
                pmid = (rec.get("PMID") or [""])[0].strip()
                ti = " ".join(rec.get("TI") or [])
                ab = " ".join(rec.get("AB") or [])
                dp = " ".join(rec.get("DP") or [])
                ta = " ".join(rec.get("TA") or [])
                body = "\n".join(x for x in (f"PMID: {pmid}" if pmid else "", f"Title: {ti}" if ti else "", f"Journal: {ta} ({dp})" if ta else "", ab) if x)
                if body.strip():
                    rows.append(dict(source_document_id=doc, paragraph_id=f"P{idx_n:03}", text=body, in_references=False, raw=rec))
        elif ext in (".ris", ".bib"):
            items = list(ris_entries(text) if ext == ".ris" else bib_entries(text, issues))
            if ext == ".ris" and (
                not re.search(r"(?m)^ER\s*-", text) or any("TY" not in r for r in items)
            ):
                issues.append("malformed_ris")
            rows = list(records(items, doc))
            issues.append("unavailable_fulltext")
        elif (
            ext in (".csv", ".tsv", ".dat")
            or ext == ".txt"
            and text.lstrip().startswith(("#", "%"))
            and re.search(r"(?m)^[^#%\n]+\s+\d+\s+\d+", text)
        ):
            tables = [("data", table_rows(text))]
        else:
            if ext in (".html", ".htm"):
                h = HTML()
                h.feed(text)
                text = "\n\n".join("".join(h.buf).splitlines())
            elif ext == ".tex":
                text = tex_clean(text)
            rows = list(
                paragraph_chunks([(i, x.splitlines()) for i, x in enumerate(text.split("\f"), 1)])
            )
            tables = [
                ("markdown", table_rows(m[0]))
                for m in re.finditer(r"(?m)^\|.*\n\|[- :|]+\n(?:\|.*(?:\n|$))+", text)
            ]
    if not rows:
        for name, data in tables:
            if not data:
                continue
            for i, line in enumerate(data[1:], 2):
                r = dict(zip(data[0], line))
                rows.append(
                    dict(
                        text=dump(r),
                        source_document_id=r.get("source_document_id") or doc,
                        paragraph_id=r.get("paragraph_id"),
                        start=i,
                        table=name,
                    )
                )
    count = Counter()
    seen = set()
    reserved = {
        (r.get("source_document_id", doc), r.get("paragraph_id"))
        for r in rows
        if r.get("paragraph_id") not in (None, "")
    }
    for i, r in enumerate(rows, 1):
        d = r.setdefault("source_document_id", doc)
        require(isinstance(d, (str, int)) and str(d).strip(), "missing document ID")
        count[d] += 1
        if r.get("paragraph_id") in (None, ""):
            while (d, f"P{count[d]:03}") in reserved:
                count[d] += 1
            r["paragraph_id"] = f"P{count[d]:03}"
        pid = r["paragraph_id"]
        require((d, pid) not in seen, "duplicate paragraph")
        seen.add((d, pid))
        r.setdefault("page", 1)
        r.setdefault("start", i)
        r.setdefault("end", r["start"])
        r.setdefault("in_references", False)
        r.update(
            kind="paragraph", evidence_anchor=f"{d}:{pid}:p{r['page']}:l{r['start']}-{r['end']}"
        )
    return rows, tables, issues


def _discover_materials_dir(i, w, o, explicit_mdir):
    i_res = i.resolve()
    candidates = []
    if explicit_mdir:
        mp = Path(str(explicit_mdir))
        if mp.is_absolute():
            candidates.append(mp)
        else:
            candidates.extend([i / mp, i.parent / mp, i.parent.parent / mp])
    else:
        for base in (i.parent, i.parent.parent):
            for name in ("materials", "papers", "corpus", "literature"):
                candidates.append(base / name)
    for cand in candidates:
        try:
            if not cand.exists() or cand.is_symlink() or not cand.is_dir():
                continue
            cand_res = absolute(cand.resolve())
            if cand_res == i_res or cand_res.is_relative_to(i_res):
                return cand_res
            if any(cand_res.is_relative_to(x) or x.is_relative_to(cand_res) for x in (w, o)):
                continue
            if cand_res in (i_res.parent, i_res.parent.parent):
                continue
            if any(cand_res.is_relative_to(p) for p in [i_res.parent, i_res.parent.parent]) or explicit_mdir:
                if snapshot(cand_res):
                    return cand_res
        except Exception:
            continue
    return None


def main():
    a = parser("input", "output", "workorder", "materials-dir").parse_args()
    i, w, o = a.input or Path("/input"), a.work, a.output or Path("/app/output")
    separate(i, w, o)
    require(i.is_dir(), "input")

    def read(rel):
        return json.loads(decode(readable(safe_boundary(i, rel)).read_bytes())[0])

    faults = []
    advisory_notes = []
    order_path = (
        a.workorder.relative_to(i).as_posix() if a.workorder else "comparison-workorder.json"
    )
    controls = {}
    for k in ("case.json", order_path, "task.md"):
        kp = i / k
        if not kp.exists() and not (k == order_path and a.workorder):
            advisory_notes.append(f"{k}:absent")
            controls[k] = {} if k != "task.md" else ""
            continue
        try:
            controls[k] = read(k) if k != "task.md" else decode(readable(kp).read_bytes())[0]
        except Exception:
            faults.append(k)
            controls[k] = {} if k != "task.md" else ""
    case = as_dict(controls["case.json"])
    order = as_dict(controls[order_path])
    for s in re.findall(r"```json\s*(.*?)```", controls["task.md"], re.S | re.I):
        try:
            for k, v in as_dict(json.loads(s)).items():
                case.setdefault(k, v)
        except ValueError:
            pass
    if not order:
        rq_inf = case.get("research_question")
        if not rq_inf:
            for ln in controls["task.md"].splitlines():
                s = ln.strip().lstrip("# ").strip()
                if s and not s.startswith("|") and not s.startswith("```"):
                    rq_inf = s
                    break
        order = {
            "workorder_id": case.get("workorder_id") or case.get("case_id") or "AUTO-WO",
            "research_question": rq_inf or "Cross-paper evidence comparison on supplied corpus",
            "common_fields": ["task", "metric", "raw_value", "raw_unit", "material", "pollutant"],
            "budget_fields": list(as_list(case.get("budget_fields"))),
            "anti_pooling_locks": {"distinct_documents": True, "all_dimensions": True, "retain_gaps": True},
            "budget_tolerance": as_dict(case.get("budget_tolerance")) or {"relative": "0.20", "temp_abs_tol_K": "5", "pH_abs_tol": "1"},
            "workflow_items": as_list(case.get("workflow_items")) or [{"id": "W1", "question": "Which studies satisfy all six comparability dimensions?"}],
            "_inferred_workorder": True,
        }
        advisory_notes.append("workorder_inferred")
    cid = case.get("case_id") or order.get("case_id") or "unknown"
    early = dict(case_id=cid, status="partial", sources=[], uncertainty=["inventory in progress"])
    if not (o / "result.json").exists():
        write(o / "result.json", early)
    declared = {}
    for r in as_list(
        order.get("documents")
        or order.get("corpus")
        or order.get("source_documents")
        or order.get("corpus_documents")
    ):
        if isinstance(r, dict):
            path = (
                r.get("path")
                or r.get("file")
                or r.get("filename")
                or r.get("relative_path")
                or r.get("file_path")
                or r.get("source_path")
            )
            if path:
                declared[str(path).removeprefix("/input/")] = (
                    r.get("source_document_id") or r.get("doc_id") or Path(path).stem
                )
    files = snapshot(i)
    corpus_in_i = [rel for rel in files if rel not in controls and rel != "comparison-workorder.json"]
    explicit_mdir = getattr(a, "materials_dir", None) or case.get("materials_dir") or order.get("materials_dir")
    mat_root = _discover_materials_dir(i, w, o, explicit_mdir) if (explicit_mdir or not corpus_in_i) else None
    mat_files = {}
    scan_entries = [(i, rel, h, rel) for rel, h in sorted(files.items())]
    if mat_root is not None and not (mat_root == i.resolve() or mat_root.is_relative_to(i.resolve())):
        set_batch_roots(mat_root)
        mat_files = snapshot(mat_root)
        for rel, h in sorted(mat_files.items()):
            scan_entries.append((mat_root, rel, h, f"materials::{rel}"))
    docs = {}
    chunks = []
    tables = []
    seen = {}
    for root_dir, rel, h, store_rel in scan_entries:
        if root_dir == i and (rel in controls or rel == "comparison-workorder.json"):
            continue
        doc = declared.get(rel, declared.get(store_rel, declared.get(Path(rel).name, Path(rel).stem)))
        try:
            require(h, "file_unreadable")
            rows, ts, issues = parse(safe_boundary(root_dir, rel), doc, a.stdlib_only)
        except Exception as e:
            rows, ts, issues = [], [], ["file_unreadable" if not h else "corrupt", type(e).__name__]
        if rows and not any(r.get("in_references") for r in rows):
            body = [line.strip() for r in rows for line in r["text"].splitlines()]
            if any(re.match(r"(?i)^#*\s*(abstract|摘要)\b", t) for t in body) and not any(
                BODY_HEADING.fullmatch(t) and not ABSTRACT_LABEL.match(t) for t in body
            ):
                issues.append("review_abstract_only")
        if h and h in seen:
            issues.append("duplicate_of:" + seen[h])
        if h:
            seen[h] = store_rel
        ids = list(dict.fromkeys(r["source_document_id"] for r in rows)) or [doc]
        for d in ids:
            ok = any(
                r["source_document_id"] == d and not r["in_references"] and r["text"].strip()
                for r in rows
            )
            status = (
                "unreadable"
                if not ok or any(FAULTS.search(x) or x.startswith("duplicate_of:") for x in issues)
                else "partial_glyph"
                if "partial_glyph_loss" in issues
                else "readable"
            )
            if str(d) in docs:
                faults.append("duplicate ID " + str(d))
            docs[str(d)] = dict(
                source_document_id=d, relative_path=store_rel, status=status, issues=issues, sha256=h
            )
        for name, data in ts:
            tables.append(
                dict(
                    table_id=f"T{len(tables) + 1:02}", source_document_id=doc, name=name, rows=data
                )
            )
        chunks.extend(rows + list(same_page_chunks(rows)) + list(cross_page_chunks(rows)))
    for path, d in declared.items():
        if str(d) not in docs:
            docs[str(d)] = dict(
                source_document_id=d,
                status="unreadable",
                issues=["unavailable_fulltext"],
                relative_path=path,
            )
    inv = dict(
        input=str(i),
        output=str(o),
        work=str(w),
        case_id=cid,
        case=case,
        workorder=order,
        task=controls["task.md"],
        files=files,
        materials_dir=str(mat_root) if (mat_root is not None and mat_files) else None,
        materials_files=mat_files,
        advisory_notes=advisory_notes,
        documents=list(docs.values()),
        faults=faults,
        chunks_sha256=digest(chunks),
        tables_sha256=digest(tables),
    )
    write(w / "corpus_inventory.json", inv)
    write_lines(chunks_path(w, write_mode=True), chunks)
    write(w / "tables_index.json", tables)
    summary = (
        dump(dict(case_id=cid, workorder=list(order), faults=faults))
        + "\n"
        + "\n".join(dump(d) for d in docs.values())
    )
    while estimate_tokens(summary) > 1850:
        summary = summary[: max(1, int(len(summary) * 0.75))]
    write(w / "corpus_digest.md", summary + "\nSee inspect_comparison_corpus.py --list\n")
    if not (w / "candidate.json").exists():
        result = dict(
            early,
            sources=inv["documents"],
            uncertainty=faults + ["awaiting verified arm matrix"],
        )
        context = {**order, **case}
        schema, _ = contract(context)
        if context.get("output_contract") and all(
            d["status"] == "unreadable" for d in inv["documents"]
        ):
            from comparability_and_synthesis_engine import compute

            message = "No readable documents. No comparison was performed."
            core = compute(dict(arms=[], documents=inv["documents"], numeric_claims=[]))
            result.update(
                core,
                workorder_id=order.get("workorder_id") or order.get("id") or "unknown",
                summary=message if string_summary(schema) else core["conservation_summary"],
                core_sha256=digest(core),
                claims=[],
                workflow_responses=[],
                change_records=["corpus inventory"],
                uncertainty=faults + [message],
            )
            result = prune_closed(with_status(result, schema, False), schema)
        elif context.get("output_contract"):
            result = early_partial_result(
                cid,
                schema,
                inv["documents"],
                faults + ["awaiting verified arm matrix"],
            )
            if "workorder_id" in result:
                result["workorder_id"] = order.get("workorder_id") or order.get("id") or cid
        write(o / "result.json", result)
    trace(w, "corpus_inventory", files, inv)
    print("documents", len(docs), "chunks", len(chunks), "control faults", len(faults))


if __name__ == "__main__":
    run(main)
