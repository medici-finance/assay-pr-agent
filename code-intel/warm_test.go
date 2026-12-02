package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

func warmBody(sha string) string {
	return `{"repo":"` + repoName + `","sha":"` + sha + `","warm":true}`
}

// A review-time request always finds room: a warm entry makes way for it.
func TestWarmEntriesMakeRoomForReviews(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxQueue = 2
	h := api.Handler()
	if w, out := call(t, h, "POST", "/v1/index", "good", warmBody(strings.Repeat("a", 40))); w.Code != 202 {
		t.Fatalf("warm request: %d %v", w.Code, out)
	}
	for i := 0; i < 2; i++ {
		sha := strings.Repeat(string(rune('d'+i)), 40)
		if w, out := call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha+`"}`); w.Code != 202 {
			t.Fatalf("review request %d behind warming: %d %v", i, w.Code, out)
		}
	}
	for _, e := range store.entries() {
		if e.req.Warm {
			t.Fatalf("warm entry kept in a full queue: %+v", e.req)
		}
	}
	// A warm request is refused once the queue is full of review-time ones.
	if w, _ := call(t, h, "POST", "/v1/index", "good", warmBody(strings.Repeat("f", 40))); w.Code != 429 {
		t.Fatalf("warm request into a full queue: %d", w.Code)
	}
}

// Warm entries hold half the queue at most.
func TestWarmEntriesHoldHalfTheQueue(t *testing.T) {
	store := testStore(t)
	for i, want := range []error{nil, nil, errQueueFull} {
		repo := fmt.Sprintf("github.com/o/r%d", i)
		if err := store.EnqueueWarm(repo, sha1, 4, 4, time.Now()); !errors.Is(err, want) && err != want {
			t.Fatalf("warm entry %d: %v", i, err)
		}
	}
}

// A repository's newer synced head replaces its older warm entry: the older head is superseded.
func TestAWarmEntryReplacesItsRepositorysOlderOne(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	store.EnqueueWarm(repoName, strings.Repeat("a", 40), 16, 1, now)
	store.Enqueue(repoName, strings.Repeat("b", 40), 16, 1, now)
	store.EnqueueWarm(repoName, strings.Repeat("c", 40), 16, 1, now.Add(time.Second))
	var shas []string
	for _, e := range store.entries() {
		shas = append(shas, e.req.SHA[:1])
	}
	sort.Strings(shas)
	if strings.Join(shas, "") != "bc" {
		t.Fatalf("queue %v: the superseded warm head stayed, or a review-time one went", shas)
	}
}

// The worker takes every review-time request before any warm one, whatever their age.
func TestReviewRequestsGoBeforeWarmOnes(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	store.EnqueueWarm(repoName, strings.Repeat("a", 40), 16, 2, now)
	store.EnqueueWarm("github.com/o/other", strings.Repeat("b", 40), 16, 2, now.Add(time.Second))
	store.Enqueue(repoName, strings.Repeat("c", 40), 16, 2, now.Add(2*time.Second))
	var order []string
	for {
		req, path, ok := store.Next()
		if !ok {
			break
		}
		order = append(order, req.SHA[:1])
		os.Remove(path)
	}
	if strings.Join(order, "") != "cba" && strings.Join(order, "") != "cab" {
		t.Fatalf("order %v: a warm request went before a review-time one", order)
	}
	if order[0] != "c" {
		t.Fatalf("order %v", order)
	}
}

// A review-time request for a head already queued by warming takes the head out of the warm tier.
func TestAReviewRequestPromotesAWarmEntry(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	store.EnqueueWarm(repoName, strings.Repeat("a", 40), 16, 1, now)
	store.EnqueueWarm(repoName, sha1, 16, 1, now.Add(time.Second))
	if err := store.Enqueue(repoName, sha1, 16, 1, now.Add(2*time.Second)); err != nil {
		t.Fatal(err)
	}
	req, _, ok := store.Next()
	if !ok || req.SHA != sha1 || req.Warm {
		t.Fatalf("%+v: the head a review asked for stayed behind warming", req)
	}
}

// A warm request never spends one of a failed head's attempts: only a review-time request retries it.
func TestWarmRequestsNeverRetryAFailedHead(t *testing.T) {
	api, store := testAPI(t, Allowed)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Updated: time.Now().Add(-time.Hour)})
	if w, out := call(t, api.Handler(), "POST", "/v1/index", "good", warmBody(sha1)); w.Code != 200 || out["state"] != StateFailed {
		t.Fatalf("warming requeued a failed head: %d %v", w.Code, out)
	}
	if _, _, ok := store.Next(); ok {
		t.Fatal("queued")
	}
	if w, _ := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`); w.Code != 202 {
		t.Fatalf("review request not requeued: %d", w.Code)
	}
}

// A warm entry another toolset queued stays warm when it is moved.
func TestAMovedWarmEntryStaysWarm(t *testing.T) {
	old := testStore(t)
	ts, _ := NewToolset([]Tool{{"python", "scip-python", "0.7.0"}})
	cur := &Store{root: old.root, toolset: ts}
	old.EnqueueWarm(repoName, sha1, 8, 1, time.Now())
	req, _, ok := cur.Next()
	if !ok || req.SHA != sha1 || !req.Warm {
		t.Fatalf("%+v", req)
	}
}

// Through the API too: a review asking for a head warming queued moves it ahead of the warm tier.
func TestAReviewThroughTheAPIPromotesAWarmEntry(t *testing.T) {
	api, store := testAPI(t, Allowed)
	h := api.Handler()
	call(t, h, "POST", "/v1/index", "good", warmBody(strings.Repeat("a", 40)))
	call(t, h, "POST", "/v1/index", "good", warmBody(sha1))
	if w, out := call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`); w.Code != 200 ||
		out["state"] != StateQueued {
		t.Fatalf("%d %v", w.Code, out)
	}
	if req, _, ok := store.Next(); !ok || req.SHA != sha1 || req.Warm {
		t.Fatalf("%+v", req)
	}
}

// Promotion never queues a head: an entry the worker has taken meanwhile is not written back.
func TestPromotionNeverQueuesATakenHead(t *testing.T) {
	store := testStore(t)
	if err := store.Promote(repoName, sha1); err != nil {
		t.Fatal(err)
	}
	if _, _, ok := store.Next(); ok {
		t.Fatal("promotion queued a head with no entry")
	}
}

// A warm run is never preempted: a review-time request that arrives while it runs waits for it to
// finish, as behind any running head.
func TestAWarmRunIsNeverPreempted(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "sleep")}, time.Minute)
	store.EnqueueWarm(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	defer func() { cancel(); <-done }()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if st, _ := store.Status(repoName, sha); st.State == StateRunning {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the warm head never ran")
		}
	}
	review := strings.Repeat("e", 40)
	store.Enqueue(repoName, review, 4, 1, time.Now())
	time.Sleep(300 * time.Millisecond)
	if st, _ := store.Status(repoName, sha); st.State != StateRunning {
		t.Fatalf("the warm run gave the worker up: %+v", st)
	}
	if st, _ := store.Status(repoName, review); st.State != StateQueued {
		t.Fatalf("the review ran before the warm run finished: %+v", st)
	}
}

// Warming takes no head when the index volume is short of room, or cannot be measured.
func TestWarmingStopsWhenTheIndexVolumeRunsLow(t *testing.T) {
	api, _ := testAPI(t, Allowed)
	h := api.Handler()
	for _, free := range []func() (float64, error){
		func() (float64, error) { return 0.1, nil },
		func() (float64, error) { return 0, errors.New("statfs") },
	} {
		api.free = free
		if w, _ := call(t, h, "POST", "/v1/index", "good", warmBody(sha1)); w.Code != 429 {
			t.Fatalf("warm request on a full volume: %d", w.Code)
		}
	}
	// A review-time request is not held back by it.
	if w, _ := call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`); w.Code != 202 {
		t.Fatalf("review request: %d", w.Code)
	}
	if share, err := freeShare(t.TempDir()); err != nil || share <= 0 || share > 1 {
		t.Fatalf("freeShare: %v %v", share, err)
	}
}

// A refused warm request leaves the repository's older warm entry where it was.
func TestARefusedWarmRequestKeepsTheOlderEntry(t *testing.T) {
	store := testStore(t)
	store.EnqueueWarm(repoName, strings.Repeat("a", 40), 2, 1, time.Now())
	store.Enqueue(repoName, strings.Repeat("b", 40), 2, 1, time.Now())
	store.Enqueue(repoName, strings.Repeat("c", 40), 2, 1, time.Now()) // takes the warm entry's place
	store.EnqueueWarm(repoName, strings.Repeat("d", 40), 4, 1, time.Now())
	if err := store.EnqueueWarm(repoName, strings.Repeat("e", 40), 2, 1, time.Now()); !errors.Is(err, errQueueFull) {
		t.Fatalf("warm request into a full queue: %v", err)
	}
	found := false
	for _, e := range store.entries() {
		found = found || e.req.SHA == strings.Repeat("d", 40)
	}
	if !found {
		t.Fatal("the refused request removed the older warm entry")
	}
}

// A review asking for the head a warm run is indexing finds it running, and the run goes on.
func TestAReviewFindsAWarmRunRunning(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "sleep")}, time.Minute)
	api := NewAPI(DefaultAPIConfig, store, Repos{repoName: {Name: repoName, Checkout: repo}}, fixedAuth{Allowed})
	api.logf = func(string, ...any) {}
	api.free = func() (float64, error) { return 1, nil }
	store.EnqueueWarm(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	defer func() { cancel(); <-done }()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if st, _ := store.Status(repoName, sha); st.State == StateRunning {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("never ran")
		}
	}
	if w, out := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha+`"}`); w.Code != 200 ||
		out["state"] != StateRunning {
		t.Fatalf("%d %v", w.Code, out)
	}
	store.Enqueue(repoName, strings.Repeat("e", 40), 4, 1, time.Now())
	time.Sleep(200 * time.Millisecond)
	if st, _ := store.Status(repoName, sha); st.State != StateRunning {
		t.Fatalf("the warm run gave the worker up: %+v", st)
	}
}

// A warm head is dropped, not run, when the index volume filled after it was accepted.
func TestTheWorkerDropsAWarmHeadWhenTheVolumeIsLow(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, time.Minute)
	w.free = func() (float64, error) { return 0.1, nil }
	store.EnqueueWarm(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	for deadline := time.Now().Add(5 * time.Second); len(store.entries()) > 0; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the warm entry stayed")
		}
	}
	cancel()
	<-done
	if st, _ := store.Status(repoName, sha); st.State != StatusNotIndexed {
		t.Fatalf("a warm head ran on a low volume: %+v", st)
	}
}

// A replacement warm entry is written before the one it supersedes goes: a failed write keeps it.
func TestAFailedReplacementKeepsTheOlderWarmEntry(t *testing.T) {
	store := testStore(t)
	old := strings.Repeat("a", 40)
	store.EnqueueWarm(repoName, old, 8, 1, time.Now())
	writeEntry = func(string, []byte) error { return errors.New("no inode left") }
	defer func() { writeEntry = writeAtomic }()
	if err := store.EnqueueWarm(repoName, strings.Repeat("b", 40), 8, 1, time.Now()); err == nil {
		t.Fatal("the failed write was not reported")
	}
	if _, err := os.Stat(store.queuePath(repoName, old)); err != nil {
		t.Fatalf("the older warm entry went with the failed replacement: %v", err)
	}
}

// A review asking for a head queued warm moves it ahead even when a newer warm head of the
// repository arrives at the same moment: the status is read and acted on under one lock, so the
// review either promotes the entry or, once it is superseded, queues the head itself.
func TestAReviewIsNotLostToAConcurrentWarmReplacement(t *testing.T) {
	for i := 0; i < 100; i++ {
		api, store := testAPI(t, Allowed)
		h := api.Handler()
		call(t, h, "POST", "/v1/index", "good", warmBody(sha1))
		var wg sync.WaitGroup
		wg.Add(2)
		go func() { defer wg.Done(); call(t, h, "POST", "/v1/index", "good", warmBody(strings.Repeat("b", 40))) }()
		go func() {
			defer wg.Done()
			call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
		}()
		wg.Wait()
		if st, _ := store.Status(repoName, sha1); st.State != StateQueued {
			t.Fatalf("round %d: the review's head is %s", i, st.State)
		}
	}
}

// An entry left for a head that failed after it was asked for (a promotion that rewrote it just
// as the run ended) does not run the head again: only a new request does, after failedRetry.
func TestAStaleEntryDoesNotRetryAFailedHead(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, time.Minute)
	asked := time.Now().Add(-time.Minute)
	store.Enqueue(repoName, sha, 4, 1, asked)
	store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateFailed, Attempts: 1, Updated: time.Now()})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	for deadline := time.Now().Add(5 * time.Second); len(store.entries()) > 0; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the stale entry stayed")
		}
	}
	cancel()
	<-done
	if st, _ := store.Status(repoName, sha); st.State != StateFailed || st.Attempts != 1 {
		t.Fatalf("the failed head ran again: %+v", st)
	}
}

// The entry of the head the worker is indexing is neither superseded nor taken for room: it is how
// a run the worker died in is found and marked failed.
func TestTheRunningHeadKeepsItsEntry(t *testing.T) {
	store := testStore(t)
	running := strings.Repeat("a", 40)
	store.EnqueueWarm(repoName, running, 4, 1, time.Now())
	store.WriteStatus(Status{Repo: repoName, SHA: running, State: StateRunning, Updated: time.Now()})
	if err := store.EnqueueWarm(repoName, strings.Repeat("b", 40), 4, 1, time.Now()); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(store.queuePath(repoName, running)); err != nil {
		t.Fatal("a newer warm head superseded the running one")
	}
	for _, sha := range []string{"c", "d", "e"} { // e takes the waiting warm head's place
		if err := store.Enqueue(repoName, strings.Repeat(sha, 40), 4, 1, time.Now()); err != nil {
			t.Fatalf("%s: %v", sha, err)
		}
	}
	// The running head holds no place: f fits beside it, and g finds four waiting.
	if err := store.Enqueue(repoName, strings.Repeat("f", 40), 4, 1, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := store.Enqueue(repoName, strings.Repeat("g", 40), 4, 1, time.Now()); !errors.Is(err, errQueueFull) {
		t.Fatalf("the running head's entry was taken for room: %v", err)
	}
	if _, err := os.Stat(store.queuePath(repoName, running)); err != nil {
		t.Fatal("the running head lost its entry")
	}
}

// A warm run holds no place in the queue while it runs: with a share of one, a review of another
// head of the repository is admitted, and so is a newer warm head.
func TestARunningWarmHeadHoldsNoPlace(t *testing.T) {
	store := testStore(t)
	running := strings.Repeat("a", 40)
	store.EnqueueWarm(repoName, running, 2, 2, time.Now())
	store.WriteStatus(Status{Repo: repoName, SHA: running, State: StateRunning, Updated: time.Now()})
	if err := store.EnqueueWarm(repoName, strings.Repeat("b", 40), 2, 2, time.Now()); err != nil {
		t.Fatalf("a newer warm head: %v", err)
	}
	if err := store.Enqueue(repoName, strings.Repeat("c", 40), 2, 2, time.Now()); err != nil {
		t.Fatalf("a review: %v", err) // takes the waiting warm head's place, not the running one's
	}
	if _, err := os.Stat(store.queuePath(repoName, running)); err != nil {
		t.Fatal("the running head lost its entry")
	}
}

// A warm request names the default branch's synced head. It becomes the repository's tip only
// once it is indexed: a queued, refused or failed head leaves the old tip, and its index, kept.
// A review-time request records nothing.
func TestWarmRequestsRecordTheTip(t *testing.T) {
	api, store := testAPI(t, Allowed)
	h := api.Handler()
	tipIs := func(want string, why string) {
		t.Helper()
		tip, err := store.recordedTip(repoID(repoName))
		if err != nil || len(tip) != len(want)/40 || (want != "" && !tip[want]) {
			t.Fatalf("%s: %v %v", why, tip, err)
		}
	}
	call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
	tipIs("", "a review request recorded a tip")
	call(t, h, "POST", "/v1/index", "good", warmBody(sha2))
	tipIs("", "a queued warm head became the tip")
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateReady, Updated: time.Now()})
	call(t, h, "POST", "/v1/index", "good", warmBody(sha2))
	tipIs(sha2, "an indexed warm head")
	api.free = func() (float64, error) { return 0, nil }
	call(t, h, "POST", "/v1/index", "good", warmBody(sha3))
	tipIs(sha2, "a refused warm request moved the tip")
	api.free = func() (float64, error) { return 1, nil }
	failed := strings.Repeat("f", 40)
	store.WriteStatus(Status{Repo: repoName, SHA: failed, State: StateFailed, Updated: time.Now()})
	call(t, h, "POST", "/v1/index", "good", warmBody(failed))
	tipIs(sha2, "a failed head became the tip")
	call(t, h, "POST", "/v1/index", "good", warmBody(sha3))
	tipIs(sha2, "a queued warm head became the tip")
}

// The worker moves the tip to a warm head when it has indexed it, and not before.
func TestAnIndexedWarmHeadBecomesTheTip(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, time.Minute)
	w.free = func() (float64, error) { return 1, nil }
	store.EnqueueWarm(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	for deadline := time.Now().Add(10 * time.Second); len(store.entries()) > 0; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the warm head never ran")
		}
	}
	cancel()
	<-done
	if st, _ := store.Status(repoName, sha); st.State != StateReady {
		t.Fatalf("not indexed: %+v", st)
	}
	if tip, err := store.recordedTip(repoID(repoName)); err != nil || !tip[sha] || len(tip) != 1 {
		t.Fatalf("the indexed warm head is not the tip: %v %v", tip, err)
	}
}

// A warm head that finishes after a newer tip was recorded (a warm request for a head already
// indexed) leaves that tip: the older head does not take it back.
func TestAFinishedWarmHeadDoesNotReplaceANewerTip(t *testing.T) {
	store := testStore(t)
	asked := time.Now().Add(-time.Minute)
	if err := store.RecordTip(repoName, sha2); err != nil {
		t.Fatal(err)
	}
	if err := store.recordTipAskedAt(repoName, sha1, asked); err != nil {
		t.Fatal(err)
	}
	if tip, err := store.recordedTip(repoID(repoName)); err != nil || !tip[sha2] || len(tip) != 1 {
		t.Fatalf("an older warm head replaced the newer tip: %v %v", tip, err)
	}
	if err := store.recordTipAskedAt(repoName, sha1, time.Now().Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	if tip, err := store.recordedTip(repoID(repoName)); err != nil || !tip[sha1] {
		t.Fatalf("a head asked for after the tip was recorded did not move it: %v %v", tip, err)
	}
}
