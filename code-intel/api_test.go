package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	repoName = "github.com/o/r"
	sha1     = "0123456789abcdef0123456789abcdef01234567"
)

// fixedAuth allows the token "good" only.
type fixedAuth struct{ decision Decision }

func (f fixedAuth) Authorize(_ context.Context, token, _, _ string) (Decision, string) {
	if f.decision != Allowed {
		return f.decision, "stub"
	}
	if token != "good" {
		return Unauthenticated, "stub"
	}
	return Allowed, "stub"
}

func testStore(t *testing.T) *Store {
	t.Helper()
	ts, err := NewToolset([]Tool{{"python", "scip-python", "0.6.8"}})
	if err != nil {
		t.Fatal(err)
	}
	return &Store{root: t.TempDir(), toolset: ts}
}

func testAPI(t *testing.T, d Decision) (*API, *Store) {
	store := testStore(t)
	api := NewAPI(DefaultAPIConfig, store, Repos{repoName: {Name: repoName, Checkout: "/repos/r"}}, fixedAuth{d})
	api.logf = func(string, ...any) {}
	api.free = func() (float64, error) { return 1, nil } // the test machine's disk is not the index volume
	return api, store
}

func call(t *testing.T, h http.Handler, method, path, token, body string) (*httptest.ResponseRecorder, map[string]any) {
	t.Helper()
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	var out map[string]any
	json.Unmarshal(w.Body.Bytes(), &out)
	return w, out
}

// ready writes a ready head with the demo index.
func ready(t *testing.T, store *Store) {
	t.Helper()
	dir := store.HeadDir(repoName, sha1)
	os.MkdirAll(dir, 0o750)
	if err := os.WriteFile(filepath.Join(dir, "python.scip"), demoIndex(true), 0o640); err != nil {
		t.Fatal(err)
	}
	err := store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now(),
		Indexers: []IndexerRun{{Language: "python", State: "ok", File: "python.scip"},
			// A failed run's leftover file is never read.
			{Language: "typescript", State: "failed", File: "../../escape.scip"}}})
	if err != nil {
		t.Fatal(err)
	}
}

func TestAPIRefusesWithoutAuthorization(t *testing.T) {
	for d, code := range map[Decision]int{Unauthenticated: 401, Forbidden: 403, Unavailable: 503} {
		api, store := testAPI(t, d)
		w, _ := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
		if w.Code != code {
			t.Errorf("%v: got %d", d, w.Code)
		}
		if _, err := os.Stat(filepath.Join(store.root, "queue")); err == nil {
			t.Errorf("%v: a refused request was queued", d)
		}
		w, _ = call(t, api.Handler(), "POST", "/v1/definition", "good",
			`{"repo":"`+repoName+`","sha":"`+sha1+`","path":"a.py","line":1,"column":1}`)
		if w.Code != code {
			t.Errorf("%v query: got %d", d, w.Code)
		}
	}
	api, _ := testAPI(t, Allowed)
	if w, _ := call(t, api.Handler(), "GET", "/v1/index/"+repoName+"/"+sha1, "", ""); w.Code != 401 ||
		w.Header().Get("WWW-Authenticate") == "" {
		t.Fatalf("no token: %d", w.Code)
	}
}

func TestAPIValidatesRequests(t *testing.T) {
	api, _ := testAPI(t, Allowed)
	h := api.Handler()
	for _, c := range []struct {
		path, body string
		code       int
	}{
		{"/v1/index", `{"repo":"other","sha":"` + sha1 + `"}`, 404},
		{"/v1/index", `{"repo":"` + repoName + `","sha":"main"}`, 400},
		{"/v1/index", `{"repo":"` + repoName + `","sha":"0123456"}`, 400},
		{"/v1/index", `{"repo":"` + repoName + `","sha":"` + sha1 + `","extra":1}`, 400},
		{"/v1/definition", `{"repo":"` + repoName + `","sha":"` + sha1 + `","path":"a.py","line":1}`, 400},
		{"/v1/references", `{"repo":"` + repoName + `","sha":"` + sha1 + `","line":1,"column":1}`, 400},
		{"/v1/enclosing", `{"repo":"` + repoName + `","sha":"` + sha1 + `","symbol":"x"}`, 400},
	} {
		if w, _ := call(t, h, "POST", c.path, "good", c.body); w.Code != c.code {
			t.Errorf("%s %s: got %d, want %d", c.path, c.body, w.Code, c.code)
		}
	}
	r := httptest.NewRequest("POST", "/v1/index", strings.NewReader("{}"))
	r.Header.Set("Content-Type", "text/plain")
	r.Header.Set("Authorization", "Bearer good")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 415 {
		t.Fatalf("content type: %d", w.Code)
	}
}

func TestAPIQueuesAndReportsStatus(t *testing.T) {
	api, store := testAPI(t, Allowed)
	h := api.Handler()
	body := `{"repo":"` + repoName + `","sha":"` + sha1 + `"}`
	w, out := call(t, h, "POST", "/v1/index", "good", body)
	if w.Code != 202 || out["state"] != StateQueued {
		t.Fatalf("%d %v", w.Code, out)
	}
	w, out = call(t, h, "POST", "/v1/index", "good", body)
	if w.Code != 200 || out["state"] != StateQueued {
		t.Fatalf("repeat: %d %v", w.Code, out)
	}
	if req, _, ok := store.Next(); !ok || req.Repo != repoName || req.SHA != sha1 {
		t.Fatalf("queue %+v", req)
	}
	w, out = call(t, h, "GET", "/v1/index/"+repoName+"/"+sha1, "good", "")
	if w.Code != 200 || out["state"] != StateQueued {
		t.Fatalf("status %d %v", w.Code, out)
	}
	w, out = call(t, h, "POST", "/v1/definition", "good",
		`{"repo":"`+repoName+`","sha":"`+sha1+`","path":"pkg/app.py","line":5,"column":9}`)
	if w.Code != 200 || out["status"] != StatusNotIndexed {
		t.Fatalf("query before ready: %d %v", w.Code, out)
	}
}

func TestAPIQueueBound(t *testing.T) {
	api, _ := testAPI(t, Allowed)
	api.cfg.MaxQueue = 1
	other := strings.Repeat("b", 40)
	call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`)
	if w, _ := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+other+`"}`); w.Code != 429 {
		t.Fatalf("got %d", w.Code)
	}
}

func TestAPIAnswersQueries(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	h := api.Handler()
	w, out := call(t, h, "POST", "/v1/definition", "good",
		`{"repo":"`+repoName+`","sha":"`+sha1+`","path":"pkg/app.py","line":5,"column":9}`)
	if w.Code != 200 || out["status"] != StatusOK || out["symbol"] != symHelper || w.Header().Get("Server-Timing") == "" {
		t.Fatalf("%d %v", w.Code, out)
	}
	_, out = call(t, h, "POST", "/v1/references", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`","symbol":"`+
		symHelper+`","limit":1}`)
	if out["status"] != StatusOK || out["truncated"] != true || len(out["results"].([]any)) != 1 {
		t.Fatalf("references %v", out)
	}
	_, out = call(t, h, "POST", "/v1/enclosing", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`","path":"pkg/app.py","line":6}`)
	if out["status"] != StatusOK || out["symbol"] != symMain {
		t.Fatalf("enclosing %v", out)
	}
}

func TestAPITimesOutInsteadOfGuessing(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	release := make(chan struct{})
	defer close(release)
	api.loader = func(ctx context.Context, dir string, st Status) (*Head, error) {
		<-release
		return nil, context.Canceled
	}
	api.cfg.QueryTimeout = 20 * time.Millisecond
	_, out := call(t, api.Handler(), "POST", "/v1/definition", "good",
		`{"repo":"`+repoName+`","sha":"`+sha1+`","path":"pkg/app.py","line":5,"column":9}`)
	if out["status"] != StatusTimeout || out["results"] != nil {
		t.Fatalf("%v", out)
	}
}

func TestAPIEvictsLeastRecentlyUsedHeads(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoaded = 1
	loads := 0
	api.loader = func(ctx context.Context, dir string, st Status) (*Head, error) {
		loads++
		return demoHead(t), nil
	}
	ready(t, store)
	other := strings.Repeat("c", 40)
	dir := store.HeadDir(repoName, other)
	os.MkdirAll(dir, 0o750)
	store.WriteStatus(Status{Repo: repoName, SHA: other, State: StateReady})
	for _, s := range []string{sha1, sha1, other, sha1} {
		if _, _, status, err := api.head(context.Background(), repoName, s); status != "" || err != nil {
			t.Fatal(status, err)
		}
	}
	if loads != 3 {
		t.Fatalf("loads %d, want 3", loads)
	}
}

func TestHealthAndDrain(t *testing.T) {
	api, _ := testAPI(t, Forbidden)
	if w, _ := call(t, api.Handler(), "GET", "/readyz", "", ""); w.Code != 200 {
		t.Fatal(w.Code)
	}
	api.draining.Store(true)
	if w, _ := call(t, api.Handler(), "GET", "/readyz", "", ""); w.Code != 503 {
		t.Fatal(w.Code)
	}
}

func TestDocumentsOutsideTheRepositoryAreDropped(t *testing.T) {
	// Paths are relative to the module "svc"; the repository root is one level up.
	docs := []Document{{Path: "a.py"}, {Path: "../other/b.ts"}, {Path: "/repos/x/c.go"}, {Path: "../../repos/y/d.py"},
		{Path: ""}, {Path: "e.go"}}
	var got []string
	for _, d := range inside(docs, "svc") {
		got = append(got, d.Path)
	}
	if strings.Join(got, ",") != "svc/a.py,other/b.ts,svc/e.go" {
		t.Fatalf("%v", got)
	}
}

func TestFailedHeadsAreRetriedLater(t *testing.T) {
	api, store := testAPI(t, Allowed)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Updated: time.Now()})
	body := `{"repo":"` + repoName + `","sha":"` + sha1 + `"}`
	if w, out := call(t, api.Handler(), "POST", "/v1/index", "good", body); w.Code != 200 || out["state"] != StateFailed {
		t.Fatalf("recent failure requeued: %d %v", w.Code, out)
	}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Updated: time.Now().Add(-time.Hour)})
	if w, _ := call(t, api.Handler(), "POST", "/v1/index", "good", body); w.Code != 202 {
		t.Fatalf("old failure not requeued: %d", w.Code)
	}
}

func TestFailedLanguageAnswersNotIndexed(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	st, _ := store.Status(repoName, sha1)
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:svc", State: "timeout"})
	store.WriteStatus(st)
	for file, want := range map[string]string{"svc/main.go": StatusNotIndexed, "other/main.go": StatusNotIndexed, // no run covers it
		"pkg/missing.py": StatusNotIndexed, // the indexer emitted nothing for it
		"pkg/app.py":     StatusNotFound,   // indexed; nothing at line 1, column 1
	} {
		_, out := call(t, api.Handler(), "POST", "/v1/definition", "good",
			`{"repo":"`+repoName+`","sha":"`+sha1+`","path":"`+file+`","line":1,"column":1}`)
		if out["status"] != want {
			t.Errorf("%s: %v", file, out)
		}
	}
}

func TestLoadsAreBoundedAndFailuresRemembered(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoaded = 1
	var loads atomic.Int32
	release := make(chan struct{})
	api.loader = func(ctx context.Context, dir string, st Status) (*Head, error) {
		loads.Add(1)
		<-release
		return nil, errors.New("broken")
	}
	ready(t, store)
	other := strings.Repeat("c", 40)
	os.MkdirAll(store.HeadDir(repoName, other), 0o750)
	store.WriteStatus(Status{Repo: repoName, SHA: other, State: StateReady})
	short, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	api.head(short, repoName, sha1)
	api.head(short, repoName, other) // over MaxLoaded, but the first is still loading
	api.mu.Lock()
	kept := len(api.loaded)
	api.mu.Unlock()
	if kept != 2 {
		t.Fatalf("a head still loading was evicted: %d kept", kept)
	}
	close(release)
	// Both queued loads run, one after the other, and fail.
	api.head(context.Background(), repoName, other)
	for i := 0; i < 3; i++ {
		if _, _, _, err := api.head(context.Background(), repoName, sha1); err == nil {
			t.Fatal("no error")
		}
	}
	if n := loads.Load(); n != 2 {
		t.Fatalf("%d loads: a failed load was retried at once", n)
	}
}

func TestLoadRefusesBeforeReading(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	api.cfg.MaxLoadBytes = 10
	st, _ := store.Status(repoName, sha1)
	if _, err := api.load(context.Background(), store.HeadDir(repoName, sha1), st); err == nil ||
		!strings.Contains(err.Error(), "load limit") {
		t.Fatal(err)
	}
}

func TestNoLoadStartsWhileEverySlotIsBusy(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoaded = 1
	release := make(chan struct{})
	defer close(release)
	api.loader = func(ctx context.Context, dir string, st Status) (*Head, error) {
		<-release
		return demoHead(t), nil
	}
	var shas []string
	for _, c := range "cde" {
		sha := strings.Repeat(string(c), 40)
		os.MkdirAll(store.HeadDir(repoName, sha), 0o750)
		store.WriteStatus(Status{Repo: repoName, SHA: sha, State: StateReady})
		shas = append(shas, sha)
	}
	for _, sha := range shas {
		short, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
		api.head(short, repoName, sha)
		cancel()
	}
	api.mu.Lock()
	defer api.mu.Unlock()
	if len(api.loaded) != 2 {
		t.Fatalf("%d entries held; want MaxLoaded+1", len(api.loaded))
	}
}

func TestRepeatedFailuresStand(t *testing.T) {
	api, store := testAPI(t, Allowed)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Attempts: maxAttempts,
		Updated: time.Now().Add(-time.Hour)})
	if w, _ := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`); w.Code != 200 {
		t.Fatalf("a head that failed %d times was queued again: %d", maxAttempts, w.Code)
	}
}

func TestAnswersNameFailedUnits(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store) // its typescript run failed
	_, out := call(t, api.Handler(), "POST", "/v1/references", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`","symbol":"`+symHelper+`"}`)
	if out["status"] != StatusOK || fmt.Sprint(out["incomplete"]) != "[typescript]" {
		t.Fatalf("%v", out)
	}
}

func TestReadyHeadIsNotReindexed(t *testing.T) {
	api, store := testAPI(t, Allowed)
	run := []IndexerRun{{Language: "python", State: "ok", File: "python.scip"}, {Language: "go", State: "timeout"}}
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Indexers: run, Updated: time.Now().Add(-time.Hour)})
	if w, _ := call(t, api.Handler(), "POST", "/v1/index", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`"}`); w.Code != 200 {
		t.Fatalf("a ready head was queued again: %d", w.Code)
	}
}

func TestFailedUnitsMakeNoSymbolExternal(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store) // its typescript run failed
	_, out := call(t, api.Handler(), "POST", "/v1/definition", "good", `{"repo":"`+repoName+`","sha":"`+sha1+`","symbol":"ext sym"}`)
	if out["status"] != StatusOK || out["external"] != nil {
		t.Fatalf("%v", out)
	}
}

func TestNotIndexedAnswersNameTheFailedUnits(t *testing.T) {
	api, store := testAPI(t, Allowed)
	ready(t, store)
	st, _ := store.Status(repoName, sha1)
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:svc", State: "timeout"})
	store.WriteStatus(st)
	_, out := call(t, api.Handler(), "POST", "/v1/definition", "good",
		`{"repo":"`+repoName+`","sha":"`+sha1+`","path":"svc/main.go","line":1,"column":1}`)
	if out["status"] != StatusNotIndexed || fmt.Sprint(out["incomplete"]) != "[typescript go:svc]" {
		t.Fatalf("%v", out)
	}
}
