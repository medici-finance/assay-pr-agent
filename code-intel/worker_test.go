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
