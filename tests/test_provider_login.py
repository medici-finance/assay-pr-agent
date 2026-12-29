import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import engine, setup


class ContainerLoginTests(unittest.TestCase):
    def test_native_login_then_review_with_persisted_session(self):
        fixture = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
assert not any(k in os.environ for k in ('REVIEW_GITLAB_TOKEN','ANTHROPIC_API_KEY','CODEX_API_KEY'))
home = Path.home()
assert home.name == name
if name == 'codex':
    assert Path(os.environ['CODEX_HOME']) == home / '.codex'
flag = home / 'fixture-session'
args = sys.argv[1:]
if args in (['login','status'], ['auth','status','--json']):
    if name == 'claude':
        print(json.dumps({'loggedIn':True, 'authMethod':'claude.ai' if flag.exists() else 'api_key'}))
        sys.exit(0)
    sys.exit(0 if flag.exists() else 1)
if args in (['login','--device-auth'], ['auth','login','--claudeai']):
    assert Path.cwd() == home
    with flag.open('a') as f: f.write('login\\n')
    sys.exit(0)
assert flag.exists() and Path.cwd() != home and sys.stdin.read() == 'fixture patch'
answer = json.dumps({'review':{'key_issues_to_review':[]}})
if name == 'codex':
    assert args[0]=='exec' and '--ephemeral' in args
    Path(args[args.index('--output-last-message')+1]).write_text(answer)
    effort = [arg for arg in args if arg.startswith('model_reasoning_effort=')]
    (home / 'efforts').open('a').write(json.dumps(effort) + '\\n')
    print(json.dumps({'type':'turn.completed'}))
else:
    assert args[0]=='-p' and '--safe-mode' in args and '--bare' not in args
    assert args[args.index('--tools')+1]=='' and args[args.index('--max-turns')+1]=='1'
    effort = args[args.index('--effort')+1:][:1] if '--effort' in args else []
    (home / 'efforts').open('a').write(json.dumps(effort) + '\\n')
    print(json.dumps(dict(type='result',subtype='success',is_error=False,result=answer)))
"""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for provider in ("codex", "claude"):
                with self.subTest(provider=provider):
                    binary = directory / provider
                    binary.write_text(fixture)
                    binary.chmod(0o755)
                    auth = directory / "volume"
                    env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "REVIEW_PROVIDER": provider,
                           "REVIEW_AUTH_MODE": "login", "REVIEW_LOGIN_DIR": str(auth),
                           "REVIEW_GITLAB_TOKEN": "fixture", "CODEX_API_KEY": "fixture",
                           "ANTHROPIC_API_KEY": "fixture"}
                    with patch.dict(os.environ, env, clear=True):
                        with self.assertRaisesRegex(ValueError, "requires an installer terminal"):
                            setup.check_login(directory)
                        with patch("sys.stdin.isatty", return_value=True):
                            setup.check_login(directory, interactive=True)
                        setup.check_login(directory)
                        self.assertEqual(engine.invoke("fixture patch", None, {})["findings"], [])
                        self.assertEqual((auth/provider/"fixture-session").read_text(), "login\n")
                        # An effort is asked for only when named, and Codex gets one every model takes.
                        for effort in ("high", "xhigh"):
                            engine.invoke("fixture patch", None, {}, effort=effort)
                        self.assertEqual([json.loads(line) for line in (auth/provider/"efforts").read_text().splitlines()],
                                         {"claude": [[], ["high"], ["xhigh"]],
                                          "codex": [[]] + 2 * [['model_reasoning_effort="high"']]}[provider])
                        with patch("sys.stdin.isatty", return_value=True):
                            setup.check_login(directory, interactive=True, force=True)
                        self.assertEqual((auth/provider/"fixture-session").read_text(), "login\nlogin\n")

    def test_saved_mode_without_a_model_secret_and_legacy_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            bundle = state / ".review-setup-1"
            bundle.mkdir()
            (state / "setup").symlink_to(bundle.name)
            key_file = bundle / "old-key"
            key_file.write_text("fixture-key")
            settings = {"REVIEW_PROVIDER": "codex"}
            for mode in ("legacy", "login"):
                if mode == "login":
                    settings["REVIEW_AUTH_MODE"] = mode
                    key_file.unlink()
                (bundle/"settings.json").write_text(json.dumps({"settings":settings, "projects":[],
                    "secrets":{"CODEX_API_KEY":"old-key"}}))
                with patch.dict(os.environ, {}, clear=True):
                    setup.apply_saved_setup(state)
                    if mode == "legacy":
                        self.assertEqual(os.environ["CODEX_API_KEY"], "fixture-key")
                    else:
                        self.assertNotIn("CODEX_API_KEY", os.environ)
                        self.assertEqual(os.environ["REVIEW_AUTH_MODE"], "login")

    def test_cursor_native_login_selects_team_and_review_uses_that_session(self):
        fixture = """#!/usr/bin/env python3
from pathlib import Path
import json, os, sys
root = Path(os.environ["CURSOR_CONFIG_DIR"])
assert root == Path.home() and "CURSOR_API_KEY" not in os.environ and "REVIEW_GITLAB_TOKEN" not in os.environ
args = sys.argv[1:]
if args[0] == "status":
    print(json.dumps({"isAuthenticated": (root/"logged-in").exists()}))
elif args == ["login"]:
    assert os.environ["NO_OPEN_BROWSER"] == "1"
    (root/"logged-in").touch()
elif args[:2] == ["team", "list"]:
    assert (root/"logged-in").is_file()
    print(json.dumps({"teams": [{"id": i, "name": str(i), "isSelectable": True,
        "isActive": (root/"team").exists() and (root/"team").read_text()==str(i)} for i in [7, 9]]}))
elif args[:2] == ["team", "switch"]:
    (root/"team").write_text(args[2])
    print(json.dumps({"status":"switched", "team":{"id":int(args[2])}}))
else:
    assert args[0] == "-p" and (root/"team").read_text() == "9"
    print(json.dumps({"type":"result","subtype":"success","is_error":False,
        "result": json.dumps({"review":{"key_issues_to_review":[]}})}))
"""
        from cursor_pr import providers
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "cursor-agent"
            binary.write_text(fixture)
            binary.chmod(0o755)
            with patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"], "REVIEW_PROVIDER": "cursor",
                    "REVIEW_AUTH_MODE": "login", "REVIEW_LOGIN_DIR": tmp, "REVIEW_CURSOR_TEAM_ID": "9",
                    "CURSOR_API_KEY": "unused", "REVIEW_GITLAB_TOKEN": "unused"}, clear=True):
                with patch("sys.stdin.isatty", return_value=True):
                    setup.check_login(root, interactive=True)
                with providers.cursor_account():
                    self.assertEqual(engine.invoke("input", None, {})["findings"], [])
