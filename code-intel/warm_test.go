package main

import (
	"errors"
	"os"
	"strings"
	"testing"
	"time"
)

func warmBody(sha string) string {
	return `{"repo":"` + repoName + `","sha":"` + sha + `","warm":true}`
}

// Warming may hold half the queue at most, so a review-time request always finds room.
func TestWarmRequestsLeaveRoomForReviews(t *testing.T) {
	api, _ := testAPI(t, Allowed)
	api.cfg.MaxQueue = 4
	h := api.Handler()
	for i, want := range []int{202, 202, 429} {
		sha := strings.Repeat(string(rune('a'+i)), 40)
		if w, out := call(t, h, "POST", "/v1/index", "good", warmBody(sha)); w.Code != want {
			t.Fatalf("warm request %d: %d %v", i, w.Code, out)
		}
	}
	for i := 0; i < 2; i++ {
		sha := strings.Repeat(string(rune('d'+i)), 40)
		if w, out := call(t, h, "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha+`"}`); w.Code != 202 {
			t.Fatalf("review request %d behind warming: %d %v", i, w.Code, out)
		}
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

// Each repository's warm share is half its share of the queue.
func TestOneRepositoryCannotFillTheWarmTier(t *testing.T) {
	store := testStore(t)
	for i := 0; i < 2; i++ {
		if err := store.EnqueueWarm(repoName, strings.Repeat(string(rune('a'+i)), 40), 16, 4, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.EnqueueWarm(repoName, strings.Repeat("f", 40), 16, 4, time.Now()); !errors.Is(err, errRepoQueueFull) {
		t.Fatalf("third warm entry for one repository: %v", err)
	}
	if err := store.Enqueue(repoName, strings.Repeat("f", 40), 16, 4, time.Now()); err != nil {
		t.Fatalf("a review request for the same repository: %v", err)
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
