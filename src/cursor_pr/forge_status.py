"""Report a reviewed forge change on its head: a GitHub check run or a GitLab commit status."""
from contextlib import contextmanager
import logging
import os
import re
import time
from urllib.parse import quote, urlsplit

import httpx

from . import severity
from .receipt import attribution as footer_line
from .gitlab_tls import client_options
from .scanners import fence, safe_path, withheld as refused
from .source import ReviewError, check_publication, reviewer_token, withheld_identifiers

log = logging.getLogger(__name__)
NAME = "assay-pr-agent/review"
# GitHub accepts 50 annotations per request and 64 KB per message; GitLab descriptions are 255 characters.
ANNOTATIONS = 50
DESCRIPTION = 255
CONFLICT_PAUSES = (1, 2)
COMPLETE = ("reviewed", "empty")
ANNOTATION_LEVELS = {"critical": "failure", "high": "failure", "medium": "warning", "low": "notice"}
SENTENCES = {
    "reviewed": "The review completed.",
    "empty": "The review completed. The change has no files to review.",
    "partial": "The review covered only part of the change.",
    "degraded": "The review completed with less than the requested coverage.",
    "over-budget": "The model was skipped because the estimated prompt is over the budget.",
    "model-unavailable": "The model could not complete the review.",
    "findings-dropped": "None of the model's findings passed validation.",
}


def change(address, url):
    """(provider, slug, GitLab API base) for a reviewed change. The link comes from the forge, so pin it."""
    slug, _, number = address.rpartition("#")
    site = urlsplit(url)
    if (not re.fullmatch(r"[\w.-]+/[\w.-]+", slug) or not re.fullmatch(r"[1-9][0-9]*", number)
            or not url.isprintable() or site.scheme != "https" or site.username is not None
            or site.query or site.fragment or any(part in (".", "..") for part in slug.split("/"))):
        raise ReviewError("The change URL does not match the reviewed address and forge")
    if site.netloc == "github.com" and site.path == f"/{slug}/pull/{number}":
        return "github", slug, ""
    base = os.getenv("GITLAB_API_BASE", "").rstrip("/")
    instance = urlsplit(base)
    prefix = instance.path.removesuffix("/api/v4")
    if (base.endswith("/api/v4") and instance.scheme == "https" and instance.netloc == site.netloc
            and instance.username is None and not (instance.query or instance.fragment)
            and site.path == f"{prefix}/{slug}/-/merge_requests/{number}"):
        return "gitlab", slug, base
    raise ReviewError("The change URL does not match the reviewed address and forge")


def tally(count, thing):
    return f"{count} {thing}" + ("" if count == 1 else "s")


def facts(value, *, withheld=()):
    """(title, detail, head) from fixed sentences and counts: nothing a change author or the model wrote."""
    state, head = value["state"], value["head"]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise ReviewError("The reviewed head is not a commit SHA")
    checks = [*value["checks"], *value.get("static_checks", [])]
    counts = [tally(len(value["findings"]), "model finding"),
              tally(sum(len(c["findings"]) for c in checks), "static and scanner finding"),
              tally(sum(c["state"] != "complete" for c in checks), "check that could not run"),
              tally(len(value["omitted"]), "path outside the review")]
    if policy := value.get("policy_findings"):
        counts.insert(1, tally(len(policy), "review policy finding"))
    sentence = SENTENCES.get(state, "See the change for the result.")
    # The severity sentence comes last: a GitLab description that cannot hold it leaves it out whole.
    detail = " ".join(filter(None, (sentence, " · ".join(counts), severity.summary(value, withheld=withheld))))
    return f"{state}: {counts[0]}", detail, head


def annotation_rows(findings, withheld):
    rows = []
    for f in sorted(findings, key=severity.rank):
        line, end, title, message = f["line"], f.get("end_line"), f["title"], f["message"]
        if not (f.get("anchored", True) and safe_path(f["path"]) and type(line) is int and line > 0
                and isinstance(title, str) and title.strip() and isinstance(message, str) and message.strip()):
            continue
        label = severity.label(f, withheld=withheld)
        rows.append({"path": f["path"], "start_line": line, "end_line": end if type(end) is int and end >= line else line,
                     "annotation_level": ANNOTATION_LEVELS.get(severity.value(f), "warning"),
                     "message": f"{label}{fence(title, 255)}. {fence(message, 700)}"})
    # GitHub renders annotations as Markdown, so each untrusted value sits in its own code span.
    return rows


def annotated(findings):
    """The model findings an annotation may carry. One past the cap that the comment leaves out is left out here
    too: one the forge helper refused when asked (`refused`, see cli.screen_past_cap), or whose text the local
    check refuses, as the annotation quotes it (cut, line breaks joined). The helper refuses the whole check for
    one such annotation."""
    def kept(f):
        if not f.get("beyond_cap"):
            return True
        return not f.get("refused") and not any(isinstance(f.get(key), str) and refused(fence(f[key], limit))
                                                for key, limit in (("path", None), ("title", 255), ("message", 700)))
    return [f for f in findings if kept(f)]


def annotation_groups(value, withheld=()):
    """(model rows within the cap, policy rows, model rows past the cap), each in the slots the ones before
    leave: findings past the cap never take a slot the policy findings had before they were shown."""
    findings = annotated(value["findings"])
    capped = annotation_rows([f for f in findings if not f.get("beyond_cap")], withheld)[:ANNOTATIONS]
    policy = annotation_rows(value.get("policy_findings", []), withheld)[:ANNOTATIONS - len(capped)]
    past = annotation_rows([f for f in findings if f.get("beyond_cap")], withheld)
    return capped, policy, past[:ANNOTATIONS - len(capped) - len(policy)]


def annotations(value, *, withheld=()):
    """Model annotations within the cap ranked as they always were, then policy findings, then the model findings
    past the cap, each in the slots left over."""
    capped, policy, past = annotation_groups(value, withheld)
    return capped + policy + past


def rerun_external_id(check, head):
    """The external ID of a native rerun's replacement check: the rerequested check and the head it reviews."""
    return f"assay-rerun/{int(check)}/{head}"


def request_external_id(args, head):
    """A native rerun's request (a negative internal ID, minus the rerequested check) names its check."""
    request = getattr(args, "request", None)
    if not request or int(request[2]) >= 0:
        return None
    return rerun_external_id(-int(request[2]), head)


def attribution(value):
    """The posted comment's attribution line: the agent version and the models the review used, names quoted."""
    receipt = value.get("receipt")
    return "\n\n" + footer_line(receipt) if isinstance(receipt, dict) and "agent_version" in receipt else ""


def limit_note(value, groups=None):
    """Fixed text and counts, when GitHub's annotation limit leaves out model findings with a line."""
    capped, _, past = groups if groups is not None else annotation_groups(value)
    # Those with a line an annotation can mark: the groups hold them all unless the limit cut them.
    count = len(annotation_rows(annotated(value["findings"]), ()))
    if count <= (marked := len(capped) + len(past)):
        return ""
    return (f"\n\nAnnotations mark {marked} of the {count} model findings with a line, those within the cap "
            "first; the JSON report and SARIF log list every finding.")


def github(value, url, title, detail, head, *, withheld=(), external_id=None):
    groups = annotation_groups(value, withheld)
    body = {"name": NAME, "head_sha": head, "status": "completed",
            "conclusion": "success" if value["state"] in COMPLETE else "failure", "details_url": url,
            "output": {"title": title,
                       "summary": f"Assay PR Agent review of {head}\n\n{detail}{limit_note(value, groups)}"
                                  f"{attribution(value)}",
                       "annotations": [row for group in groups for row in group]}}
    if external_id is not None:
        body["external_id"] = external_id  # Lets a failed rerun tell its own check from another review's.
    return body


def gitlab(value, url, title, detail, *, withheld=()):
    description = f"{title}. {detail}"
    extra = severity.summary(value, withheld=withheld)
    if len(description) > DESCRIPTION and extra and description.endswith(" " + extra):
        description = description.removesuffix(" " + extra)
    body = {"state": "success" if value["state"] in COMPLETE else "failed", "name": NAME,
            "description": description[:DESCRIPTION]}
    if len(url) <= DESCRIPTION:
        body["target_url"] = url
    return body


@contextmanager
def connection(address, url, checkout):
    provider, slug, base = change(address, url)
    token = reviewer_token(provider, slug, checkout)
    if provider == "github":
        headers, options = {"Authorization": "Bearer " + token}, {}
    else:
        headers, options = {"PRIVATE-TOKEN": token}, client_options()
    mounts = {"https://" + urlsplit(url).netloc: httpx.HTTPTransport(**options)} if options else {}
    # Redirects could carry the reviewer credential to another host.
    with httpx.Client(timeout=15, follow_redirects=False, mounts=mounts) as client:
        yield client, provider, slug, base, headers


def gitlab_source_ref(client, headers, base, slug, number, head):
    # The authorized status target is this configured project. Do not write to a fork's project.
    response = client.get(f"{base}/projects/{quote(slug, safe='')}/merge_requests/{number}", headers=headers)
    response.raise_for_status()
    change = response.json()
    if not isinstance(change, dict) or change.get("sha") != head:
        raise ReviewError("The GitLab merge request moved on since the review")
    source, target, ref = (change.get(name) for name in ("source_project_id", "target_project_id", "source_branch"))
    if type(source) is not int or type(target) is not int or source < 1 or source != target:
        raise ReviewError("The GitLab status source project is outside the configured publication target")
    if not isinstance(ref, str) or not ref or not ref.isprintable():
        raise ReviewError("GitLab did not identify the reviewed source branch")
    # A branch pipeline and a merge request pipeline can both exist for this commit, and a status
    # sent with the branch alone can land on the one the merge request does not show. Name the
    # merge request's own pipeline, with the ref GitLab keeps for it, when it is one of this
    # project's and ran this commit. Otherwise the branch is all there is to go by.
    pipeline = change.get("head_pipeline")
    if isinstance(pipeline, dict):
        if pipeline.get("sha") != head:
            # A merged-results or merge-train pipeline runs a commit of its own, and one of an
            # earlier head is out of date. A status sent with the branch could then start a new
            # pipeline holding this check alone, which GitLab may show, and gate the merge on,
            # in place of the real one. No status is better than that.
            raise ReviewError("The GitLab merge request's pipeline is not for the reviewed commit")
        number, own = pipeline.get("id"), pipeline.get("ref")
        if not (type(number) is int and number > 0 and pipeline.get("project_id") == target
                and isinstance(own, str) and own and own.isprintable()):
            # It is there and cannot be named. The branch alone could put the status on another
            # pipeline of this commit and report it as posted.
            raise ReviewError("The GitLab merge request's pipeline cannot be addressed from the configured project")
        return {"ref": own, "pipeline_id": number}
    return {"ref": ref}


def check_runs_endpoint(slug, repository=None):
    """A rerun signed for a repository ID publishes by that ID, so a rename cannot redirect its check."""
    if repository is not None:
        return f"https://api.github.com/repositories/{int(repository)}/check-runs"
    return f"https://api.github.com/repos/{slug}/check-runs"


def post(address, value, project, *, before_post=None, repository=None, args=None):
    """Apply the comment publication policy before creating a status on the reviewed head."""
    number = int(address.rsplit("#", 1)[1])
    url = value["source"]
    provider, slug, base = change(address, url)
    if not project or project.provider != provider or project.slug != slug or project.change_url(number) != url:
        raise ReviewError("The status target is not a configured review project")
    withheld = withheld_identifiers(project.visibility)
    title, detail, head = facts(value, withheld=withheld)
    if provider == "github":
        endpoint = check_runs_endpoint(slug, repository)
        body = github(value, url, title, detail, head, withheld=withheld,
                      external_id=request_external_id(args, head) if args is not None else None)
        output = body["output"]
        checked = [output["title"], output["summary"]]
        for row in output["annotations"]:
            checked.extend((fence(row["path"]), row["message"]))
    else:
        endpoint = f"{base}/projects/{quote(slug, safe='')}/statuses/{head}"
        body = gitlab(value, url, title, detail, withheld=withheld)
        checked = [body["description"]]
    check_publication(project, number, head, "\n\n".join(checked))
    with connection(address, url, project.checkout) as (client, _, _, _, headers):
        if provider == "gitlab":
            body.update(gitlab_source_ref(client, headers, base, slug, number, head))
        # GitLab answers 409 while another status for this commit and ref is being written, as when
        # CI reports at the same moment. That passes: asked again after one second, then after two.
        for pause in (*CONFLICT_PAUSES, None):
            if before_post is not None:
                before_post()
            response = client.post(endpoint, headers=headers, json=body)
            if provider != "gitlab" or response.status_code != 409 or pause is None:
                break
            time.sleep(pause)
        response.raise_for_status()


def outcome(args, value, *, before_post=None):
    """'posted', 'failed' or 'skipped'. A refusal never changes the review's own result or exit code."""
    args.forge_status_certain = None
    if not (args.change and not args.estimate
            and (getattr(args, "forge_status", False) or os.getenv("REVIEW_FORGE_STATUS") == "1")):
        return "skipped"
    try:
        post(args.change, value, getattr(args, "forge_project", None), before_post=before_post,
             repository=getattr(args, "expected_repository_id", None), args=args)
    # Optional output must not fail a review, whatever the transport or the forge answer was.
    except Exception as error:
        reason = str(error) if isinstance(error, ReviewError) else (
            f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__)
        log.warning("Forge status for %s was not posted (%s)", args.change, reason)
        # Certain for a refusal before any write, an unsent request or a 4xx rejection; a read timeout or a
        # 5xx may have created it.
        # A connect error or connect timeout sent no request, so nothing was written either.
        args.forge_status_certain = isinstance(error, (ReviewError, httpx.ConnectError, httpx.ConnectTimeout)) or (
            isinstance(error, httpx.HTTPStatusError) and 400 <= error.response.status_code < 500)
        return "failed"
    return "posted"


def review_outcome(report, *, require_check=False):
    """Settle comment requests on their summary and native reruns on their replacement check."""
    if (report.get("publication") != "posted-or-already-present"
            or (require_check and report.get("forge_status") != "posted")):
        return "failed"
    return report["state"]
