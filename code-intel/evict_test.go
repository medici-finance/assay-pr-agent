package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

const (
	sha2 = "1111111111111111111111111111111111111111"
	sha3 = "2222222222222222222222222222222222222222"
	sha4 = "3333333333333333333333333333333333333333"
)

var testPolicy = EvictPolicy{MaxAge: 14 * 24 * time.Hour, MaxBytes: 1 << 30, Recent: time.Hour}

// head writes a head of the given state and size, last used at used.
func head(t *testing.T, store *Store, sha, state string, size int, used time.Time) string {
	t.Helper()
	dir := store.HeadDir(repoName, sha)
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "python.scip"), make([]byte, size), 0o640); err != nil {
		t.Fatal(err)
	}
	if err := store.WriteStatus(Status{Repo: repoName, SHA: sha, State: state, Updated: used}); err != nil {
		t.Fatal(err)
	}
	os.Chtimes(filepath.Join(dir, "status.json"), used, used)
	os.WriteFile(filepath.Join(dir, usedMarker), nil, 0o640)
	os.Chtimes(filepath.Join(dir, usedMarker), used, used)
	return dir
}

func exists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

func noTips(context.Context, string) (map[string]bool, error) { return map[string]bool{}, nil }

func evictRepos() Repos { return Repos{repoName: {Name: repoName, Checkout: "/repos/r"}} }

func TestOldHeadsAreEvictedAndRecentOnesKept(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	recent := head(t, store, sha2, StateReady, 10, now.Add(-2*24*time.Hour))
	evicted, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if err != nil {
		t.Fatal(err)
	}
	if exists(old) || !exists(recent) || len(evicted) != 1 {
		t.Fatalf("old kept=%v recent kept=%v evicted=%v", exists(old), exists(recent), evicted)
	}
	// Nothing half-deleted is left in the index tree or the trash.
	if leftovers := trashLeft(store); len(leftovers) != 0 {
		t.Fatalf("leftovers %v", leftovers)
	}
}

func TestSizeBudgetEvictsLeastRecentlyUsedFirst(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	a := head(t, store, sha1, StateReady, 400, now.Add(-5*24*time.Hour))
	b := head(t, store, sha2, StateReady, 400, now.Add(-4*24*time.Hour))
	c := head(t, store, sha3, StateReady, 400, now.Add(-3*24*time.Hour))
	policy := testPolicy
	sb, _ := treeSize(context.Background(), b)
	sc, _ := treeSize(context.Background(), c)
	policy.MaxBytes = sb + sc // room for two of the three
	if _, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); err != nil {
		t.Fatal(err)
	}
	if exists(a) || !exists(b) || !exists(c) {
		t.Fatalf("a=%v b=%v c=%v", exists(a), exists(b), exists(c))
	}
}

func TestProtectedHeadsSurviveAgeAndSizePressure(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	long := now.Add(-60 * 24 * time.Hour)
	running := head(t, store, sha1, StateRunning, 100, long)
	tip := head(t, store, sha2, StateReady, 100, long)
	queued := head(t, store, sha3, StateReady, 100, long) // kept by its queue entry alone
	if err := store.Enqueue(repoName, sha3, 10, 1, long); err != nil {
		t.Fatal(err)
	}
	// A query marked this head a moment ago, though its status is old.
	used := head(t, store, sha4, StateReady, 100, long)
	if err := store.MarkUsed(repoName, sha4, now.Add(-time.Minute)); err != nil {
		t.Fatal(err)
	}
	tips := func(context.Context, string) (map[string]bool, error) { return map[string]bool{sha2: true}, nil }
	policy := testPolicy
	policy.MaxBytes = 1
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), tips, now)
	if !errors.Is(err, errOverBudget) {
		t.Fatalf("a pass that kept more than the budget reported %v", err)
	}
	for name, dir := range map[string]string{"running": running, "ref tip": tip, "queued": queued, "used": used} {
		if !exists(dir) {
			t.Errorf("%s head was evicted", name)
		}
	}
	if len(evicted) != 0 {
		t.Fatalf("evicted %v", evicted)
	}
}

func TestEvictionFailsClosed(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	long := now.Add(-60 * 24 * time.Hour)
	// The refs cannot be read: no head of that repository is evicted.
	a := head(t, store, sha1, StateReady, 10, long)
	broken := func(context.Context, string) (map[string]bool, error) { return nil, errors.New("git failed") }
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), broken, now); err == nil ||
		!strings.Contains(err.Error(), "git failed") {
		t.Fatalf("the unreadable refs were not reported: %v", err)
	}
	if !exists(a) {
		t.Fatal("a head was evicted although the refs could not be read")
	}
	// A status that cannot be read, and a repository no longer configured, are left alone.
	b := head(t, store, sha2, StateReady, 10, long)
	os.WriteFile(filepath.Join(b, "status.json"), []byte("{"), 0o640)
	os.Chtimes(filepath.Join(b, "status.json"), long, long)
	other := filepath.Join(store.root, "indexes", repoID("github.com/o/gone"), sha3, store.toolset.ID())
	os.MkdirAll(other, 0o750)
	os.WriteFile(filepath.Join(other, "status.json"), []byte(`{"state":"ready"}`), 0o640)
	os.Chtimes(filepath.Join(other, "status.json"), long, long)
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now); err != nil {
		t.Fatal(err)
	}
	if !exists(b) || !exists(other) {
		t.Fatalf("unreadable kept=%v unconfigured kept=%v", exists(b), exists(other))
	}
	if exists(a) {
		t.Fatal("an old head was kept once the refs could be read")
	}
}

func TestAnInterruptedEvictionIsFinished(t *testing.T) {
	store := testStore(t)
	trash := filepath.Join(store.root, "evicting", "x")
	os.MkdirAll(trash, 0o750)
	os.WriteFile(filepath.Join(trash, "python.scip"), []byte("x"), 0o640)
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, time.Now()); err != nil {
		t.Fatal(err)
	}
	if exists(trash) {
		t.Fatal("the leftover of an interrupted eviction stays")
	}
}

func TestRefTipsReadTheCheckout(t *testing.T) {
	repo, sha := gitRepo(t)
	tips, err := RefTips(context.Background(), repo, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if !tips[sha] {
		t.Fatalf("%s not among %v", sha, tips)
	}
	if _, err := RefTips(context.Background(), filepath.Join(t.TempDir(), "missing"), t.TempDir()); err == nil {
		t.Fatal("a missing checkout reads as having no refs")
	}
	// A repository with no ref at all is not known to have no default branch: it is unreadable.
	empty := t.TempDir()
	cmd := exec.Command("git", "init", "-q", empty)
	cmd.Env = gitEnv(t.TempDir())
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git init: %v %s", err, out)
	}
	if _, err := RefTips(context.Background(), empty, t.TempDir()); err == nil {
		t.Fatal("a checkout with no refs reads as having no tips")
	}
	// Git does not look above the checkout for a repository.
	inner := filepath.Join(repo, "pkg")
	if _, err := RefTips(context.Background(), inner, t.TempDir()); err == nil {
		t.Fatal("a directory inside another repository reads that repository's refs")
	}
}

func TestQueriesAndIndexRequestsMarkTheHeadUsed(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	marker := filepath.Join(store.HeadDir(repoName, sha1), "used")
	body := `{"repo":"` + repoName + `","sha":"` + sha1 + `","path":"pkg/a.py","line":1,"column":5}`
	call(t, api.Handler(), "POST", "/v1/definition", "good", body)
	first, err := os.Stat(marker)
	if err != nil {
		t.Fatalf("a query left no use marker: %v", err)
	}
	// An index request for a ready head marks it too, once the last mark is a minute old.
	old := time.Now().Add(-2 * time.Minute)
	os.Chtimes(marker, old, old)
	api.used = map[string]time.Time{}
	call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
	second, _ := os.Stat(marker)
	if !second.ModTime().After(old) || first.Size() != 0 {
		t.Fatalf("the index request did not mark the head: %v", second.ModTime())
	}
}

func TestTheWorkerEvictsOnlyWhenDue(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	w := &Worker{store: store, repos: evictRepos(), evict: testPolicy, tips: noTips, logf: func(string, ...any) {}}
	w.maybeEvict(context.Background(), now)
	if exists(old) {
		t.Fatal("the first idle pass did not evict")
	}
	again := head(t, store, sha2, StateReady, 10, now.Add(-30*24*time.Hour))
	w.maybeEvict(context.Background(), now.Add(time.Minute))
	if !exists(again) {
		t.Fatal("a second pass ran within the interval")
	}
	w.maybeEvict(context.Background(), now.Add(evictEvery+time.Minute))
	if exists(again) {
		t.Fatal("the pass after the interval did not run")
	}
	// Eviction off: nothing is removed.
	off := head(t, store, sha3, StateReady, 10, now.Add(-30*24*time.Hour))
	w.evict = EvictPolicy{}
	w.maybeEvict(context.Background(), now.Add(3*evictEvery))
	if !exists(off) || !strings.Contains(off, sha3) {
		t.Fatal("eviction ran while switched off")
	}
}

func TestEvictionSettings(t *testing.T) {
	t.Setenv("CODE_INTEL_EVICT_AFTER_DAYS", "0")
	t.Setenv("CODE_INTEL_MAX_INDEX_GIB", "8")
	w, err := newWorker(testStore(t), evictRepos())
	if err != nil {
		t.Fatal(err)
	}
	if w.evict.MaxAge != 0 || w.evict.MaxBytes != 8<<30 || w.evict.Recent != time.Hour || w.tips == nil {
		t.Fatalf("policy %+v", w.evict)
	}
	t.Setenv("CODE_INTEL_MAX_INDEX_GIB", "-1")
	if _, err := newWorker(testStore(t), evictRepos()); err == nil {
		t.Fatal("a negative budget was accepted")
	}
}

func TestAHeadUsedOrQueuedDuringThePassIsKept(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	long := now.Add(-60 * 24 * time.Hour)
	used := head(t, store, sha1, StateReady, 10, long)
	queued := head(t, store, sha2, StateReady, 10, long) // kept by the entry made during the pass alone
	// The refs are read after the scan saw both heads idle: a query and an index request arrive then.
	tips := func(context.Context, string) (map[string]bool, error) {
		store.MarkUsed(repoName, sha1, time.Now())
		store.Enqueue(repoName, sha2, 10, 1, time.Now())
		return map[string]bool{}, nil
	}
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), tips, now); err != nil {
		t.Fatal(err)
	}
	if !exists(used) || !exists(queued) {
		t.Fatalf("used kept=%v queued kept=%v", exists(used), exists(queued))
	}
}

func TestSymlinkedEntriesAreNeverFollowed(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	outside := t.TempDir()
	victim := filepath.Join(outside, sha1, store.toolset.ID())
	os.MkdirAll(victim, 0o750)
	os.WriteFile(filepath.Join(victim, "status.json"), []byte(`{"state":"ready"}`), 0o640)
	long := now.Add(-60 * 24 * time.Hour)
	os.Chtimes(filepath.Join(victim, "status.json"), long, long)
	os.MkdirAll(filepath.Join(store.root, "indexes"), 0o750)
	if err := os.Symlink(outside, filepath.Join(store.root, "indexes", repoID(repoName))); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now); err != nil {
		t.Fatal(err)
	}
	if !exists(victim) {
		t.Fatal("eviction followed a symbolic link out of the index tree")
	}
}

func TestRefsAreReadOnlyForRepositoriesWithCandidates(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	head(t, store, sha1, StateReady, 10, now) // recent: no candidate
	calls := 0
	tips := func(context.Context, string) (map[string]bool, error) { calls++; return map[string]bool{}, nil }
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), tips, now); err != nil {
		t.Fatal(err)
	}
	if calls != 0 {
		t.Fatalf("refs read %d times with nothing to evict", calls)
	}
}

func TestABusyWorkerStillEvictsBetweenRequests(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	if err := store.Enqueue(repoName, sha2, 10, 1, now); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	var waiting atomic.Bool
	tips := func(context.Context, string) (map[string]bool, error) {
		// The pass runs while the request is still waiting, not only once the queue is empty.
		st, _ := store.Status(repoName, sha2)
		waiting.Store(st.State == StateQueued)
		return map[string]bool{}, nil
	}
	w := &Worker{store: store, repos: Repos{repoName: {Name: repoName, Checkout: t.TempDir()}}, evict: testPolicy,
		tips: tips, logf: func(string, ...any) {}, scratch: t.TempDir(), total: time.Second}
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	deadline := time.Now().Add(5 * time.Second)
	for exists(old) && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	<-done
	if exists(old) || !waiting.Load() {
		t.Fatalf("evicted=%v while the request waited=%v", !exists(old), waiting.Load())
	}
}

func TestFailedHeadsKeepTheirAttempts(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	failed := head(t, store, sha1, StateFailed, 10, now.Add(-60*24*time.Hour))
	policy := testPolicy
	policy.MaxBytes = 1
	store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(failed) {
		t.Fatal("a failed head, and with it its attempt count, was evicted")
	}
}

func TestOnlyRemovableHeadsCountTowardTheBudget(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	long := now.Add(-3 * 24 * time.Hour)
	// A repository no longer configured holds more than the budget; it can never be removed here.
	gone := filepath.Join(store.root, "indexes", repoID("github.com/o/gone"), sha3, store.toolset.ID())
	os.MkdirAll(gone, 0o750)
	os.WriteFile(filepath.Join(gone, "python.scip"), make([]byte, 5000), 0o640)
	os.WriteFile(filepath.Join(gone, "status.json"), []byte(`{"state":"ready"}`), 0o640)
	mine := head(t, store, sha1, StateReady, 100, long)
	policy := testPolicy
	policy.MaxBytes = 1000
	if _, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); err != nil {
		t.Fatal(err)
	}
	if !exists(mine) {
		t.Fatal("a configured head was evicted to make room for one that can never be removed")
	}
}

func TestFailedRemovalsAreReported(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	parent := filepath.Dir(old)
	os.Chmod(parent, 0o500) // the head cannot be renamed out of its commit directory
	defer os.Chmod(parent, 0o750)
	evicted, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if err == nil || len(evicted) != 0 || !exists(old) {
		t.Fatalf("evicted=%v err=%v", evicted, err)
	}
}

func TestAFailedUseMarkIsTriedAgain(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	api, store := testAPI(t, Allowed)
	ready(t, store)
	dir := store.HeadDir(repoName, sha1)
	os.Chmod(dir, 0o500)
	api.markUsed(repoName, sha1)
	os.Chmod(dir, 0o750)
	api.markUsed(repoName, sha1)
	if !exists(filepath.Join(dir, "used")) {
		t.Fatal("a mark that failed was remembered as made and not tried again")
	}
}

func TestUnreadableRefsStopTheSizeRule(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	other := "github.com/o/other"
	repos := Repos{repoName: {Name: repoName, Checkout: "/repos/r"}, other: {Name: other, Checkout: "/repos/other"}}
	// The other repository's refs cannot be read; its old head is large and can never be removed.
	big := filepath.Join(store.root, "indexes", repoID(other), sha3, store.toolset.ID())
	os.MkdirAll(big, 0o750)
	os.WriteFile(filepath.Join(big, "python.scip"), make([]byte, 5000), 0o640)
	b, _ := json.Marshal(Status{Repo: other, SHA: sha3, State: StateReady, Updated: now.Add(-3 * 24 * time.Hour)})
	os.WriteFile(filepath.Join(big, "status.json"), b, 0o640)
	os.WriteFile(filepath.Join(big, usedMarker), nil, 0o640) // every ready head has its mark
	os.Chtimes(filepath.Join(big, usedMarker), now.Add(-3*24*time.Hour), now.Add(-3*24*time.Hour))
	mine := head(t, store, sha1, StateReady, 100, now.Add(-4*24*time.Hour))
	tips := func(_ context.Context, checkout string) (map[string]bool, error) {
		if checkout == "/repos/other" {
			return nil, errors.New("git timed out")
		}
		return map[string]bool{}, nil
	}
	policy := testPolicy
	policy.MaxBytes = 1000
	_, err := store.Evict(context.Background(), policy, repos, tips, now)
	if !exists(mine) || !exists(big) {
		t.Fatalf("mine kept=%v big kept=%v", exists(mine), exists(big))
	}
	if err == nil || !strings.Contains(err.Error(), "git timed out") {
		t.Fatalf("the unreadable refs were not reported: %v", err)
	}
}

func TestATrashThatCannotBeEmptiedDoesNotStopEviction(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	stuck := filepath.Join(store.root, "evicting", "head-x", "locked")
	os.MkdirAll(stuck, 0o750)
	os.WriteFile(filepath.Join(stuck, "f"), []byte("x"), 0o640)
	os.Chmod(stuck, 0o500)
	defer os.Chmod(stuck, 0o750)
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	_, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if exists(old) || err == nil {
		t.Fatalf("old kept=%v err=%v", exists(old), err)
	}
}

func TestAnIndexRequestNeverAnswersReadyForARemovedHead(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	dir := store.HeadDir(repoName, sha1)
	long := time.Now().Add(-60 * 24 * time.Hour)
	os.Chtimes(filepath.Join(dir, "status.json"), long, long)
	b, _ := json.Marshal(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: long,
		Indexers: []IndexerRun{{Language: "python", State: "ok", File: "python.scip"}}})
	store.WriteStatus(Status{})
	os.WriteFile(filepath.Join(dir, "status.json"), b, 0o640)
	os.Chtimes(filepath.Join(dir, "status.json"), long, long)
	// The worker's pass runs at the worst moment: after the request read the status.
	api.afterStatus = func() {
		store.Evict(context.Background(), testPolicy, evictRepos(), noTips, time.Now())
	}
	w, out := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
	if out["state"] == StateReady && !exists(dir) {
		t.Fatalf("answered %d ready for a head that is gone", w.Code)
	}
}

func TestNestedTagsArePeeledToTheirCommit(t *testing.T) {
	repo, first := gitRepo(t)
	run := func(args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = repo
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@e", "GIT_COMMITTER_NAME=t",
			"GIT_COMMITTER_EMAIL=t@e")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	os.WriteFile(filepath.Join(repo, "pkg", "b.py"), []byte("x = 1\n"), 0o640)
	run("add", "-A")
	run("commit", "-q", "-m", "two")
	second := run("rev-parse", "HEAD")
	// The second commit is reachable only through a tag of a tag.
	run("tag", "-a", "inner", "-m", "inner", second)
	run("tag", "-a", "outer", "-m", "outer", "inner")
	run("tag", "-d", "inner")
	run("reset", "-q", "--hard", first)
	tips, err := RefTips(context.Background(), repo, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if !tips[second] || !tips[first] {
		t.Fatalf("tips %v lack %s or %s", tips, second, first)
	}
}

func TestBytesLeftInTheTrashStillCount(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	a := head(t, store, sha1, StateReady, 400, now.Add(-5*24*time.Hour))
	b := head(t, store, sha2, StateReady, 400, now.Add(-4*24*time.Hour))
	// a can be renamed away but not deleted: a directory inside it is not writable.
	locked := filepath.Join(a, "locked")
	os.MkdirAll(locked, 0o750)
	os.WriteFile(filepath.Join(locked, "f"), make([]byte, 400), 0o640)
	os.Chmod(locked, 0o500)
	t.Cleanup(func() {
		filepath.WalkDir(store.root, func(p string, d os.DirEntry, _ error) error {
			if d != nil && d.IsDir() {
				os.Chmod(p, 0o750)
			}
			return nil
		})
	})
	sb, _ := treeSize(context.Background(), b)
	policy := testPolicy
	policy.MaxAge = 0
	policy.MaxBytes = sb + 1 // b alone fits; a's bytes stay on the volume in the trash
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if err == nil || !strings.Contains(err.Error(), "permission denied") {
		t.Fatalf("the failed deletion was not reported: %v", err)
	}
	// a's bytes still count, so the pass reports the volume over its budget because of them. No
	// removal can give them back, so the size rule takes no head for them: b alone fits the budget.
	if !errors.Is(err, errTrashHolds) || errors.Is(err, errOverBudget) {
		t.Fatalf("the pass counted a's bytes as reclaimed (evicted %v, err %v)", evicted, err)
	}
	if !exists(b) {
		t.Fatal("b was evicted for bytes no removal can give back")
	}
}

func TestTagsOfTreesAndBlobsNameNoHeadButDoNotFail(t *testing.T) {
	repo, sha := gitRepo(t)
	run := func(args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = repo
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@e")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	run("tag", "-a", "tree-tag", "-m", "a tree", sha+"^{tree}")
	run("tag", "-a", "blob-tag", "-m", "a blob", run("rev-parse", sha+":pkg/a.py"))
	tips, err := RefTips(context.Background(), repo, t.TempDir())
	if err != nil {
		t.Fatalf("a tag of a tree or a blob made the refs unreadable: %v", err)
	}
	if !tips[sha] {
		t.Fatalf("%s not among %v", sha, tips)
	}
}

func TestAHeadMarkedJustBeforeItsRenameIsPutBack(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	// The api marks the head after the worker's last check, before the rename.
	store.beforeRename = func(string, string) { store.MarkUsed(repoName, sha1, time.Now()) }
	evicted, _ := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if !exists(old) || len(evicted) != 0 {
		t.Fatalf("kept=%v evicted=%v", exists(old), evicted)
	}
}

func TestOnlyTheBytesAPartialDeletionLeftStillCount(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	a := head(t, store, sha1, StateReady, 4000, now.Add(-5*24*time.Hour))
	b := head(t, store, sha2, StateReady, 400, now.Add(-4*24*time.Hour))
	locked := filepath.Join(a, "locked")
	os.MkdirAll(locked, 0o750)
	os.WriteFile(filepath.Join(locked, "f"), make([]byte, 10), 0o640)
	os.Chmod(locked, 0o500)
	t.Cleanup(func() {
		filepath.WalkDir(store.root, func(p string, d os.DirEntry, _ error) error {
			if d != nil && d.IsDir() {
				os.Chmod(p, 0o750)
			}
			return nil
		})
	})
	sb, _ := treeSize(context.Background(), b)
	policy := testPolicy
	policy.MaxAge = 0
	policy.MaxBytes = sb + 100 // b and a's 10 undeletable bytes fit once a's 4000 are gone
	store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(b) {
		t.Fatal("b was evicted for bytes a's deletion had already freed")
	}
}

func TestATrashThatCannotBeEmptiedTakesNoHead(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	stuck := filepath.Join(store.root, "evicting", "head-x", "locked")
	os.MkdirAll(stuck, 0o750)
	os.WriteFile(filepath.Join(stuck, "f"), make([]byte, 5000), 0o640)
	os.Chmod(stuck, 0o500)
	defer os.Chmod(stuck, 0o750)
	recent := head(t, store, sha1, StateReady, 10, now.Add(-2*24*time.Hour))
	policy := testPolicy
	policy.MaxBytes = 1000
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(recent) || err == nil {
		t.Fatalf("a head was evicted for bytes no eviction can free (kept=%v, err=%v)", exists(recent), err)
	}
}

func TestAHeadThatCannotBeJudgedAfterItsRenameIsPutBack(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	// Its status becomes unreadable between the last check and the rename.
	store.beforeRename = func(dir, _ string) { os.WriteFile(filepath.Join(dir, "status.json"), []byte("{"), 0o640) }
	evicted, _ := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if !exists(old) || len(evicted) != 0 {
		t.Fatalf("kept=%v evicted=%v", exists(old), evicted)
	}
}

func TestAHeadLeftPendingByACrashIsRestored(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	dir := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	// The worker stopped after moving the head out and before checking it again.
	pending := filepath.Join(store.root, "evicting", "pending-x")
	os.MkdirAll(pending, 0o750)
	if err := os.Rename(dir, filepath.Join(pending, "head")); err != nil {
		t.Fatal(err)
	}
	// An approved deletion that was interrupted is finished.
	approved := filepath.Join(store.root, "evicting", "delete-y", "head")
	os.MkdirAll(approved, 0o750)
	os.WriteFile(filepath.Join(approved, "python.scip"), []byte("x"), 0o640)
	policy := testPolicy
	policy.MaxAge = 0 // only the recovery is under test
	store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(filepath.Join(dir, "python.scip")) {
		t.Fatal("a head whose removal was never confirmed was deleted")
	}
	if exists(filepath.Dir(approved)) {
		t.Fatal("an approved deletion was not finished")
	}
}

func TestAHeadWithoutAUseMarkIsKeptAndGetsOne(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	long := now.Add(-30 * 24 * time.Hour)
	dir := head(t, store, sha1, StateReady, 10, long)
	os.Remove(filepath.Join(dir, usedMarker))
	store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	marker, err := os.Stat(filepath.Join(dir, usedMarker))
	if !exists(dir) || err != nil {
		t.Fatalf("a head with no use mark: kept=%v, mark=%v", exists(dir), err)
	}
	// Dated at the pass: a head from before marks existed gets a full MaxAge before it can go.
	if marker.ModTime().Before(now.Add(-time.Minute)) {
		t.Fatalf("the new mark is backdated to %v", marker.ModTime())
	}
	// A head of a repository no longer configured is left untouched.
	gone := filepath.Join(store.root, "indexes", repoID("github.com/o/gone"), sha3, store.toolset.ID())
	os.MkdirAll(gone, 0o750)
	os.WriteFile(filepath.Join(gone, "status.json"), []byte(`{"state":"ready"}`), 0o640)
	store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if exists(filepath.Join(gone, usedMarker)) {
		t.Fatal("a mark was written into a head the pass does not judge")
	}
	// A ready status brings its mark, so the api never needs a new file to mark a head.
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateReady, Updated: now})
	if !exists(filepath.Join(store.HeadDir(repoName, sha2), usedMarker)) {
		t.Fatal("a ready status was written without its use mark")
	}
}

func TestRefsGitWarnsAboutAreUnreadable(t *testing.T) {
	repo, _ := gitRepo(t)
	// A malformed loose ref: git skips it with a warning and lists the others.
	os.WriteFile(filepath.Join(repo, ".git", "refs", "heads", "broken"), []byte("not an object id\n"), 0o640)
	if _, err := RefTips(context.Background(), repo, t.TempDir()); err == nil {
		t.Fatal("refs git skipped with a warning were read as complete")
	}
}

func TestPendingTrashThatCanNeverGoBackIsCleared(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	// A stop right after the pending directory was made: nothing is in it.
	empty := filepath.Join(store.root, "evicting", "pending-a")
	os.MkdirAll(empty, 0o750)
	// A pending copy whose place already holds the same head, indexed again since.
	dir := head(t, store, sha1, StateReady, 10, now.Add(-2*24*time.Hour))
	copyDir := filepath.Join(store.root, "evicting", "pending-b", "head")
	os.MkdirAll(copyDir, 0o750)
	b, _ := os.ReadFile(filepath.Join(dir, "status.json"))
	os.WriteFile(filepath.Join(copyDir, "status.json"), b, 0o640)
	policy := testPolicy
	policy.MaxAge = 0
	policy.MaxBytes = 1 << 30
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if exists(empty) || exists(filepath.Dir(copyDir)) || !exists(dir) {
		t.Fatalf("empty=%v copy=%v head kept=%v err=%v", exists(empty), exists(filepath.Dir(copyDir)), exists(dir), err)
	}
}

func TestADetachedHeadThatCannotBeReadMakesTheRefsUnreadable(t *testing.T) {
	repo, _ := gitRepo(t)
	os.WriteFile(filepath.Join(repo, ".git", "HEAD"), []byte("4444444444444444444444444444444444444444\n"), 0o640)
	if _, err := RefTips(context.Background(), repo, t.TempDir()); err == nil {
		t.Fatal("a detached HEAD at a missing commit was read as no tip")
	}
	// An unborn branch names nothing, and is no error.
	repo2, _ := gitRepo(t)
	os.WriteFile(filepath.Join(repo2, ".git", "HEAD"), []byte("ref: refs/heads/unborn\n"), 0o640)
	if _, err := RefTips(context.Background(), repo2, t.TempDir()); err != nil {
		t.Fatalf("an unborn branch made the refs unreadable: %v", err)
	}
}

func TestTrashProblemsAreReportedWhenNoHeadIsLeft(t *testing.T) {
	store := testStore(t)
	stuck := filepath.Join(store.root, "evicting", "pending-c", "head")
	os.MkdirAll(stuck, 0o750)
	os.WriteFile(filepath.Join(stuck, "status.json"), []byte("{"), 0o640) // cannot say where it belongs
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, time.Now()); err == nil {
		t.Fatal("a pending head that could not go back was not reported")
	}
	if !exists(stuck) {
		t.Fatal("a pending head that could not go back was deleted")
	}
}

func TestAPendingCopyIsKeptWhenItsPlaceHoldsNoReadyHead(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	dir := head(t, store, sha1, StateFailed, 10, now) // indexed again, and that run failed
	copyDir := filepath.Join(store.root, "evicting", "pending-d", "head")
	os.MkdirAll(copyDir, 0o750)
	b, _ := json.Marshal(Status{Repo: repoName, SHA: sha1, Toolset: store.toolset.ID(), State: StateReady})
	os.WriteFile(filepath.Join(copyDir, "status.json"), b, 0o640)
	_, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if !exists(copyDir) || err == nil || !exists(dir) {
		t.Fatalf("copy kept=%v err=%v", exists(copyDir), err)
	}
}

func TestAWarmQueuedHeadIsKept(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	old := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	if err := store.EnqueueWarm(repoName, sha1, 10, 1, now); err != nil {
		t.Fatal(err)
	}
	store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if !exists(old) {
		t.Fatal("a head with a warm queue entry was evicted")
	}
}

// markHelperArg, as the test binary's first argument, makes it mark a head and exit.
const markHelperArg = "code-intel-test-mark-helper"

// markAsAnotherUser marks sha1 used in the store at root, as the api would; the test binary runs
// it as a user that does not own the mark.
func markAsAnotherUser(root string) int {
	ts, err := NewToolset([]Tool{{"python", "scip-python", "0.6.8"}})
	if err != nil {
		return 2
	}
	if err := (&Store{root: root, toolset: ts}).MarkUsed(repoName, sha1, time.Now()); err != nil {
		os.Stderr.WriteString(err.Error() + "\n")
		return 1
	}
	return 0
}

func mustStat(t *testing.T, path string) os.FileInfo {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	return info
}

func TestTheApiRefreshesAMarkItDoesNotOwn(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	// The worker's marks are group-writable whatever its umask: the one made with a ready status and
	// the one a pass backfills.
	old := syscall.Umask(0o022)
	t.Cleanup(func() { syscall.Umask(old) })
	if err := store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: now}); err != nil {
		t.Fatal(err)
	}
	if info := mustStat(t, filepath.Join(store.HeadDir(repoName, sha1), usedMarker)); info.Mode().Perm()&0o020 == 0 {
		t.Fatalf("the mark made with a ready status is not group-writable: %v", info.Mode())
	}
	backfilled := head(t, store, sha2, StateReady, 10, now.Add(-2*24*time.Hour))
	os.Remove(filepath.Join(backfilled, usedMarker))
	store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	for _, dir := range []string{store.HeadDir(repoName, sha1), backfilled} {
		if info := mustStat(t, filepath.Join(dir, usedMarker)); info.Mode().Perm()&0o020 == 0 {
			t.Fatalf("a worker's use mark is not group-writable: %v", info.Mode())
		}
	}
	// A FIFO in a mark's place does not stop the pass.
	fifo := head(t, store, sha4, StateReady, 10, now.Add(-2*24*time.Hour))
	os.Remove(filepath.Join(fifo, usedMarker))
	if err := syscall.Mkfifo(filepath.Join(fifo, usedMarker), 0o640); err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() { store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now); close(done) }()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("a pass blocked on a FIFO in a mark's place")
	}
	os.Remove(filepath.Join(fifo, usedMarker))
	// A mark made before marks were group-writable is widened by the next pass.
	earlier := head(t, store, sha3, StateReady, 10, now.Add(-2*24*time.Hour))
	os.Chmod(filepath.Join(earlier, usedMarker), 0o640)
	store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	if info := mustStat(t, filepath.Join(earlier, usedMarker)); info.Mode().Perm()&0o020 == 0 {
		t.Fatalf("an existing mark was not made group-writable: %v", info.Mode())
	}
	// The api refreshing a mark it does not own needs another user, so root.
	if os.Geteuid() != 0 {
		t.Skip("a mark owned by another user needs root to set up")
	}
	// A disposable fixture that the api's user can reach: under a temporary directory every user may
	// search, and changed only inside the fixture.
	base := os.TempDir()
	for dir := base; ; dir = filepath.Dir(dir) {
		if info, err := os.Stat(dir); err != nil || info.Mode().Perm()&0o001 == 0 {
			t.Skipf("%s cannot be searched by another user", dir)
		}
		if dir == filepath.Dir(dir) {
			break
		}
	}
	fixture, err := os.MkdirTemp(base, "code-intel-mark-")
	if err != nil {
		t.Skipf("no fixture: %v", err)
	}
	t.Cleanup(func() { os.RemoveAll(fixture) })
	// The worker's user owns the head; the api runs as another user of the volume's group.
	const worker, api, group = 61001, 61002, 61003
	shared := &Store{root: filepath.Join(fixture, "data"), toolset: store.toolset}
	if err := shared.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: now}); err != nil {
		t.Fatal(err)
	}
	os.Chmod(fixture, 0o755)
	// Searchable by everyone, so only the mark's own mode keeps a user outside the group out.
	if err := filepath.WalkDir(shared.root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if err := os.Chmod(p, 0o755); err != nil {
				return err
			}
		}
		return os.Lchown(p, worker, group)
	}); err != nil {
		t.Skipf("the fixture cannot be given to the test users: %v", err)
	}
	marker := filepath.Join(shared.HeadDir(repoName, sha1), usedMarker)
	stale := now.Add(-3 * time.Hour)
	os.Chtimes(marker, stale, stale)
	exe := filepath.Join(fixture, "mark.test") // the test binary's own directory is root's alone
	b, err := os.ReadFile(os.Args[0])
	if err == nil {
		err = os.WriteFile(exe, b, 0o755)
	}
	if err != nil {
		t.Fatalf("copying the test binary: %v", err)
	}
	run := func(gid uint32) error {
		cmd := exec.Command(exe, markHelperArg, shared.root)
		cmd.SysProcAttr = &syscall.SysProcAttr{Credential: &syscall.Credential{Uid: api, Gid: gid}}
		out, err := cmd.CombinedOutput()
		if err != nil {
			return fmt.Errorf("%v: %s", err, out)
		}
		return nil
	}
	if err := run(group); err != nil {
		t.Fatalf("the api could not refresh the worker's mark: %v", err)
	}
	if info := mustStat(t, marker); !info.ModTime().After(stale) {
		t.Fatalf("the mark was not refreshed: %v", info.ModTime())
	}
	// A user outside the group still cannot.
	if err := run(group + 1); err == nil || !strings.Contains(err.Error(), marker) {
		t.Fatalf("a user outside the volume's group was not stopped by the mark itself: %v", err)
	}
}

func TestAHeadWhoseStatusTurnedUnreadableIsRestoredAfterAStop(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	dir := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	// Just before the rename the status becomes unreadable, and the worker stops right after the
	// rename, before it could check the head again and put it back.
	type stop struct{}
	store.beforeRename = func(dir, to string) {
		os.WriteFile(filepath.Join(dir, "status.json"), []byte("{"), 0o640)
		if err := os.Rename(dir, to); err != nil {
			t.Fatal(err)
		}
		panic(stop{})
	}
	func() {
		defer func() {
			if r := recover(); r != nil && r != (stop{}) {
				panic(r)
			}
		}()
		store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now)
	}()
	if exists(dir) {
		t.Fatal("the head was not moved out")
	}
	store.beforeRename = nil
	policy := testPolicy
	policy.MaxAge, policy.MaxBytes = 0, 0
	if _, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); err != nil {
		t.Fatalf("recovery failed: %v", err)
	}
	if !exists(filepath.Join(dir, "python.scip")) {
		t.Fatal("a pending head whose status cannot be read was not put back where it was")
	}
	if left := trashLeft(store); len(left) != 0 {
		t.Fatalf("trash left after recovery: %v", left)
	}
}

func TestAPendingHeadIsRestoredWithEvictionOff(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	dir := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	pending := filepath.Join(store.root, "evicting", "pending-x")
	os.MkdirAll(pending, 0o750)
	if err := os.Rename(dir, filepath.Join(pending, "head")); err != nil {
		t.Fatal(err)
	}
	// Restarted with both rules off.
	w := &Worker{store: store, repos: evictRepos(), evict: EvictPolicy{}, tips: noTips, logf: func(string, ...any) {}}
	w.maybeEvict(context.Background(), now)
	if !exists(filepath.Join(dir, "python.scip")) {
		t.Fatal("a pending head stayed out of the tree while eviction was off")
	}
}

func TestAFailedDeletionPausesTheSizeRuleForThatPassOnly(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	a := head(t, store, sha1, StateReady, 4000, now.Add(-5*24*time.Hour))
	// b and c are large enough that a's 10-byte remnant stays under the trash's share of the budget.
	b := head(t, store, sha2, StateReady, 2000, now.Add(-4*24*time.Hour))
	c := head(t, store, sha3, StateReady, 2000, now.Add(-3*24*time.Hour))
	locked := filepath.Join(a, "locked")
	os.MkdirAll(locked, 0o750)
	os.WriteFile(filepath.Join(locked, "f"), make([]byte, 10), 0o640)
	os.Chmod(locked, 0o500)
	t.Cleanup(func() {
		filepath.WalkDir(store.root, func(p string, d os.DirEntry, _ error) error {
			if d != nil && d.IsDir() {
				os.Chmod(p, 0o750)
			}
			return nil
		})
	})
	sc, _ := treeSize(context.Background(), c)
	policy := testPolicy
	policy.MaxAge = 0
	// b and c are over the budget on their own once a is gone, whatever a's 10 bytes left behind.
	policy.MaxBytes = sc + 1
	// The failed deletion's cause may hold for every head: the rule takes no other head in this pass.
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(b) || !exists(c) || len(evicted) != 0 || !errors.Is(err, errDeleteFailed) {
		t.Fatalf("the size rule went on after a failed deletion (b=%v c=%v evicted=%v err=%v)", exists(b), exists(c), evicted, err)
	}
	// The remnant is still in the trash at the start of the next pass: it does not pause the rule
	// while the live heads alone are over the budget.
	evicted, err = store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if exists(b) || !exists(c) || len(evicted) != 1 {
		t.Fatalf("trash left by an earlier pass paused the size rule (b=%v c=%v evicted=%v err=%v)", exists(b), exists(c), evicted, err)
	}
	if left := trashLeft(store); len(left) == 0 {
		t.Fatal("the remnant was not left in the trash")
	}
}

func TestDirectoriesAndMarksThePassCannotHandleAreReported(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	dir := head(t, store, sha1, StateReady, 10, now.Add(-2*24*time.Hour))
	os.Remove(filepath.Join(dir, usedMarker))
	os.Chmod(dir, 0o500) // no mark can be made in it
	t.Cleanup(func() { os.Chmod(dir, 0o750) })
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), noTips, now); err == nil ||
		!strings.Contains(err.Error(), "kept until it has a mark") {
		t.Fatalf("a mark the pass could not make was not reported: %v", err)
	}
	os.Chmod(dir, 0o750)
	shaDir := filepath.Dir(dir)
	// Over budget, with another head the size rule could take.
	other := head(t, store, sha2, StateReady, 10, now.Add(-2*time.Hour))
	os.Chmod(shaDir, 0o000) // its heads cannot be listed
	t.Cleanup(func() { os.Chmod(shaDir, 0o750) })
	policy := testPolicy
	policy.MaxBytes = 1
	if _, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); err == nil ||
		!strings.Contains(err.Error(), shaDir) {
		t.Fatalf("a directory the pass could not list was not reported: %v", err)
	}
	// The bytes it hides cannot be counted, so the size rule waits.
	if !exists(other) {
		t.Fatal("the size rule went on without the bytes of a directory it could not list")
	}
}

func TestATipBuiltByAnOlderToolsetIsNotKeptForIt(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	long := now.Add(-30 * 24 * time.Hour)
	current := head(t, store, sha1, StateReady, 10, long)
	older := filepath.Join(filepath.Dir(current), "00000000000000aa")
	os.MkdirAll(older, 0o750)
	for _, f := range []string{"python.scip", "status.json", usedMarker} {
		b, _ := os.ReadFile(filepath.Join(current, f))
		os.WriteFile(filepath.Join(older, f), b, 0o640)
		os.Chtimes(filepath.Join(older, f), long, long)
	}
	tips := func(context.Context, string) (map[string]bool, error) { return map[string]bool{sha1: true}, nil }
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), tips, now); err != nil {
		t.Fatal(err)
	}
	if !exists(current) {
		t.Fatal("the ref tip's head was evicted")
	}
	if exists(older) {
		t.Fatal("an older toolset's copy of a ref tip, which is never served, was kept")
	}
}

// TestAFullVolumeIsStillEvictedAndRecovered runs on a small filesystem that the test fills, named by
// CODE_INTEL_TEST_FULL_DIR (an empty directory on its own volume); it is skipped without one.
func TestAFullVolumeIsStillEvictedAndRecovered(t *testing.T) {
	dir := os.Getenv("CODE_INTEL_TEST_FULL_DIR")
	if dir == "" {
		t.Skip("CODE_INTEL_TEST_FULL_DIR names no filesystem to fill")
	}
	// Only a small filesystem of its own is filled, never the one it sits on.
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil || uint64(st.Blocks)*uint64(st.Bsize) > 64<<20 {
		t.Fatalf("CODE_INTEL_TEST_FULL_DIR must be a filesystem of at most 64 MiB (%v)", err)
	}
	var parent syscall.Statfs_t
	if err := syscall.Statfs(filepath.Dir(filepath.Clean(dir)), &parent); err != nil || parent.Fsid == st.Fsid {
		t.Fatal("CODE_INTEL_TEST_FULL_DIR must be a mount of its own")
	}
	if _, err := os.Lstat(filepath.Join(dir, "data")); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("CODE_INTEL_TEST_FULL_DIR already holds data, which this test would fill and remove (%v)", err)
	}
	store := &Store{root: filepath.Join(dir, "data"), toolset: testStore(t).toolset}
	t.Cleanup(func() { os.RemoveAll(store.root) })
	now := time.Now()
	head(t, store, sha1, StateReady, 4096, now.Add(-30*24*time.Hour))
	head(t, store, sha2, StateReady, 4096, now.Add(-30*24*time.Hour))
	off := EvictPolicy{}
	// Filled to the last block: large writes, then smaller ones, each file flushed.
	for _, size := range []int{1 << 16, 4096, 512, 1} {
		for i := 0; i < 1000; i++ {
			f, err := os.Create(filepath.Join(store.root, fmt.Sprintf("filler-%d-%d", size, i)))
			if err != nil {
				break
			}
			n := 0
			for chunk := make([]byte, size); ; n++ {
				if _, err := f.Write(chunk); err != nil {
					break
				}
			}
			f.Sync()
			f.Close()
			if n == 0 {
				break
			}
		}
	}
	if err := os.WriteFile(filepath.Join(store.root, "probe"), []byte("x"), 0o640); err == nil {
		t.Fatal("the volume is not full")
	}
	// A stop right after the first head moved out, on the still full volume.
	type stop struct{}
	var crashed string
	store.beforeRename = func(dir, to string) {
		if err := os.WriteFile(filepath.Join(store.root, "probe"), []byte("x"), 0o640); err == nil {
			t.Fatal("the volume is not full when the head moves out")
		}
		if err := os.Rename(dir, to); err != nil {
			t.Fatal(err)
		}
		crashed = dir
		panic(stop{})
	}
	policy := testPolicy
	policy.MaxBytes = 0
	func() {
		defer func() {
			if r := recover(); r != nil && r != (stop{}) {
				panic(r)
			}
		}()
		store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	}()
	if crashed == "" || exists(crashed) {
		t.Fatalf("no head moved out before the stop (%q)", crashed)
	}
	store.beforeRename = nil
	store.Evict(context.Background(), off, evictRepos(), noTips, now)
	if !exists(filepath.Join(crashed, "python.scip")) {
		t.Fatal("a head moved out on a full volume was not put back")
	}
	// The first head goes while the volume is still full.
	store.beforeRename = func(string, string) {
		if err := os.WriteFile(filepath.Join(store.root, "probe"), []byte("x"), 0o640); err == nil {
			t.Fatal("the volume is not full when the head moves out")
		}
		store.beforeRename = nil
	}
	if evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); len(evicted) != 2 {
		t.Fatalf("a full volume could not be evicted: %v %v", evicted, err)
	}
}

// A pass that is cancelled stops before the trash, and leaves it for the next pass.
func TestACancelledPassLeavesTheTrashForTheNextOne(t *testing.T) {
	store := testStore(t)
	left := filepath.Join(store.root, "indexes", deletePrefix+"x")
	if err := os.MkdirAll(left, 0o750); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := store.Evict(ctx, testPolicy, evictRepos(), noTips, time.Now()); !errors.Is(err, context.Canceled) || !exists(left) {
		t.Fatalf("a cancelled pass went on with the trash: %v", err)
	}
	store.Evict(context.Background(), testPolicy, evictRepos(), noTips, time.Now())
	if exists(left) {
		t.Fatal("the next pass did not finish the trash")
	}
}

// trashLeft is every trash entry on the volume: in the index tree, and in an earlier version's trash.
func trashLeft(store *Store) []string {
	now, _ := filepath.Glob(filepath.Join(store.root, "indexes", "evicting-*"))
	old, _ := filepath.Glob(filepath.Join(store.root, "evicting", "*"))
	return append(now, old...)
}

// A run that inherits a stray variable named like the old helper switch still runs its tests.
func TestAStrayHelperVariableDoesNotReplaceTheRun(t *testing.T) {
	cmd := exec.Command(os.Args[0], "-test.run=^TestOldHeadsAreEvictedAndRecentOnesKept$", "-test.v")
	cmd.Env = append(os.Environ(), "CODE_INTEL_TEST_MARK_ROOT="+t.TempDir())
	out, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(out), "--- PASS: TestOldHeadsAreEvictedAndRecentOnesKept") {
		t.Fatalf("the run did not run its tests: %v\n%s", err, out)
	}
}

// A link in the place of an earlier version's trash is never followed.
func TestALinkInPlaceOfTheOldTrashIsNotFollowed(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	dir := head(t, store, sha1, StateReady, 10, now.Add(-2*time.Hour))
	if err := os.Symlink(filepath.Join(store.root, "indexes"), filepath.Join(store.root, "evicting")); err != nil {
		t.Fatal(err)
	}
	_, err := store.Evict(context.Background(), EvictPolicy{}, evictRepos(), noTips, now)
	if err == nil || !strings.Contains(err.Error(), "is not a directory") {
		t.Fatalf("a link in place of the old trash was not reported: %v", err)
	}
	if !exists(filepath.Join(dir, "python.scip")) {
		t.Fatal("the pass deleted what a link in place of the old trash named")
	}
	if _, err := os.Lstat(filepath.Join(store.root, "evicting")); err != nil {
		t.Fatalf("the link itself was removed: %v", err)
	}
	// It holds no trash, so it does not hold the size rule either.
	policy := testPolicy
	policy.MaxBytes = 1
	if evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); len(evicted) != 1 || errors.Is(err, errTrashHolds) {
		t.Fatalf("a link in place of the old trash held the size rule: evicted %v, %v", evicted, err)
	}
}

// A removed repository's leftover the pass cannot list is reported, but its bytes never counted
// toward the budget, so it does not hold the size rule for the configured ones.
func TestAnUnlistableRemovedRepositoryDoesNotHoldTheSizeRule(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	configured := head(t, store, sha1, StateReady, 10, now.Add(-2*time.Hour))
	gone := filepath.Join(store.root, "indexes", repoID("github.com/o/gone"))
	if err := os.MkdirAll(filepath.Join(gone, sha2), 0o750); err != nil {
		t.Fatal(err)
	}
	os.Chmod(gone, 0o000)
	t.Cleanup(func() { os.Chmod(gone, 0o750) })
	policy := testPolicy
	policy.MaxBytes = 1
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if err == nil || !strings.Contains(err.Error(), gone) {
		t.Fatalf("an unlistable removed repository was not reported: %v", err)
	}
	if exists(configured) || len(evicted) != 1 {
		t.Fatalf("the size rule waited for a removed repository: evicted %v", evicted)
	}
}

func TestAFetchedRepositorysWarmedHeadIsItsTip(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	warmed := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	old := head(t, store, sha2, StateReady, 10, now.Add(-30*24*time.Hour))
	// No checkout to read: the ref reader is never asked.
	tips := func(context.Context, string) (map[string]bool, error) { return nil, errors.New("no checkout") }
	repos := Repos{repoName: {Name: repoName, Remote: "https://h/o/r"}}
	if err := store.RecordTip(repoName, sha1, 1); err != nil {
		t.Fatal(err)
	}
	evicted, err := store.Evict(context.Background(), testPolicy, repos, tips, now)
	if err != nil || !exists(warmed) || exists(old) || len(evicted) != 1 {
		t.Fatalf("warmed kept=%v old kept=%v evicted=%v %v", exists(warmed), exists(old), evicted, err)
	}
	// A newer warm head takes its place, as a moved branch would.
	if err := store.RecordTip(repoName, sha3, 2); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Evict(context.Background(), testPolicy, repos, tips, now); err != nil || exists(warmed) {
		t.Fatalf("the old tip was kept: %v", err)
	}
	// A tip that cannot be read keeps every head, as unreadable refs do.
	kept := head(t, store, sha2, StateReady, 10, now.Add(-30*24*time.Hour))
	os.WriteFile(filepath.Join(store.tipsDir(), repoID(repoName)), []byte("junk"), 0o640)
	if _, err := store.Evict(context.Background(), testPolicy, repos, tips, now); err == nil || !exists(kept) {
		t.Fatalf("an unreadable tip removed a head: %v", err)
	}
}

// A tip the worker records from a warm request's note keeps its head under eviction, and a note
// still waiting, beside the index tree, is never taken for a head or for trash.
func TestANotedTipKeepsItsHead(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	warmed := head(t, store, sha1, StateReady, 10, now.Add(-30*24*time.Hour))
	old := head(t, store, sha2, StateReady, 10, now.Add(-30*24*time.Hour))
	tips := func(context.Context, string) (map[string]bool, error) { return nil, errors.New("no checkout") }
	repos := Repos{repoName: {Name: repoName, Remote: "https://h/o/r"}}
	if err := store.NoteTip(repoName, sha1, 1, 64); err != nil {
		t.Fatal(err)
	}
	if err := store.NoteTip(repoName, sha3, 2, 64); err != nil { // sha3 has no state yet: it waits
		t.Fatal(err)
	}
	store.ApplyTipIntents(now)
	evicted, err := store.Evict(context.Background(), testPolicy, repos, tips, now)
	if err != nil || !exists(warmed) || exists(old) || len(evicted) != 1 {
		t.Fatalf("warmed kept=%v old kept=%v evicted=%v %v", exists(warmed), exists(old), evicted, err)
	}
	if got := store.NotedSeq(repoName); got != 2 {
		t.Fatalf("the waiting note went with eviction: %d", got)
	}
}

// A tip is replaced only by one named by a newer warm request, whatever order the runs end in.
func TestATipIsReplacedOnlyByANewerOne(t *testing.T) {
	store := testStore(t)
	tipIs := func(want string) {
		t.Helper()
		if tip, err := store.recordedTip(repoID(repoName)); err != nil || !tip[want] || len(tip) != 1 {
			t.Fatalf("want %s: %v %v", want, tip, err)
		}
	}
	if err := store.RecordTip(repoName, sha2, 20); err != nil {
		t.Fatal(err)
	}
	// An older warm head that finishes later.
	if err := store.RecordTip(repoName, sha1, 10); err != nil {
		t.Fatal(err)
	}
	tipIs(sha2)
	// The branch moved back to an older head, named by a newer request.
	if err := store.RecordTip(repoName, sha1, 30); err != nil {
		t.Fatal(err)
	}
	tipIs(sha1)
	// The same head named again by a newer request keeps it, with the newer sequence: a run of
	// an older request that ends now does not take it.
	if err := store.RecordTip(repoName, sha1, 40); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordTip(repoName, sha2, 35); err != nil {
		t.Fatal(err)
	}
	tipIs(sha1)
}

func TestAQueryRefreshesTheUseMarkWholeOrByModule(t *testing.T) {
	for _, byModule := range []bool{false, true} {
		api, store := testAPI(t, Allowed)
		body := `"path":"pkg/a.py","line":1,"column":5`
		groups := func() []string { return nil }
		if byModule {
			api.cfg.MaxLoadBytes = 0
			groups = modularHead(t, api, store)
			body = `"path":"b/main.go","line":3,"column":4`
		} else {
			ready(t, store)
		}
		marker := filepath.Join(store.HeadDir(repoName, sha1), usedMarker)
		old := time.Now().Add(-2 * time.Hour)
		if err := os.Chtimes(marker, old, old); err != nil {
			t.Fatal(err)
		}
		query(t, api, "definition", body)
		if got := strings.Join(groups(), " "); byModule && got != "go:b go:a" {
			t.Fatalf("not loaded module by module: %q", got)
		}
		if info, err := os.Stat(marker); err != nil || !info.ModTime().After(old) {
			t.Fatalf("byModule=%v: the query did not refresh the mark", byModule)
		}
	}
}

// Trash found at the start of a pass does not pause the size rule while the live heads alone are
// over the budget.
func TestTrashFromAnEarlierPassDoesNotPauseTheSizeRule(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	stuck := filepath.Join(store.root, "indexes", deletePrefix+"x", "locked")
	os.MkdirAll(stuck, 0o750)
	os.WriteFile(filepath.Join(stuck, "f"), make([]byte, 10), 0o640)
	os.Chmod(stuck, 0o500)
	t.Cleanup(func() { os.Chmod(stuck, 0o750) })
	older := head(t, store, sha1, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha2, StateReady, 2000, now.Add(-2*time.Hour))
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = sn + 1 // the remnant's 10 bytes are under 1/trashSlack of it
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if exists(older) || !exists(newer) || len(evicted) != 1 {
		t.Fatalf("a remnant in the trash paused the size rule (older=%v newer=%v evicted=%v err=%v)",
			exists(older), exists(newer), evicted, err)
	}
}

// Trash earlier passes left that holds more than its share of the budget means deletions keep
// failing: the size rule waits rather than move served heads into the trash pass after pass.
func TestTrashPastItsShareOfTheBudgetPausesTheSizeRule(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	stuck := filepath.Join(store.root, "indexes", deletePrefix+"x", "locked")
	os.MkdirAll(stuck, 0o750)
	os.WriteFile(filepath.Join(stuck, "f"), make([]byte, 100), 0o640)
	os.Chmod(stuck, 0o500)
	t.Cleanup(func() { os.Chmod(stuck, 0o750) })
	older := head(t, store, sha1, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha2, StateReady, 2000, now.Add(-2*time.Hour))
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = sn + 1 // 100 bytes of trash are over 1/trashSlack of it
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(older) || !exists(newer) || len(evicted) != 0 || !errors.Is(err, errTrashWaits) {
		t.Fatalf("the size rule ran past trash that keeps failing to delete (older=%v newer=%v evicted=%v err=%v)",
			exists(older), exists(newer), evicted, err)
	}
}

// Trash found at the start of a pass takes no head while the live heads fit, and the pass still says
// it is over budget and why.
func TestTrashOverTheBudgetIsReported(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	stuck := filepath.Join(store.root, "indexes", deletePrefix+"x", "locked")
	os.MkdirAll(stuck, 0o750)
	os.WriteFile(filepath.Join(stuck, "f"), make([]byte, 100), 0o640)
	os.Chmod(stuck, 0o500)
	t.Cleanup(func() { os.Chmod(stuck, 0o750) })
	// Large enough that the trash's 100 bytes stay under its share of the budget; the head alone
	// fits, so nothing is taken for the trash.
	kept := head(t, store, sha1, StateReady, 20000, now.Add(-2*time.Hour))
	sk, _ := treeSize(context.Background(), kept)
	policy := testPolicy
	policy.MaxBytes = sk + 50 // the head fits; with the trash's 100 bytes the volume does not
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !errors.Is(err, errTrashHolds) {
		t.Fatalf("trash over the budget was not reported: %v", err)
	}
	if !exists(kept) {
		t.Fatal("a head was taken for trash no removal can give back")
	}
}

// Unreadable refs make the size rule wait only for heads they would protect: an older toolset's
// heads are not, so they do not hold it.
func TestUnreadableRefsDoNotHoldTheSizeRuleForAnOlderToolset(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	current := head(t, store, sha1, StateReady, 10, now.Add(-2*time.Hour))
	older := filepath.Join(filepath.Dir(current), "00000000000000aa")
	if err := os.Rename(current, older); err != nil {
		t.Fatal(err)
	}
	unreadable := func(context.Context, string) (map[string]bool, error) { return nil, errors.New("no refs") }
	policy := testPolicy
	policy.MaxBytes = 1
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), unreadable, now)
	if len(evicted) != 1 || exists(older) || errors.Is(err, errRuleWaits) {
		t.Fatalf("unreadable refs held the size rule for an older toolset's head: %v %v", evicted, err)
	}
}

// A pass only ever moves a real directory into the trash. A link under a pending name, or one in
// place of an earlier version's pending entry or its head, is never put back into the index tree,
// even with both rules off: it stays in the trash and is reported.
func TestALinkInTheTrashIsNeverPutBack(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		name string
		link func(store *Store) string
	}{
		{"pending", func(store *Store) string {
			return filepath.Join(store.root, "indexes", fmt.Sprintf("%s%s-%s-%s-1", pendingPrefix, repoID(repoName), sha2,
				store.toolset.ID()))
		}},
		{"earlier version's entry", func(store *Store) string {
			return filepath.Join(store.root, "evicting", "pending-x")
		}},
		{"earlier version's head", func(store *Store) string {
			return filepath.Join(store.root, "evicting", "pending-x", "head")
		}},
		{"earlier version's head, no status", func(store *Store) string {
			return filepath.Join(store.root, "evicting", "pending-x", "head")
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := testStore(t)
			// A real head, moved outside the index tree, that a link names.
			dir := head(t, store, sha2, StateReady, 10, now.Add(-time.Hour))
			outside := filepath.Join(t.TempDir(), "elsewhere")
			if tc.name == "earlier version's entry" {
				os.MkdirAll(outside, 0o750)
				if err := os.Rename(dir, filepath.Join(outside, "head")); err != nil {
					t.Fatal(err)
				}
			} else if err := os.Rename(dir, outside); err != nil {
				t.Fatal(err)
			}
			if strings.HasSuffix(tc.name, "no status") {
				// Reported as a link, not read through it.
				if err := os.Remove(filepath.Join(outside, "status.json")); err != nil {
					t.Fatal(err)
				}
			}
			link := tc.link(store)
			os.MkdirAll(filepath.Dir(link), 0o750)
			if err := os.Symlink(outside, link); err != nil {
				t.Fatal(err)
			}
			_, err := store.Evict(context.Background(), EvictPolicy{}, evictRepos(), noTips, now)
			if _, lerr := os.Lstat(dir); lerr == nil {
				t.Fatalf("a link in the trash was put back into the index tree (err %v)", err)
			}
			if _, lerr := os.Lstat(link); lerr != nil || !errors.Is(err, errNotAHead) {
				t.Fatalf("the link was not left in the trash and reported: %v, %v", lerr, err)
			}
			target := filepath.Join(outside, "python.scip")
			if tc.name == "earlier version's entry" {
				target = filepath.Join(outside, "head", "python.scip")
			}
			if !exists(target) {
				t.Fatal("what the link names was changed through it")
			}
		})
	}
}

// Trash the pass cannot list holds bytes it cannot count: the size rule waits for it.
func TestTrashThePassCannotListPausesTheSizeRule(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	legacy := filepath.Join(store.root, "evicting")
	os.MkdirAll(filepath.Join(legacy, "head-x"), 0o750)
	os.Chmod(legacy, 0o000)
	t.Cleanup(func() { os.Chmod(legacy, 0o750) })
	older := head(t, store, sha1, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha2, StateReady, 2000, now.Add(-2*time.Hour))
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = sn + 1
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(older) || len(evicted) != 0 || !errors.Is(err, errTrashWaits) {
		t.Fatalf("the size rule ran past trash it cannot list (older=%v evicted=%v err=%v)", exists(older), evicted, err)
	}
}

// Trash the pass cannot measure may hold any number of bytes: the size rule waits for it, as for
// trash past its share of the budget.
func TestTrashThePassCannotMeasurePausesTheSizeRule(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	closed := filepath.Join(store.root, "indexes", deletePrefix+"x", "closed")
	os.MkdirAll(closed, 0o750)
	os.WriteFile(filepath.Join(closed, "f"), make([]byte, 5000), 0o640)
	os.Chmod(closed, 0o000) // neither deleted nor walked: its bytes cannot be counted
	t.Cleanup(func() { os.Chmod(closed, 0o750) })
	older := head(t, store, sha1, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha2, StateReady, 2000, now.Add(-2*time.Hour))
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = sn + 1
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(older) || len(evicted) != 0 || !errors.Is(err, errTrashWaits) {
		t.Fatalf("the size rule ran past trash it cannot measure (older=%v evicted=%v err=%v)", exists(older), evicted, err)
	}
}

// A file under a pending name is no head and no pass will empty it: it is reported, but it never
// makes the size rule wait.
func TestAFileUnderAPendingNameDoesNotPauseTheSizeRule(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	older := head(t, store, sha1, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha2, StateReady, 2000, now.Add(-2*time.Hour))
	name := filepath.Join(store.root, "indexes", fmt.Sprintf("%s%s-%s-%s-1", pendingPrefix, repoID(repoName), sha3,
		store.toolset.ID()))
	if err := os.WriteFile(name, make([]byte, 5000), 0o640); err != nil {
		t.Fatal(err)
	}
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = sn + 1
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if exists(older) || len(evicted) != 1 || !errors.Is(err, errNotAHead) || !exists(name) {
		t.Fatalf("a file under a pending name paused the size rule (older=%v evicted=%v err=%v)", exists(older), evicted, err)
	}
}

// An earlier version's pending entry whose head is a dangling link is kept in the trash, and the
// files beside that link still count: the link is not followed, and the entry is not skipped.
func TestFilesBesideALinkedHeadStillCount(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	entry := filepath.Join(store.root, "evicting", "pending-x")
	os.MkdirAll(entry, 0o750)
	if err := os.WriteFile(filepath.Join(entry, "left"), make([]byte, 5000), 0o640); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(t.TempDir(), "gone"), filepath.Join(entry, "head")); err != nil {
		t.Fatal(err)
	}
	kept := head(t, store, sha1, StateReady, 100, now.Add(-2*time.Hour))
	sk, _ := treeSize(context.Background(), kept)
	policy := testPolicy
	policy.MaxBytes = sk + 100 // the head fits; the 5000 bytes beside the link do not
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !errors.Is(err, errNotAHead) || !errors.Is(err, errTrashHolds) {
		t.Fatalf("the entry's bytes were not counted: %v", err)
	}
	if !exists(filepath.Join(entry, "left")) || !exists(kept) {
		t.Fatal("the entry or the head was removed")
	}
	// Over its share of the budget, those bytes make the size rule wait like any other trash.
	other := head(t, store, sha2, StateReady, 100, now.Add(-3*time.Hour))
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(other) || len(evicted) != 0 || !errors.Is(err, errTrashWaits) {
		t.Fatalf("the size rule ran past them (evicted=%v err=%v)", evicted, err)
	}
}

// A head link in an earlier version's entry is not followed when the entry is counted: the bytes it
// names are not trash, so they do not make the size rule wait.
func TestALinkedHeadIsNotFollowedWhenCounted(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	entry := filepath.Join(store.root, "evicting", "pending-x")
	os.MkdirAll(entry, 0o750)
	os.WriteFile(filepath.Join(entry, "left"), make([]byte, 10), 0o640)
	elsewhere := t.TempDir()
	if err := os.WriteFile(filepath.Join(elsewhere, "big"), make([]byte, 100000), 0o640); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(elsewhere, filepath.Join(entry, "head")); err != nil {
		t.Fatal(err)
	}
	older := head(t, store, sha1, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha2, StateReady, 2000, now.Add(-2*time.Hour))
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = sn + 1 // the entry's own 10 bytes are under the trash's share
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if exists(older) || len(evicted) != 1 || errors.Is(err, errTrashWaits) {
		t.Fatalf("the link was followed when the entry was counted (evicted=%v err=%v)", evicted, err)
	}
	if !exists(filepath.Join(elsewhere, "big")) {
		t.Fatal("what the link names was changed through it")
	}
}

// A file under a pending name never makes the size rule wait, but its bytes still show when the
// tree is over budget.
func TestAFileUnderAPendingNameStillShowsInTheBudget(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	kept := head(t, store, sha1, StateReady, 100, now.Add(-2*time.Hour))
	name := filepath.Join(store.root, "indexes", fmt.Sprintf("%s%s-%s-%s-1", pendingPrefix, repoID(repoName), sha3,
		store.toolset.ID()))
	if err := os.WriteFile(name, make([]byte, 5000), 0o640); err != nil {
		t.Fatal(err)
	}
	sk, _ := treeSize(context.Background(), kept)
	policy := testPolicy
	policy.MaxBytes = sk + 100
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !errors.Is(err, errTrashHolds) || !exists(kept) {
		t.Fatalf("the file's bytes were left out of the budget report (kept=%v err=%v)", exists(kept), err)
	}
}

// A remnant the pass cannot walk after a failed deletion is taken as the whole head, so the pass
// does not report as freed what it could not count.
func TestARemnantThatCannotBeWalkedIsNotReportedAsFreed(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	a := head(t, store, sha1, StateReady, 100, now.Add(-5*24*time.Hour))
	sub := filepath.Join(a, "sub")
	os.MkdirAll(sub, 0o750)
	os.WriteFile(filepath.Join(sub, "f"), make([]byte, 4000), 0o640)
	b := head(t, store, sha2, StateReady, 100, now.Add(-4*24*time.Hour))
	// The subdirectory turns unreadable during the pass, after the scan measured the head.
	store.beforeRename = func(dir, _ string) { os.Chmod(filepath.Join(dir, "sub"), 0o000) }
	t.Cleanup(func() {
		filepath.WalkDir(store.root, func(p string, d os.DirEntry, _ error) error {
			if d != nil && d.IsDir() {
				os.Chmod(p, 0o750)
			}
			return nil
		})
		matches, _ := filepath.Glob(filepath.Join(store.root, "indexes", "evicting-*", "sub"))
		for _, m := range matches {
			os.Chmod(m, 0o750)
		}
	})
	sb, _ := treeSize(context.Background(), b)
	policy := testPolicy
	policy.MaxAge = 0
	policy.MaxBytes = sb + 1000 // b fits; with a's 4000 unwalkable bytes the volume does not
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !errors.Is(err, errTrashHolds) {
		t.Fatalf("a remnant it could not walk was reported as freed: %v", err)
	}
	// The figure is the whole head's size from before the deletion, not a measurement: the report
	// says it is an estimate.
	if !strings.Contains(err.Error(), "an estimated") {
		t.Fatalf("an estimated overage was reported as exact: %v", err)
	}
}

// Remnants that hold almost no bytes still make the size rule wait once there are more than
// trashSlackEntries of them: deletions that keep failing would otherwise pile up one a pass.
func TestManyRemnantsPauseTheSizeRule(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	place := func(n int) {
		for i := 0; i < n; i++ {
			// An empty directory inside a read-only one: no bytes, and it cannot be removed.
			locked := filepath.Join(store.root, "indexes", fmt.Sprintf("%sx%d", deletePrefix, i), "locked")
			os.MkdirAll(filepath.Join(locked, "empty"), 0o750)
			os.Chmod(locked, 0o500)
		}
	}
	t.Cleanup(func() {
		matches, _ := filepath.Glob(filepath.Join(store.root, "indexes", deletePrefix+"*", "locked"))
		for _, m := range matches {
			os.Chmod(m, 0o750)
		}
	})
	place(trashSlackEntries)
	older := head(t, store, sha1, StateReady, 2000, now.Add(-4*time.Hour))
	middle := head(t, store, sha2, StateReady, 2000, now.Add(-3*time.Hour))
	newer := head(t, store, sha3, StateReady, 2000, now.Add(-2*time.Hour))
	sn, _ := treeSize(context.Background(), newer)
	policy := testPolicy
	policy.MaxBytes = 2*sn + 1
	// At the limit, the rule still runs.
	if evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now); exists(older) || len(evicted) != 1 {
		t.Fatalf("remnants at the limit paused the size rule (evicted=%v err=%v)", evicted, err)
	}
	// One more, and it waits.
	place(trashSlackEntries + 1)
	head(t, store, sha4, StateReady, 2000, now.Add(-time.Hour))
	evicted, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !exists(middle) || len(evicted) != 0 || !errors.Is(err, errTrashWaits) {
		t.Fatalf("the size rule ran past remnants piling up (evicted=%v err=%v)", evicted, err)
	}
}

// Trash the pass cannot list while what it can count fits: it says it cannot tell whether the tree
// fits, rather than nothing.
func TestAnUncountedTrashIsReportedEvenUnderBudget(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind root")
	}
	store := testStore(t)
	now := time.Now()
	legacy := filepath.Join(store.root, "evicting")
	os.MkdirAll(filepath.Join(legacy, "head-x"), 0o750)
	os.Chmod(legacy, 0o000)
	t.Cleanup(func() { os.Chmod(legacy, 0o750) })
	kept := head(t, store, sha1, StateReady, 100, now.Add(-2*time.Hour))
	sk, _ := treeSize(context.Background(), kept)
	policy := testPolicy
	policy.MaxBytes = sk + 1000
	_, err := store.Evict(context.Background(), policy, evictRepos(), noTips, now)
	if !errors.Is(err, errBudgetUnknown) {
		t.Fatalf("an uncounted trash under budget was not reported: %v", err)
	}
}
