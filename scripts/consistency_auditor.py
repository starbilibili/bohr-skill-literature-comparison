from contract_compiler import *
from corpus_and_workorder_inventory import snapshot
from harness_core.skill_runner import StateManager


def _refresh_diagnostics_and_state(w, inv, o, notes, passed, errors, final_status):
    ok = not errors
    diag = dict(
        stage="audit",
        case_id=inv["case_id"],
        status=final_status if ok else "partial",
        pipeline_status="complete" if ok else "partial",
        audit_passed=ok,
        gates_passed=len(passed),
        blocking_issues=[] if ok else list(errors),
        advisory_issues=list(notes or [])[:20],
        uncomputed_required_fields=[],
        bootstrap_only=False,
        bootstrap_placeholder_only=False,
        result_fallback=False,
        next_cmd=(
            ""
            if (ok and final_status == "complete")
            else "python3 -B \"$S/scripts/skill_runner.py\" status --work \"$W\""
        ),
        timestamp=now(),
    )
    write_json(w / "partial_diagnostics.json", diag)
    mgr = StateManager(w)
    if not mgr.exists():
        mgr.init_or_load(
            skill_dir=ROOT,
            input_dir=Path(inv["input"]),
            output_dir=o,
            case_id=inv["case_id"],
        )
    if ok:
        mgr.record_step_ok(
            "audit",
            artifacts={"gate_report": "gate_report.json", "partial_diagnostics": "partial_diagnostics.json"},
            next_cmd=diag["next_cmd"],
            status=final_status,
            advisory_issues=diag["advisory_issues"],
            case_id=inv["case_id"],
        )
    else:
        acc = ErrorAccumulator("audit")
        for msg in errors:
            acc.add("AUDIT_GATE_FAILED", msg, path="$.audit", fix_hint="Inspect $W/gate_report.json and re-run compile/audit.")
        mgr.record_step_fail("audit", acc, next_cmd="python3 -B \"$S/scripts/skill_runner.py\" audit --work \"$W\"")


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

    schema, notes = contract(dict(inv["workorder"], **inv["case"]))
    result = load(w / "candidate.json")
    candidate = result
    files = {}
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
            mat_ok = True
            if inv.get("materials_dir"):
                mat_ok = snapshot(Path(inv["materials_dir"])) == inv.get("materials_files", {})
            require(
                snapshot(Path(inv["input"])) == inv["files"]
                and mat_ok
                and inv["tables_sha256"] == digest(load(w / "tables_index.json")),
                "source drift",
            )

        gate(1, g1)
        gate(2, lambda: require(not validate_against_contract(result, schema), "contract"))
        gate(3, lambda: conserve(candidate))

        def same(k):
            expected = files[k]
            if isinstance(expected, (dict, list)):
                require(load(o / k) == expected, k + " drift")
            else:
                require(readable(o / k).read_bytes() == expected.encode(), k + " drift")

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
            live = read_trace(w)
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
                    "\"$S\"" in cmd
                    and "\"$W\"" in cmd
                    and not any(inv[k] in cmd for k in ("input", "work", "output")),
                    "trace path",
                )

        gate(7, g7)

        def g8():
            s = readable(o / BRIEF).read_text("utf-8")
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

    final_status = "partial" if errors else candidate["status"]
    write(path, downgrade(result, schema, errors) if errors else result)
    if errors:
        write(o / BRIEF, "partial · " + sanitize_partial_text(errors[0]) + "\n")
    else:
        r_rec = load(w / "reconciled_comparison.json")
        write(o / BRIEF, render_brief(candidate, r_rec, r_rec["payload"], final_status))

    error_details = [
        {
            "code": f"GATE_{idx}_FAILED",
            "path": f"$.gates.{idx}",
            "message": msg,
            "fix_hint": "Fix the failing gate issue and re-run compile + audit.",
        }
        for idx, msg in enumerate(errors, 1)
    ]
    write(
        report,
        dict(
            status=final_status,
            audit_passed=not errors,
            gates_passed=len(passed),
            passed=passed,
            blocking_issues=errors,
            error_details=error_details,
            fix_hints=[d["fix_hint"] for d in error_details],
            signature=digest(lock) if "lock" in locals() else None,
            downgrade_sha256=sha(path) if errors else None,
        ),
    )
    _refresh_diagnostics_and_state(w, inv, o, notes, passed, errors, final_status)
    require(not errors, errors)
    print("8 gates passed", candidate["status"], candidate["core_sha256"])


if __name__ == "__main__":
    run(lambda: inspect_candidate(parser().parse_args().work))
