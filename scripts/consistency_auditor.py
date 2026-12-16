from contract_compiler import *
from corpus_and_workorder_inventory import snapshot


def inspect_candidate(w):
    inv = inventory(w)
    o = Path(inv["output"])
    path = o / RESULT
    report = w / "gate_report.json"
    old = load(report) if report.exists() else {}
    errors = []
    passed = []

    def gate(n, fn):
        try:
            fn()
            passed.append(n)
        except Exception as e:
            errors.append(f"Gate {n} " + str(e)[:250])

    schema, _ = contract(dict(inv["workorder"], **inv["case"]))
    result = load(w / "candidate.json")
    try:
        log = load(o / TRACE)
        lock = log[-1]
        args = load(w / "compile_args.json")
        candidate, result, schema, files, notes = materialize(w, args)

        def g1():
            require(
                digest(load(w / "candidate.json")) == lock["candidate"] == digest(candidate)
                and digest(args) == lock["input_sha256"],
                "candidate signature",
            )
            allowed = {lock["initial"], digest((dump(result) + "\n").encode())}
            if old.get("downgrade_sha256") and old.get("signature") == digest(lock):
                allowed.add(old["downgrade_sha256"])
            require(sha(path) in allowed, "result signature")
            require(
                snapshot(Path(inv["input"])) == inv["files"]
                and inv["tables_sha256"] == digest(load(w / "tables_index.json")),
                "source drift",
            )

        gate(1, g1)
        gate(2, lambda: require(not validate_against_contract(result, schema), "contract"))
        gate(3, lambda: conserve(candidate))

        def same(k):
            require(readable(o / k).read_bytes() == files[k].encode(), k + " drift")

        gate(4, lambda: [same(k) for k in (MATRIX, PAIRS)])

        def g5():
            same(REPRO)
            same(SNAP)
            r = subprocess.run(
                [sys.executable, "-I", "-B", str(o / REPRO)], capture_output=True, timeout=60
            )
            require(
                r.returncode == 0 and candidate["core_sha256"] in r.stdout.decode(),
                "replay mismatch",
            )

        gate(5, g5)
        gate(6, lambda: same(REPORT))

        def g7():
            live = lines(w / "tool_trace.jsonl")
            require(
                all(row["tool"] in ("read", "inspect", "rollback") for row in live[len(log) :]),
                "new computation requires recompile",
            )
            require(
                log == live[: len(log)]
                and lock["tool"] == "compile"
                and {"corpus_inventory", "verify", "recalc", "synthesize", "reconcile", "compile"}
                <= {r["tool"] for r in log},
                "trace prefix",
            )
            for row in log:
                cmd = row["replay_cmd"]
                require(
                    '"$S"' in cmd
                    and '"$W"' in cmd
                    and not any(inv[k] in cmd for k in ("input", "work", "output")),
                    "trace path",
                )

        gate(7, g7)

        def g8():
            s = readable(o / BRIEF).read_text()
            quotes = [
                t["evidence_quote"]
                for a in candidate["common_field_matrix"]
                for t in a["cells"].values()
            ]
            require(
                brief_fits(s)
                and candidate["uncertainty"]
                and not overclaim_scan(unquoted(s, quotes + candidate["uncertainty"])),
                "brief bounds or overclaim",
            )
            verify_comparison_numbers(s, candidate, quotes)
            if candidate["status"] == "partial":
                require(
                    not any(
                        not negated(c[: m.start()])
                        for c in clauses(s)
                        for m in re.finditer(r"\bcomplete\b|全部完成", c, re.I)
                    ),
                    "partial required",
                )

        gate(8, g8)
    except Exception as e:
        errors.append("rebuild " + str(e)[:250])
    write(path, downgrade(result, schema, errors) if errors else result)
    write(
        report,
        dict(
            status="partial" if errors else candidate["status"],
            passed=passed,
            blocking_issues=errors,
            signature=digest(lock) if "lock" in locals() else None,
            downgrade_sha256=sha(path) if errors else None,
        ),
    )
    require(not errors, errors)
    print("8 gates passed", candidate["status"], candidate["core_sha256"])


if __name__ == "__main__":
    run(lambda: inspect_candidate(parser().parse_args().work))
