# laya-service

A small HTTP service that answers typed questions about a text with
[Laya](https://github.com/NandhaKishorM/laya), an open-weight decision model from Convai
Innovations. Each question is a `choice`, a `yesno` or a `score`; the model reads the text and the
question once (one forward pass, no generation) and returns a probability per option.

The model runs in the process, on ONNX Runtime's CPU provider. Nothing is sent to Laya's hosted
API or anywhere else: the weights are in the image and the pod needs no network egress.

It is meant to give the reviewer an optional second opinion, for example the severity of a
finding. This directory is only the service; nothing in the reviewer calls it yet.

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
  "model": {"name": "convaiinnovations/laya", "revision": "55cf4c4ebb4ebe31b2550e8bdf3bd21b99753851"}
}
```

(The numbers above illustrate the shape; they are not a recorded answer.)

Request fields:

- `state` (string, required): the text every question is answered against.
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
on held-out data, so treat the numbers as a ranking signal, not a calibrated probability.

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
| `LAYA_CHECKPOINT_DIR`, `LAYA_ONNX_PATH`, `LAYA_ONNXRUNTIME_LIBRARY` | set by the image | Checkpoint (config and tokenizer), exported graph, ONNX Runtime library. |

## How it is built

`Dockerfile` (context: this directory) has three stages:

1. **export**: installs hash-pinned PyTorch (CPU), Transformers and ONNX tooling from
   `export/requirements.txt`, fetches laya's source at a pinned commit, downloads the checkpoint
   files from Hugging Face at a pinned revision and checks each against `export/checkpoint.sha256`,
   then runs laya's own `scripts/export_onnx.py` offline. The export checks the graph against
   PyTorch at batch 1, 2 and 3. ONNX Runtime's shared library is taken from the hash-pinned
   `onnxruntime` wheel.
2. **build**: runs `go test` with the module proxy off and builds the binary with cgo.
3. **runtime**: `gcr.io/distroless/cc-debian12:nonroot`, digest-pinned, with the binary, the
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
cd laya-service && go test ./...
```

The tests use a stub model and need neither the weights nor ONNX Runtime nor the network (once the
module cache holds the dependencies; the image build runs them with `GOPROXY=off`).

## Licence

Laya's code and weights are Apache-2.0; the image carries laya's licence at
`/usr/share/doc/laya/LICENSE`.
