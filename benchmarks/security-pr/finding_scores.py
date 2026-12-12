"""Score one frozen run against a separately adjudicated pooled defect register."""
import argparse
import hashlib
import json
from pathlib import Path


def digest(prediction):
    return hashlib.sha256(json.dumps(prediction, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def score(run, register):
    manifest = json.loads((run / "manifest.json").read_bytes())
    tasks = register["tasks"]
    assigned = {(r["project"], r["task_id"]) for r in manifest["assignments"]}
    labels = {(r["project"], r["task_id"]): r for r in tasks}
    if (not assigned or len(assigned) != len(manifest["assignments"]) or len(labels) != len(tasks)
            or set(labels) != assigned or register["roster_sha256"] != manifest["roster_sha256"]):
        raise ValueError("register must cover the exact frozen cohort")
    results = {(r["project"], r["task_id"]): r for r in manifest["tasks"]}
    if results.keys() != assigned or len(results) != len(manifest["tasks"]):
        raise ValueError("wait until all assigned tasks have a terminal record")
    tp = fp = fn = failed = 0
    benign_tasks = scored_benign_tasks = benign_fp_tasks = 0
    for key, label in labels.items():
        refs = set(label["defects"])
        if len(refs) != len(label["defects"]) or any(not isinstance(ref, str) or not ref for ref in refs):
            raise ValueError("invalid adjudicated defect register")
        benign = not refs
        benign_tasks += benign
        found = set()
        record = results[key]
        if record["status"] in ("succeeded", "completed", "success"):
            path = run / record["output_dir"] / "findings.json"
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != record["findings_sha256"]:
                raise ValueError("prediction has changed since the run")
            fp_before = fp
            for prediction_id in {digest(p) for p in json.loads(raw)["predictions"]}:
                verdict = label["verdicts"][prediction_id]  # Missing labels must fail.
                if verdict is None:
                    fp += 1
                elif verdict not in refs:
                    raise ValueError("verdict refers to unknown defect")
                else:
                    found.add(verdict)
            if benign:
                scored_benign_tasks += 1
                benign_fp_tasks += fp > fp_before
        elif record["status"] in ("failed", "cancelled"):
            failed += 1
        else:
            raise ValueError(f"unexpected task status: {record['status']}")
        tp += len(found)
        fn += len(refs - found)
    return dict(tp=tp, fp=fp, fn=fn, failed_tasks=failed, precision=tp / (tp+fp) if tp+fp else None,
                recall=tp / (tp+fn) if tp+fn else None, f1=2*tp / (2*tp+fp+fn) if 2*tp+fp+fn else None,
                benign_tasks=benign_tasks, benign_fp_tasks=benign_fp_tasks,
                benign_fp_task_rate=benign_fp_tasks / scored_benign_tasks if scored_benign_tasks else None)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run", type=Path)
    ap.add_argument("register", type=Path)
    args = ap.parse_args()
    print(json.dumps(score(args.run.resolve(), json.loads(args.register.read_bytes())), indent=2))
