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
	"sync/atomic"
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
	during        func(path string) // runs at the start of each review, standing in for a concurrent request
}

func (s *stubKube) Post(_ context.Context, path string, in, out any) error {
	s.calls = append(s.calls, path)
	if s.during != nil {
		s.during(path)
	}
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

// overlapping makes the next review pause at its SubjectAccessReview while fn runs, as requests
// that miss the cache at the same time would: what fn's requests cache is written first, the
// paused review's decision last. fn leaves the stub as the paused review is to see it.
func (s *stubKube) overlapping(fn func()) {
	s.during = func(path string) {
		if strings.Contains(path, "subjectaccessreviews") {
			s.during = nil
			fn()
		}
	}
}

// kubeFunc is a KubeAPI for the tests that run requests at the same time.
type kubeFunc func(ctx context.Context, path string, in, out any) error

func (f kubeFunc) Post(ctx context.Context, path string, in, out any) error {
	return f(ctx, path, in, out)
}

// answerByToken authenticates every token as the user "user-<token>" and allows the users of
// tokens that start with "good".
func answerByToken(in, out any) {
	switch v := in.(type) {
	case *tokenReview:
		o := out.(*tokenReview)
		o.Status.Authenticated, o.Status.Audiences = true, []string{"code-intel"}
		o.Status.User.Username = "user-" + v.Spec.Token
	case *subjectAccessReview:
		out.(*subjectAccessReview).Status.Allowed = strings.HasPrefix(v.Spec.User, "user-good")
	}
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

func TestAnExpiredAllowDoesNotFallThroughToAnOlderRefusal(t *testing.T) {
	// Allows kept for less time than refusals, and two misses around a grant: the request
	// refused before the grant writes first, the one allowed after it writes last. Once that
	// allow expires, the answer comes from a fresh review, not from the older refusal.
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	a.Allow, a.Deny = 5*time.Second, 30*time.Second
	now := time.Unix(1000, 0)
	a.now = func() time.Time { return now }
	k.during = func(path string) {
		if strings.Contains(path, "subjectaccessreviews") {
			k.during, k.allowed = nil, false
			if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
				t.Errorf("the concurrent request was %v", d)
			}
			k.allowed = true
		}
	}
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
		t.Fatal(d)
	}
	now = now.Add(6 * time.Second)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
		t.Fatalf("answered %v from the older refusal", d)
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

func TestRefusalsWrittenAfterAnOverlappingAllowDoNotReplaceIt(t *testing.T) {
	// Three misses around a grant (#250): the request allowed after the grant writes first, the
	// two refused before it write after. Each answers from its own review; the allow is what
	// stays cached, whatever the order and however many refusals follow it.
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}
	a := newAuth(k)
	k.overlapping(func() {
		k.overlapping(func() {
			k.allowed = true
			if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed {
				t.Errorf("the request after the grant was %v", d)
			}
			k.allowed = false
		})
		if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
			t.Errorf("the second request before the grant was %v", d)
		}
	})
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
		t.Fatalf("the first request before the grant was %v", d)
	}
	calls := len(k.calls)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed || len(k.calls) != calls {
		t.Fatalf("%v; an older refusal replaced the allow (%d calls, was %d)", d, len(k.calls), calls)
	}
}

func TestAnAllowWrittenAfterAnOverlappingRefusalReplacesIt(t *testing.T) {
	// The other order: the refusal is cached first, the allow last.
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	k.overlapping(func() {
		k.allowed = false
		a.Authorize(context.Background(), "tok", "get", "r")
		k.allowed = true
	})
	a.Authorize(context.Background(), "tok", "get", "r")
	calls := len(k.calls)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed || len(k.calls) != calls {
		t.Fatalf("%v; the refusal stood (%d calls, was %d)", d, len(k.calls), calls)
	}
}

func TestRefusalsAreCachedWhenLiveAllowsFillTheirCache(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k) // MaxCached 8
	for i := 0; i < 8; i++ {
		a.Authorize(context.Background(), "tok"+strconv.Itoa(i), "get", "r")
	}
	// As many refusals as allows: the room refusals have does not depend on the allows.
	k.allowed = false
	for i := 0; i < 8; i++ {
		a.Authorize(context.Background(), "bad"+strconv.Itoa(i), "get", "r")
	}
	calls := len(k.calls)
	for i := 0; i < 8; i++ {
		if d, _ := a.Authorize(context.Background(), "bad"+strconv.Itoa(i), "get", "r"); d != Forbidden || len(k.calls) != calls {
			t.Fatalf("bad%d: %v; the refusal was not cached (%d calls, was %d)", i, d, len(k.calls), calls)
		}
		if d, _ := a.Authorize(context.Background(), "tok"+strconv.Itoa(i), "get", "r"); d != Allowed || len(k.calls) != calls {
			t.Fatalf("tok%d: %v; the allow was flushed (%d calls, was %d)", i, d, len(k.calls), calls)
		}
	}
}

func TestAFullCacheDropsOnlyItsOldestEntry(t *testing.T) {
	for name, allowed := range map[string]bool{"allows": true, "refusals": false} {
		k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: allowed}
		a := newAuth(k) // MaxCached 8
		now := time.Unix(1000, 0)
		a.now = func() time.Time { return now }
		for i := 0; i < 9; i++ { // one more than fits, all still live
			a.Authorize(context.Background(), "tok"+strconv.Itoa(i), "get", "r")
			now = now.Add(100 * time.Millisecond)
		}
		calls := len(k.calls)
		for i := 1; i < 9; i++ {
			a.Authorize(context.Background(), "tok"+strconv.Itoa(i), "get", "r")
			if len(k.calls) != calls {
				t.Fatalf("%s: tok%d was reviewed again: more than the oldest entry was dropped", name, i)
			}
		}
		if a.Authorize(context.Background(), "tok0", "get", "r"); len(k.calls) == calls {
			t.Fatalf("%s: nine entries were kept where eight fit", name)
		}
	}
}

func TestMaxCachedOfZeroStillCaches(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	a.MaxCached = 0
	a.Authorize(context.Background(), "tok0", "get", "r")
	a.Authorize(context.Background(), "tok1", "get", "r")
	calls := len(k.calls)
	if a.Authorize(context.Background(), "tok0", "get", "r"); len(k.calls) != calls {
		t.Fatal("no limit set: the default was not applied")
	}
}

func TestARequestNeverWaitsOnAnotherRequestsReview(t *testing.T) {
	// Two requests miss the same key. Each runs a review of its own, held here until it is
	// released or its request's context ends. Cancelling the first request ends that request
	// at once and leaves the second one's review alone; the first one's failure is not cached.
	var reviews atomic.Int32
	entered, release := make(chan struct{}, 2), make(chan struct{})
	a := newAuth(nil)
	a.API = kubeFunc(func(ctx context.Context, _ string, in, out any) error {
		if _, ok := in.(*tokenReview); ok {
			reviews.Add(1)
			entered <- struct{}{}
			select {
			case <-release:
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		answerByToken(in, out)
		return nil
	})
	request := func(ctx context.Context) chan Decision {
		done := make(chan Decision, 1)
		go func() {
			d, _ := a.Authorize(ctx, "good", "get", "r")
			done <- d
		}()
		select {
		case <-entered:
		case <-time.After(2 * time.Second):
			t.Fatal("the request started no review of its own")
		}
		return done
	}
	answer := func(done chan Decision, want Decision) {
		t.Helper()
		select {
		case d := <-done:
			if d != want {
				t.Fatalf("got %v, want %v", d, want)
			}
		case <-time.After(2 * time.Second):
			t.Fatalf("no answer, want %v", want)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	first := request(ctx)
	second := request(context.Background())
	cancel()
	answer(first, Unavailable)
	select {
	case d := <-second:
		t.Fatalf("the second request answered %v when the first was cancelled", d)
	case <-time.After(20 * time.Millisecond):
	}
	close(release)
	answer(second, Allowed)
	if d, _ := a.Authorize(context.Background(), "good", "get", "r"); d != Allowed || reviews.Load() != 2 {
		t.Fatalf("%v after %d reviews: the second request's allow did not stay cached", d, reviews.Load())
	}
}

func TestRequestsAtTheSameTimeEachGetTheirOwnKeysDecision(t *testing.T) {
	// Many requests at once over more keys than the caches hold, with the clock moving so that
	// entries expire meanwhile: every answer is the one for that request's own token.
	var ticks atomic.Int64
	a := newAuth(nil)
	a.MaxCached = 4
	a.API = kubeFunc(func(_ context.Context, _ string, in, out any) error {
		answerByToken(in, out)
		return nil
	})
	a.now = func() time.Time { return time.Unix(1000, 0).Add(time.Duration(ticks.Add(1)) * 50 * time.Millisecond) }
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 300; i++ {
				token, want := "good"+strconv.Itoa((g+i)%6), Allowed
				if i%2 == 1 {
					token, want = "bad"+strconv.Itoa((g+i)%6), Forbidden
				}
				d, reason := a.Authorize(context.Background(), token, "get", "r")
				if d != want || (d == Allowed && reason != "user-"+token) {
					t.Errorf("%s: %v %q", token, d, reason)
					return
				}
			}
		}()
	}
	wg.Wait()
	for name, c := range map[string]*cache{"allows": &a.allows, "refusals": &a.refusals} {
		if n := c.order.Len(); n > 4 || n != len(c.byKey) {
			t.Errorf("%s: %d in order, %d by key, limit 4", name, n, len(c.byKey))
		}
	}
}
