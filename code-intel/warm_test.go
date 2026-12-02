package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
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
	if other, _ := store.ReviewWaiting(""); !other {
		t.Fatal("no review waiting")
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

// A warm run gives the worker up as soon as a review-time request waits: it goes back to the
// queue, not counted as an attempt, and runs again after the review.
func TestAWarmRunYieldsToAWaitingReview(t *testing.T) {
	repo, sha := gitRepo(t)
	w, store := testWorker(t, repo, Tools{ScipPython: stubTool(t, "sleep")}, time.Minute)
	store.EnqueueWarm(repoName, sha, 4, 1, time.Now())
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { w.Loop(ctx, 10*time.Millisecond); close(done) }()
	defer func() { cancel(); <-done }()
	waitFor := func(what string, ok func() bool) {
		t.Helper()
		for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(10 * time.Millisecond) {
			if time.Now().After(deadline) {
				t.Fatal(what)
			}
		}
	}
	waitFor("the warm head never ran", func() bool { st, _ := store.Status(repoName, sha); return st.State == StateRunning })
	review := strings.Repeat("e", 40) // not in the checkout: the review fails fast once it runs
	store.Enqueue(repoName, review, 4, 1, time.Now())
	waitFor("the review never ran", func() bool { st, _ := store.Status(repoName, review); return st.State == StateFailed })
	waitFor("the warm head was not queued again", func() bool {
		for _, e := range store.entries() {
			if e.req.SHA == sha && e.req.Warm {
				return true
			}
		}
		return false
	})
	if st, _ := store.Status(repoName, sha); st.State == StateFailed || st.Attempts > 1 {
		t.Fatalf("the yielded warm run was counted: %+v", st)
	}
	if dirs, _ := filepath.Glob(filepath.Join(w.scratch, "job-*")); len(dirs) > 1 {
		t.Fatalf("the yielded run left its job directory: %v", dirs)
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

// A review asking for the head a warm run is indexing keeps that run going: it does not yield to
// another review, and the head is a review-time one from then on.
func TestAWarmRunAReviewAsksForDoesNotYield(t *testing.T) {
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
	if w, out := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha+`"}`); w.Code != 200 {
		t.Fatalf("%d %v", w.Code, out)
	}
	store.Enqueue(repoName, strings.Repeat("e", 40), 4, 1, time.Now())
	time.Sleep(200 * time.Millisecond)
	if st, _ := store.Status(repoName, sha); st.State != StateRunning {
		t.Fatalf("the run a review asked for gave the worker up: %+v", st)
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

// A review asking for the head being warmed promotes the run even when its entry is gone: a newer
// warm head replaced it, or a review took its place. The run then sees a review-time entry of its
// own and does not yield.
func TestAReviewPromotesARunningHeadWhoseEntryIsGone(t *testing.T) {
	for _, gone := range []string{"superseded", "taken"} {
		t.Run(gone, func(t *testing.T) {
			api, store := testAPI(t, Allowed)
			h := api.Handler()
			call(t, h, "POST", "/v1/index", "good", warmBody(sha1))
			store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateRunning, Updated: time.Now()})
			if gone == "superseded" {
				call(t, h, "POST", "/v1/index", "good", warmBody(strings.Repeat("b", 40)))
			} else {
				os.Remove(store.queuePath(repoName, sha1))
			}
			if _, err := os.Stat(store.queuePath(repoName, sha1)); err == nil {
				t.Fatal("the entry is still there")
			}
			if w, out := call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`); w.Code != 200 ||
				out["state"] != StateRunning {
				t.Fatalf("%d %v", w.Code, out)
			}
			if _, promoted := store.ReviewWaiting(store.queuePath(repoName, sha1)); !promoted {
				t.Fatal("the running head was not promoted: another review would preempt it")
			}
		})
	}
}

// A head the worker finished after the review read it running is not queued again: the worker
// removes its entry after writing its status, so the status is read again under the queue lock.
func TestPromotingARunNeverQueuesAFinishedHead(t *testing.T) {
	store := testStore(t)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Attempts: 1, Updated: time.Now()})
	if err := store.PromoteRunning(repoName, sha1, 8, 1, time.Now()); err != nil {
		t.Fatal(err)
	}
	if e := store.entries(); len(e) != 0 {
		t.Fatalf("a failed head was queued again past its retry wait: %+v", e)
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

// A yielded warm run whose entry a review took the place of is queued again behind the reviews,
// unless a newer warm head of the repository supersedes it or the queue has no room for it.
func TestAYieldedRunWhoseEntryWasDisplacedRunsLater(t *testing.T) {
	store := testStore(t)
	req := Request{Repo: repoName, SHA: sha1, Requested: time.Now(), Warm: true}
	path := store.queuePath(repoName, sha1)
	store.Restore(req, path, 8, 1)
	if e := store.entries(); len(e) != 1 || !e[0].req.Warm || e[0].req.SHA != sha1 {
		t.Fatalf("%+v", e)
	}
	os.Remove(path)
	store.EnqueueWarm(repoName, strings.Repeat("b", 40), 8, 1, time.Now())
	store.Restore(req, path, 8, 1)
	if e := store.entries(); len(e) != 1 || e[0].req.SHA == sha1 {
		t.Fatalf("a superseded head came back: %+v", e)
	}
}

// Restore never fills the queue past its limit: the warm head is dropped instead.
func TestRestoreRespectsTheQueueLimit(t *testing.T) {
	store := testStore(t)
	for _, sha := range []string{"b", "c"} {
		if err := store.Enqueue("other", strings.Repeat(sha, 40), 2, 1, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	store.Restore(Request{Repo: repoName, SHA: sha1, Requested: time.Now(), Warm: true}, store.queuePath(repoName, sha1), 2, 1)
	if e := store.entries(); len(e) != 2 {
		t.Fatalf("the queue holds %d entries past its limit of 2", len(e))
	}
	// Nor the repository's share: two of eight for each of four repositories.
	store = testStore(t)
	for _, sha := range []string{"b", "c"} {
		if err := store.Enqueue(repoName, strings.Repeat(sha, 40), 8, 4, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	store.Restore(Request{Repo: repoName, SHA: sha1, Requested: time.Now(), Warm: true}, store.queuePath(repoName, sha1), 8, 4)
	if e := store.entries(); len(e) != 2 {
		t.Fatalf("the repository holds %d entries past its share of 2", len(e))
	}
}
