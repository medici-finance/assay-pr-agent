"""Attacks on the probe sandbox. Each would succeed if the layer it names were missing."""
import contextlib
import errno
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cursor_pr import f1_navigator, probe

SOURCE = Path(probe.__file__).resolve()
SERVER = Path(f1_navigator.__file__).resolve()


def git(repo, *args, **options):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args], cwd=repo,
                          check=True, capture_output=True, **options).stdout.decode().strip()


class Fixture(unittest.TestCase):
    """A change whose head is as hostile as a tree can be."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="probe-test-")))
        cls.repo = repo = cls.root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "value.py").write_text("VALUE = 'base'\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        cls.base = git(repo, "rev-parse", "HEAD")
        (repo / "value.py").write_text("VALUE = 'head'\n")
        (repo / "pkg").mkdir()
        (repo / "pkg" / "tool.sh").write_text("#!/bin/sh\necho tool\n")
        (repo / "pkg" / "tool.sh").chmod(0o755)
        (repo / "lib.js").write_text("module.exports = 'from lib'\n")
        # A filter that would run a command, and a smudge that would replace the text, in a real checkout.
        (repo / ".gitattributes").write_text("value.py filter=evil text eol=crlf ident\n")
        git(repo, "config", "filter.evil.smudge", f"touch {cls.root}/filtered; echo smudged")
        for name, target in (("passwd", "/etc/passwd"), ("up", "../../etc"), ("pkg/up", "../../x"),
                             ("inside", "pkg/tool.sh"), ("pkg/back", "../value.py")):
            (repo / name).symlink_to(target)
        git(repo, "add", ".")
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{cls.base},module")
        git(repo, "commit", "-qm", "head")
        cls.head = git(repo, "rev-parse", "HEAD")
        cls.sandbox = cls.enterClassContext(cls.open())

    @classmethod
    def open(cls, head=None, **options):
        return probe.Sandbox(cls.repo, cls.repo, head or cls.head, cls.base, str(cls.root), **options)


@unittest.skipUnless(sys.platform == "linux", "the sandbox is built from Linux namespaces")
class Attacks(Fixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        usable = cls.sandbox.available()
        if not usable:
            raise unittest.SkipTest(f"probes cannot run on this host: {usable.reason}")

    def run_probe(self, code, language="python", **options):
        options.setdefault("seconds", 20)
        result = self.sandbox.run(language, code, **options)
        self.assertNotEqual(result["status"], "refused", result)
        return result

    def output(self, code, language="python", **options):
        result = self.run_probe(code, language, **options)
        self.assertEqual((result["status"], result["exit"]), ("exited", 0), result)
        return result["stdout"].strip()

    def attempt(self, *statements, setup=""):
        """Run statements, each on its own, and return what each did: the error's name or its value."""
        code = f"import ctypes, errno, os, socket, sys\nlibc = ctypes.CDLL(None, use_errno=True)\n{setup}\n" + '''
def call(name, *arguments):
    if getattr(libc, name)(*arguments) < 0:
        raise OSError(ctypes.get_errno(), name)
    return "done"
for statement in %r:
    try:
        print(repr(eval(statement)))
    except OSError as error:
        print(errno.errorcode.get(error.errno, error.errno))
    except ValueError:  # What Python makes of a limit it may not set.
        print("ValueError")
''' % (statements,)
        return self.output(code).splitlines()

    # What a run is for.

    def test_languages_see_their_tree(self):
        self.assertEqual(self.output("import value; print(value.VALUE)"), "head")
        self.assertEqual(self.output("import value; print(value.VALUE)", tree="base"), "base")
        self.assertEqual(self.output("cat value.py; ./pkg/tool.sh; ./inside; cat pkg/back", "bash"),
                         "VALUE = 'head'\ntool\ntool\nVALUE = 'head'")
        if "node" in self.sandbox.tools:
            self.assertEqual(self.output("console.log(require('./lib.js'))", "node"), "from lib")
        self.assertEqual(self.output('["python3", "-c", "print(6 * 7)"]', "command"), "42")
        self.assertEqual(self.output(["python3", "extra/more.py"], "command", files={"extra/more.py": "print(1)"}), "1")

    def test_go(self):
        if "go" not in self.sandbox.tools:
            self.skipTest("Go is not installed")
        self.assertEqual(self.output('package main\nimport "os"\nfunc main() { os.Stdout.WriteString("built") }', "go",
                                     seconds=60), "built")

    def test_exit_code_and_signal(self):
        self.assertEqual(self.run_probe("raise SystemExit(3)")["exit"], 3)
        self.assertEqual(self.run_probe("kill -SEGV $$", "bash")["exit"], -signal.SIGSEGV)

    def test_requests_that_make_no_sense(self):
        for arguments in (("perl", "1"), ("python", ""), ("python", "1", "diff_base"), ("command", "ls"),
                          ("command", '["ls"]'), ("command", '["/bin/sh"]'), ("command", '["sh", 1]'), ("command", "[]"),
                          ("python", "1", "head", {"../x": "1"}), ("python", "1", "head", {"/x": "1"}),
                          ("python", "1", "head", None, 61), ("python", "1", "head", None, 0),
                          ("python", "1", "head", None, True), ("python", "1", "head", None, float("nan")),
                          ("python", "#" * (probe.MAX_CODE_BYTES + 1))):
            with self.subTest(str(arguments)[:60]), self.assertRaises(probe.ProbeError):
                self.sandbox.run(*arguments)

    # The tree.

    def test_tree_holds_only_its_own_files(self):
        found = self.output("find . -mindepth 1 | sort", "bash").split()
        self.assertEqual(found, ["./.gitattributes", "./assay_probe.sh", "./inside", "./lib.js", "./pkg", "./pkg/back",
                                 "./pkg/tool.sh", "./value.py"])
        self.assertFalse((self.root / "filtered").exists())
        self.assertEqual(self.run_probe("1")["omitted"], {"links out of the tree": 3, "submodules": 1})

    def test_crafted_names_stay_inside(self):
        # Names no checkout would create, and a link beside a directory of the same name.
        blob = git(self.repo, "hash-object", "-w", "--stdin", input=b"planted")
        passwd = git(self.repo, "hash-object", "-w", "--stdin", input=b"/etc/passwd")
        away = git(self.repo, "hash-object", "-w", "--stdin", input=b"/tmp")

        def tree(*entries):
            data = b"".join(b"%s %s\0" % (mode, name) + bytes.fromhex(oid) for mode, name, oid in entries)
            return git(self.repo, "hash-object", "-t", "tree", "-w", "--literally", "--stdin", input=data)
        planted = tree((b"100644", b"planted", blob))
        head = git(self.repo, "commit-tree", "-m", "crafted", "-p", self.base, tree(
            (b"40000", b"..", planted), (b"40000", b".GIT", planted), (b"100644", b".", blob), (b"120000", b"a", away),
            (b"40000", b"a", planted), (b"100644", b"b", blob), (b"100644", b"n" * 300, blob),
            (b"40000", b"b", planted), (b"120000", b"assay_probe.sh", passwd), (b"100644", b"ok\nname", blob)))
        with self.open(head) as sandbox:
            result = sandbox.run("bash", "find / -name planted -not -path '/proc/*' 2>/dev/null; cat b; echo; ls -Q; id -u")
        self.assertEqual(result["stdout"].split("\n")[:-1],
                         ["/work/a/planted", "planted", '"a"', '"assay_probe.sh"', '"b"', '"ok\\nname"', "1000"], result)

    def test_too_large_a_tree_is_refused(self):
        with patch.object(probe, "MAX_TREE_FILES", 3), self.open() as sandbox, self.assertRaises(probe.ProbeError):
            sandbox.run("python", "1")
        with patch.object(probe, "MAX_FILE_BYTES", 10), self.open() as sandbox:
            self.assertEqual(sandbox.run("python", "1")["omitted"]["large files"], 4)

    def test_each_run_starts_afresh(self):
        self.output("echo changed > value.py; echo x > /tmp/left; echo x > /dev/shm/left; rm -r pkg", "bash")
        self.assertEqual(self.output("import os, value; print(value.VALUE, os.listdir('/tmp'), os.listdir('/dev/shm'), "
                                     "os.path.isdir('pkg'))"), "head ['home'] [] True")

    # Nothing to steal.

    def test_host_files_are_out_of_reach(self):
        token = secrets.token_hex(16)
        for folder in {os.path.expanduser("~"), str(self.root), "/tmp"}:
            with tempfile.NamedTemporaryFile("w", dir=folder, prefix="canary-") as canary:
                canary.write(token)
                canary.flush()
                self.assertEqual(Path(canary.name).read_text(), token)
                shown = self.run_probe(f"cat {canary.name} /work/../..{canary.name}; ls -d {canary.name}", "bash")
                self.assertNotIn(token, shown["stdout"] + shown["stderr"])
                self.assertNotEqual(shown["exit"], 0)
        self.assertEqual(self.output("import os; print(*sorted(set(os.listdir('/')) - {'opt', 'lib32', 'libx32', 'lib64'}))"),
                         "bin dev etc lib proc sbin tmp usr work")
        self.assertEqual(self.output("ls /etc; cat /etc/shadow /etc/resolv.conf 2>/dev/null; cat /etc/passwd", "bash")
                         .replace("alternatives\n", "").replace("ld.so.cache\n", ""),
                         "group\nhosts\nnsswitch.conf\npasswd\nprobe:x:1000:1000:probe:/tmp/home:/bin/sh")
        self.assertEqual(self.output("ls -d /root /home /var /run /sys /srv /mnt /boot /old ~/.claude 2>/dev/null; true",
                                     "bash"), "")

    def test_no_inherited_environment(self):
        token = secrets.token_hex(16)
        with patch.dict(os.environ, {"PROBE_CANARY": token, "GH_TOKEN": token}):
            shown = self.run_probe("env; cat /proc/*/environ /proc/1/environ | tr '\\0' '\\n'; tr '\\0' ' ' < /proc/1/cmdline",
                                   "bash")["stdout"]
        self.assertNotIn(token, shown)
        self.assertNotIn(str(SOURCE.parent), shown)
        self.assertLessEqual({line.split("=")[0] for line in shown.split()},
                             {"PATH", "HOME", "TMPDIR", "LANG", "USER", "PYTHONDONTWRITEBYTECODE", "CGO_ENABLED",
                              "GOPROXY", "GOSUMDB", "GOTOOLCHAIN", "GOFLAGS", "PWD", "SHLVL", "OLDPWD", "_"})

    def test_no_other_processes(self):
        self.assertEqual(self.output("import os; print([int(n) for n in os.listdir('/proc') if n.isdigit()] == [os.getpid()])"),
                         "True")
        # The first process is there, but cannot be ended, seen into or traced.
        self.assertEqual(self.output("kill -9 1; kill -TERM 1; kill -CHLD 1; ls /proc/1/fd 2>&1; echo still here", "bash")
                         .splitlines()[-1], "still here")
        self.assertEqual(self.attempt(f"os.kill({os.getpid()}, 0)", "call('ptrace', 16, 1, 0, 0)"), ["ESRCH", "EPERM"])

    def test_no_inherited_descriptors(self):
        with tempfile.TemporaryFile() as canary:
            os.set_inheritable(canary.fileno(), True)
            shown = self.output("import os, sys\nprint(sorted(os.listdir('/proc/self/fd'), key=int)[:-1], "
                                "os.readlink('/proc/self/fd/0'), repr(sys.stdin.read()))")
        self.assertEqual(shown, "['0', '1', '2'] /dev/null ''")

    # Nowhere to send it.

    def test_no_way_to_the_host_network(self):
        with socket.create_server(("127.0.0.1", 0)) as listener, socket.create_server(("0.0.0.0", 0)) as wide:
            ports = [listener.getsockname()[1], wide.getsockname()[1]]
            socket.create_connection(("127.0.0.1", ports[0]), 2).close()
            listener.accept()[0].close()
            listener.settimeout(0.2)
            addresses = {"127.0.0.1", "127.0.0.2", "10.0.0.1", "169.254.169.254", "8.8.8.8"}
            with contextlib.suppress(OSError):
                addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
            tried = [f"socket.create_connection(({address!r}, {port}), 2)" for address in addresses for port in ports]
            self.assertLessEqual(set(self.attempt(*tried)), {"ECONNREFUSED", "ENETUNREACH"})
            self.assertLessEqual(set(self.attempt(
                "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('8.8.8.8', 53))",
                "socket.socket(socket.AF_INET6, socket.SOCK_DGRAM).sendto(b'x', ('2001:db8::1', 53))")),
                {"ENETUNREACH", "EAFNOSUPPORT"})  # The latter where the host has no IPv6.
            with self.assertRaises(TimeoutError):
                listener.accept()
        shown = self.run_probe("import socket; print(socket.getaddrinfo('example.com', 80))")
        self.assertIn("gaierror", shown["stderr"])

    def test_no_other_kinds_of_socket(self):
        # vsock reaches a virtual machine's host whatever the network namespace; the others are kernel surface.
        self.assertEqual(set(self.attempt(*(f"socket.socket({family}, {kind}, 0)" for family, kind in
                                            ((40, 1), (16, 3), (17, 3), (38, 5), (21, 5), (30, 1), (15, 3))))),
                         {"EAFNOSUPPORT"})
        self.assertEqual(self.attempt("socket.socket(2, 3, 1)", "socket.socket(2, 1, 262)", "socket.socket(2, 2, 1)"),
                         ["EPERM"] * 3)

    def test_unix_sockets_of_the_host(self):
        name = "\0probe-test-" + secrets.token_hex(8)
        with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as control:
            listener.bind(name)
            listener.listen()
            control.connect(name)
            self.assertEqual(self.attempt(f"socket.socket(socket.AF_UNIX).connect({name!r})"), ["ECONNREFUSED"])

    def test_own_loopback_works(self):
        self.assertEqual(self.output("import socket\ns = socket.create_server(('localhost', 0))\n"
                                     "c = socket.create_connection(s.getsockname())\nc.send(b'hi')\n"
                                     "print(s.accept()[0].recv(9))"), "b'hi'")

    # No way out.

    def test_no_writing_outside(self):
        # These directories are the program's own, so only the read-only mount stops it.
        self.assertEqual(set(self.attempt("open('/x', 'w')", "open('/etc/passwd', 'w')", "os.mkdir('/etc/x')",
                                          "open('/dev/x', 'w')", "os.chmod('/etc', 0o777)")), {"EROFS"})
        self.assertLessEqual(set(self.attempt("open('/usr/bin/x', 'w')", "open('/usr/bin/env', 'r+')", "open('/usr/lib/x', 'w')",
                                              "os.chmod('/usr/bin/env', 0o777)", "os.utime('/usr/bin/env')")),
                             {"EROFS", "EACCES", "EPERM"})

    def test_no_way_back_to_privilege(self):
        column = probe.ARCHITECTURES[os.uname().machine][1]
        for calls, expected in ((probe.REFUSED, "EPERM"), (probe.ABSENT, "ENOSYS"), ({"a later call": (500, 500)}, "ENOSYS")):
            numbers = [found[column] for found in calls.values() if found[column] is not None]
            self.assertEqual(self.attempt(*(f"call('syscall', {number}, 0, 0, 0, 0, 0)" for number in numbers)),
                             [expected] * len(numbers))
        self.assertEqual(set(self.attempt(
            *(f"call('unshare', {flag})" for flag in probe.NAMESPACES.values()),
            *(f"call('syscall', {probe.JUDGED['clone'][column]}, {flag | 17}, 0, 0, 0, 0)" for flag in probe.NAMESPACES.values()),
            "call('mount', b'none', b'/tmp', b'tmpfs', 0, None)", "call('umount2', b'/work', 2)",
            "call('chroot', b'/work')", "call('ptrace', 0, 0, 0, 0)")), {"EPERM"})
        status = dict(line.split(":\t") for line in self.output("cat /proc/self/status", "bash").splitlines() if ":\t" in line)
        self.assertEqual({int(status[name], 16) for name in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")}, {0})
        self.assertEqual((status["NoNewPrivs"], status["Seccomp"]), ("1", "2"))

    def test_setuid_programs_give_nothing(self):
        self.assertEqual(self.output("import os\nprint([p for p in ('/', '/usr/bin', '/usr/lib', '/work', '/tmp', '/dev/shm')"
                                     " if not os.statvfs(p).f_flag & os.ST_NOSUID])"), "[]")
        self.assertEqual(set(self.attempt("os.setuid(0)", "os.setgid(0)", "os.setgroups([0])")) - {"EINVAL", "EPERM"}, set())

    def test_no_devices(self):
        self.assertEqual(self.output("ls /dev; ls /dev/pts 2>/dev/null; true", "bash").split(),
                         ["fd", "full", "null", "random", "shm", "stderr", "stdin", "stdout", "urandom", "zero"])
        self.assertEqual(self.attempt("os.mknod('/tmp/mem', 0o20666, os.makedev(1, 1))"), ["EPERM"])

    def test_no_kernel_settings(self):
        self.assertEqual(self.output("ls -d /proc/sys /proc/sysrq-trigger /proc/kcore /proc/keys /proc/kallsyms /sys "
                                     "2>/dev/null; true", "bash"), "")
        self.assertEqual(self.attempt("open('/proc/sys/kernel/core_pattern', 'w')", "open('/proc/self/oom_score_adj', 'w')"),
                         ["ENOENT", "EROFS"])

    def test_no_crash_handler_of_the_host(self):
        self.assertEqual(self.output("import resource as r\nprint(r.getrlimit(r.RLIMIT_CORE))"), "(1, 1)")
        self.assertEqual(self.attempt("r.setrlimit(r.RLIMIT_CORE, (0, 0))", "r.prlimit(0, r.RLIMIT_CORE, (0, 0))",
                                      "r.prlimit(0, r.RLIMIT_NOFILE)[0]", setup="import resource as r"),
                         ["ValueError", "EPERM", str(probe.MAX_OPEN_FILES)])

    # No way to take the host down, or to stay.

    def test_time_out(self):
        started = time.monotonic()
        result = self.run_probe("print('begun', flush=True)\nwhile True: pass", seconds=1)
        self.assertEqual((result["status"], result["exit"], result["stdout"]), ("timeout", None, "begun\n"))
        self.assertLess(time.monotonic() - started, 5)

    def test_fork_bomb(self):
        result = self.run_probe("import os, time\nn = 0\ntry:\n    while True:\n        if not os.fork(): time.sleep(60)\n"
                                "        n += 1\nexcept OSError as error: print(n, error.errno == 11)")
        count, failed = result["stdout"].split()
        self.assertEqual((result["status"], failed), ("exited", "True"))
        self.assertLess(int(count), probe.MAX_PROCESSES)
        self.assertEqual(self.run_probe("f() { f | f & }; f; sleep 60", "bash", seconds=2)["status"], "timeout")

    def test_memory_bombs(self):
        self.assertIn("MemoryError", self.run_probe("x = []\nwhile True: x.append(bytearray(10 ** 7))")["stderr"])
        bombs = {
            "many processes, hidden from each other": "import ctypes, os, time\nfor _ in range(3): os.fork()\n"
                "ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\nx = [bytearray(10 ** 7) for _ in range(50)]\ntime.sleep(60)",
            "shared memory no process is seen to hold": "import mmap, time\nkept = []\nfor _ in range(4):\n"
                "    m = mmap.mmap(-1, 2 ** 30)\n    kept.append(m)\n    for i in range(0, 2 ** 30, 2 ** 20):\n"
                "        m[i:i + 2 ** 20] = b'x' * 2 ** 20\n        m.madvise(mmap.MADV_DONTNEED, i, 2 ** 20)\ntime.sleep(60)"}
        for name, bomb in bombs.items():
            with self.subTest(name):
                self.assertEqual(self.run_probe(bomb)["status"], "memory")

    def test_disk_fill(self):
        shown = self.output("import os\nn = 0\ntry:\n    while True:\n        with open(f'/{(\"tmp\", \"work\", \"dev/shm\")[n % 3]}/f{n}', 'wb') as f:"
                            " f.write(b'x' * 2 ** 26)\n        n += 1\nexcept OSError as error: print(n, error.errno == 28)")
        self.assertEqual(shown.split()[1], "True")
        self.assertLessEqual(int(shown.split()[0]) * 2 ** 26, probe.SCRATCH_BYTES + 2 ** 20)

    def test_open_file_bomb(self):
        self.assertEqual(self.run_probe("import os, time\nfor _ in range(4): os.fork()\nx = []\ntry:\n"
                                        "    while True: x.append(os.pipe())\nexcept OSError: time.sleep(60)")["status"], "files")

    def test_output_flood(self):
        result = self.run_probe("yes", "bash")
        self.assertEqual((result["status"], result["truncated"]), ("output", True))
        self.assertLess(len(result["stdout"]), 2 * probe.KEEP_BYTES + 100)
        result = self.run_probe("print('first'); print('x' * 10 ** 6); print('last')")
        self.assertTrue(result["stdout"].startswith("first") and result["stdout"].endswith("last\n"))
        self.assertIn("bytes left out", result["stdout"])

    @staticmethod
    def alive(mark):
        found = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                with contextlib.suppress(OSError):
                    if mark in (entry / "cmdline").read_bytes().decode(errors="replace"):
                        found.append(int(entry.name))
        return [number for number in found if number != os.getpid()]

    def test_no_survivors(self):
        mark = f"9{secrets.randbelow(10 ** 9):09}"
        result = self.run_probe(f"(setsid nohup sleep {mark} >/dev/null 2>&1 &); (setsid sleep {mark} &); echo gone", "bash")
        self.assertEqual((result["status"], result["stdout"]), ("exited", "gone\n"))
        self.assertEqual(self.alive(mark), [])

    def test_ends_with_the_reviewer(self):
        mark = f"9{secrets.randbelow(10 ** 9):09}"
        code = ("import sys\nfrom cursor_pr import probe\n"
                f"probe.Sandbox({str(self.repo)!r}, {str(self.repo)!r}, {self.head!r}, {self.base!r}, {str(self.root)!r})"
                f".run('bash', 'setsid sleep {mark} & sleep {mark}')")
        reviewer = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SOURCE.parents[1])})
        try:
            deadline = time.monotonic() + 20
            while len(self.alive("sleep\0" + mark)) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(self.alive("sleep\0" + mark)), 2)
        finally:
            reviewer.kill()
            reviewer.wait()
        deadline = time.monotonic() + 5
        while self.alive("sleep\0" + mark) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.alive("sleep\0" + mark), [])

    # Nothing runs with a layer missing.

    def test_a_missing_layer_is_a_refusal(self):
        only = "unshare = os.unshare\nos.unshare = lambda flags: unshare(flags & ~probe.NAMESPACES[{!r}])"
        missing = {**{name: only.format(name) for name in probe.NAMESPACES},
                   "filter": "probe.PR_SET_SECCOMP, probe.program = 38, lambda machine: []\n"
                             "probe.restrict = lambda: probe.call('', probe.libc().prctl, 38, 1, 0, 0, 0)",
                   "no_new_privs": "probe.PR_SET_NO_NEW_PRIVS = 3",
                   "one rule of the filter": "del probe.REFUSED['unshare']",
                   "socket rule of the filter": "probe.JUDGED['socket'] = (999, 999)",
                   "capabilities": "probe.drop = lambda keep=(): None",
                   "read-only mounts": "probe.seal = lambda *arguments: None",
                   "read-only root": "probe.seal_root = lambda: None",
                   "private descriptors": "os.closerange, real = lambda *a: None, probe.call\n"
                                          "probe.call = lambda what, *a: 'closing' in what or real(what, *a)",
                   "limits": "probe.resource.setrlimit = lambda *a: (_ for _ in ()).throw(OSError(1, 'no'))",
                   "giving up root": "os.setresuid = lambda *a: None" if os.geteuid() == 0 else "os.unshare = lambda flags: None",
                   "everything": "raise SystemExit"}
        for name, change in missing.items():
            with self.subTest(name), self.open() as sandbox:
                sandbox.launcher = [sys.executable, "-I", "-S", "-c", "import importlib.util, os, sys\n"
                    f"spec = importlib.util.spec_from_file_location('probe', {str(SOURCE)!r})\n"
                    f"probe = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(probe)\n{change}\n"
                    "probe.launch(sys.argv[1:])"]
                usable = sandbox.available()
                self.assertFalse(usable, name)
                self.assertTrue(usable.reason)
                for checked in (usable, probe.Available(True, "")):  # A run looks for itself as well.
                    sandbox.checked = checked
                    result = sandbox.run("bash", "echo ran")
                    self.assertEqual((result["status"], result["exit"], result["stdout"]), ("refused", None, ""), result)
                    self.assertTrue(result["reason"])

    @unittest.skipUnless(os.geteuid() == 0, "mounting needs root")
    def test_mounts_inside_a_toolchain_are_covered(self):
        code = ("import sys\nfrom cursor_pr import probe\n"
                f"with probe.Sandbox({str(self.repo)!r}, {str(self.repo)!r}, {self.head!r}, {self.base!r}, {str(self.root)!r}) as s:\n"
                "    print(s.run('bash', 'ls -A /usr/share/doc; cat /usr/bin/env; echo end'))")
        shown = subprocess.run(["unshare", "-m", "sh", "-c", "mount -t tmpfs none /usr/share/doc && echo CANARY > "
                                "/usr/share/doc/CANARY && mount --bind /etc/hostname /usr/bin/env && exec \"$@\"", "sh",
                                sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SOURCE.parents[1])},
                               capture_output=True, text=True)
        self.assertIn("'stdout': 'end\\n'", shown.stdout, shown)


@unittest.skipUnless(sys.platform == "linux", "the sandbox is built from Linux namespaces")
class Refusals(Fixture):
    """These need no namespaces, so they run on every host."""

    def test_a_host_without_namespaces_refuses(self):
        # Inside this, no further user namespace can be made. A host that cannot make the first refuses too.
        code = ("import json\nfrom cursor_pr import probe\n"
                f"with probe.Sandbox({str(self.repo)!r}, {str(self.repo)!r}, {self.head!r}, {self.base!r}, {str(self.root)!r}) as s:\n"
                "    print(json.dumps([bool(s.available()), s.available().reason, s.run('bash', 'echo ran')]))")
        wrap = ["unshare", "-U", "--map-root-user", "sh", "-c", "echo 0 > /proc/sys/user/max_user_namespaces; exec \"$@\"", "sh"]
        if subprocess.run([*wrap, "true"], capture_output=True).returncode:
            wrap = []
        shown = subprocess.run([*wrap, sys.executable, "-c", code], capture_output=True, text=True,
                               env={**os.environ, "PYTHONPATH": str(SOURCE.parents[1]),
                                    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"})
        usable, reason, result = json.loads(shown.stdout)
        if not wrap and usable:
            self.skipTest("this host has namespaces and no way to take them away")
        self.assertFalse(usable)
        self.assertTrue(reason)
        self.assertEqual((result["status"], result["stdout"], result["reason"]), ("refused", "", reason))

    def test_other_platforms_refuse(self):
        with patch.object(probe.platform, "machine", return_value="riscv64"), self.open() as sandbox:
            self.assertFalse(sandbox.available())
            self.assertEqual(sandbox.run("bash", "true")["status"], "refused")

    def test_a_toolchain_that_holds_the_reviewers_state_is_refused(self):
        with self.open(private=["/usr/share/assay-state"]) as sandbox:
            self.assertIn("/usr/share", sandbox.available().reason)

    def test_runtimes_are_taken_from_system_places_only(self):
        with tempfile.TemporaryDirectory() as folder:
            tool = Path(folder, "bin", "deno")
            tool.parent.mkdir()
            tool.write_text("#!/bin/sh\n")
            tool.chmod(0o755)
            with patch.dict(os.environ, {"PATH": f"{tool.parent}:{os.environ['PATH']}"}), self.open() as sandbox:
                self.assertNotIn(folder, " ".join([*sandbox.tools.values(), *sandbox.mounts()[0]]))
        with self.open(private=["/opt/one/state"]) as sandbox, patch.object(sandbox, "reachable", return_value=True):
            for path, expected in (("/opt/one/bin/node", None), ("/opt/two/bin/node", "/opt/two"), ("/opt/bin/node", None),
                                   ("/usr/bin/node", ""), ("/usr/local/bin/node", ""), ("/usr/local/go/bin/go", "/usr/local/go"),
                                   ("/root/n/bin/node", None), ("/home/x/n/bin/node", None), ("/usr/local/etc/node", None)):
                with self.subTest(path), patch.object(sandbox, "prefixes", set()):
                    self.assertEqual(sandbox.runtime(path), expected)


class Filter(unittest.TestCase):
    """The filter's instructions, run here, so that both architectures are checked on either."""

    @staticmethod
    def verdict(machine, number, *arguments, arch=None):
        data = struct.pack("<iIQ6Q", number, arch or probe.ARCHITECTURES[machine][0], 0,
                           *(value & (1 << 64) - 1 for value in (*arguments, *[0] * (6 - len(arguments)))))
        steps, at, loaded = probe.program(machine), 0, 0
        while True:
            code, yes, no, value = steps[at]
            at += 1
            if code == 0x06:
                return {0x7FFF0000: "allow", 0x80000000: "kill"}.get(value) or errno.errorcode[value & 0xFFFF]
            if code == 0x20:
                loaded, = struct.unpack_from("<I", data, value)
            elif code == 0x54:
                loaded &= value
            else:
                at += yes if {0x15: loaded == value, 0x25: loaded > value, 0x35: loaded >= value,
                              0x45: loaded & value}[code] else no

    def test_every_rule_on_both_architectures(self):
        for column, machine in enumerate(("x86_64", "aarch64")):
            with self.subTest(machine):
                self.assertLess(len(probe.program(machine)), 4096)
                for calls, expected in ((probe.REFUSED, "EPERM"), (probe.ABSENT, "ENOSYS")):
                    for name, numbers in calls.items():
                        if numbers[column] is not None:
                            self.assertEqual(self.verdict(machine, numbers[column]), expected, name)
                self.assertEqual(self.verdict(machine, 0, arch=0x40000003), "kill")
                self.assertEqual(self.verdict(machine, probe.LAST_CALL + 1), "ENOSYS")
                number = {name: numbers[column] for name, numbers in probe.JUDGED.items()}
                for name, arguments, expected in (
                        ("clone", (0x01200011,), "allow"), ("clone", (0x003D0F00,), "allow"),
                        ("clone", (0x003D0F00 & ~0x400,), "EPERM"),
                        *(("clone", (flag | 17,), "EPERM") for flag in probe.NAMESPACES.values()),
                        ("clone", (1 << 32 | 0x10000000,), "EPERM"),
                        ("socket", (1, 1, 0), "allow"), ("socket", (2, 0x80801, 6), "allow"), ("socket", (10, 2, 17), "allow"),
                        ("socket", (2, 3, 0), "EPERM"), ("socket", (2, 1, 132), "EPERM"),
                        ("socket", (40, 1, 0), "EAFNOSUPPORT"), ("socket", (1 << 32 | 40, 1, 0), "EAFNOSUPPORT"),
                        ("socketpair", (1, 1, 0), "allow"), ("socketpair", (30, 1, 0), "EAFNOSUPPORT"),
                        ("ioctl", (0, 0x5412), "EPERM"), ("ioctl", (0, 1 << 32 | 0x5412), "EPERM"), ("ioctl", (0, 0x5401), "allow"),
                        ("personality", (0xFFFFFFFF,), "allow"), ("personality", (0x0400000,), "EPERM"),
                        ("setrlimit", (4, 1), "EPERM"), ("setrlimit", (7, 1), "allow"), ("prlimit64", (0, 4, 0), "allow"),
                        ("prlimit64", (0, 4, 8), "EPERM"), ("prlimit64", (0, 4, 1 << 32), "EPERM"), ("prlimit64", (0, 7, 8), "allow")):
                    self.assertEqual(self.verdict(machine, number[name], *arguments), expected, (name, arguments))
        self.assertEqual(self.verdict("x86_64", 0x40000000 | 165), "kill")


class Server(Fixture):
    def serve(self, *requests, options=()):
        lines = [json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
                 for number, (method, params) in enumerate(requests)]
        done = subprocess.run([sys.executable, "-I", str(SERVER), "--repo", str(self.repo), "--base", self.base, "--head",
                               self.head, *options], input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return [json.loads(line)["result"] for line in done.stdout.splitlines()]

    @staticmethod
    def request(**arguments):
        return "tools/call", {"name": "run_probe", "arguments": arguments}

    def test_off_by_default(self):
        listed, called = self.serve(("tools/list", {}), self.request(language="bash", code="echo ran"))
        self.assertEqual([tool["name"] for tool in listed["tools"]], list(f1_navigator.TOOLS))
        self.assertTrue(called["isError"])

    def test_tool(self):
        listed, ran, refused, read = self.serve(
            ("tools/list", {}), self.request(language="bash", code="cat value.py; echo problem >&2; exit 4", seconds=5),
            self.request(language="bash", code="true", seconds=61),
            ("tools/call", {"name": "read", "arguments": {"path": "value.py"}}), options=["--probe"])
        self.assertEqual([tool["name"] for tool in listed["tools"]], [*f1_navigator.TOOLS, "run_probe"])
        self.assertTrue(refused["isError"])
        self.assertFalse(read["isError"])
        value = json.loads(ran["content"][0]["text"])
        self.assertIn("untrusted", value["note"])
        if value["status"] == "refused":
            self.skipTest(f"probes cannot run on this host: {value['reason']}")
        self.assertEqual((value["status"], value["exit"], value["stdout"], value["stderr"], value["runs_left"]),
                         ("exited", 4, "VALUE = 'head'\n", "problem\n", probe.MAX_RUNS - 1))

    def test_allowance_and_answer_size(self):
        with contextlib.closing(f1_navigator.Navigator(self.repo, self.base, self.head, str(self.root))) as navigator, \
                contextlib.closing(probe.Tool(navigator, str(self.root), runs=4, total=30)) as tool:
            said = {"status": "exited", "exit": 0, "stdout": "", "stderr": "", "truncated": False, "seconds": 10}
            asked = {"language": "bash", "code": "true", "seconds": 25}
            with patch.object(tool.sandbox, "run", side_effect=lambda *a, **k: dict(said, **extra)) as run:
                for text in ("a" * 65536, "\ufffd" * 65536, "\0\"\\" * 20000, "\U0001f600" * 9000):
                    extra = {"stdout": text, "stderr": text, "seconds": 0}
                    tool.runs = 4
                    answer = tool.call(asked)
                    self.assertLessEqual(len(json.dumps(answer)), probe.ANSWER_BYTES)
                    self.assertGreater(len(json.dumps(answer)), probe.ANSWER_BYTES // 2)
                    self.assertTrue(answer["truncated"] and answer["stdout"][:1] == text[:1] == answer["stderr"][:1])
                extra, tool.runs = {}, 4
                self.assertEqual(tool.call(asked)["seconds_left"], 20)
                extra = {"seconds": None}  # It never said how long it took, so all it could have is charged.
                self.assertEqual(tool.call(asked)["seconds_left"], 0)
                self.assertEqual(run.call_args.kwargs["seconds"], 20)
                with self.assertRaisesRegex(ValueError, "No probe runs are left"):
                    tool.call(asked)
                tool.left, tool.runs = 30, 0
                with self.assertRaisesRegex(ValueError, "No probe runs are left"):
                    tool.call(asked)


if __name__ == "__main__":
    unittest.main()
