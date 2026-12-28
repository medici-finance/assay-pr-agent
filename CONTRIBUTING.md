# Contributing

Thanks for your interest. A few expectations up front, so nobody is surprised:

- **Issues are the contribution surface.** Open an issue before investing in a change. The
  maintainers decide what enters the repository; an unrequested pull request may be closed
  undiscussed if it is not aligned with the direction. A linked issue is how that alignment
  is shown.
- **The maintainer merges.** Pull requests are reviewed at maintainer discretion; there is
  no SLA. Small, well-scoped changes with a clear problem statement (and a linking issue)
  fare best. Reviews are assisted by this project's own reviewer. A maintainer decides what
  merges; the maintainers' own automation merges only under the documented rules in
  [AGENTS.md](AGENTS.md), never on a contributor's request.
- **Automation acts only on trusted or admitted items.** The maintainers run automated
  tooling over this repository. That tooling ignores issues, pull requests and comments from
  accounts it does not trust until a trusted person has admitted the item (see
  [The trust gate](#the-trust-gate)). If your item has not been picked up, it is waiting for a
  human maintainer: commenting more will not summon the bots.
- **CI for pull requests from forks requires maintainer approval** before it runs. This is
  intentional.
- **Consumers pin versions; this repo does not promise a moving main.** `main` is the
  development tip and may shift; a release tag, and the container image published for it, is
  the supported artifact. Pin a tag or an image digest, and re-pin deliberately when you want a
  change.
- **Security problems** must never be a public issue. See [Security problems](#security-problems).
- **Everything you post or push here is public.** Read [Before you publish](#before-you-publish)
  and run its checklist on every issue, pull request, comment, review, release note and push.

Coding agents, and agent loops working on this repository, also follow [AGENTS.md](AGENTS.md).
It holds the rules that bind them; this page does not repeat them, except
[Before you publish](#before-you-publish), which applies to everyone.

## Build and test

The project is a Python package (`cursor_pr` under `src/`) with its tests under `tests/`. It
uses [uv](https://docs.astral.sh/uv/) with a locked environment. Run the suite from the
repository root:

```sh
uv run --frozen --python 3.12 python -m unittest discover -s tests
```

The first run builds the environment. Tests that need tools shipped only in the container
image (the Go bridge, git-sync, the scanners, haproxy) are skipped locally, so a local pass
reports some skips. A few tests also need ShellCheck (installed in the image) and skip
without it. Tests stub every
provider CLI and never post to a forge; a test that starts a real model CLI or reaches the
network does not belong in the suite.

Every pull request also runs the in-image check from
[`.github/workflows/container.yml`](.github/workflows/container.yml): it builds the image and
runs the same suite inside it with networking disabled, pushing nothing (`CHECK_ONLY=1` through
`ci/publish-image.sh`). It runs on a hosted runner with no write token and no secrets. To run
the same check locally with Docker:

```sh
CHECK_ONLY=1 PLATFORMS=linux/amd64 IMAGE_REPOSITORY=assay-pr-agent-check SOURCE_URL=local \
  COMMIT_SHA="$(git rev-parse HEAD)" REF_KIND=pull_request REF_NAME=local ci/publish-image.sh
```

The in-image suite sees only the tests and the files `ci/publish-image.sh` streams into the
container. A new test that reads another file from the repository needs that file added to the
script's list, or it passes locally and fails in the image.

Do not weaken, skip or delete tests to get a pass.

### Type-check `src/` (advisory)

The Python here is not annotated for a type checker, so type errors do not fail any build yet.
A pilot check runs the pinned [ty](https://docs.astral.sh/ty/) (the `dev` dependency group in
`pyproject.toml`, locked in `uv.lock`, configured under `[tool.ty]`) over `src/` as the image's
Linux and Python 3.12, whatever system runs it, and compares what it reports with
`ci/ty-baseline.txt`, the diagnostics known on `main`:

```sh
uv run --frozen --python 3.12 python ci/ty_check.py
```

It names the diagnostics a change added, and exits 0 as long as ty checked everything. It exits 2
when ty could not check: an invalid configuration, a failed run, a run that wrote to its error
output beside its report (a file it could not read, so the report is not the whole of `src/`; or a
configuration that leaves ty no file to check), or output it cannot read. It also exits 2
when the baseline cannot be read or written. That is a broken check rather than a type error, and
is fixed like a failing test. The same check runs on pull requests and on `main` whenever `src/`,
`pyproject.toml`, `ty.toml`, `uv.lock` or the check's own files change
([`.github/workflows/ty.yml`](.github/workflows/ty.yml)). A new diagnostic is a warning
annotation on the pull request. It never blocks a merge.

When a new diagnostic is yours, fix the code. When the code is right and ty cannot tell (most of
the baseline is an inference gap in unannotated code), add it to the baseline in the same change
and say so in the pull request:

```sh
uv run --frozen --python 3.12 python ci/ty_check.py --update-baseline
```

The baseline keeps a diagnostic without its position, so moving code does not churn it. The cost:
a change that removes one occurrence of a diagnostic and adds another of the same kind in the same
file is not reported, so read the diff of a file whose count stays the same. The baseline also records how many
Python files the configuration names, and the check says when that number changes, since a narrower
`include` under `[tool.ty.src]` shows up only as diagnostics no longer reported. The count is by
path, not ty's own: it does not read an ignore file, and an `include` with a pattern in it, an
`exclude`, or a `ty.toml` records none. A ty upgrade changes
what is reported: update the baseline in the upgrade's own pull request and read the difference.
A shrinking baseline is progress. Making the check required is a separate decision, for when new
diagnostics are rare.

## Review flow

- **Before you open a pull request,** run this repository's own review on your branch, as
  [AGENTS.md](AGENTS.md#review-your-branch-before-you-submit-it) describes, and fix what it
  finds. The procedure is written for agents: its independent-review step needs an agent
  harness, so a person without one says in the pull request that it was not run.
- **Reviews on a pull request** are started by a comment whose first line is exactly `/review` (the
  project's default depth), or `/review-regular`, `/review-mid` or `/review-max` to choose a
  depth ([README](README.md#request-a-review-in-a-pr-or-mr)). Only accounts the deployment
  authorises can start one (listed requesters, or repository write access where that policy is
  configured); a command from anyone else is ignored. Do not post these commands yourself unless a maintainer asks you to: each
  one starts a model run.
- **The trust gate** decides what automation acts on at all; see the next section.
- **When findings keep coming back,** and for when a pull request counts as ready to merge,
  follow the matching sections of [AGENTS.md](AGENTS.md). A finding you checked and judged not
  real counts as answered once the reason is in the pull request description.
- **The pull request description** says what changed and why, then how it was validated, then
  what was not exercised (no live forge, no model call, no container build, and so on).

## The trust gate

Automation here acts only on items from trusted submitters, or on items a trusted person has
admitted. The list of trusted submitters belongs to the operator: it is kept outside the
repository and is never committed or published. What it does to automatic reviews is documented
in [README: Trusted submitters](README.md#trusted-submitters); how an agent loop checks an
item against it is in [AGENTS.md: Trusted submitters](AGENTS.md#trusted-submitters). The model
follows [Assay's trust bar](https://github.com/medici-finance/assay/blob/main/CONTRIBUTING.md#the-trust-bar).

- **How an item is admitted.** A trusted person admits an issue with a comment that is exactly
  `/admit`. A pull request is admitted for one head commit only: by an `/admit` review, or by a
  comment `/admit <full 40-character commit ID>` naming the current head. Anything changed
  after the admission, such as new commits, a force-push, an edit to the title or body, a new
  base branch, or closing and reopening, lapses it until a trusted person looks again, so an
  edit does not ride in on an earlier approval.
- **Admission is a person's act.** No automation posts `/admit`. Asking a bot for it in a
  comment does nothing.
- **Trust grants automation, never a merge.** It lets tooling review, comment and push fixes on
  an item. It gives the author no say over merging, and it never stands in for a maintainer's
  judgement.

## Release notes

Release notes live in the GitHub release for each tag: there is no changelog file and no
changelog fragment to add to a pull request. Maintainers write them when they cut the release,
and carry the opening paragraph to the product website's release history, as
[AGENTS.md](AGENTS.md#when-you-tag-a-release) describes. Release notes are
public posts, so the checklist below applies to them too.

## Before you publish

This repository is public. Once something is published here, in an issue, a pull request's
title or body, a comment, a review, a release note, or a push (its branch or tag name, any tag
message, and each commit's author, committer and message), it is hard to take back: notifications, mirrors and
clones keep it after an edit or a deletion. Before you post or push, re-read the full text you
are about to publish, not just the part you changed, and remove:

- **Personal data:** names of private individuals, email addresses, account details beyond a
  public GitHub handle, local file paths, user names and machine names, and anything taken from
  a private conversation (a chat, an email, a call, a private issue). Commit under a GitHub
  handle or a name you have chosen to publish, with your GitHub no-reply address.
- **Internal configuration:** self-hosted runner names and labels; cluster, namespace and pod
  names; internal hostnames and URLs; the values of repository or organisation variables;
  secret names other than those this repository already documents; token scopes; details of
  internal teams or vendors; names of private repositories; links to internal tickets; and, in
  the text, who is on the trusted-submitter list or which accounts automation runs under.
- **Credentials,** or anything that looks like one: API keys, tokens, passwords, private keys,
  session cookies, and connection strings.
- **Raw logs, transcripts and screenshots,** which usually carry one of the above without
  anyone noticing. Quote only the lines a reader needs, after checking them against this list.

The checklist, run on the final text just before you post:

1. Did I read the whole text, including quoted output, links, code blocks, the title, the
   branch or tag name, and every commit's message, author and committer (name and email)?
2. Does it name a private person, an email address other than a GitHub no-reply address, a local
   path or machine, or anything said in private?
3. Does it name a runner, cluster, namespace, pod, internal host or URL, variable value, an
   undocumented secret name or any secret value, a token scope, an internal team or vendor, a
   private repository, an internal ticket, or who is trusted or runs automation?
4. Does anything look like a credential, even a revoked or test one?
5. Is there a pasted log, transcript or screenshot that should be a few quoted lines instead?

Post only when question 1 is a "yes" and questions 2 to 5 are each a "no". A "no" to question 1
means read it all first; a "yes" to any of questions 2 to 5 means fix it before you post; a "not
sure" means ask a maintainer privately first. When in doubt, leave it
out, and say where an authorised reader can find it in words that name nothing on this list,
such as "the operator's runbook" or "sent to a maintainer privately"; never an internal URL, a
private repository name or a ticket link.

This applies equally to a person and to an AI agent acting for one. An agent's output is not
exempt, and its own confidence that the text is clean is not a check. Agents and agent loops
follow the binding version of this rule in [AGENTS.md](AGENTS.md#before-you-publish).

If something on this list does get published, editing or deleting it does not undo it, and a
follow-up commit on the same branch does not remove it from history. Do not edit, delete or
post about it yourself: tell a maintainer privately (see below) what was published and where,
and leave the clean-up to them. If a leaked credential is your own, revoke it at once as well;
an agent leaves that to the person who runs it, as AGENTS.md says.

## Security problems

Never report a security problem in a public issue, pull request or comment. Contact a
maintainer privately. If you have no private channel, open an issue that asks only for a
private contact, with no details of the problem, and a maintainer will reach out.

## Practical notes

- License: Apache-2.0 (see [LICENSE](LICENSE)). By contributing you agree your contribution is
  licensed the same.
- Keep changes focused. A pull request that does one thing, with a linking issue, is
  reviewable; a pull request that refactors adjacent code while doing something else forces
  the maintainer to review the unrelated change under time pressure.
- Keep the number of pull requests you have open here at once small. Fewer, well-scoped
  changes land faster.
- Bring a branch up to date with a merge, not a rebase or a force-push.

This page is adapted from the [Assay project's contributing guide](https://github.com/medici-finance/assay/blob/main/CONTRIBUTING.md).
