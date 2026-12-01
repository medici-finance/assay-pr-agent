package main

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

type entry struct {
	name, body, link string
	kind             byte
}

func tarball(t *testing.T, entries ...entry) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	for _, e := range entries {
		h := &tar.Header{Name: e.name, Typeflag: e.kind, Mode: 0o644, Size: int64(len(e.body)), Linkname: e.link}
		if e.kind != tar.TypeReg {
			h.Size = 0
		}
		if err := tw.WriteHeader(h); err != nil {
			t.Fatal(err)
		}
		if e.kind == tar.TypeReg {
			tw.Write([]byte(e.body))
		}
	}
	tw.Close()
	return &buf
}

func TestExtractWritesOnlyFilesInside(t *testing.T) {
	dir := t.TempDir()
	outside := filepath.Join(filepath.Dir(dir), "outside-"+filepath.Base(dir))
	snap, err := Extract(tarball(t,
		entry{name: "pkg/", kind: tar.TypeDir},
		entry{name: "pkg/a.py", body: "x = 1\n", kind: tar.TypeReg},
		entry{name: "link", link: "/etc/passwd", kind: tar.TypeSymlink},
		entry{name: "hard", link: "pkg/a.py", kind: tar.TypeLink},
		entry{name: "../outside-" + filepath.Base(dir), body: "no", kind: tar.TypeReg},
		entry{name: "/abs", body: "no", kind: tar.TypeReg},
		entry{name: "fifo", kind: tar.TypeFifo},
		entry{name: "a.java\n-Xplugin:evil\nb.java", body: "x", kind: tar.TypeReg},
	), dir, DefaultSnapshotLimits)
	if err != nil {
		t.Fatal(err)
	}
	if snap.Files != 1 || snap.Skipped != 6 {
		t.Fatalf("%+v", snap)
	}
	if b, _ := os.ReadFile(filepath.Join(dir, "pkg/a.py")); string(b) != "x = 1\n" {
		t.Fatal("file not written")
	}
	for _, p := range []string{filepath.Join(dir, "link"), filepath.Join(dir, "hard"), outside, filepath.Join(dir, "abs")} {
		if _, err := os.Lstat(p); err == nil {
			t.Errorf("%s was written", p)
		}
	}
}

func TestExtractLimits(t *testing.T) {
	lim := SnapshotLimits{MaxFiles: 2, MaxBytes: 10, MaxFile: 6}
	// A file over the per-file limit is skipped, not fatal.
	snap, err := Extract(tarball(t, entry{name: "big", body: "0123456789", kind: tar.TypeReg},
		entry{name: "a", body: "1", kind: tar.TypeReg}), t.TempDir(), lim)
	if err != nil || snap.Files != 1 || snap.Skipped != 1 {
		t.Fatalf("%+v %v", snap, err)
	}
	_, err = Extract(tarball(t, entry{name: "a", body: "1", kind: tar.TypeReg}, entry{name: "b", body: "1", kind: tar.TypeReg},
		entry{name: "c", body: "1", kind: tar.TypeReg}), t.TempDir(), lim)
	if !errors.Is(err, errSnapshotLimit) {
		t.Fatalf("file count: %v", err)
	}
	_, err = Extract(tarball(t, entry{name: "a", body: "123456", kind: tar.TypeReg}, entry{name: "b", body: "123456", kind: tar.TypeReg}),
		t.TempDir(), lim)
	if !errors.Is(err, errSnapshotLimit) {
		t.Fatalf("bytes: %v", err)
	}
	// The same path twice is refused rather than overwritten.
	if _, err := Extract(tarball(t, entry{name: "a", body: "1", kind: tar.TypeReg}, entry{name: "./a", body: "2", kind: tar.TypeReg}),
		t.TempDir(), DefaultSnapshotLimits); err == nil {
		t.Fatal("duplicate entry accepted")
	}
}

// gitRepo makes a repository with one commit holding a file and a symbolic link.
func gitRepo(t *testing.T) (string, string) {
	t.Helper()
	if _, err := exec.LookPath("git"); err != nil {
		t.Skip("git not installed")
	}
	dir := t.TempDir()
	run := func(args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@e", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@e")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return string(bytes.TrimSpace(out))
	}
	run("init", "-q", ".")
	os.MkdirAll(filepath.Join(dir, "pkg"), 0o750)
	os.WriteFile(filepath.Join(dir, "pkg", "a.py"), []byte("def f():\n    return 1\n"), 0o640)
	os.Symlink("/etc/hosts", filepath.Join(dir, "hosts"))
	run("add", "-A")
	run("commit", "-q", "-m", "one")
	return dir, run("rev-parse", "HEAD")
}

func TestTakeSnapshot(t *testing.T) {
	repo, sha := gitRepo(t)
	dir := t.TempDir()
	snap, err := TakeSnapshot(context.Background(), repo, sha, dir, t.TempDir(), DefaultSnapshotLimits)
	if err != nil {
		t.Fatal(err)
	}
	if snap.Files != 1 || snap.Skipped != 1 {
		t.Fatalf("%+v", snap)
	}
	if _, err := os.Lstat(filepath.Join(dir, "hosts")); err == nil {
		t.Fatal("symbolic link extracted")
	}
	if _, err := TakeSnapshot(context.Background(), repo, "main", t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err == nil {
		t.Fatal("a ref name was accepted")
	}
	missing := "1111111111111111111111111111111111111111"
	if _, err := TakeSnapshot(context.Background(), repo, missing, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err == nil {
		t.Fatal("a missing commit was accepted")
	}
}

func TestSnapshotIgnoresExportIgnore(t *testing.T) {
	repo, _ := gitRepo(t)
	os.WriteFile(filepath.Join(repo, ".gitattributes"), []byte("pkg/a.py export-ignore\n* text eol=crlf\n"), 0o640)
	exec.Command("git", "-C", repo, "add", ".gitattributes").Run()
	cmd := exec.Command("git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qam", "hide")
	cmd.Dir = repo
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%v %s", err, out)
	}
	sha, _ := exec.Command("git", "-C", repo, "rev-parse", "HEAD").Output()
	dir := t.TempDir()
	snap, err := TakeSnapshot(context.Background(), repo, string(bytes.TrimSpace(sha)), dir, t.TempDir(), DefaultSnapshotLimits)
	if err != nil {
		t.Fatal(err)
	}
	// The commit's attributes neither hide the file nor rewrite its line endings.
	if b, err := os.ReadFile(filepath.Join(dir, "pkg", "a.py")); err != nil || string(b) != "def f():\n    return 1\n" {
		t.Fatalf("%q %v", b, err)
	}
	if snap.Files != 2 {
		t.Fatalf("%+v", snap)
	}
}

func TestSnapshotSkipsLargeFilesUnread(t *testing.T) {
	repo, sha := gitRepo(t)
	snap, err := TakeSnapshot(context.Background(), repo, sha, t.TempDir(), t.TempDir(), SnapshotLimits{MaxFiles: 10, MaxBytes: 1 << 20, MaxFile: 4})
	if err != nil || snap.Files != 0 || snap.Skipped != 2 {
		t.Fatalf("%+v %v", snap, err)
	}
}

func TestSnapshotKeepsUnusualNamesAndRefusesPartialClones(t *testing.T) {
	repo, _ := gitRepo(t)
	os.WriteFile(filepath.Join(repo, "caf\u00e9.py"), []byte("x = 1\n"), 0o640)
	os.WriteFile(filepath.Join(repo, `a"b.py`), []byte("y = 1\n"), 0o640)
	exec.Command("git", "-C", repo, "add", "-A").Run()
	cmd := exec.Command("git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "names")
	cmd.Dir = repo
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%v %s", err, out)
	}
	sha, _ := exec.Command("git", "-C", repo, "rev-parse", "HEAD").Output()
	head := string(bytes.TrimSpace(sha))
	dir := t.TempDir()
	if _, err := TakeSnapshot(context.Background(), repo, head, dir, t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"caf\u00e9.py", `a"b.py`} {
		if _, err := os.Stat(filepath.Join(dir, name)); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := TakeSnapshot(context.Background(), repo, head, t.TempDir(), t.TempDir(), SnapshotLimits{MaxFiles: 2, MaxBytes: 1 << 20, MaxFile: 1 << 20}); err == nil {
		t.Fatal("a tree over the file limit was listed whole")
	}
	exec.Command("git", "-C", repo, "config", "extensions.partialclone", "origin").Run()
	if _, err := TakeSnapshot(context.Background(), repo, head, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err == nil ||
		!strings.Contains(err.Error(), "partial clone") {
		t.Fatalf("got %v", err)
	}
}

func TestSnapshotRefusesOversizedTreesBeforeReading(t *testing.T) {
	repo, sha := gitRepo(t)
	dir := t.TempDir()
	_, err := TakeSnapshot(context.Background(), repo, sha, dir, t.TempDir(), SnapshotLimits{MaxFiles: 10, MaxBytes: 4, MaxFile: 1 << 20})
	if !errors.Is(err, errSnapshotLimit) {
		t.Fatalf("got %v", err)
	}
	if entries, _ := os.ReadDir(dir); len(entries) != 0 {
		t.Fatalf("wrote %v before refusing", entries)
	}
}

func TestSnapshotTakesOnlyThisRepositorysCommits(t *testing.T) {
	repo, sha := gitRepo(t)
	run := func(args ...string) string {
		out, err := exec.Command("git", append([]string{"-C", repo}, args...)...).Output()
		if err != nil {
			t.Fatal(err)
		}
		return string(bytes.TrimSpace(out))
	}
	tree := run("rev-parse", sha+"^{tree}")
	if _, err := TakeSnapshot(context.Background(), repo, tree, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err == nil {
		t.Error("a tree id was accepted")
	}
	// A commit on no ref (a pull request head fetched by id) is this repository's all the same.
	loose := run("-c", "user.name=t", "-c", "user.email=t@e", "commit-tree", tree, "-m", "loose")
	if _, err := TakeSnapshot(context.Background(), repo, loose, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Errorf("unreferenced commit: %v", err)
	}
	// A checkout borrowing objects from another repository is refused.
	other, _ := gitRepo(t)
	alternates := filepath.Join(repo, ".git", "objects", "info", "alternates")
	os.WriteFile(alternates, []byte(filepath.Join(other, ".git", "objects")+"\n"), 0o640)
	if _, err := TakeSnapshot(context.Background(), repo, sha, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err == nil ||
		!strings.Contains(err.Error(), "alternates") {
		t.Errorf("alternates: %v", err)
	}
	os.Remove(alternates)
	run("config", "remote.origin.promisor", "false")
	if _, err := TakeSnapshot(context.Background(), repo, sha, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Fatalf("promisor=false refused: %v", err)
	}
	run("config", "remote.origin.promisor", "true")
	if _, err := TakeSnapshot(context.Background(), repo, sha, t.TempDir(), t.TempDir(), DefaultSnapshotLimits); err == nil ||
		!strings.Contains(err.Error(), "partial clone") {
		t.Fatalf("promisor remote: %v", err)
	}
}
