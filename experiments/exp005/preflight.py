"""Validate private EXP-005 packages and offline Docker receipts without running code."""
from collections import Counter
import argparse
import csv
import hashlib
import json
if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)

from pathlib import Path
import sys

from synapse_core.common import get_repo_root

BASE = get_repo_root()
TABLES = BASE / "benchmarks" / "exp005"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def records(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, strict=True))


def digest(folder):
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*"), key=lambda item: item.as_posix()):
        require(not p.is_symlink(), "Unexpected symlink")
        if p.is_file():
            h.update(p.relative_to(folder).as_posix().encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def schedule(tasks, blocks):
    slots = {f"R{i}-S{j}" for i in range(1, 4) for j in range(1, 5)}
    require(len(tasks) == 12 and {r["scenario_id"] for r in tasks} == slots, "Bad scenario roster")
    require([r["pair_index"] for r in blocks] == list(map(str, range(1, 25))), "Bad pair sequence")
    orders = Counter()
    by_id = {}
    for r in blocks:
        sid, layer, first = r["scenario_id"], r["model_layer"], r["first_arm"]
        require(sid in slots and r["repo_slot"] == sid[:2], "Unknown pair")
        require(layer in ("cloud", "local") and (sid, layer) not in by_id, "Duplicate layer")
        require({first, r["second_arm"]} == {"A", "B"} and r["stages_per_arm"] == "2", "Bad arm")
        orders[layer, sid[:2], first] += 1
        by_id[sid, layer] = first
    require(set(orders.values()) == {2} and len(orders) == 12, "Unbalanced orders")
    require(all(by_id[s, "local"] != by_id[s, "cloud"] for s in slots), "Missing reversal")


def verify_receipt(record, row, meta, version):
    sid = row["scenario_id"]
    require(record["image"] == row["image_digest"] and
            record["private_digest"] == row["private_eval_digest"] and
            record["public_digest"] == meta["public_sha256"], f"{sid}: stale receipt")
    cases = record["cases"]
    require(record["ok"] is True and record["code"] == int(version != 2), f"{sid}: failed control")
    upstream = [v for k, v in cases.items() if k.startswith("tests/")]
    require("PASSED" in upstream and set(upstream) <= {"PASSED", "SKIPPED", "XFAIL"}, f"{sid}: regression")
    for stage in range(1, 2 if version == 0 else 3):
        for group, count in (("public", 1), ("hidden", 2)):
            results = [v for k, v in cases.items() if k.startswith(f"test_{group}_{stage}.py::")]
            require(len(results) == count and set(results) <= {"PASSED", "FAILED"}, f"{sid}: missing tests")
            require(("FAILED" in results) == (stage > version), f"{sid}: ineffective or broken probe")
    return Counter(upstream)


def verify(root):
    tasks = records(TABLES / "tasks.csv")
    blocks = records(TABLES / "blocks.csv")
    schedule(tasks, blocks)
    frozen = records(root / "tasks.private.csv")
    require(len(frozen) == 12 and len({r["change_ref"] for r in frozen}) == 12, "Duplicate change")
    require(len({r["image_digest"] for r in frozen}) == 1, "Mixed images")
    repos = {}
    totals = Counter()
    for t, row in zip(tasks, frozen):
        sid = t["scenario_id"]
        require(all(t[k] == row[k] for k in ("scenario_id", "repo_slot", "change_type", "repo_ref",
                                              "private_eval_digest", "image_digest")), f"{sid}: binding")
        require(sid[:2] == t["repo_slot"] and row["status"] == t["status"] == "prepared", "Unprepared")
        public, private = root / "public" / sid, root / "private" / sid
        meta = json.loads((private / "manifest.json").read_bytes())
        require(meta["base"] == row["base_sha"] and meta["commit"] == row["change_ref"], f"{sid}: source")
        require(row["repo_ref"] == "https://github.com/" + meta["repo"], "Source mismatch")
        require(repos.setdefault(sid[:2], meta["repo"]) == meta["repo"], "Mixed repo")
        require(digest(public) == meta["public_sha256"] and digest(private) == row["private_eval_digest"],
                f"{sid}: package changed")
        allowed = json.loads((public / "allowed.json").read_bytes())
        require(allowed == meta["allowed"] and allowed and all(
            name.startswith("src/") and (public / name).is_file()
            and (public / name).resolve().is_relative_to((public / "src").resolve())
            for name in allowed), f"{sid}: invalid edit scope")
        require({p.name for p in public.iterdir()} ==
                {"TASK.md", "allowed.json", "src", "tests", meta["license"], "test_public_1.py"},
                f"{sid}: unexpected public payload")
        for version in (0, 1, 2):
            for run in ((1,) if version == 0 else (1, 3)):
                def receipt(index):
                    return json.loads((root / "checks" / f"{sid}-v{version}-{index}.json").read_bytes())
                first = receipt(run)
                require(first == receipt(run + 1), f"{sid}: unstable result")
                counts = verify_receipt(first, row, meta, version)
                if version == 2 and run == 1:
                    totals.update(counts)
    require(len(set(repos.values())) == 3, "Need three distinct repos")
    return dict(packages=12, pairs=24, workflows=48, stages=96, docker_receipts=120,
                final_baseline_regressions=dict(totals), custom_public=24, custom_hidden=48,
                status="prepared", model_runs=0, ready_for_live=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=BASE / ".synapse" / "exp005")
    args = parser.parse_args()
    try:
        print(json.dumps(verify(args.root), indent=2))
    except (OSError, KeyError, TypeError, ValueError, csv.Error) as exc:
        print(f"EXP-005 preflight failed: {exc}", file=sys.stderr)
        sys.exit(2)
