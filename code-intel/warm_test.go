package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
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

// queued reads the queue entry of a head.
func queued(t *testing.T, store *Store, sha string) (Request, bool) {
	t.Helper()
	b, err := os.ReadFile(store.queuePath(repoName, sha))
	if err != nil {
		return Request{}, false
	}
	var r Request
	if err := json.Unmarshal(b, &r); err != nil {
		t.Fatal(err)
	}
	return r, true
}

// A warm request names the default branch's synced head. The API never writes the tip: the head's
// queue entry carries the request's sequence number, apart from its priority, for the worker to
// record once the head is indexed. A review-time request carries none.
func TestWarmRequestsCarryTheTipToTheWorker(t *testing.T) {
	api, store := testAPI(t, Allowed)
	h := api.Handler()
	call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
	if r, ok := queued(t, store, sha1); !ok || r.Tip != 0 || r.Warm {
		t.Fatalf("a review request: %+v %v", r, ok)
	}
	// Named by a warm request while queued for a review: the API leaves the entry as it is, and
	// notes the tip apart from it.
	call(t, h, "POST", "/v1/index", "good", warmBody(sha1))
	if r, ok := queued(t, store, sha1); !ok || r.Tip != 0 || r.Warm {
		t.Fatalf("a warm request rewrote a queued entry: %+v %v", r, ok)
	}
	if n := noted(t, store); len(n) != 1 || n[0].SHA != sha1 {
		t.Fatalf("noted: %+v", n)
	}
	// A warm entry promoted by a review keeps its tip.
	call(t, h, "POST", "/v1/index", "good", warmBody(sha2))
	call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha2+`"}`)
	second, ok := queued(t, store, sha2)
	if !ok || second.Warm || second.Tip == 0 {
		t.Fatalf("a promoted warm entry: %+v %v", second, ok)
	}
	// A head already indexed is not queued: its tip is noted, with a newer sequence still. The
	// older note, for another head, stays until a newer tip is recorded.
	store.WriteStatus(Status{Repo: repoName, SHA: sha3, State: StateReady, Updated: time.Now()})
	if w, _ := call(t, h, "POST", "/v1/index", "good", warmBody(sha3)); w.Code != 200 {
		t.Fatalf("%d", w.Code)
	}
	if third, ok := queued(t, store, sha3); ok {
		t.Fatalf("a warm request for an indexed head queued it: %+v", third)
	}
	if n := noted(t, store); len(n) != 2 || n[1].SHA != sha3 || n[1].Tip <= second.Tip || n[0].SHA != sha1 {
		t.Fatalf("noted: %+v", n)
	}
	if _, err := os.Stat(store.tipsDir()); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the API wrote a tip: %v", err)
	}
}

// A warm request retries a failed head after failedRetry only when its failure spent no attempt.
func TestAWarmRequestRetriesOnlyAnUnavailableFailure(t *testing.T) {
	api, store := testAPI(t, Allowed)
	h := api.Handler()
	long := time.Now().Add(-2 * failedRetry)
	for _, tc := range []struct {
		st   Status
		code int
	}{
		{Status{SHA: sha1, Unavailable: true, Updated: long}, 202},
		{Status{SHA: sha2, Unavailable: true, Updated: time.Now()}, 200},
		{Status{SHA: sha3, Attempts: 1, Updated: long}, 200},
	} {
		tc.st.Repo, tc.st.State = repoName, StateFailed
		store.WriteStatus(tc.st)
		if w, _ := call(t, h, "POST", "/v1/index", "good", warmBody(tc.st.SHA)); w.Code != tc.code {
			t.Fatalf("%+v: %d, want %d", tc.st, w.Code, tc.code)
		}
	}
}

// The worker records the tip when it has indexed a head a warm request named, and when it finds
// a head so named already indexed; the sequence decides between them, not the order.
func TestTheWorkerRecordsTheTip(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, time.Minute)
	w.free = func() (float64, error) { return 1, nil }
	run := func() {
		t.Helper()
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan struct{})
		go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
		for deadline := time.Now().Add(10 * time.Second); len(store.entries()) > 0; time.Sleep(10 * time.Millisecond) {
			if time.Now().After(deadline) {
				t.Fatal("the entry stayed")
			}
		}
		cancel()
		<-done
	}
	// Promoted before it ran: the tip is kept apart from the priority.
	store.EnqueueTip(repoName, sha, 5, 4, 1, time.Now())
	store.Promote(repoName, sha)
	run()
	if st, _ := store.Status(repoName, sha); st.State != StateReady {
		t.Fatalf("not indexed: %+v", st)
	}
	if tip, err := store.recordedTip(repoID(repoName)); err != nil || !tip[sha] {
		t.Fatalf("the indexed head is not the tip: %v %v", tip, err)
	}
	// Another head is the tip by a newer request; an entry for this one with an older sequence
	// does not take it back, one with a newer sequence does.
	if err := store.RecordTip(repoName, sha1, 10); err != nil {
		t.Fatal(err)
	}
	store.EnqueueTip(repoName, sha, 7, 4, 1, time.Now())
	run()
	if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha1] {
		t.Fatalf("an older request took the tip back: %v", tip)
	}
	store.EnqueueTip(repoName, sha, 11, 4, 1, time.Now())
	run()
	if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha] {
		t.Fatalf("a newer request for an indexed head did not move the tip: %v", tip)
	}
}

// Sequence numbers come from the clock, but never fall below the recorded tip's: a clock set back,
// or an API restarted on a node behind, does not leave every new warm request ignored.
func TestATipSequenceStaysAboveTheRecordedOne(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ahead := time.Now().Add(time.Hour).UnixNano()
	if err := store.RecordTip(repoName, sha1, ahead); err != nil {
		t.Fatal(err)
	}
	call(t, api.Handler(), "POST", "/v1/index", "good", warmBody(sha2))
	if r, ok := queued(t, store, sha2); !ok || r.Tip <= ahead {
		t.Fatalf("%+v %v", r, ok)
	}
}

// noted lists the tip intents the API noted, in sequence order.
func noted(t *testing.T, store *Store) []tipIntent {
	t.Helper()
	paths, _ := filepath.Glob(filepath.Join(store.tipIntentsDir(), "*.json"))
	var out []tipIntent
	for _, p := range paths {
		b, err := os.ReadFile(p)
		if err != nil {
			t.Fatal(err)
		}
		var in tipIntent
		if err := json.Unmarshal(b, &in); err != nil {
			t.Fatal(err)
		}
		out = append(out, in)
	}
	return out
}

// finish stands in for the worker's run of a queued head: indexed, its entry's tip recorded and
// its entry gone, then the noted tips applied, as the worker's next pass does.
func finish(t *testing.T, store *Store, sha string) {
	t.Helper()
	r, ok := queued(t, store, sha)
	if !ok {
		t.Fatalf("%s is not queued", sha)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	if r.Tip > 0 {
		if err := store.RecordTip(repoName, sha, r.Tip); err != nil {
			t.Fatal(err)
		}
	}
	os.Remove(store.queuePath(repoName, sha))
	store.ApplyTipIntents(time.Now())
}

// The newest warm request decides the tip, also when its head is already queued or running for
// an older warm request or for a review: the API notes its number apart from the entry, and the
// worker applies it once the head is indexed.
func TestTheNewestWarmRequestKeepsTheTipOfAnActiveHead(t *testing.T) {
	t.Run("the branch returns to a head still queued", func(t *testing.T) {
		api, store := testAPI(t, Allowed)
		h := api.Handler()
		call(t, h, "POST", "/v1/index", "good", warmBody(sha1))                             // A, warm
		call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`) // a review promotes A
		call(t, h, "POST", "/v1/index", "good", warmBody(sha2))                             // B, warm
		call(t, h, "POST", "/v1/index", "good", warmBody(sha1))                             // back to A
		finish(t, store, sha1)
		finish(t, store, sha2)
		if tip, err := store.recordedTip(repoID(repoName)); err != nil || !tip[sha1] {
			t.Fatalf("the head of the newest warm request is not the tip: %v %v", tip, err)
		}
	})
	t.Run("a warm request for a head a review queued", func(t *testing.T) {
		api, store := testAPI(t, Allowed)
		h := api.Handler()
		store.RecordTip(repoName, sha3, 1) // the previous tip
		call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
		store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateRunning, Updated: time.Now()})
		call(t, h, "POST", "/v1/index", "good", warmBody(sha1))
		if r, _ := queued(t, store, sha1); r.Tip != 0 || r.Warm {
			t.Fatalf("the API rewrote the entry: %+v", r)
		}
		// Not indexed yet: the note waits.
		store.ApplyTipIntents(time.Now())
		if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha3] {
			t.Fatalf("a head not yet indexed took the tip: %v", tip)
		}
		finish(t, store, sha1)
		if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha1] {
			t.Fatalf("the warm request's head is not the tip: %v", tip)
		}
		if n := noted(t, store); len(n) != 0 {
			t.Fatalf("an applied note stayed: %+v", n)
		}
	})
}

// A note whose head is never indexed (it failed, or its entry was lost) goes after a day, and an
// unreadable one at once.
func TestANoteThatWaitsTooLongGoes(t *testing.T) {
	_, store := testAPI(t, Allowed)
	if err := store.NoteTip(repoName, sha1, 5, 64); err != nil {
		t.Fatal(err)
	}
	junk := filepath.Join(store.tipIntentsDir(), "junk.json")
	os.WriteFile(junk, []byte("{"), 0o640)
	store.ApplyTipIntents(time.Now())
	if n := noted(t, store); len(n) != 1 {
		t.Fatalf("noted: %+v", n)
	}
	store.ApplyTipIntents(time.Now().Add(tipIntentMaxAge + time.Minute))
	if paths, _ := filepath.Glob(filepath.Join(store.tipIntentsDir(), "*")); len(paths) != 0 {
		t.Fatalf("left: %v", paths)
	}
}

// A note whose head's status cannot be read keeps waiting, however old: the head may still be
// queued or running.
func TestANoteWaitsWhileItsHeadsStatusCannotBeRead(t *testing.T) {
	_, store := testAPI(t, Allowed)
	if err := store.NoteTip(repoName, sha1, 5, 64); err != nil {
		t.Fatal(err)
	}
	os.MkdirAll(filepath.Join(store.HeadDir(repoName, sha1), "status.json"), 0o750) // unreadable as a file
	if _, err := store.Status(repoName, sha1); err == nil {
		t.Fatal("the status was read")
	}
	store.ApplyTipIntents(time.Now().Add(tipIntentMaxAge + time.Minute))
	if n := noted(t, store); len(n) != 1 {
		t.Fatalf("noted: %+v", n)
	}
}

// A store root whose name holds pattern characters is listed as it is: its notes are seen and
// applied.
func TestNotesUnderARootWithPatternCharactersAreApplied(t *testing.T) {
	store := testStore(t)
	store.root = filepath.Join(store.root, "data[1]")
	if err := store.NoteTip(repoName, sha1, 5, 64); err != nil {
		t.Fatal(err)
	}
	if n := store.NotedSeq(repoName); n != 5 {
		t.Fatalf("noted sequence: %d", n)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now()})
	store.ApplyTipIntents(time.Now())
	if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha1] {
		t.Fatalf("the note was not applied: %v", tip)
	}
}

// Pending notes are bounded as the queue is: at the bound a note for a new head is refused, as a
// full queue refuses an entry, while one for a head that already has a note replaces it in place.
func TestANoteBeyondTheBoundIsRefused(t *testing.T) {
	store := testStore(t)
	has := func(sha string) bool {
		for _, in := range noted(t, store) {
			if in.SHA == sha {
				return true
			}
		}
		return false
	}
	for _, sha := range []string{sha1, sha2, sha3} {
		store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	}
	for i, sha := range []string{sha1, sha2} {
		if err := store.NoteTip(repoName, sha, int64(i+1), 2); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.NoteTip(repoName, sha3, 3, 2); !errors.Is(err, errQueueFull) {
		t.Fatalf("a note past the bound: %v", err)
	}
	if n := noted(t, store); len(n) != 2 || has(sha3) || !has(sha1) || !has(sha2) {
		t.Fatalf("noted: %+v", n)
	}
	if err := store.NoteTip(repoName, sha1, 4, 2); err != nil {
		t.Fatalf("a head's newer note at the bound: %v", err)
	}
	if n := noted(t, store); len(n) != 2 || n[0].Tip+n[1].Tip != 4+2 {
		t.Fatalf("noted: %+v", n)
	}
}

// Every note on disk holds a place under the bound, counted as it is. A failed head's note
// may count again once a review queues the head: with a bound of one it refuses another head's
// note, before and after the head is queued again, and the place is free once the worker has
// recorded the tip and dropped the note.
func TestAFailedHeadsNoteHoldsItsPlace(t *testing.T) {
	store := testStore(t)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha1, 1, 1); err != nil {
		t.Fatal(err)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Attempts: 1, Updated: time.Now()})
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateReady, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha2, 2, 1); !errors.Is(err, errQueueFull) {
		t.Fatalf("a failed head's note held no place: %v", err)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateQueued, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha2, 2, 1); !errors.Is(err, errQueueFull) {
		t.Fatalf("a queued head's note counted beside another: %v", err)
	}
	if n := noted(t, store); len(n) != 1 || n[0].SHA != sha1 { // the refused note was not written
		t.Fatalf("notes: %+v", n)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now()})
	store.ApplyTipIntents(time.Now()) // the worker records sha1's tip and drops its note
	if err := store.NoteTip(repoName, sha2, 3, 1); err != nil {
		t.Fatalf("a place was not freed with the note: %v", err)
	}
	if n := noted(t, store); len(n) != 1 || n[0].SHA != sha2 {
		t.Fatalf("notes: %+v", n)
	}
}

// Under the bound too, a head's newer note goes in its older one's place: one head holds one
// note, however many warm requests name it before the worker's pass.
func TestANoteReplacesItsHeadsOlderOneUnderTheBound(t *testing.T) {
	store := testStore(t)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateQueued, Updated: time.Now()})
	for seq := int64(1); seq <= 4; seq++ {
		if err := store.NoteTip(repoName, sha1, seq, 10); err != nil {
			t.Fatal(err)
		}
	}
	if n := noted(t, store); len(n) != 1 || n[0].Tip != 4 {
		t.Fatalf("notes: %+v", n)
	}
}

// Warm requests are served at the same time: two that arrive with one place left do not each
// take it. The count of the pending notes and the write are one step under a lock, as the
// queue's count and its write are.
func TestNotesWrittenTogetherStayWithinTheBound(t *testing.T) {
	store := testStore(t)
	for _, sha := range []string{sha1, sha2, sha3, sha4} {
		store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	}
	const limit = 3
	for _, sha := range []string{sha1, sha2} {
		if err := store.NoteTip(repoName, sha, 1, limit); err != nil {
			t.Fatal(err)
		}
	}
	// The third has passed the count and is about to write when the fourth arrives.
	entered, release := make(chan struct{}), make(chan struct{})
	store.betweenNoteSteps = func() { close(entered); <-release }
	third := make(chan error, 1)
	go func() { third <- store.NoteTip(repoName, sha3, 1, limit) }()
	<-entered
	store.betweenNoteSteps = nil
	fourth := make(chan error, 1)
	go func() { fourth <- store.NoteTip(repoName, sha4, 1, limit) }()
	close(release)
	if err := <-third; err != nil {
		t.Fatalf("the third note was refused: %v", err)
	}
	if err := <-fourth; !errors.Is(err, errQueueFull) {
		t.Fatalf("a fourth note took the third's place: %v", err)
	}
	if n := noted(t, store); len(n) != limit {
		t.Fatalf("%d notes under a bound of %d", len(n), limit)
	}
}

// A note a newer tip has passed holds its place until the worker's pass drops it: a head's
// newer note goes in its place (the count on disk does not grow), another head's waits.
func TestAPassedNoteHoldsItsPlaceUntilTheWorkerDropsIt(t *testing.T) {
	store := testStore(t)
	for _, sha := range []string{sha1, sha2} {
		store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	}
	if err := store.NoteTip(repoName, sha1, 5, 1); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordTip(repoName, sha1, 5); err != nil { // applied; the note not yet removed
		t.Fatal(err)
	}
	if err := store.NoteTip(repoName, sha2, 6, 1); !errors.Is(err, errQueueFull) {
		t.Fatalf("an applied note still on disk held no place: %v", err)
	}
	if err := store.NoteTip(repoName, sha1, 7, 1); err != nil {
		t.Fatalf("a head's newer note in its older one's place: %v", err)
	}
	if n := noted(t, store); len(n) != 1 || n[0].Tip != 7 {
		t.Fatalf("notes: %+v", n)
	}
	store.ApplyTipIntents(time.Now()) // the worker records 7 and drops the note
	if err := store.NoteTip(repoName, sha2, 8, 1); err != nil {
		t.Fatalf("the dropped note's place was not free: %v", err)
	}
}

// A warm request whose tip note is refused at the bound is answered as refused, not 200: the
// caller is not told the tip was taken when it was not.
func TestARefusedTipNoteIsReported(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxQueue = 1
	for _, sha := range []string{sha1, sha2} {
		store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	}
	if rec, _ := call(t, api.Handler(), "POST", "/v1/index", "good", warmBody(sha1)); rec.Code != 200 {
		t.Fatalf("first: %d", rec.Code)
	}
	if rec, _ := call(t, api.Handler(), "POST", "/v1/index", "good", warmBody(sha2)); rec.Code != 429 {
		t.Fatalf("a refused tip note was answered %d", rec.Code)
	}
}

// A warm request for the head that is the recorded tip asks for nothing new: its note would
// only carry the request's number. While the bound is full of notes the worker has yet to drop,
// it is answered 200 with the tip's status, its note unwritten, where any other head's request is
// refused (429): its note is what would make it the tip.
func TestAWarmRequestForTheRecordedTipIsNotRefusedOverNotes(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxQueue = 1
	h := api.Handler()
	for _, sha := range []string{sha1, sha2, sha3} {
		store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	}
	// The one place is held by a note the recorded tip has passed, which the worker has not yet
	// dropped; the tip's head has no note of its own.
	if err := store.NoteTip(repoName, sha2, 5, 1); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordTip(repoName, sha1, 10); err != nil {
		t.Fatal(err)
	}
	rec, out := call(t, h, "POST", "/v1/index", "good", warmBody(sha1))
	if rec.Code != 200 || out["state"] != StateReady {
		t.Fatalf("a warm request for the recorded tip was answered %d %v", rec.Code, out)
	}
	if rec, _ := call(t, h, "POST", "/v1/index", "good", warmBody(sha3)); rec.Code != 429 {
		t.Fatalf("a warm request for a head with no recorded tip was answered %d", rec.Code)
	}
	if n := noted(t, store); len(n) != 1 || n[0].SHA != sha2 {
		t.Fatalf("notes: %+v", n)
	}
	// Once the worker has dropped the passed note, the other head's note is written.
	store.ApplyTipIntents(time.Now())
	if rec, _ := call(t, h, "POST", "/v1/index", "good", warmBody(sha3)); rec.Code != 200 {
		t.Fatalf("a warm request with room in the bound: %d", rec.Code)
	}
	if n := noted(t, store); len(n) != 1 || n[0].SHA != sha3 {
		t.Fatalf("notes: %+v", n)
	}
}

// A note whose head's status stays unreadable does not wait for ever: past a week it goes.
func TestANoteWhoseStatusStaysUnreadableGoesInTheEnd(t *testing.T) {
	_, store := testAPI(t, Allowed)
	if err := store.NoteTip(repoName, sha1, 5, 0); err != nil {
		t.Fatal(err)
	}
	os.MkdirAll(filepath.Join(store.HeadDir(repoName, sha1), "status.json"), 0o750) // unreadable as a file
	store.ApplyTipIntents(time.Now().Add(7*tipIntentMaxAge + time.Minute))
	if n := noted(t, store); len(n) != 0 {
		t.Fatalf("noted: %+v", n)
	}
}

// The worker applies the noted tips between requests.
func TestTheWorkerAppliesNotedTips(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "ok")}, time.Minute)
	store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha, 5, 64); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	defer func() { cancel(); <-done }()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if tip, _ := store.recordedTip(repoID(repoName)); tip[sha] {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("the noted tip was not recorded")
		}
	}
}

// A note waits as long as its head is queued or running; an old one whose head is neither goes.
func TestANoteWaitsForItsQueuedHead(t *testing.T) {
	_, store := testAPI(t, Allowed)
	store.Enqueue(repoName, sha1, 4, 1, time.Now())
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateQueued, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha1, 5, 64); err != nil {
		t.Fatal(err)
	}
	store.ApplyTipIntents(time.Now().Add(2 * tipIntentMaxAge))
	if n := noted(t, store); len(n) != 1 {
		t.Fatalf("a note of a queued head went: %+v", n)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Updated: time.Now()})
	os.Remove(store.queuePath(repoName, sha1))
	store.ApplyTipIntents(time.Now().Add(2 * tipIntentMaxAge))
	if n := noted(t, store); len(n) != 0 {
		t.Fatalf("an old note of a failed head stayed: %+v", n)
	}
}

// A pending note numbered ahead of the clock (an API restarted with its clock behind) does not
// outrank the next warm request: that one is numbered above it, and its head becomes the tip.
func TestATipSequenceStaysAboveAPendingNote(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ahead := time.Now().Add(time.Hour).UnixNano()
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now()})
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateReady, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha1, ahead, 64); err != nil {
		t.Fatal(err)
	}
	call(t, api.Handler(), "POST", "/v1/index", "good", warmBody(sha2))
	n := noted(t, store)
	if len(n) != 2 || n[1].SHA != sha2 || n[1].Tip <= ahead {
		t.Fatalf("noted: %+v", n)
	}
	store.ApplyTipIntents(time.Now())
	if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha2] {
		t.Fatalf("the newest warm request's head is not the tip: %v", tip)
	}
}

// A note for a newer head does not take an older indexed head's note with it: if the newer head
// is never indexed, the older one still becomes the tip. Once a newer tip is recorded, an older
// note that waits for its head goes.
func TestANewerNoteLeavesAnOlderHeadsNote(t *testing.T) {
	api, store := testAPI(t, Allowed)
	h := api.Handler()
	store.RecordTip(repoName, sha3, 1) // the previous tip
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now()})
	call(t, h, "POST", "/v1/index", "good", warmBody(sha1)) // A, indexed: noted
	call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha2+`"}`)
	call(t, h, "POST", "/v1/index", "good", warmBody(sha2)) // B, queued for a review: noted
	// B fails before the worker's next pass.
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateFailed, Attempts: 3, Updated: time.Now()})
	os.Remove(store.queuePath(repoName, sha2))
	store.ApplyTipIntents(time.Now())
	if tip, _ := store.recordedTip(repoID(repoName)); !tip[sha1] {
		t.Fatalf("the indexed head lost its tip to a newer note: %v", tip)
	}
	// A note older than the recorded tip goes, even while its head waits.
	if err := store.NoteTip(repoName, sha2, 1, 64); err != nil {
		t.Fatal(err)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateRunning, Updated: time.Now()})
	store.ApplyTipIntents(time.Now())
	for _, n := range noted(t, store) {
		if n.Tip <= store.TipSeq(repoName) {
			t.Fatalf("a note below the recorded tip stayed: %+v", n)
		}
	}
}

// A note the worker applies while a warm request is being numbered is seen by one of the two
// reads: the request is numbered above it, so it is not ignored.
func TestATipSequenceSeesANoteAppliedMeanwhile(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ahead := time.Now().Add(time.Hour).UnixNano()
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now()})
	store.WriteStatus(Status{Repo: repoName, SHA: sha2, State: StateReady, Updated: time.Now()})
	if err := store.NoteTip(repoName, sha1, ahead, 64); err != nil {
		t.Fatal(err)
	}
	once := false
	store.betweenTipReads = func() {
		if !once {
			once = true
			store.ApplyTipIntents(time.Now()) // records sha1 at ahead, removes its note
		}
	}
	call(t, api.Handler(), "POST", "/v1/index", "good", warmBody(sha2))
	if n := noted(t, store); len(n) != 1 || n[0].SHA != sha2 || n[0].Tip <= ahead {
		t.Fatalf("noted: %+v", n)
	}
}
