"""Name the run's reviewer, publish its results and normalize findings for the ReviewBench matcher."""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

# A run staged before reviewer.json existed reviewed with Codex Sol on a ChatGPT subscription.
DEFAULT_REVIEWER = {"provider": "codex", "model": "gpt-6.2-sol"}
# The provider CLI behind each provider, with the login each one needs.
REVIEWERS = {"codex": "Codex CLI", "claude": "Claude Code"}
# The tiers a review is published under, and so the folders a run is read for the reviews in it.
TIERS = ("regular", "mid", "max")
# A model ID reaches the agent name, a receipt and a state directory.
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,79}")
# What a login check or a review keeps from the operator's environment. No forge token or other
# setting is passed: the review could not reach a forge even if a code path tried. Each provider's
# configuration directory is kept, as that is where its login is. `USER` is kept too: Claude Code
# reads it to find the Keychain item its login is kept in, and without it the CLI reports no login.
KEPT = ("PATH", "LANG", "LC_ALL", "HOME", "USER", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")
# Where each provider keeps its login. A login check and the review it precedes do not run in one
# directory: the review changes into its checkout before its provider CLI is given its environment.
# Neither CLI reads `~` as the home directory: Claude Code keeps a directory of that name where it
# runs, and Codex looks for one there. So each directory is resolved once, where it is first read:
# against the home directory where it is named with `~`, and against the working directory otherwise.
# It is passed on as that absolute path.
DIRECTORIES = ("CODEX_HOME", "CLAUDE_CONFIG_DIR")
# The prompt limit a run's preparation froze before its first review, where it froze one. The runner
# reads it once at startup and gives it to each review after the reviewer.
LIMIT = "prompt-limit.json"
# What the runner of a run gives a review in place of a limit where the run froze none when the runner
# started. A review started by hand with it that then finds a limit file in the run is refused: the
# run's reviews would not all run within one limit.
NO_LIMIT = "none"
# The word the runner of a run gives after the limit, which says the limit is the run's own as the runner
# read it once at startup. A review given it keeps that limit whatever the file says by then, so that a
# file removed, changed or added while the run goes on ends no review of that run; the run's tie holds
# the review to it, as it holds every review. A review started by hand gives no such word, and reads the
# file as it stands.
FROZEN = "frozen"
# Where a run's tie, a review or a receipt does not say a prompt limit. None says that the review runs
# within the limit the pinned package reads from its own settings, so another mark is needed for a tie
# from before ties carried the limit, a review that does not say, and a receipt from before the limit
# was recorded.
UNSAID = object()


def validate_reviewer(value):
    """Check a reviewer description and return it."""
    if (not isinstance(value, dict) or set(value) != {"provider", "model"}
            or not isinstance(value["provider"], str) or value["provider"] not in REVIEWERS
            or not isinstance(value["model"], str) or not MODEL.fullmatch(value["model"])):
        raise ValueError("reviewer.json must hold a provider (codex or claude) and a plain model ID")
    return dict(value)


class Unreadable(ValueError):
    """A file a run is configured by that is there and cannot be read, as a directory of its name
    is. Its message names the file and says why, so a runner ends with it as it ends with a file
    that is not what it should be."""


def read_setting(path, absent):
    """The text of a file a run is configured by, or `absent` where the run holds none. One that is
    there and cannot be read is refused with the system's reason, for the runner and a review to
    say in one sentence."""
    try:
        return path.read_text()
    except FileNotFoundError:
        return absent
    except OSError as error:
        raise Unreadable(f"{path.name} in this run cannot be read ({error.strerror or error})") from None


def load_reviewer(root):
    """The reviewer a run uses: its reviewer.json, or the historical default. One that is there
    to be found and gone when it is read is no choice, as one that was never written."""
    saved = read_setting(Path(root) / "reviewer.json", None)
    return validate_reviewer(DEFAULT_REVIEWER if saved is None else json.loads(saved))


def limit_argument(value):
    """Check a prompt limit as the text a review's command line carries it in, and return it: a whole
    number of tokens, one at the least, as the pinned package takes it."""
    if not isinstance(value, str) or not (value.isascii() and value.isdigit()) or int(value) < 1:
        raise ValueError("a prompt limit is a whole number of tokens, one at the least")
    return value


def frozen_limit(value):
    """What a run's preparation writes to freeze the prompt limit its operator named."""
    return {"max_input_tokens": int(limit_argument(value))}


def load_limit(root):
    """The prompt limit a run froze before its first review, as the text its reviews' command lines
    carry it in, or None where the run froze none, which leaves each review to the limit the pinned
    package reads from its own settings."""
    raw = read_setting(Path(root) / LIMIT, None)
    if raw is None:
        return None
    try:
        saved = json.loads(raw)
    except ValueError:
        saved = None
    limit = saved.get("max_input_tokens") if isinstance(saved, dict) else None
    # JSON `true` reads as an int in Python, and is no number of tokens.
    if not isinstance(saved, dict) or set(saved) != {"max_input_tokens"} or type(limit) is not int or limit < 1:
        raise ValueError(f"{LIMIT} in this run is not a prompt limit")
    return str(limit)


def kept_environment():
    """What a login check or a review keeps from the operator's environment. Each provider's
    configuration directory is resolved once, where it is first read, and is kept so in this
    process's environment, so that a later call from another directory, as a review's is, passes the
    same path."""
    env = {key: os.environ[key] for key in KEPT if key in os.environ}
    for key in DIRECTORIES:
        if env.get(key):
            named = os.path.expanduser(env[key])
            # A `~` that names no home directory is passed on as it was named.
            if not named.startswith("~"):
                env[key] = os.environ[key] = os.path.abspath(named)
    return env


def published_reviews(root):
    """The reviews already published in a run, as (provider, model, prompt limit, configured limit) for
    each: who wrote it, the limit its review was given, as `review.py` records it, and the limit the
    pinned package configured it with, as its report says; UNSAID for either where the receipt is from
    before it was recorded, or says nothing that is a limit."""
    written = set()
    for tier in TIERS:
        for candidate_path in sorted((Path(root) / tier / "findings").glob("*.json")):
            try:
                # The publication is read here too, so one that is truncated is named with its case.
                candidate = json.loads(candidate_path.read_text())
                # Each publication names the exact receipt it was scored from. What it names is
                # checked inside this block before any of it is used to build a path, so a damaged one
                # is named, not a traceback, and an attempt ID cannot reach outside its own directory.
                if "receipt_attempt" in candidate:
                    attempt = candidate["receipt_attempt"]
                    if not isinstance(attempt, str) or not re.fullmatch("[a-f0-9]{32}", attempt):
                        raise ValueError
                    receipt_path = Path(root) / tier / "attempts" / candidate_path.stem / (attempt + ".json")
                else:
                    receipt_path = Path(root) / tier / "receipts" / candidate_path.name
                raw = receipt_path.read_bytes()
                # The receipt a run is judged by is the one its findings were scored from.
                if digest(raw) != candidate["receipt_sha256"]:
                    raise ValueError
                report = json.loads(raw)
                benchmark = report["benchmark"]
                # The provider and the model are plain words in a receipt, and the prompt limit a whole
                # number of tokens or none, as a review is given one. Anything else is a damaged one,
                # named here as the others are.
                provider, model = benchmark["provider"], benchmark["model"]
                if not (isinstance(provider, str) and isinstance(model, str)):
                    raise ValueError
                limit = benchmark["prompt_limit"] if "prompt_limit" in benchmark else UNSAID
                if limit is not UNSAID and not (limit is None or type(limit) is int and limit >= 1):
                    raise ValueError
                # The limit the package configured the review with is a whole number of tokens, one at
                # the least. One that is not there, or is not one, says nothing: it refuses no review.
                base = report.get("base_input_tokens", UNSAID)
                if not (type(base) is int and base >= 1):
                    base = UNSAID
                written.add((provider, model, limit, base))
            except (OSError, ValueError, KeyError, TypeError):
                raise ValueError(f"the receipt of {candidate_path.stem} under {tier} is missing or is not the one its findings "
                                 "were scored from, so the reviewer that wrote it, and the limit it ran within, are unknown. "
                                 "Restore it, or remove that case's findings and attempts to review it again.") from None
    return written


def reviewers_so_far(root):
    """The provider CLIs and models that wrote the reviews already published in a run."""
    return {(provider, model) for provider, model, _, _ in published_reviews(root)}


def limits_so_far(root):
    """The prompt limits the reviews already published in a run were given, where their receipts say."""
    return {limit for _, _, limit, _ in published_reviews(root) if limit is not UNSAID}


def configured_so_far(root):
    """The limits the pinned package configured the reviews already published in a run with, where their
    receipts say."""
    return {base for _, _, _, base in published_reviews(root) if base is not UNSAID}


def runs_within(limit):
    """A prompt limit as a refusal names the one a review would run within."""
    return "the limit the pinned package reads from its own settings" if limit is None else f"{limit} tokens"


def written_within(limit):
    """A prompt limit as a refusal names the one a run's reviews were written within."""
    return "no prompt limit" if limit is None else f"a prompt limit of {limit} tokens"


def check_limit(root, limit):
    """Refuse a prompt limit other than the ones a run's published reviews ran within, as their
    receipts say. Where the review would run within a limit it was given, a receipt from before the
    limit was recorded, which says no limit its review was given, is judged by the limit the package
    configured its review with: that is the one it ran within. One given no limit is known to run
    within the package's own only once it has reviewed, and is held to the run's published reviews
    then (`check_configured`); until then only a review that was given a limit refuses it."""
    others = set()
    for _, _, written, base in published_reviews(root):
        if written is not UNSAID:
            if written != limit:
                others.add(written)
        elif limit is not None and base is not UNSAID and base != limit:
            others.add(base)
    others = sorted(others, key=lambda limit: (limit is not None, limit))
    if others:
        raise ValueError(f"this run's reviews were written within {' and '.join(written_within(other) for other in others)}, "
                         f"and this review would run within {runs_within(limit)}. "
                         "Prepare a new run directory for another limit.")


def check_configured(root, base):
    """Refuse, where the package says with what limit it configured a review that was given none, one
    that the reviews already published in the run were not configured with. A run that froze no limit
    reviews within the package's own, which is one limit for every review a runner starts, and may be
    another for one started by hand, in an environment that sets it or over a saved setup. A report or
    a receipt that says nothing that is a limit refuses no one."""
    if not (type(base) is int and base >= 1):
        return
    others = sorted(configured_so_far(root) - {base})
    if others:
        raise ValueError(f"this run's reviews were configured with {' and '.join(written_within(other) for other in others)}, "
                         f"and this review was configured with {runs_within(base)}. "
                         "Prepare a new run directory for another limit.")


def check_reviewer(root, reviewer):
    """Refuse a reviewer other than the one that wrote a run's published reviews."""
    wanted = (REVIEWERS[reviewer["provider"]], reviewer["model"])
    others = sorted(reviewers_so_far(root) - {wanted})
    if others:
        named = " and ".join(f"{provider} {model}" for provider, model in others)
        raise ValueError(f"this run's reviews were written by {named}, and its reviewer is now "
                         f"{REVIEWERS[reviewer['provider']]} {reviewer['model']}. "
                         "Prepare a new run directory for another reviewer.")


def check_run(root, reviewer, limit=UNSAID):
    """Refuse, reading only, a reviewer other than the one this run belongs to, and, where one is
    given, a prompt limit other than the one its reviews run within: its tie when it has one, else
    the reviews already published in it. A tie from before ties carried the limit names the reviewer
    and says nothing of the limit, so where one is given the run is judged by its published reviews,
    as the claim judges it."""
    tied = check_tie(root, reviewer, limit)
    if tied is False:
        # No tie, or one given back while it was being read: the run is judged by its published
        # reviews, as one that had none is.
        check_reviewer(root, reviewer)
        if limit is not UNSAID:
            check_limit(root, limit)
    elif tied is UNSAID and limit is not UNSAID:
        check_limit(root, limit)


# The file that ties a run to the first reviewer to start a review in it, and the lock a claimer
# holds while it claims, publishes or gives it back. The tie is claimed before any model work, so
# two reviews of one empty run cannot each be the first.
BOUND = "reviewer-bound.json"
CLAIM = "reviewer-bound.lock"
# How long a review ending waits for another review that holds the claim lock before it ends
# without giving up its count. The longest hold the rig makes reads every published receipt of a
# run; a holder that has not let the lock go in this time has stalled, and no request ends the wait.
CLAIM_WAIT = 30.0


def tied_message(bound, reviewer):
    return (f"this run is tied to {REVIEWERS[bound['provider']]} {bound['model']}, and its reviewer is now "
            f"{REVIEWERS[reviewer['provider']]} {reviewer['model']}. "
            "Prepare a new run directory for another reviewer.")


def tied_limit_message(tied, limit):
    first = "this run is tied to no prompt limit" if tied is None else f"this run is tied to a prompt limit of {tied} tokens"
    return f"{first}, and this review would run within {runs_within(limit)}. Prepare a new run directory for another limit."


def read_tie(path):
    """The reviewer a run is tied to, how many of its reviews are running, and the prompt limit it is
    tied to, as (reviewer, count, limit). The count is in the tie only while some are, and the limit
    only since ties carried one: UNSAID where this one does not."""
    try:
        value = json.loads(path.read_text())
        running = value.get("running", 0)
        reviewer = validate_reviewer({name: value[name] for name in ("provider", "model")})
        if type(running) is not int or running < 0:
            raise ValueError
        limit = value.get("limit", UNSAID)
        if limit is not UNSAID and not (limit is None or type(limit) is int and limit >= 1):
            raise ValueError
    except FileNotFoundError:
        # No tie, which the caller reads as none.
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Not a reviewer, as a directory of its name is.
        raise ValueError(f"{BOUND} in this run is not a reviewer. Restore it, or prepare a new run directory.") from None
    return reviewer, running, limit


def tie_value(bound, running, limit):
    """The tie as it is written: the count only while some review is running, and the limit only where
    the tie says one."""
    value = dict(bound)
    if running:
        value["running"] = running
    if limit is not UNSAID:
        value["limit"] = limit
    return value


def write_tie(path, value):
    """The tie is published whole or not at all, so an interruption leaves no partial claim to repair."""
    temporary = path.with_name("." + BOUND + ".pending")
    temporary.write_bytes(json_bytes(value))
    os.replace(temporary, path)


def take(claim, wait):
    """Take the claim lock, waiting no longer than `wait` seconds for the review that holds it.
    Returns whether it was taken."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


# Set once a review holds the claim lock, for the steps that write its claim. A request that comes
# before then is answered at once: nothing of this review's is claimed, and a holder that stalls
# must not make the wait for the lock one that cannot be ended. A request that comes in those
# steps is kept until the claim is accounted for.
holding = False


def bind_reviewer(root, reviewer, limit=UNSAID):
    """Tie a run to one reviewer, and where the review says one to one prompt limit, before a review
    starts in it, refuse to add another, and count the review among those of that reviewer running
    in it, for `end_review` to give back.

    The run's reviewer.json must still name that reviewer when the tie is claimed, whether the run
    is tied there or already was. A run directory that holds reviews from before it was tied is
    judged by those, and so is a tie from before ties carried the limit, which then says the limit
    of this review. Nothing is checked once the lock is given up: the claim is the last thing done
    under it, so nothing can refuse a review that has already been counted."""
    path = Path(root) / BOUND
    # One claimer at a time. The system releases the lock if a claimer is killed.
    global holding
    with (Path(root) / CLAIM).open("a") as claim:
        fcntl.flock(claim, fcntl.LOCK_EX)
        holding = True
        # reviewer.json is read again under the claim, in a tied run as in an untied one, so a choice
        # changed while this review was starting stops it.
        if load_reviewer(root) != reviewer:
            raise ValueError("reviewer.json changed while this review was starting, so its reviews would not all come "
                             "from one reviewer. Start the review again.")
        try:
            bound, running, tied = read_tie(path)
        except FileNotFoundError:
            # No tie, or one given back as it was read.
            bound = None
        if bound is None:
            # A run directory with reviews from before it was tied is judged by those, once.
            check_reviewer(root, reviewer)
            if limit is not UNSAID:
                check_limit(root, limit)
            bound, running, tied = reviewer, 0, limit
        else:
            if bound != reviewer:
                raise ValueError(tied_message(bound, reviewer))
            # A tie from before ties carried the limit is judged by the run's published reviews, once.
            if tied is UNSAID:
                if limit is not UNSAID:
                    check_limit(root, limit)
                tied = limit
            elif limit is not UNSAID and tied != limit:
                raise ValueError(tied_limit_message(tied, limit))
        write_tie(path, tie_value(bound, running + 1, tied))


def check_tie(root, reviewer, limit=UNSAID):
    """Refuse a reviewer other than the one a run is tied to, and, where one is given, a prompt limit
    other than the one it is tied to. Reads only; a run that is not tied, or whose tie is given back
    as it is read, passes, as does a tie from before ties carried the limit. Returns False where it
    found no tie, else the limit the tie carries, UNSAID where it is one from before ties carried
    the limit."""
    path = Path(root) / BOUND
    try:
        bound, _, tied = read_tie(path)
    except FileNotFoundError:
        return False
    if bound != reviewer:
        raise ValueError(tied_message(bound, reviewer))
    if limit is not UNSAID and tied is not UNSAID and tied != limit:
        raise ValueError(tied_limit_message(tied, limit))
    return tied


def publish_review(root, reviewer, directory, key, report, pr, agent, limit=UNSAID):
    """Record a review in a run that is still tied to its reviewer, and, where the review says one,
    to its prompt limit; and, where the review was given none, in one whose published reviews the
    package configured with the same limit as it. A review ties its run before it reviews, and its own
    claim keeps that tie from being given back, so a run without one here had it removed meanwhile: an
    untied run is judged by what it holds, and must not come to hold this. The claim lock is held from
    the check to the write: a tie taken by another reviewer, or tied to another limit, while this review
    was reviewing stops the publication too, and nothing is written. So does a review the package
    configured with another limit than the run's, which is known only once it has reviewed."""
    with (Path(root) / CLAIM).open("a") as claim:
        fcntl.flock(claim, fcntl.LOCK_EX)
        if check_tie(root, reviewer, limit) is False:
            raise ValueError(f"{BOUND} was removed while this review was reviewing, so the run is no longer tied to a "
                             "reviewer. Restore it, or prepare a new run directory.")
        if limit is None:
            check_configured(root, report.get("base_input_tokens", UNSAID))
        return record_review(directory, key, report, pr, agent)


def end_review(root, reviewer, published, wait=None):
    """Take account of a review that claimed its run's tie and has now ended.

    With `wait`, the claim lock is waited for no longer than that many seconds; the account is
    not given, and False is returned, when the review holding it has not let it go by then.

    One that published a review gives up its claim, and nothing else: no receipt is read. One that
    published nothing gives up its claim too; when it is the last of its reviewer's reviews running,
    and the run holds no published review, it gives the tie back as well, so a misspelt model can be
    corrected in reviewer.json and the run started again. While another of its reviewer's reviews is
    running the tie stays, so a review started in that time cannot take the run from it. A tie
    another reviewer holds is not touched, and one removed meanwhile is a claim already given back.
    A review killed outright never gives up its claim, and an unpublished run then keeps its tie."""
    path = Path(root) / BOUND
    if not path.exists():
        return
    with (Path(root) / CLAIM).open("a") as claim:
        if wait is None:
            fcntl.flock(claim, fcntl.LOCK_EX)
        elif not take(claim, wait):
            return False
        try:
            bound, running, tied = read_tie(path)
        except FileNotFoundError:
            # Removed as it was about to be read: an absent tie is a claim already given back.
            return
        except ValueError:
            # Not a reviewer: left as it is, for check_tie to name.
            return
        if bound != reviewer or running <= 0:
            return
        running -= 1
        if running or published:
            # The count is in the tie only while some are.
            write_tie(path, tie_value(bound, running, tied))
            return
        try:
            empty = not reviewers_so_far(root)
        except ValueError:
            # A published review whose receipt cannot be read: the run is not empty, and this is not
            # the place that says so. The count this review gave up is kept, so a later review that
            # fails is still the last.
            write_tie(path, tie_value(bound, 0, tied))
            return
        if empty:
            # One removed meanwhile is already given back.
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        else:
            write_tie(path, tie_value(bound, 0, tied))


# The requests that end a process where they find it, which a review turns into an interruption:
# the two a runner or a logout sends, and Ctrl-C. Left to itself the last would unwind the review
# from wherever it arrived, and so cut short the account of a claim it had just taken, or was
# about to give.
TERMINATIONS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


def give_account(root, reviewer, published):
    """Give a review's account of its run's tie with termination requests ignored while it is
    given, so a request that arrives as the account is written cannot cut it short and leave the
    count behind. Such a request is dropped, not deferred: the review is ending either way. The
    handlers found in place return afterwards.

    Another review that holds the claim lock is waited for no longer than `CLAIM_WAIT` seconds: a
    request cannot end the wait, as requests are ignored here, so the wait ends by itself.
    Returns whether the account was given, or was not owed: False when the wait ended first, in
    which case the review keeps its count and says so."""
    held = [(number, signal.signal(number, signal.SIG_IGN)) for number in TERMINATIONS]
    try:
        return end_review(root, reviewer, published, CLAIM_WAIT) is not False
    finally:
        for number, previous in held:
            signal.signal(number, previous)


def signed_in(provider, env):
    """The subscription the provider CLI is signed in with, or None when it is missing, cannot be
    read, or is signed in some other way than a subscription."""
    try:
        if provider == "codex":
            result = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, env=env, timeout=60)
            if result.returncode == 0 and "logged in using chatgpt" in (result.stdout + result.stderr).lower():
                return "ChatGPT subscription"
        elif provider == "claude":
            result = subprocess.run(["claude", "auth", "status", "--json"], capture_output=True, text=True, env=env,
                                    stdin=subprocess.DEVNULL, timeout=60)
        else:
            return None
    except (OSError, subprocess.TimeoutExpired):
        # The CLI is not installed, or did not answer.
        return None
    if provider == "claude":
        try:
            info = json.loads(result.stdout)
        except ValueError:
            return None
        # A run reviews on a subscription, never on a billed API key. Claude Code signs in from a
        # Claude.ai subscription, an API key, a Console account or a token in the environment, and
        # says which; only the first is one.
        # Both have to be said: that there is a login, and that it is a Claude.ai one. The CLI is
        # asked with the same environment a review gets, which leaves out an API key or a token in
        # the operator's environment, so it reports the login the review would run on.
        if result.returncode == 0 and isinstance(info, dict) and info.get("loggedIn") is True \
                and info.get("authMethod") == "claude.ai":
            return "Claude Code login (claude.ai)"
    return None


# A review takes a case, a tier and a checkout. The runner of a run adds the reviewer that run read
# at startup: the login is the provider CLI's own answer, asked by the review itself. A run that froze
# a prompt limit has every review of it run within that limit, in place of the one the pinned package
# would read from its own settings: the runner passes it, and a review started by hand, as one on the
# `mid` tier is, reads it where its command line does not carry it. A limit on the command line that is
# not the frozen one is refused, as is the runner's `none` where the run holds one by then. The runner
# ends with `frozen`, which says its limit is the run's own as it read it once at startup: a review
# given that keeps the limit whatever the file says by then, where one started by hand, which gives no
# such word, reads the file as it stands.
USAGE = "usage: review.py INDEX TIER REPO [PROVIDER MODEL [MAX_INPUT_TOKENS or none [frozen]]]"


def review_setup(root, arguments):
    """Everything a review reads before any model work and before its run is tied to a reviewer:
    its command line, its run's reviewer, its case, the prompt limit its run froze, and the provider's
    login. The limit is the frozen one, the one the command line gives where the run froze none, or
    None, which leaves the review to the pinned package's own. A command line that says the run froze
    none is refused where the run holds a limit. One that ends with `frozen` is the runner's reading
    at startup, kept as it is given whatever the file says by then."""
    if len(arguments) not in (3, 5, 6, 7):
        raise ValueError(USAGE)
    index, tier, repo, *started = arguments
    if tier not in TIERS:
        raise ValueError(USAGE)
    # A limit is a whole number of tokens, one at the least, as the pinned package takes it: the same
    # text the runner reads from the limit its run froze. The runner gives `none` in its place where the
    # run froze none when it started, and may end with `frozen` after either, which says the limit is
    # the run's own as the runner read it once at startup.
    given = None
    froze_none = len(started) >= 3 and started[2] == NO_LIMIT
    if len(started) >= 3 and not froze_none:
        try:
            given = int(limit_argument(started[2]))
        except ValueError:
            raise ValueError(USAGE) from None
    runner = len(started) == 4
    if runner and started[3] != FROZEN:
        raise ValueError(USAGE)
    reviewer = load_reviewer(root)
    if started:
        # One run's reviews all come from the reviewer it was started with.
        try:
            chosen = validate_reviewer({"provider": started[0], "model": started[1]})
        except ValueError:
            raise ValueError("the runner passed no valid reviewer") from None
        if reviewer != chosen:
            raise ValueError("reviewer.json changed since this run started, so its reviews would not all come "
                             "from one reviewer. Restore it, or prepare a new run directory for another reviewer.")
    manifest = json.loads((Path(root) / "manifest.json").read_text())
    try:
        number = int(index)
    except ValueError:
        raise ValueError("case index outside frozen roster") from None
    if not 0 <= number < len(manifest):
        raise ValueError("case index outside frozen roster")
    case = manifest[number]
    if runner:
        # The runner's reading at startup, which the review keeps whatever the file says by then: a file
        # removed, changed or added while the run goes on ends no review the runner started, and is
        # neither adopted nor refused here. The run's tie holds the review to the limit, as it holds
        # every review.
        limit = None if froze_none else given
    else:
        # A review started by hand runs within the prompt limit its run froze. The run is read here as
        # well as by the runner at startup: a review started by hand takes the limit from it. What the
        # command line says of the limit is checked against it, so that one run's reviews all run within
        # one limit: a limit given is the frozen one, and `none` is contradicted by a limit file in the
        # run. Where neither the run nor the command line names a limit the review runs within the one
        # the pinned package reads from its own settings, and where the run froze none and a limit is
        # given, it is the one the review runs within: another rig's runner gives its reviews the limit
        # its own record froze.
        try:
            frozen = load_limit(root)
        except ValueError as error:
            raise ValueError(f"{error}. Fix it, or prepare a new run directory.") from None
        if froze_none:
            if frozen is not None:
                raise ValueError(f"this review was started as one of a run that froze no prompt limit, and the run now holds "
                                 f"one of {frozen} tokens, so its reviews would not all run within one limit. Restore the "
                                 f"run to how it was prepared, or prepare a new run directory.")
            limit = None
        elif frozen is None:
            limit = given
        elif given is None or given == int(frozen):
            limit = int(frozen)
        else:
            raise ValueError(f"this run froze a prompt limit of {frozen} tokens and the command line gives {given}, so its "
                             f"reviews would not all run within one limit. Start the review without a limit, or prepare a "
                             f"new run directory for another.")
    login = signed_in(reviewer["provider"], kept_environment())
    if login is None:
        raise ValueError(f"{REVIEWERS[reviewer['provider']]} subscription login required.")
    return reviewer, case, login, tier, repo, limit


def checkout_holds(repo, case):
    """Whether `repo` is a Git working checkout, at the head of `case`, that holds its base too. A
    bare mirror holds both revisions and is still not a checkout."""
    if not (Path(repo) / ".git").exists():
        return False
    def answer(*arguments):
        try:
            return subprocess.run(["git", "--no-replace-objects", "-C", str(repo), "rev-parse", *arguments],
                                  capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            return None
    # Git's own word on whether there is a working tree here: a repository configured as bare has
    # a `.git` directory and none.
    working = answer("--is-inside-work-tree")
    if working is None or working.returncode or working.stdout.decode(errors="replace").strip() != "true":
        return False
    for revision in (case["base"], case["head"]):
        # One revision a call: `--verify` takes exactly one.
        held = answer("--verify", "--quiet", revision + "^{commit}")
        if held is None or held.returncode:
            return False
    at = answer("--verify", "HEAD^{commit}")
    return at is not None and at.returncode == 0 and at.stdout.decode(errors="replace").strip() == case["head"]


def subscription_env(provider, directory):
    """The environment of a review on the operator's own provider login, in place of the
    per-run login directory the engine would otherwise use. The review is given its own
    provider's configuration directory, where that login is kept, and not the other's."""
    home = Path.home()
    env = kept_environment()
    env["HOME"] = str(home)
    if provider == "codex":
        env["CODEX_HOME"] = os.environ.get("CODEX_HOME", str(home / ".codex"))
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env.pop("CODEX_HOME", None)
    return env


def review_arguments(reviewer, tier, state, repo, case, max_input_tokens=None):
    """The environment settings and command line of one review of the pinned Assay package, on the
    tier asked and, where its run froze one, within that prompt limit. A tier's budget is a multiple
    of the limit, which the pinned package names in its report as the configured one."""
    model = reviewer["model"]
    settings = dict(REVIEW_PROVIDER=reviewer["provider"], REVIEW_AUTH_MODE="login", REVIEW_MODEL=model,
                    REVIEW_STATE_DIR=str(state))
    args = ["cursor-review", "--repo", str(repo), "--base", case["base"], "--head", case["head"],
            "--tier", tier, "--model", model, "--cache-dir", str(state / "cache")]
    if max_input_tokens is not None:
        args += ["--max-input-tokens", str(max_input_tokens)]
    return settings, args


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False) + "\n").encode()


def write_atomic(path, raw, *, immutable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Writers to the same immutable attempt must claim the same staging name.
    name = "." + path.name + ".pending" if immutable else ".review-" + uuid.uuid4().hex
    temporary = path.with_name(name)
    # Exclusive creation has regular file permissions, filtered by the directory and operator umask.
    stream = temporary.open("xb")
    try:
        with stream:
            if immutable and os.path.lexists(path):
                raise FileExistsError(path)
            stream.write(raw)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def agent_name(tier, model):
    return f"assay-{tier}-{model}"


def candidate_findings(findings, agent):
    return [
        {
            "file": finding["path"],
            "start_line": finding["line"],
            "end_line": finding.get("end_line") or finding["line"],
            "message": finding["title"] + ". " + finding["message"],
            "producer": agent,
        }
        for finding in findings
    ]


def scoreable(report):
    state = report.get("state")
    # A deterministic abstention is a real reviewer outcome.
    return (state in {"reviewed", "partial", "degraded", "empty"}
            or (state == "over-budget" and not report["findings"] and report.get("model_invocations") == 0))


def verify_receipt_pin(receipt, pin):
    meta = receipt["benchmark"]
    if meta["assay_commit"] != pin["commit"] or meta.get("assay_tag") != pin["tag"]:
        raise ValueError("review receipt differs from run's Assay pin")


def candidate_receipt(directory, key, candidate, legacy_receipt):
    receipt_hash = candidate.get("receipt_sha256")
    if "receipt_attempt" not in candidate:
        path = directory / "receipts" / (key + ".json")
        if legacy_receipt is None:
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                raise ValueError("reviewer receipt is missing") from None
            legacy_receipt = (json.loads(raw), digest(raw))
        receipt, recorded_hash = legacy_receipt
        if recorded_hash == receipt_hash:
            return receipt, path
    else:
        attempt = candidate["receipt_attempt"]
        if not isinstance(attempt, str) or not re.fullmatch("[a-f0-9]{32}", attempt):
            raise ValueError("invalid reviewer receipt attempt ID")
        path = directory / "attempts" / key / (attempt + ".json")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise ValueError("reviewer receipt attempt is missing") from None
        if digest(raw) == receipt_hash:
            return json.loads(raw), path
    raise ValueError("score, candidate, and reviewer receipt do not match")


def verify_candidate(directory, key, raw, pin, legacy_receipt=None):
    candidate = json.loads(raw)
    receipt, path = candidate_receipt(directory, key, candidate, legacy_receipt)
    verify_receipt_pin(receipt, pin)
    tier = directory.name
    agent = agent_name(tier, receipt["benchmark"]["model"])
    expected_findings = candidate_findings(receipt["findings"], agent)
    if (not scoreable(receipt) or receipt["benchmark"]["requested_tier"] != tier or candidate.get("agent") != agent
            or json.dumps(candidate.get("findings"), sort_keys=True) != json.dumps(expected_findings, sort_keys=True)):
        raise ValueError("candidate findings differ from the normalized reviewer receipt")
    return receipt, path, candidate["receipt_sha256"]


def record_review(directory, key, report, pr, agent):
    """Save every attempt and publish findings only for scoreable review outcomes."""
    raw = json_bytes(report)
    attempt = uuid.uuid4().hex
    write_atomic(directory / "attempts" / key / (attempt + ".json"), raw, immutable=True)
    if not scoreable(report):
        return None
    findings = candidate_findings(report["findings"], agent)
    candidate = dict(pr=pr, agent=agent, findings=findings, receipt_attempt=attempt, receipt_sha256=digest(raw))
    # The candidate commits the publication and identifies the exact receipt.
    # Refresh the convenience copy only after the candidate is visible.
    write_atomic(directory / "findings" / (key + ".json"), json_bytes(candidate))
    try:
        write_atomic(directory / "receipts" / (key + ".json"), raw)
    except OSError:
        # The candidate is committed and can be scored using its attempt receipt.
        pass
    return len(findings)


if __name__ == "__main__":
    root, tier, key = sys.argv[1:]
    root = Path(root)
    raw_pin = (root / "assay-pin.json").read_bytes()
    pin = json.loads(raw_pin)
    raw = sys.stdin.buffer.read()
    _, receipt_path, receipt_hash = verify_candidate(root / tier, key, raw, pin)
    print(json.dumps(dict(candidateHash=digest(raw), pinHash=digest(raw_pin),
                          receiptPath=str(receipt_path), receiptHash=receipt_hash)))
