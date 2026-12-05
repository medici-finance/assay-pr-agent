"""Advisory Python type check of `src/` with the pinned ty (pyproject.toml, the `dev` group).

Run from the repository root, so ty reads the project's configuration and the locked environment:

    uv run --frozen --python 3.12 python ci/ty_check.py

Diagnostics never fail the check while it is a pilot. What ty reports is compared with
`ci/ty-baseline.txt`, the diagnostics known on `main`, so the output names what a change added;
a new diagnostic is also a GitHub annotation. A run that could not check does fail: ty's exit
code 2 (invalid options, configuration or I/O) and 101 (internal error), output this script
cannot read, or a missing ty. To accept what ty reports, after reading it, write the baseline:

    uv run --frozen --python 3.12 python ci/ty_check.py --update-baseline
"""
import argparse
import collections
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "ci" / "ty-baseline.txt"
DIAGNOSTIC = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<column>\d+): "
                        r"(?P<severity>error|warning)\[(?P<rule>[a-z-]+)\] (?P<message>.*)$")
COUNTED = re.compile(r"^Found (\d+) diagnostics?$")
FAILED = 2  # ty's own code for a run that could not check.


def ty_command(override):
    """The pinned ty beside the interpreter that runs this script, or the one named."""
    if override:
        return override
    beside = Path(sys.executable).with_name("ty")
    if beside.is_file():
        return str(beside)
    return shutil.which("ty")


def run(command, *arguments):
    return subprocess.run([command, *arguments], cwd=ROOT, capture_output=True, text=True)


def parse(output):
    """The diagnostics of a concise report and the count ty gives them, or None when the report cannot be
    read: a line that is neither a diagnostic nor the summary ty ends a report with."""
    found, count, complete = [], 0, False
    for line in output.splitlines():
        if line == "All checks passed!":
            complete = True
            continue
        counted = COUNTED.match(line)
        if counted:
            count, complete = int(counted[1]), True
            continue
        if not DIAGNOSTIC.match(line):
            return None
        found.append(line)
    return (found, count) if complete else None


def key(diagnostic):
    """What the baseline keeps: a diagnostic without its position, which edits move."""
    match = DIAGNOSTIC.match(diagnostic)
    return "%s: %s[%s] %s" % (match["path"], match["severity"], match["rule"], match["message"])


def annotation(diagnostic):
    match = DIAGNOSTIC.match(diagnostic)
    escape = lambda text: text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return ("::warning file=%s,line=%s,col=%s,title=%s::%s" % (
        escape(match["path"]), match["line"], match["column"],
        escape("ty %s[%s]" % (match["severity"], match["rule"])), escape(match["message"])))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--update-baseline", action="store_true",
                        help="write what ty reports as the new baseline")
    parser.add_argument("--ty", help="the ty binary to run (default: the one beside this interpreter)")
    parser.add_argument("--baseline", default=str(BASELINE),
                        help="the known diagnostics (default: ci/ty-baseline.txt)")
    arguments = parser.parse_args(argv)
    baseline = Path(arguments.baseline)
    command = ty_command(arguments.ty)
    if not command:
        print("ty is not installed beside this interpreter; run this through "
              "`uv run --frozen --python 3.12 python ci/ty_check.py`.", file=sys.stderr)
        return FAILED
    try:
        version = run(command, "--version")
        report = run(command, "check", "--output-format", "concise", "--no-progress", "--color", "never")
    except OSError as error:
        print("ty could not be run: %s. This is not a type diagnostic." % error, file=sys.stderr)
        return FAILED
    versioned = version.returncode == 0 and version.stdout.startswith("ty ")
    parsed = parse(report.stdout) if versioned and report.returncode in (0, 1) else None
    if parsed is None:
        # The baseline is read from ty's concise report, so no other format may feed it.
        print("ty did not complete a check (version exit %d, check exit %d): its binary, configuration, "
              "environment or output is unusable. This is not a type diagnostic."
              % (version.returncode, report.returncode), file=sys.stderr)
        sys.stderr.write(version.stderr + version.stdout + report.stderr + report.stdout)
        return FAILED
    diagnostics, counted = parsed
    if counted is not None and counted != len(diagnostics):
        print("ty reported %d diagnostics but its listing has %d; the output cannot be read."
              % (counted, len(diagnostics)), file=sys.stderr)
        return FAILED
    current = collections.Counter(key(line) for line in diagnostics)
    known = collections.Counter()
    if baseline.is_file():
        known = collections.Counter(line for line in baseline.read_text().splitlines()
                                    if line.strip() and not line.startswith("#"))
    where = baseline.relative_to(ROOT) if baseline.is_relative_to(ROOT) else baseline
    added = current - known
    resolved = known - current
    errors = sum(": error[" in line for line in diagnostics)
    label = version.stdout.strip() or command
    print("%s: %d diagnostics (%d errors, %d warnings); %d new, %d resolved, %d in %s." % (
        label, len(diagnostics), errors, len(diagnostics) - errors, sum(added.values()),
        sum(resolved.values()), sum((current & known).values()), where))
    if added:
        print("\nNew diagnostics, not in the baseline:")
        for line in diagnostics:
            if added[key(line)]:
                added[key(line)] -= 1
                print("  " + line)
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    print(annotation(line))
        print("\nRead each one: fix the code, or, when the code is right and ty cannot tell, add it to "
              "the baseline with `--update-baseline` in the same change.")
    if resolved:
        print("\nNo longer reported; drop them from the baseline with `--update-baseline`:")
        for entry, times in sorted(resolved.items()):
            for _ in range(times):
                print("  " + entry)
    if arguments.update_baseline:
        baseline.write_text("# ty diagnostics known on main, as `ci/ty_check.py --update-baseline` "
                            "writes them: one per line, without positions.\n"
                            + "".join(entry + "\n" for entry in sorted(current.elements())))
        print("\nBaseline written: %d entries." % sum(current.values()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
