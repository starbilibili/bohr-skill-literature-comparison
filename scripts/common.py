"""Shared file boundaries, evidence matching and portable readers."""

import sqlite3, html
from decimal import Decimal, getcontext
import argparse, base64, csv, datetime, hashlib, io, json, math, os, re, shlex
import shutil, stat, subprocess, sys, tempfile, unicodedata, zipfile, zlib
import xml.etree.ElementTree as ET
from collections import defaultdict, Counter
from pathlib import Path
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]

INSPECT_MAX_CHARS = 2800
RESULT_MAX_BYTES = 72000


def as_dict(v):
    return v if isinstance(v, dict) else {}


def as_list(v):
    return v if isinstance(v, list) else []


def as_str(v):
    return v if isinstance(v, str) else ""


def dump(v):
    return json.dumps(v, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(v):
    return hashlib.sha256(v if isinstance(v, bytes) else dump(v).encode()).hexdigest()


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


from harness_core.error_accumulator import AccumulatedValidationError, ErrorAccumulator
from harness_core.bounded_io import (
    BRIEF_MAX_CHARS,
    BRIEF_MAX_TOKENS,
    HARD_MAX_CHARS,
    compile_final_reply_brief,
    md_bullets,
    md_table,
    paginate_items,
    read_records,
    set_batch_roots,
    truncate_text_bounded,
    write_json,
    write_json_records,
)
from harness_core import common_schema as _cs
from harness_core.bootstrap_skeleton import (
    bootstrap_outputs,
    emit_skeletons,
    has_placeholder_guard,
    scaffold_draft,
)


# Each CLI process handles one batch. Keep the resolved roots for subsequent
# reads and writes, including paths reconstructed from the inventory.
_batch_roots = set()


def absolute(p):
    raw = Path(p).absolute()
    require(not raw.is_symlink(), "symlink boundary " + str(raw))
    require(".." not in raw.parts, "unsafe parent")
    if _batch_roots:
        for parent in raw.parents:
            if parent in _batch_roots:
                require(not parent.is_symlink(), "symlink boundary " + str(parent))
                break
            if parent.is_symlink():
                # Resolve only the prefix preceding this link. An ancestor
                # outside the batch (e.g. the system temp alias) is allowed.
                base = parent.parent.resolve()
                require(
                    not any(base.is_relative_to(root) for root in _batch_roots),
                    "symlink boundary " + str(parent),
                )
    return raw.resolve()


def safe(rel):
    require(
        isinstance(rel, str)
        and rel
        and not re.search(r"(^/|\\|^[A-Za-z]:|[\x00])", rel)
        and all(t not in (".", "..", "") for t in rel.split("/")),
        "unsafe path " + str(rel),
    )
    return rel


def readable(p):
    p = absolute(p)
    m = p.stat().st_mode
    require(stat.S_ISREG(m) and m & 0o444, "file_unreadable " + str(p))
    return p


def sha(p):
    h = hashlib.sha256()
    with readable(p).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load(p):
    return json.loads(readable(p).read_text("utf-8-sig"))


def trace_path(w, write_mode=False):
    jp = Path(w) / "tool_trace.json"
    lp = Path(w) / "tool_trace.jsonl"
    if write_mode or jp.is_file() or not lp.is_file():
        return jp
    return lp


def chunks_path(w, write_mode=False):
    jp = Path(w) / "paragraph_chunks.json"
    lp = Path(w) / "paragraph_chunks.jsonl"
    if write_mode or jp.is_file() or not lp.is_file():
        return jp
    return lp


def lines(p):
    path = Path(p)
    if not path.exists():
        if path.suffix == ".json" and path.with_suffix(".jsonl").exists():
            path = path.with_suffix(".jsonl")
        elif path.suffix == ".jsonl" and path.with_suffix(".json").exists():
            path = path.with_suffix(".json")
    raw = readable(path).read_text("utf-8-sig").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict) and isinstance(parsed.get("records"), list):
            return parsed["records"]
        return [parsed]
    except ValueError:
        return [json.loads(l) for l in raw.splitlines() if l.strip()]


def read_trace(w):
    tp = trace_path(w, write_mode=False)
    return lines(tp) if tp.exists() else []


def chmod(p, m):
    try:
        os.chmod(p, m)
    except OSError:
        pass


def mkdir(p):
    p = absolute(p)
    if not p.exists():
        mkdir(p.parent)
        p.mkdir(exist_ok=True)
        chmod(p, 0o755)
    return p


@contextmanager
def atomic(p):
    p = absolute(p)
    require(not p.is_relative_to("/input"), "read-only input")
    mkdir(p.parent)
    fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    os.close(fd)
    try:
        os.chmod(tmp, 0o600)
        yield Path(tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write(p, v):
    with atomic(p) as t:
        if isinstance(v, bytes):
            t.write_bytes(v)
        else:
            t.write_text(v if isinstance(v, str) else dump(v) + "\n", "utf8")


def write_lines(p, rows):
    data = list(rows)
    if Path(p).suffix == ".json":
        write(p, data)
    else:
        write(p, "".join(dump(x) + "\n" for x in data))


def replay_command(w, roots=None):
    argv, inv = sys.argv, roots or load(w / "corpus_inventory.json")
    roots = [
        (ROOT, "S"),
        (Path(inv["input"]), "I"),
        (w, "W"),
        (Path(inv["output"]), "O"),
    ]
    roots.sort(key=lambda pair: len(str(pair[0])), reverse=True)

    def portable(arg):
        option, sep, value = arg.partition("=") if arg.startswith("--") else ("", "", arg)
        if (
            value
            and not value.startswith(("-", "{"))
            and ("/" in value or (len(value) < 230 and Path(value).exists()))
        ):
            path = Path(value).resolve()
            prefix = shlex.quote(option + sep) if sep else ""
            for base, variable in roots:
                if path.is_relative_to(base):
                    tail = path.relative_to(base).as_posix()
                    suffix = "" if tail == "." else "/" + shlex.quote(tail)
                    return prefix + '"$' + variable + '"' + suffix
            if Path(value).is_absolute():
                return prefix + '"$W"/' + shlex.quote(path.name)
        for root, name in roots:
            if str(root) in arg:
                return shlex.quote("[redacted]")
        return shlex.quote(arg)

    return (
        'python3 -B "$S"/scripts/'
        + shlex.quote(Path(argv[0]).name)
        + " "
        + " ".join(portable(arg) for arg in argv[1:])
    )


def inventory_hash(inv):
    # Different sandbox locations must give the same provenance fingerprint.
    return digest({k: v for k, v in inv.items() if k not in ("input", "work", "output")})


def trace(w, tool, inputs, outputs, **extra):
    rp = trace_path(w, write_mode=False)
    wp = trace_path(w, write_mode=True)
    inv = load(w / "corpus_inventory.json")
    history = lines(rp) if rp.exists() else []
    row = dict(
        tool=tool,
        sequence=len(history) + 1,
        input_sha256=digest(inputs),
        output_sha256=inventory_hash(outputs) if tool == "corpus_inventory" else digest(outputs),
        replay_cmd=replay_command(w, inv),
        **extra,
    )
    write_lines(wp, history + [row])


class BatchParser(argparse.ArgumentParser):
    def parse_args(self, *args, **kwargs):
        opts = super().parse_args(*args, **kwargs)
        _batch_roots.clear()
        for name in ("work", "input", "output"):
            path = getattr(opts, name, None)
            if path:
                _batch_roots.add(absolute(path))
        set_batch_roots(*_batch_roots)
        # Resolve the roots together, independent of argument order. During
        # replay keep auxiliary paths intact until inventory() registers the
        # input and output roots and readable() can check every component.
        for name, value in vars(opts).items():
            if isinstance(value, Path):
                if hasattr(opts, "input") or name in ("work", "output"):
                    setattr(opts, name, absolute(value))
                else:
                    absolute(value)
                    setattr(opts, name, value.absolute())
        return opts


def parser(*names):
    a = BatchParser()
    a.add_argument("--work", type=Path, required=True)
    a.add_argument("--stdlib-only", action="store_true")
    for n in names:
        a.add_argument("--" + n, type=Path)
    return a


def run(main):
    try:
        main()
    except AccumulatedValidationError as ave:
        if "--work" in sys.argv:
            w = absolute(sys.argv[sys.argv.index("--work") + 1])
            if (w / "corpus_inventory.json").is_file():
                write(
                    w / "blocking_issues.json",
                    dict(
                        blocking_issues=ave.accumulator.blocking_issues(),
                        error_details=ave.accumulator.errors,
                        fix_hints=ave.accumulator.fix_hints(),
                        stage=Path(sys.argv[0]).stem,
                    ),
                )
        print("BLOCKED", ave.accumulator.to_bounded_text(HARD_MAX_CHARS), file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        if "--work" in sys.argv:
            w = absolute(sys.argv[sys.argv.index("--work") + 1])
            if (w / "corpus_inventory.json").is_file():
                write(
                    w / "blocking_issues.json",
                    dict(blocking_issues=[str(e)[:400]], stage=Path(sys.argv[0]).stem),
                )
        print("BLOCKED", str(e)[:390], file=sys.stderr)
        sys.exit(2)


def separate(*paths):
    for a in paths:
        for b in paths:
            if a is not b:
                require(not a.is_relative_to(b), "overlapping roots")
    require(len(set(paths)) == len(paths), "duplicate root")


STUDY_SECTION = (
    r"Introduction|Background|Methods?|Materials?\s+and\s+Methods|Patients?\s+and\s+Methods|"
    r"Methods\s+and\s+Materials|Evaluation|Study\s+Design|Methodology|Experimental(?:\s+\w+)?|"
    r"Results(?:\s+and\s+Discussion)?|Discussion|引言|背景|材料与方法|研究方法|方法|结果|讨论"
)
BODY_HEADING = re.compile(
    r"[#\s\d.IVX-]*(?:Appendix|Supplementary|Supporting Information|Extended Data|Tables|Figures|"
    rf"{STUDY_SECTION}|Conclusions?|附录|补充材料)"
    r"(?:\s*(?:[A-Z]\d*|\d+|Materials?|Information|Methods|Tables|Figures))?"
    r"(?:\s*[:：–—-].*)?",
    re.I,
)


def leaves_references(title, line):
    if len(title) > 80 or re.search(
        r"[.。]$|https?://|doi|\b(?:19|20)\d{2}\b|10\.\d+/", title, re.I
    ):
        return False
    parts = re.split(r"[:：–—-]", title.lstrip("- "), maxsplit=1)
    if len(parts) == 1 or not parts[1].strip():
        return True
    head, subtitle = parts
    if re.search(
        r"\b(?:press|publisher\w*|springer|elsevier|wiley|proceedings|journal|vol|pp?|pages?|eds?|"
        r"et al|review)\b|^\s*in\b|\d+\s*[-–—]\s*\d+|出版社|综述|第.+页",
        subtitle,
        re.I,
    ):
        return False
    return bool(
        re.match(r"^(?:#|\d|[IVX]+\.|\\(?:sub)*section)", line)
        or re.search(
            r"\b(?:Appendix|Supplementary|Supporting Information|Extended Data)\b|附录|补充材料",
            head,
            re.I,
        )
    )


def normalize(s, join=False):
    s = (
        unicodedata.normalize("NFKC", s)
        .translate(str.maketrans("–—−‐‑“”’‘", '-----""' + "''"))
        .replace("\xad", "")
    )
    s = re.sub(r"(?<=\w)-[ \t]*\r?\n\s*(?=\w)", "\ue000", s)
    return " ".join(s.replace("\ue000", "" if join else "-").split()).casefold()


def quote_in_text(quote, text):
    if not as_str(quote) or not isinstance(text, str) or not re.sub(r"[.\s…]", "", quote):
        return False
    if "\f" in text:
        if text.count("\f") != 1 or re.search(
            r"(?:^|[\n\f])\s*#*\s*(references|bibliography|参考文献)\s*(?:\n|$)",
            text,
            re.I,
        ):
            return False
        left, right = text.split("\f", 1)
        if quote_in_text(quote, left) or quote_in_text(quote, right):
            return False
        text = left.rstrip() + "\n" + right.lstrip()
    for join in (True, False):
        bits = [b.strip() for b in re.split(r"\.{3,}|…", normalize(quote, join)) if b.strip()]
        pos = 0
        body = normalize(text, join)
        for b in bits:
            pattern = (
                (r"(?<!\d)(?<!\d\.)" if b[0].isdigit() else "")
                + re.escape(b)
                + (r"(?!\d|\.\d)" if b[-1].isdigit() else "")
            )
            found = re.compile(pattern).search(body, pos)
            if not found:
                break
            pos = found.end()
        else:
            if bits:
                return True
    return False


def compact(anchors, max_n=12):
    if isinstance(anchors, str):
        matches = list(re.finditer(r"\[[^\]\n]*:(?:l\d+-l\d+|col\d+(?:-\d+)?)\]", anchors))
        if len(matches) <= max_n:
            return anchors.rstrip(" ,|")
        return anchors[: matches[max_n - 1].end()].rstrip(" ,|") + f" …(+{len(matches) - max_n})"
    a = [str(x).strip(" ,|[]–-") for x in anchors]
    return ", ".join(a[:max_n]) + (f" …(+{len(a) - max_n})" if len(a) > max_n else "")


compact_anchors = compact


def decode(b):
    for e in (
        ["utf-8-sig"]
        + (["utf-16"] if b.startswith((b"\xff\xfe", b"\xfe\xff")) else [])
        + ["gb18030", "cp1252"]
    ):
        try:
            return b.decode(e), e
        except UnicodeError:
            pass
    return b.decode("cp1252", "replace"), "cp1252-lossy"


# Empty user password only, PDF Standard Security revisions 2 and 3.
def rc4(key, b):
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    i = j = 0
    out = bytearray()
    for x in b:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(x ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


PAD = bytes.fromhex("28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a")


def md5(b):
    return hashlib.md5(b).digest()


def empty_key(enc, fid):
    rev = enc["/R"]
    if rev == 3 and "/Length" not in enc:
        for bits in (40, 128):
            try:
                return empty_key({**enc, "/Length": bits}, fid)
            except ValueError:
                continue
        raise ValueError("locked")
    require(rev in (2, 3) and enc["/Filter"] == "/Standard", "unsupported encryption")
    n = 5 if rev == 2 else int(enc.get("/Length", 40)) // 8
    key = md5(PAD + enc["/O"] + enc["/P"].to_bytes(4, "little", signed=True) + fid)[:n]
    if rev == 2:
        check = rc4(key, PAD)
    else:
        for _ in range(50):
            key = md5(key)[:n]
        check = md5(PAD + fid)
        for i in range(20):
            check = rc4(bytes(x ^ i for x in key), check)
    require(enc["/U"].startswith(check), "locked")
    return key


def decrypt_stream(key, num, gen, raw, size):
    seed = key + num.to_bytes(3, "little") + gen.to_bytes(2, "little")
    return rc4(md5(seed)[: min(16, len(key) + 5)], raw[:size])


def pdfstr(b):
    if not isinstance(b, bytes):
        return str(b or "")
    if b.startswith((b"\xfe\xff", b"\xff\xfe")):
        return b.decode("utf-16", "replace")
    try:
        return b.decode()
    except UnicodeError:
        return b.decode("cp1252", "replace")


LEX = re.compile(rb"%[^\r\n]*|<<|>>|<[a-fA-F0-9\s]*>|\[|\]|\(|/?[^\s<>\[\]()%/]+")
REF = re.compile(rb"(\d+)\s+\d+\s+R\b")


def pdf_tokens(data):
    i = 0
    while True:
        m = LEX.search(data, i)
        if not m:
            return
        t, i = m[0], m.end()
        if t.startswith(b"%"):
            continue
        if t == b"(":
            depth, buf = 1, bytearray()
            while i < len(data) and depth:
                c = data[i : i + 1]
                i += 1
                if c == b"\\":
                    octal = re.match(rb"[0-7]{1,3}", data[i : i + 3])
                    if octal:
                        buf.append(int(octal[0], 8) % 256)
                        i += len(octal[0])
                        continue
                    c = data[i : i + 1]
                    i += 1
                    if c in (b"\r", b"\n"):
                        i += int(c == b"\r" and data[i : i + 1] == b"\n")
                        continue
                    c = {
                        b"n": b"\n",
                        b"r": b"\r",
                        b"t": b"\t",
                        b"b": b"\b",
                        b"f": b"\f",
                    }.get(c, c)
                else:
                    depth += (c == b"(") - (c == b")")
                if depth:
                    buf.extend(c)
            yield bytes(buf)
        elif t.startswith(b"<") and t != b"<<":
            h = b"".join(t[1:-1].split())
            yield bytes.fromhex((h + b"0" * (len(h) % 2)).decode())
        elif re.fullmatch(rb"[+-]?(?:\d+\.?\d*|\.\d+)", t):
            ref = REF.match(data, m.start())
            if ref:
                yield (int(t),)
                i = ref.end()
            else:
                yield float(t) if b"." in t else int(t)
        else:
            yield t.decode("latin1")


def values(stream):
    for t in stream:
        if t in ("]", ">>"):
            return
        if t in ("[", "<<"):
            a = list(values(stream))
            yield a if t == "[" else dict(zip(a[::2], a[1::2]))
        else:
            yield t


def pdf_lines(stream, maps):
    x = y = ox = oy = leading = 0
    sx = sy = 1
    size, font, stack, spans = 12, "", [], []
    ctm = (1, 0, 0, 1, 0, 0)
    saved = []

    def point(x, y):
        a, b, c, d, e, f = ctm
        return a * x + c * y + e, b * x + d * y + f

    for op in values(pdf_tokens(stream)):
        if not isinstance(op, str) or op.startswith("/"):
            stack.append(op)
            continue
        args, stack = stack, []
        if op == "q":
            saved.append(ctm)
        elif op == "Q" and saved:
            ctm = saved.pop()
        elif op == "cm" and len(args) >= 6:
            a, b, c, d, e, f = args[-6:]
            A, B, C, D, _, _ = ctm
            ctm = (
                a * A + b * C,
                a * B + b * D,
                c * A + d * C,
                c * B + d * D,
                *point(e, f),
            )
        elif op == "BT":
            x = y = ox = oy = 0
            sx = sy = 1
        elif op == "Tf":
            font, size = args[-2:]
        elif op == "Tm":
            sx, sy = args[-6], args[-3]
            x, y = ox, oy = args[-2:]
        elif op in ("Td", "TD"):
            if op == "TD":
                leading = -args[-1]
            x = ox = ox + sx * args[-2]
            y = oy = oy + sy * args[-1]
        elif op == "TL":
            leading = args[-1]
        elif op in ("T*", "'", '"', "Tj", "TJ"):
            if op in ("T*", "'", '"'):
                x = ox
                y = oy = oy - sy * leading
            if op == "T*":
                continue
            cmap = maps.get(font, {})

            def decode(raw):
                if not cmap:
                    return pdfstr(raw)
                n = len(next(iter(cmap)))
                return "".join(cmap.get(raw[i : i + n], "�") for i in range(0, len(raw), n))

            s = "".join(
                decode(v) if isinstance(v, bytes) else (" " if v < -120 else "")
                for v in (args[-1] if op == "TJ" else [args[-1]])
            )
            width = sx * size * sum(1 if ord(c) > 255 else 0.5 for c in s)
            X, Y = point(x, y)
            if s.strip():
                spans.append((X, Y, s, abs(point(x + width, y)[0] - X), abs(sy * size * ctm[3])))
            x += width
    return spans


def ordered(spans, width):
    rows = sorted(spans, key=lambda s: (-round(s[1], 1), s[0]))
    # Fax OCR often emits one positioned word per Tj. Its nominal font
    # widths can extend past the gutter even when the words do not.
    if (
        len(rows) > 100
        and sum(len(s[2].split()) == 1 for s in rows) > 0.9 * len(rows)
        and sum(0.5 * width <= s[0] <= 0.52 * width for s in rows) > 12
        and sum(s[0] < 0.25 * width for s in rows) > 12
    ):
        lines = []
        for right_column in (False, True):
            line = []
            for span in sorted(rows, key=lambda x: -x[1]):
                if (span[0] >= width * 0.50) != right_column:
                    continue
                if line and line[0][1] - span[1] > 2:
                    lines.append(line)
                    line = []
                line.append(span)
            if line:
                lines.append(line)
        return [
            (
                line[0][0],
                line[0][1],
                " ".join(s[2].strip() for s in sorted(line, key=lambda x: x[0])),
                0,
                line[0][4],
            )
            for line in lines
        ], True
    left = [s for s in rows if s[0] < width * 0.45 and s[0] + s[3] <= width * 0.54]
    right = [s for s in rows if s[0] >= width * 0.48]
    if min(len(left), len(right)) >= 2 and max(
        min(s[1] for s in col) for col in (left, right)
    ) <= min(max(s[1] for s in col) for col in (left, right)):
        top = max(s[1] for s in right)
        return (
            [s for s in rows if s[1] > top]
            + [s for s in left if s[1] <= top]
            + [s for s in right]
            + [s for s in rows if s not in left + right and s[1] <= top]
        ), True
    return rows, False


def cmap_for(data):
    out = {}
    for kind, block in re.findall(rb"beginbf(char|range)(.*?)endbf\1", data, re.S):
        entries = values(pdf_tokens(block))
        for first in entries:
            last = first if kind == b"char" else next(entries)
            dest = next(entries)
            start = int.from_bytes(first, "big")
            count = min(65536, int.from_bytes(last, "big") - start + 1)
            for j in range(count):
                key = (start + j).to_bytes(len(first), "big")
                if isinstance(dest, list):
                    value = dest[j]
                else:
                    value = (int.from_bytes(dest, "big") + j).to_bytes(len(dest), "big")
                out[key] = value.decode("utf-16-be", "replace")
    return out


TEXT_MARKS = ("highlight", "underline", "strikeout", "squiggly")


def pdf_boxes(rect, quads):
    boxes = []
    for i in range(0, len(quads) - 7, 8):
        xx, yy = quads[i : i + 8 : 2], quads[i + 1 : i + 8 : 2]
        boxes.append([min(xx), min(yy), max(xx), max(yy)])
    return boxes or ([rect] if len(rect) == 4 else [])


PDF_OBJECT = re.compile(rb"(\d+)\s+(\d+)\s+obj\b(.*?)endobj", re.S)


def pdf_trailer(data):
    # Ignore trailer-like strings within objects, including page content streams.
    trailer = {}

    def read_gap(gap):
        for t in re.finditer(rb"\btrailer\s*(?=<<)", gap):
            trailer.update(as_dict(next(values(pdf_tokens(gap[t.end() :])), {})))

    end = 0
    for m in PDF_OBJECT.finditer(data):
        read_gap(data[end : m.start()])
        end = m.end()
        head = m[3].split(b"stream", 1)[0]
        if re.search(rb"/Type\s*/XRef\b", head):
            d = as_dict(next(values(pdf_tokens(head)), {}))
            if d.get("/Type") == "/XRef":
                trailer.update(d)
    read_gap(data[end:])
    return trailer


def parse_pdf(data, path, stdlib, trailer=None):
    if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-2048:]:
        raise ValueError("truncated_pdf")
    trailer = pdf_trailer(data) if trailer is None else trailer
    budget = 64000000
    objects, streams, issues = {}, {}, []

    def resolve(obj):
        return objects.get(obj[0]) if isinstance(obj, tuple) else obj

    def dictionary(ref):
        obj = resolve(ref)
        return obj if isinstance(obj, dict) else {}

    def numbers(ref):
        seq = resolve(ref)
        if not isinstance(seq, list):
            return []
        try:
            vals = [float(resolve(v)) for v in seq]
            return (
                [int(v) if v.is_integer() else v for v in vals]
                if all(map(math.isfinite, vals))
                else []
            )
        except (TypeError, ValueError, OverflowError):
            return []

    pending = {}
    for m in PDF_OBJECT.finditer(data):
        num = int(m[1])
        parts = re.split(rb"\bstream\r?\n|\bstream\r", m[3], 1)
        objects[num] = next(values(pdf_tokens(parts[0])), None)
        if len(parts) > 1:
            pending[num] = (int(m[2]), parts[1].rsplit(b"endstream", 1)[0])

    key = None
    if isinstance(trailer.get("/Encrypt"), (tuple, dict)):
        key = empty_key(dictionary(trailer["/Encrypt"]), resolve(trailer["/ID"])[0])
    for num, (gen, raw) in pending.items():
        obj = dictionary((num,))
        if key and obj.get("/Type") != "/XRef":
            size = resolve(obj.get("/Length"))
            if not isinstance(size, int) or size < 0:
                size = len(raw.rstrip(b"\r\n"))
            raw = decrypt_stream(key, num, gen, raw, size)
        filters = obj.get("/Filter", []) if isinstance(obj, dict) else []
        if isinstance(filters, str):
            filters = [filters]
        if isinstance(obj, dict) and obj.get("/Subtype") == "/Image":
            continue
        try:
            for filt in filters:
                if filt in ("/ASCII85Decode", "/A85"):
                    b85 = raw.strip()
                    if b85.endswith(b"~>") and not b85.startswith(b"<~"):
                        b85 = b"<~" + b85
                    raw = base64.a85decode(b85, adobe=True)
                elif filt in ("/ASCIIHexDecode", "/AHx"):
                    raw = bytes.fromhex(raw.strip().rstrip(b">").decode("ascii"))
                elif filt in ("/FlateDecode", "/Fl"):
                    raw = zlib.decompressobj().decompress(raw, budget + 1)
                    require(len(raw) <= budget, "PDF stream limit")
                else:
                    raise ValueError("unsupported PDF filter")
        except (ValueError, zlib.error):
            issues.append("stream_decode_error")
            continue
        budget -= len(raw)
        require(budget >= 0, "PDF stream limit")
        streams[num] = raw
        if isinstance(obj, dict) and obj.get("/Type") == "/ObjStm":
            try:
                first = int(obj["/First"])
                idx = list(map(int, raw[:first].split()))
                if not 0 < first < len(raw) or not idx or len(idx) % 2:
                    raise ValueError("invalid index")
                for k, off in zip(idx[::2], idx[1::2]):
                    if not 0 <= off < len(raw) - first:
                        raise ValueError("invalid offset")
                    objects[k] = next(values(pdf_tokens(raw[first + off :])))
            except (
                KeyError,
                ValueError,
                TypeError,
                OverflowError,
                StopIteration,
                RecursionError,
            ):
                issues.append("invalid_object_stream")
    meta, marks, pages, columns = {}, [], [], []
    for i in re.findall(rb"/Info\s+(\d+)\s+\d+\s+R", data):
        d = dictionary((int(i),))
        for field in [
            "Title",
            "Author",
            "Subject",
            "Keywords",
            "CreationDate",
            "DOI",
            "ModDate",
        ]:
            if d.get("/" + field):
                meta[field.lower()] = pdfstr(resolve(d["/" + field]))
    if key:
        meta.clear()
    tree, seen = [], set()

    def descend(node, inherited):
        d = resolve(node)
        if not isinstance(d, dict) or id(d) in seen:
            return
        seen.add(id(d))
        params = {
            **inherited,
            **{k: d[k] for k in ["/MediaBox", "/Resources", "/Rotate"] if k in d},
        }
        if d.get("/Type") == "/Page":
            tree.append({**params, **d})
        for child in resolve(d.get("/Kids")) or []:
            descend(child, params)

    for d in objects.values():
        if isinstance(d, dict) and d.get("/Type") == "/Catalog":
            descend(d.get("/Pages"), {})
    if not tree:
        tree = [d for d in objects.values() if isinstance(d, dict) and d.get("/Type") == "/Page"]
        issues.append("page_order_unverified")
    if not tree:
        raise ValueError("no_page_tree")
    has_content = False
    for p, d in enumerate(tree, 1):
        media = numbers(d.get("/MediaBox"))
        if len(media) != 4:
            media = [0, 0, 612, 792]
        contents = d.get("/Contents")
        refs = resolve(contents) if isinstance(resolve(contents), list) else [contents]
        spans, maps = [], {}
        resources = dictionary(d.get("/Resources"))
        for name, ref in dictionary(resources.get("/Font")).items():
            font = dictionary(ref)
            to = font.get("/ToUnicode")
            if isinstance(to, tuple):
                try:
                    maps[name] = cmap_for(streams[to[0]])
                except Exception:
                    issues.append("unsupported_cmap")
            elif font.get("/Subtype") == "/Type0":
                issues.append("missing_cmap")
        for ref in refs:
            if isinstance(ref, tuple):
                try:
                    has_content |= bool(streams[ref[0]].strip())
                    spans.extend(pdf_lines(streams[ref[0]], maps))
                except Exception:
                    issues.append("unsupported_page_stream")
        rows, two = ordered(spans, media[2] - media[0])
        if two:
            columns.append(p)
        pages.append("\n".join(s[2] for s in rows))
        for index, ref in enumerate(resolve(d.get("/Annots")) or []):
            a = resolve(ref)
            if not isinstance(a, dict):
                issues.append("missing_annotation_object")
                continue
            subtype = a.get("/Subtype", "/Other")[1:]
            rect = numbers(a.get("/Rect"))
            if len(rect) == 4:
                x0, y0, x1, y1 = rect
                rect = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            marks.append(dict(page=p, rect=rect, kind=subtype))
    backend = "stdlib"
    return dict(
        text="\f".join(pages),
        annotations=marks,
        metadata=meta,
        issues=sorted(set(issues)),
        two_column_pages=columns,
        backend=backend,
        empty_pages=[i for i, s in enumerate(pages, 1) if not s.strip()],
    )


PDF_BACKENDS = {
    "fitz": """import fitz
doc=fitz.open(p)
if doc.needs_pass and not doc.authenticate(''): raise ValueError('locked')
pages=[x.get_text('text') for x in doc]""",
    "pdftotext": None,
    "pypdf": """from pypdf import PdfReader
doc=PdfReader(p)
if doc.is_encrypted and not doc.decrypt(''): raise ValueError('locked')
pages=[x.extract_text() or '' for x in doc.pages]""",
    "pdfminer": "from pdfminer.high_level import extract_text\npages=extract_text(p).split('\\f')",
    "pdfplumber": "import pdfplumber\npages=[x.extract_text() or '' for x in pdfplumber.open(p,password='').pages]",
}


BAD_GLYPH = re.compile(r"�|\(cid:\d+\)")
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")
MIN_READABLE = 20


def clean(s):
    return any(c.isalnum() for c in s) and not (BAD_GLYPH.search(s) or UNSAFE_CONTROL.search(s))


def extract_pdf(path, stdlib_only=False):
    path = readable(path)
    raw = path.read_bytes()
    try:
        trailer = pdf_trailer(raw)
    except (ValueError, TypeError, RecursionError):
        # A malformed trailer must not allow an unchecked stdlib decode.
        trailer = None
    locked = isinstance((trailer or {}).get("/Encrypt"), (tuple, dict))
    images = len(re.findall(rb"/Subtype\s*/Image\b", raw))
    issues = []
    attempts = []
    text = ""
    engine = "none"
    base = {}
    best_fallback = None

    def consider(out, name):
        nonlocal text, engine, best_fallback
        if clean(out):
            text, engine = out, name
            return True
        readable, lost = BAD_GLYPH.subn("", out)
        count = sum(c.isalnum() for c in readable)
        if count >= MIN_READABLE and lost * 10 < count + lost:
            score = (count, -lost)
            if best_fallback is None or score > best_fallback[0]:
                best_fallback = score, name, UNSAFE_CONTROL.sub("", out)
        return False

    if b"%%EOF" not in raw[-2048:] or b"%PDF-" not in raw[:1024]:
        issues.append("truncated_pdf")
    else:
        # Prefer a clean deterministic extraction. Optional readers repair unsupported layouts.
        try:
            base = parse_pdf(raw, path, True, trailer)
            attempts.append("stdlib")
            if base["text"] and not {
                "missing_cmap",
                "unsupported_cmap",
                "unsupported_page_stream",
            }.intersection(base["issues"]):
                consider(base["text"], "stdlib")
        except Exception as exc:
            issues.append("stdlib:" + type(exc).__name__)
        incomplete = bool(
            {"missing_cmap", "unsupported_cmap", "unsupported_page_stream"}.intersection(
                base.get("issues", [])
            )
        )
        if (not text or incomplete) and not stdlib_only:
            # A clean prefix is a fallback, not proof of a complete decode.
            partial = (text, engine)
            text = ""
            for name, script in PDF_BACKENDS.items():
                cmd = ["pdftotext", "-enc", "UTF-8", str(path), "-"]
                if script:
                    cmd = [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        "import sys\np=sys.argv[1]\n"
                        + script
                        + "\nsys.stdout.buffer.write('\\f'.join(pages).encode())",
                        str(path),
                    ]
                attempts.append(name)
                try:
                    out = subprocess.run(
                        cmd, capture_output=True, check=True, timeout=30
                    ).stdout.decode("utf8", errors="replace")
                    if incomplete and clean(out) and sum(c.isalnum() for c in out) < MIN_READABLE:
                        continue
                    if consider(out, name):
                        break
                except (subprocess.SubprocessError, OSError):
                    pass
            if (
                not text
                and not best_fallback
                and partial[0]
                and (
                    not best_fallback or best_fallback[0][0] <= sum(c.isalnum() for c in partial[0])
                )
            ):
                text, engine = partial
        issues.extend(base.get("issues", []))
    status = "ok"
    if not text and best_fallback:
        _, engine, text = best_fallback
        issues.append("partial_glyph_loss")
    elif not text and (locked or "truncated_pdf" in issues or not images):
        status = "corrupt_or_encrypted"
    elif images and sum(c.isalnum() for c in text) < min(MIN_READABLE, max(8, images * 3)):
        status = "unextractable_scan_layer"
    # Stream exporters terminate pages. Page-list backends only join them.
    if engine in ("pdftotext", "pdfminer"):
        text = text.rstrip("\r\n \t")
        n = text.count("\f") + 1
        real_blank = n in base.get("empty_pages", []) and n == base["text"].count("\f") + 1
        if not real_blank:
            text = text.removesuffix("\f")
    pages = (
        [(i, p.splitlines()) for i, p in enumerate(text.split("\f"), 1)] if status == "ok" else []
    )
    meta = base.get("metadata") or {}

    if status == "ok" and any(not any(s.strip() for s in ls) for _, ls in pages):
        issues.append("empty_pdf_page")
    return dict(
        pages=pages,
        metadata=meta,
        status=status,
        extractor=engine,
        issues=issues,
        encrypted=locked,
        attempts=attempts,
        two_column_pages=base.get("two_column_pages") or [],
        annotations=base.get("annotations") or [],
    )


WRAPS = (
    "schema",
    "json_schema",
    "output_schema",
    "result_schema",
    "result_json",
    "response_schema",
    "result_json_schema",
)
TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "null": type(None),
}
KEYS = set(
    "type properties required enum const nullable anyOf oneOf allOf items additionalProperties $schema $defs definitions $ref pattern minimum maximum minItems maxItems minLength maxLength title default description examples format".split()
)


def _normalize_schema_types(node):
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            node = {
                **node,
                "properties": {
                    k: (
                        {"type": t}
                        if isinstance(t, str) and t in TYPES
                        else _normalize_schema_types(t)
                    )
                    for k, t in props.items()
                },
            }
        for key in ("items", "additionalProperties", "unevaluatedProperties", "unevaluatedItems"):
            if isinstance(node.get(key), dict):
                node = {**node, key: _normalize_schema_types(node[key])}
        for key in ("allOf", "anyOf", "oneOf"):
            if isinstance(node.get(key), list):
                node = {**node, key: [_normalize_schema_types(x) for x in node[key]]}
        for key in ("$defs", "definitions"):
            if isinstance(node.get(key), dict):
                node = {**node, key: {k: _normalize_schema_types(v) for k, v in node[key].items()}}
    return node


def contract(case):
    fallback = load(ROOT / "schemas/result_fallback.schema.json")
    schema, notes = _cs.discover_output_contract(as_dict(case), fallback_schema=fallback)
    return _normalize_schema_types(schema), notes


def deref(s, root):
    return _cs.deref(s, root)


def validate_against_contract(value, schema, notes=None, *, root=None, root_schema=None, accumulator=None, return_details=False):
    return _cs.validate_against_contract(
        value,
        schema,
        notes,
        root_schema=root if root_schema is None else root_schema,
        accumulator=accumulator,
        return_details=return_details,
    )


def schema_choices(spec, root):
    return _cs.schema_choices(spec, root)


def prune_closed(value, subschema, root_schema=None):
    return _cs.prune_closed(value, subschema, root_schema)


def property_specs(schema, name):
    return _cs.property_specs(schema, name)


def string_summary(schema):
    return any(
        isinstance(x, dict)
        and (x.get("type") == "string" or (isinstance(x.get("type"), list) and "string" in x["type"]))
        for spec in property_specs(schema, "summary")
        for group in schema_choices(spec, schema)
        for x in group
    )


def status_of(schema, success):
    return _cs.status_of(schema, success)


def with_status(obj, schema, success):
    return _cs.with_status(obj, schema, success)


def downgrade(obj, schema, errors):
    return _cs.downgrade(obj, schema, errors)


def early_partial_result(case_id, schema, sources=None, uncertainty=None):
    base = _cs.build_schema_placeholder(schema, schema)
    if not isinstance(base, dict):
        base = {}
    base.update(
        case_id=case_id,
        sources=list(sources or []),
        uncertainty=list(uncertainty or ["awaiting verified arm matrix"]),
    )
    root_s = deref(schema, schema)
    props = as_dict(root_s.get("properties") if isinstance(root_s, dict) else {})
    if "workorder_id" in props and not base.get("workorder_id"):
        base["workorder_id"] = case_id
    if string_summary(schema) and not base.get("summary"):
        base["summary"] = "Bootstrap complete; awaiting verified comparison synthesis."
    if "common_field_matrix" in props and not isinstance(base.get("common_field_matrix"), list):
        base["common_field_matrix"] = []
    if "claims" in props and not isinstance(base.get("claims"), list):
        base["claims"] = []
    if "workflow_responses" in props and not isinstance(base.get("workflow_responses"), list):
        base["workflow_responses"] = []
    if "change_records" in props and not isinstance(base.get("change_records"), list):
        base["change_records"] = ["bootstrap"]
    return prune_closed(with_status(base, schema, False), schema, schema)


@contextmanager
def office(path):
    with zipfile.ZipFile(path) as archive:
        for entry in archive.infolist():
            require(entry.file_size <= 500 * entry.compress_size, "office compression ratio")
        yield archive


def xlsx(path):
    def xml(k):
        return ET.fromstring(z.read(k))

    def content(x):
        return "".join(t.text or "" for t in x.iterfind(".//{*}t"))

    with office(path) as z:
        shared = (
            [content(x) for x in xml("xl/sharedStrings.xml")]
            if "xl/sharedStrings.xml" in z.namelist()
            else []
        )
        dates = set()
        if "xl/styles.xml" in z.namelist():
            styles = xml("xl/styles.xml")
            custom = {
                x.get("numFmtId"): re.sub(r'\[[^]]*\]|"[^"]*"|\\.', "", x.get("formatCode") or "")
                for x in styles.findall(".//{*}numFmt")
            }
            for i, x in enumerate(styles.findall("{*}cellXfs/{*}xf")):
                f = x.get("numFmtId") or "0"
                if int(f) in [*range(14, 23), 45, 46, 47] or re.search(
                    "[ymdhs]", custom.get(f) or "", re.I
                ):
                    dates.add(i)
        for k in sorted(z.namelist()):
            if not re.match(r"xl/worksheets/[^/]+\.xml$", k):
                continue
            rows = []
            for r in xml(k).iterfind(".//{*}row"):
                row = []
                for c in r.findall("{*}c"):
                    col = 0
                    for a in re.findall("[A-Z]", c.get("r") or ""):
                        col = 26 * col + ord(a) - 64
                    row += [""] * (min(16384, col) - 1 - len(row))
                    v = c.findtext("{*}v") or ""
                    t = c.get("t") or "n"
                    if t == "inlineStr":
                        v = content(c)
                    elif t == "s" and v:
                        v = shared[int(v)]
                    elif (
                        t == "n"
                        and v
                        and not re.fullmatch(r"[12]\d{3}", v)
                        and int(c.get("s") or 0) in dates
                    ):
                        v = (
                            (datetime.datetime(1899, 12, 30) + datetime.timedelta(days=float(v)))
                            .isoformat()
                            .removesuffix("T00:00:00")
                        )
                    row.append(v)
                rows.append(row)
            yield Path(k).stem, rows


ABSTRACT_LABEL = re.compile(r"^(Methods?|Results?|Background|Conclusion|目的|方法|结果)[:：]", re.I)
MISSING = {"", "NA", "N/A", "NaN", "ND", "NULL"}


class TraceLogger:
    def __init__(self, w):
        self.work = w

    def log(self, *args, **kw):
        trace(self.work, *args, **kw)


def bib_entries(text, issues):
    macros = {}
    pat = re.compile(r"(?im)(?:^[ \t]*|(?<=[})])[ \t]*)@([\w-]+)\s*([({])")
    markers = list(pat.finditer(text))
    for n, m in enumerate(markers):
        kind = m[1].lower()
        if kind in ("preamble", "comment"):
            continue
        t = text[m.end() : markers[n + 1].start() if n + 1 < len(markers) else len(text)].strip()
        close = "}" if m[2] == "{" else ")"
        try:
            rec = {"type": kind}
            if kind != "string":
                rec["bibkey"], t = t.split(",", 1)
            while True:
                t = t.lstrip(" \t\r\n,")
                if t.startswith(close):
                    break
                key = re.match(r"([A-Za-z0-9_.:/-]+)\s*=\s*", t)
                field = key[1].lower()
                t = t[key.end() :]
                parts = []
                while True:
                    t = t.lstrip()
                    if t[0] in '{"':
                        end = "}" if t[0] == "{" else '"'
                        depth = 0
                        j = 1
                        while j < len(t):
                            c = t[j]
                            if c == "\\":
                                j += 2
                                continue
                            if depth == 0 and c == end:
                                break
                            depth += (c == "{") - (c == "}")
                            j += 1
                        require(j < len(t), "unterminated")
                        parts.append(t[1:j])
                        t = t[j + 1 :]
                    else:
                        bare = re.match(r"[^,\s#})]+", t)[0]
                        parts.append(macros.get(bare.lower(), bare))
                        t = t[len(bare) :]
                    t = t.lstrip()
                    if not t.startswith("#"):
                        break
                    t = t[1:]
                rec[field] = "".join(parts)
            if kind == "string":
                macros.update({k: v for k, v in rec.items() if k != "type"})
                continue
            if "file" in rec:
                rec["file_paths"] = [
                    s.strip().strip(":").removesuffix(":PDF") for s in rec["file"].split(";")
                ]
            yield rec
        except (ValueError, TypeError, IndexError, AttributeError):
            issues.append("bib_entry_malformed")
            yield {"_corrupt": t}


def ris_entries(text):
    rec = {}
    last = ""
    for line in text.splitlines() + ["ER  -"]:
        m = re.match(r"^([A-Z0-9]{2})\s*-\s*(.*)", line)
        if not m:
            if last:
                rec[last][-1] += "\n" + line
            continue
        if m[1] in ("TY", "ER") and rec:
            yield rec
            rec = {}
            last = ""
        if m[1] != "ER":
            last = m[1]
            rec.setdefault(last, []).append(m[2])


def nbib_entries(text):
    rec = {}
    last = ""
    for line in text.splitlines() + [""]:
        if not line.strip():
            if rec:
                yield rec
                rec = {}
                last = ""
            continue
        m = re.match(r"^([A-Z]{2,4})\s*-\s*(.*)$", line)
        if m:
            last = m[1]
            rec.setdefault(last, []).append(m[2].strip())
        elif last and re.match(r"^\s{2,}\S", line):
            rec[last][-1] = (rec[last][-1] + " " + line.strip()).strip()


def tex_clean(text):
    text = re.sub(r"(?m)^[ \t]*%.*", "", text)
    text = text.replace("\\%", "%")
    text = re.sub(r"\\begin\{(?:thebibliography)\}.*", "\n## References\n", text, flags=re.S | re.I)
    text = re.sub(r"\\(?:sub)*section\*?\{([^}]*)\}", r"\n## \1\n", text)
    text = re.sub(r"\\paragraph\*?\{([^}]*)\}", r"\n\1: ", text)
    text = re.sub(r"\\(?:textbf|textit|emph|textrm|mathrm|text)\{([^}]*)\}", r"\1", text)
    text = re.sub(r"\\bibliography\{[^}]*\}", "\n## References\n", text)
    return text


def sqltables(p):
    url = readable(p).as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(url + "&immutable=1", uri=True)
    except sqlite3.Error:
        db = sqlite3.connect(url, uri=True)
    try:
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ):
            q = '"' + name.replace('"', '""') + '"'
            yield (
                name,
                [[c[1] for c in db.execute("PRAGMA table_info(" + q + ")")]]
                + [
                    ["" if v is None else str(v) for v in r]
                    for r in db.execute("SELECT * FROM " + q)
                ],
            )
    finally:
        db.close()


RULES = load(ROOT / "config/comparability_and_unit_rules.yaml")
TAX = load(ROOT / "config/evidence_and_audit_taxonomy.yaml")
FAULTS = re.compile(TAX["faults"], re.I)
getcontext().prec = 28

# BEGIN PORTABLE
PRIVATE_RAW_KEYS = frozenset(
    {
        "file",
        "file_paths",
        "path",
        "local_path",
        "attachment",
        "attachments",
        "abs_path",
        "local_uri",
    }
)


def strip_private_raw_fields(obj):
    if isinstance(obj, dict):
        return {
            k: strip_private_raw_fields(v)
            for k, v in obj.items()
            if k.casefold().replace("-", "_") not in PRIVATE_RAW_KEYS
        }
    if isinstance(obj, list):
        return [strip_private_raw_fields(x) for x in obj]
    return obj


sanitize_work_raw = strip_private_raw_fields


def many(x):
    return x if isinstance(x, list) else [x] if x is not None and x != "" else []


def txt(x):
    if isinstance(x, list):
        return " ".join(map(txt, x))
    if isinstance(x, dict):
        return txt(list(x.values()))
    return "" if x is None else str(x)


def truth(x):
    return txt(x).lower().strip() in {"yes", "1", "true", "y"}


# END PORTABLE
DOCS = set(".pdf .txt .tex .docx .md .html .htm .xml".split())
from html.parser import HTMLParser


class HTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.buf = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        if tag in ("p", "h1", "h2", "h3", "li", "br", "div", "tr"):
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in ("td", "th", "li", "p"):
            self.buf.append(" ")
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.buf.append(data)


scalar = txt
bibtex = bib_entries
prune_for_schema = prune_closed


def prose(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in TAX["skip"] and k not in ("anchor_quotes", "evidence_anchors", "anchors", "source_anchors"):
                yield from prose(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from prose(v)


def clauses(s):
    # Keep negation in the same clause, normalizing contractions absent from TAX.
    s = re.sub(
        r"\b(?:(not|cannot|can['’]t|couldn['’]t|never)|"
        r"(?:does|do|is|are|was|were|have|has|had|wo|would|should)n['’]t)[ \t]+yet\b",
        lambda m: m[1] or "not",
        s,
        flags=re.I,
    )
    return re.split(
        r"[\n。;；!?！？]|(?<!\bcf)(?<!\bEq)(?<!\bTab)(?<!\bFig)(?<!\bFigs)(?<!\bvs)"
        r"(?<!\bal)(?<!\bDr)(?<!\bNo)(?<!\be\.g)(?<!\bi\.e)\.(?!\d)(?=\s+[A-Z0-9\u4e00-\u9fff]|$)"
        r"|但是?|然而|不过|(?<!冷|忘|退)却|反而|(?<!从|因|进)而(?=\s*(?:iter_?\d+|Q\d+|SUB_\d+|DOC_[A-Za-z0-9_]+))|\b(?:but|however|yet|nevertheless)\b",
        s,
        flags=re.I,
    )


def negated(s):
    return bool(re.search(TAX["negation"], s, re.I))


def overclaim_scan(value):
    return [
        m.group()
        for s in prose(value)
        for c in clauses(s)
        for m in re.finditer(TAX["overclaim"], c, re.I)
        if not negated(c[: m.start()])
    ]


def cite_errors(row, index, doc=None):
    """Verify primary and multi-source citations independently (no guilt-by-association)."""
    if not isinstance(row, dict):
        return ["invalid citation row"]
    primary_a = row.get("evidence_anchor") or row.get("anchor")
    primary_q = row.get("evidence_quote") or row.get("quote") or ""
    aq = as_dict(row.get("anchor_quotes"))
    extra_anchors = as_list(row.get("anchors") or row.get("evidence_anchors"))
    sources = as_list(row.get("sources"))

    checks = []
    seen = set()

    def add_pair(a, q, d=None, pid=None):
        if a and a not in seen:
            seen.add(a)
            checks.append((a, q, d, pid))

    for src in sources:
        if isinstance(src, dict):
            add_pair(
                src.get("evidence_anchor") or src.get("anchor"),
                src.get("evidence_quote") or src.get("quote") or primary_q,
                src.get("source_document_id") or doc,
                src.get("paragraph_id"),
            )
    if primary_a:
        add_pair(
            primary_a,
            aq[primary_a] if primary_a in aq else primary_q,
            row.get("source_document_id") or doc,
            row.get("paragraph_id"),
        )
    for ak, qv in aq.items():
        add_pair(ak, qv, doc, None)
    for ak in extra_anchors:
        if isinstance(ak, str):
            add_pair(ak, aq.get(ak, primary_q), doc, None)

    if not checks:
        return [f"unverified quote {primary_a}"]

    errs = []
    for anchor, quote, exp_doc, exp_pid in checks:
        r = index.get(anchor)
        if not r and isinstance(anchor, str):
            if not anchor.startswith("[") and f"[{anchor}]" in index:
                r = index[f"[{anchor}]"]
            elif anchor.startswith("[") and anchor.endswith("]") and anchor[1:-1] in index:
                r = index[anchor[1:-1]]
        if not r or r.get("in_references"):
            errs.append(f"invalid source or reference: {anchor}")
            continue
        if exp_doc is not None and r.get("source_document_id") != exp_doc:
            errs.append(f"document mismatch {anchor}")
            continue
        if exp_pid is not None and r.get("paragraph_id") != exp_pid:
            errs.append(f"paragraph mismatch {anchor}")
            continue
        if not (isinstance(quote, str) and quote.strip() and quote_in_text(quote, r.get("text", ""))):
            errs.append(f"quote mismatch {anchor}")
    return errs


def sanitize_partial_text(text):
    return re.sub(r"\bcomplete\b", "full_completion", str(text), flags=re.I)


def parse_xml(text):
    require(not re.search(r"<!ENTITY", text, re.I), "unsafe xml")
    root = ET.fromstring(text)
    for e in root.iter():
        e.tag = e.tag.split("}")[-1]
    return root


def content(e):
    return "" if e is None else "".join(e.itertext()).strip()


def estimate_tokens(s):
    return sum(
        max(1, math.ceil(len(x) / 4)) if x.isascii() else 1.08
        for x in re.findall(r"[a-zA-Z0-9]+|[^\s]|\n", s)
    )


execute = run


def safe_boundary(root, rel):
    require(not root.is_symlink(), "root symlink")
    cur = root.resolve()
    for part in Path(safe(str(rel))).parts:
        cur = cur / part
        require(not cur.is_symlink(), "interior symlink")
    require(cur.resolve().is_relative_to(root.resolve()), "escaped")
    return cur


def inventory(w):
    inv = load(w / "corpus_inventory.json")
    require(str(w) == inv["work"], "work root")
    _batch_roots.update(Path(inv[k]) for k in ("input", "output"))
    if inv.get("materials_dir"):
        _batch_roots.add(Path(inv["materials_dir"]))
    set_batch_roots(*_batch_roots)
    return inv


def check_schema(v, name):
    errs = validate_against_contract(v, load(ROOT / "schemas" / (name + ".schema.json")))
    require(not errs, errs)


def brief_fits(s):
    return bool(s.strip()) and len(s) <= 2500 and estimate_tokens(s) <= 400


def work_read(w, p):
    root = absolute(w)
    p = Path(p)
    if not p.is_absolute():
        return load(safe_boundary(w, p))
    # Match the work directory through ancestor aliases, keeping every
    # component below it intact for safe_boundary's symlink checks.
    require(".." not in p.parts, "unsafe parent")
    for parent in reversed(p.parents):
        if parent.resolve() == root:
            return load(safe_boundary(parent, p.relative_to(parent)))
    raise ValueError("outside work directory")


def json_byte_len(v):
    return len((dump(v) + "\n").encode("utf-8"))


def _schema_min_items(schema, key):
    best = 0
    for grp in schema_choices(schema, schema):
        for s in grp:
            if not isinstance(s, dict):
                continue
            prop = as_dict(s.get("properties")).get(key)
            if isinstance(prop, dict):
                p_res = deref(prop, schema)
                if isinstance(p_res, dict) and isinstance(p_res.get("minItems"), int):
                    best = max(best, p_res["minItems"])
    return best


def compress_result_to_budget(result, schema, max_bytes=RESULT_MAX_BYTES):
    import copy
    full_bytes = json_byte_len(result)
    if full_bytes <= max_bytes:
        return result, None
    obj = copy.deepcopy(result)
    budget = max(4096, min(max_bytes - 256, int(max_bytes * 0.96)))
    nonempty_lists = {k for k, v in obj.items() if isinstance(v, list) and len(v) > 0}
    floors = {k: max(_schema_min_items(schema, k), 1) for k in nonempty_lists}

    def _trim_str(s, lim=160):
        if isinstance(s, str) and len(s) > lim:
            return s[: max(16, lim - 3)].rstrip() + "..."
        return s

    # Step 1: Compact verbose quotes and long text fields inside matrix/claims/conflicts
    if isinstance(obj.get("common_field_matrix"), list):
        for arm in obj["common_field_matrix"]:
            if isinstance(arm, dict):
                if isinstance(arm.get("evidence_quote"), str):
                    arm["evidence_quote"] = _trim_str(arm["evidence_quote"], 150)
                if isinstance(arm.get("cells"), dict):
                    for ck, cv in arm["cells"].items():
                        if isinstance(cv, dict) and isinstance(cv.get("evidence_quote"), str):
                            cv["evidence_quote"] = _trim_str(cv["evidence_quote"], 96)
    for k in ("noncomparable_conditions", "conflict_attributions"):
        if isinstance(obj.get(k), list):
            for row in obj[k]:
                if isinstance(row, dict):
                    for sk in ("interpretation", "reason"):
                        if isinstance(row.get(sk), str):
                            row[sk] = _trim_str(row[sk], 120)
                    if isinstance(row.get("sources"), list):
                        for src_item in row["sources"]:
                            if isinstance(src_item, dict) and isinstance(src_item.get("evidence_quote"), str):
                                src_item["evidence_quote"] = _trim_str(src_item["evidence_quote"], 96)
    if json_byte_len(obj) <= budget:
        if not validate_against_contract(obj, schema):
            return obj, result

    # Step 2: Salience ordering so high-value evidence stays at head before tail pruning
    sub_arms = set()
    if isinstance(obj.get("comparable_subsets"), list):
        obj["comparable_subsets"].sort(
            key=lambda s: (-(s.get("statistics", {}).get("n", 0) if isinstance(s, dict) else 0), str(s.get("subset_id", "")))
        )
        for s in obj["comparable_subsets"]:
            if isinstance(s, dict):
                sub_arms.update(as_list(s.get("member_arms")))

    missing_mw_arms = set()
    if isinstance(obj.get("normalized_values"), list):
        for nv in obj["normalized_values"]:
            if isinstance(nv, dict) and nv.get("unit_conversion_status") == "unconvertible_missing_mw":
                missing_mw_arms.add(nv.get("arm_id"))

    conflict_arms = set()
    if isinstance(obj.get("conflict_attributions"), list):
        v_rank = {"conflicting": 0, "partially_consistent": 1, "indeterminate": 2, "consistent": 3}
        obj["conflict_attributions"].sort(
            key=lambda c: (
                v_rank.get(c.get("verdict"), 4) if isinstance(c, dict) else 5,
                str(c.get("conflict_attribution_dimensions", "")) if isinstance(c, dict) else "",
            )
        )
        for c in obj["conflict_attributions"]:
            if isinstance(c, dict) and c.get("verdict") in ("conflicting", "partially_consistent"):
                conflict_arms.update(as_list(c.get("arm_ids")))

    if isinstance(obj.get("noncomparable_conditions"), list):
        obj["noncomparable_conditions"].sort(
            key=lambda p: (
                0 if "ANTI_POOL_UNLIKE_POLLUTANT_OR_DATASET" in as_list(p.get("reasons")) else 1,
                0 if "BUDGET_MISMATCH" in as_list(p.get("reasons")) else 1,
                len(as_list(p.get("blocked_dimensions"))),
            ) if isinstance(p, dict) else (9, 9, 9)
        )

    if isinstance(obj.get("unreported_conditions"), list):
        obj["unreported_conditions"].sort(
            key=lambda g: (
                0 if isinstance(g, dict) and g.get("reason") != "unreported" else 1,
                str(g.get("field", "")) if isinstance(g, dict) else "",
            )
        )

    if isinstance(obj.get("comparability_matrix"), list):
        p_rank = {"comparable": 0, "partially_comparable": 1, "noncomparable": 2}
        obj["comparability_matrix"].sort(
            key=lambda p: (
                p_rank.get(p.get("pair_comparability_status"), 3) if isinstance(p, dict) else 4,
                0 if isinstance(p, dict) and "ANTI_POOL_UNLIKE_POLLUTANT_OR_DATASET" in as_list(p.get("reasons")) else 1,
            )
        )

    if isinstance(obj.get("common_field_matrix"), list):
        seen_docs = set()
        def _arm_salience(a):
            if not isinstance(a, dict):
                return (9, "")
            aid = a.get("arm_id")
            did = str(a.get("source_document_id", ""))
            first_doc = 0 if did not in seen_docs else 1
            seen_docs.add(did)
            in_sub = 0 if aid in sub_arms else 1
            in_conf = 0 if aid in conflict_arms else 1
            in_mw = 0 if aid in missing_mw_arms else 1
            has_gap = 0 if as_list(a.get("unreported_fields")) else 1
            return (in_mw, in_sub, in_conf, has_gap, first_doc, str(aid or ""))
        obj["common_field_matrix"].sort(key=_arm_salience)
    if isinstance(obj.get("normalized_values"), list):
        arm_order = {a.get("arm_id"): idx for idx, a in enumerate(as_list(obj.get("common_field_matrix"))) if isinstance(a, dict)}
        obj["normalized_values"].sort(key=lambda nv: (0 if isinstance(nv, dict) and nv.get("unit_conversion_status") == "unconvertible_missing_mw" else 1, arm_order.get(nv.get("arm_id") if isinstance(nv, dict) else None, 9999)))

    # Step 3: Two-phase salience-preserving trim: shrink heavy matrices/arms first, keep subsets & 6-category claims intact unless last resort
    heavy_order = [
        "comparability_matrix",
        "conflict_attributions",
        "noncomparable_conditions",
        "unreported_conditions",
        "normalized_values",
        "common_field_matrix",
    ]
    summary_order = [
        "sources",
        "comparable_subsets",
        "workflow_responses",
        "uncertainty",
        "claims",
        "change_records",
    ]
    for phase_keys in (heavy_order, summary_order):
        while json_byte_len(obj) > budget:
            progressed = False
            for key in phase_keys:
                arr = obj.get(key)
                if not isinstance(arr, list):
                    continue
                floor = floors.get(key, 1)
                if len(arr) > floor:
                    drop = max(1, (len(arr) - floor) // 4)
                    del arr[len(arr) - drop :]
                    progressed = True
                    if json_byte_len(obj) <= budget:
                        break
            if not progressed:
                break

    # Step 4: If still slightly over budget at minimum floors, shorten prose fields safely
    if json_byte_len(obj) > budget:
        if isinstance(obj.get("summary"), str) and len(obj["summary"]) > 160:
            obj["summary"] = _trim_str(obj["summary"], 160)
        for key in ("claims", "workflow_responses", "uncertainty"):
            if isinstance(obj.get(key), list):
                for item in obj[key]:
                    if isinstance(item, str) and len(item) > 120:
                        idx_i = obj[key].index(item)
                        obj[key][idx_i] = _trim_str(item, 120)
                    elif isinstance(item, dict):
                        for sk in ("text", "answer"):
                            if isinstance(item.get(sk), str) and len(item[sk]) > 120:
                                item[sk] = _trim_str(item[sk], 120)

    # Sync normalized_values to kept arms if schema permits and both are lists
    if isinstance(obj.get("common_field_matrix"), list) and isinstance(obj.get("normalized_values"), list):
        kept_arms = {a.get("arm_id") for a in obj["common_field_matrix"] if isinstance(a, dict)}
        filtered_nv = [nv for nv in obj["normalized_values"] if isinstance(nv, dict) and nv.get("arm_id") in kept_arms]
        nv_floor = floors.get("normalized_values", 1)
        if len(filtered_nv) >= nv_floor:
            obj["normalized_values"] = filtered_nv

    # Guarantee zero clearing of any originally non-empty top-level array
    for k in nonempty_lists:
        assert isinstance(obj.get(k), list) and len(obj[k]) >= floors[k], f"non-empty floor violated: {k}"

    return obj, result
