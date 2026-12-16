from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import *

STEPS = "corpus_and_workorder_inventory common_field_and_trace_verifier unit_and_value_recalculator comparability_and_synthesis_engine comparison_reconciler contract_compiler consistency_auditor".split()


def call(w, k, *args, stdlib=True, code=0):
    name = STEPS[k] if isinstance(k, int) else k
    cmd = [
        sys.executable,
        "-B",
        str(ROOT / "scripts" / (name + ".py")),
        "--work",
        str(w),
        *map(str, args),
    ]
    if stdlib:
        cmd.append("--stdlib-only")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    require(r.returncode == code, (name, r.returncode, r.stdout[-180:], r.stderr[-360:]))
    return r.stdout


def setup(base):
    i, w, o = [base / k for k in ("input files", "work files", "output files")]
    shutil.copytree(ROOT / "examples/minimal_case", i)
    replay = load(ROOT / "examples/minimal_case_replay.json")
    for k, v in replay.items():
        write(w / (k + (".md" if k == "draft" else ".json")), v)
    return i, w, o


def demo(base, stdlib=True, edit=None):
    i, w, o = setup(base)
    if edit:
        edit(i, w, o)
    for k, args in enumerate(
        [
            ["--input", i, "--output", o],
            [],
            [],
            ["--review-overlay", w / "review_overlay.json"],
            [],
            ["--append-missing-claims"],
            [],
        ]
    ):
        call(w, k, *args, stdlib=stdlib)
        if k == 3:
            call(w, 3, "--rollback-verify", stdlib=stdlib)
    r = load(w / "gate_report.json")
    require(r["passed"] == list(range(1, 9)), "gates")
    return load(o / "result.json"), w, o


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stdlib-only", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="comparison demo ") as tmp:
        result, w, o = demo(Path(tmp).resolve(), a.stdlib_only)
        require(result["status"] == "complete", "unexpected partial")
        print(
            dump(
                dict(
                    example="synthetic",
                    status=result["status"],
                    gates=8,
                    rollback=load(w / "rollback_verification.json")["agreement_rate"],
                    core_sha256=result["core_sha256"],
                    medians=[t["statistics"]["median"] for t in result["comparable_subsets"]],
                )
            )
        )


if __name__ == "__main__":
    run(main)
