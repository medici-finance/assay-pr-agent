package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// stubKube answers reviews the way the API server would, from fixed fields.
type stubKube struct {
	reviewError   string
	authenticated bool
	audiences     []string
	username      string
	allowed       bool
	denied        bool
	tokenErr      error
	sarErr        error
	calls         []string
	lastSAR       subjectAccessReview
	lastTR        tokenReview
	// gate, when set, holds each review until it is closed or the review's context ends;
	// entered receives one value per review that reaches it.
	gate      chan struct{}
	entered   chan struct{}
	cancelled int  // reviews whose context ended while held
	panics    bool // a review panics
}

// stubMu guards every stubKube's fields: requests in the concurrency tests share one stub.
var stubMu sync.Mutex

func (s *stubKube) Post(ctx context.Context, path string, in, out any) error {
	stubMu.Lock()
	s.calls = append(s.calls, path)
	gate, entered, panics := s.gate, s.entered, s.panics
	stubMu.Unlock()
	if panics {
		panic("stub review")
	}
	if gate != nil && strings.HasSuffix(path, "/tokenreviews") {
		if entered != nil {
			entered <- struct{}{}
		}
		select {
		case <-gate:
		case <-ctx.Done():
			stubMu.Lock()
			s.cancelled++
			stubMu.Unlock()
			return ctx.Err()
		}
	}
	stubMu.Lock()
	defer stubMu.Unlock()
	switch v := in.(type) {
	case *tokenReview:
		s.lastTR = *v
		if s.tokenErr != nil {
			return s.tokenErr
		}
		o := out.(*tokenReview)
		o.Status.Authenticated = s.authenticated
		o.Status.Error = s.reviewError
		o.Status.Audiences = s.audiences
		o.Status.User = UserInfo{Username: s.username, UID: "uid-1", Groups: []string{"system:serviceaccounts"},
			Extra: map[string][]string{"authentication.kubernetes.io/pod-name": {"pr-agent-0"}}}
	case *subjectAccessReview:
		s.lastSAR = *v
		if s.sarErr != nil {
			return s.sarErr
		}
		o := out.(*subjectAccessReview)
		o.Status.Allowed, o.Status.Denied = s.allowed, s.denied
	}
	return nil
}

func (s *stubKube) count() int {
	stubMu.Lock()
	defer stubMu.Unlock()
	return len(s.calls)
}

const reviewer = "system:serviceaccount:pr-agent:pr-agent"

func newAuth(k *stubKube) *KubeAuthorizer {
	return &KubeAuthorizer{API: k, Audience: "code-intel", Namespace: "code-intel", Allow: 30 * time.Second,
		Deny: 5 * time.Second, MaxCached: 8}
}

func TestAuthorizeAllowsTheReviewer(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	d, who := newAuth(k).Authorize(context.Background(), "tok", "get", "github.com/o/r")
	if d != Allowed || who != reviewer {
		t.Fatalf("%v %s", d, who)
	}
	if got := k.lastTR.Spec.Audiences; len(got) != 1 || got[0] != "code-intel" || k.lastTR.Spec.Token != "tok" {
		t.Fatalf("token review spec %+v", k.lastTR.Spec)
	}
	want := resourceAttributes{Namespace: "code-intel", Verb: "get", Group: APIGroup, Resource: "indexes", Name: "github.com/o/r"}
	if k.lastSAR.Spec.ResourceAttributes != want || k.lastSAR.Spec.User != reviewer || k.lastSAR.Spec.UID != "uid-1" ||
		len(k.lastSAR.Spec.Groups) != 1 || len(k.lastSAR.Spec.Extra) != 1 {
		t.Fatalf("access review spec %+v", k.lastSAR.Spec)
	}
}

func TestAuthorizeRefusals(t *testing.T) {
	for name, c := range map[string]struct {
		kube  stubKube
		token string
		want  Decision
	}{
		"no token":          {stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}, "", Unauthenticated},
		"not authenticated": {stubKube{authenticated: false}, "tok", Unauthenticated},
		// A token for the API server's own audience (the pod's default token) is not accepted.
		"other audience":     {stubKube{authenticated: true, audiences: []string{"https://kubernetes.default.svc"}, username: reviewer, allowed: true}, "tok", Unauthenticated},
		"no audiences":       {stubKube{authenticated: true, username: reviewer, allowed: true}, "tok", Unauthenticated},
		"no user":            {stubKube{authenticated: true, audiences: []string{"code-intel"}, allowed: true}, "tok", Unauthenticated},
		"not allowed":        {stubKube{authenticated: true, audiences: []string{"code-intel"}, username: "system:serviceaccount:x:y"}, "tok", Forbidden},
		"denied":             {stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true, denied: true}, "tok", Forbidden},
		"token review down":  {stubKube{tokenErr: errors.New("HTTP 500")}, "tok", Unavailable},
		"access review down": {stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, sarErr: errors.New("timeout")}, "tok", Unavailable},
	} {
		k := c.kube
		if d, _ := newAuth(&k).Authorize(context.Background(), c.token, "get", "r"); d != c.want {
			t.Errorf("%s: got %v, want %v", name, d, c.want)
		}
	}
}

func TestAuthorizeCachesBriefly(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	now := time.Unix(1000, 0)
	a.now = func() time.Time { return now }
	a.Authorize(context.Background(), "tok", "get", "r")
	a.Authorize(context.Background(), "tok", "get", "r")
	if len(k.calls) != 2 {
		t.Fatalf("second request reviewed again: %v", k.calls)
	}
	// Another verb or repository is another question.
	a.Authorize(context.Background(), "tok", "create", "r")
	a.Authorize(context.Background(), "tok", "get", "r2")
	if len(k.calls) != 6 {
		t.Fatalf("calls %v", k.calls)
	}
	now = now.Add(31 * time.Second)
	k.allowed = false
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
		t.Fatal("an expired allow was reused")
	}
}

func TestAuthorizeDoesNotCacheOutages(t *testing.T) {
	k := &stubKube{tokenErr: errors.New("down")}
	a := newAuth(k)
	a.Authorize(context.Background(), "tok", "get", "r")
	k.tokenErr, k.authenticated, k.audiences, k.username, k.allowed = nil, true, []string{"code-intel"}, reviewer, true
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
		t.Fatal("an outage was cached")
	}
}

func TestBearer(t *testing.T) {
	for header, want := range map[string]string{"Bearer abc": "abc", "bearer  abc ": "abc", "Basic abc": "", "Bearer ": "", "": ""} {
		r := httptest.NewRequest("GET", "/", nil)
		if header != "" {
			r.Header.Set("Authorization", header)
		}
		if got := bearer(r); got != want {
			t.Errorf("%q: got %q", header, got)
		}
	}
}

func TestInClusterPostsWithTheCurrentToken(t *testing.T) {
	var seen []string
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = append(seen, r.Header.Get("Authorization"))
		if r.URL.Path != "/apis/authentication.k8s.io/v1/tokenreviews" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var tr tokenReview
		json.NewDecoder(r.Body).Decode(&tr)
		tr.Status.Authenticated = tr.Spec.Token == "caller"
		w.WriteHeader(http.StatusCreated)
		json.NewEncoder(w).Encode(tr)
	}))
	defer srv.Close()
	client := srv.Client()
	tokenFile := filepath.Join(t.TempDir(), "token")
	os.WriteFile(tokenFile, []byte("service-1\n"), 0o600)
	c := &InCluster{Host: srv.URL, TokenFile: tokenFile, Client: client}
	var tr tokenReview
	tr.Spec.Token = "caller"
	if err := c.Post(context.Background(), "/apis/authentication.k8s.io/v1/tokenreviews", &tr, &tr); err != nil {
		t.Fatal(err)
	}
	if !tr.Status.Authenticated {
		t.Fatal("answer not decoded")
	}
	os.WriteFile(tokenFile, []byte("service-2"), 0o600) // the kubelet rotated it
	if err := c.Post(context.Background(), "/apis/other", &tr, &tr); err == nil || !strings.Contains(err.Error(), "404") {
		t.Fatalf("a non-2xx answer must fail: %v", err)
	}
	if len(seen) != 2 || seen[0] != "Bearer service-1" || seen[1] != "Bearer service-2" {
		t.Fatalf("tokens sent %v", seen)
	}
}

func TestTokenReviewErrorsRefuseWithoutCaching(t *testing.T) {
	// An expired or wrong-audience token, or a failing authentication backend: the API server
	// reports it in status.error. 401, never access, and not cached.
	k := &stubKube{reviewError: "token audiences [x] is invalid for the target audiences [code-intel]"}
	a := newAuth(k)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Unauthenticated {
		t.Fatalf("got %v, want Unauthenticated", d)
	}
	k.reviewError, k.authenticated, k.audiences, k.username, k.allowed = "", true, []string{"code-intel"}, reviewer, true
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
		t.Fatalf("a refusal with an error was cached: %v", d)
	}
	// A plain "not authenticated" verdict, with no error, is a refusal and is cached.
	k2 := &stubKube{}
	a2 := newAuth(k2)
	a2.Authorize(context.Background(), "tok", "get", "r")
	a2.Authorize(context.Background(), "tok", "get", "r")
	if len(k2.calls) != 1 {
		t.Fatalf("calls %v", k2.calls)
	}
}

func TestAnExpiredAllowDoesNotShadowANewerRefusal(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	now := time.Unix(1000, 0)
	a.now = func() time.Time { return now }
	a.Authorize(context.Background(), "tok", "get", "r") // allowed, cached for 30 s
	now = now.Add(31 * time.Second)
	k.allowed = false
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
		t.Fatal(d)
	}
	calls := len(k.calls)
	// Within the refusal's 5 s, the refusal is reused: the expired allow must not hide it.
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden || len(k.calls) != calls {
		t.Fatalf("%v; reviewed again (%d calls, was %d)", d, len(k.calls), calls)
	}
}

func TestRefusedTokensDoNotFlushTheAllows(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k) // MaxCached 8
	a.Authorize(context.Background(), "good", "get", "r")
	k.allowed = false
	for i := 0; i < 20; i++ {
		a.Authorize(context.Background(), "bad"+strconv.Itoa(i), "get", "r")
	}
	k.allowed = true
	calls := len(k.calls)
	if d, _ := a.Authorize(context.Background(), "good", "get", "r"); d != Allowed || len(k.calls) != calls {
		t.Fatalf("%v; the allow was flushed (%d calls, was %d)", d, len(k.calls), calls)
	}
}

func TestAFullCacheDropsExpiredEntriesBeforeLiveAllows(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k) // MaxCached 8, allows kept 30 s
	now := time.Unix(1000, 0)
	a.now = func() time.Time { return now }
	for i := 0; i < 7; i++ {
		a.Authorize(context.Background(), "old"+strconv.Itoa(i), "get", "r")
	}
	now = now.Add(20 * time.Second)
	a.Authorize(context.Background(), "good", "get", "r") // the map is full
	now = now.Add(11 * time.Second)                       // the seven old allows have expired
	// A new allow: with the expired ones dropped there is room, so the map is not started over.
	a.Authorize(context.Background(), "new", "get", "r")
	calls := len(k.calls)
	if d, _ := a.Authorize(context.Background(), "good", "get", "r"); d != Allowed || len(k.calls) != calls {
		t.Fatalf("%v; the live allow was flushed (%d calls, was %d)", d, len(k.calls), calls)
	}
}

func TestARefusalNeverResetsACacheFullOfLiveAllows(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k) // MaxCached 8
	for i := 0; i < 8; i++ {
		a.Authorize(context.Background(), "tok"+strconv.Itoa(i), "get", "r")
	}
	k.allowed = false
	a.Authorize(context.Background(), "bad", "get", "r")
	k.allowed = true
	calls := len(k.calls)
	if d, _ := a.Authorize(context.Background(), "tok0", "get", "r"); d != Allowed || len(k.calls) != calls {
		t.Fatalf("%v; the allows were flushed (%d calls, was %d)", d, len(k.calls), calls)
	}
}

func TestConcurrentMissesShareOneReview(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true,
		gate: make(chan struct{}), entered: make(chan struct{}, 16)}
	a := newAuth(k)
	var wg sync.WaitGroup
	results := make(chan Decision, 10)
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			d, _ := a.Authorize(context.Background(), "tok", "get", "r")
			results <- d
		}()
	}
	<-k.entered
	time.Sleep(20 * time.Millisecond) // let the others arrive while the review is held
	close(k.gate)
	wg.Wait()
	close(results)
	for d := range results {
		if d != Allowed {
			t.Fatal(d)
		}
	}
	if n := k.count(); n != 2 {
		t.Fatalf("%d review calls for one key, want one token review and one access review", n)
	}
}

func TestAWaiterWhoseContextEndsReturnsWithoutCancellingTheReview(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true,
		gate: make(chan struct{}), entered: make(chan struct{}, 16)}
	a := newAuth(k)
	first, cancelFirst := context.WithCancel(context.Background())
	done := make(chan Decision, 1)
	go func() {
		d, _ := a.Authorize(first, "tok", "get", "r")
		done <- d
	}()
	<-k.entered
	// Another request waits on the same review with no deadline of its own.
	patient := make(chan Decision, 1)
	go func() {
		d, _ := a.Authorize(context.Background(), "tok", "get", "r")
		patient <- d
	}()
	waitFor(t, func() bool { return waiters(a) == 2 })
	// A third with a short deadline returns when it passes.
	short, cancelShort := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancelShort()
	start := time.Now()
	if d, _ := a.Authorize(short, "tok", "get", "r"); d != Unavailable || time.Since(start) > time.Second {
		t.Fatalf("%v after %v", d, time.Since(start))
	}
	// The request that started the review is cancelled: it returns at once.
	cancelFirst()
	select {
	case d := <-done:
		if d != Unavailable {
			t.Fatal(d)
		}
	case <-time.After(time.Second):
		t.Fatal("a cancelled request waited for the review")
	}
	// The review goes on for the one still waiting, and its answer is cached.
	close(k.gate)
	if d := <-patient; d != Allowed {
		t.Fatal(d)
	}
	calls := k.count()
	stubMu.Lock()
	cancelled := k.cancelled
	stubMu.Unlock()
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed || k.count() != calls || cancelled != 0 {
		t.Fatalf("%v; calls %d (was %d), cancelled reviews %d", d, k.count(), calls, cancelled)
	}
}

func TestAReviewNobodyWaitsForIsCancelled(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true,
		gate: make(chan struct{}), entered: make(chan struct{}, 16)}
	a := newAuth(k)
	ctx, cancel := context.WithCancel(context.Background())
	go a.Authorize(ctx, "tok", "get", "r")
	<-k.entered
	cancel()
	waitFor(t, func() bool {
		stubMu.Lock()
		defer stubMu.Unlock()
		return k.cancelled == 1
	})
	// A request after that starts a review of its own rather than joining the cancelled one.
	close(k.gate)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
		t.Fatal(d)
	}
}

func TestARequestWhoseContextHasEndedStartsNoReview(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if d, _ := a.Authorize(ctx, "tok", "get", "r"); d != Unavailable {
		t.Fatal(d)
	}
	time.Sleep(20 * time.Millisecond)
	if n := k.count(); n != 0 {
		t.Fatalf("%d review calls for a request already gone", n)
	}
}

func TestAPanickingReviewReleasesItsWaiters(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true, panics: true}
	a := newAuth(k)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Unavailable {
		t.Fatal(d)
	}
	stubMu.Lock()
	k.panics = false
	stubMu.Unlock()
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
		t.Fatal(d)
	}
}

func waitFor(t *testing.T, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(2 * time.Second); !ok(); time.Sleep(2 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("timed out")
		}
	}
}

func waiters(a *KubeAuthorizer) int {
	a.mu.Lock()
	defer a.mu.Unlock()
	n := 0
	for _, c := range a.inflight {
		n += c.waiters
	}
	return n
}

func TestRefusalsAreCachedWhenLiveAllowsFillTheirShare(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k) // MaxCached 8
	for i := 0; i < 8; i++ {
		a.Authorize(context.Background(), "tok"+strconv.Itoa(i), "get", "r")
	}
	k.allowed = false
	a.Authorize(context.Background(), "denied", "get", "r")
	calls := k.count()
	if d, _ := a.Authorize(context.Background(), "denied", "get", "r"); d != Forbidden || k.count() != calls {
		t.Fatalf("%v; the refusal was not cached (%d calls, was %d)", d, k.count(), calls)
	}
	k.allowed = true
	calls = k.count()
	if d, _ := a.Authorize(context.Background(), "tok0", "get", "r"); d != Allowed || k.count() != calls {
		t.Fatalf("%v; an allow was flushed (%d calls, was %d)", d, k.count(), calls)
	}
}

func TestAWaiterWithTimeLeftRetriesAReviewThatTimedOut(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true,
		gate: make(chan struct{}), entered: make(chan struct{}, 16)}
	a := newAuth(k)
	a.ReviewTimeout = 100 * time.Millisecond
	go func() {
		// The first review is held past its own limit; the next one is answered.
		for deadline := time.Now().Add(2 * time.Second); time.Now().Before(deadline); time.Sleep(2 * time.Millisecond) {
			stubMu.Lock()
			n := k.cancelled
			stubMu.Unlock()
			if n == 1 {
				break
			}
		}
		close(k.gate)
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if d, reason := a.Authorize(ctx, "tok", "get", "r"); d != Allowed {
		t.Fatalf("%v: %s", d, reason)
	}
}

func TestAWaiterPastItsDeadlineGetsNoSharedDecision(t *testing.T) {
	for i := 0; i < 20; i++ {
		k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true,
			gate: make(chan struct{}), entered: make(chan struct{}, 16)}
		a := newAuth(k)
		ctx, cancel := context.WithCancel(context.Background())
		t.Cleanup(func() { testHookAfterJoin = nil })
		// Between joining and waiting, the request's deadline passes and the review finishes:
		// both are ready when it waits.
		testHookAfterJoin = func() {
			cancel()
			close(k.gate)
			waitFor(t, func() bool {
				a.mu.Lock()
				defer a.mu.Unlock()
				return len(a.inflight) == 0
			})
		}
		d, _ := a.Authorize(ctx, "tok", "get", "r")
		testHookAfterJoin = nil
		if d != Unavailable {
			t.Fatalf("run %d: %v after the request's deadline", i, d)
		}
	}
}

func TestAFullRefusalShareEvictsOnlyEnoughToMakeRoom(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}
	a := newAuth(k)
	a.MaxRefused = 8
	now := time.Unix(1000, 0)
	a.now = func() time.Time { return now }
	for i := 0; i < 9; i++ {
		a.Authorize(context.Background(), "bad"+strconv.Itoa(i), "get", "r")
		now = now.Add(100 * time.Millisecond)
	}
	calls := k.count()
	for i := 1; i < 9; i++ { // only the oldest made room; the others are still cached
		if d, _ := a.Authorize(context.Background(), "bad"+strconv.Itoa(i), "get", "r"); d != Forbidden || k.count() != calls {
			t.Fatalf("bad%d: %v; reviewed again (%d calls, was %d)", i, d, k.count(), calls)
		}
	}
}

func TestNoRetryWithTooLittleTimeLeft(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true,
		gate: make(chan struct{}), entered: make(chan struct{}, 16)}
	a := newAuth(k)
	a.ReviewTimeout = 100 * time.Millisecond
	// The shared review times out with 30 ms of the request's own left: less than half of a
	// review's limit, so no second review is started that it would only abandon.
	ctx, cancel := context.WithTimeout(context.Background(), 130*time.Millisecond)
	defer cancel()
	if d, _ := a.Authorize(ctx, "tok", "get", "r"); d != Unavailable {
		t.Fatal(d)
	}
	close(k.gate)
	if n := k.count(); n != 1 {
		t.Fatalf("%d review calls, want only the one that timed out", n)
	}
}
