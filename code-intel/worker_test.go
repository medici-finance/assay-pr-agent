package main

import (
	"context"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// The test binary doubles as a stub indexer when started through a link named stub-<mode>.
func TestMain(m *testing.M) {
	if name := filepath.Base(os.Args[0]); strings.HasPrefix(name, "stub-") {
		os.Exit(stubIndexer(strings.TrimPrefix(name, "stub-"), os.Args[1:]))
	}
	// Started by TestTheApiRefreshesAMarkItDoesNotOwn, which alone passes this exact first argument;
	// nothing in the environment can turn a normal run into the helper.
	if len(os.Args) == 3 && os.Args[1] == markHelperArg {
		os.Exit(markAsAnotherUser(os.Args[2]))
	}
	os.Exit(m.Run())
}

func stubIndexer(mode string, args []string) int {
	flag := func(name string) string {
		for i, a := range args {
			if a == name && i+1 < len(args) {
				return args[i+1]
			}
		}
		return ""
	}
	out := flag("--output")
	root := flag("--cwd")
	if root == "" {
		root = flag("--module-root")
	}
	switch mode {
	case "fail":
		return 3
	case "sleep":
		// A grandchild in the same group must die with it.
		exec.Command("/bin/sleep", "60").Start()
		time.Sleep(60 * time.Second)
		return 0
	case "garbage":
		os.WriteFile(out, []byte{0xff, 0xff}, 0o640)
		return 0
	}
	u := url.URL{Scheme: "file", Path: root}
	return map[bool]int{true: 0, false: 1}[os.WriteFile(out, encodeIndex(u.String(),
		fixtureDoc{"a.py", []fixtureOcc{{rng: []int32{0, 4, 5}, symbol: "s", roles: RoleDefinition}}}), 0o640) == nil]
}

func stubTool(t *testing.T, mode string) string {
	t.Helper()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(t.TempDir(), "stub-"+mode)
	if err := os.Symlink(self, link); err != nil {
		t.Fatal(err)
	}
	return link
}

func testWorker(t *testing.T, repo string, tools Tools, timeout time.Duration) (*Worker, *Store) {
	ts, _ := NewToolset([]Tool{{"python", "scip-python", "0.6.8"}, {"go", "scip-go", "0.2.9"}})
	store := &Store{root: t.TempDir(), toolset: ts}
	return &Worker{store: store, repos: Repos{repoName: {Name: repoName, Checkout: repo}}, tools: tools,
		limits:   Limits{Timeout: timeout, MemoryMB: 256, MaxOutput: 1 << 20, MaxJavaFiles: 10},
		snapshot: DefaultSnapshotLimits, scratch: t.TempDir(), total: time.Minute, logf: t.Logf,
		free: func() (float64, error) { return 1, nil }}, store
}

func TestWorkerIndexesAHead(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, 10*time.Second)
	st := w.Index(context.Background(), Request{Repo: repoName, SHA: sha})
	if st.State != StateReady || len(st.Indexers) != 1 || st.Indexers[0].File != "python.scip" ||
		st.Indexers[0].Documents != 1 || st.Indexers[0].Prefix != "" || st.Snapshot.Files != 1 {
		t.Fatalf("%+v", st)
	}
	if _, err := os.Stat(filepath.Join(store.HeadDir(repoName, sha), "python.scip")); err != nil {
		t.Fatal(err)
	}
	entries, _ := os.ReadDir(w.scratch)
	if len(entries) != 0 {
		t.Fatalf("scratch not cleaned: %v", entries)
	}
}

func TestWorkerRecordsFailures(t *testing.T) {
	repo, sha := gitRepo(t)
	for mode, want := range map[string]string{"fail": "failed", "garbage": "failed", "sleep": "timeout"} {
		timeout := 20 * time.Second
		if mode == "sleep" {
			timeout = time.Second
		}
		w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, mode)}, timeout)
		start := time.Now()
		st := w.Index(context.Background(), Request{Repo: repoName, SHA: sha})
		if st.State != StateFailed || st.Indexers[0].State != want || st.Indexers[0].File != "" {
			t.Errorf("%s: %+v", mode, st)
		}
		if mode == "sleep" && time.Since(start) > 10*time.Second {
			t.Errorf("%s: the deadline did not stop the indexer", mode)
		}
		if matches, _ := filepath.Glob(filepath.Join(store.HeadDir(repoName, sha), "*.scip*")); len(matches) != 0 {
			t.Errorf("%s: left %v", mode, matches)
		}
	}
}

func TestWorkerRefusesUnknownRepositoriesAndRefs(t *testing.T) {
	repo, _ := gitRepo(t)
	w, _ := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, time.Second)
	if st := w.Index(context.Background(), Request{Repo: "other", SHA: sha1}); st.State != StateFailed {
		t.Fatalf("%+v", st)
	}
	if st := w.Index(context.Background(), Request{Repo: repoName, SHA: "HEAD"}); st.State != StateFailed {
		t.Fatalf("%+v", st)
	}
}

func TestWorkerLoopDrainsTheQueue(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, 10*time.Second)
	if err := store.Enqueue(repoName, sha, 4, 1, time.Now()); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	deadline := time.Now().Add(10 * time.Second)
	for {
		st, _ := store.Status(repoName, sha)
		if st.State == StateReady {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("not indexed: %+v", st)
		}
		time.Sleep(20 * time.Millisecond)
	}
	cancel()
	<-done
	if _, _, ok := store.Next(); ok {
		t.Fatal("request left in the queue")
	}
}

func TestDocumentPrefix(t *testing.T) {
	src := t.TempDir()
	os.MkdirAll(filepath.Join(src, "svc"), 0o750)
	for root, want := range map[string]string{
		"file://" + src:          "",
		"file://" + src + "/":    "",
		"file://" + src + "/svc": "svc",
	} {
		if got, err := documentPrefix(root, src); err != nil || got != want {
			t.Errorf("%s: %q %v", root, got, err)
		}
	}
	for _, root := range []string{"file:///elsewhere", "https://x/y", "file://" + src + "/.."} {
		if _, err := documentPrefix(root, src); err == nil {
			t.Errorf("%s accepted", root)
		}
	}
}

func TestWorkerDoesNotRetryAHeadThatKilledIt(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, 10*time.Second)
	leftover := filepath.Join(w.scratch, "job-123")
	os.MkdirAll(filepath.Join(leftover, "src"), 0o750)
	// The previous worker died mid-run: status running, request still queued.
	store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateRunning})
	store.Enqueue(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	deadline := time.Now().Add(10 * time.Second)
	for {
		if _, _, ok := store.Next(); !ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("request not consumed")
		}
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	<-done
	if st, _ := store.Status(repoName, sha); st.State != StateFailed || !strings.Contains(st.Error, "stopped") {
		t.Fatalf("%+v", st)
	}
	if _, err := os.Stat(leftover); err == nil {
		t.Fatal("leftover job directory kept")
	}
}

func TestShutdownLeavesTheRequestToRunAgain(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "sleep")}, time.Minute)
	store.Enqueue(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if st, _ := store.Status(repoName, sha); st.State == StateRunning {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("never ran")
		}
	}
	cancel()
	<-done
	st, _ := store.Status(repoName, sha)
	if st.State != StateQueued {
		t.Fatalf("after shutdown: %+v", st)
	}
	if st.Attempts != 0 {
		t.Fatalf("an interrupted run was counted as an attempt: %+v", st)
	}
	if _, _, ok := store.Next(); !ok {
		t.Fatal("request not left queued")
	}
}

func TestLeftoverEntryDoesNotRebuildAReadyHead(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "fail")}, 10*time.Second)
	store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Indexers: []IndexerRun{{Language: "python", State: "ok", File: "python.scip"}}})
	store.Enqueue(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if _, _, ok := store.Next(); !ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("entry not consumed")
		}
	}
	cancel()
	<-done
	if st, _ := store.Status(repoName, sha); st.State != StateReady {
		t.Fatalf("a ready head was rebuilt: %+v", st)
	}
}

func TestRelativeScratchIsResolved(t *testing.T) {
	repo, sha := gitRepo(t)
	dir := t.TempDir()
	t.Chdir(dir)
	os.Mkdir("scratch", 0o750)
	t.Setenv("CODE_INTEL_SCRATCH", "scratch")
	w, err := newWorker(testStore(t), Repos{repoName: {Name: repoName, Checkout: repo}})
	if err != nil {
		t.Fatal(err)
	}
	if !filepath.IsAbs(w.scratch) {
		t.Fatalf("scratch %q", w.scratch)
	}
	w.tools = Tools{ScipPython: stubTool(t, "ok")}
	w.logf = t.Logf
	if st := w.Index(context.Background(), Request{Repo: repoName, SHA: sha}); st.State != StateReady {
		t.Fatalf("%+v", st)
	}
}

func TestComplete(t *testing.T) {
	if !complete(Status{State: StateReady, Indexers: []IndexerRun{{State: "ok"}}}) ||
		complete(Status{State: StateReady, Indexers: []IndexerRun{{State: "ok"}, {State: "timeout"}}}) ||
		complete(Status{State: StateFailed}) {
		t.Fatal("complete")
	}
}

func TestExitedWithCode(t *testing.T) {
	err1 := exec.Command("/bin/sh", "-c", "exit 2").Run()
	err2 := exec.Command("/bin/sh", "-c", "kill -9 $$").Run()
	if !exitedWithCode(err1) || exitedWithCode(err2) || exitedWithCode(nil) {
		t.Fatalf("%v %v", err1, err2)
	}
}

// goRepo commits two Go modules, a and b, where b requires a, plus a Python file.
func goRepo(t *testing.T) (string, string) {
	t.Helper()
	dir, _ := gitRepo(t)
	write := func(rel, body string) {
		os.MkdirAll(filepath.Dir(filepath.Join(dir, rel)), 0o750)
		if err := os.WriteFile(filepath.Join(dir, rel), []byte(body), 0o640); err != nil {
			t.Fatal(err)
		}
	}
	write("a/go.mod", "module example.com/a // the library\n\ngo 1.22\n")
	write("a/a.go", "package a\n")
	write("b/go.mod", "module \"example.com/b\"\n\ngo 1.22\n\nrequire (\n\texample.com/a v0.0.0 // indirect\n\tgopkg.in/yaml.v3 v3.0.1\n)\n\nrequire example.com/c v1.0.0\n\nreplace (\n\texample.com/a => ../a\n)\n")
	write("b/b.go", "package b\n")
	for _, args := range [][]string{{"add", "-A"}, {"commit", "-q", "-m", "go"}} {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@e", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@e")
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	cmd := exec.Command("git", "rev-parse", "HEAD")
	cmd.Dir = dir
	out, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	return dir, strings.TrimSpace(string(out))
}

func TestEachGoModuleHasABudgetOfItsOwn(t *testing.T) {
	repo, sha := goRepo(t)
	stub := stubTool(t, "ok")
	w, _ := testWorker(t, repo, Tools{ScipPython: stub, ScipGo: stub}, 10*time.Second)
	// The stub's index embeds its directory, so its size is read from a first run. Then: room
	// for one index per budget, not two.
	var one int64
	for _, r := range w.Index(context.Background(), Request{Repo: repoName, SHA: sha}).Indexers {
		one = max(one, r.Bytes)
	}
	w.limits.MaxOutput = one + one/2
	st := w.Index(context.Background(), Request{Repo: repoName, SHA: sha})
	runs := map[string]IndexerRun{}
	for _, r := range st.Indexers {
		runs[r.Language] = r
	}
	for _, label := range []string{"python", "go:a", "go:b"} {
		if runs[label].State != "ok" || runs[label].Occurrences != 1 {
			t.Fatalf("%s: %+v", label, runs[label])
		}
	}
	// requires_any is recorded for every module, false included: a status without it is one
	// written before it existed.
	for _, label := range []string{"go:a", "go:b"} {
		if r := runs[label].RequiresAny; r == nil || *r {
			t.Fatalf("%s requires_any: %v", label, r)
		}
	}
	if runs["go:a"].Module != "example.com/a" || len(runs["go:a"].Requires) != 0 {
		t.Fatalf("go:a: %+v", runs["go:a"])
	}
	if b := runs["go:b"]; b.Module != "example.com/b" ||
		strings.Join(b.Requires, ",") != "example.com/a,gopkg.in/yaml.v3,example.com/c" {
		t.Fatalf("go:b: %+v", b)
	}
	// The head as a whole is still bounded on the index volume.
	w.limits.MaxHead = one + one/2
	st = w.Index(context.Background(), Request{Repo: repoName, SHA: sha})
	ok := 0
	for _, r := range st.Indexers {
		if r.State == "ok" {
			ok++
		}
	}
	if ok != 1 {
		t.Fatalf("%d units indexed past the head's limit: %+v", ok, st.Indexers)
	}
}
