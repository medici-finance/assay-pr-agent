"""Freeze paired SecPRBench cohorts and generate subscription-only harness configurations."""
import argparse
import hashlib
import json
from pathlib import Path
import re

RELEASE = "b05050d1a67d2f45bf9a6a649432ef8d34d7b8d7"
PILOT_SHA = "1261702185d7a1a197f1ea82856fc6c9db575b4f73f38018ba5940faec8a1db4"
ROSTER_SHA = "111810724f6cb3b0c80798411726224e0ee7f100f1cd66646576f83203b75aa3"
DEV = ("curl", "ffmpeg", "freetype", "openssl", "sqlite", "v8", "wasmtime")
HOLDOUT = ("firefox", "redis")
PROFILES = ("basic", "native-width", "max-width")
IMAGE = "assay-secprbench:6b932215-v2"
BACKEND = dict(name="assay-sol62", model="gpt-6.2-sol", egress_hosts=["chatgpt.com", "auth.openai.com"])


def read_pin(path):
    if path is None:
        return None
    pin = json.loads(path.read_bytes())
    revision = pin.get("commit") if isinstance(pin, dict) else None
    if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("invalid Assay commit")
    if "tag" not in pin or (pin["tag"] is not None and not isinstance(pin["tag"], str)):
        raise ValueError("invalid Assay tag")
    return pin


def harness_spec(profile, pin=None):
    """The frozen harness configuration for one profile, as written to PROFILE.yaml."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile}")
    # Upstream selects the subscription credential mount by the internal harness name.
    # Keep that name and distinguish experiments by command, image ID and prediction model.
    image = IMAGE
    command = ["/opt/assay-python/bin/python3.12", "-I", "/opt/assay/adapter.py",
               "--input", "{input}", "--output", "{output}", "--model", "{model}", "--profile", profile]
    if pin is not None:
        revision = pin["commit"]
        if pin["tag"] is not None:
            image = "assay-secprbench:" + revision
        command.extend(("--expected-revision", revision))
    return dict(name="codex", image=image, command=command,
                timeout_seconds=360, writable_workspace=False, converter="identity",
                output_path="/out/findings.json")


def bind_manifest(manifest, roster):
    """Require each manifest assignment and task record to be its own frozen roster entry, once each."""
    arms = {row[arm]["task_id"]: dict(project=row["project"], bug_id=row["bug_id"], task_type=arm,
                                       task_sha256=row[arm]["sha256"])
            for row in roster["entries"] for arm in ("buggy", "benign")}
    assigned = [record.get("task_id") for record in manifest["assignments"]]
    recorded = [record.get("task_id") for record in manifest["tasks"]]
    if (not all(isinstance(task, str) for task in (*assigned, *recorded))
            or sorted(assigned) != sorted(arms) or len(set(recorded)) != len(recorded)):
        raise ValueError("manifest assignments are not the frozen roster")
    for record in (*manifest["assignments"], *manifest["tasks"]):
        expected = arms.get(record.get("task_id"))
        if expected is None or any(record.get(key) != value for key, value in expected.items()):
            raise ValueError(f"task {record.get('task_id')!r} does not match its frozen roster entry")


def freeze(raw):
    if hashlib.sha256(raw).hexdigest() != ROSTER_SHA:
        raise ValueError("expected the pinned SecPRBench 265-pair release roster")
    roster = json.loads(raw)
    groups = {family: [] for family in (*DEV, *HOLDOUT)}
    for row in roster["entries"]:
        groups[row["project"]].append(row)
    for family, rows in groups.items():
        rows.sort(key=lambda r: hashlib.sha256(f"assay-security-v1/{family}/{r['bug_id']}".encode()).digest())
    pilot = [row for family in DEV for row in groups[family][:2]]
    return roster, {"smoke": groups["curl"][:1], "pilot": pilot,
                    "dev": [row for family in DEV for row in groups[family]],
                    "holdout": [row for family in HOLDOUT for row in groups[family]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--pin", type=Path)
    args = parser.parse_args()
    pin = read_pin(args.pin)
    roster, splits = freeze(args.roster.read_bytes())
    args.out.mkdir(parents=True, exist_ok=False)
    for name, rows in splits.items():
        data = dict(roster, name="assay-security-v1-" + name, target_pairs=len(rows), entries=rows)
        (args.out / f"{name}.json").write_text(json.dumps(data, sort_keys=True) + "\n")
    for profile in PROFILES:
        (args.out / f"{profile}.yaml").write_text(json.dumps({"harness": harness_spec(profile, pin)}, indent=2) + "\n")
    (args.out / "backend.yaml").write_text(json.dumps(BACKEND, indent=2) + "\n")
    print(", ".join(f"{name}={len(rows)} pairs" for name, rows in splits.items()))


if __name__ == "__main__":
    main()
