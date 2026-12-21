"""Offline package, format and replay checks."""

from comparison_reconciler import *
import py_compile

sys.path.insert(0, str(ROOT / "examples"))
from run_minimal_demo import demo

URL = "https://github.com/starbilibili/bohr-skill-literature-comparison"


def github(root, strict=False):
    p = root / "GITHUB_URL.txt"
    require(
        (not strict and not p.exists()) or (p.is_file() and p.read_text() == URL + "\n"), "github"
    )
    return True


def package(ROOT, strict=False):
    github(ROOT, strict)
    for hf in ("__init__.py", "bootstrap_skeleton.py", "bounded_io.py", "common_schema.py", "error_accumulator.py", "skill_runner.py"):
        require((ROOT / "scripts" / "harness_core" / hf).is_file(), "missing harness_core " + hf)
    require((ROOT / "scripts" / "skill_runner.py").is_file(), "missing skill_runner.py")
    files = []
    for p in [ROOT, *ROOT.rglob("*")]:
        require(
            not p.is_symlink() and p.name not in (".git", ".DS_Store", "__pycache__"),
            "forbidden " + p.name,
        )
        require(
            stat.S_IMODE(p.stat().st_mode) == (0o755 if p.is_dir() else 0o644), "mode " + p.name
        )
        if p.is_dir():
            continue
        require(
            p.suffix not in (".tsv", ".ris", ".xml", ".jsonl", ".log")
            and (
                p.name == "LICENSE"
                or p.suffix in (".md", ".txt", ".py", ".yaml", ".yml", ".csv", ".bib", ".tex", ".json")
            ),
            "extension " + p.name,
        )
        b = p.read_bytes()
        s = b.decode("utf8")
        require(0 < len(b) <= 500000 and b"\0" not in b, "size or binary")
        require(
            not re.search(
                r"/(?:Users|home|personal|private/local)/|[A-Za-z]:\\\\|code[x][^\s]*\.jsonl|(?:sk-|ghp_)[\w-]{20,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:api[_-]?key|token|password)\s*[:=]\s*[" + chr(39) + r"\"][\w-]{10,}",
                s,
                re.I,
            ),
            "privacy " + p.name,
        )
        files.append(len(b))
    require(
        len(files) == 42 + int((ROOT / "GITHUB_URL.txt").is_file()) and len(files) <= 50 and sum(files) <= 2000000,
        ("file count", len(files)),
    )
    sk = (ROOT / "SKILL.md").read_text()
    sub = (ROOT / "SUBMISSION.md").read_text()
    require(
        sk.startswith("---\nname: cross-paper-evidence-comparison\ndescription: ")
        and len(sk.encode("utf-8")) <= 6800
        and 60 <= len(sk.splitlines()) <= 200
        and estimate_tokens(sk) < 3000
        and "skill_runner.py" in sk
        and "set -euo pipefail" not in sk
        and "16384" not in sk
        and "16,384" not in sk,
        ("skill", len(sk.encode("utf-8")), len(sk.splitlines()), estimate_tokens(sk)),
    )
    require(
        50 <= len(sub.splitlines()) <= 70
        and re.findall(r"^## (.+)", sub, re.M) == ["好任务", "好作品", "好效果"]
        and "本地合成验证，不代表官方测试集得分" in sub,
        "submission",
    )
    return dict(
        files=len(files),
        total_bytes=sum(files),
        largest=max(files),
        skill_bytes=len(sk.encode("utf-8")),
        skill_lines=len(sk.splitlines()),
        skill_estimate=round(estimate_tokens(sk)),
    )


def make_pdf(
    filters="",
    rev=0,
    bits=40,
    inline=False,
    scan=False,
    content="Evidence from readable archived literature",
):
    raw = b"BT /F1 12 Tf 40 400 Td (" + content.encode() + b") Tj ET"
    if "Flate" in filters:
        raw = zlib.compress(raw)
    if "ASCII85" in filters:
        raw = base64.a85encode(raw, adobe=True)[2:]
    extra = b""
    if rev:
        owner = b"Z" * 32
        fid = b"ABCD"
        n = bits // 8
        key = md5(PAD + owner + (-4).to_bytes(4, "little", signed=True) + fid)[:n]
        check = rc4(key, PAD)
        if rev == 3:
            for _ in range(50):
                key = md5(key)[:n]
            check = md5(PAD + fid)
            for i in range(20):
                check = rc4(bytes(x ^ i for x in key), check)
            check += bytes(16)
        raw = decrypt_stream(key, 4, 0, raw, len(raw))
        enc = f"<< /Filter /Standard /R {rev} /V {rev - 1} /O <{owner.hex()}> /P -4 /U <{check.hex()}> >>"
        extra = (
            ("" if inline else "5 0 obj " + enc + " endobj\n")
            + "trailer << /Encrypt "
            + (enc if inline else "5 0 R")
            + f" /ID [<{fid.hex()}> <{fid.hex()}>] >>"
        ).encode()
    return (
        b"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >> endobj
4 0 obj << """
        + (b"/Subtype /Image " if scan else b"")
        + (("/Filter " + filters + " ") if filters else "").encode()
        + b"/Length 12 0 R >>\nstream\n"
        + raw
        + b"\nendstream\nendobj\n12 0 obj "
        + str(len(raw)).encode()
        + b" endobj\n"
        + extra
        + b"\n%%EOF"
    )


def probes(tmp, stdlib=True):
    checks = []

    def test(name, ok):
        require(ok, name)
        checks.append(name)

    p = tmp / "probe.xlsx"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(
            "xl/styles.xml",
            '<styleSheet><numFmts><numFmt numFmtId="170" formatCode="[Red]0.00"/></numFmts><cellXfs><xf numFmtId="170"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><row><c><v>42</v></c><c s="1" t="str"><v>43</v></c><c s="1" t="e"><v>44</v></c><c t="s"><v/></c><c s="1"><v>45000</v></c></row></worksheet>',
        )
    test("xlsx", list(xlsx(p))[0][1][0] == ["42", "43", "44", "", "2023-03-15"])
    db = tmp / "probe.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE data(id INTEGER PRIMARY KEY AUTOINCREMENT, ion TEXT)")
    con.execute("INSERT INTO data(ion) VALUES ('Na')")
    con.commit()
    con.close()
    h = sha(db)
    test("sqlite", list(sqltables(db)) == [("data", [["id", "ion"], ["1", "Na"]])] and h == sha(db))
    test("sodium", "Na" not in MISSING and "NA" in MISSING)
    p = tmp / "probe.pdf"
    for rev, bits in ((2, 40), (3, 40), (3, 128)):
        for inline in (True, False):
            write(p, make_pdf(rev=rev, bits=bits, inline=inline))
            x = extract_pdf(p, stdlib)
            test(
                f"encrypted {rev}/{bits}/{inline}",
                x["encrypted"] and "readable" in txt(x["pages"]),
            )
    for filters in ("/ASCII85Decode", "[/ASCII85Decode /FlateDecode]"):
        write(p, make_pdf(filters))
        test(filters, "readable" in txt(extract_pdf(p, stdlib)["pages"]))
    write(p, make_pdf(content="Literal in text trailer << /Encrypt 9 0 R >>"))
    test("trailer", not extract_pdf(p, stdlib)["encrypted"])
    write(p, make_pdf(content="Visible evidence with enough readable symbols (cid:12)"))
    test("glyph", "partial_glyph_loss" in extract_pdf(p, stdlib)["issues"])
    write(p, make_pdf(scan=True))
    test("scan", extract_pdf(p, stdlib)["status"] == "unextractable_scan_layer")

    from unittest.mock import patch

    write(
        p,
        make_pdf().replace(
            b"/Contents", b"/Resources << /Font << /F1 << /Subtype /Type0 >> >> >> /Contents"
        ),
    )
    with patch(
        "common.subprocess.run",
        return_value=subprocess.CompletedProcess(
            [], 0, b"Recoverable literature text from external reader"
        ),
    ) as reader:
        pdf = extract_pdf(p, False)
        test(
            "missing cmap recovery",
            reader.called
            and "Recoverable" in txt(pdf["pages"])
            and "missing_cmap" in pdf["issues"],
        )
        test("stdlib rejects unmapped", not extract_pdf(p, True)["pages"])
    test(
        "bib",
        list(bib_entries('@string{name="Lee"}\n@article{X, author=name, date-added={2020}}', []))[
            0
        ]["date-added"]
        == "2020",
    )

    from corpus_and_workorder_inventory import parse, table_rows

    test("bad ris", not list(ris_entries("invalid")))
    test(
        "faults",
        not FAULTS.search("ok complete not_retracted readable")
        and FAULTS.search("unavailable_fulltext"),
    )
    test("comments", table_rows("# test; mg/L, abc\n%unit\nx y\n1 2") == [["x", "y"], ["1", "2"]])
    p = tmp / "probe.json"
    write(p, [dict(text="", value=123)])
    test("array", parse(p, "d", True)[0][0]["raw"]["value"] == 123)
    test("wrapped", quote_in_text("thermodynamic", "thermo-\ndynamic"))
    for enc in ("utf-8-sig", "utf-16", "gb18030", "cp1252"):
        word = "Résumé" if enc == "cp1252" else "样本"
        test(enc, decode(word.encode(enc))[0] == word)
    for abbr in TAX["clause_split_abbreviations"]:
        test(
            abbr,
            not overclaim_scan("We cannot, as shown in " + abbr + ". 1, claim global superiority."),
        )
    test(
        "contrast",
        overclaim_scan("not pooled, yet proves ZnO is universally inferior across all dyes"),
    )
    test(
        "numeric",
        verify_comparison_numbers(
            "1. Fig. 1 vs. Eq. 2, p = 0.001 [C13] 2025-11-10", {"p_adj_holm": 0.001}
        ),
    )
    for v, u, t, n in [
        (1, "h", "min", "60"),
        ("0.920", "fraction", "%", "92"),
        ("2.40", "h^-1", "min^-1", "0.04"),
        (500, "mg/L", "g/L", "0.5"),
        (0, "degC", "K", "273.15"),
    ]:
        test(u, convert(v, u, t)["normalized_value"] == n)
    test("delta", convert(1, "degC", "K", True)["normalized_value"] == "1")
    test("mw", convert(1, "mg/L", "mmol/L")["unit_conversion_status"] == "unconvertible_missing_mw")
    return checks


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--strict-github", action="store_true")
    p.add_argument("--stdlib-only", action="store_true")
    a = p.parse_args()
    info = package(ROOT, a.strict_github)
    with tempfile.TemporaryDirectory(prefix="comparison self check ") as tmp:
        tmp = Path(tmp).resolve()
        for i, path in enumerate(ROOT.rglob("*.py")):
            py_compile.compile(str(path), cfile=str(tmp / f"{i}.pyc"), doraise=True)
        copy = tmp / "copy"
        shutil.copytree(ROOT, copy)
        url = copy / "GITHUB_URL.txt"
        url.unlink(missing_ok=True)
        package(copy)
        write(url, "invalid")
        try:
            github(copy)
        except ValueError:
            pass
        else:
            raise ValueError("invalid github accepted")
        write(url, URL + "\n")
        package(copy, True)
        checks = probes(tmp)
        hashes = []
        for k in ([True] if a.stdlib_only else [False, True]):
            res_d, w_d, o_d = demo(tmp / str(k), k)
            require(not list(w_d.rglob("*.jsonl")) and not list(o_d.rglob("*.jsonl")), "runtime jsonl forbidden")
            hashes.append(res_d["core_sha256"])
        require(len(set(hashes)) == 1, "mode drift")
        print(
            dump(
                dict(
                    info,
                    probes=len(checks),
                    github_states=3,
                    gates=8,
                    core_sha256=hashes[0],
                    runs=len(hashes),
                )
            )
        )


if __name__ == "__main__":
    run(main)
