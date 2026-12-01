"""Freeze paired SecPRBench cohorts and generate subscription-only harness configurations."""
import argparse
import hashlib
import json
from pathlib import Path

RELEASE = "b05050d1a67d2f45bf9a6a649432ef8d34d7b8d7"
PILOT_SHA = "1261702185d7a1a197f1ea82856fc6c9db575b4f73f38018ba5940faec8a1db4"
ROSTER_SHA = "111810724f6cb3b0c80798411726224e0ee7f100f1cd66646576f83203b75aa3"
DEV = ("curl", "ffmpeg", "freetype", "openssl", "sqlite", "v8", "wasmtime")
HOLDOUT = ("firefox", "redis")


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
    args = parser.parse_args()
    roster, splits = freeze(args.roster.read_bytes())
    args.out.mkdir(parents=True, exist_ok=False)
    for name, rows in splits.items():
        data = dict(roster, name="assay-security-v1-" + name, target_pairs=len(rows), entries=rows)
        (args.out / f"{name}.json").write_text(json.dumps(data, sort_keys=True) + "\n")
    # Upstream selects the subscription credential mount by the internal harness name.
    # Keep that name and distinguish experiments by command, image ID and prediction model.
    for profile in ("basic", "native-width", "max-width"):
        spec = dict(name="codex", image="assay-secprbench:6b932215-v2",
                    command=["/opt/assay-python/bin/python3.12", "-I", "/opt/assay/adapter.py",
                             "--input", "{input}", "--output", "{output}", "--model", "{model}", "--profile", profile],
                    timeout_seconds=360, writable_workspace=False, converter="identity",
                    output_path="/out/findings.json")
        (args.out / f"{profile}.yaml").write_text(json.dumps({"harness": spec}, indent=2) + "\n")
    backend = dict(name="assay-sol62", model="gpt-6.2-sol", egress_hosts=["chatgpt.com", "auth.openai.com"])
    (args.out / "backend.yaml").write_text(json.dumps(backend, indent=2) + "\n")
    print(", ".join(f"{name}={len(rows)} pairs" for name, rows in splits.items()))


if __name__ == "__main__":
    main()
