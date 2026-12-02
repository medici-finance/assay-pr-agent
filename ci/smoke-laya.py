"""Checks a running Laya service on 127.0.0.1:8080: ready, then one well-formed answer."""
import http.client
import json
import os
import math
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("LAYA_SMOKE_URL", "http://127.0.0.1:8080")
# The service's deadline for the classification, when ci/smoke-laya.sh replaced it. Unset or
# empty, the service keeps its own default of 30 s.
INFERENCE_SECONDS = int(os.environ.get("LAYA_SMOKE_INFERENCE_SECONDS") or "30")
OPTIONS = ["nit", "low", "medium", "high"]
REQUEST = {
    "state": "cleanup() ignores the error from os.Remove, so a failed delete is reported as success.",
    "questions": [
        {"id": "severity", "type": "choice", "instructions": "How severe is this review finding?",
         "options": OPTIONS},
        {"id": "real", "type": "yesno", "instructions": "Is this a real defect?"},
    ],
}


def fail(message):
    sys.exit("smoke test failed: " + message)


def ready(deadline):
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/readyz", timeout=5) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    fail("/readyz did not return 200 in time")


def check_probabilities(answer, labels):
    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, dict) or list(probabilities) != labels:
        fail("probabilities of %r are not keyed by its options in order: %r" % (answer.get("id"), probabilities))
    values = list(probabilities.values())
    # bool is an int subclass in Python, so a JSON true/false would otherwise pass as 1/0.
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and math.isfinite(v) and 0 <= v <= 1 for v in values):
        fail("probabilities of %r are not in [0, 1]: %r" % (answer.get("id"), values))
    if abs(sum(values) - 1) > 0.01:
        fail("probabilities of %r sum to %f" % (answer.get("id"), sum(values)))
    if answer.get("answer") not in labels:
        fail("answer of %r is not one of its options: %r" % (answer.get("id"), answer.get("answer")))
    # Ties after rounding are allowed: laya picks before it rounds.
    if probabilities[answer["answer"]] < max(values):
        fail("answer of %r is %r, not a most probable option: %r"
             % (answer.get("id"), answer["answer"], probabilities))


def main(ready_seconds=300):
    ready(time.monotonic() + ready_seconds)
    request = urllib.request.Request(BASE + "/v1/classify", data=json.dumps(REQUEST).encode(),
                                     headers={"Content-Type": "application/json"})
    started = time.monotonic()
    try:
        # The service may wait its deadline for an inference slot and again for the inference:
        # wait longer than both, so a slow answer ends as the service's own 504.
        with urllib.request.urlopen(request, timeout=2 * INFERENCE_SECONDS + 30) as response:
            body = json.load(response)
    except urllib.error.HTTPError as error:
        fail("/v1/classify returned %d after %.1f s: %s"
             % (error.code, time.monotonic() - started, error.read()[:500]))
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        # The checker's own timeout, or the service gone before it finished answering.
        fail("/v1/classify failed after %.1f s: %s" % (time.monotonic() - started, error))
    took = time.monotonic() - started
    answers = body.get("answers")
    if not isinstance(answers, list) or [a.get("id") for a in answers] != ["severity", "real"]:
        fail("unexpected answers: %r" % (answers,))
    check_probabilities(answers[0], OPTIONS)
    check_probabilities(answers[1], ["yes", "no"])
    if not body.get("model", {}).get("revision"):
        fail("no model revision in %r" % (body.get("model"),))
    print("smoke test passed in %.1f s: severity=%s real=%s" % (took, answers[0]["answer"], answers[1]["answer"]))


if __name__ == "__main__":
    main()
