"""The attribution line every posted review ends with: the agent version and the provider and models used."""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cursor_pr import buildinfo, cli, engine, forge_status, providers, publication, receipt, shepherd_worker, source
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402

APP = source.File("app.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")
HEAD = "a" * 40
LINK = "Review by [Assay PR Agent](https://pr-agent.assay.guide/)"
NO_DRIFT = {"state": "could-not-check", "behind": None, "both": [], "references": []}


def outside_code_spans(text):
    """Drop the spans Markdown renders as code; only what remains is live Markdown."""
    return re.sub(r"(`+).*?\1", "", text, flags=re.S)


class VersionTests(unittest.TestCase):
    def test_a_tag_build_names_its_release(self):
        build = buildinfo.Build("c9c6c72c7b8ec1caa2689bcfd8543b50cff028a2", ("v0.11.0",), "2026-11-25T18:42:10Z")
        self.assertEqual(buildinfo.version(build), "v0.11.0")
        self.assertEqual(buildinfo.version(buildinfo.Build("c9c6c72", ("v1.2.3-rc.1",), "")), "v1.2.3-rc.1")

    def test_a_main_build_names_main_and_its_commit_never_a_release(self):
        build = buildinfo.Build("c9c6c72c7b8ec1caa2689bcfd8543b50cff028a2", ("main", "latest"), "2026-11-25T18:42:10Z")
        self.assertEqual(buildinfo.version(build), "main@c9c6c72")

    def test_another_published_build_names_its_commit(self):
        build = buildinfo.Build("c9c6c72c7b8ec1caa2689bcfd8543b50cff028a2", ("git-ref-" + "0" * 32,), "")
        self.assertEqual(buildinfo.version(build), "sha-c9c6c72")

    def test_a_local_image_given_a_commit_but_no_published_tag_is_dev(self):
        # Only a published tag makes a build a published one; a commit alone is a local build.
        sha = "c9c6c72c7b8ec1caa2689bcfd8543b50cff028a2"
        self.assertEqual(buildinfo.version(buildinfo.Build(sha, (), "2026-11-25T18:42:10Z")), "dev@c9c6c72")
        self.assertEqual(buildinfo.version(buildinfo.Build(sha, ("my-local",), "")), "dev@c9c6c72")

    def test_a_local_run_or_local_image_is_dev(self):
        with patch("cursor_pr.buildinfo.load", return_value=None):
            self.assertEqual(buildinfo.version(), "dev")
        # A local `docker build` records no commit and no tags.
        self.assertEqual(buildinfo.version(buildinfo.Build("unknown", (), "2026-11-25T18:42:10Z")), "dev")

    def test_the_version_is_read_from_the_image_build_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build-info.json"
            path.write_text(json.dumps({"sha": "0123456789abcdef0123456789abcdef01234567", "tags": "v0.12.0",
                                        "built_at": "2026-11-30T00:00:00Z"}))
            self.assertEqual(buildinfo.version(buildinfo.load(path)), "v0.12.0")


class LineTests(unittest.TestCase):
    def line(self, **value):
        return receipt.attribution(dict({"agent_version": "v0.11.0", "provider": "claude", "models": [],
                                         "provider_default_model": False}, **value))

    def test_one_model(self):
        self.assertEqual(self.line(models=["claude-sonnet-5-5"]),
                         f"{LINK} ` v0.11.0 ` · Claude Code ` claude-sonnet-5-5 `.")

    def test_several_models_are_each_named_once_in_order(self):
        self.assertEqual(self.line(provider="cursor", models=["gpt-5", "claude-4.5-sonnet"]),
                         f"{LINK} ` v0.11.0 ` · Cursor Agent ` gpt-5 `, ` claude-4.5-sonnet `.")
        many = [f"model-{n}" for n in range(6)]
        self.assertEqual(self.line(provider="codex", models=many, provider_default_model=True),
                         f"{LINK} ` v0.11.0 ` · Codex CLI ` model-0 `, ` model-1 `, ` model-2 `, ` model-3 `, 2 more, "
                         "provider default model.")

    def test_an_unknown_model_is_called_the_provider_default(self):
        self.assertEqual(self.line(provider="codex", provider_default_model=True),
                         f"{LINK} ` v0.11.0 ` · Codex CLI, provider default model.")

    def test_no_model_call_says_so(self):
        self.assertEqual(self.line(agent_version="main@c9c6c72"), f"{LINK} ` main@c9c6c72 ` · Claude Code, no model call.")

    def test_a_model_name_with_markdown_is_withheld_whole(self):
        hostile = "x`` @all [click](javascript:evil.example) <b> **bold** <!--" + "y" * 200
        line = self.line(models=[hostile])
        self.assertEqual(line, f"{LINK} ` v0.11.0 ` · Claude Code custom model.")
        # A name of the allowed shape is still quoted as code.
        name = "-".join(["model"] * 10) + "-x"
        line = self.line(models=[name])
        self.assertTrue(line.endswith(f"Claude Code ` {name} `."), line)

    def test_an_unexpected_version_is_not_posted(self):
        self.assertEqual(self.line(agent_version="v1 [x](https://evil.example)"),
                         f"{LINK} unknown version · Claude Code, no model call.")

    def test_a_receipt_saved_before_the_fields_keeps_the_plain_line(self):
        self.assertEqual(receipt.attribution({"state": "reviewed"}), providers.ATTRIBUTION)
        self.assertEqual(receipt.attribution(None), providers.ATTRIBUTION)
        self.assertEqual(receipt.footer(["Receipt."]), ["", "Receipt.", "", providers.ATTRIBUTION])

    def test_models_record(self):
        self.assertEqual(receipt.models_record(["a", None, "b", "a"]),
                         {"models": ["a", "b"], "provider_default_model": True, "model_call_incomplete": False})
        self.assertEqual(receipt.models_record([]),
                         {"models": [], "provider_default_model": False, "model_call_incomplete": False})
        self.assertEqual(receipt.models_record([receipt.INCOMPLETE]),
                         {"models": [], "provider_default_model": False, "model_call_incomplete": True})


class ReportedModelTests(unittest.TestCase):
    def test_claude_code_model_usage_names_each_model(self):
        raw = json.dumps({"type": "result", "result": "{}", "modelUsage": {
            "claude-sonnet-5-5": {"inputTokens": 1}, "claude-haiku-4-5": {"inputTokens": 1}}})
        self.assertEqual(engine.reported_models(raw), ["claude-sonnet-5-5", "claude-haiku-4-5"])

    def test_a_vertex_id_is_kept_and_a_bedrock_arn_is_reduced_to_its_model(self):
        arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-4-5-20250929-v1:0"
        raw = json.dumps({"type": "result", "result": "{}", "modelUsage": {"claude-sonnet-4-5@20250929": {}, arn: {}}})
        names = engine.reported_models(raw, "claude")
        self.assertEqual(names, ["claude-sonnet-4-5@20250929", "anthropic.claude-sonnet-4-5-20250929-v1:0"])
        # Neither the account nor the region is kept, so neither the JSON nor the comment can publish them.
        self.assertNotIn("123456789012", json.dumps(names))
        self.assertNotIn("us-east-1", json.dumps(names))
        self.assertEqual(providers.public_model("arn:aws:bedrock:us-east-1:123456789012:no-slash"), providers.CUSTOM)

    def test_a_resource_path_publishes_only_its_model(self):
        path = "projects/acme-prod-4471/locations/us-east5/publishers/anthropic/models/claude-sonnet-4-5@20250929"
        self.assertEqual(cli.configured_model(SimpleNamespace(model=path)), "claude-sonnet-4-5@20250929")
        line = receipt.attribution({"agent_version": "v0.11.0", "provider": "claude", "models": [path]})
        self.assertNotIn("acme-prod", line)
        self.assertNotIn("us-east5", line)

    def test_only_a_public_vendor_namespace_is_shown_and_a_private_one_never(self):
        # `ollama-gateway` could be a private host: the line shows the model alone.
        self.assertEqual(providers.public_model("ollama-gateway/llama3"), "llama3")
        line = receipt.attribution({"agent_version": "v0.11.0", "provider": "claude",
                                    "models": ["ollama-gateway/llama3"]})
        self.assertNotIn("ollama-gateway", line)
        # The accepted trade-off: two custom routes to one model ID show as one name.
        self.assertEqual(receipt.models_record([providers.public_model("team-a/reviewer"),
                                                providers.public_model("team-b/reviewer")])["models"], ["reviewer"])
        # A public vendor namespace still tells two vendors' models apart.
        self.assertEqual(receipt.models_record([providers.public_model("openai/gpt-oss-120b"),
                                                providers.public_model("qwen/gpt-oss-120b")])["models"],
                         ["openai/gpt-oss-120b", "qwen/gpt-oss-120b"])
        self.assertEqual(providers.public_model("anthropic/claude-sonnet-5-5"), "anthropic/claude-sonnet-5-5")
        self.assertEqual(providers.public_model("publishers/anthropic/models/claude-sonnet-4-5@20250929"),
                         "claude-sonnet-4-5@20250929")

    def test_only_the_allowed_shape_is_published_and_everything_else_is_withheld_whole(self):
        allowed = {
            "claude-sonnet-5-5": "claude-sonnet-5-5",
            # Any namespace but a public vendor's cannot be told from a private host: only the model is shown.
            "team-a/reviewer": "reviewer",
            "team-b/reviewer": "reviewer",
            "ollama-gateway/llama3": "llama3",
            "anthropic/claude-sonnet-5-5": "anthropic/claude-sonnet-5-5",
            "OpenAI/gpt-5": "OpenAI/gpt-5", "x-ai/grok-4": "x-ai/grok-4",
            "claude-opus-4-6[1m]": "claude-opus-4-6[1m]",
            "gemini-1.5-pro@001": "gemini-1.5-pro@001", "meta-llama/Llama-3.1-8B": "meta-llama/Llama-3.1-8B",
            "ollama/llama3:8b": "llama3:8b",
            # A namespace that is not shown is not checked: only the model segment is.
            "cognitivecomputations/dolphin-mixtral-8x22b": "dolphin-mixtral-8x22b",
            # `arn:` inside a model ID is not an ARN.
            "deep-learn:7b": "deep-learn:7b", "yarn:7b": "yarn:7b",
            "claude-sonnet-4-5@20250929": "claude-sonnet-4-5@20250929",
            "gpt-5.1-codex": "gpt-5.1-codex",
            "llama3.2": "llama3.2", "qwen2.5-coder": "qwen2.5-coder", "llama3:8b": "llama3:8b",
            "qwen2.5:7b-instruct": "qwen2.5:7b-instruct",
            "meta.llama3-70b-instruct-v1:0": "meta.llama3-70b-instruct-v1:0",
            "  claude-sonnet-5-5  ": "claude-sonnet-5-5",
            # Recognized cloud formats are reduced to the model first.
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-x-v1:0": "anthropic.claude-x-v1:0",
            "bedrock/arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc": "abc",
            "arn:aws-us-gov:bedrock:us-gov-west-1:123456789012:foundation-model/anthropic.claude-y": "anthropic.claude-y",
            "projects/acme/locations/us-east5/publishers/anthropic/models/claude-z@20250929": "claude-z@20250929",
            "publishers/anthropic/models/claude-z": "claude-z",
            "projects/acme/locations/us-east5/models/tuned-1": "tuned-1",
        }
        for name, published in allowed.items():
            with self.subTest(name=name):
                self.assertEqual(providers.public_model(name), published)
        withheld = [
            "checkpoints/private-team/model.gguf",          # more than one namespace segment: a directory
            "https://[gateway/models/reviewer",              # does not even parse as a URL
            "https://internal-gateway/",                     # a host
            "https://gw.example/v1/models/x?key=SECRET",     # a URL with a credential
            "https://user:token@gateway.internal",
            "ollama://llama3", "file:///home/alice/x.gguf",
            "/home/alice/models/x.gguf", "~/models/x", "./x", "../x", "C:\\Users\\alice\\x.gguf", "\\\\share\\x",
            "projects/acme-prod/locations/us-east5/endpoints/1234567890",
            "https://bedrock-runtime.us-east-1.amazonaws.com/model/arn%3Aaws%3Abedrock%3Aus-east-1%3A123456789012%3Aa%2Fb",
            "arn:aws:sagemaker:us-east-1:123456789012:endpoint/my-model",
            "arn:aws:bedrock:us-east-1:123456789012:no-resource",
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/123456789012",
            "team-a//reviewer", "/reviewer", "reviewer/", "a/b/c",
            "two words", "tab\there", "new\nline", "x" * 65, "-leading-dash", ".hidden",
            "x`` @all", "[x](javascript:alert)", "<b>bold</b>", "@everyone", "name#frag", "a?b=c", "café",
            "zero\u200bwidth", "\u202eevil", "%2e%2e/secret", "ft:gpt-4o:org:custom:123456789012",
            # Hosts, ports and credentials spelled without a scheme, and a fine-tune naming its organization.
            "user:token@gateway.internal", "10.0.0.5:11434", "gw.corp.internal:4000/claude",
            "ollama.internal:11434/llama3", "gateway.internal", "team/10.1.2.3",
            "ft:gpt-4o-mini-2024-07-18:acme-corp::9AbCdEf1", "curie:ft-acme-corp-2023-01-01-00-00-00", "ft:gpt-4o",
            "user:token@gateway/claude", "alice:s3cret@gateway", "localhost:11434/llama3", "ollama:11434",
            "gateway:4000/claude", "a:b:c", "x@y@z",
            # Keys of no known prefix: a long unbroken run of letters and digits.
            "a" * 64, "0f" * 32, "pplx-" + "Ab1" * 16, "Zx9Qw8Er7Ty6Ui5Op4As3Df2", "ollama/" + "K" * 24,
            "sk-abc123@gateway/claude", "alice@gateway/claude", "alice@gateway", "claude@latest",
            "ollama.k8s/llama3", "gw.corp1/claude", "llm.prod-cluster/claude", "team:x/claude",
            "sk-abc123def456ghi789jkl012mno345pqr678stu901vwx", "AKIAIOSFODNN7EXAMPLE", "ghp_abcdefghijklmnop",
            "gateway/sk-abc123", "glpat-abcdefghij", "xoxb-123-456",
        ]
        for name in withheld:
            with self.subTest(name=name):
                self.assertEqual(providers.public_model(name), providers.CUSTOM)
        for name in (None, "", "   ", 7, b"bytes", ["list"]):
            with self.subTest(name=name):
                self.assertIsNone(providers.public_model(name))

    def test_attribution_never_fails_and_never_shows_a_withheld_fragment(self):
        hostile = ["checkpoints/private-team/model.gguf", "https://internal-gateway/", "https://[gateway/models/reviewer"]
        line = receipt.attribution({"agent_version": "v0.11.0", "provider": "claude", "models": hostile})
        self.assertEqual(line, f"{LINK} ` v0.11.0 ` · Claude Code custom model.")
        for fragment in ("checkpoints", "private-team", "model.gguf", "internal-gateway", "gateway", "reviewer"):
            self.assertNotIn(fragment, line)
        # Malformed records still give a line, never an exception.
        for models in (7, [None, 3, ["x"]], {"a": 1}):
            with self.subTest(models=models):
                self.assertTrue(receipt.attribution({"agent_version": "v0.11.0", "provider": "claude",
                                                     "models": models}).startswith(LINK))
        with patch.object(receipt, "public_model", side_effect=RuntimeError("boom")):
            self.assertEqual(receipt.attribution({"agent_version": "v0.11.0", "provider": "claude", "models": ["x"]}),
                             f"{LINK} · custom model.")
        # The fallback never claims a model ran when the record shows none did.
        with patch.object(receipt, "attribution_line", side_effect=RuntimeError("boom")):
            for record, what in (({"models": []}, "no model call"),
                                 ({"models": [], "model_call_incomplete": True}, "model call did not complete"),
                                 ({"models": [], "provider_default_model": True}, "provider default model"),
                                 ({"models": ["x"]}, "custom model")):
                with self.subTest(record=record):
                    self.assertEqual(receipt.attribution(dict(record, agent_version="v0.11.0", provider="claude")),
                                     f"{LINK} · {what}.")

    def test_an_arn_from_the_setting_or_an_older_record_is_reduced_too(self):
        arn = "arn:aws:bedrock:eu-west-1:210987654321:application-inference-profile/abc123"
        self.assertEqual(cli.configured_model(SimpleNamespace(model=arn)), "abc123")
        line = receipt.attribution({"agent_version": "v0.11.0", "provider": "claude", "models": [arn]})
        self.assertNotIn("210987654321", line)
        self.assertNotIn("eu-west-1", line)
        self.assertTrue(line.endswith("Claude Code ` abc123 `."), line)

    def test_a_long_context_variant_keeps_its_suffix(self):
        raw = json.dumps({"type": "result", "result": "{}", "modelUsage": {"claude-opus-4-6[1m]": {}, "x[evil](y)": {}}})
        self.assertEqual(engine.reported_models(raw, "claude"), ["claude-opus-4-6[1m]", providers.CUSTOM])

    def test_nothing_is_read_from_the_answer_text(self):
        # The Cursor CLI's JSON result has no model field; a routing line in the answer is the model's own text,
        # which a patch can steer. No provider attributes a model from it, whatever the configured model.
        raw = json.dumps({"type": "result", "result": "> Auto routed to gpt-5\n\nreview: {}"})
        for backend in ("cursor", "claude", "codex"):
            self.assertEqual(engine.reported_models(raw, backend), [])
        # Only Claude Code reports models, and only in its structured `modelUsage` field.
        usage = json.dumps({"type": "result", "result": "{}", "modelUsage": {"gpt-5": {}}})
        self.assertEqual(engine.reported_models(usage, "cursor"), [])
        self.assertEqual(engine.reported_models(usage, "codex"), [])

    def test_a_name_that_is_not_a_model_id_is_ignored(self):
        raw = json.dumps({"type": "result", "result": "> Auto routed to [x](https://evil.example) @all\n\n{}",
                          "modelUsage": {"`bad`": {}, "": {}, "a" * 300: {}}})
        # A model ran under each of these names; none may be shown, so they show as one custom model.
        self.assertEqual(engine.reported_models(raw), [providers.CUSTOM])
        self.assertEqual(engine.reported_models("not json"), [])
        self.assertEqual(engine.reported_models(json.dumps({"type": "result", "result": "{}"})), [])


class InvokeTests(unittest.TestCase):
    """What one provider call reports, through the real `invoke` with a stubbed Claude Code CLI."""

    def call(self, answer, usage):
        out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer,
                          "usage": {"input_tokens": 3}, "modelUsage": usage}).encode()
        completed = engine.subprocess.CompletedProcess(["claude"], 0, out, b"")
        with patch.object(engine.shutil, "which", return_value="/usr/bin/claude"), \
             patch.object(engine.subprocess, "run", return_value=completed), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "REVIEW_AUTH_MODE": "api-key"}):
            return engine.invoke("prompt", None, {})

    def test_every_reported_model_is_kept_and_the_footer_counts_past_four(self):
        names = [f"claude-model-{n}" for n in range(5)]
        result = self.call("review:\n  key_issues_to_review: []\n", {name: {} for name in names})
        self.assertEqual(result["models"], names)
        line = receipt.attribution({"agent_version": "v0.11.0", "provider": "claude", "models": result["models"]})
        self.assertTrue(line.endswith("` claude-model-3 `, 1 more."), line)

    def test_a_cli_that_exits_after_the_model_ran_still_names_it(self):
        out = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True,
                          "modelUsage": {"claude-sonnet-5-5": {}}}).encode()
        failed = engine.subprocess.CompletedProcess(["claude"], 1, out, b"")
        with patch.object(engine.shutil, "which", return_value="/usr/bin/claude"), \
             patch.object(engine.subprocess, "run", return_value=failed), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "REVIEW_AUTH_MODE": "api-key"}), \
             self.assertRaises(engine.ModelFailure) as caught:
            engine.invoke("prompt", None, {})
        self.assertEqual(caught.exception.models, ["claude-sonnet-5-5"])

    def test_only_a_successful_answer_counts_as_one(self):
        self.assertTrue(engine.completed_answer(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                                            "result": "review: [unclosed"})))
        for raw in ("", "not json", json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": "Invalid API key"}),
                    json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": " "}),
                    json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "API Error: 401",
                                "usage": {"input_tokens": 0, "output_tokens": 0}}),
                    json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "API Error: 401",
                                "usage": {"input_tokens": 0.0, "output_tokens": 0.0}})):
            self.assertFalse(engine.completed_answer(raw), raw)

    def test_a_cli_that_exits_after_spending_tokens_counts_as_a_model_that_ran(self):
        out = json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                          "usage": {"input_tokens": 1200, "output_tokens": 40}}).encode()
        failed = engine.subprocess.CompletedProcess(["claude"], 1, out, b"")
        with patch.object(engine.shutil, "which", return_value="/usr/bin/claude"), \
             patch.object(engine.subprocess, "run", return_value=failed), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "REVIEW_AUTH_MODE": "api-key"}), \
             self.assertRaises(engine.ModelFailure) as caught:
            engine.invoke("prompt", None, {})
        self.assertEqual(caught.exception.usage, {"input_tokens": 1200, "output_tokens": 40})
        args, row = SimpleNamespace(model="claude-opus-5-5", models_used=[]), {"model_invocations": 1, "state": "failed"}
        cli.note_models(args, row, None, failure=caught.exception)
        self.assertEqual((row["models"], row.get("model_call_incomplete")), (["claude-opus-5-5"], None))

    def test_an_answer_that_could_not_be_saved_keeps_its_attribution(self):
        answer = {"findings": [], "dropped": [], "model_usage": {"input_tokens": 3}, "models": ["claude-sonnet-5-5"]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "invoke", return_value=answer), \
             patch.object(engine.tempfile, "NamedTemporaryFile", side_effect=OSError(28, "No space left on device")), \
             self.assertRaises(OSError) as caught:
            engine.review("prompt", None, {}, Path(tmp), "org/repo#1")
        args, row = SimpleNamespace(model=None, models_used=[]), {"model_invocations": 1, "state": "failed"}
        cli.note_models(args, row, None, failure=caught.exception)
        self.assertEqual((row["models"], row.get("model_call_incomplete")), (["claude-sonnet-5-5"], None))
        self.assertEqual(receipt.models_record(args.models_used)["models"], ["claude-sonnet-5-5"])

    def test_an_answer_that_cannot_be_encoded_for_the_cache_keeps_its_attribution(self):
        answer = {"findings": [], "dropped": [], "models": ["claude-sonnet-5-5"], "odd": object()}
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "invoke", return_value=answer):
            with self.assertRaises(TypeError) as caught:
                engine.review("prompt", None, {}, Path(tmp), "org/repo#1")
            # The half-written temporary file is removed; only the lock remains.
            self.assertEqual([p.suffix for p in Path(tmp).iterdir()], [".lock"])
        self.assertEqual((caught.exception.answered, caught.exception.models), (True, ["claude-sonnet-5-5"]))

    def test_a_successful_answer_before_a_nonzero_exit_counts_as_one(self):
        out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "review: {}",
                          "usage": {"input_tokens": 0, "output_tokens": 5}}).encode()
        failed = engine.subprocess.CompletedProcess(["codex"], 1, out, b"")
        with patch.object(engine.shutil, "which", return_value="/usr/bin/claude"), \
             patch.object(engine.subprocess, "run", return_value=failed), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k", "REVIEW_AUTH_MODE": "api-key"}), \
             self.assertRaises(engine.ModelFailure) as caught:
            engine.invoke("prompt", None, {})
        self.assertTrue(caught.exception.answered)

    def test_a_failed_cleanup_never_hides_who_answered(self):
        answer = {"findings": [], "dropped": [], "models": ["claude-sonnet-5-5"]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "invoke", return_value=answer), \
             patch.object(engine.os, "replace", side_effect=PermissionError(13, "read-only")), \
             patch.object(engine.Path, "unlink", side_effect=OSError(30, "cleanup failed")):
            with self.assertRaises(PermissionError) as caught:
                engine.review("prompt", None, {}, Path(tmp), "org/repo#1")
        self.assertEqual((caught.exception.answered, caught.exception.models), (True, ["claude-sonnet-5-5"]))
        self.assertEqual(str(caught.exception), "[Errno 13] read-only")

    def test_an_error_that_takes_no_attributes_is_raised_as_it_is_and_cleaned_up(self):
        class Slotted(OSError):
            __slots__ = ()
            answered = property(lambda self: False)
        answer = {"findings": [], "dropped": [], "models": ["claude-sonnet-5-5"]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "invoke", return_value=answer), \
             patch.object(engine.os, "replace", side_effect=Slotted(5, "custom filesystem")):
            with self.assertRaises(Slotted):
                engine.review("prompt", None, {}, Path(tmp), "org/repo#1")
            self.assertEqual([p.suffix for p in Path(tmp).iterdir()], [".lock"])

    def test_any_failure_after_the_answer_keeps_who_answered(self):
        answer = {"dropped": [], "models": ["claude-sonnet-5-5"]}  # No `findings`: checking it raises KeyError.
        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, "invoke", return_value=answer):
            with self.assertRaises(KeyError) as caught:
                engine.review("prompt", None, {}, Path(tmp), "org/repo#1")
        self.assertEqual((caught.exception.answered, caught.exception.models), (True, ["claude-sonnet-5-5"]))

    def test_a_single_string_of_models_is_one_name_never_its_characters(self):
        line = receipt.attribution({"agent_version": "v0.11.0", "provider": "claude", "models": "user:token@gw.internal"})
        self.assertEqual(line, f"{LINK} ` v0.11.0 ` · Claude Code custom model.")
        args, row = SimpleNamespace(model=None, models_used=[]), {"model_invocations": 0, "state": "cached"}
        cli.note_models(args, row, {"models": "user:token@gw.internal"})
        self.assertEqual(row["models"], [providers.CUSTOM])

    def test_recording_never_fails_a_review(self):
        args, row = SimpleNamespace(model=None, models_used=[]), {"model_invocations": 1, "state": "called"}
        with patch.object(cli.providers, "public_model", side_effect=RuntimeError("boom")):
            cli.note_models(args, row, {"models": ["x"]})
        self.assertEqual((row["models"], args.models_used), ([providers.CUSTOM], [providers.CUSTOM]))
        # Without an answer, an error while recording never claims that a model ran.
        args, row = SimpleNamespace(model=None, models_used=[]), {"model_invocations": 1, "state": "failed"}
        with patch.object(cli.providers, "public_model", side_effect=RuntimeError("boom")):
            cli.note_models(args, row, None, failure=engine.ModelFailure("x", models=["x"]))
        self.assertEqual((row["models"], row["model_call_incomplete"]), ([], True))
        self.assertTrue(receipt.models_record(args.models_used)["model_call_incomplete"])

    def test_reported_names_count_even_when_usage_cannot_be_read(self):
        args, row = SimpleNamespace(model=None, models_used=[]), {"model_invocations": 1, "state": "failed"}
        failure = engine.ModelFailure("x", {"input_tokens": 1}, models=["claude-sonnet-5-5"])
        with patch.object(cli.receipt, "usage_totals", side_effect=RuntimeError("boom")):
            cli.note_models(args, row, None, failure=failure)
        self.assertEqual((row["models"], row.get("model_call_incomplete")), (["claude-sonnet-5-5"], None))

    def test_a_name_cached_by_an_earlier_build_is_vetted_again(self):
        args, row = SimpleNamespace(model=None, models_used=[]), {"model_invocations": 0, "state": "cached"}
        cli.note_models(args, row, {"models": ["user:token@gw.internal", "a" * 150, "claude-sonnet-5-5"]})
        self.assertEqual(row["models"], [providers.CUSTOM, "claude-sonnet-5-5"])

    def test_a_model_listed_with_no_tokens_spent_is_not_reported(self):
        raw = json.dumps({"type": "result", "modelUsage": {
            "claude-sonnet-5-5": {"inputTokens": 0, "outputTokens": 0, "costUSD": 0, "contextWindow": 200000,
                                  "maxOutputTokens": 32000},
            "claude-haiku-4-5": {"inputTokens": 9, "contextWindow": 200000},
            "claude-cost-only": {"inputTokens": 0, "costUSD": 0, "contextWindow": 200000}}})
        self.assertEqual(engine.reported_models(raw, "claude"), ["claude-haiku-4-5"])

    def test_a_refused_answer_still_names_the_model_that_wrote_it(self):
        with self.assertRaises(engine.ModelFailure) as caught:
            self.call("review: [unclosed", {"claude-sonnet-5-5": {}})
        self.assertEqual(caught.exception.models, ["claude-sonnet-5-5"])


class ReviewTests(unittest.TestCase):
    """The models and version reach the JSON report, the receipt and the posted comment."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.calls = 0
        self.posts = []

    def run_review(self, *options, reported=(), version="v0.11.0"):
        args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", str(self.tmp),
                                        "--cache-dir", str(self.tmp / "cache"), "--max-input-tokens", "6000", *options])

        def invoke(prompt, model, anchors, **kwargs):
            self.calls += 1
            answer = {"findings": [], "dropped": [], "model_usage": {"input_tokens": 10, "output_tokens": 2}}
            return dict(answer, models=list(reported)) if reported else answer
        change = source.Change(HEAD, [APP], "org/repo#1")
        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli, "scan_files", return_value=[]), patch.object(engine, "invoke", side_effect=invoke), \
             patch.object(cli.drift, "forge", return_value=NO_DRIFT), \
             patch.object(cli.buildinfo, "version", return_value=version), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude"}), \
             seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: self.posts.append(args[3])):
            report, _ = cli.run_request(args)
            cli.publish("org/repo#1", report["head"], report)
        self.report = report
        return report, self.posts[-1]

    def test_a_reported_model_is_named_in_the_report_receipt_and_comment(self):
        report, body = self.run_review(reported=["claude-sonnet-5-5"])
        self.assertEqual((report["agent_version"], report["models"], report["provider_default_model"]),
                         ("v0.11.0", ["claude-sonnet-5-5"], False))
        self.assertEqual({key: report["receipt"][key] for key in ("agent_version", "models", "provider_default_model")},
                         {"agent_version": "v0.11.0", "models": ["claude-sonnet-5-5"], "provider_default_model": False})
        self.assertEqual(report["passes"][0]["models"], ["claude-sonnet-5-5"])
        self.assertTrue(body.endswith(f"\n\n{LINK} ` v0.11.0 ` · Claude Code ` claude-sonnet-5-5 `.\n"), body)
        self.assertEqual(body.count("pr-agent.assay.guide"), 1)

    def test_a_main_build_and_the_configured_model_when_none_is_reported(self):
        report, body = self.run_review("--model", "claude-opus-5-5", version="main@c9c6c72")
        self.assertEqual(report["models"], ["claude-opus-5-5"])
        self.assertTrue(body.endswith(f"{LINK} ` main@c9c6c72 ` · Claude Code ` claude-opus-5-5 `.\n"), body)

    def test_an_unknown_default_model_is_not_guessed(self):
        for options in ((), ("--model", "auto")):
            with self.subTest(options=options):
                report, body = self.run_review(*options, version="dev")
                self.assertEqual((report["models"], report["provider_default_model"]), ([], True))
                self.assertTrue(body.endswith(f"{LINK} ` dev ` · Claude Code, provider default model.\n"), body)

    def test_a_cache_hit_names_the_model_of_the_cached_answer(self):
        self.run_review(reported=["claude-sonnet-5-5"])
        report, body = self.run_review()
        self.assertEqual((self.calls, report["cache_hit"], report["models"]), (1, True, ["claude-sonnet-5-5"]))
        self.assertTrue(body.endswith(f"{LINK} ` v0.11.0 ` · Claude Code ` claude-sonnet-5-5 `.\n"), body)

    def test_a_failed_call_names_the_model_the_provider_reported(self):
        args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", str(self.tmp),
                                        "--cache-dir", str(self.tmp / "cache"), "--max-input-tokens", "6000"])

        def invoke(prompt, model, anchors, **kwargs):
            self.calls += 1
            engine.started += 1  # The CLI ran, as the real invoke counts it, and its answer was refused.
            raise engine.ModelFailure("Claude returned an invalid review: ReviewError", models=["claude-sonnet-5-5"])
        change = source.Change(HEAD, [APP], "org/repo#1")
        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli, "scan_files", return_value=[]), patch.object(engine, "invoke", side_effect=invoke), \
             patch.object(cli.drift, "forge", return_value=NO_DRIFT), \
             patch.object(cli.buildinfo, "version", return_value="v0.11.0"), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude"}), \
             seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: self.posts.append(args[3])):
            report, _ = cli.run_request(args)
            cli.publish("org/repo#1", report["head"], report)
        self.assertEqual((report["state"], report["models"], report["provider_default_model"]),
                         ("model-unavailable", ["claude-sonnet-5-5"], False))
        self.assertTrue(self.posts[-1].endswith(f"{LINK} ` v0.11.0 ` · Claude Code ` claude-sonnet-5-5 `.\n"),
                        self.posts[-1])

    def test_a_review_without_a_model_call_says_so(self):
        report, body = self.run_review("--max-input-tokens", "1", reported=["claude-sonnet-5-5"])
        self.assertEqual((report["state"], self.calls, report["models"], report["provider_default_model"]),
                         ("over-budget", 0, [], False))
        self.assertTrue(body.endswith(f"{LINK} ` v0.11.0 ` · Claude Code, no model call.\n"), body)

    def test_a_configured_model_with_markdown_is_quoted(self):
        hostile = "m`` @all [x](javascript:evil.example) <b>"
        report, body = self.run_review("--model", hostile)
        # Withheld whole: neither the JSON nor the comment carries any of it.
        self.assertEqual(report["models"], [providers.CUSTOM])
        # (The report's older `model` field, which predates attribution and is never posted, keeps the setting.)
        self.assertNotIn("javascript", json.dumps([report["models"], report["receipt"], report["passes"]]))
        self.assertTrue(body.endswith(f"{LINK} ` v0.11.0 ` · Claude Code custom model.\n"), body)
        last = body.rstrip("\n").rsplit("\n", 1)[1]
        live = outside_code_spans(last.removeprefix(LINK))
        for marker in ("@all", "evil.example", "``", "<b>"):
            self.assertNotIn(marker, live)

    def test_each_attempt_names_its_models_and_the_request_lists_each_once(self):
        args = SimpleNamespace(model=None, models_used=[])
        rows = [{"model_invocations": 1, "state": "called"}, {"model_invocations": 0, "state": "cached"},
                {"model_invocations": 1, "state": "called"}, {"model_invocations": 1, "state": "failed"},
                {"model_invocations": 0, "state": "monthly-budget-skipped"}]
        answers = [{"models": ["claude-sonnet-5-5"]}, {"models": ["claude-haiku-4-5"]},
                   {"models": ["claude-sonnet-5-5"]}, None, None]
        for row, answer in zip(rows, answers):
            cli.note_models(args, row, answer)
        self.assertEqual([row.get("models") for row in rows],
                         [["claude-sonnet-5-5"], ["claude-haiku-4-5"], ["claude-sonnet-5-5"], [], None])
        # The failed call started the CLI with no evidence that a model ran: it names no model, not even the default.
        self.assertEqual([row.get("model_call_incomplete") for row in rows], [None, None, None, True, None])
        self.assertEqual(receipt.models_record(args.models_used),
                         {"models": ["claude-sonnet-5-5", "claude-haiku-4-5"], "provider_default_model": False,
                          "model_call_incomplete": True})

    def failing_review(self, failure, *options):
        args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", str(self.tmp),
                                        "--cache-dir", str(self.tmp / "cache"), "--max-input-tokens", "6000", *options])

        def invoke(prompt, model, anchors, **kwargs):
            engine.started += 1  # The CLI started, as the real invoke counts it.
            raise failure
        change = source.Change(HEAD, [APP], "org/repo#1")
        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli, "scan_files", return_value=[]), patch.object(engine, "invoke", side_effect=invoke), \
             patch.object(cli.drift, "forge", return_value=NO_DRIFT), \
             patch.object(cli.buildinfo, "version", return_value="v0.11.0"), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude"}), \
             seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: self.posts.append(args[3])):
            report, _ = cli.run_request(args)
            cli.publish("org/repo#1", report["head"], report)
        return report, self.posts[-1]

    def test_a_cli_that_refuses_its_credentials_names_no_model(self):
        failure = engine.ModelFailure("Claude exited 1: check the Claude credentials. No retry was made.")
        report, body = self.failing_review(failure, "--model", "claude-opus-5-5")
        self.assertEqual((report["state"], report["models"], report["provider_default_model"],
                          report["model_call_incomplete"]), ("model-unavailable", [], False, True))
        self.assertTrue(body.endswith(f"{LINK} ` v0.11.0 ` · Claude Code, model call did not complete.\n"), body)
        self.assertNotIn("claude-opus-5-5", body)

    def test_zeroed_usage_is_no_evidence_of_inference(self):
        failure = engine.ModelFailure("Claude exited 1: check the Claude credentials. No retry was made.",
                                      {"input_tokens": 0, "output_tokens": 0})
        report, body = self.failing_review(failure, "--model", "claude-opus-5-5")
        self.assertEqual((report["models"], report["model_call_incomplete"]), ([], True))
        self.assertTrue(body.endswith("Claude Code, model call did not complete.\n"), body)

    def test_a_failure_with_evidence_of_inference_names_the_configured_model(self):
        for failure in (engine.ModelFailure("Claude returned an invalid review: ReviewError", answered=True),
                        engine.ModelFailure("Claude exceeded the 120-second limit", {"input_tokens": 9},
                                            interrupted=True)):
            with self.subTest(failure=str(failure)):
                report, body = self.failing_review(failure, "--model", "claude-opus-5-5")
                self.assertEqual((report["models"], report["model_call_incomplete"]), (["claude-opus-5-5"], False))
                self.assertTrue(body.endswith("Claude Code ` claude-opus-5-5 `.\n"), body)

    def test_an_upgrade_does_not_repost_the_same_review(self):
        # The retry keys a summary is posted under do not change with the version or the models it names.
        _, before = self.run_review(reported=["claude-sonnet-5-5"])
        keys = []
        with seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: keys.append(kwargs)):
            for version, models in (("v0.11.0", ["claude-sonnet-5-5"]), ("main@c9c6c72", ["claude-opus-5-5"])):
                report = dict(self.report, agent_version=version, models=models)
                report["receipt"] = receipt.build(report)
                cli.publish("org/repo#1", HEAD, report)
            plain = {key: value for key, value in self.report.items()
                     if key not in ("agent_version", "models", "provider_default_model")}
            plain["receipt"] = receipt.build(plain)
            cli.publish("org/repo#1", HEAD, plain)
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(keys[0], keys[2])
        self.assertIn(providers.ATTRIBUTION, keys[0]["dedupe_body"])
        self.assertIn(providers.ATTRIBUTION, keys[0]["legacy_dedupe_body"])
        self.assertNotIn("claude-sonnet", keys[0]["dedupe_body"] + keys[0]["legacy_dedupe_body"])

    def test_a_full_comment_keeps_its_retry_keys_whatever_the_line_names(self):
        # Near the comment limit, a longer attribution line leaves less room for findings. The retry keys are
        # fitted on their own with the plain line, so they match the keys of a build without the new line.
        self.run_review(reported=["claude-sonnet-5-5"])
        findings = [{"path": "app.py", "line": 1, "end_line": 1, "title": f"Finding {n}",
                     "message": f"{n} " + "word " * 160, "evidence": "verified"} for n in range(40)]
        plain = {key: value for key, value in self.report.items()
                 if key not in ("agent_version", "models", "provider_default_model")}
        plain["findings"] = findings
        variants = [plain]
        for version, models in (("v0.11.0", ["a"]), ("main@c9c6c72", [f"model-{n}-" + "x" * 56 for n in range(6)])):
            variants.append(dict(plain, agent_version=version, models=models, provider_default_model=True))
        keys, bodies = [], []
        for value in variants:
            value = dict(value, receipt=receipt.build(value))
            with seams.seam("post_comment", publication,
                              side_effect=lambda *args, **kwargs: (bodies.append(args[3]), keys.append(kwargs))):
                cli.publish("org/repo#1", HEAD, value)
        self.assertTrue(all(len(body.encode()) <= cli.FORGE_COMMENT_BYTES for body in bodies))
        # The bodies themselves differ in what fits; the keys do not.
        self.assertNotEqual(bodies[0].rsplit("\n\n", 1)[0], bodies[2].rsplit("\n\n", 1)[0])
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(keys[0], keys[2])

    def test_a_replacement_review_reports_the_models_of_both_attempts(self):
        first = {"agent_version": "v0.11.0", "model_invocations": 1, "model_usage": None, "provider": "claude",
                 "models": ["a"], "provider_default_model": False}
        second = dict(first, models=["b"], provider_default_model=True)
        combined = cli.account_review_attempts(first, second)
        self.assertEqual((combined["models"], combined["provider_default_model"]), (["a", "b"], True))


class CheckRunTests(unittest.TestCase):
    def value(self, **receipt_fields):
        return {"provider": "claude", "state": "reviewed", "head": HEAD, "findings": [], "checks": [], "omitted": [],
                "receipt": receipt_fields}

    def test_the_check_run_summary_ends_with_the_attribution(self):
        value = self.value(agent_version="v0.11.0", provider="claude", models=["claude-sonnet-5-5"])
        title, detail, head = forge_status.facts(value)
        run = forge_status.github(value, "https://github.com/o/r/pull/1", title, detail, head)
        self.assertEqual(run["output"]["title"], "reviewed: 0 model findings")
        self.assertTrue(run["output"]["summary"].endswith(f"\n\n{LINK} ` v0.11.0 ` · Claude Code ` claude-sonnet-5-5 `."))

    def test_a_report_without_the_fields_keeps_the_summary_unchanged(self):
        value = self.value(state="reviewed")
        title, detail, head = forge_status.facts(value)
        run = forge_status.github(value, "https://github.com/o/r/pull/1", title, detail, head)
        self.assertEqual(run["output"]["summary"], f"Assay PR Agent review of {HEAD}\n\n{detail}")


class ShepherdTests(unittest.TestCase):
    def test_a_pushed_repair_names_the_model_that_proposed_it(self):
        result = SimpleNamespace(models=("claude-sonnet-5-5",))
        with patch.object(shepherd_worker.buildinfo, "version", return_value="v0.11.0"), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "claude", "REVIEW_MODEL": ""}):
            agent = shepherd_worker.repair_agent("c" * 40, result)
        self.assertEqual(agent, {"commit": "c" * 40, "agent_version": "v0.11.0", "provider": "claude",
                                 "models": ["claude-sonnet-5-5"], "provider_default_model": False,
                                 "model_call_incomplete": False})
        line = shepherd_worker.repair_attribution({"repair_agent": agent}, "c" * 40, "repair")
        self.assertEqual(line, "Repair proposed by [Assay PR Agent](https://pr-agent.assay.guide/) ` v0.11.0 ` · "
                               "Claude Code ` claude-sonnet-5-5 `.")
        # Only for the repair commit the proposal was recorded for, and never for a merge.
        self.assertIsNone(shepherd_worker.repair_attribution({"repair_agent": agent}, "d" * 40, "repair"))
        self.assertIsNone(shepherd_worker.repair_attribution({"repair_agent": agent}, "c" * 40, "merge"))
        self.assertIsNone(shepherd_worker.repair_attribution({}, "c" * 40, "repair"))

    def test_a_repair_without_a_reported_model_uses_the_setting_or_the_default(self):
        with patch.object(shepherd_worker.buildinfo, "version", return_value="dev"), \
             patch.dict("os.environ", {"REVIEW_PROVIDER": "codex", "REVIEW_MODEL": "gpt-5.1-codex"}):
            agent = shepherd_worker.repair_agent("c" * 40, SimpleNamespace(models=()))
        self.assertEqual((agent["models"], agent["provider_default_model"]), (["gpt-5.1-codex"], False))
        with patch.dict("os.environ", {"REVIEW_PROVIDER": "codex", "REVIEW_MODEL": "auto"}):
            agent = shepherd_worker.repair_agent("c" * 40, SimpleNamespace(models=()))
        self.assertEqual((agent["models"], agent["provider_default_model"]), ([], True))

    def test_the_notice_carries_the_line_last(self):
        worker = shepherd_worker.Worker.__new__(shepherd_worker.Worker)
        notices = []
        worker.forge = SimpleNamespace(notice=lambda number, body: notices.append(body))
        worker.queue = SimpleNamespace(usage=lambda job: (1, 100))
        self.assertTrue(worker.notify(("p", 7, 1), "Pushed repair commit.", footer="Repair proposed by X."))
        self.assertTrue(notices[0].endswith("Reserved input tokens: 100.\n\nRepair proposed by X."))
        self.assertTrue(worker.notify(("p", 7, 1), "Stopped."))
        self.assertTrue(notices[1].endswith("Reserved input tokens: 100."))


if __name__ == "__main__":
    unittest.main()
