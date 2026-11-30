# Assay PR Agent

A standalone reviewer for GitHub pull requests, GitLab merge requests and local branches. This project adapts the review rubric, diff formatter and tokenizer setup from [PR-Agent](https://github.com/the-pr-agent/pr-agent). Their MIT license and the adaptation notes are included with the [vendored files](src/cursor_pr/vendor/README.md). Choose Cursor Agent, Claude Code, or Codex CLI for inference. The `pr-agent-forge` helper uses Assay’s Go library for authenticated forge access when you use a change number. Local and CI runs require only the Git objects. A `/visual-review` comment asks instead for a map of where a diff is worth reading and a short explanation of the change.

## Security model

The reviewer reads changes written by people who need no access to your deployment, and it posts under your reviewer identity. What sets it apart, at a glance:

- Deterministic checks run first at zero model tokens: ShellCheck, actionlint, Hadolint, zizmor, OSV-Scanner and, when configured, Assay's Go analysis report.
- One bounded model call per review, under a token budget of 6,000 estimated input tokens by default, with at most six findings by default (`REVIEW_MAX_FINDINGS`).
- Bounded Qualgen history advisories for files shown in the prompt, with additional advisories in the review report.
- Hardened for hostile pull requests: a requester allowlist for comment triggers, model tools disabled, untrusted input labelled, and a posted comment that is flattened and quoted as code.

The rest of this section states what the code enforces, in the order a request meets it. The sections after it cover installation and operation.

### Who can start a comment-triggered review

The poller queues a review only when a new comment on an open change meets all of these requirements:

- The body is `/review` and nothing else apart from surrounding whitespace. A quoted or decorated command such as `> /review` or `/review please` is an ordinary comment.
- The author's numeric account ID is in the project's `requester_ids`. Setup resolves usernames to IDs once. The list is the control on who can spend model budget; nothing limits a listed account beyond one review per comment.
- The comment is unedited, with equal created and updated timestamps, and is not older than the project's activation.
- On GitHub, the author type is `User`, which refuses bots, organizations and mannequins, and the comment URL is that change's `#issuecomment-<id>`.
- On GitLab, the conversation list that the forge helper reads omits note visibility and rounds timestamps to seconds, so the one otherwise eligible note is looked up once through the API with the reviewer token. It must be a non-internal, non-system note on that merge request, by the same author, with the same body and unedited according to the API's timestamps. The lookup rejects authors marked as bots. Allowlist human accounts because the API can omit the bot flag.

A failed GitLab lookup is retried on the next poll, and a note that fails the lookup's checks, or that the lookup no longer finds, is recorded as ignored. Each comment starts at most one review, and when the review starts the change must still be open at its configured URL. A poll never calls the model. Operators can also run `cursor-review --change ... --post` directly. This uses the configured project and reviewer credentials and does not require a request comment or check its author allowlist.

### What the model can and cannot do

Each review can make one inference invocation of the selected provider CLI, with a 120-second timeout and no retry or fallback. If the prompt exceeds the token limit, inference is skipped and the review returns `over-budget` (see [Cost and coverage](#cost-and-coverage)). Direct Cursor runs can perform a separate account check before estimating the prompt. The answer must be one successful result of at most 32,768 characters with at most the configured number of findings, six by default. Tools are disabled per provider:

- **Cursor** — `cursor-agent -p --mode=ask` in a temporary workspace holding a written `.cursor/cli.json` with an empty allow list and a deny list for shell, file read, file write, web fetch and MCP tools.
- **Claude Code** — `claude -p --tools "" --strict-mcp-config --max-turns 1 --no-session-persistence`.
- **Codex** — `codex exec --ephemeral --sandbox read-only`, with the shell tool, unified exec, multi-agent, apps and web search disabled and user configuration and rules ignored.

The CLI receives an allow-listed environment: its own provider's key or sign-in profile and the path, locale, configuration, temporary, proxy and TLS settings. Forge credentials, CI secrets and other providers' keys are not in that environment, and no repository is present in its workspace.

### Untrusted input and evidence binding

The regular prompt contains PR-Agent's review rubric, scanner diagnostics that fall on shown lines, and the diff hunks. It can include the forge's title and description when available, or recent commit messages in a local or CI review. Mid and max can add surrounding code and other bounded context. Max can also include eligible conversation comments, excluding internal GitLab notes and earlier review summaries. Qualgen advisories may appear for files shown in the prompt. Hadolint, zizmor and OSV-Scanner output stays in the report. The prompt labels the diagnostics, patch and context as `untrusted data` and instructs the model to work without tools. The reviewer checks the change before and after reading its file list and refuses it if the head moves.

A finding is accepted only if it names a reviewed file and cites a contiguous range of head lines that the shown hunks contain. A finding that fails this is dropped and counted in the summary, and the rest of the review stands; when none passes, the review ends as `findings-dropped`. An answer that is not a valid review as a whole ends it as `model-unavailable`, and its scanner results are still posted. A file name containing a C0 control character (below U+0020), or a duplicate file name, stops the review before the model is called.

### The posted comment

The reviewer's only forge write is one ordinary conversation comment, which the `pr-agent-forge` helper posts through Assay's forge library under the reviewer credential ([Publish a summary](#publish-a-summary)). It never submits a review verdict, approves, merges or edits a change. Before writing, the library checks that the repository's live visibility is within the project's configured `visibility`, that the change is still open and that its head is still the reviewed SHA. It also scans the body for an impersonated ruling by the configured operator, personal-data shapes and, on internal and public projects, references to private repositories and `REVIEW_WITHHELD_IDENTIFIERS`, and it refuses a body over 16 KiB. Once the agent writes a receipt to the state volume, it suppresses an identical retry for the same change and head, including after a restart. An interruption between forge acceptance and saving the receipt can result in a duplicate.

Every pull request path, model title and message, scanner rule and message, and Qualgen notice is quoted as a code span. Its delimiters are one backtick longer than any run inside the text, and an inner space at each end keeps backticks in the text from joining the delimiters. That keeps Markdown, links and `@mentions` in those strings literal. Line breaks are collapsed in every line of the comment, so none of those strings can add a line, start a forge quick action or open a multi-line construct. The Hadolint, zizmor and OSV-Scanner summary shows at most 30 rows of 450 characters, and the Qualgen list at most 20 entries of 500 characters. The forge helper refuses a body over 16 KiB, so a comment that would exceed it is shortened instead. In a regular review the reviewer reserves space for each finding's location, title and at least 140 characters of its message, or the whole message when shorter. It shares the remaining space among the findings and says when a message was shortened. When that is not enough, or in a higher tier, every finding keeps a 60-character title and a 140-character message, and scanner, history and coverage rows that do not fit are counted as omitted. A comment that still exceeds the limit is not posted and the review reports a publication failure.

### Local scanners

ShellCheck, actionlint, Hadolint, zizmor and OSV-Scanner never read the checkout's working tree or follow a link. Each receives an immutable Git blob from the reviewed revision: ShellCheck and actionlint on standard input in an empty temporary directory, the other three as a file in a temporary directory with an environment of only `PATH` and `HOME` (plus the advisory database cache for OSV-Scanner). Each run has a timeout and a size cap, and Hadolint, zizmor and OSV-Scanner refuse anything that is not a regular file, such as a symlink or a submodule. For a managed checkout whose reviewed commit is missing locally, the reviewer fetches only that change's ref into a temporary checkout, uses it only if its SHA matches, and discards it. Nothing from the change is built or executed.

### CI artifacts

Hadolint, zizmor, OSV-Scanner and the Go analysis report can come from CI instead. A report is accepted only from the producer named for the project (`go_analysis` only when you set it) and from a finished run for the reviewed source commit. Downloads are capped at 8 MiB, follow redirects by hand over HTTPS, and the forge token is dropped before any redirect target is requested. The Go report must carry the `go-analysis/v1` schema, the repository, the reviewed source SHA, complete coverage and agreeing totals, exit code and gate. For Hadolint, zizmor and OSV-Scanner, an unusable or missing CI report triggers a local scan when the source and scanner are available. If coverage still cannot be obtained, the summary says `could not check`. The reviewer continues without unusable Go analysis evidence. Use producers whose pipeline definitions and outputs your team controls, including when relying on default scanner producer names. A name and matching SHA alone do not establish producer trust. [Use the Go report in a comment-triggered review](#use-the-go-report-in-a-comment-triggered-review) describes the Go analysis setup.

### Credential custody

Forge access always uses the reviewer credential from setup or the container environment. Before it polls, syncs or reviews, the agent copies that credential into a private runtime directory (in `/dev/shm` under Docker) and removes the credential variables from its own environment. On GitHub, the forge helper exchanges the App private key for an installation token restricted to the one repository, which the agent reuses until five minutes before it expires; on GitLab the configured reviewer token is used as it is, and nothing is rotated. The helper receives the credential on standard input for each call, and the GitLab note lookup, CI artifact downloads and git-sync read the same runtime copies. Every forge and provider credential file the agent writes, including those runtime copies, is plaintext, mode 0600 and replaced by an atomic rename. The agent removes recognized provider API keys, `REVIEW_FORGE_*` variables and recognized forge secret and TLS inputs from the environments of its forge helper, Git commands and ShellCheck and actionlint scanners. Keep unrelated credentials such as `GH_TOKEN` out of the service environment because those child processes can inherit them.

The state volume holds the setup's credentials, the request queue, the cache, the publication receipts and Qualgen's history. Follow the existing advice to [protect the volume and its backups](#interactive-setup), to [treat the sign-in volume as a credential](#review-provider) and to [keep the state volume private](#qualgen-history-advisories).

### Deployment hardening

Discovery is polling only: there is no webhook, the reviewer and sync services publish no port, and the GitHub App is created with an inactive webhook and no events. The reviewer mounts the checkout volume read-only; only the sync service writes to it.

`compose.yaml` and the Kubernetes manifests run every container with a read-only root filesystem, all capabilities dropped and no privilege escalation, with a 1 GiB temporary mount on `/tmp`. The manifests also set a non-root user, the runtime's default seccomp profile, no service account token and a `restricted` pod-security namespace, and define the `pr-agent-egress` NetworkPolicy: egress only, to DNS on port 53 and otherwise to the public internet, with RFC1918, CGNAT and link-local ranges (which include cloud metadata addresses) and IPv6 unique-local and link-local ranges blocked. [`k8s/README.md`](k8s/README.md) covers a forge or proxy on a private network and the policy's node-traffic limit.

The image runs as UID 10001 and installs the Cursor Agent CLI from a release tarball pinned by version and SHA-256 digest, as it already does for Qualgen, Hadolint, zizmor and OSV-Scanner, instead of the `cursor.com/install` script that always fetches the current release. The forge helper is compiled from an Assay source commit pinned in the Dockerfile. The plain `docker run` commands in this README do not pass the equivalent runtime flags.

### Limits

A finding is still model output written after reading attacker-supplied code, so findings are advisory: prompt injection can change what the one comment says inside its code spans, or talk the model out of reporting, and a person decides what to do with a change. The tool restrictions are flags and configuration that each provider CLI enforces, not a sandbox this agent applies to the CLI process, which controls its own system context and requests. The scanners run as the service user without a filesystem sandbox, and ShellCheck and actionlint also inherit the filtered service environment, so a compromise of any scanner could read the credential files the service holds. Only line breaks are removed from posted text; other control and formatting characters, such as bidirectional overrides, pass through. The state volume holds credentials and repository history. The forge data behind the trigger checks, the GitHub token exchange and the visibility, head and body checks on a post are the behaviour of Assay's forge library, built into the helper from the pinned commit.

## Install with Docker Compose

Start the containers from this checkout, then attach to the installer:

```sh
docker compose up -d --build
docker compose attach setup
```

Press **Enter** in the attached terminal. It prints a random **setup key** and the local URL; open `http://127.0.0.1:8765/`, enter the key, and the page keeps it in a session cookie. Set the repository, permitted requester IDs and review provider in the browser. Follow the provider’s sign-in prompts in the same terminal. Leave checkout paths blank for automatic sync. The sync and review services wait for the first save and reload subsequent saves between cycles.

Once a setup is saved, the same page opens on its settings instead of the wizard. Change one setting at a time: each row has its own **Change** and **Save**, and a save replaces the saved configuration, so the sync and review services reload it between cycles like a wizard save. The page edits the prompt budget of a review and of a visual review, the findings cap of each review tier, the polling, sync and history intervals, the longest wait before a quiet change is read again, OSV database downloads, the model, the Cursor billing team, the operator, the GitHub App IDs, each repository’s requesters, visibility, Go analysis producer and scanner CI settings, and credentials, which are replaced but never shown. A setting supplied as an environment variable of the setup container is listed read-only with the variable's name (never a credential's value), because the environment wins; to change it, change that variable. The credential and Cursor team rows follow the provider and sign-in method that environment selects. The page sees only the setup container's environment; the sync and reviewer services read their own. To add or remove a repository, or to change the provider or sign-in method, click **Run the setup wizard**; the page returns when the wizard saves.

To return to your shell, type **q** and press **Enter** at the manager menu, while the browser wizard is waiting for an answer or on the settings page. You can also click **Quit setup** or **Close settings** in the browser, or enter **/quit** at a terminal wizard prompt. Quitting closes the installer and discards unfinished edits. The reviewer and sync services keep running with the last saved configuration. To reopen setup, run `docker compose start setup && docker compose attach setup`. Press **r** for a fresh provider login.

The setup service publishes its browser port on `127.0.0.1:8765` and opens the listener during a wizard session. For a remote Docker host, forward that loopback port to port 8765 on your workstation. The key is regenerated for every wizard session. If you lose it, click **Print key to console** on the page and read the reprinted key from the attached terminal. Treat that terminal as a credential. The setup service disables Docker log retention for interactive sign-in. Use `docker compose logs sync reviewer` for worker logs. The optional `./install.sh` builds or pulls the image and attaches to the same manager.

To run just the manager from a locally built image, without Compose:

```sh
docker build --platform linux/amd64 -t assay-pr-agent .
docker run -dit --name review-setup --platform linux/amd64 --log-driver none \
  -p 127.0.0.1:8765:8765 -e REVIEW_SETUP_BIND=0.0.0.0 \
  -v review-state:/state -v review-repos:/repos:ro assay-pr-agent manage
docker attach review-setup
```

Use the same state and checkout volumes for the sync and reviewer containers. Compose manages all three services for you. The attachable manager is available when building this checkout.

The setup page listens on port 8765. To use another, set `REVIEW_SETUP_PORT` in the container and publish that port instead. When the host publishes the container's port under a different number (`-p 127.0.0.1:9000:8765`), set `REVIEW_SETUP_PUBLIC_PORT=9000`: the page accepts requests addressed to that port, prints that address, and a GitHub App registered from it is sent back there. It defaults to the port the page listens on. A port browsers refuse to open, such as 6000 or 10080, is refused at startup.

### Connect a forge

- **GitHub** — Choose **create** and register the private App under the personal or organization account that owns the repositories. Approve the permissions on GitHub, return to setup, and install the App on the selected repositories. The installer exchanges the single-use manifest code for the App ID and private key and verifies the installation ID against each repository. It requests contents, Actions and Issues read access and pull request write access. Issues read lets the App read the repositories' issues; the `eyes` marker on a review request needs Issues write, which setup does not request (see [Request a review in a PR or MR](#request-a-review-in-a-pr-or-mr)). An App created by an earlier setup does not gain Issues read on its own: the App's owner adds it under **Permissions & events** on the App's settings page, and the owner of the installation then reviews and accepts the updated permissions on the installation. Until then the App keeps its old permissions. Review discovery still uses polling. Choose **existing** to import an existing App. [GitHub manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)
- **GitLab** — Enter the HTTPS **base URL** of the instance (default `https://gitlab.com`), including its port or installation path, for example `https://git.example:8443/gitlab`. Enter the project as `group/project`. Choose **create** and supply an authorized personal access token with `api` scope once. Setup creates a Reporter project access token, or a group access token for multiple projects in the same group, with `api` and `read_repository` scopes. Project creation requires a Maintainer or Owner, group creation requires a group Owner, and the instance must support access tokens. The reviewer stores the resulting service token. The bootstrap PAT is used only for creation. For projects spanning groups, choose **existing** and supply a token with the required access. GitLab applies its token expiry policy. [Project access tokens](https://docs.gitlab.com/api/project_access_tokens/) · [Group access tokens](https://docs.gitlab.com/api/group_access_tokens/)
- **GitLab TLS** — Import a PEM private CA bundle if the instance uses private PKI. You can also import a PEM X.509 certificate revocation list (CRL). Setup applies trust to token creation, API reads and artifacts. Assay tools and git-sync use a container-local HAProxy TLS connection to the configured instance with hostname, chain and CRL verification. Replace the CRL in the manager before it expires. A missing applicable or expired CRL blocks the verified connection. If a TLS setting is supplied via a mounted file, roll both workers after replacing it.

If setup stops after creating a remote credential, select **create** again for the same scope to resume from the protected state volume. Replacing an active credential creates a new one. After the workers have switched, revoke the old token or retire the old App in the forge.

### Review provider

| `REVIEW_PROVIDER` | Command | Credential |
|---|---|---|
| `cursor` (default) | `cursor-agent -p --mode=ask` | Cursor CLI login or `CURSOR_API_KEY` |
| `claude` | `claude -p` with tools disabled and one turn | Claude subscription login or `ANTHROPIC_API_KEY` |
| `codex` | `codex exec` in an ephemeral read-only session with shell and web search disabled | ChatGPT device login or `CODEX_API_KEY` |

For new provider configurations the wizard defaults to CLI sign-in. Existing API-key configurations keep their current method. In the terminal the container runs `cursor-agent login`, `codex login --device-auth` or `claude auth login --claudeai`. Follow the CLI’s link in your own browser and enter the code where the provider directs you. Codex device login may need to be enabled by your workspace administrator. For Claude, sign in directly to the bundled Claude Code CLI with your own subscription. Configure your own forge requester IDs for this installation. Each person using subscription billing should use their own signed-in instance. The CLI handles the authorization code and stores its own session. [Codex authentication](https://developers.openai.com/codex/auth/) · [Claude authentication](https://code.claude.com/docs/en/authentication) · [Using Claude Code in other products](https://code.claude.com/docs/en/legal-and-compliance#can-customers-offer-claude-code-in-their-products)

Compose shares the writable `provider-login` volume between setup and reviewer. Protect it like a credential. The sync sidecar has no mount for this volume. The reviewer checks sign-in on startup. To switch accounts, attach to setup and press **r**. Use the browser to confirm the repository list and Cursor team. For plain Docker the default location is inside the existing state volume at `/state/provider-login`. To mount a separate writable directory, set `REVIEW_LOGIN_DIR` identically for setup and reviewer.

For an environment-only deployment set `REVIEW_PROVIDER` to `cursor`, `codex` or `claude` and `REVIEW_AUTH_MODE=login`, then run the image once with `-it`, the persistent volumes, and the `login` command before starting the reviewer. For unattended API-key provisioning, set `REVIEW_AUTH_MODE=api-key` (the environment default). Each API key also supports a `_FILE` setting. Use `REVIEW_MODEL` to specify a model offered by the selected provider. A regular review uses at most one inference call. Higher tiers share their token budget across multiple calls. CLIs control their own system context, internal requests and billing. Output includes `provider`, `model_invocations` and available `model_usage`. Existing consumers can also read the deprecated `cursor_invocations` and `cursor_usage` fields for Cursor-specific activity. The cache separates providers and Cursor teams.

Cursor setup uses the CLI's `team list` and `team switch` commands. With multiple eligible teams you choose a numeric ID. With one, the installer selects it automatically. An empty membership list uses personal scope. An account with memberships but no selectable team fails setup. The service rechecks the configured account at startup and verifies the active team in an isolated Cursor configuration. For environment-only deployment set `REVIEW_CURSOR_TEAM_ID` when the account has multiple eligible teams. A failed membership lookup or selection stops startup before any review. These checks use Cursor's account service without starting an inference request.

### Automatic repository sync

Compose runs Kubernetes `git-sync` in a separate container with write access to the checkout volume. For each managed project it refreshes the remote default branch with full history, using the existing Assay reviewer credential, and atomically switches the `current` symlink. The reviewer mounts the volume read-only. Allow repository contents read access for the GitHub App or GitLab repository read access for its token. The sync interval defaults to 120 seconds (`REVIEW_SYNC_SECONDS` on the sync service). Polling uses the forge's PR/MR diff directly. When a requested review needs a local static scan and its commit is missing locally, the reviewer uses git-sync to fetch just that change ref into a temporary checkout, verifies its SHA, and discards it after scanning. A moved or unavailable ref is reported as incomplete coverage.

In `REVIEW_PROJECTS`, use `"managed": true` in place of a checkout path for a managed clone, or keep your existing absolute `checkout` and bind mount. With Compose, mount custom checkout paths in both services. The sync service leaves operator-managed checkouts alone. Private repositories retain a local copy of their history on the checkout volume.

## Request a review in a PR or MR

Post a new comment containing just `/review` on an open GitHub PR or GitLab MR to use the project’s default review depth. Use `/review-regular`, `/review-mid` or `/review-max` to select a specific depth. See [Review tiers](#review-tiers). The service polls the configured projects every two minutes by default. It accepts new requests from the human accounts you configure and posts the result on the reviewed head. Setup takes GitHub or GitLab usernames and stores their numeric account IDs. A poll uses zero model tokens. Requests run one at a time with the selected tier’s budget and the shared cache.

The helper lists open changes on every cycle and reads their conversations, including changes with no new commits, but no longer all of them on every cycle. A change the poller has not read before is read at once. After that it is read again after the poll interval, and each complete read that finds nothing new and sees the same number of comments and the same newest comment doubles that wait, up to `REVIEW_POLL_IDLE_MAX_SECONDS` (900 seconds by default, set as an environment variable on the reviewer). A change whose comments changed since the previous read, or that just had a request, goes back to the poll interval. A value no larger than the poll interval turns this off: every change is read on every cycle, and the saved waits are dropped at that start. A new `/review` on a quiet change is picked up on the next cycle that reads it. The change is due within 15 minutes by default, and the time to detect the request also includes any time spent running the previous cycle, including queued reviews, and waiting for the next cycle to start. An incomplete read is repeated on the next cycle and never lengthens the wait. The schedule is stored in the state volume, so a restart keeps it. Each cycle logs how many changes it read and how many it left for later. Set `REVIEW_POLL_IDLE_MAX_SECONDS` equal to the poll interval to read every open change on every cycle, as before. The poller skips old commands, edits detectable from the forge timestamps, bot responses and ordinary messages. For GitLab, an otherwise eligible command gets a single [GitLab note lookup](https://docs.gitlab.com/api/notes/#retrieve-a-merge-request-note), using the configured GitLab reviewer credential and instance. Internal and system notes cannot start a review.

Each project starts watching at its first activation. Keep the state volume across restarts to pick up requests posted during downtime on still-open changes. Queued reviews survive a restart. On restart, the poller keeps the latest confirmed summary recorded for an interrupted replacement. It requeues a first attempt when the prepared report can resume or the review has yet to post a summary, and requeues a replacement once when its summary is confirmed on its own head and its prepared report can finish the remaining writes. A request's row in the queue (`<state>/requests.sqlite3`) keeps its status, how often it was started, the head its review resolved and any prepared report still awaiting publication. The review writes that head to the row before the model is called, and writes how it ended to the row before it exits. A restart is held to the head in its row. A running review with inline comments enabled can use its second attempt to review a replacement head when publication detects a push. If a requeued review finds another head, it keeps any confirmed summary on the earlier head. Without a confirmed summary, the poller logs a failure and a fresh command is needed for the original depth. A replay uses the prepared report without invoking the model. If the summary was confirmed, the replay skips the summary post and attempts the remaining work on that head. A request is started at most twice, plus that one replay of a confirmed replacement, which runs no model. After two interrupted attempts without a confirmed summary to recover, the poller logs a failure and requires a fresh command for the original depth. A review that was running when a version that kept no head stopped is marked failed as well, because the head it started at is unknown. A review that finished after its poller was killed keeps its own outcome, so a restart never repeats a review that ran but could not publish its result; post the explicit command for the original depth to retry it. Duplicate reads do not incur another model call. A deleted comment or a change closed between polls may never be observed. For a quiet change that is the time until its next read, up to `REVIEW_POLL_IDLE_MAX_SECONDS`, so a `/review` posted on it and followed by a merge or close within that time is not seen.

While a request is queued or running, the reviewer marks it on the forge so the requester can see that it was accepted: on GitHub with an `eyes` reaction on the `/review` comment, on GitLab with an `hourglass` award emoji on the merge request. The poller removes the marker after the review finishes. On GitLab the award belongs to the merge request and stays while another request on it is waiting. If the review could not be completed or published, the reviewer also posts one ordinary comment that says the request was not completed, links the request it answers, and names the command to retry the same depth.

The poller keeps nothing about a marker. Whether a request is marked is the forge’s to say: marking twice does no harm, and to remove a marker the poller asks the forge for its own one and deletes it. So a poller that stopped at any point, or an answer that never arrived, leaves nothing out of step. A request is marked after the read of the forge in which it was found, before any review starts; one that was queued when a poller stopped, or was waiting when a version without markers was upgraded, is marked the same way at the next start. What a finished request still owes, its marker’s removal and after a failure its notice, is stored with the queue until done. Each of the two is tried again while the poller runs and after a restart: after a minute, then after twice as long each time up to an hour, and given up after twelve tries, about six hours, with a log line. They are counted apart, so a removal that keeps failing cannot use up the notice’s tries, nor the other way round. A removal the forge refuses for good ends at once, with a log line unless the comment or merge request is simply gone.

A forge that answers slowly does not hold the queue back. Every marker and notice call runs under a deadline: 20 seconds per cycle for the markers to write, 20 for what earlier requests still owe, 5 for a request’s marker just before its review if it has none yet, and 20 for its removal and notice right after. After a failed review the notice goes first, then the removal. A removal or notice of which nothing could start in time is done in a later cycle and is not counted as a failed try; once any call of it started it counts, even if the time ran out partway. On GitHub, asking for the reaction can write it, so its deletion gets five seconds more when the time is up. Each request to the forge API is given up when its time is over, also when the forge keeps the response open by sending a little at a time; while such a request is still open no other is started to that forge, which is not counted as a try, so it costs one connection and not one per call, and other forges are not held up. Known limit: such a request cannot be stopped from outside, so for as long as a forge keeps one open, the markers and removals for that forge wait, without being counted as tries, and are made once it ends. Reviews, notices and other forges go on meanwhile. One call is never cut short: the helper run that publishes a failure notice starts only within its deadline and then has its usual 45 seconds, because stopping it just after the forge took the comment would post the notice again later.

The `pr-agent-forge` helper has no reaction operation, so the marker is the poller’s one direct write to a forge API: it uses the reviewer credential against the GitHub or GitLab REST API, with the same limits as the note lookup. The failure comment goes through the helper like a review, on the change’s current head, once per request and head. For the marker the GitHub App needs **Issues** write permission. The manifest that setup creates requests Issues read only, so raise it to read and write by hand: the App's owner changes it under **Permissions & events** on the App's settings page, and the owner of the installation accepts the updated permissions on the installation before the marker appears. On GitLab the award needs only project membership, so the Reporter token that setup creates is enough. A marker that cannot be added or removed produces a log line per attempt, with the HTTP status or the kind of error, within the bounds above, and nothing more: the request is neither dropped nor failed because of it. Without the permission that is one line per request.

Only one poller may use a state volume. A second poller on the same volume waits up to 15 seconds for the lock, which covers a poller that was just stopped and whose last review is still being ended, and then exits with `Another poller is already running on this state volume`, because it would otherwise take the first poller’s running reviews for interrupted ones and run them again. Stop the old poller before starting its replacement, as the Compose and Kubernetes deployments in this repository do. A queued review does not outlive its poller. The poller starts each review under a small supervisor process, which ends the review and every command the review started when the poller is gone, however it stopped, and when the review has run for 30 minutes. The supervisor, the review and its commands form one process group apart from the poller's, so a signal meant for the poller, from a terminal or an operator, reaches none of them directly, and the review's input is not the poller's. It asks first, so that the review removes its temporary files, and ends it outright five seconds later. The supervisor and the review hold the lock as well, so a replacement poller starts only once the interrupted review is gone, and then queues its request again. In the container the poller is the first process, so stopping it stops everything in any case; the supervisor matters where the poller runs outside one. The state volume must support `flock`: a poller that cannot take the lock exits with `Polling lock:` and the reason. Versions before the lock do not take it, so stop a poller of such a version completely before the first start of this one. Started beside it, this version would mark the review the old poller is running as failed.

### Request a shepherd

A deployment can accept two extra top-level commands from its configured human requesters. To enable intake, give the poller a private, persistent ledger directory via `SHEPHERD_STATE_DIR` (absolute path, owned by its service UID, mode 0700). The reviewer's handoff API opens that same ledger. Workers connect over authenticated HTTPS and have private journals. Use one poller for the ledger. Keep the worker's branch-write credentials outside the reviewer. The default deployment leaves intake off.

Post `/shepherd` to adopt an existing open change, or `/shepherd stop` to cancel its active run. The poller checks both commands with the existing requester, comment and GitLab visibility rules. The first activation records when listening starts. Fresh commands after that time survive a restart. GitHub comment times are whole seconds, so there a command posted in the activation's own second counts as after it; GitLab's single-note lookup compares the exact time. Stops take effect once the poller sees them. Repeating a start during an active run preserves its spend and owner. After a stop or terminal result, a new start opens a fresh run. GitHub reports whole-second timestamps, so there post the new start in a later second than the terminal result so that it can be distinguished from an earlier duplicate. On GitLab the poller compares the note's full-precision time from its single-note lookup. Keep the reviewer ledger and each worker journal private and persistent across restarts. To shut down shepherding entirely, stop the worker and remove the poller's opt-in setting.

The worker can request one independent regular review per adoption and commit. The poller binds the review to the requested SHA before inference and returns its result privately. Each review reserves the full effective regular review input-token budget before it starts, including cached and interrupted attempts. Repair prompts and reviews share one cumulative `SHEPHERD_MAX_INPUT_TOKENS` allowance per adoption (default five times the effective regular review budget). Set the same allowance on both services. Polling and waiting use zero model tokens. Partial coverage, interrupted reviews and exhausted budgets remain explicit in the receipt. The queue holds pointers, counters and review evidence and contains no forge credentials.

An operator with access to the original GitHub worker can run
`python -I -m cursor_pr.shepherd_worker --recheck CHANGE ADOPTION` with that worker's environment.
The two numbers are the pull request and the original adoption comment ID. The command checks
evidence once after an adoption reaches its deadline. It supports one explicitly required external
GitHub App check run that the worker saw queued or in progress, with a complete clean private
review of the same head and immutable target preimage. The head must be the last admitted push
confirmed for that adoption. While the adoption remains active, observing an eligible newer
candidate replaces the older observation and keeps the original deadline and allowance.
The command compares the recorded run, head, target, base, review
policy and requester authority before reporting the result. The review policy covers the review
rubric and the governance rubric. The private review also records a digest of the trusted
guidance it applied, which the target commit fixes. The digest includes the repository's default branch,
and a recheck that finds a different one reports `unavailable`. The review reads the default
branch once and uses that value both to decide whether guidance applies and in the digest. The
recheck reads it at the start and again just before it reports `passed`. An empty rule file counts
as read, with no rules. Only a full review is sealed: a
reviewed state with every check and scanner complete. A review whose guidance did not load completely,
or that has a policy-file finding, is never certified clean. A stopped, revoked, moved or
incompletely read change cannot get a passing result. The reviewer refreshes a nonsecret policy
digest in the shared ledger each poll and withdraws it on normal exit. A missing digest or one
older than ten minutes prevents a recheck, so keep the poll interval and cycle well under ten
minutes where rechecks are wanted. The handoff service needs no reviewer configuration
or credential mounts for this check.

The command returns JSON. It leaves the original adoption and budget intact and writes no forge
comment. A successful result reports that the named check passed for the recorded snapshot.
A repeat within the 24-hour recheck window returns the original outcome as historical and exits
nonzero without another forge request. Interrupted attempts consume the one-shot allowance. Older terminal records, GitLab,
GitHub Actions' shared App, absent check runs, replacement runs and multiple required checks
are outside this supported case. The recheck reads one page of conversation comments for stop
commands, so a pull request with 100 or more of them always ends `unconfirmed`. Keep the configured external App under maintainer control.

After an adoption ends with an unconfirmed push, the handoff ledger allows at most three
reconciliation probes. If they end without a confirmed result, the worker posts a receipt with
the admitted candidate SHA and asks for maintainer inspection. The ledger keeps the receipt
across restarts and unreadable worker journals. The worker rechecks the ledger before posting.
A final observation that settles during the forge request can still race the notice. A later
landed or confirmed-absent receipt for the same SHA resolves the earlier unknown outcome. If the
unknown notice was never confirmed as posted, the absence receipt does not claim to resolve it.
Reconciliation cannot restart the adoption or spend its model budget.

### Evidence that can start a shepherd repair

The private review records whether a finding came from a model or a scanner, whether its quote
matched the exact head, and whether a separate verification pass confirmed it. A matching quote
alone leaves the finding advisory. The private regular review keeps its existing token budget
and does not start an additional verification pass.

For an automatic edit, the worker requires separate verification with a matching quote, or a
local parser showing that a modified regular Python source file has a syntax error its immutable
preimage did not have. The parser reads bytes from Git and executes no source code. The repository
root must have a `.python-version`, and it and every nested `.python-version` between the root and
the source file must be unchanged regular Git blobs that pin the reviewer's Python major and minor
version. The nearest pin alone does not say which interpreter runs a file: CI started at the root
can import a module under a nested pin. A missing, changed or mismatched pin anywhere on that path,
or a shebang in either revision, leaves the syntax finding advisory. At least one corroborated
finding must name a file in the actual bounded repair capture after path, mode and content checks.
The proposal can edit another captured allowlisted file when the change requires a companion edit.

A configured Go analysis producer and a matching head and repository establish which CI report
was read. They do not prove the pull request was isolated from its producer or artifacts, so
CI diagnostics and summaries remain advisory for repair admission. Standalone forge comments,
local report files and older records without provenance also remain advisory. Unresolved advice
goes to a maintainer before the worker spends a repair attempt or marks the change ready.
So does a policy-file finding, such as a change to review, CI, ownership or scanner policy:
while one is open, the worker hands off and the handoff service refuses both readiness and a
repair reservation. A review stored by an earlier version, which did not record policy
findings, counts as having one. The first process of this version to open the ledger marks where
those reviews end, so stop every earlier poller, worker and handoff service before upgrading any of them, and do not
run an earlier version against the ledger afterwards.
The current model finding format carries no machine-check identifier. A finding with similar text
or a nearby location cannot dismiss an advisory as a duplicate of a parser diagnostic.
An allowlisted human's verified `/shepherd` command starts the adoption and is recorded separately
in its ledger and the private worker journal. It grants permission to process the change within
the adoption limits. The independent review still supplies corroboration for the defect that
triggers an edit. The handoff service also checks the independent review before charging a repair
attempt or admitting its push. Other suggestions go to the maintainer for a decision.

See the [handoff deployment and migration guide](k8s/shepherd/README.md) for the Kubernetes overlay, optional Compose services and offline cutover.

### Run the shepherd worker

Run one instance per project using the same image as the reviewer. Give each role its own persistent volume at `SHEPHERD_STATE_DIR`. The worker needs its own project configuration, model credential or login volume, and a short-lived worker token with read access to the change, discussions and CI, plus permission to post PR/MR notes and fast-forward the permitted source branches. Keep the reviewer’s configuration and credentials on the reviewer. Restrict the worker identity to the intended repository without branch-protection bypass. Rotate its token by restarting the worker with a fresh secret.

For example, run the following **inside the worker container** after mounting its secret files, projected settings and private journal. The project key is the forge name followed by the project URL without `https://`. Use matching requester IDs, visibility, input-token limit and cumulative limit in both services.

```sh
export SHEPHERD_PROJECT=github/github.com/example/service
export SHEPHERD_BRANCH_PREFIX=work/
export SHEPHERD_TOKEN_FILE=/run/secrets/shepherd-token
export SHEPHERD_STATE_DIR=/worker/private
export SHEPHERD_SETTINGS_FILE=/etc/assay/settings/settings.json
export SHEPHERD_HANDOFF_URL=https://pr-agent-handoff:8443
export SHEPHERD_HANDOFF_CA_FILE=/run/handoff/ca.crt
export SHEPHERD_HANDOFF_TOKEN_FILE=/run/handoff/token
export SHEPHERD_REQUIRED_CHECKS='["15368/unit-tests"]'
export REVIEW_PROJECTS='[{"provider":"github","url":"https://github.com/example/service","requester_ids":[12345],"managed":true,"visibility":"private"}]'
export REVIEW_MAX_INPUT_TOKENS=6000
export SHEPHERD_MAX_INPUT_TOKENS=30000
export SHEPHERD_MAX_ATTEMPTS=2
export SHEPHERD_REPAIR_PATHS='["src/service.py"]'
python -m cursor_pr.shepherd_worker
```

List the exact ordinary source files a worker may edit in `SHEPHERD_REPAIR_PATHS`. An empty list disables model-generated edits. Supply the actual GitHub App ID and check name for each required check run. The worker also inspects the combined status and unresolved review threads. On GitLab it reads the MR head pipeline and its unresolved discussions. Configure a custom CA or CRL by mounting the same trust files used by the reviewer (`gitlab-ca.pem` and/or `gitlab-crl.pem`) in `SHEPHERD_TLS_DIR`. For both forges, configure `REVIEW_PROVIDER`, its existing login or API key, and optionally `REVIEW_MODEL` in the worker environment. The default image entrypoint starts the reviewer; set the worker container entrypoint to `/opt/reviewer/.venv/bin/python` and its arguments to `-m cursor_pr.shepherd_worker`. Add `--once` for a single poll.

The worker adopts same-repository source branches under the configured prefix. It waits for configured CI evidence, requests an independent regular review from the poller, merges a clean base update at most once, and proposes one bounded source edit per attempt. Each successful push starts another independent review. A human push, ambiguous conflict, persistent finding, unresolved human decision, incomplete review or exhausted budget ends the run with a handoff. The worker reports its own commits and the corresponding revert commands. The forge continues to own approvals and merges. Protect the worker's temporary filesystem with a size limit as in the reviewer deployment; Git fetches up to 256 commits of history for each branch.

Progress and terminal reasons survive in JSON files beside the private queue. A forge notice contains the reviewed SHA or repair commit and reserved input-token count. When the forge is unreachable, inspect the journal for the local receipt. A stop takes effect once the poller records it; a push already accepted by the forge remains in branch history. To disable the feature, stop the worker first, then remove the poller's handoff-directory setting and rotate or revoke the worker credential. Preserve the private volume to retain accounting history.

### Review changes automatically

The default `manual` mode accepts review comments only unless an authorized requester subscribes a change and the project configures both automatic review allowlists. Set `auto_review` on a project entry in `REVIEW_PROJECTS` or the persisted project roster to run automatic reviews for specific PR or MR authors and target branches.

```json
"auto_review": {
  "mode": "on-push",
  "contributors": [12345],
  "target_branches": ["main", "release/stable"]
}
```

`once-when-ready` starts one automatic review when the poller first sees an eligible non-draft change, including changes already open when you enable the mode. `on-push` reviews the first eligible head and each new eligible head the poller observes. The two modes use the same history. A previously attempted head is skipped even if the branch later returns to it. The review rebuilds the patch from the exact source and allowed target commits and groups hunks by their exact file path. Both revisions and their full history must be available to the reviewer. A missing commit, ambiguous merge base, or changed eligibility defers the attempt before inference. Managed reviews can fetch the exact source and target revisions and verify their full history in temporary checkouts. Automatic patch construction limits each Git read and source blob to 1 MiB and total Git output to 8 MiB. Use an explicit request if an automatic patch exceeds those limits. Automatic patch construction treats both commit blobs as text regardless of local Git attributes. A binary or undecodable patch counts as incomplete coverage. A file is binary when either side has a NUL in its first 8000 bytes, as Git decides. A filename that is not UTF-8 is listed as a file without coverage, with its bytes and backslashes escaped and `//(not UTF-8)` appended, a suffix no Git path can have. The rest of the change is still reviewed. Checks and comparisons use the verified source and target histories. The reviewer rechecks the source head, target branch and eligibility before each model call, the summary, each status write and each individual inline comment. A later commit on the same target branch does not stop the review, which stays bound to the target commit it compared against. The reviewer records the attempt immediately before its first model call or summary, whichever comes first. If the change loses eligibility during scanning, a later eligible poll can retry the same head. A head whose automatic review fails three times before any attempt is recorded is then tried at most once an hour: an oversized patch, for example, fails the same way each time, while a forge that recovers resumes the review. A new push, or a `/review` comment, reviews the change at once. A forge read that fails during an eligibility recheck is tried once more before the review counts as ineligible. Once either operation may have started, the attempt remains recorded across refusals and restarts. In `once-when-ready` mode this means that a change which is pushed, retargeted or returned to draft after its first model call gets no automatic review: the attempt was spent and nothing is posted. Use `on-push` to review each new head, or ask with a `/review` comment. A refusal after the summary preserves the posted result. Explicit comment requests are independent of this history.

Use exact target branch names and numeric author IDs. On GitHub, only accounts of the User type qualify. On GitLab, a bot author is refused only when the merge request reports it as one, and the author payload may carry no bot flag. Do not list a GitLab project or group access-token bot among the contributors unless its changes should be reviewed. Only open, non-draft changes with a source branch in the target repository qualify. The allowlist checks the change author because polling observes the current head without reliably identifying the push actor. Each poll handles manual and shepherd requests before scanning a rotating set of open changes for up to ten seconds across projects. It dispatches at most one automatic review per cycle. Automatic requests use the project's default review depth (`default_tier`). Set the project to `manual` and remove its automatic review allowlists to disable new automatic attempts, including those for subscribed changes, when the poller loads the changed roster. Restart after editing environment settings or a standalone roster.

Authorized requesters can post `/review subscribe`, `/review unsubscribe`, or `/review status` as a standalone comment. A subscription opts a `manual` project with explicit contributor and target branch allowlists into `on-push` for that change. The project's eligibility rules and an existing `once-when-ready` limit still apply. Unsubscribe stops automatic reviews under any project mode. These commands cost zero model tokens and report the change’s current setting. Preferences survive a restart. The poller confirms a closure with one read of the change's own state when a complete listing no longer shows a change that has a setting. These reads run after the cycle's requests are handled and share ten seconds per cycle across projects. A change that is still open, or whose state cannot be read, keeps its setting, and keeps it if it reappears before a closure was confirmed, even if it was closed and reopened meanwhile. After a confirmed closure, a reopened change uses the project default until someone sets a new preference. Automatic head history survives closure. Manual review requests still work after an unsubscribe. To stop every new automatic attempt, subscriptions included, also remove the project's automatic review allowlists. Under the `forge-write` requester policy these setting commands are still accepted only from the project's listed numeric requester IDs.

An automatic review refreshes its commands before recording the attempt, before each review pass, and before publishing. A stop found during a pass prevents further passes and publication. A provider request already in progress may finish and use tokens. Each refresh lists the change's conversation within 15 seconds. If the listing or a setting command's verification does not finish, the review stops before its next model call or write, as it does for a stop, and a later eligible poll can try a head that was not yet attempted.

After a confirmed close, automatic reviews wait for a complete, verified read of the reopened conversation. Any preference command already present in that read could have preceded closure. The reply names the command to repost after the conversation has been checked. An undecided unsubscribe pauses automatic reviews until a newer confirmed command. A GitLab command from before the reopening that cannot be verified is tried three times after it; an unverified subscribe never holds the reopened change back, and after the third failure the command is dropped and the project default applies. GitLab preference checks run after ordinary review and shepherd work. Each pass shares one five-second deadline, and each verified note response is limited to 128 KiB. When verification runs out of time, the next poll can continue with other threads and notes. Preference replies can arrive on a later poll.

### Verify a repair with a targeted CI result

An operator can set `SHEPHERD_TARGETED_CHECKS` on the project worker to a JSON object of trusted CI producers and exact regression selectors. Use a producer whose CI definition and result metadata the changed branch cannot control.

A repair must not edit its own evidence. Set `SHEPHERD_TARGETED_PATHS` to a JSON list of the repository files that define the selected cases: the test files, their fixtures and helpers. An entry covers the file or directory it names and everything under it. Use literal paths relative to the repository root, without `.`, `..` or empty segments, and without `*` or `?` patterns, which would match no path. Any other printable name is accepted. The worker cannot tell which files a selector depends on, so this list is required whenever `SHEPHERD_TARGETED_CHECKS` is set. The CI definitions `.github/workflows/`, `.github/actions/`, `.gitlab-ci.yml` and `.gitlab/` are always included. The worker refuses to start if a `SHEPHERD_REPAIR_PATHS` entry falls among these files. A repair candidate that changes any of them is handed off to a maintainer before it is pushed. A repair can edit only approved source files: test runner and build configuration such as `conftest.py`, `pyproject.toml`, `tox.ini` or `package.json` is never eligible. The shepherd's own settings live in its environment and private state volume, outside the repository, so a repair cannot reach them.

- On GitHub, map a required `app-ID/check name` to a selector. The check run carries `assay-regression/v1/<tested-target-sha>/<selector>` in its external ID. After the selected case executes, the App completes the run with `assay-regression-result/v1/<tested-source-sha>/<tested-target-sha>/<check-run-id>/<selector>/<outcome>` as the entire `output.text` value. Use `success` or `failure` to match the check conclusion. Leave this result marker absent for setup failures, cancellation, or skipped cases. [GitHub Checks API](https://docs.github.com/en/rest/checks/runs#update-a-check-run)
- On GitLab, map an exact `stage/job name` to a JSON pair `[classname, test name]`. Use a stage name without a slash. The trusted job publishes `assay-regression.json` through `artifacts:paths` on both failure and success. The worker reads the artifact by exact job ID from the configured GitLab origin. An unavailable, redirected, ambiguous or truncated result leaves behavior unproven. Results count only when the job definition comes from the target branch: set the project's CI/CD configuration file to `<file>@<this project's path>:<target branch>`, for example `.gitlab-ci.yml@group/project:main`, so that every pipeline reads its jobs from that branch. The head pipeline must also have been started by a push or a merge request event, and the project must let nobody set pipeline variables: set **Minimum role to use pipeline variables** to **No one allowed** and keep user-defined variables restricted (`ci_pipeline_variables_minimum_override_role` of `no_one_allowed` and `restrict_user_defined_variables` of `true`, since some GitLab releases apply the role only while the restriction is on). A pipeline run by hand, through the API, by a trigger or on a schedule, or a push with `-o ci.variable=...`, can carry variables that the job script reads. [GitLab pipeline variable restrictions](https://docs.gitlab.com/ci/variables/#restrict-pipeline-variables) Under the default configuration, a source-branch ref, another project, a setting the worker's token cannot read, or any other pipeline source, the receipt gives no verdict and names which of these conditions failed. The worker records in its private state when it first sees these settings in place, and counts only pipelines created after that moment: an earlier pipeline may have run under the source branch's definition or with a variable. A pipeline must be created more than a minute after that moment, to allow for clock skew between the worker and GitLab. The record keeps the settings it observed, and the worker checks them on every snapshot, whatever the state of its pipeline: if they stop holding the record is removed, and if they change, even to other trusted values such as another pinned branch, a new observation starts; a merge request that targets another branch, or a pipeline started by hand, leaves the record alone. The worker sees the settings only when it reads a snapshot, so a change made and reverted between two reads goes unnoticed. The job's own script must write the artifact after the selected case runs, replacing any file of that name the checkout created. [GitLab custom CI/CD configuration](https://docs.gitlab.com/ci/pipelines/settings/#specify-a-custom-cicd-configuration-file) [GitLab job artifact API](https://docs.gitlab.com/api/job_artifacts/#download-a-single-artifact-file-by-job-id)

A GitLab artifact contains these fields. Use the actual checked-out source and tested target SHAs, and set the outcome only after the selected check executes. A skipped check should leave the file absent. The outcome must agree with the job result.

```json
{
  "schema": 1,
  "job_id": 123,
  "pipeline_id": 456,
  "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "target": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "selector": ["loader", "reject_missing_key"],
  "outcome": "failure"
}
```

A repair receipt reports behavioral evidence only when every configured check has a unique result on both the parent and that candidate against the same target, at least one fails on the parent and passes on the candidate, and none fails on the candidate. A missing or ambiguous result on either side leaves behavior unproven. A further repair of the worker's own candidate keeps the original parent as the baseline. A general green suite, skipped test, different selector, moved target or missing result leaves behavior unproven. The worker reads existing CI results without scheduling jobs or spending model tokens on this check. All targeted reads of one snapshot share a 20-second budget, which starts after the snapshot's required reads and is enforced on the wall clock, so a response whose headers or body trickle in cannot hold a read past it. Each targeted read runs as one task in a short-lived event loop with a client of its own, and is cancelled at the deadline, which closes its connection whether its headers or its body were still arriving. No connection outlives the read, and no other forge read waits on it. The loop is closed without waiting for name resolution, which runs in a daemon thread of its own, so a stalled resolver neither holds the snapshot nor delays the worker's exit; it holds no connection. `SHEPHERD_TARGETED_PATHS` is read only when `SHEPHERD_TARGETED_CHECKS` is set. A read that fails transiently is retried once within it. When the budget runs out, the worker returns the snapshot with the evidence marked pending, and gives no verdict, without delaying other work. The parent's results are read once more before the repair, since the parent is not read again after the candidate is pushed. That one extra read has a fresh 20-second budget of its own, so the parent's targeted reads take at most 40 seconds per repair. A receipt names up to 512 bytes of cases. Each name is clipped, and the rest are counted as truncated.

### Rerun a GitHub review check

An optional GitHub App webhook integration can send signed `check_run.rerequested` deliveries to `cursor-review-rerun`. Run it with the same persistent state and configured project roster as the poller. The webhook receiver forwards the original request bytes to stdin, the `X-GitHub-Event` value to `--event`, and the `X-Hub-Signature-256` value to `--signature`. Pass the App webhook secret using `--secret-file`. The adapter opens no network listener.

A rerun requires the configured App and installation, this reviewer's check name and exact change URL, and a sender in the project's numeric requester list. A project on the forge write access policy does not accept reruns: use `/review` there. The queue deduplicates reruns of one check. A rerun reviews only the head the delivery was signed for: if the change moves on, the rerun ends without a review of the new head. The review child is also bound to the immutable repository ID the delivery named. Once that ID is known, every GitHub call the rerun makes itself addresses the repository by ID (`/repositories/{id}/...`): the identity check, the pull request read before the review and again before publication, its replacement check, and the failed-rerun notice. A rename or a same-named replacement cannot redirect them, and the identity check also requires the repository to keep its configured name. The summary comment and the change's file listing go through the forge helper, which addresses the repository by name; the by-ID checks before and after bracket those reads. If the check before publication refuses, the review's model usage is still recorded. If an authorized rerun fails without posting its replacement check, one comment on the pull request says so: "The re-run requested from the check for <sha7> could not start: <reason>. Comment `/review` to review this head." The reason is one of a few fixed phrases, never an internal error. The review child posts it when it fails itself, and the poller posts it when the child reports that its check did not post; the queue records one notice per rerun request and head, so only one appears. A check publication that timed out or met a server error may still have created the check, so in that case the notice first reads the head's checks by repository ID, and posts nothing if this rerun's own check is there or the read fails. That read has a hard 10-second limit, whatever pace the forge answers at; running out of time counts as a failed read. A rerun's replacement check carries an `external_id` naming the rerequested check and the head, and only a run of this App with that ID counts, so another review's run of the same check does not hide the notice. It is posted by repository ID after confirming the ID still names the configured repository, so no notice goes to a replacement repository. A comment cannot satisfy or block a required check, so the notice never changes the result of any review of the head. A rerun refused at dispatch, for example because its sender is no longer listed, posts nothing, as do a rerun whose identity lookup stayed unavailable and a review child stopped by its supervisor or ended before it claimed its request, since neither process can tell whether a check was posted. If a rerun ends before posting a replacement check, use `/review` for a fresh request. The reviewer checks the stable GitHub repository ID and pinned head before inference and publishes its disposition using the existing check integration. GitLab, GitHub installations without verified App delivery, and checks that no longer match an open review can request a fresh review with `/review`.

### Authorize requesters by repository role

The default requester policy uses the configured numeric account IDs. Choose **Current forge write access** in the repository settings or set `"requester_policy": "forge-write"` in that project's configuration. In this mode the service checks current write-equivalent access to the target repository before a request is queued or dispatched, and again before each potential model call. GitHub uses the collaborator permission for the comment's immutable user ID and requires the forge's User account type. A machine account registered as an ordinary GitHub user has the same type. GitLab uses the effective membership of an active, unlocked non-bot account and accepts Developer, Maintainer or Owner.

Role-based requests require same-repository source and target. Fork reviews need a project on the numeric-account policy: under forge write access, listed numeric IDs do not authorize review commands. A deleted account or a missing GitLab membership is a denial. A missing identity or ambiguous permission response leaves the request unqueued. Intake retries temporary lookup failures on a later poll. Every forge read has its own time limit: five seconds for a role check, after up to fifteen for the reviewer token, and fifteen for a GitLab note. New and queued writer requests share one queue, grouped by change and author, and every check reads the role afresh. Each cycle sends at most 48 forge API read requests for these checks in all, each check charged the most it can send: three for a role check (the change, the account and the role), two for recovering a legacy row's author and one for a GitLab note read. Recording a request is local; acknowledgements and failure notices are writes with their own time budget. It serves the work by when it was last tried, new work counting from when it arrived; work that was tried moves to the back whatever the outcome, and the rest waits for the next cycle. Each GitLab note read is its own item within its author's group, so notes that keep failing verification cannot hold back a later one. A group reads at most four notes per turn and then goes to the back, so one author's many commands cannot fill a cycle with slow note reads. One role read can queue a new GitHub request and dispatch it. On GitLab, queued requests are dispatched on the role read before any note read, a request a note read records waits for its own read in a later cycle, and new notes wait for a later read when a review ran on this one. A passed read starts at most one review; further queued requests of the same author on the change wait for their group's next turn and its own read, so other groups interleave. A reviewer token mint is not counted. Large GitLab merge request and note bodies have a separate size limit to cover the forge's documented description limit.

These reads run after the numeric-account and Shepherd reviews already queued, each with its own time limit. Owner and project names in forge URLs are compared without case, as both forges route them; change numbers must match exactly. GitLab's merge request URL may use another host or path prefix than the API, so only its project path and number are compared. A change that is gone while its project is still readable ends its queued request. A request whose check is unavailable keeps its attempt count and stays queued. A request queued before authors were stored has its author read again from its comment, and it fails if that comment is gone. If the first child permission check is temporarily unavailable, the same pinned request can be queued once before any model pass has been authorized. A confirmed denial ends the request. This setting applies to review commands. Shepherding and earlier conversation context continue to use the explicit numeric identities.

### Diagnose dropped findings

When a review reports `findings-dropped`, post a comment containing just `/review-dropped` to run a fresh review of the current head. The summary of a review requested by comment names this command. One posted from a pipeline or the command line does not, because no poller may be reading that change's comments. Use `/review-dropped mid` or `/review-dropped max` to rerun the corresponding tier with its usual token budget. The reviewer skips the shared cache, applies the same validation, and adds details for up to five distinct rejections, counting the rest. Rejections that would show the same detail are shown once. It explains at most 50 rejections; past that, a repeat can be counted as one more omitted detail. Findings dropped only because the reply exceeded the finding limit passed the checks, so they appear in the counts but get no detail row. A diagnostic lists the recorded file and cited lines where available, plus the first unmatched row in a quoted snippet or a hint when removing copied diff markers makes the rows match. Rejected replies from earlier runs are discarded. The comment describes the new reply and can therefore report different findings or none at all.

### Request a visual review

Post a new comment containing just `/visual-review`. The same accounts, polling, queue, cache and head check apply. Where `/review` hunts for defects, a visual review shows a reviewer where to spend attention. The idea and the three-part layout come from THORChain's [visual-review](https://gitlab.com/thorchain/misc/visual-review), an agent skill that publishes a page with narrated video. This is an independent implementation for one forge comment, with no video, page or host, so nothing is published outside the forges.

The comment has three parts.

1. **Where the diff is**, at zero model tokens. Every changed line is counted by kind, in the same order on every comment: Logic, Schema (migrations and interface definitions), Tests, Config & CI, Docs, Dependencies (lockfiles), Generated and Fixtures. A file's kind follows its path, except Generated: apart from vendored third-party directories, a file is Generated only when its patch shows a generated-code header in its leading comment block (Go's `// Code generated ... DO NOT EDIT.`, `@generated`, protoc's notice), or, for a `.min.js` or `.min.css` file, minified lines. A generated-looking name alone, such as `query_string.go`, is read; so is a generated file whose header the patch does not include, at the cost of its hunks in the budget. Each file kept from the model by its own header is named in the comment. The headline number is **lines to read**, the Logic and Schema lines. Under it are the largest files to read and the tests that changed. A deleted file or a binary is counted and does not count against coverage.
2. **What changed**: a summary of one or two sentences and at most eight one-line changes, each naming its files.
3. **What to check**: at most six places, ranked `verify`, `careful`, `look`. A place says where to look, not that the code is wrong. Each cites head lines the model was shown; a citation outside the shown hunks or the change fails the whole answer.

The reading of the diff is labelled AI-generated. Paths and model text are quoted as code, as for `/review`, and the static checks and Qualgen advisories follow in a collapsed section.

A visual review runs the same scanners, Qualgen history and head-bound publication as `/review`, and makes at most one provider call. The call has its own budget, `REVIEW_VISUAL_MAX_INPUT_TOKENS`: **12,000 estimated input tokens** by default, with the same precedence as the review budget (environment, saved setup, then the default) and the same `--max-input-tokens` override. Its instructions take about 470 tokens where the review rubric takes about 3,300, and each hunk is shown once instead of as a new-and-old pair, so the larger budget reads several times more of the change: a 342-line change that `/review` estimates at 13,300 tokens estimates about 11,100 as a visual prompt. Dependencies, generated code, fixtures and licence files are counted in the map and their hunks are never sent to the model; each costs only its one line in the prompt's file inventory. Over the limit the comment still carries the map and says the model was skipped. `--estimate` and the cache behave as for `/review`, and the two commands never share a cache entry. A visual review has no tiers, no context beyond the patch and no findings, so `--visual` takes neither `--tier` nor `--max-findings`; the queue records it beside the tiers, as the kind of review a request asked for.

### Request a security review

A project can opt in to an advisory security review. Set `"security_review": true` in its entry in `REVIEW_PROJECTS` or `projects.json`; it is off by default, and the settings page does not edit it yet. Then post a new comment containing just `/security-review`. The same accounts, requester policy, polling, queue, marker, failure notice, head check and monthly input allowance apply as for `/review`, and an edited comment or one that only starts with the command is an ordinary comment. In a project without the setting the command is an ordinary comment too: it is never queued or answered, and a review run for such a project with `--security --change` stops before reading the change.

A security review leaves `/review` as it was. It has its own prompt, budget, answer format, cache entry and comment, opened by `<provider> security review of <head>`. It is advisory: it posts no check or commit status, no inline comment, no SARIF and no finding to the outcome ledger, so it never changes a change's merge status. It makes at most one provider call, read-only like every review call, and asks for no exploit, no execution of the change's code, no network probing and no fix.

The prompt holds, in this order:

1. The security instructions, which are part of the reviewer.
2. The trust boundary: `.assay-security.md` at the root of the change's target commit, up to 8 KiB, which should say who can request a review, who can publish or repair, and which credentials each component may hold. It is read only from that commit, never from the change, so a change cannot replace the policy that reviews it; a change that edits the file is reviewed against the target's version, and the comment says so. As for review guidance, the file applies only when the change targets the default branch. The comment says whether the file was applied, absent, withheld and why, or unreadable.
3. Scanner candidates: findings of the existing scanners (ShellCheck, actionlint, the trusted Go analysis, and the revision-bound hadolint, zizmor and OSV-Scanner reports from CI or a local run) on lines the change shows, up to 40, each with an id, tool, rule, path, line and a message cut to 300 characters. The model assesses each one as `confirmed`, `dismissed` or `uncertain`, with a reason.
4. Head code around each hunk and the call sites of changed symbols, so that unchanged guards and callers can be judged, with the room left after the patches.
5. The patch, source files first, as many whole files as fit. A deleted file has no head line, so its base lines, numbered and up to 200 of them, take the place of its patch: removing a guard, a check or the workflow that runs a scan can itself be the defect. A finding on a deleted file cites those base lines with `"side": "base"` and is checked the same way.

Everything after the instructions and the trust boundary is labelled untrusted data. Independently of the candidates, the model reports at most eight defects that the change introduces or widens. Each must cite head lines shown in the patch (or base lines of a deleted file), quote every cited line exactly, with no elision, and give the violated rule (from the trust boundary when there is one), why the change introduced or widened it, and what is uncertain. A finding that cites lines outside the patch, quotes code the patch does not hold, or lacks its rule or uncertainty is dropped and counted. An assessment of an unknown candidate id is ignored.

The comment lists the findings, each candidate with its assessment or `not assessed`, and each scanner's outcome: clean, with findings, or could not check with the reason, such as a missing or stale CI report, plus the number of changed files no scanner covers. It names each file left out by the token limit or without a text patch. A row holding text the forge helper would refuse is left out and counted, so the rest of the comment is still published. The outcomes stay distinct: `reviewed`; `partial` when a file was left out or a scanner could not check; `over-budget` when not even one patch fits, with no model call; `model-unavailable` when the call failed or the monthly allowance skipped it, which the comment says; and `empty` when no changed file has text. A repeat at the same head reuses the cached answer and the helper finds the comment already posted; the receipt says when a result was cached. A request whose head moved is handled like a moved `/review`.

The budget is its own, `REVIEW_SECURITY_MAX_INPUT_TOKENS`: **12,000 estimated input tokens** by default, from the environment or a saved setup, with the same `--max-input-tokens` override. The setup wizard does not ask for it. The poller reads it at start only when a project enables the review; a malformed value is logged and fails only security reviews, not the poller. Locally, run `cursor-review --repo . --base main --security` or add `--estimate`. `--security` takes no `--tier`, `--max-findings`, `--sarif`, `--inline-comments`, `--pre-existing-advisories` or `--proposed-guidance-pass`.

This first version adds no scanner. Semgrep rules, secret scanning and dependency metadata, and ingestion of GitLab security report artifacts are not yet part of it. The offline comparison of scanners alone, the prompt alone and both together belongs to the benchmark harness; `tests/fixtures/security_cases.json` holds seed cases with expected diagnoses and stubbed answers for it.

### List the commands

Post a new comment containing just `/help`. The reviewer answers with one comment that lists the commands it accepts, `/review`, `/review-mid`, `/review-max`, `/visual-review`, `/security-review` (answered only in projects that enable it), `/review-dropped` with its `mid` and `max` forms, and `/help`, with a line on what each does and what it costs next to the others. The same accounts, polling, queue, marker and failure notice apply as for `/review`, and a comment that only starts with the command, such as `/help me`, is an ordinary comment. The answer is fixed text generated from the reviewer's command table: nothing from the change and nothing a requester wrote is in it. It makes no model call, runs no scanner and no Qualgen check, reads only the change's head from the forge, and needs no provider credential. It is published like a review, through the helper, on the change's current head and with the same visibility checks. It is not reported as the review check and writes no SARIF. The helper posts a given text once per head, so a second `/help` at the same head finds the comment already there and adds nothing; after a new commit `/help` posts it again. A later `/review-max` reads neither the command nor the answer as earlier discussion.

### Docker setup

The image includes all three provider CLIs, git-sync, Qualgen, the Go forge helper, ShellCheck, actionlint, Hadolint, zizmor and OSV-Scanner. Use an **amd64 Linux** runner or Docker’s amd64 emulation. To build from source:

```sh
docker build --platform linux/amd64 -t assay-pr-agent .
```

Add `--build-arg REVIEW_BUILD_SHA=$(git rev-parse HEAD)` to include the agent commit in the startup banner. The Dockerfile pins the Assay source revision used to compile the helper. To build the helper against a local Assay checkout, run `./forge-helper/build.sh /path/to/assay /absolute/path/on/PATH/pr-agent-forge`. Run `./forge-helper/build.sh /path/to/assay --test` to test the helper with the same Assay source overlay used by the image.

### Interactive setup

Run the setup command once with a writable state volume and your checkouts mounted at the paths the reviewer will use:

```sh
docker run --rm -it --platform linux/amd64 \
  -v review-state:/state -v /path/to/checkouts:/repos:ro assay-pr-agent setup
```

Enter the projects, checkout paths inside the container, visibility, the GitHub or GitLab usernames (or numeric IDs) allowed to request reviews, and the responsible operator’s username. Setup looks the numeric account IDs up on the forge; GitLab lookups use the reviewer token. With both forges configured, enter the operator as `username:numeric-id`. Setup asks for the selected authentication method and credentials for the forges you selected. For GitHub, have the App ID, installation ID and private PEM ready. For GitLab, have the reviewer token ready. You can accept the defaults of 120 seconds between polls, 6,000 estimated input tokens per review, 12,000 per visual review and the selected CLI’s default model.

For each credential, choose **paste** to enter it with terminal echo disabled, **import** to copy a readable file into the volume, or **mount** to keep using an external file. For import or mount, add the source volume to the setup command (for example, `-v /path/to/secrets:/run/secrets:ro`) and enter the file’s absolute path **inside** the container. With **mount**, provide the same file path when running the service. With **import**, the source mount is only needed during setup.

Start the reviewer with the same volumes. No configuration environment variables are required:

```sh
docker run --rm --platform linux/amd64 \
  -v review-state:/state -v /path/to/checkouts:/repos:ro assay-pr-agent
```

The active settings and imported or pasted credentials are in `/state/setup/`. Credential files are plaintext, owner-readable and writable (0600), inside a private directory (0700). Protect the volume and its backups. Setup checks local files and credential formats; Cursor team selection requires account service access. The poller checks forge access during normal operation.

To change one setting or rotate a credential after the first save, open the installer again; the page starts on the settings described under Install with Docker Compose. To re-run the full wizard, click **Run the setup wizard** there, or run `docker exec -it <container> cursor-review-setup` for the terminal version. Existing settings and credentials are kept without displaying their values. The Compose workers reload on save. For plain Docker, restart the sync and reviewer containers. Cancelling before the save keeps the previous configuration active. An explicit environment setting takes precedence over its saved value.

### Standalone Docker credentials

Mount the checkout for each project read-only and a writable volume at `/state` for the request queue, cache and publication receipts. The container runs as UID 10001. Supply the credentials and project settings at startup or save them with the setup wizard. The helper needs no Assay installation or home-directory settings.

| Docker setting | What to supply |
|---|---|
| `CURSOR_API_KEY` | Cursor API key for headless inference. |
| `REVIEW_OPERATOR` | Optional responsible operator’s forge `login:numeric-id` for the comment attribution check. The project’s `requester_ids` control who can request reviews. |
| `REVIEW_GITHUB_APP_ID`, `REVIEW_GITHUB_INSTALLATION_ID` | Numeric IDs for the GitHub App and the installation covering your repositories. Use a reviewer installation with access to read PRs and diffs and write PR conversation comments. |
| `REVIEW_GITHUB_PRIVATE_KEY` **or** `REVIEW_GITHUB_PRIVATE_KEY_FILE` | The App’s unencrypted RSA PEM or an absolute path to the mounted PEM. The value accepts actual line breaks or literal `\n`. |
| `REVIEW_GITLAB_TOKEN` **or** `REVIEW_GITLAB_TOKEN_FILE` | A dedicated GitLab reviewer token with API permission to read MRs and post notes, or an absolute path to the mounted token. |
| `REVIEW_GITLAB_BASE_URL` | HTTPS GitLab installation URL, including optional port and path prefix. An entry in `REVIEW_PROJECTS` can specify `gitlab_base`. |
| `REVIEW_GITLAB_CA_FILE`, `REVIEW_GITLAB_CRL_FILE` | Optional absolute paths to a PEM private CA bundle and PEM CRL. The corresponding variables without `_FILE` accept inline PEM. Supply the same paths to setup, sync and reviewer. |
| `REVIEW_WITHHELD_IDENTIFIERS` | Optional comma-separated identifiers to block in comments on internal and public projects. |
| `REVIEW_PROJECTS` | JSON project list. Each entry has a forge, full HTTPS URL, checkout path, allowed human account IDs and optional `visibility` (`private` by default, `internal`, or `public`). Set the actual visibility to authorize posting on public or internal projects. |

Supply only the providers you use. Each container supports a GitHub App installation on github.com and one GitLab instance. The poller derives `GITLAB_API_BASE` from the configured GitLab projects. An explicit value must match their HTTPS instance and end in `/api/v4`.

For example, this `review.env` uses both providers and reads the keys from a mounted secrets directory:

```dotenv
REVIEW_OPERATOR=alice:101
REVIEW_GITHUB_APP_ID=123456
REVIEW_GITHUB_INSTALLATION_ID=789012
REVIEW_GITHUB_PRIVATE_KEY_FILE=/run/secrets/github-reviewer.pem
REVIEW_GITLAB_TOKEN_FILE=/run/secrets/gitlab-reviewer-token
REVIEW_PROJECTS=[{"provider":"github","url":"https://github.com/example/api","checkout":"/repos/api","requester_ids":[101],"visibility":"public"},{"provider":"gitlab","url":"https://gitlab.example.com/example/web","checkout":"/repos/web","requester_ids":[202],"visibility":"private"}]
REVIEW_POLL_SECONDS=120
REVIEW_MAX_INPUT_TOKENS=6000
REVIEW_VISUAL_MAX_INPUT_TOKENS=12000
```

```sh
docker run --rm --platform linux/amd64 --env-file review.env -e CURSOR_API_KEY \
  -v review-state:/state -v /path/to/checkouts:/repos:ro \
  -v /path/to/reviewer-secrets:/run/secrets:ro assay-pr-agent
```

For environment-only credentials, omit the two `_FILE` lines and the secrets volume. Pass `-e REVIEW_GITHUB_PRIVATE_KEY -e REVIEW_GITLAB_TOKEN` to forward exported values. For Argo CD or Flux, the same container accepts Kubernetes Secret volumes via `_FILE` or Secret-backed environment variables via `env.valueFrom.secretKeyRef`. Mount files readable by UID 10001. Choose one source per credential. The agent reads them at startup, so restart or roll the deployment after rotation.

For example, this Pod spec fragment mounts the GitHub App key and injects the GitLab token. The other settings from `review.env` can come from a ConfigMap.

```yaml
spec:
  containers:
    - name: reviewer
      # Add to the reviewer's existing container settings.
      env:
        - name: REVIEW_GITHUB_PRIVATE_KEY_FILE
          value: /run/secrets/reviewer/github.pem
        - name: REVIEW_GITLAB_TOKEN
          valueFrom:
            secretKeyRef:
              name: reviewer-credentials
              key: gitlab-token
      volumeMounts:
        - name: reviewer-key
          mountPath: /run/secrets/reviewer
          readOnly: true
  volumes:
    - name: reviewer-key
      secret:
        secretName: reviewer-credentials
        items:
          - key: github-private-key
            path: github.pem
```

The agent uses mode-0600 runtime copies of the supplied credentials. In Docker these live in `/dev/shm`; incoming keys are excluded from the project settings and review database. Keep one service instance per state volume. The normal `/review` path uses GitLab’s token without rotating it. `REVIEW_MODEL` selects the model.

On an unconfigured interactive first start, the container runs setup before polling. If your deployment supplied credentials through a mounted Assay roster, move them into the setup wizard or the environment variables above.

**Upgrading from v0.1.0.** Stop the old receiver and start the polling image with the same state volume. It reads the existing project settings, request queue and cache. You can remove the forge webhooks, reverse proxy, published port, `REVIEW_PUBLIC_URL` and webhook secrets. The polling container only needs outbound connections.

After a rollback, the earlier polling image can resume regular reviews on the same state volume. A `/visual-review`, `/security-review`, `/help` or dropped-finding diagnostic request still waiting then is not kept for the newer image: an image that supports the review tiers but not that command marks it failed, and its notice can name `/review` instead of the command; one from before the review tiers runs it as a plain `/review`. Post the command again once the newer image is back.

### Container CI

Pushes to `main` and Git tags build the linux/amd64 image, run the test suite inside it with networking disabled and publish the tested image. GitHub publishes to `ghcr.io/medici-finance/assay-pr-agent`; GitLab uses the project's container registry. A `main` build publishes `sha-<commit>`, `main` and `latest`. A tag build publishes only the tag's own name (`vX.Y.Z`); a reserved or registry-incompatible Git tag (`main`, `latest`, `sha-…`, `git-ref-…`, or a name outside the registry tag grammar) is published as `git-ref-<hash>` instead, and the run's log prints the name it pushed (`<name>: digest: sha256:…`). A tag build never pushes `sha-<commit>`, `main` or `latest`, so `main` is the only publisher of `sha-<commit>`. Both image workflows queue per ref instead of cancelling, so a running build is never cut off; GitHub keeps only the newest pending run, so when several commits reach `main` during one build, only the newest is built, and an intermediate commit may have no `sha-<commit>` image. `main` and `latest` always end at the newest commit, and a release never depends on `sha-<commit>`: a tag build is its own build. Do not re-run an older `main` run after a newer one finished: it would point `main` and `latest` back at the older build; push a new commit instead. **Precondition: a tag ruleset.** Every tag push builds the tagged commit's own code, including its own copy of the workflow and of `ci/publish-image.sh`, with the package-write token. So the repository must limit tag pushes to maintainers: a ruleset (Settings → Rules → Rulesets) targeting **all tags**, not only `v*`, that restricts creations, updates and deletions to maintainers. A narrower ruleset leaves a way to publish from an unmerged commit, for example by force-moving an existing release tag or by pushing a tag outside `v*`. On GitLab, the same guarantee needs protected tags (`*`, allowed to create: Maintainers). Only tag commits that include this change: a tag on an older commit runs that commit's older script, which also pushes `sha-<commit>` with a new digest, and gets no Laya image. GitHub sends no push event when more than three tags are pushed at once, so push release tags one at a time (`git push origin vX.Y.Z`). The commit, tags and build time are baked into the image, and the container prints them as its first line at startup.

Set the GitHub Actions repository variable `CONTAINER_RUNNER` to a Docker-capable Linux x64 runner label registered for this repository. The default is `ubuntu-latest`. GitLab uses its available untagged runners; the included Docker-in-Docker job requires a runner configured for privileged DinD with its TLS client certificate volume shared. Neither pipeline uses a Cursor API key.

### Laya classification service (optional)

[`laya-service/`](laya-service/README.md) is a separate image that serves the open-weight [Laya](https://github.com/NandhaKishorM/laya) decision model over HTTP: `POST /v1/classify` answers typed `choice`, `yesno` and `score` questions about a text with a probability per option, on CPU, inside the cluster. The weights are baked into the image at build time and the pod needs no egress; Laya's hosted API is not used. Nothing in the reviewer calls it yet. In the cluster other pods in the `pr-agent` namespace reach it at `http://laya.pr-agent.svc:8080/v1/classify`; see [`k8s/README.md`](k8s/README.md#laya-classification-service).

GitHub publishes it, for linux/amd64 only (the `k8s/laya` Deployment selects amd64 nodes), to `ghcr.io/medici-finance/assay-pr-agent-laya` (`.github/workflows/laya-container.yml`, through `ci/publish-image.sh`) the same way as the reviewer image: every push to `main` (`sha-<commit>`, `main`, `latest`) and every Git tag (the tag's own name only), so a release gets a matching Laya tag. The tag ruleset above applies to it too. Before it pushes, `ci/smoke-laya.sh` starts the built image without a network, waits for `/readyz` and checks one classification. A pull request that changes `laya-service/` or the Laya CI files gets the same build and smoke test on a hosted runner, without a push. The GitLab pipeline does not build it.

## Install

Use Python 3.12 or later on macOS or Linux. Install `uv`, Git and Cursor Agent, then run these commands in this project. `cursor-agent status` should show the account you expect to be billed. A headless CI runner can use a scoped `CURSOR_API_KEY`.

```sh
uv sync --frozen
.venv/bin/cursor-review --help
```

Run the installed executable from any checkout, or use `--repo` to point it at the project under review. ShellCheck and actionlint are optional executables on `PATH`. A missing applicable scanner appears in the report as `could-not-check`.

## Review a change

```sh
cursor-review --repo /path/to/checkout --base main --estimate
cursor-review --repo /path/to/checkout --base main --visual --estimate
cursor-review --repo /path/to/checkout --base main --max-input-tokens 4000
cursor-review --repo /path/to/checkout --change 'org/repo#42' --estimate
cursor-review --repo /path/to/checkout --change 'org/repo#42' --model MODEL
```

The local form compares the merge base to committed `HEAD`, or to an explicit `--head`. Both commits and their common ancestor must be available locally. The forge form uses an `owner/repo#number` address from the configured projects and requires `pr-agent-forge` on `PATH`. GitLab subgroup projects can use CI mode with local Git objects. It reads metadata before and after the file list, checks head and file-count consistency, and records missing patches as incomplete coverage when the reviewer cannot establish that the change has no reviewable head-side text.

The prompt can include messages from up to 32 recent commits in a local or CI review, or a forge change's title and description when the forge helper reports them. The title and description are cut at 256 and 1,500 characters, labelled untrusted, and counted in the token estimate. The reviewer drops this optional context when doing so allows it to review more files within the token budget. Commit messages explain the history of a change. A complete forge description can guide checks for material discrepancies against the patch within the same cap as code findings. When the shown patch excludes changed files, the model needs visible contradictory lines to report a mismatch. The reviewer uses a truncated description for intent only.

For each code finding, the prompt asks for a concrete scenario, the behavior on the base and head, and the change that introduced, worsened or exposed the problem. It asks the model to mark incomplete comparisons as unverified. Mid and max batch the findings in their existing verification pass and fit the source excerpts into the tier's remaining token budget. The JSON and posted summary carry the verifier's confidence for retained findings. A retained finding the verifier could not confirm keeps `verification_status: "unverified"`, is shown as `Unverified`, and the summary adds "Some retained findings are unverified." That does not change the review's state or exit code: the change was reviewed in full.

The model rates each finding's impact as `critical` for widespread loss or compromise, `high` for major impact, `medium` for a bounded regression or `low` for a minor actionable defect. JSON findings use `severity` for those ratings. A missing or unrecognized rating counts as `unknown` and sorts after low. `severity_counts` counts findings kept within each pass's cap, after any successful verification and before the final tier cap. It covers the completed review scope and is `null` for unavailable results, including an estimate, a model failure or an answer with all findings dropped. A complete review with no findings reports zeros. The summary and forge status include these counts. Severity does not change the review's exit code or the review check's conclusion.

### Cost and coverage

- `--estimate` makes zero model calls. It performs the same diff preparation and static checks as a review.
- The limit is **6,000 estimated input tokens** by default for the complete user-supplied prompt. The saved setup's `REVIEW_MAX_INPUT_TOKENS` setting (asked during setup, or set as an environment variable) changes it; `--max-input-tokens` overrides both for one run. An oversized review is degraded instead of skipped: whole files leave the prompt until it fits, lock and minified files first, then tests, then documentation, then the remaining files from the largest down. The review reports `degraded`, the JSON lists the files in `degraded` with the full estimate in `full_input_tokens`, and a posted comment says `degraded` and names each file the model did not review (the first 50, then a count). Deterministic checks still cover those files. A review returns `over-budget` before invoking the model only when no single file fits. Repeat `--path path/to/file` to explicitly select a smaller scope. The JSON lists the omitted paths.
- Prompt estimates use the selected model's encoding when tiktoken's model lookup maps the name or family to `cl100k_base` or `o200k_base`. For other models and the provider default, the reviewer takes the larger of those two counts. Providers can add their own system context and report different token usage.
- `/visual-review` has its own limit, **12,000 estimated input tokens** by default, from `REVIEW_VISUAL_MAX_INPUT_TOKENS` in the same three ways. The hunks of lockfiles, generated code, fixtures and licence files never count against it; each such file costs one inventory line. It is one prompt: over its limit it is skipped as `over-budget`, and the comment still maps where the diff is.
- `/security-review` has its own limit, **12,000 estimated input tokens** by default, from `REVIEW_SECURITY_MAX_INPUT_TOKENS` in the same three ways. Whole files leave the prompt to fit it, source files last; over its limit with no file left it is skipped as `over-budget`.
- A regular review can call its provider **once**, with a 120-second timeout and at most `REVIEW_MAX_FINDINGS` accepted findings (six by default). Higher tiers can send additional prompts under the tier budget. The configured provider controls its own system context, output and billing. The report records usage supplied by each fresh pass and totals its numeric counters in `model_usage`.
- A malformed finding, a finding outside the shown hunks, or a finding beyond a pass's limit is dropped. The summary gives the count and reason without repeating the rejected text. When the model returned findings and none passed validation, the review reports `findings-dropped` and exits 2. An invalid review envelope still fails the whole pass.
- The prompt asks for a `relevant_code` quote of the cited patch lines. The reviewer checks each quoted line and drops a finding whose explicit quote contradicts those lines. Evidence is verified when the quote accounts for every non-blank cited line through exact quotes or standalone elisions such as `...`, and includes at least one line with three visible characters and a letter or digit. Raw quotes may shift their overall indentation while preserving relative indentation. The first fenced code block is the fallback when there is no explicit quote. Incomplete, trivial or missing quotes and quotes that exceed the verification work budget leave the finding unverified and are counted in the summary.
- Successful results are cached under `~/.cache/cursor-pr-review` (or `XDG_CACHE_HOME`). The container image sets `XDG_CACHE_HOME=/tmp/.cache` because its root filesystem is read-only, and its poller passes `--cache-dir /state/cache` for the reviews it runs. Identical evidence, scope identity, model selection and prompt reuse the result. The lock serializes duplicate local requests. For CI reuse across jobs, provide a persistent, trusted `--cache-dir`. Each ephemeral runner otherwise starts cold. Use an explicit model for reproducible comparisons.
- JSON keeps scanner findings separate from model findings. A defect review lists whole-file deletions and files with no reviewable head-side text under `not_reviewable`. A missing forge patch counts as incomplete coverage unless the reviewer verifies an unchanged rename, an empty head blob, or a binary head blob (a NUL byte in its first 8000 bytes, with the default diff rule verified from readable attributes). An unchanged rename has the same blob and mode at the old and new paths. An inferred base requires complete history. A checkout-local attributes file makes binary classification inconclusive. Missing or unreadable objects and paths outside a `--path` selection are listed under `omitted`. Missing scanner evidence stays visible even when the model finds nothing.
- An unscoped defect review groups direct Python reads of an old environment key when the patch changes the literal key in a single-line, standalone, module-level `os.environ.setdefault` call and keeps its default. It accepts ASCII identifier names of up to 80 characters and looks for literal `os.getenv`, `os.environ.get`, and `os.environ[...]` reads using a direct `import os`. Files that import `os` under another name, or import `environ` or `getenv` from it, are listed as skipped. JSON and the comment report the searched Python files and any coverage limits. A competing default in the head or the changed files' old sources prevents grouping. Unavailable old sources and unpaired declaration changes also prevent grouping when they could conceal a competitor. Aliased, dynamic, non-Python, untracked, and external consumers are outside its scope. With complete declaration coverage, a shepherd retains the group across repair attempts using the declaration path and old key. The shepherd compares the edited file's literal lookup counts before and after the repair using the two immutable Git revisions. If the repair removes a lookup and the group survives, the shepherd hands off the remaining locations before spending another repair attempt. The advisory alone does not authorize an edit.
- Exit 0 means the requested full review/estimate completed, including a review with findings, unverified ones included. A review is `degraded` only when it covered less than was asked: a reviewable file the model did not review, a pass that failed or was skipped for the monthly allowance, a delivered tier below the requested one, or a verification pass that could not run or whose answer was rejected. Exit 2 means partial or degraded coverage, budget refusal, a model/tool error, a model answer whose findings were all dropped (`findings-dropped`) or a publication failure. Inspect `state`, `checks` and `findings` when using this in CI.

### Review tiers

Set **Default review depth** for a repository on the setup settings page, or set `"default_tier": "mid"` in its project entry in `REVIEW_PROJECTS` or `projects.json`. The environment roster takes precedence over the saved roster. Valid depths are `regular`, `mid` and `max`. Existing entries without a default use `regular`. Comments keep the depth selected when they were queued.

An explicit tier command or CLI `--tier` overrides the project default for that request. To see the effective tier and the cumulative estimate before calling a model, run `cursor-review --change OWNER/REPO#NUMBER --estimate` with the project’s configured checkout. The JSON shows the effective `tier`, the estimated tokens for the planned review prompts and the cumulative `max_input_tokens` bound. Verification input depends on the findings returned by the review passes.

Each tier's whole budget is a multiple of the configured limit, `REVIEW_MAX_INPUT_TOKENS` or `--max-input-tokens`, summed over the prompts prepared for its passes. A max review uses the same first prompt as mid when that prompt fits.

| Tier | Command | Budget | Model calls | What the model sees |
|---|---|---|---|---|
| `regular` | `/review-regular` | 1× | 1 | The patch and scanner evidence. Up to `REVIEW_MAX_FINDINGS` findings. |
| `mid` | `/review-mid` | 2× | up to 2 | The patch and scanner evidence, together with context from outside the patch: the change description (or its commit messages), what the base changed in the same files, 25 lines around each hunk, and where the changed functions and types are used. Up to `REVIEW_MAX_FINDINGS_MID` findings, then a verification call that sees the findings, their patch context and nearby base and head lines when available. |
| `max` | `/review-max` | 10× | up to 3 | The mid prompt, unchanged when it fits, so a cached mid result is reused. An independently budgeted deep pass can include files that the first pass left out, plus the whole changed source files, 15 lines around each use of a changed name, existing tests for the touched modules, and eligible earlier comments. Then verification of the findings across the completed passes. The report shows up to `REVIEW_MAX_FINDINGS_MAX` findings. Deep findings take priority over equally severe findings when the cap applies. |

Code context comes from Git objects at the reviewed head. Earlier comments come from configured review requesters. The reviewer uses only visible GitHub comments and public GitLab notes. The reviewer sends both as untrusted data, and every finding must cite patch lines. It truncates or omits context to stay within the budget and reports each block’s status. The delivered tier is the highest whose context reached the model in a completed pass: mid needs a mid-tier block, and max also needs a block that only the deep pass adds. A block planned for a pass that failed is reported as `not sent`, and a review that reached no model reports no delivered tier. If the requested tier cannot be delivered, a planned pass fails, or the verification pass cannot run or its answer is rejected, the review reports `degraded` and keeps available findings, each marked unverified. Findings that a completed verification pass leaves unverified are labelled so and do not make the review degraded.

Each tier's findings cap is a setting: `REVIEW_MAX_FINDINGS` for regular, `REVIEW_MAX_FINDINGS_MID` for mid and `REVIEW_MAX_FINDINGS_MAX` for max, each an integer from 1 to 12 and 6 by default. The container environment overrides the saved setup, which the settings page edits, and `--max-findings` overrides the requested tier's cap for one run. Each review pass validates findings, ranks them by severity and applies its limit. A max review's first and deep passes ask for the mid cap, and the report keeps up to the max cap across them. The deep pass can update the severity of a repeated finding and still contribute up to the mid cap in new findings. The cap is part of the prompt text, so a cached answer is reused only under the same cap. The upper bound of 12 keeps every finding in the 16 KiB comment even when each is shortened to its compact form and written in four-byte characters.

The first prompt of a mid or max review can use up to 1.75 times the configured limit. Max planning reserves half the configured limit for verification. Verification can use all remaining tier tokens once the review prompts are sized. The first call may run for 240 seconds, the deep pass for 480 and verification for 120. Every provider reads its prompt on standard input. The JSON includes `tier`, `delivered`, `base_input_tokens`, `passes`, `context` and `verification`. The `max_input_tokens` field is the tier’s whole budget. Any allowed requester can use any tier.

### Repository review guidance

Commit a `.assay-review.md` file at the repository root to give reviewers project-specific rules. Guidance applies only to changes targeting the default branch. The reviewer asks the forge for the project's default branch (GitHub and GitLab `default_branch`; a GitHub project outside github.com gets no guidance, so its token is never sent elsewhere), uses the branches the CI system reports in CI mode when the pipeline's source and target project are the same, and, for a local review, requires the base commit to be on the first-parent history `origin/HEAD` names. A pipeline across projects, such as one from a fork, gets no guidance. A CI base that is a merge base must also be on the target tip's first-parent history. A detached GitLab merge request pipeline does not report that tip, so in a GitLab merge request pipeline the reviewer asks the checkout's configured `origin` remote for the target branch, but only when the URL Git will contact for that remote (after any `insteadOf` rewrite), without credentials, is the pipeline's own project (`CI_PROJECT_URL` or `CI_REPOSITORY_URL`, same scheme, host and port) and fetches that tip when it is missing. Detached merge request pipelines get guidance only when the project's remote can be queried and its default-branch tip verified locally. The remote is asked and fetched from without following HTTP redirects, also when the runner's Git config allows them for the project's URL. A shallow checkout, which GitLab runners make by default, is never fetched into: it gets guidance only when the tip is already local and the merge base lies within its history. Fetching the tip needs Git 2.29 or later. Set `GIT_DEPTH: 0` on the review job when the tip has to be fetched or the shallow boundary would stop the base from being verified. Otherwise the default branch is unknown and no guidance is applied; a local remote-tracking ref is never used in place of the remote's answer. When history cannot be listed within 20,000 first-parent commits, the default branch counts as unknown. On any other target, or when the default branch cannot be determined, no guidance is applied and the JSON `review_rules` state and the summary say why. The forge is asked only when the target commit holds rule files for the reviewed paths, or when the advisory pass described below is on and the change edits an applicable rule file; that answer then gates only the advisory pass. The same filename in a subdirectory applies to files under that directory. Write rules about reviewable behavior and provide examples when a project convention needs them. The reviewer reads these files from the exact target commit returned by GitHub or GitLab, or from the base commit you supply for a local review. Proposed rule edits take effect after they reach that base. The reviewer skips symlinks, files greater than 2 KiB, and guidance beyond 8 KiB per review. It looks up exact ancestor paths within bounded Git arguments and reads at most 64 matching rule files. When the arguments cannot name every ancestor, the JSON reports the remaining scope as unknown. It reads every rule file already present in either checkout before a partial clone may fetch a missing one. With Git that lacks `--no-lazy-fetch`, it reads checkouts that are not partial clones first. Two partial clones are then read in turn, and the first may fetch. Unavailable target objects are reported in the JSON.

Finding and verification passes use applicable guidance within their existing token limits. Their instructions name it as a permitted source: trusted repository configuration, not patch content. Guidance preserves patch scope. In mid and max reviews it leaves room for the tier's verification reserve, or for a status-only verification prompt of as many findings as the passes may return, whichever is larger, so verification keeps what it needs and guidance is dropped first. That room is an estimate. When the findings' verification prompt still fits only in the room the review would have had without guidance, verification takes back the tokens guidance added to the finding passes, for its smallest status-only prompt without optional context. The verification row then reports `reclaimed_guidance_tokens`, the review can exceed the tier limit by at most that amount, and the verification pass gets no guidance of its own. It shares the remaining budget with optional verification context. The JSON `review_rules` field lists the immutable base, files found, omissions and the rules applied to each pass. A pass that ended without an answer marks its rules `not sent`. Posted summaries show which rules fit each pass and count the ones omitted for budget.

#### See what proposed rule edits would do

A change that edits a `.assay-review.md` is still reviewed with the rules of its target. To also see what its own rules would do, set `REVIEW_PROPOSED_GUIDANCE_PASS=1` in the poller or choose it on the settings page, or pass `--proposed-guidance-pass` to a command-line review. It is off by default. It runs only when the change adds, edits, renames or removes a rule file that applies to the reviewed paths, and only after the target's rules were read. When the target has no trusted guidance, the pass is skipped with the reason `no trusted guidance on this target`. That is a target that is not the default branch or whose default branch is unknown: `review_rules` then reports `not-default-branch` or `default-branch-unknown` when the target holds rules, and keeps `available` with no files when it holds none, since the option never changes the decisive rule report: proposed rules are never run alone. When the target's lookup ran out of time, could not name every path, or left matching rule files unread, the pass is skipped as well, because the comparison would not be like for like.

The reviewer then runs one more model pass. It is a copy of the first finding pass with the rule files as the change's head has them, in place of the target's. Those rules come from the change under review, so the prompt calls them proposed by that change, not trusted configuration. Nothing from them enters the passes that decide the result. The extra pass is advisory. Its findings do not change the exit code, the state, `severity_counts`, the check run or commit status, the findings, SARIF or inline comments, or anything that reads them.

The JSON reports it in `proposed_guidance`: its `state` (`not-applicable`, `planned` for `--estimate`, `skipped` or `failed` with a `reason`, or `completed`), the rules applied, its own estimated input tokens and pass row, its `findings`, and two differences. `only_with_current` lists decisive findings from the copied pass that the proposed rules did not reproduce. These may mean the new rules weaken review. `only_with_proposed` lists findings that appear only with the proposed rules. Advisory findings are paired with the raw answers of the decisive passes, the copied one and a max review's deep pass, so a finding verification or the cap removed still counts as reported. A finding a pass repeats counts once. Exact repeats by the reviewer's finding identity are paired first, across both passes. Two runs rarely word a finding the same way, so the remaining ones are then paired in one assignment over both passes by the same path and overlapping lines: as many pairs as possible, then among those as many with the copied pass's own findings as possible, since the advisory pass is a copy of the first, then the closest. Two model runs vary even with the same prompt, so the differences are indicative, not proof. The posted comment shows them in a separate collapsed section, "With this change's proposed review rules (advisory, does not affect the result)", in the space the review's own comment leaves.

The pass is sized after the decisive prompts, from what they and a mid or max tier's verification reserve leave of the tier budget. It runs after verification, only if its estimate still fits what is left. It reserves its own estimate against any monthly allowance. If it does not fit, or the allowance refuses it, it is skipped with the reason and the decisive review is unchanged. A regular review's budget is one prompt, so the pass runs there only when the first prompt uses at most about half of it. A skip for budget names the limit that binds (the copied pass's own limit, or what the tier budget leaves after the decisive passes and any verification reserve) and what does not fit: the pass's estimate, or the proposed rule files left out. `--estimate` reports its extra tokens without a model call. Visual reviews and rejection-details reruns do not run it. Its calls and CLI-reported usage are included in the report's `model_invocations` and `model_usage` totals; `proposed_guidance.decisive_totals` holds the decisive part alone. The posted receipt counts decisive spend only, so the decisive comment is fitted exactly as without the pass. When the pass made a provider call, an `Advisory receipt:` line at the top of the advisory section states its calls and estimated input tokens in addition to that receipt. The section and that line use only the bytes the decisive comment leaves, and are left out when none are left.

### Changes to review policy

Whatever judges a change has to come from outside it, so a change to the files that govern review is a finding of its own. When the reviewed patch touches one of these paths, the reviewer reports a `review-policy-change` finding without asking the model. A pattern without a slash matches that file name at any depth, and a pattern with a slash matches from the repository root:

`.assay-review.md`, `AGENTS.md`, `CLAUDE.md`, `.claude/**`, `.github/workflows/**`, `CODEOWNERS`, `.gitlab-ci.yml`, `.gitlab/ci/**`, `.pre-commit-config.yaml`, `.shellcheckrc`, `.eslintrc*`, `.semgrepignore`, `osv-scanner.toml`, `.hadolint.yaml`, `.hadolint.yml`, `zizmor.yml`, `zizmor.yaml`, `actionlint.yaml`, `actionlint.yml`, `pytest.ini`, `eslint.config.*`, `.semgrep.yml`, `.semgrep.yaml`, `.semgrep/**`, `.github/actions/**`, `**/.cursor/rules/**`, `.cursorrules`, `GEMINI.md`, `.gemini/**`, `.github/copilot-instructions.md`, `.github/instructions/**` and `.eslintignore`. The check does not depend on repository guidance: it runs whether the target's guidance was read, withheld or missing.

`REVIEW_POLICY_PATHS` replaces this list with comma-separated patterns, where `*` and `?` stay within one path segment and `**` spans any number of them. Set it to an empty value to turn the check off. Every changed file is checked, including files outside `--path`. A rename from one of these paths also counts, even to another of them; a copy does not. A rename or copy into one of these paths from elsewhere is `high`, because the patch does not show the content it brings. A copy from one policy path to another is judged on its own diff. A finding is `high` when the patch removes a line from the file, adds a line that reads as loosening a check (a word starting with `ignore`, `skip`, `disable`, `allow` or `exclud`, where an underscore also starts a word so `CI_SKIP` counts and `shallow` does not; or `-Dskip`, `continue-on-error`, `pull_request_target`, `write-all`, `if: false`, `|| true`, `--no-verify`, `secrets: inherit` (either side of a key and value may be quoted, as in `"if": false`), `SkipPermissions`, `bypassPermissions`, `set +e` or `--exit-zero`; in a `CODEOWNERS` or `*ignore` file any added line counts), renames the file from a policy path, or has no patch that can be read. Otherwise it is `medium`. It cites the first such head line, ahead of any removal. A removal cites the head line beside it and names the removed base line. A deleted or emptied file has no head line, so the finding names its first removed base line.

These findings are in the JSON `policy_findings` field, the SARIF log under the `review-policy-change` rule, the check run's counts and its annotations (for findings that cite a head line, in the annotation slots the model's findings leave free, so they never displace one), the receipt and the posted summary, where up to eight are listed ahead of the model's findings. The model, the verifier and the findings cap never see them, so repository guidance cannot drop them. They are advisory, like scanner findings: they do not fail the check run or change the exit code. The rubric also tells the model that changes to review, CI, ownership and scanner policy are in scope, and the guidance header says guidance cannot exempt them.

For a confirmed finding, the verifier can supply a short triggering condition and observable consequence. The reviewer checks the supporting quote against the cited head line before including the `verification_summary` in JSON. When the explanation fits in the posted comment, it names the finding by its displayed position and cites the head line. A new confirmed finding whose explanation is unavailable keeps its status and reports `verification_summary` as `null`.

### Retry an interrupted model session

Use `--retry-interrupted` on a standalone CLI review to allow a single automatic retry at regular depth. The retry uses the same prompt and source head. The reviewer allows it after the provider CLI reaches its own time limit, and only when both attempts fit the original input-token limit. It checks the source head again before retrying. Reported CLI errors end the attempt as usual.

The JSON pass record shows the retry outcome, the tokens reserved for each attempt that started a provider call, and whether each provider attempt returned usage. Cached results use zero new calls. A retry reserves its own attempt against any monthly input allowance. Poller jobs, private shepherd reviews, and deeper or visual reviews keep their existing pass plans.

### Pre-existing scanner advisories

Set `REVIEW_PRE_EXISTING_ADVISORIES=1` in the poller, or use `--pre-existing-advisories` for a command-line review. ShellCheck and actionlint can report an unchanged diagnostic as a separate advisory when the same finding and exact source range are present on the immutable base and head. The JSON includes both locations and the identical excerpt. The forge summary shows the locations and scanner rule without adding source snippets to the comment.

The separate regular, mid, and max advisory caps are 3, 4 and 6. An unavailable comparison, exhausted scanner time limit, or oversized exact excerpt is disclosed in the advisory section. These checks use zero additional model tokens and leave patch findings, status conclusions, and shepherd readiness unchanged.

### Monthly input allowances

Set `REVIEW_MONTHLY_INPUT_TOKENS` in the reviewer environment to cap estimated input tokens across each configured forge installation. An optional positive `monthly_input_tokens` on a project entry adds a repository allocation inside that limit. Keep one persistent reviewer state volume per set of installations. The allowance resets on the first day of each UTC month.

Each fresh provider call reserves its full estimated prompt before it starts, within both applicable allowances. Cache hits use no new allowance. Interrupted or failed calls keep their reservation. The report identifies passes skipped for the monthly limit. The allowance measures estimated input tokens rather than provider invoices, and estimation requests make no reservation.

### Aggregate review usage

Run `cursor-review-usage --state-dir /state --since 2026-11-01 --until 2026-12-01` with local access to the reviewer's state volume. The report uses UTC dates, includes the first date and excludes the last. It groups poller requests by repository and provider and shows unique changes, model calls, estimated inputs, available provider token counts, and finding severity. A cached result spends zero new model tokens. Each execution is dated when it starts. Usage is kept in the poller's request queue (`requests.sqlite3`). An execution is admitted in the transaction that claims its head. Its usage is saved in the transaction that saves the prepared publication, so a replay of that publication reuses the record and adds nothing. Usage statements run in a savepoint of those transactions. Usage bookkeeping never blocks a claim, a run, a publication or a replay: a usage-only error is logged, and the claim or publication commits without it. If the usage error ends the whole transaction, as `SQLITE_FULL` can, the claim or publication is repeated without usage. When the usage write succeeds, it commits atomically with the publication. If the queue refuses the publication itself, the review fails before posting, as it would on `main`, and the attempt stays incomplete. A review that publishes nothing only logs a refused usage write and keeps its result. Interrupted attempts and missing usage stay visible as incomplete attempts. An execution still running when the report is read also counts as incomplete until its publication is saved. `ledger_available` is true once a review has started since installation. The report opens the queue read-only, so run it where the queue's journal can be read, not on a read-only copy taken mid-write.

When `outcomes.sqlite3` holds a ledger written by this build, each repository shows `finding_outcomes`: the open findings and repeat sightings that the ledger derives for the changes in the selected period. These counts cover each change's whole history, not only the selected dates, and they are `null` when there is no ledger. Usage is only recorded for poller reviews, and the report contains no source, model output, or forge credentials.

### Static analysis

ShellCheck and actionlint run on the reviewed head’s Git blobs in a temporary directory. The runner uses stdin and the tool defaults. To avoid duplicate shell findings, actionlint’s embedded ShellCheck integration is disabled. Standalone ShellCheck covers changed `.sh` and `.bash` files. If a forge head is absent locally, an applicable scanner reports `could-not-check`. For modified files with an available immutable base, the same tool checks the base blob when a head finding maps to unchanged source. The JSON and model evidence keep the head diagnostics and mark matches with `baseline_match`. A complete review groups matches that were shown to the model. The comment lists each match the model could not see. A matched warning can still lead to a model finding if the patch changes its reachability or impact. A failed or unavailable comparison leaves each head diagnostic visible on its own. The extra scan uses local runtime only.

To reuse Assay’s Go linters, pass `--go-report path/to/report.json` from its [pinned analysis action](https://github.com/medici-finance/assay/tree/main/actions/go-analysis). Supply an artifact from a trusted producer. The runner checks the `go-analysis/v1` schema, source SHA, coverage count, totals and gate, then imports new and worsened findings for the selected files. Scanner diagnostics outside the shown hunks remain in the report. Only diagnostics located in the supplied patch consume model context.

### Use the Go report in a comment-triggered review

In container setup, enter the project's trusted Go analysis workflow or job. Alternatively, add the optional `go_analysis` field to its entry in `REVIEW_PROJECTS`. Leave it blank for projects without an Assay producer. Only enable a producer whose CI definition and artifact publication your team controls. A contributor who can replace the producer could also fabricate its findings.

| Project | Example setting | CI setup |
|---|---|---|
| GitHub | `"go_analysis": "go-lint.yml"` | Use the workflow filename or numeric ID. Run the [Assay action](https://github.com/medici-finance/assay/tree/v1.0.94/actions/go-analysis) on the PR source head. Give the existing reviewer App **Actions: read**. The worker reads the latest run of that workflow for the source SHA and its exact attempt's `go-analysis-lint-<sha>-<run-id>-<attempt>` artifact. |
| GitLab | `"go_analysis": "go-lint"` | Use the exact job name in the MR head pipeline in the target project. Run the Assay scanner against the MR source head with `GITHUB_REPOSITORY="$CI_PROJECT_PATH"` (the existing report format reads this variable). Have that job publish the sanitized report at the artifact root as `report.json`, using `artifacts: {when: always, paths: [report.json]}`. The reviewer needs access to read the pipeline, job and artifact. |

The worker looks up the report only when processing an authorized `/review`. It accepts a completed scan from a failed lint job, verifies the repository and analyzed source SHA, then imports new and worsened findings for changed paths. Findings inside the shown hunks share the existing Cursor prompt and token budget. The summary includes imported findings outside the hunks as well.

If CI is still running or the report is missing, expired, unreadable, invalid or for a different head, the summary marks Go analysis as `could not check`. The rest of the review proceeds under the selected tier’s budget. A new `/review` after CI finishes can pick up the report. Ordinary polls and CI completion never trigger a model call.

### Hadolint, zizmor and OSV-Scanner

On an authorized GitHub or GitLab `/review`, the reviewer selects non-deleted files by path. Hadolint checks Dockerfiles and Containerfiles, including names such as `Dockerfile.release` and `build.dockerfile`. Zizmor audits GitHub Actions workflow and action definition files, including those stored in GitLab repositories. OSV-Scanner checks recognized dependency files such as `go.mod`, `Cargo.lock`, `uv.lock`, `requirements.txt`, and `package-lock.json`. Findings are scoped to changed files and can include existing issues on unchanged lines in those files.

The reviewer first looks for a completed producer at the reviewed **source commit**. The defaults work on both forges without additional reviewer configuration:

| Tool | GitHub workflow | GitHub artifact / GitLab job | File inside artifact |
|---|---|---|---|
| Hadolint | `hadolint.yml` | `hadolint` | `hadolint.json` (Hadolint JSON) |
| zizmor | `zizmor.yml` | `zizmor` | `zizmor.sarif` (SARIF 2.1.0) |
| OSV-Scanner | `osv-scanner.yml` | `osv-scanner` | `osv-scanner.json` (OSV JSON) |

Reuse an existing CI job by pointing `scanner_ci` in its project entry (`REVIEW_PROJECTS` or `projects.json`) at its native reports. For example, a GitHub project whose trusted workflow checks every Dockerfile can include:

```json
"scanner_ci": {
  "hadolint": {
    "producer": "lint.yml",
    "artifact": "lint-results",
    "report": "reports/hadolint.json",
    "all_paths": true
  }
}
```

The GitHub reviewer App needs Actions read permission to retrieve artifacts. The GitLab reviewer token needs access to the target project’s CI jobs and artifacts. For GitLab, `producer` is the job name and `report` is the project-relative artifact path. GitHub reads the named artifact from the current workflow attempt. A `pull_request` workflow commonly checks out a synthetic merge commit even though the API reports the PR head. For non-push workflows, check out the source revision, run `git rev-parse HEAD > review-head.txt` in the same checkout as the scanner, and upload that file at the artifact root next to the native report. The reviewer compares it to the reviewed SHA. A missing or mismatched stamp triggers local fallback. GitLab verifies the target project, MR pipeline SHA and job commit. Configure producers whose scope and output you trust. The importer recognizes repository-relative paths and standard GitHub and GitLab checkout paths. Set `source_root` to the absolute CI checkout directory for custom runners.

By default only paths evidenced in the native report get reused. For example, an empty Hadolint JSON array cannot tell the reviewer which files CI checked. Set `all_paths: true` only for a producer that checks **every applicable changed file** and reports scanner errors as job failures. A successful report from that producer can cover clean files. A failed producer only supplies paths with actual findings. Missing, stale, expired, malformed or incomplete evidence falls back per uncovered file.

Local checks read regular Git blobs at the reviewed SHA. They run in temporary directories without forge or model credentials. OSV compares dependencies locally and caches public advisory databases in `/state/osv-db`. By default it can download or refresh those databases. To operate offline, prepopulate `/state/osv-db/osv-scalibr/<ecosystem>/all.zip` and set `REVIEW_OSV_DOWNLOAD_DATABASES=0` on the reviewer. An unavailable database, missing blob or timeout is reported as incomplete coverage. [OSV offline database guide](https://google.github.io/osv-scanner/usage/offline-mode/)

The posted summary identifies CI versus local results. OSV-Scanner findings list the advisory ID, affected package and installed version, and a short description when available. The description takes only the room the row leaves and ends with `…` when cut. It is left out when it names a `REVIEW_WITHHELD_IDENTIFIERS` entry or a `REVIEW_PRIVATE_REPOSITORIES` repository, so the forge helper does not refuse the whole comment over it. It is also left out when it holds an e-mail address or an international telephone number, the personal-data shapes the helper refuses. The summary shows coverage failures first, then OSV findings, then lint details. The JSON report includes the findings under `static_checks` and stores the OSV description in `advisory_summary`. These three scanners contribute **zero model tokens**. Their output is outside the review prompt, token estimate and model cache key, including when the model review is skipped or fails.

### Qualgen history advisories

The container builds Assay Qualgen v1.0.96 from its pinned source commit with patched Go dependencies. This is the first release whose `qualgen check` takes `--json` and `--literal-paths` (medici-finance/assay#7845). The image build checks the version and both options. On startup and then every 24 hours a background worker runs `qualgen mine` against each project's mounted checkout. Use a managed checkout or keep a full checkout of the trusted integration branch refreshed in your deployment. The miner reads local Git history and stores its results under `/state/qualgen`. A changed tip extends the previous snapshot when history permits. An unchanged tip skips mining. Reviews can still read the last completed snapshot during a refresh.

Set `REVIEW_QUALGEN_INTERVAL_SECONDS` in Docker or enter the refresh interval during setup. Use `0` to disable mining and advisories. Keep the state volume private to the reviewer. It contains historical file and commit data. Advisories are read from `qualgen check --json --literal-paths`, whose answer is versioned (`qualgen-check-v1`, Assay's `schemas/qualgen-check-v1.json`). The reviewer checks the whole answer against that version before using any of it. A Qualgen too old to take the option, or an answer under another version or with a core that does not fit, leaves history unavailable for the review, and the summary says so; nothing is read from it. Advisory kinds added by a later Qualgen are shown as they come, and extensions the reviewer does not know are ignored. A path is screened only when the answer has an entry for exactly that path.

An authorized GitHub or GitLab `/review` runs `qualgen check` for the changed paths and adds its notices to the posted summary. A notice can identify a frequently co-changed file that is missing from the change. The summary identifies the mined commit and marks paths with insufficient history. Live reference notices are included only when the checkout is at the reviewed head. While the first snapshot is being built, the review reports that history is unavailable. The comment shows up to 20 entries; the JSON includes the full advisory list.

Qualgen uses local CPU, disk and Git history. Its advisories go into the review prompt as untrusted data, at most 12 entries for files with reviewable hunks in the prompt, with each detail cut at 300 characters, so they count toward the token estimate and are part of the model cache key. The reviewer fits the patch first. In higher tiers, the advisories share space with optional context while keeping each included context block and preserving the token allowance for verification. The model checks these hints against the patch. The advisories are also added to the posted summary, and an estimate, an over-budget review or a model failure still reports them.

### Shepherd repair proposals

The worker interface `cursor_pr.shepherd_repair.propose` takes a local checkout, its immutable
change head and merge base, current review or CI evidence, the configured model, the resolved
regular input-token limit, a durable budget reservation callback and operator-selected exact file paths. It constructs a prompt from
Git objects, estimates it with the review tokenizer, and calls the selected review provider once
with the regular 120-second timeout. A caller reserves one attempt and the entire estimated
input before inference. The result includes that estimate and the usage the provider returned.

An empty allowlist disables model calls. A maintainer chooses individual application source files from
trusted deployment settings. A pull request cannot extend this list.

A proposal replaces one unique sequence of whole lines shown in a hunk in a changed regular
source file. The result carries the path, replacement file bytes and a unified patch for the
worker to verify against the same head. Executables, links, hidden paths, tests and CI directories
are ineligible. Oversize or ambiguous repairs and conflicts outside the supported edit need a
maintainer. The proposal engine reads immutable Git objects and leaves the checkout intact.

### Base drift

Every review compares the change with the tip of its base, using local Git objects and no model tokens. The JSON `drift` object and the posted summary give the number of base commits the head lacks, the changed files that the base has also changed since the branch point, and stale references: a name quoted in backticks on an added documentation line (`.md`, `.rst`, `.txt`, `.adoc`) that was in the tree at the branch point and is no longer anywhere on the base. A merge can be textually clean and still leave such a sentence describing something the base removed. At most 60 names are looked up per review and the comment shows 10 rows of each kind.

Local reviews use the requested base. GitHub CI uses the event’s base SHA. GitLab CI reports drift when it supplies a target-branch SHA. A forge review resolves the forge's base branch name as `origin/<branch>` or a local branch in the checkout. A managed checkout has neither, so its synced `HEAD` is reported as a default-branch comparison when the target ref is unavailable. For a managed project the reviewer now fetches every reviewed head, 50 commits deep, into a temporary directory; before, it fetched one commit and only when a scanner needed the source. A change whose branch point is more than 50 commits behind its head, or whose base or head is not available locally, reports `Base drift could not be checked`. That does not change the review state or exit code.

Mid and max reviews send the model the base's changes, since the branch point, to files the change also touches, as the `overlap with the base` context block. The block is `empty` when the base has not moved since the branch point or changed none of those files. A default-branch comparison counts as the base only when the forge reports the change's target as the project's default branch, which the reviewer asks for this check, and the synced tip is the base commit the forge reports for the change; for a change into another branch, a synced tip that differs from that commit, or when the forge cannot say, the block is `unavailable`, as it is when drift could not be checked.

### Sibling configuration advisories

When a forge review changes a root-level JSON Schema, the reviewer can flag an incompatible pair.
One change removes a top-level property from `config.schema.json` or deletes the file. The other
adds an exact relative `$ref` to that property in a separate root-level `*.schema.json` file with a
simple ASCII filename. Supported references point to `config.schema.json#/properties/region` at the
root or in a direct property schema. The check normalizes relative dot segments and percent escapes
for unreserved URI characters before comparing the references.
The property must still exist on the consuming head. If both changes edit the schema containing
the reference, the comparison discloses that it omitted the possible interaction.

The check validates explicitly declared Draft 7, 2019-09 and 2020-12 documents against bundled
meta-schemas within bounded document size and depth. Alternate base URIs, schema renames, local
indirection through other subschemas, and nested reference sites are outside its scope. A site with
prior unresolved or nested references does not establish a new dependency. Only the keywords that hold subschemas in the
document's declared dialect are searched for references and embedded identifiers (Draft 7 has `items`,
`additionalItems`, `dependencies` and `definitions`; 2019-09 and 2020-12 have `$defs`, `dependentSchemas`
and `unevaluated*`, and 2020-12 adds `prefixItems`). A nested schema that declares its own dialect is not
compared. Examples, defaults, constants and unknown or extension keywords such as `x-*` are data. A file with an embedded `$id` that
could name the configuration schema or the file itself is not compared; unrelated embedded identifiers
are ignored. An advisory is withdrawn if its sibling moves before the final check. The reviewer refetches both
diff inventories and checks up to six open changes from the same repository and target using the
current target as their common preimage. The target tip is read live from the branch, and a
change whose head does not contain it is skipped as not current with the target. A recorded GitLab diff
base that lags the target is checked against the live tip the same way, and its files are then read
from a comparison of that tip with the head. Forks and existing commit stacks are
excluded. Each forge request is time-limited, and the sibling API check has a 15-second deadline after the
existing reviewer credential is available. A run the deadline or a read error ends before its final read of the
change and the target publishes no advisory. Its summary says the check did not finish, how many advisories it left out,
and an upper bound of the sibling changes left unchecked. The JSON `sibling_contracts` field and the advisory give both head
SHAs and exact JSON pointers. Diverged or moved snapshots, unavailable reads and reached limits
are disclosed. This advisory uses no model tokens and does not affect the review verdict.

### GitHub Actions and GitLab CI

To run the CLI explicitly in a PR or MR pipeline, use the pipeline event's commit references. This command invokes a review. Use the polling service above for comment-only operation:

```sh
cursor-review --ci --max-input-tokens 4000 > review.json
```

GitHub uses a `pull_request` event and its recorded base and head SHAs. Fetch sufficient history, for example `fetch-depth: 0` with `actions/checkout`. GitLab uses a merge request pipeline and `CI_MERGE_REQUEST_DIFF_BASE_SHA`. It uses the source branch SHA for merged-results pipelines and the commit SHA for detached MR pipelines. Configure `GIT_DEPTH: '0'` or otherwise supply those Git objects. Keep the executable and its environment in a trusted install separate from the change under review. In both systems, save `review.json` as a job artifact even on exit 2.

### Publish a summary

Add `--post` to the `--change` command to post the reviewed commit and findings as a single ordinary comment. The helper checks visibility and the current head before publishing under the configured reviewer credential. The agent stores a receipt on its state volume to suppress identical retries for the same head, including after restart. A failed post can be retried with the same model and cache without paying again for an unchanged prompt. No write happens by default.

Posted defect reviews can track findings in `outcomes.sqlite3` when `REVIEW_STATE_DIR` names an existing directory. When it names a directory that does not exist, the review posts as usual, creates nothing, and says once on stderr that findings are not tracked. The ledger links a repeat when both sightings have the same wording, a unique exact citation in their reviewed patches, and matching visible context. If the line number moves, both neighboring lines must also be visible and unique. Each sighting must have exactly one candidate. A changed or ambiguous citation leaves the earlier finding open. If reviews of one head cite the finding with different evidence, such as a different quote after the target branch moved, that sighting can no longer link. A target-branch move that leaves the finding's quote and neighboring lines unchanged does not affect it. A thread keeps the id of its first recorded sighting. The ledger stores only facts: each posted sighting and when each head was first reviewed. Links and counts are derived from them when read, so they always follow the recorded order, whenever each fact arrived. Sightings are ordered by when their head was first reviewed, as captured before the post, and a review with no findings still records its head. A review of an earlier head, for example after a force-reset, or a review whose ledger update arrives late keeps that place: its sighting becomes the repeat of the newer head's open sighting. A head whose only review failed to update the ledger has no place yet and is ordered by its next review. Ledgers written by pre-release builds are set aside as `outcomes.sqlite3.unsupported-<time>`, not migrated, and tracking starts fresh. The JSON report shows open findings and repeat sightings once the ledger has recorded the posted review. The comment never shows them, because the ledger records a review only after its comment is posted. The ledger stores cited lines on the private state volume. `cursor-review-laya-examples` exports labelled examples from the ledger, read-only, for calibrating the optional Laya service; [laya-service/README.md](laya-service/README.md#calibration) gives the label mapping.

An operator with access to the reviewer's state volume can list a change's open findings and confirm a disposition for each. Name the change by its URL and copy the finding's `id` and `head` from the listing. Scheme, host, the owner and project (the last two path segments before `pull` or `-/merge_requests`) and that route are compared without case, as GitHub and GitLab compare them, and a default port or a trailing slash is ignored. A GitLab installation path before the project keeps its case, because two installations on one host can differ only in it. New rows are recorded under that one spelling. A change recorded earlier under other spellings of the same address keeps them, and every such spelling is read together; rows of another installation are never read with it.

```sh
cursor-review-outcomes --change https://github.com/acme/app/pull/7
FINDING_ID=...   # the finding's id from the listing
HEAD_SHA=...     # its head from the listing
cursor-review-outcomes --change https://github.com/acme/app/pull/7 \
  --finding "$FINDING_ID" --head "$HEAD_SHA" --disposition fixed
```

Use `--state-dir` to select a different state directory. The dispositions are `fixed`, `dismissed` and `pending`; `pending` clears a confirmation. Each disposition is stored as a fact about that one sighting, with who recorded it (`--by`, by default the local account name) and when; the latest one counts, and earlier ones are kept. A finding's `id` names its sighting and never changes; its `thread` is derived when read and can change when a late review is ordered before it. Only a thread's open sighting can be confirmed, so a repeat at a later reviewed head needs a fresh confirmation. The accept rate is the percentage of confirmed open findings marked `fixed`, and is `null` until one is confirmed. The command and the review's JSON report (`dispositions`) show it; the posted comment does not. Listing never writes to the ledger. A confirmation adds the `finding_dispositions` table to a ledger, which earlier builds of this version read unchanged. Sightings recorded before this build list no `message`.

Every posted summary includes a receipt with model calls, cache status, prompt estimates, reported token usage, and the counts of findings and completed checks. The coverage percentage uses confirmed text patches across the whole change. The receipt also reports unavailable patches and files skipped for budget, outside the path selection, or counted without showing their hunks. The same numbers are in the JSON report under `receipt`.

The standalone poller supports `/review` with its tiers `/review-mid` and `/review-max`, `/visual-review`, `/security-review` where a project enables it, `/review-dropped` and `/help`. For additional upstream PR-Agent chat commands such as `/ask` and `/improve`, see [GitHub integration](https://docs.pr-agent.ai/installation/github/) and [GitLab integration](https://docs.pr-agent.ai/installation/gitlab/). GitLab pipeline jobs alone do not receive comment events. The upstream comment server and this CLI are separate entry points.

### Export SARIF

Add `--sarif review.sarif` to any review or estimate to write the same findings as a [SARIF 2.1.0](https://docs.oasis-open.org/sarif/sarif/v2.1.0/sarif-v2.1.0.html) log after the JSON report is printed. The log has one run whose driver is `assay-pr-agent` and one result per model finding and per ShellCheck, actionlint, Go analysis, hadolint, zizmor or OSV-Scanner finding. `ruleId` is the scanner rule or `model-finding`. Model findings record the rating in `properties.severity` when present. Critical and high map to `error`, medium and unrated to `warning`, and low to `note`. OSV-Scanner vulnerabilities remain `warning` and other scanner findings remain `note`. The run stores the report's severity counts in `properties.severity_counts`. Each result names a repository-relative, percent-encoded `artifactLocation.uri` and, when the finding has a line, `region.startLine`, plus `region.endLine` for a model finding. OSV-Scanner findings carry no line, so they name the lockfile without a region. Messages are cut at 1,000 characters and a finding without a safe relative path is left out. `partialFingerprints.primaryLocationLineHash` starts with the same line hash that the `upload-sarif` action computes: a hash of the 100 characters from the start of the finding's line, ignoring spaces and tabs, so the text that follows the line is part of the value, with a number that keeps identical lines apart. A suffix based on the finding’s full message and span length distinguishes results on the same line independently of their order. A rerun that rephrases the finding can produce a new fingerprint because the model report has no stable issue ID. Findings the log cannot tell apart, such as two ShellCheck SC2086 on one line with one message, keep one identity. A line added above a finding leaves its fingerprint unchanged if the hashed context and its occurrence count stay the same. The text is read from the reviewed head in `--repo` or from the verified temporary checkout for a managed `--change` review. When the reviewed source is unavailable, including files larger than 1 MB, the fingerprint uses the line number, span length and full message. A change in source availability or line number can change that fingerprint. A finding without a line is identified by its path, rule and message. `invocations[0].executionSuccessful` is `true` only for the `reviewed`, `empty` and `estimate` states. The path is resolved against the directory you run the command from, not `--repo`. If the file cannot be written, the JSON report is still printed, the reason goes to stderr and the exit code is 2. The poller does not request the export.

GitHub code scanning accepts SARIF 2.1.0 files from third-party tools. It is available for public repositories on GitHub.com and for organization-owned repositories with GitHub Code Security enabled. The job needs `contents: read` to check out the source. Uploading with `upload-sarif` needs `security-events: write` and, for private repositories, `actions: read`. Actions skips the steps after a failed one, and `cursor-review` exits 2 for partial coverage, an over-budget prompt or a failed model, so the upload states that it also runs after a failure when the file exists. In a `pull_request` workflow, check out the source head with full history so annotation lines match the commit reviewed by `--ci`. Both examples remove old report files before the review so a reused workspace cannot upload a stale log.

```yaml
    permissions:
      contents: read
      security-events: write
      actions: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
          persist-credentials: false
      - run: rm -f review.sarif review.json
      - id: review
        run: cursor-review --ci --max-input-tokens 4000 --sarif review.sarif > review.json
      - uses: github/codeql-action/upload-sarif@v4
        if: ${{ !cancelled() && (steps.review.outcome == 'success' || steps.review.outcome == 'failure') && hashFiles('review.sarif') != '' }}
        with:
          sarif_file: review.sarif
```

GitLab ingests SARIF 2.1.0 from an `artifacts:reports:sarif` artifact on GitLab Ultimate: generally available in GitLab 19.2, and from 18.11 with the `sarif_ingestion` feature flag, which is on by default from 19.1. The findings appear in the pipeline Security tab and in the merge request security widget. GitLab deduplicates findings with the same rule, path and line range. Exact-span model findings with the same `model-finding` rule and multiple occurrences of one OSV advisory in a single lockfile can therefore appear as one entry. Use `review.json` for the complete result list. For this example, use a detached merge request pipeline so the working tree matches the reviewed source head. GitLab ingests the findings only when the job succeeds, and `cursor-review` exits 2 for partial coverage, an over-budget prompt or a failed model, so keep that exit status from failing the job and read the outcome from `review.json`:

```yaml
review:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_EVENT_TYPE == "detached"'
  variables:
    GIT_DEPTH: "0"
  script:
    - rm -f review.sarif review.json
    - cursor-review --ci --max-input-tokens 4000 --sarif review.sarif > review.json || review_exit=$?
    - test -s review.sarif
  artifacts:
    when: always
    paths: [review.json]
    reports:
      sarif: review.sarif
```

The test suite checks the log's contents and never uploads it to a forge. [Upload a SARIF file to GitHub](https://docs.github.com/en/code-security/code-scanning/integrating-with-code-scanning/uploading-a-sarif-file-to-github) · [SARIF support for code scanning](https://docs.github.com/en/code-security/code-scanning/integrating-with-code-scanning/sarif-support-for-code-scanning) · [GitLab SARIF reports](https://docs.gitlab.com/user/application_security/detect/sarif/)

### Report a check on the head

Add `--forge-status`, or set `REVIEW_FORGE_STATUS=1` in the reviewer's environment, to report a review of a `--change` on the commit it reviewed. It is off by default, works with or without `--post`, and never runs for `--estimate`. The poller passes its environment through to each review, so it needs no change to pick the variable up.

GitHub receives one check run named `assay-pr-agent/review` on the reviewed head. Its conclusion follows the exit code: `success` when the review completed (`reviewed` or `empty`), and `failure` when the model could not complete the review, when the prompt was over budget or when coverage was partial or degraded. Findings alone never fail the check, because the CLI also exits 0 for a review with findings. The title and summary hold fixed sentences and counts. Each model finding with a line also becomes a `warning` annotation, with its title and message quoted as code so nothing a change author or the model wrote can render as a link or a mention.

GitLab receives one commit status with the same name on the reviewed head: `success` or `failed` by the same rule, with a fixed description of at most 255 characters and the change as its target. The status targets the reviewed SHA. When the merge request's head pipeline belongs to the configured project and ran that SHA, the status names that pipeline, so it appears on the merge request even if a branch pipeline exists for the same commit. With no head pipeline it names the source branch and GitLab selects or creates the pipeline. When the head pipeline ran another commit, as merged-results and merge-train pipelines do, or cannot be named from the configured project, no status is sent and `forge_status` is `failed`: a status sent with the branch alone could start a new pipeline that GitLab shows in place of the real one. Status publication is limited to merge requests whose source and target use the configured project. When GitLab answers 409 because another status for the commit is being written at that moment, the reviewer asks twice more, after one and two seconds.

The forge helper checks the current head, repository visibility and status text against the same publication policy used for comments before either status is sent. The outcome is in the JSON report as `forge_status`: `posted`, `failed` or `skipped`. A refusal, a missing permission included, logs one line without the credential and changes neither the exit code nor the summary comment. When `--post` itself fails, no status is attempted and the report has no `forge_status` key.

The default reviewer credentials cannot post it, and setup does not request the permission. Creating a check run takes a GitHub App with **Checks** write permission (`checks: write`); the wizard requests only contents read, pull requests write, Actions read and Issues read. A commit status takes a GitLab token with the `api` scope and the Developer role; the wizard creates a Reporter token. Add the permission to the reviewer credential before turning this on.

GitHub identifies the check by commit SHA. Pull requests that share a head can share its result, and retargeting a pull request can change the diff without changing the check. Use it as a commit-level status. A merge gate that requires a review of the current pull request diff needs a separate check of the base and head. [REST API endpoints for check runs](https://docs.github.com/en/rest/checks/runs#create-a-check-run) · [GitLab commit statuses](https://docs.gitlab.com/api/commits/#set-commit-pipeline-status)

### Post inline comments

Add `--inline-comments`, or set `REVIEW_INLINE_COMMENTS=1`, to add model findings to the diff after the summary posts on a `--change` review. The feature is off by default and never runs for `--estimate`. A new comment shows the model's severity when available, followed by the finding's title and message quoted as code spans. The rating does not change the comment's receipt or marker, so an earlier comment for the same finding on the same head is reused. Published comments and checks omit severity text that conflicts with the configured withheld identifiers. The report and SARIF keep the ratings.

The comments are written by the forge helper's `review-comments` operation, which calls Assay's `forgechange.PublishReviewComments` (Assay v1.0.96). The library checks the change is open at the reviewed head before each write, applies the summary's visibility and outbound-text checks to every comment before the first write, and skips a comment this identity already posted at this head. GitHub gets one comment review, and if GitHub refuses it with HTTP 422, one review per finding. GitLab gets one discussion per finding, positioned from the merge request's diff references, with the old path of a renamed file. The library refuses a whole call for one comment its checks turn away and names it; that finding is left out and counted, and the rest are sent again. The refused call leaves a `refused` audit record for each comment it carried; the records of the call sent again supersede them. On GitHub the reviewer passes the App's account ID, which it reads from the App's own summary on the change; on GitLab the library reads the account from the credential. Runs using the same state volume serialize the receipts and writes for a change and head.

After a failed forge summary write, stale inline publication or inline timeout, a review without an explicit `--expected-head` verifies the change is still open. If the head moved, it retries once against the replacement SHA, rebuilding the diff and applying the normal tier and monthly token limits. A queued review uses its remaining attempt for this retry. A local error saving the queue result ends the attempt before publication and is reported with `publication_failure_stage` set to `queue`.

A posted replacement with a review result records the earlier SHA as `superseded_head`. A replacement that only produces a diagnostic (such as `over-budget` or `model-unavailable`) can post it on the new head. When an earlier review already posted, its result remains in the JSON report, with the replacement SHA and reason under `replacement_failure`. A publication error on the retry also preserves an earlier posted summary. The request's JSON model call and usage totals include both attempts when both produced results. Findings, coverage, prompt budgets and the comment receipt describe the reported head. Any inline notes already placed retain their original commit.

Queued reviews record a confirmed summary before status and inline writes. If the worker stops on its first attempt, the queue can replay the prepared report on the same head without running the model again. If the replay cannot finish there, the queue keeps the confirmed summary. A posted replacement that can take over the result also uses a durable record for both request recovery and deduplication of the exact summary. If the worker stops before it can record the replacement's confirmation, recovery uses the earlier confirmed result when available. If the worker stops after the replacement is confirmed, by its receipt or by the queue, but before its finding ledger, status and inline writes are done, the poller (on restart, or when the worker times out) queues the request once more. That replay reuses the prepared report and the confirmed summary, so it calls no model and posts no second summary, and finishes the outstanding writes on the replacement SHA. If the change has moved again by then, the replay is refused at the new head: the request keeps the replacement's confirmed result and the newer head is not reviewed. A replay that is itself interrupted is not repeated; the confirmed result stands. If the queue refuses to record the replay, even by rolling back its whole transaction, the poller logs it and settles the request from the replacement's confirmed summary without a replay. Each such replay is recorded in its own transaction after the rest of the restart's recovery, and a request the queue cannot settle at all stays started until the next restart, so it never stops the poller or the recovery of other requests. If both the receipt and the queue refuse the replacement's confirmation after the forge accepted it, the worker still finishes those writes in the same run and logs that the confirmation was not recorded. Only a stop before that run settles then leaves no local record of the replacement, and recovery falls back to the earlier confirmed result.

The state volume keeps, under `inline-publications/`, a receipt of each comment that landed, kept per posting account (on GitLab, per credential), which the next run hands back so the library does not post it again, and one `<change-and-head>.audit.jsonl` per change and head, written only under that change and head's lock: one record per comment and outcome (`posted`, `already-present`, `unplaceable`, `refused` or `failed`) from the library, without the comment text. Before its first forge request the helper appends and flushes to disk an intent record naming the change, the head and each comment's key, so an audit file that cannot be written blocks every write. It then appends each record as the library makes it, so a helper stopped partway still leaves the records of what it wrote, and once a record cannot be appended it refuses every further forge request of the run, so the library makes no more writes and still reports every comment it settled; when it stops without an answer, the records it appended for this change and head give the report's counts and the receipts.

The JSON report gives `inline_publication` as `posted`, `already-present`, `stale`, `failed` or `skipped`. A review whose findings none could be placed reports `failed`. On an attempted run, `inline_posted` and `inline_refused` report comments posted and findings the forge could not place or the reviewer left out, including when a later write fails. The summary remains the full record and controls the review's exit code.

The draft still needs a check against a live GitLab instance before enablement, and on GitHub against a pull request from a fork. [GitHub review API](https://docs.github.com/en/rest/pulls/reviews#create-a-review-for-a-pull-request) · [GitLab merge request discussions](https://docs.gitlab.com/api/discussions/#create-a-merge-request-thread)

## Verification

```sh
uv run --frozen python -m unittest discover -s tests -v
```

The fixtures exercise GitHub and GitLab polling, restart handling, the Assay forge envelope/command contract, caching, the budget cutoff, incomplete inputs, model failure handling, and the visual review's map, prompt, answer checks and comment. Install ShellCheck to run the integration fixtures. Tests substitute a local executable for inference and never post externally.

Before proposing a change to this repository, coding agents follow [AGENTS.md](AGENTS.md), which includes running this reviewer's own prompt on the branch.

## License

This repository is licensed under the [Apache License 2.0](LICENSE). The license covers this project's own source. Third-party software that the image downloads or bundles keeps its own license and terms: the provider CLIs, PR-Agent, Assay’s forge library and Qualgen, and the scanners. The `/visual-review` command takes its format from THORChain's MIT-licensed [visual-review](https://gitlab.com/thorchain/misc/visual-review); none of its code is included.
