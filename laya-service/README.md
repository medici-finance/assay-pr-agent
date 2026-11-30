# laya-service

A small HTTP service that answers typed questions about a text with
[Laya](https://github.com/NandhaKishorM/laya), an open-weight decision model from Convai
Innovations. Each question is a `choice`, a `yesno` or a `score`; the model reads the text and the
question once (one forward pass, no generation) and returns a probability per option.

The model runs in the process, on ONNX Runtime's CPU provider. Nothing is sent to Laya's hosted
API or anywhere else: the weights are in the image and the pod needs no network egress.

It is meant to give the reviewer an optional second opinion, for example the severity of a
finding. This directory is only the service and its calibration job; nothing in the reviewer calls it yet.

## API

No authentication: restrict who can reach it with a NetworkPolicy (see `k8s/laya/`).

| Endpoint | Answer |
| --- | --- |
| `GET /healthz` | `200 {"status":"ok"}` while the process serves HTTP. |
| `GET /readyz` | `200 {"status":"ready"}` once the model is loaded, `503` before. |
| `POST /v1/classify` | The answers, below. |

### `POST /v1/classify`

```sh
curl -s http://laya.pr-agent.svc:8080/v1/classify -H 'Content-Type: application/json' -d '{
  "state": "cleanup() ignores the error from os.Remove, so a failed delete is reported as success.",
  "questions": [
    {"id": "severity", "type": "choice", "instructions": "How severe is this review finding?",
     "options": ["nit", "low", "medium", "high"],
     "descriptions": {"nit": "style or wording only", "high": "data loss, security or a crash"}},
    {"id": "real", "type": "yesno", "instructions": "Is this a real defect rather than a style preference?"},
    {"id": "effort", "type": "score", "instructions": "How much work is the fix?",
     "options": ["one line", "a small change", "a redesign"]}
  ]
}'
```

```json
{
  "answers": [
    {"id": "severity", "type": "choice", "answer": "medium",
     "probabilities": {"nit": 0.02, "low": 0.21, "medium": 0.55, "high": 0.22},
     "answer_confidence": 0.55, "confidence": 0.21},
    {"id": "real", "type": "yesno", "answer": "yes", "probabilities": {"yes": 0.91, "no": 0.09},
     "answer_confidence": 0.91, "confidence": 0.91},
    {"id": "effort", "type": "score", "answer": "one line",
     "probabilities": {"one line": 0.7, "a small change": 0.25, "a redesign": 0.05},
     "score": 0.35, "answer_confidence": 0.7, "confidence": 0.4}
  ],
  "usage": {"input_tokens": 190, "state_tokens": 24, "state_tokens_dropped": 0,
            "truncated": false, "truncated_questions": []},
  "model": {"name": "convaiinnovations/laya", "revision": "55cf4c4ebb4ebe31b2550e8bdf3bd21b99753851"},
  "calibrated": false
}
```

(The numbers above illustrate the shape; they are not a recorded answer.)

The example shows the API's three question types. For review findings, measured use differs:
yes/no questions answer inverted or constant, severity is not graded, and choices should be asked
in both option orders. See [How to query Laya for review findings](#how-to-query-laya-for-review-findings).

Request fields:

- `state` (string, required): the text every question is answered against.
- `calibrate` (bool, optional, default `true`): `false` returns the model's own probabilities even
  when a calibration is loaded. The calibration job asks this way.
- `questions` (list, required, 1 to 8): each with
  - `id`: 1 to 64 characters from `A-Z a-z 0-9 _ . -`, unique in the request;
  - `type`: `choice` (pick one option), `yesno` (does the statement in `instructions` hold) or
    `score` (rate on ordered levels);
  - `instructions` (required): the question, as the model should read it;
  - `options`: for `choice`, the labels to pick from (2 to 32); for `score`, the level texts, lowest
    first (2 to 32); for `yesno`, omit it or give the two labels to report the answer under,
    `[yes-label, no-label]` (default `["yes", "no"]`);
  - `descriptions` (optional, `choice` and `yesno`): label to a longer text the model is shown for
    that option, as Laya's `criteria` object.

Unknown fields are refused, so a misspelt field is an error rather than ignored.

Response fields, per answer: `answer` is the most probable option (for a choice, the option laya
picked; for a score or yesno whose rounded probabilities tie exactly, the first of the tied options,
so `yes` on a 0.5/0.5 yesno); `probabilities` has one entry
per option, in option order, each rounded to four decimals (they need not sum exactly to 1);
`score` (score questions only) is the expected level index, `sum(i * p[i])`, which can fall between
levels. `answer_confidence` is the probability of `answer`; `confidence` is Laya's per-type
confidence (normalised entropy for choice and score, `max(p, 1-p)` for yesno). The two are on
different scales. Laya notes the shipped checkpoints are over-confident until temperatures are fitted
on held-out data, so without a calibration (below) treat the numbers as a ranking signal, not a
calibrated probability.

`calibrated` (per answer) says whether a fitted temperature was applied to that answer;
`calibrated` at the top is true when every answer was, and `calibration_version` names the
calibration applied, absent when none was.

`usage.truncated` says whether the model read less than the whole state. The English checkpoint
reads 512 tokens per question, part of which the question and its options take; a longer state is
cut, not refused.

Errors are `{"error": "..."}` with these statuses:

| Status | When |
| --- | --- |
| `400` | Not JSON, not valid UTF-8 (including an escaped lone surrogate such as `\ud800`), an unknown field, or a question Laya would refuse. |
| `413` | Body, state or question count over the limits. A body whose declared `Content-Length` is over the limit is refused before it is read: sent at once, connection closed. |
| `415` | `Content-Type` is not `application/json`. Refused before the body is read: sent at once, connection closed. |
| `503` | The model is still loading, the server is shutting down, more than `LAYA_MAX_CONCURRENT` + `LAYA_MAX_QUEUE` requests are already in (refused before the body is read), or no inference slot became free within the request timeout. `Retry-After` is set. A refusal made before the body is read is sent at once, even while a slow upload is still arriving, and the connection is closed afterwards. |
| `504` | The forward passes did not finish within the request timeout (also when an answer arrives after it). |

The log carries sizes and timings only, never the state or the questions.

## Resources

Measured on the image built here (linux/arm64, 4 CPUs, `LAYA_THREADS=4`; an amd64 node should be
in the same range, but this was not measured):

| | |
| --- | --- |
| Image | 1.76 GB, of which the fp32 graph is most |
| Model load | about 2 s; `/readyz` turns 200 about 3 s after start |
| Memory | 1.5 GiB resident after short requests; 2.4 GiB after 8 full-length questions (4 per pass). One pass of 16 full-length rows reached 3.9 GiB, which is why passes hold 4 questions by default. |
| Latency, short finding | about 0.16 s for one question, 0.5 s for three, on an idle host |
| Latency, worst case | 16 to 21 s for 8 questions over a state long enough to fill the 512-token window, on a loaded host |

Latency grows with the number of questions and with the state length up to the window. One
classification of a typical finding (a few sentences, one or two questions) takes well under a
second. Each forward pass holds the CPU; raise `LAYA_MAX_CONCURRENT` only with CPU to match.

## Configuration

Environment variables; the image sets the paths.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LAYA_LISTEN` | `:8080` | Listen address. |
| `LAYA_THREADS` | the container's CPU limit (`GOMAXPROCS`) | Intra-op threads per forward pass; keep at or below the CPU limit. |
| `LAYA_MAX_CONCURRENT` | `1` | Forward passes at once; other requests wait. |
| `LAYA_MAX_QUEUE` | `4` | Requests allowed to wait for a slot; more get `503` before their body is read. |
| `LAYA_REQUEST_TIMEOUT_SECONDS` | `30` | The longest a request waits for a slot, and separately the longest all of its forward passes together may take. With the 10 s body read a request takes at most 10 + 2 × this (70 s at the default). On SIGTERM the server drains for 5 s and then waits that long plus 5 s, so keep the pod's `terminationGracePeriodSeconds` above 5 + 10 + 2 × this + 5 (80 s at the default; `k8s/laya` sets 90). |
| `LAYA_MAX_BODY_BYTES` | `262144` | Request body limit. |
| `LAYA_MAX_STATE_BYTES` | `65536` | `state` limit. |
| `LAYA_MAX_QUESTIONS` | `8` | Questions per request. |
| `LAYA_QUESTIONS_PER_PASS` | `4` | Questions per forward pass; a request with more runs several passes. Bounds memory (see below). |
| `LAYA_MAX_OPTIONS` | `32` | Options per question. |
| `LAYA_CALIBRATION` | unset | Path of a calibration file (below). Unset: no calibration. |
| `LAYA_CHECKPOINT_DIR`, `LAYA_ONNX_PATH`, `LAYA_ONNXRUNTIME_LIBRARY` | set by the image | Checkpoint (config and tokenizer), exported graph, ONNX Runtime library. |
| `LAYA_MODEL_NAME`, `LAYA_MODEL_REVISION` | set by the image | The checkpoint reported in each response, and checked against a calibration file. |

## Calibration

Laya's authors say the shipped checkpoints are over-confident: an answer at 0.95 is right less
often than 95% of the time. A calibration fixes that for this deployment, fitted on what happened
to the reviewer's own findings. It is three parts, each run separately:

1. `cursor-review-laya-examples` (in the reviewer, `src/cursor_pr/laya_examples.py`) exports
   labelled examples from the reviewer's finding ledger.
2. `laya-calibrate` (`cmd/laya-calibrate`, shipped in this image) asks the running service for
   each example's probabilities and fits one temperature per question.
3. The service loads the result with `LAYA_CALIBRATION` and applies it.

### Temperature scaling

Each question gets one number `T`, and an answer's probabilities become `softmax(log(p) / T)`.
`T > 1` softens an over-confident model, `T < 1` sharpens an under-confident one, and the most
probable option never changes, so neither does the answer or the accuracy.

The service sees laya's probabilities, not its logits, but this is the same thing: laya returns
`softmax(z / T0)`, `T0` being the checkpoint's own temperature, so `log p` is `z / T0` plus a
constant softmax ignores, and the result is `softmax(z / (T0 * T))`. Laya rounds probabilities to
four decimals; one rounded to 0 is read as `0.00005`, the most it can have been. The job fits on
the same rounded numbers through the same code (`calibration/`), so what it fits is what the
service needs.

A temperature belongs to a question as much as to the model: the same text asked differently
gives different probabilities. The file therefore records a digest of each question (type,
instructions, labels and descriptions; not the id), and the service applies a temperature only
to a request question with the same id and the same digest. Any other question is answered
uncalibrated, and says so.

### The examples

JSONL, one example per line:

```json
{"text": "Code review finding\nFile: internal/store/cleanup.go (line 42)\nLanguage: Go\nFinding: Unchecked error\nWhy it matters: os.Remove can fail, so a failed delete is reported as success.\nCited line: os.Remove(path)", "question": "kind", "label": "defect", "source": "https://github.com/org/repo/pull/7#8a7ce0eb8ef8557d5ca1ea73", "evidence": "disposition:fixed"}
```

`text` is the state the model reads, `question` an id from the questions file, `label` one of its
options, `source` where the example came from (kept for tracing, not sent to the model),
`evidence` how the label was reached (optional, at most 64 bytes and 100 distinct values per
question, counted per question in the calibration file, not fitted on). Unknown fields are refused, as is a line naming an unknown question or label or
holding more than one JSON value (and anything after the questions file's array): a fit on
silently dropped data would not be the fit the file describes.

`cursor-review-laya-examples` writes them from the outcomes ledger (`outcomes.sqlite3` in the
reviewer's state directory). It opens the ledger read-only in one deferred transaction and reads
it through `outcomes.derive()`, so it sees the same threads the reviewer reports. One example per
finding thread (a finding and its linked repeats), for the question `kind` in
[`cmd/laya-calibrate/questions.json`](cmd/laya-calibrate/questions.json) (the same as the
CronJob's ConfigMap):

| What happened to the thread | Label | `evidence` | Strength |
| --- | --- | --- | --- |
| An operator recorded `fixed` at the thread's latest sighting | `defect` | `disposition:fixed` | Recorded |
| An operator recorded `dismissed` at the thread's latest sighting | `style` | `disposition:dismissed` | Recorded, see below |
| Raised at two or more heads, then absent from a later reviewed head | `defect` | `ledger:repeated-then-gone` | Derived |
| Raised at three or more heads, still open at the change's last reviewed head, and that review is at least 14 days old | `style` | `ledger:ignored` | Derived, weakest |
| Anything else: raised once and gone, or still open on a live change | none | | |

**What the label means.** Laya judges the *kind* of claim a finding makes, a behaviour defect or a
style point, not whether the claim is true. A finding that claims a crash is a `defect` claim
even when the claim is wrong. So `fixed` maps to `defect` honestly, but `dismissed` maps to
`style` only for a finding dismissed as a nit: #91 records one `dismissed` for "a nit" and for
"not real", and the ledger cannot tell them apart, so a dismissed false alarm about behaviour
becomes a wrong `style` label. Until dispositions distinguish the two, record `dismissed` only for
nits if the examples are for Laya, or use `--confirmed-only` and read the per-source counts in
the calibration file before trusting a fit.

Dispositions are what an operator recorded with `cursor-review-outcomes --disposition`, read with
the ledger's own `dispositions()` and `confirmed()`: the latest one recorded for each thread's open
sighting counts, and `pending` clears it. A ledger no operator has written to has no disposition
table; then every label is derived, and the command says so. A `fixed` or `dismissed` recorded on
an earlier sighting that a later review repeated is stale (the finding came back): the thread then
gives no example at all, since neither the person's earlier judgement nor a guess from the
sightings is safe. `--confirmed-only` uses recorded dispositions alone.

The derived labels are guesses about the author's behaviour, not judgements of the finding. A
finding that disappears may have been fixed, or reworded by the reviewer so it no longer links;
one the author left at three heads may be a style point, or a real defect the author ignored.
Raised once and gone is left out because the reviewer may simply not have raised it again.
Without dispositions, `ledger:ignored` is the only source of `style`, so expect the job to refuse
until there are enough of them or dispositions are recorded.

The state is labelled, key facts first, as the query rules below recommend:

```text
Code review finding
File: <path> (line N)
Language: <from the file extension>
Finding: <title>
Why it matters: <message>
Trigger: <verification trigger, when the ledger has one>
Consequence: <verification consequence, when the ledger has one>
Cited line: <the first line the finding cited>
```

Never a diff. It is kept under 1200 characters (about 300 tokens): the message is cut first, then
the cited line and the verification lines are dropped; the title and file are cut only past 300
characters each. The export holds at most 20000 examples, the job's default `--max-examples`:
past that, the threads last seen longest ago are left out, and the summary counts them. The cited
line is reviewed source code, but the one line the forge already shows beside the comment, and it
helped the model; `--no-cited-line` leaves it out. Sightings recorded before the ledger kept
messages have no `Why it matters` line. An example is left out when its text holds what the
reviewer refuses to publish, by the same check (`scanners.withheld`): a
`REVIEW_WITHHELD_IDENTIFIERS` entry, the name of a private repository, or a personal-data shape.
It is also left out when its source names a withheld identifier. A private repository's own
findings are kept under their change's address: the file stays in the cluster, and an example has
to say where it came from. The private repositories are read from the project configuration, as
the reviewer reads them, unless `REVIEW_PRIVATE_REPOSITORIES` is set; with neither, the command
stops rather than check against an empty list.

```sh
cursor-review-laya-examples --out examples.jsonl        # reads $REVIEW_STATE_DIR
```

The examples hold finding text and change addresses from private repositories, so `--out` writes
mode 0600 (or keeps an existing file's stricter mode), through a temporary file renamed into place.
It refuses a path that is the ledger or one of its sidecar files, by any name, symbolic or hard
link included. Standard output gets no such care: redirect it under `umask 077`, as below.

### The fit

```sh
laya-calibrate --examples examples.jsonl --questions questions.json --out calibration.json \
  --endpoint http://laya.pr-agent.svc:8080
```

`questions.json` is a JSON array of request questions
([`cmd/laya-calibrate/questions.json`](cmd/laya-calibrate/questions.json), also in the CronJob's
ConfigMap). A `yesno` question is refused with an error pointing here: laya's yes/no head answers
inverted or constant on review findings (below). The job asks every `choice` question in both
option orders in one request (`<id>` and `<id>.reversed`) and averages the two answers'
probabilities by label, which cancels laya's first-option bias. The answer judged is the most
probable option of that average. The fit and the metrics compute what a caller does with a loaded
calibration: apply the temperature to each order's answer, then average the two. A `score` question
is asked in its own order only, since its levels are ordered. The job sends each example to `/v1/classify` with
`"calibrate": false`, at most `--concurrency` (default 2) at once. A 503 or 429 is retried after its
`Retry-After` (capped at 60 s), a 5xx or a connection error after 1, 2, 4, ... s, up to
`--retries` (default 5) times; any other error, a 4xx, or answers from two model revisions stop
the run.

Each question's examples are split per option into a training part and a held-out part
(`--holdout`, default 0.3). A distinct text is one unit, whatever labels it carries, so a finding
posted in the same words on several changes, under either label, is never on both sides. Texts
are held out, in the order of a hash of `--seed` (default 1) and the text, while every label they
carry stays within its share and keeps a text to train on; then any label left without one side
gets a text moved there, if no other label loses that side or goes past twice its share. The same examples give the same
split whatever their order. `T` is the value in [0.1, 10] that minimises the training NLL, found by golden-section
search on `log T` (for one order the NLL is convex in `1/T`, so there is one minimum; for the
average of two orders it is not guaranteed, but the two answer alike up to the order bias). The
job refuses (exit 3) to write a calibration larger than the 1 MiB the service reads. The report gives, for
the training and the held-out part, before and after: NLL, ECE (15 equal-width bins), Brier
score and accuracy. Accuracy and ECE judge the option a caller would read: for a question asked
in one order, the option the service answered (on a tie of rounded probabilities, laya's own pick
rather than the first of them); for a choice asked in both orders, the most probable option of
the calibrated average, with the service's answer kept on a tie of the raw average.

Before it reads its inputs, the job checks that `--out` can be written and removes an earlier
file there (exit 3 if it cannot), so after any run a file at `--out` is that run's result or
there is none; it refuses (exit 3) an `--out` that is the examples or the questions file, by any
name. It keeps every text in memory for the run, so it refuses (exit 3) examples and questions
files larger together than `--max-input-bytes` (default 64 MiB, well under the CronJob's 512 MiB
limit) before reading them. `--holdout` and `--min-nll-gain` must be finite. It refuses (exit 2,
nothing written) when, for any question in the questions file:

- it has no examples, or an option has fewer than `--min-per-label` examples (default 25: few enough to start with, and
  at the 30% split still leaves several of each option held out), or
- the split leaves no held-out examples at all (they repeat too few distinct texts), or
- the held-out NLL does not fall by at least `--min-nll-gain` (default 0: refuse when it rises), or
- the split leaves an option without held-out or training examples (its texts are all shared
  with other options), unless `--allow-uncovered` is given. With the flag the fit is accepted: one
  temperature serves the whole question and the other options still check it, and the report
  names the uncovered options and says the fit was accepted with the flag. The calibration file
  does not name them: the service refuses unknown fields, so a new key there would make a
  rolled-back service refuse the whole calibration.

`--allow-partial` writes the questions that pass when others do not. Exit 3 is an error a retry would meet again (bad flags or input, an `--out` that cannot be written, checked before the first request, a 4xx, an answer that is not what was asked); exit 1 is any other, such as the service still busy after the retries, or a model revision that changed during the run (a rollout: a new run gets one revision throughout). The CronJob retries only exit 1.

The file (`format: laya-service-calibration/v1`) holds a `version` (creation time and the start
of the data hash), the creation time, the model name and revision the service reported, the
SHA-256 of the examples and the questions files, the example count, the seed and split, and per
question the type, labels, question digest, temperature, the example counts per option, the
count of examples by label source (their `evidence`, `unspecified` when absent, so a fit on derived
labels says so) and every metric. The report prints the same counts. Unknown fields are refused when it is read.

### Loading

With `LAYA_CALIBRATION` set, the service reads the file once at start. It does not use the file,
logs why and answers uncalibrated when the file is missing or invalid, a temperature is outside
[0.1, 10], or the file was fitted for another model name or revision than `LAYA_MODEL_NAME` and
`LAYA_MODEL_REVISION` (and when the revision is `unknown`, since then nothing can be checked).
A calibration fitted on one checkpoint would make another's numbers worse, not better. A new file
takes effect on the next restart.

In Kubernetes, `k8s/laya/calibration-job.yaml` is the job, suspended until there are examples.
[`k8s/laya/calibrate.sh`](../k8s/laya/calibrate.sh) does each step. Run it from a directory of
your own, outside the working tree (it keeps its files there, mode 0600), with the CronJob
suspended, and one step at a time: each needs the one before to have finished well.

1. Start a fit. This exports the findings to `examples.jsonl`, copies them to the job's volume and
   starts the Job `laya-calibrate-now`, recording its namespace and UID in `calibration-job`:

   ```sh
   REPO=/path/to/assay-pr-agent; mkdir -p ~/laya-calibration && cd ~/laya-calibration
   "$REPO"/k8s/laya/calibrate.sh start
   ```

2. Read the report, and wait for the job to complete:

   ```sh
   kubectl -n "${LAYA_NAMESPACE:-pr-agent}" logs -f --pod-running-timeout=5m job/laya-calibrate-now
   ```

3. Only if the report is good, fetch the result, then install it:

   ```sh
   "$REPO"/k8s/laya/calibrate.sh fetch
   "$REPO"/k8s/laya/calibrate.sh install
   ```

The fit is always the Job `laya-calibrate-now`. Kubernetes refuses to create a second Job of a
name while one exists, and that refusal is the lock between operators. Each Job writes its
result under a directory named by its own UID (`/data/<uid>/calibration.json`, from the pod's
`batch.kubernetes.io/controller-uid` label, so Kubernetes 1.27 or later), so `fetch` reads exactly
the result of the Job it names, whatever ran since. A scheduled run's result stays under its own UID too; the script
fetches only `laya-calibrate-now`'s. Each action stops at its first failed step
and changes nothing after it:

- `start` refuses, before anything else, when `calibration-job` or `examples.jsonl` here is
  not a regular file (a directory, say), and checks again just before it replaces each. It
  applies the manifest and refuses while the CronJob is not suspended. It stops,
  cancelling nothing, while the CronJob lists an active run (one between retries included), a
  scheduled run or any calibration pod is in progress, or while `laya-calibrate-now` exists and is neither complete
  nor failed (an older one, from before this procedure, is found by its name too). It refuses an
  empty export. Only then does it delete a finished `laya-calibrate-now`, with that object's UID
  as the delete's precondition, so a Job created meanwhile is never the one deleted. It creates the
  new Job suspended, which takes the name before the volume changes, so a second start fails
  there. It copies the examples through a helper pod of its own (a name unique to the
  invocation, the only pod its cleanup deletes), checking the byte count before replacing the
  file on the volume, deletes the helper so the Job can mount the ReadWriteOnce claim, and lets
  the Job run. It writes
  `calibration-job` before it lets the Job run, and lets nothing run if it cannot. If a step after
  taking the name fails, it deletes its suspended Job, again by UID; but if the request that lets
  the Job run fails or times out, it deletes nothing (the Job may be running), and prints what the
  Job looks like and the command to delete it if it is still suspended. A
  `laya-calibrate-now` left Suspended by a start that died (or that could not give it back) never
  runs on its own; `start` says so and prints the `kubectl delete job` to run once no start is
  in progress.
- `fetch` first removes any `calibration.json` left from an earlier fetch, so a failed fetch
  leaves none to install. It copies `/data/<uid>/calibration.json` only when `laya-calibrate-now`
  is still the Job `calibration-job` names, and has completed. It keeps the copy only when its
  byte count matches the file on the volume, and records the namespace and UID it came from in
  `calibration.json.job`.
- `install` refuses a `calibration.json` that is not from the Job `calibration-job` names, a
  record from another namespace than the one it would install into, or one whose Job is not in
  the current cluster (a namespace of the same name under another kube context, or a Job already
  removed: install within the week). It patches the
  `calibration.json` key of the `laya-calibration` ConfigMap in place (creating the ConfigMap on a
  first install), so its labels and annotations stay and no last-applied copy of the file is
  stored, then restarts laya, which reads the file only at start.
- `prune` lists the result directories on the volume that no Job owns any more, and
  `prune --yes` removes them. Kubernetes removes a finished Job a week after it finishes
  (`ttlSecondsAfterFinished: 604800` in the manifest), and the CronJob keeps only its last three
  successful and three failed runs (`successfulJobsHistoryLimit`, `failedJobsHistoryLimit`), so a
  scheduled run's Job can go sooner. The job's volume keeps its `/data/<uid>/` directory either
  way. `prune` lists those directories through a helper pod, then
  every Job in the namespace by UID, and picks only directories named like a UID that match no
  Job and that neither `calibration-job` nor `calibration.json.job` here names. A directory not
  named like a UID is left alone. It lists the directories before the Jobs, so a Job created
  between the two lookups is never taken for a gone one. A failed lookup, or a record here that
  exists but cannot be read, removes nothing.
  Run it from the directory you run `start` in, so the result you are about to fetch or install
  stays even after its Job is removed. The job does no pruning itself: it has no API access, so
  it cannot tell which results still belong to a Job.

The job writes a file rather than the ConfigMap itself. Writing a ConfigMap would need a
ServiceAccount token, a Role and a route to the API server; without them the job can change
nothing outside its volume, and its network policy lets it reach the laya pods on 8080 and nothing
else, not even DNS (it finds the Service through the `LAYA_SERVICE_HOST` and `LAYA_SERVICE_PORT`
variables Kubernetes sets; on an IPv6-only cluster that address needs brackets, which the example
does not add). A new calibration changes every number the service returns, so a
person reading the metrics before it goes live is wanted anyway, and it takes a restart, which is
an operator's act.

## How to query Laya for review findings

Measured on 26 real findings from this repository's reviews, each asked in several forms (the
research summary is linked from PR #125):

- **Ask a two-option `choice` with neutral keys and a description for each option**, not a
  `yesno`. The `kind` question in `cmd/laya-calibrate/questions.json` (`defect`: changes how the
  program behaves; `style`: naming, wording, formatting or structure only) read the kind of
  finding at accuracy 0.96 and AUC 0.96. The yes/no (`noul`) questions came out inverted or
  constant, consistent with upstream issues #156 and #1244; the calibration job refuses them.
- **Send a labelled state, key facts first, with the cited line** (the format under
  [The examples](#the-examples)). Title and message alone, or a state with the diff hunk, did
  worse: the hunk tripled the tokens, lowered accuracy and increased the order bias.
- **Ask every choice in both option orders and average by label.** Laya favours the first option,
  more so on longer states. Send the question as `<id>` and again as `<id>.reversed` with the
  options reversed; a loaded calibration applies to both (its digest ignores the option order),
  and the temperature was fitted for exactly that: each order calibrated, then the two averaged.
- **Keep the state short**, under about 300 tokens.
- **Do not ask Laya for severity.** A five-level severity question piled real defects into the
  middle levels and could not grade them; severity stays with the review model.
- **Laya reads the kind of claim, not its truth.** A wrong finding that claims a crash is still a
  `defect` claim. Use the answer to route or filter findings by kind, not to decide whether a
  finding is real.

## Fine-tuning before calibrating

Calibration fits one temperature per question. A temperature never changes which option is most
probable, so it cannot make a model that ranks findings badly rank them well: it fixes how sure
the model says it is, not what it answers. Fine-tune first, if the zero-shot accuracy on your own
findings is not good enough, then calibrate the fine-tuned checkpoint (its new revision needs a
new calibration anyway).

`cursor-review-laya-examples --format laya-train` writes the same examples as rows for laya's own
fine-tuning (`laya.train.finetune`), one JSON object per line:

```json
{"state": "Code review finding\nFile: ...", "questions": [{"id": "kind", "type": "choice", "instructions": "What kind of code review finding is this?", "criteria": {"defect": "...", "style": "..."}}], "expected": {"kind": "defect"}}
```

The question is in laya's own form (`criteria` for the option descriptions). Upstream suggests a
few hundred examples. This shape follows upstream's description of the trainer's input; check it
against the `laya.train` version you train with before a long run, since it was not exercised
here.

## How it is built

`Dockerfile` (context: this directory) has three stages:

1. **export**: installs hash-pinned PyTorch (CPU), Transformers and ONNX tooling from
   `export/requirements.txt`, fetches laya's source at a pinned commit, downloads the checkpoint
   files from Hugging Face at a pinned revision and checks each against `export/checkpoint.sha256`,
   then runs laya's own `scripts/export_onnx.py` offline. The export checks the graph against
   PyTorch at batch 1, 2 and 3. ONNX Runtime's shared library is taken from the hash-pinned
   `onnxruntime` wheel.
2. **build**: runs `go test` with the module proxy off and builds the service with cgo and the
   calibration job (`laya-calibrate`) without.
3. **runtime**: `gcr.io/distroless/cc-debian12:nonroot`, digest-pinned, with the two binaries, the
   library, the graph, the checkpoint config and the tokenizer. It runs as UID 65532.

| Pin | Value |
| --- | --- |
| Weights | `convaiinnovations/laya` (ModernBERT-large, English, Apache-2.0) at `55cf4c4ebb4ebe31b2550e8bdf3bd21b99753851`, the revision laya lists as reviewed; `model.safetensors` sha256 `891102d3…8d86c` |
| laya source (export script, Go port) | `NandhaKishorM/laya` at `bc8b1011aee51567f0a1c66bee03f1c00e72eb52` |
| Go inference | `github.com/NandhaKishorM/laya/laya-go` and `…/laya-go/onnx` at the same commit (`go.sum`), over `github.com/yalue/onnxruntime_go` |

The Go code is laya's own Go port: its tokenizer (reads `tokenizer.json`), its sequence builder
and its decoder, so the questions are encoded exactly as laya's Python encodes them. This service
adds only the HTTP surface, the limits and the mapping to the response above.

Change a pin by editing the `ARG` in `Dockerfile`, `export/checkpoint.sha256` and, for the Go side,
`go get github.com/NandhaKishorM/laya/laya-go@<commit> github.com/NandhaKishorM/laya/laya-go/onnx@<commit>`.
Regenerate `export/requirements.txt` with the command on its first line.

```sh
docker build -t laya-service laya-service
docker run --rm --read-only --cap-drop ALL --network none -p 8080:8080 laya-service   # no network needed
```

`--network none` with `-p` publishes nothing; drop `--network none` to call it from the host.

## Tests

```sh
cd laya-service && go test -race ./...
```

The tests use a stub model and, for the calibration job, a stub service (`httptest`) over
synthetic over-confident data, from which the fit must recover the temperature. Neither needs the weights nor ONNX Runtime nor the network (once the
module cache holds the dependencies; the image build runs them with `GOPROXY=off`).

## Licence

Laya's code and weights are Apache-2.0; the image carries laya's licence at
`/usr/share/doc/laya/LICENSE`.
