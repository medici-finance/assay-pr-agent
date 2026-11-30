"""Read a bounded snapshot of one adopted change, using only the configured forge host."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import asyncio
import json
import time
from urllib.parse import quote

import httpx

from . import shepherd_behavior
from .credentials import durable_private_file
from .shepherd_recheck import app_evidence
from .source import valid_sha

# The pipeline-wide test report is advisory: it cannot attribute a failure to a particular job.
TEST_REPORT = "Failed test cases: "


class Handoff(Exception):
    """A fixed operator-facing reason; never include source or credential text."""


@dataclass(frozen=True)
class Snapshot:
    head: str
    base: str
    branch: str
    target: str
    pending: bool
    evidence: tuple
    human: bool
    ci_identities: tuple = ()
    behavior: tuple = ()
    behavior_status: str = ""  # "pending" or "untrusted-<cause>" when targeted results give no verdict.
    app_check: tuple = ()


TRUSTED_SOURCES = ("push", "merge_request_event")  # Pipelines GitLab starts itself, without user variables.


class Budget:
    """A targeted-read budget that starts at its first targeted read, after a snapshot's required reads,
    and that later reads of the same head share."""

    def __init__(self, seconds):
        self.seconds, self.until = seconds, None

    def start(self):
        if self.until is None:
            self.until = time.monotonic() + self.seconds
        return self.until


def run_bounded(coroutine):
    """Run one coroutine in a loop of its own and close it without waiting for its executor. asyncio.run
    would wait there for name resolution, which runs in that executor and outlives a cancelled read; the
    lookup thread holds no connection and ends at the resolver's own timeout."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()  # Shuts the default executor down without waiting.


class Pending(Exception):
    """The targeted results could not all be read within the snapshot's time budget."""


def observed_settings(project):
    """The project settings a trust observation depends on."""
    return [project.get("ci_config_path"), project.get("ci_pipeline_variables_minimum_override_role"),
            project.get("restrict_user_defined_variables")]


def settings_trusted(project):
    """The project-wide part of the trust: its own branch's CI definition and no pipeline variables."""
    return pinned_ref(project) is not None and variables_restricted(project)


def variables_restricted(project):
    # git push -o ci.variable=... still gives a push pipeline. Some GitLab releases apply the
    # role only while user-defined variables are restricted, so both settings must say so.
    return (project.get("ci_pipeline_variables_minimum_override_role") == "no_one_allowed"
            and project.get("restrict_user_defined_variables") is True)

TRUST_MARGIN = timedelta(seconds=60)  # Allows for skew between the worker's clock and GitLab's.


def untrusted(project, target_branch, source):
    """Why GitLab results of this pipeline cannot count, or "" when they can."""
    ref = pinned_ref(project)
    if ref is None:
        return "untrusted-config"
    if ref != target_branch:
        return "untrusted-target"  # This merge request targets a branch the configuration does not name.
    if not variables_restricted(project):
        return "untrusted-variables"
    return "" if source in TRUSTED_SOURCES else "untrusted-source"


def created_after(created, since):
    if since is None or not isinstance(created, str):
        return False
    try:
        moment = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return False
    return moment.tzinfo is not None and moment > since + TRUST_MARGIN


def pinned_ref(project):
    """The branch of this same project that GitLab reads every pipeline's CI definition from, if any."""
    value = project.get("ci_config_path")
    if not isinstance(value, str):
        return None
    path, at, location = value.rpartition("@")
    owner, colon, ref = location.partition(":")
    name = project.get("path_with_namespace")
    if not (path and at and colon and ref and isinstance(name, str)) or owner.casefold() != name.casefold():
        return None
    return ref


def target_config(project, target_branch):
    """Whether GitLab reads this project's CI definition from its own target branch, not the source branch."""
    return pinned_ref(project) == target_branch


THREADS = """
query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner,name:$repo) {
    pullRequest(number:$number) {
      headRefOid baseRefOid reviewDecision
      latestOpinionatedReviews(first:100) { totalCount nodes { state } }
      commits(last:1) { nodes { commit { oid statusCheckRollup { state } } } }
      reviewThreads(first:50) {
        pageInfo { hasNextPage }
        nodes { isResolved isOutdated path comments(first:50) { totalCount nodes { body } } }
      }
    }
  }
}
"""


class Forge:
    TARGETED_SECONDS = 20  # Every targeted read of one snapshot shares this budget.

    def __init__(self, project, token, verify, prefix, checks, *, targeted=None, targeted_paths=frozenset(),
                 trust_record=None):
        self.project = project
        # When this worker first saw the project's GitLab settings trusted. Only later pipelines count.
        self.trust_record = trust_record
        self.targeted_paths = frozenset(targeted_paths)
        self.github = project.provider == "github"
        self.prefix = prefix
        self.checks = checks
        self.targeted = shepherd_behavior.settings({} if targeted is None else targeted, self.github, checks)
        if self.github:
            if project.url != "https://github.com/" + project.slug or not checks:
                raise ValueError("GitHub needs a github.com project and required app-ID/check names")
            self.root = "https://api.github.com/repos/" + project.slug
            headers = {"Authorization": "Bearer " + token}
        else:
            self.root = project.url.removesuffix("/" + project.slug) + "/api/v4/projects/" + quote(project.slug, safe="")
            headers = {"PRIVATE-TOKEN": token}
        self.client = httpx.Client(headers=headers, verify=verify, trust_env=False, timeout=20)
        self.client_options = dict(headers=headers, verify=verify, trust_env=False, timeout=20)

    def targeted_client(self, timeout):
        """A client of its own for one targeted read, in that read's own event loop."""
        options = dict(self.client_options)
        if timeout is not None:
            options["timeout"] = timeout
        return httpx.AsyncClient(**options)

    def request(self, url, *, timeout=None, deadline=None, **body):
        if deadline is None:
            return self.read(url, timeout=timeout, **body)
        # A targeted read runs as one task in a short-lived event loop, bounded by the deadline. Cancelling
        # it at the deadline closes its connection inside that loop, whether its headers or its body were
        # still arriving: nothing outlives the read.
        return run_bounded(self.read_until(url, deadline, timeout, body))

    async def read_until(self, url, deadline, timeout, body):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Pending
        try:
            async with asyncio.timeout(remaining):
                async with self.targeted_client(timeout) as client:
                    async with client.stream("POST" if body else "GET", url, json=body or None) as response:
                        response.raise_for_status()
                        if 'rel="next"' in response.headers.get("link", "") or response.headers.get("x-next-page"):
                            raise Handoff("Forge results exceed the supported page size.")
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw) > 2_000_000:
                                raise Handoff("Forge response exceeds the supported size.")
                        return json.loads(raw)
        except TimeoutError:
            raise Pending from None

    def read(self, url, *, timeout=None, **body):
        with self.client.stream("POST" if body else "GET", url, json=body or None,
                                timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout) as response:
            response.raise_for_status()
            if 'rel="next"' in response.headers.get("link", "") or response.headers.get("x-next-page"):
                raise Handoff("Forge results exceed the supported page size.")
            raw = bytearray()
            for chunk in response.iter_bytes(65536):
                raw.extend(chunk)
                if len(raw) > 2_000_000:
                    raise Handoff("Forge response exceeds the supported size.")
            return json.loads(raw)

    def get(self, path, *, timeout=None, deadline=None):
        return self.request(self.root + path, timeout=timeout, deadline=deadline)

    def targeted_get(self, path, deadline):
        """One optional targeted read within the shared deadline, retried once on a transient failure."""
        for attempt in (1, 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Pending
            try:
                return self.get(path, timeout=min(remaining, self.TARGETED_SECONDS), deadline=deadline)
            except httpx.TransportError:
                if attempt == 2 or time.monotonic() >= deadline:
                    raise Pending from None  # Still unavailable: a later read may succeed.
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if not (status == 429 or status >= 500):
                    raise
                if attempt == 2:
                    raise Pending from None

    def visible_project(self):
        project = self.get("")
        visibility = {"private": 0, "internal": 1, "public": 2}
        if visibility[project["visibility"]] > visibility[self.project.visibility]:
            raise Handoff("Project visibility exceeds the configured scope.")
        return project

    def snapshot(self, number, *, targeted_deadline=None):
        """targeted_deadline lets several reads of one head share one budget for their targeted results."""
        project = self.visible_project()
        if self.github:
            snapshot = self.github_snapshot(number)
        else:
            snapshot = self.gitlab_snapshot(number, project, targeted_deadline)
        if (not valid_sha(snapshot.head) or not valid_sha(snapshot.base)
                or snapshot.branch in (snapshot.target, project["default_branch"])
                or not snapshot.branch.startswith(self.prefix)):
            raise Handoff("The branch is outside the worker's configured scope.")
        path = ("/branches/" if self.github else "/repository/branches/") + quote(snapshot.branch, safe="")
        branch = self.get(path)
        tip = branch["commit"]["sha" if self.github else "id"]
        if tip != snapshot.head:
            raise Handoff("The live source branch moved during the forge read.")
        if branch["protected"] is not False:
            raise Handoff("A maintainer must update this protected source branch.")
        return snapshot

    def github_snapshot(self, number):
        pr = self.get(f"/pulls/{number}")
        if (pr["state"] != "open" or pr["number"] != number or
                any((pr[side].get("repo") or {}).get("full_name") != self.project.slug for side in ("head", "base"))):
            raise Handoff("The change is closed or crosses repository boundaries.")
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        if not valid_sha(head):
            raise Handoff("The forge returned an invalid source revision.")
        owner, repo = self.project.slug.split("/")
        result = self.request("https://api.github.com/graphql", query=THREADS,
                              variables=dict(owner=owner, repo=repo, number=number))
        if result.get("errors"):
            raise Handoff("Review threads could not be checked.")
        review = result["data"]["repository"]["pullRequest"]
        if (review["headRefOid"], review["baseRefOid"]) != (head, base):
            raise Handoff("The branch moved while reading review feedback.")
        threads = review["reviewThreads"]
        if threads["pageInfo"]["hasNextPage"]:
            raise Handoff("Review threads exceed the supported page size.")
        evidence = []
        # reviewDecision stays null unless the repository requires reviews, so read each
        # reviewer's latest opinion as well.
        opinions = review["latestOpinionatedReviews"]
        if opinions["totalCount"] != len(opinions["nodes"]):
            raise Handoff("The complete set of reviews could not be read.")
        human = (review["reviewDecision"] == "CHANGES_REQUESTED"
                 or any(node["state"] == "CHANGES_REQUESTED" for node in opinions["nodes"]))
        for thread in threads["nodes"]:
            if thread["isResolved"] is not True:
                if thread["isOutdated"]:
                    human = True
                else:
                    # Every reply counts: a reviewer can withdraw or change a request mid-thread.
                    comments = thread["comments"]
                    if comments["totalCount"] != len(comments["nodes"]):
                        raise Handoff("A review thread exceeds the supported page size.")
                    context = [node["body"][:1000] for node in comments["nodes"]]
                    evidence.append(str(thread["path"]) + ": " + "\n".join(context))
        result = self.get(f"/commits/{head}/check-runs?filter=latest&per_page=100")
        runs = result["check_runs"]
        if len(runs) != result["total_count"]:
            raise Handoff("The complete set of CI checks could not be read.")
        seen = set()
        pending = False
        required_failed = other_failed = False
        app_check = ()
        for run in runs:
            key = f'{run["app"]["id"]}/{run["name"]}'
            failed = run["status"] == "completed" and run["conclusion"] not in ("success", "skipped", "neutral")
            if run["head_sha"] != head:
                continue
            if key not in self.checks:
                other_failed = other_failed or failed
                continue
            if key in seen:
                raise Handoff("The required check has ambiguous results.")
            seen.add(key)
            app_check = app_evidence(run, key, self.checks)
            if run["status"] != "completed":
                pending = True
            elif failed:
                required_failed = True
                evidence.append("Required check " + run["name"] + ": " +
                                ((run.get("output") or {}).get("summary") or str(run["conclusion"]))[:1600])
        rollup = review["commits"]["nodes"][0]["commit"]
        if rollup["oid"] != head:
            raise Handoff("The combined check status describes a different revision.")
        combined = (rollup.get("statusCheckRollup") or {}).get("state")
        if combined in ("FAILURE", "ERROR"):
            # The rollup also counts status contexts. Each failure must be a required check run:
            # another failure is not repair evidence, and must not hide behind a required one.
            statuses = self.get(f"/commits/{head}/status?per_page=100")
            if len(statuses["statuses"]) != statuses["total_count"]:
                raise Handoff("The complete set of commit statuses could not be read.")
            other_failed = other_failed or any(item["state"] in ("failure", "error") for item in statuses["statuses"])
            if other_failed or not required_failed:
                raise Handoff("An additional check failed. Inspect its result on the change.")
        pending = pending or combined not in ("SUCCESS", "FAILURE", "ERROR")
        return Snapshot(head, base, pr["head"]["ref"], pr["base"]["ref"],
                        pending or seen != self.checks, tuple(sorted(evidence)), human, app_check=app_check,
                        behavior=shepherd_behavior.github_checks(runs, head, base, self.targeted) if self.targeted else ())

    def trusted_since(self, settings):
        """When these trusted settings were first observed. The record keeps the settings it observed,
        so any change in them, even to other trusted values, starts a new observation."""
        if self.trust_record is None:
            return None
        try:
            moment, recorded = self.trust_record.read_text().splitlines()[:2]
            since = datetime.fromisoformat(moment)
            if since.tzinfo is not None and json.loads(recorded) == settings:
                return since
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            pass  # A damaged record is replaced by a new observation below.
        try:
            now = datetime.now(timezone.utc)
            durable_private_file(self.trust_record, now.isoformat() + "\n" + json.dumps(settings))
            return now
        except OSError:
            return None  # Unrecorded trust counts no pipeline.

    def distrust(self):
        if self.trust_record is not None:
            try:
                self.trust_record.unlink(missing_ok=True)
            except OSError:
                pass  # The record stays; the settings are untrusted for this read in any case.

    def gitlab_snapshot(self, number, project, targeted_deadline=None):
        path = f"/merge_requests/{number}"
        mr = self.get(path)
        if (mr["iid"] != number or mr["state"] != "opened" or
                mr["source_project_id"] != project["id"] or mr["target_project_id"] != project["id"]):
            raise Handoff("The change is closed or crosses repository boundaries.")
        head = mr["sha"]
        target = self.get("/repository/branches/" + quote(mr["target_branch"], safe=""))
        pipeline = mr.get("head_pipeline") or {}
        evidence = []
        if pipeline.get("sha") != head and (pipeline.get("ref") or "").endswith(("/merge", "/train")):
            raise Handoff("The merged-results pipeline cannot verify the exact source head.")
        pending = pipeline.get("sha") != head or pipeline.get("status") != "success"
        ci_keys = []
        if pipeline.get("sha") == head and pipeline.get("status") == "failed":
            jobs = self.get(f'/pipelines/{int(pipeline["id"])}/jobs?scope%5B%5D=failed&per_page=100')
            # The jobs endpoint omits trigger (bridge) jobs. A failed downstream pipeline is not
            # visible here, so an ordinary failure beside it would be incomplete repair evidence.
            bridges = self.get(f'/pipelines/{int(pipeline["id"])}/bridges?scope%5B%5D=failed&per_page=100')
            if len(jobs) >= 100 or len(bridges) >= 100:
                raise Handoff("The complete set of failed CI jobs could not be read.")
            if any(bridge.get("allow_failure") is not True for bridge in bridges):
                raise Handoff("A downstream pipeline failed. Inspect downstream CI.")
            report = self.get(f'/pipelines/{int(pipeline["id"])}/test_report')
            failures = sorted({(case.get("classname") or "") + "/" + case["name"]
                               for suite in report["test_suites"] for case in suite["test_cases"]
                               if case["status"] in ("failed", "error")})
            for job in jobs:
                if job["allow_failure"] is False:
                    # Only the job's own test results are part of its identity: a test failing in
                    # another job or shard must not make an unchanged failure look new. GitLab
                    # lists the jobs behind each suite in build_ids; a suite shared by parallel
                    # shards is not attributable to one of them, so it adds nothing.
                    own = sorted({(case.get("classname") or "") + "/" + case["name"]
                                  for suite in report["test_suites"]
                                  if list(suite.get("build_ids") or ()) == [job["id"]]
                                  for case in suite["test_cases"] if case["status"] in ("failed", "error")})
                    ci_keys.append(json.dumps([job["name"], job.get("failure_reason"), own]))

                    evidence.append(f'Failed CI job {job["name"]} (run {int(job["id"])}): '
                                    + str(job.get("failure_reason")))
            if not evidence:
                raise Handoff("The failed pipeline has no attributable required job. Inspect downstream CI.")
            if failures:
                evidence.append(TEST_REPORT + ", ".join(failures)[:1600])
            pending = False
        # detailed_merge_status names only the first failing check, so a failed pipeline or an
        # open discussion hides a requested change. Read each reviewer's state as well.
        reviewers = self.get(path + "/reviewers?per_page=100")
        if len(reviewers) >= 100:
            raise Handoff("The complete set of reviewers could not be read.")
        human = (mr.get("detailed_merge_status") == "requested_changes"
                 or any(reviewer.get("state") == "requested_changes" for reviewer in reviewers))
        for discussion in self.get(path + "/discussions?per_page=100"):
            for note in discussion["notes"]:
                if note.get("resolvable") and note.get("resolved") is not True:
                    if note.get("internal") is not False or note.get("confidential") or note.get("system"):
                        human = True
                    else:
                        pos = note.get("position") or {}
                        evidence.append(json.dumps({"discussion": discussion["id"], "note": note["id"],
                                                    "path": pos.get("new_path"), "line": pos.get("new_line"),
                                                    "body": note["body"][:1200]}, sort_keys=True))
        behavior, status = (), ""
        pipeline_id = pipeline.get("id")
        completed = (type(pipeline_id) is int and pipeline_id > 0 and pipeline.get("project_id") == project["id"]
                     and pipeline.get("sha") == head and pipeline.get("status") in ("success", "failed"))
        since = None
        if self.targeted:
            # Seen on every snapshot, whatever its pipeline or target: a change the worker reads always counts.
            if settings_trusted(project):
                since = self.trusted_since(observed_settings(project))
            else:
                self.distrust()  # Trusting the settings again starts a new observation.
        if self.targeted and completed:
            # A source branch's CI definition, or a variable its job script reads, could write any artifact.
            status = untrusted(project, mr["target_branch"], pipeline.get("source"))
            if not status and not created_after(pipeline.get("created_at"), since):
                # The pipeline may have run before the settings were trusted.
                status = "untrusted-age"
        if self.targeted and completed and not status:
            # Started only now, after the required reads, so slow ones cannot spend the targeted budget.
            deadline = (targeted_deadline or Budget(self.TARGETED_SECONDS)).start()
            try:
                jobs = self.targeted_get(f"/pipelines/{pipeline_id}/jobs?per_page=100", deadline)
                if not isinstance(jobs, list) or len(jobs) >= 100:
                    raise Handoff("The complete set of CI jobs could not be read.")
                behavior = shepherd_behavior.gitlab_checks(jobs, pipeline_id, head, target["commit"]["id"],
                                                           self.targeted,
                                                           lambda job_id: self.targeted_artifact(job_id, deadline))
            except Pending:
                status = "pending"  # Return the snapshot now; the results can be read on a later one.
            except (Handoff, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                pass  # An unavailable optional targeted result cannot become evidence.
        return Snapshot(head, target["commit"]["id"], mr["source_branch"], mr["target_branch"],
                        pending, tuple(sorted(evidence)), human, tuple(sorted(ci_keys)), behavior, status)

    def targeted_artifact(self, job_id, deadline):
        try:
            return self.targeted_get(f"/jobs/{job_id}/artifacts/{shepherd_behavior.GITLAB_ARTIFACT}", deadline)
        except (Handoff, httpx.HTTPError, ValueError, RecursionError):
            return None

    def last_change_head(self, number):
        """Reconcile an already-admitted push even if the change has since closed."""
        project = self.visible_project()
        if self.github:
            pr = self.get(f"/pulls/{number}")
            if pr["number"] != number or (pr["base"]["repo"] or {})["full_name"] != self.project.slug:
                raise Handoff("The change identity could not be verified.")
            head = pr["head"]["sha"]
        else:
            mr = self.get(f"/merge_requests/{number}")
            if mr["iid"] != number or mr["target_project_id"] != project["id"]:
                raise Handoff("The change identity could not be verified.")
            head = mr["sha"]
        if not valid_sha(head):
            raise Handoff("The forge returned an invalid source revision.")
        return head

    def contains_commit(self, head, candidate):
        if not valid_sha(head) or not valid_sha(candidate):
            raise Handoff("Cannot compare invalid revisions.")
        if head == candidate:
            return True
        try:
            if self.github:
                comparison = self.get(f"/compare/{candidate}...{head}")
                return comparison["merge_base_commit"]["sha"] == candidate
            common = self.get(f"/repository/merge_base?refs%5B%5D={candidate}&refs%5B%5D={head}")
            return common["id"] == candidate
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 404:
                return False
            raise

    def notice(self, number, body):
        # Even a handoff during snapshot reads may be publishable. Recheck the
        # live project's visibility before emitting fixed text on its known change.
        self.visible_project()
        if self.github:
            self.request(self.root + f"/issues/{number}/comments", body=body)
        else:
            self.request(self.root + f"/merge_requests/{number}/notes", body=body)
