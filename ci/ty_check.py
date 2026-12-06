"""Advisory Python type check of `src/` with the pinned ty (pyproject.toml, the `dev` group).

Run from the repository root, so ty reads the project's configuration and the locked environment:

    uv run --frozen --python 3.12 python ci/ty_check.py

Diagnostics never fail the check while it is a pilot. What ty reports is compared with
`ci/ty-baseline.txt`, the diagnostics known on `main`, so the output names what a change added;
a new diagnostic is also a GitHub annotation. The baseline keeps no positions, so a change that
removes one occurrence of a diagnostic and adds another of the same kind in the same file is not
told apart. It also keeps how many Python files the configuration named, so a change that narrows
what ty checks is said beside the diagnostics it lists as no longer reported. A run that could
not check does fail: ty's exit
code 2 (invalid options, configuration or I/O) and 101 (internal error), a ty that does not
finish, output this script cannot read, a run that also wrote to its error output, or a missing
ty. To accept what ty reports, after reading it, write the baseline:

    uv run --frozen --python 3.12 python ci/ty_check.py --update-baseline
"""
import argparse
import collections
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import tomllib
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "ci" / "ty-baseline.txt"
TIMEOUT = 120  # seconds for the ty check; the pinned one checks src/ in under one, and two of
# these fit inside the workflow job's limit, so a hang is reported here, not by the runner.
VERSION_TIMEOUT = 10  # seconds for `ty --version`, which only prints a line.
DRAIN = 5  # seconds to read what a stopped ty wrote: a process that left ty's session may still
# hold the pipes, and the check does not wait for that one.
FAILED = 2  # ty's own code for a run that could not check.
DIAGNOSTIC = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<column>\d+): "
                        r"(?P<severity>error|warning)\[(?P<rule>[a-z-]+)\] (?P<message>.*)$")
COUNTED = re.compile(r"^Found (\d+) diagnostics?$")
FILE_COUNT = re.compile(r"^# python files: (\d+)$")
PYTHON_EXTENSIONS = (".py", ".pyi")  # ty's own defaults
ENDED_BY = frozenset(number for number in (getattr(signal, name, None) for name in ("SIGINT", "SIGTERM", "SIGHUP"))
                     if number is not None)


def ty_command(override):
    """The pinned ty beside the interpreter that runs this script, or the one named.

    Never one found on `PATH`: it may be another version than the lock holds, and a baseline is
    only comparable with the ty that wrote it.
    """
    if override:
        return override
    beside = Path(sys.executable).with_name("ty.exe" if os.name == "nt" else "ty")
    return str(beside) if beside.is_file() else None


def decode(stream):
    """A run's output as text, with a CRLF ending a line made LF. Nothing else is translated, so a
    carriage return inside a diagnostic (ty quotes source text) stays in it."""
    return "" if stream is None else stream.decode("utf-8", errors="replace").replace("\r\n", "\n")


def stop(process):
    """Ends a run that ran out of time, with every process it started: ty runs in a session of its own,
    so its whole process group is signalled, and a process ty left behind does not outlive the check.
    Where there are no process groups, or the group is already gone, the process alone is signalled.
    Nothing is signalled once the process was waited for: its number may be another's by then."""
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (AttributeError, PermissionError, ProcessLookupError):
        process.kill()


def stop_on_termination():
    """A SIGTERM or SIGHUP ends the run this script started on the way out, as an interrupt does: ty is
    in a session of its own, so a signal sent to this script's group does not reach it. Returns the
    handlers that were there, to be put back; only those this thread could replace. A signal left
    ignored, as `nohup` leaves SIGHUP, stays ignored."""
    def leave(number, _frame):
        raise SystemExit(128 + number)
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None:
            try:
                if signal.getsignal(number) is signal.SIG_IGN:
                    continue
                previous[number] = signal.getsignal(number)
                signal.signal(number, leave)
            except ValueError:  # not the main thread: the signal keeps its action
                previous.pop(number, None)
    return previous


def restore_handlers(previous):
    for number, handler in previous.items():
        signal.signal(number, handler)


def mask(how, signals):
    """Sets this thread's signal mask (`how`, the name of a SIG_ constant) and returns the one it
    replaces, or None where the mask cannot be read or set: not POSIX, or not the main thread."""
    if not hasattr(signal, "pthread_sigmask"):  # before SIG_BLOCK is looked for: Windows has neither
        return None
    try:
        return signal.pthread_sigmask(getattr(signal, how), signals)
    except ValueError:  # not the main thread: signals are delivered as they arrive
        return None


def hold(ended_by):
    """Keeps the signals a run is ended by pending, in the main thread, and returns the mask as it
    was (None when nothing is held). A signal that arrives while ty starts would be acted on after
    the start returned and before there is a run to stop."""
    return mask("SIG_BLOCK", ended_by)


def unhold(before):
    """Puts back the mask `hold` returned, which delivers what was held; none when nothing was."""
    if before is not None:
        mask("SIG_SETMASK", before)


def run(command, *arguments, timeout=None):
    """Runs ty from the repository root, for at most `timeout` seconds (TIMEOUT when not given). What
    ty wrote before it ran out of time goes with the TimeoutExpired, as bytes. A run that is
    interrupted is stopped the same way as one that ran out of time: ty is in a session of its own,
    so the interrupt reached this script and not ty. The signals that end the run are held while ty
    starts, in the main thread, and this thread's mask is as the caller left it when this returns."""
    limit = TIMEOUT if timeout is None else timeout
    before = hold(ENDED_BY)
    try:
        # ty starts with the mask of whoever called, not the one that holds the signal: a SIGTERM
        # sent to ty alone is meant to end it.
        process = subprocess.Popen([command, *arguments], cwd=ROOT, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True,
                                   preexec_fn=None if before is None else partial(mask, "SIG_SETMASK", before))
    except BaseException:
        unhold(before)  # nothing runs that a signal would leave behind
        raise
    try:
        # Inside: a signal held since the start is delivered here, where the run is stopped on the way out.
        unhold(before)
        out, err = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        stop(process)
        try:
            out, err = process.communicate(timeout=DRAIN)
        except subprocess.TimeoutExpired as held_open:
            out, err = held_open.output, held_open.stderr
            process.wait()
        raise subprocess.TimeoutExpired(process.args, limit, output=out, stderr=err)
    except BaseException:
        stop(process)
        raise
    report = subprocess.CompletedProcess(process.args, process.returncode, out, err)
    report.stdout, report.stderr = decode(out), decode(err)
    return report


def lines(text):
    """What a run wrote, one entry per line. Only LF ends a line: a message that holds another kind of line
    break (ty quotes source text) stays one diagnostic instead of becoming an unreadable one."""
    return text.split("\n")[:-1] if text.endswith("\n") else text.split("\n")


def pinned_version():
    """The ty version pyproject.toml pins, or None when it does not pin exactly one: an entry of the `dev`
    group may also be a table that includes another group."""
    try:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        pins = [pin[1] for pin in (re.fullmatch(r"ty==(\d+\.\d+\.\d+)", entry) for entry in pyproject["dependency-groups"]["dev"]
                                   if isinstance(entry, str)) if pin]
    except (KeyError, TypeError):
        return None
    return pins[0] if len(pins) == 1 else None


def parse(output):
    """The diagnostics of a concise report and the count ty gives them, or None when the report cannot be
    read: a line that is neither a diagnostic nor the summary ty ends a report with."""
    found, count, complete = [], 0, False
    for line in lines(output):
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


def escape(text):
    """What a command's data holds: the runner reads `%`, a carriage return and a line break in it."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text):
    """What a command's property holds: the runner also ends a property at a comma or `::`, and reads
    `%2C` and `%3A` back as the characters."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def annotation(diagnostic):
    """The diagnostic as a workflow command with its place. The path is a property, so a comma or a
    colon in it is escaped; the message is the command's data, where neither means anything."""
    match = DIAGNOSTIC.match(diagnostic)
    return ("::warning file=%s,line=%s,col=%s,title=%s::%s" % (
        escape_property(match["path"]), match["line"], match["column"],
        escape("ty %s[%s]" % (match["severity"], match["rule"])), escape(match["message"])))


def annotation_without_place(diagnostic, new, total):
    """One warning for a diagnostic of which several occurrences are reported and some are known: the
    baseline keeps no positions, so which occurrence is new is not known and none gets a place."""
    match = DIAGNOSTIC.match(diagnostic)
    # The path goes in the message, not the title: a property cannot hold a comma or `::`.
    return ("::warning title=%s::%s: %s. %d of the %d occurrences in this file are new, and which is not "
            "known. The complete list is in the log." % (
                escape("ty %s[%s]" % (match["severity"], match["rule"])),
                escape(match["path"]), escape(match["message"]), new, total))


def plain(line):
    """A line of ty's output as this script prints it, with no workflow command left in it. The runner
    trims leading whitespace before it reads a `::` command, and reads `##[` wherever a line holds it,
    so indenting a line keeps nothing: the syntax is broken up with a backslash, as the runner does
    for its own markers. A carriage return is written out too: the runner ends a line at one, and
    what a stalled ty wrote is decoded without translating it into a line break."""
    stripped = line.lstrip()
    if stripped.startswith("::"):
        line = line[:len(line) - len(stripped)] + "\\::" + stripped[2:]
    return line.replace("\r", "\\r").replace("##[", "##\\[")


def show(*streams):
    """What ty wrote on a failed run, each line indented, and none of them a workflow command."""
    for stream in streams:
        for line in lines(stream):
            print("  " + plain(line), file=sys.stderr)


def read_baseline(baseline):
    """The known diagnostics, as what the script counts them: none when there is no baseline file.

    Raises OSError (or UnicodeDecodeError) when a baseline is there and cannot be read: a path that
    is not a regular file must not pass for an empty list, which would report everything as new.
    """
    try:
        details = baseline.lstat()  # the link itself: one that points at nothing is there, and no file
    except FileNotFoundError:
        return collections.Counter()
    except OSError as error:  # a parent that is a file, a loop of links
        raise OSError("%s cannot be read: %s" % (baseline, error.strerror))
    if not stat.S_ISREG(details.st_mode):
        raise OSError("%s is not a regular file" % baseline)
    # Read as bytes and decoded the way ty's report is, so an entry holds a carriage return the way
    # the report did; a CRLF ending still ends a line, as a checkout with autocrlf writes the file.
    return collections.Counter(line for line in lines(baseline.read_bytes().decode("utf-8-sig").replace("\r\n", "\n"))
                               if line.strip() and not line.startswith("#"))


def ty_configuration():
    """pyproject.toml's `[tool.ty]` table, or None when the file has none or cannot be read."""
    try:
        return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {}).get("ty")
    except (OSError, ValueError, AttributeError):
        return None


def included(configuration):
    """The paths ty's configuration names for the check, `[tool.ty.src].include` in pyproject.toml, as
    they are written. None when that is not known from here: a ty.toml, which this script does not
    read; another source table with an include of its own; anything under `src` but `include`, such
    as an `exclude`, which narrows the check the same way; or an include with a pattern in it."""
    if configuration is None or (ROOT / "ty.toml").exists():
        return None
    if set(configuration) - {"src", "environment"}:
        return None
    source = configuration.get("src")
    if not isinstance(source, dict) or set(source) - {"include"}:
        return None
    paths = source.get("include")
    if not isinstance(paths, list) or not paths or not all(
            isinstance(path, str) and path and not re.search(r"[*?!\[{]", path) for path in paths):
        return None
    return paths


def python_files(paths):
    """How many Python files are under the paths, without walking into a hidden directory (`.venv`,
    `.git`), so an environment under the root is not counted. This is this script's number and not ty's: ty
    reports none, checks a hidden directory unless it is one of its own defaults, and skips what an
    ignore file names. A number that differs from ty's by a stable amount still tells a change apart."""
    found = set()  # a path named twice, or nested in another one, is one file to ty and to here
    for path in paths:
        target = ROOT / path
        if target.is_dir():
            for directory, names, files in os.walk(target):
                names[:] = [name for name in names if not name.startswith(".")]
                found.update(Path(os.path.normpath(Path(directory, name)))
                            for name in files if name.endswith(PYTHON_EXTENSIONS))
        elif target.suffix in PYTHON_EXTENSIONS and target.is_file():
            found.add(Path(os.path.normpath(target)))
    return len(found)


def recorded_files(baseline):
    """How many Python files the baseline says the configuration named when it was written, or None
    when it does not say."""
    try:
        text = baseline.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")  # as read_baseline
        for line in lines(text):
            counted = FILE_COUNT.match(line)
            if counted:
                return int(counted[1])
    except (OSError, ValueError):
        return None
    return None


def write_baseline(baseline, current, files=None):
    """Writes the baseline, with how many Python files the configuration named (None: no count):
    False when the file cannot be written."""
    # Written to a file created beside the baseline under a name of its own and moved over it, so a
    # write that fails part way leaves the old one. The file is created new, never a name a change
    # could have committed as a link to something else.
    name, mask = None, os.umask(0)
    os.umask(mask)
    try:
        # The line ending is the file's, not the platform's: the baseline is committed from any system.
        with tempfile.NamedTemporaryFile(mode="w", dir=baseline.parent, prefix=baseline.name + ".",
                                         suffix=".new", delete=False, encoding="utf-8", newline="\n") as staging:
            name = staging.name
            staging.write("# ty diagnostics known on main, as `ci/ty_check.py --update-baseline` "
                          "writes them: one per line, without positions.\n"
                          + ("" if files is None else "# python files: %d\n" % files)
                          + "".join(entry + "\n" for entry in sorted(current.elements())))
        # A file created private, as the one it replaces was: readable by the umask's rule, not 0600.
        os.chmod(name, 0o666 & ~mask)
        os.replace(name, baseline)
    except OSError as error:
        if name is not None:
            try:
                os.unlink(name)
            except OSError:
                pass  # it cannot go now; the failure below is the report
        print("the baseline could not be written: %s. This is not a type diagnostic." % error, file=sys.stderr)
        return False
    return True


def main(argv=None):
    """The check, ended by SIGTERM or SIGHUP like an interrupt; a caller's own handlers are put back."""
    previous = stop_on_termination()
    try:
        return check(argv)
    finally:
        restore_handlers(previous)


def check(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--update-baseline", action="store_true",
                        help="write what ty reports as the new baseline")
    parser.add_argument("--ty", help="the ty binary to run (default: the one beside this interpreter)")
    parser.add_argument("--baseline", default=str(BASELINE),
                        help="the known diagnostics (default: ci/ty-baseline.txt)")
    arguments = parser.parse_args(argv)
    baseline = Path(arguments.baseline)
    command = ty_command(arguments.ty)
    if command and ("/" in command or "\\" in command):
        # A path, with either separator, is read from where the user is, not from the root ty runs in.
        command = str(Path(command).resolve())
    pinned = pinned_version()
    if pinned is None:
        print("pyproject.toml does not pin exactly one ty version in its `dev` dependency group, so no ty can "
              "be the one the baseline was written with. This is not a type diagnostic.", file=sys.stderr)
        return FAILED
    if not command:
        print("ty is not installed beside this interpreter, and nothing else is trusted to be the pinned "
              "one; run this through `uv run --frozen --python 3.12 python ci/ty_check.py`, or name the "
              "binary with --ty. This is not a type diagnostic.", file=sys.stderr)
        return FAILED
    try:
        known = read_baseline(baseline)
    except (OSError, ValueError) as error:
        print("the baseline could not be read: %s. This is not a type diagnostic." % error, file=sys.stderr)
        return FAILED
    try:
        version = run(command, "--version", timeout=min(TIMEOUT, VERSION_TIMEOUT))
    except OSError as error:
        print("ty could not be run: %s. This is not a type diagnostic." % error, file=sys.stderr)
        return FAILED
    except subprocess.TimeoutExpired as error:
        print("ty did not finish within %s seconds. This is not a type diagnostic." % error.timeout,
              file=sys.stderr)
        # What ty wrote before it stalled is bytes.
        show(*(decode(stream) for stream in (error.stdout, error.stderr) if stream))
        return FAILED
    # The first line of the version only: the rest of what ty wrote is not printed unindented.
    shown = (lines(version.stdout) or [""])[0].strip()
    # The version is printed where a runner reads workflow commands, so only ty's own line is
    # printed as it is: anything else is not echoed at column 0.
    named = plain(shown) if shown.startswith("ty ") else "a line that does not name ty"
    if version.returncode != 0:
        print("ty did not answer --version (exit %d): its binary is unusable. This is not a type diagnostic."
              % version.returncode, file=sys.stderr)
        show(version.stderr, version.stdout)
        return FAILED
    # The version is the second word; a build may end its line there or add a hash and a date.
    if shown.split()[:2] != ["ty", pinned]:
        print("%s is not the ty pyproject.toml pins (ty %s). A baseline is only comparable with the pinned one. "
              "This is not a type diagnostic." % (named, pinned), file=sys.stderr)
        return FAILED
    # The check runs only for the pinned ty. The baseline is read from ty's concise report, so no
    # other format may feed it.
    try:
        report = run(command, "check", "--output-format", "concise", "--no-progress", "--color", "never")
    except OSError as error:
        print("ty could not be run: %s. This is not a type diagnostic." % error, file=sys.stderr)
        return FAILED
    except subprocess.TimeoutExpired as error:
        print("ty did not finish within %s seconds. This is not a type diagnostic." % error.timeout,
              file=sys.stderr)
        show(*(decode(stream) for stream in (error.stdout, error.stderr) if stream))
        return FAILED
    parsed = parse(report.stdout) if report.returncode in (0, 1) else None
    if parsed is None:
        print("ty did not complete a check (exit %d): its binary, configuration, environment or output "
              "is unusable. This is not a type diagnostic." % report.returncode, file=sys.stderr)
        show(report.stderr, report.stdout)
        return FAILED
    diagnostics, counted = parsed
    if counted != len(diagnostics):
        print("ty reported %d diagnostics but its listing has %d; the output cannot be read."
              % (counted, len(diagnostics)), file=sys.stderr)
        return FAILED
    if report.stderr.strip():
        # What ty says outside its report, such as a file it could not read, means it did not check
        # everything: the report is compared with nothing, and no baseline is written from it. A
        # configuration that leaves ty no file to check is caught here: ty 1.2.0 then writes
        # `WARN No python files found under the given path(s)`, beside `All checks passed!` or beside a
        # report that holds only its own `warning[empty-include]`.
        print("ty wrote to its error output beside its report, so it did not check everything. This is "
              "not a type diagnostic.", file=sys.stderr)
        show(report.stderr)
        return FAILED
    current = collections.Counter(key(line) for line in diagnostics)
    paths = included(ty_configuration())
    files = None if paths is None else python_files(paths)
    recorded = recorded_files(baseline)
    if files is not None and recorded is not None and recorded != files:
        # A narrowed include takes the omitted files' diagnostics out of the report, and each of them
        # is listed below as no longer reported. The count is what tells that apart from progress.
        if files < recorded:
            print("\nThe configuration now names %d Python files; the baseline was written for %d. If the "
                  "`include` under `[tool.ty.src]` got narrower, the resolved list holds what it left out "
                  "beside any fix: the count cannot tell the two apart." % (files, recorded))
        else:
            # A net change: added files can hide a path the configuration no longer names.
            print("\nThe configuration names %d Python files; the baseline was written for %d. That is a net "
                  "change: read the resolved list for a path the configuration no longer names. "
                  "`--update-baseline` writes the new count with the next baseline." % (files, recorded))
    added = current - known
    resolved = known - current
    errors = sum(DIAGNOSTIC.match(line)["severity"] == "error" for line in diagnostics)
    where = baseline.relative_to(ROOT) if baseline.is_relative_to(ROOT) else baseline
    print("%s: %d diagnostics (%d errors, %d warnings); %d new, %d resolved, %d in %s." % (
        named, len(diagnostics), errors, len(diagnostics) - errors, sum(added.values()),
        sum(resolved.values()), sum((current & known).values()), where))
    if added:
        print("\nNew diagnostics, not in the baseline:")
        actions = os.environ.get("GITHUB_ACTIONS") == "true"
        occurrences = collections.defaultdict(list)
        for line in diagnostics:
            occurrences[key(line)].append(line)
        for line in diagnostics:
            kind = key(line)
            if not added[kind]:
                continue
            if known[kind]:
                # Some occurrences are known and the baseline keeps no positions, so which one is new is
                # not known: none of them is given a place, and all are listed.
                print("  %s  (%d of the %d occurrences below are new; which is not known)"
                      % (plain(kind), added[kind], len(occurrences[kind])))
                for other in occurrences[kind]:
                    print("  " + plain(other))
                added[kind] = 0
                if actions:
                    print(annotation_without_place(line, current[kind] - known[kind], len(occurrences[kind])))
                continue
            added[kind] -= 1
            print("  " + plain(line))
            if actions:
                print(annotation(line))
        print("\nRead each one: fix the code, or, when the code is right and ty cannot tell, add it to "
              "the baseline with `--update-baseline` in the same change.")
        if actions:
            print("GitHub shows only some of these as annotations; this list is the complete one.")
    if resolved:
        print("\nNo longer reported; drop them from the baseline with `--update-baseline`:")
        for entry, times in sorted(resolved.items()):
            for _ in range(times):
                print("  " + plain(entry))
    if arguments.update_baseline:
        if not diagnostics and sum(known.values()):
            # A check that quietly stopped reading src/ must not empty the baseline.
            print("\nThe baseline was not written: ty reports nothing while the baseline holds %d. Check that "
                  "ty still reads src/ (the `[tool.ty]` configuration); empty the file by hand only once "
                  "that is certain. This is not a type diagnostic." % sum(known.values()), file=sys.stderr)
            return FAILED
        if not write_baseline(baseline, current, files):
            return FAILED
        print("\nBaseline written: %d entries." % sum(current.values()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
