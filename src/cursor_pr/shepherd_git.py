"""Create fast-forward commits from Git objects without checking out change-controlled files."""
import base64
import os
from pathlib import Path
import subprocess

from .shepherd_forge import Handoff
from .source import valid_sha


class Workspace:
    def __init__(self, repo, url, token, github, ca=None):
        self.repo = Path(repo)
        self.url = url
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.repo), "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                    "GIT_ALLOW_PROTOCOL": "https", "GIT_AUTHOR_NAME": "Assay PR Shepherd",
                    "GIT_COMMITTER_NAME": "Assay PR Shepherd", "GIT_AUTHOR_EMAIL": "shepherd@localhost",
                    "GIT_COMMITTER_EMAIL": "shepherd@localhost"}
        username = "x-access-token" if github else "oauth2"
        encoded = base64.b64encode((username + ":" + token).encode()).decode()
        self.auth = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                     "GIT_CONFIG_VALUE_0": "Authorization: Basic " + encoded}
        if ca:
            self.auth["GIT_SSL_CAINFO"] = str(ca)
        self.git("init", "--bare", "--template=", ".")

    def git(self, *args, data=None, auth=False, extra=None, raw=False):
        env = self.env | (self.auth if auth else {}) | (extra or {})
        result = subprocess.run(["git", "-c", "http.followRedirects=false", "-c", "gc.auto=0", *args],
                                cwd=self.repo, env=env, input=data, capture_output=True, timeout=120)
        if result.returncode:
            raise Handoff("Git could not perform the requested operation against the pinned revisions.")
        return result.stdout if raw else result.stdout.decode().strip()

    def merge_attributes(self, source, paths):
        """Return the paths whose merge attribute at source is set to anything."""
        listing = self.git("check-attr", "--source", source, "-z", "--stdin", "merge",
                           data=b"".join(path + b"\0" for path in paths), raw=True)
        fields = listing.split(b"\0")
        if fields[-1] != b"" or (len(fields) - 1) % 3:
            raise Handoff("Git could not read the merge attributes of the changed paths.")
        return [path for path, _, value in zip(fields[0:-1:3], fields[1:-1:3], fields[2:-1:3])
                if value != b"unspecified"]

    def changed_names(self, common, side):
        """The names of each entry changed from common to side; a rename lists both."""
        fields = self.git("diff-tree", "-r", "-z", "--name-status", "-M", common, side, raw=True).split(b"\0")
        if fields[-1] != b"":
            raise Handoff("Git could not list the changed paths.")
        entries, index = [], 0
        while index < len(fields) - 1:
            count = 2 if fields[index][:1] in (b"R", b"C") else 1
            names = fields[index + 1:index + 1 + count]
            if len(names) != count or not all(names):
                raise Handoff("Git could not list the changed paths.")
            entries.append(tuple(names))
            index += 1 + count
        return entries

    def fetch(self, snapshot):
        for branch in (snapshot.branch, snapshot.target):
            self.git("check-ref-format", "refs/heads/" + branch)
        self.git("fetch", "--no-tags", "--no-recurse-submodules", "--depth=256", self.url,
                 f"refs/heads/{snapshot.branch}:refs/work/source",
                 f"refs/heads/{snapshot.target}:refs/work/target", auth=True)
        if (self.git("rev-parse", "refs/work/source"), self.git("rev-parse", "refs/work/target")) != (
                snapshot.head, snapshot.base):
            raise Handoff("The change moved during fetch.")
        self.git("update-ref", "--no-deref", "HEAD", snapshot.head)
        return self.git("merge-base", snapshot.head, snapshot.base)

    def merge_base_tip(self, snapshot):
        # No checkout, hook, custom merge driver or conflict-resolution script runs here.
        # A merge attribute (union, binary, -merge, a named driver) changes how merge-tree
        # resolves a path, and union in particular reports a clean merge of conflicting
        # lines. Only a path both sides changed is content-merged, so leave a merge that touches
        # such a path, under either name of a rename, to a maintainer.
        changed = set()
        for common in self.git("merge-base", "--all", snapshot.head, snapshot.base).split():
            sides = [self.changed_names(common, side) for side in (snapshot.head, snapshot.base)]
            for mine, theirs in (sides, sides[::-1]):
                touched = set().union(*theirs)
                changed.update(name for names in mine if touched.intersection(names) for name in names)
        for source in (snapshot.head, snapshot.base):
            if changed and self.merge_attributes(source, sorted(changed)):
                raise Handoff("A merge attribute governs a changed path. A maintainer must merge the target.")
        tree = self.git("merge-tree", "--write-tree", snapshot.head, snapshot.base)
        if not valid_sha(tree):
            raise Handoff("A maintainer must resolve the base conflict.")
        return self.git("commit-tree", tree, "-p", snapshot.head, "-p", snapshot.base,
                        "-m", "Merge target branch for shepherded change")

    def changed_paths(self, head, commit):
        """Every path the commit changes relative to head, including renames' old and new names."""
        listing = self.git("diff-tree", "-r", "-z", "--no-renames", "--name-only", head, commit, raw=True)
        return [path.decode("utf-8", "surrogateescape") for path in listing.split(b"\0") if path]

    def repair_commit(self, head, patch):
        self.git("read-tree", head)
        self.git("apply", "--cached", "--whitespace=nowarn", "-", data=patch)
        tree = self.git("write-tree")
        return self.git("commit-tree", tree, "-p", head, "-m", "Address current-head CI or review feedback")

    def push(self, snapshot, commit):
        self.git("merge-base", "--is-ancestor", snapshot.head, commit)
        # Compare the remote tip advertised on *this* connection, including deletion/rewind;
        # the server's normal fast-forward ref transaction protects the rest of the race.
        hooks = self.repo / "hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "pre-push"
        hook.write_text('#!/bin/sh\nread -r local_ref local_oid remote_ref remote_oid || exit 1\n'
                        'test "$local_oid" = "$EXPECTED_NEW" && test "$remote_ref" = "$EXPECTED_REF" '
                        '&& test "$remote_oid" = "$EXPECTED_OLD"\n')
        hook.chmod(0o700)
        ref = "refs/heads/" + snapshot.branch
        self.git("-c", "core.hooksPath=" + str(hooks), "push", "--porcelain", self.url,
                 commit + ":" + ref, auth=True, extra={"EXPECTED_OLD": snapshot.head,
                 "EXPECTED_NEW": commit, "EXPECTED_REF": ref})
