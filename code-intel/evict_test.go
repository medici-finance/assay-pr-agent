package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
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
	if leftovers, _ := filepath.Glob(filepath.Join(store.root, "evicting", "*")); len(leftovers) != 0 {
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
	queued := head(t, store, sha3, StateFailed, 100, long)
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
	if _, err := store.Evict(context.Background(), testPolicy, evictRepos(), broken, now); err != nil {
		t.Fatal(err)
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
	if _, err := RefTips(context.Background(), t.TempDir(), t.TempDir()); err == nil {
		t.Fatal("a directory that is no repository reads as having no refs")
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
	queued := head(t, store, sha2, StateFailed, 10, long)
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
