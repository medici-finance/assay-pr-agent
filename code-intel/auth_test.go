package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"slices"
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

// answerByToken authenticates a token that starts with "good" as the reviewer, the one caller
// the service accepts, and allows it; its UID is the token, so the access review can tell the
// tokens apart. Every other token is the user "user-<token>", who is not the caller.
func answerByToken(in, out any) {
	switch v := in.(type) {
	case *tokenReview:
		o := out.(*tokenReview)
		o.Status.Authenticated, o.Status.Audiences = true, []string{"code-intel"}
		o.Status.User.Username, o.Status.User.UID = "user-"+v.Spec.Token, v.Spec.Token
		if strings.HasPrefix(v.Spec.Token, "good") {
			o.Status.User.Username = reviewer
		}
	case *subjectAccessReview:
		out.(*subjectAccessReview).Status.Allowed = v.Spec.User == reviewer && strings.HasPrefix(v.Spec.UID, "good")
	}
}

const reviewer = "system:serviceaccount:pr-agent:pr-agent"

func newAuth(k *stubKube) *KubeAuthorizer {
	return &KubeAuthorizer{API: k, Audience: "code-intel", Namespace: "code-intel", Caller: reviewer,
		Allow: 30 * time.Second, Deny: 5 * time.Second, MaxCached: 8}
}

// The access review passes any subject with wildcard rights (cluster-admin, a controller), and a
// pod can ask for a token of any audience for its own ServiceAccount. So only the one configured
// ServiceAccount is a caller, and the access review is not asked for anyone else.
func TestAuthorizeRefusesEveryOtherSubjectWhateverRBACGrants(t *testing.T) {
	for _, username := range []string{
		"system:serviceaccount:kube-system:generic-garbage-collector", // wildcard rights in most clusters
		"system:serviceaccount:pr-agent:code-intel",                   // another account of the namespace
		"system:serviceaccount:other:pr-agent",                        // the same name in another namespace
		"system:serviceaccount:pr-agent:pr-agent-2",
		"system:serviceaccount:pr-agent:pr-agent:x",
		"system:admin", "kubernetes-admin", "pr-agent",
		reviewer + " ", " " + reviewer, "System:serviceaccount:pr-agent:pr-agent",
	} {
		k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: username, allowed: true}
		d, reason := newAuth(k).Authorize(context.Background(), "tok", "get", "github.com/o/r")
		if d != Forbidden {
			t.Errorf("%q: got %v (%s), want Forbidden", username, d, reason)
		}
		if len(k.calls) != 1 || !strings.HasSuffix(k.calls[0], "/tokenreviews") {
			t.Errorf("%q: the access review was asked: %v", username, k.calls)
		}
	}
}

// A refusal for not being the caller is reused like any other refusal: a stream of requests with
// another account's token costs one token review per Deny period, not one each.
func TestAuthorizeCachesTheRefusalOfAnotherSubject(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: "system:serviceaccount:x:y", allowed: true}
	a := newAuth(k)
	now := time.Unix(1000, 0)
	a.now = func() time.Time { return now }
	for i := 0; i < 3; i++ {
		if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
			t.Fatalf("got %v, want Forbidden", d)
		}
	}
	if len(k.calls) != 1 {
		t.Fatalf("reviewed again within the Deny period: %v", k.calls)
	}
	now = now.Add(6 * time.Second)
	a.Authorize(context.Background(), "tok", "get", "r")
	if len(k.calls) != 2 {
		t.Fatalf("a refusal outlived the Deny period: %v", k.calls)
	}
}

// The service does not start without its audience, its namespace and the one account that may
// call: there is no default caller, and nothing a setting could widen it to.
func TestAuthSettings(t *testing.T) {
	env := map[string]string{"CODE_INTEL_AUDIENCE": "aud", "CODE_INTEL_NAMESPACE": "pr-agent", "CODE_INTEL_CALLER_SERVICEACCOUNT": "pr-agent"}
	get := func(name string) string { return env[name] }
	if audience, namespace, caller, err := authSettings(get); err != nil || audience != "aud" || namespace != "pr-agent" || caller != reviewer {
		t.Fatalf("%q %q %q %v", audience, namespace, caller, err)
	}
	for name, value := range map[string]string{
		"CODE_INTEL_AUDIENCE": "", "CODE_INTEL_NAMESPACE": "", "CODE_INTEL_CALLER_SERVICEACCOUNT": "",
	} {
		was := env[name]
		env[name] = value
		if _, _, caller, err := authSettings(get); err == nil || caller != "" {
			t.Errorf("without %s: caller %q, error %v", name, caller, err)
		}
		env[name] = was
	}
	for _, value := range []string{"*", "pr-agent,indexer", "system:serviceaccount:pr-agent:pr-agent", "pr-agent "} {
		env["CODE_INTEL_CALLER_SERVICEACCOUNT"] = value
		if _, _, caller, err := authSettings(get); err == nil || caller != "" || !strings.Contains(err.Error(), "CODE_INTEL_CALLER_SERVICEACCOUNT") {
			t.Errorf("%q: caller %q, error %v", value, caller, err)
		}
	}
}

// An install from before the caller setting existed has no such variable. With a newer image the
// service stops at start, and the one line it logs must say which setting is missing, what to
// put in it and where: an operator who only changed the image digest has nothing else to go on.
func TestAStartWithoutTheCallerSettingSaysWhatToSet(t *testing.T) {
	env := map[string]string{"CODE_INTEL_AUDIENCE": "aud", "CODE_INTEL_NAMESPACE": "pr-agent"}
	get := func(name string) string { return env[name] }
	_, _, _, err := authSettings(get)
	const missing = "CODE_INTEL_CALLER_SERVICEACCOUNT is not set: set it on the api container to the name of the one " +
		"ServiceAccount of this namespace that may call the service (pr-agent in k8s/code-intel/deployment.yaml)"
	if err == nil || err.Error() != missing {
		t.Fatalf("got %v\nwant %s", err, missing)
	}
	// A value that is not an account's name is another message, which quotes it.
	env["CODE_INTEL_CALLER_SERVICEACCOUNT"] = "system:serviceaccount:pr-agent:pr-agent"
	_, _, _, err = authSettings(get)
	const invalid = `CODE_INTEL_CALLER_SERVICEACCOUNT must be the name of the one ServiceAccount that may call, got "system:serviceaccount:pr-agent:pr-agent"`
	if err == nil || err.Error() != invalid {
		t.Fatalf("got %v\nwant %s", err, invalid)
	}
	// The older two settings keep their message.
	delete(env, "CODE_INTEL_AUDIENCE")
	if _, _, _, err = authSettings(get); err == nil || err.Error() != "CODE_INTEL_AUDIENCE and CODE_INTEL_NAMESPACE are required" {
		t.Fatalf("got %v", err)
	}
}

// Without a caller set nobody is one, the reviewer included.
func TestAuthorizeWithNoCallerSetRefusesEveryone(t *testing.T) {
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
	a := newAuth(k)
	a.Caller = ""
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
		t.Fatalf("got %v, want Forbidden", d)
	}
	if len(k.calls) != 1 {
		t.Fatalf("the access review was asked: %v", k.calls)
	}
}

// The caller is named by its ServiceAccount alone and is always of the service's own namespace:
// no setting can name a user, a group or an account elsewhere.
func TestCallerUsername(t *testing.T) {
	if got, err := callerUsername("pr-agent", "pr-agent"); err != nil || got != reviewer {
		t.Fatalf("%q %v", got, err)
	}
	if got, err := callerUsername("ns-1", "reviewer.v2"); err != nil || got != "system:serviceaccount:ns-1:reviewer.v2" {
		t.Fatalf("%q %v", got, err)
	}
	for _, c := range [][2]string{
		{"pr-agent", ""}, {"", "pr-agent"}, {"pr-agent", "pr-agent:x"}, {"pr-agent", "system:serviceaccount:pr-agent:pr-agent"},
		{"pr-agent", "*"}, {"pr-agent", "pr agent"}, {"pr-agent", "Pr-Agent"}, {"pr-agent", "-pr-agent"}, {"pr-agent", "pr-agent."},
		{"pr:agent", "pr-agent"}, {"pr.agent", "pr-agent"}, {"pr-agent", "pr-agent\n"}, {"pr-agent", strings.Repeat("a", 254)},
		{strings.Repeat("a", 64), "pr-agent"},
	} {
		if got, err := callerUsername(c[0], c[1]); err == nil {
			t.Errorf("namespace %q, account %q: accepted as %q", c[0], c[1], got)
		}
	}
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
		"not allowed":        {stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}, "tok", Forbidden},
		"another subject":    {stubKube{authenticated: true, audiences: []string{"code-intel"}, username: "system:serviceaccount:x:y", allowed: true}, "tok", Forbidden},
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
	now = now.Add(5*time.Second - time.Millisecond)
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden || len(k.calls) != calls {
		t.Fatalf("%v; reviewed again (%d calls, was %d)", d, len(k.calls), calls)
	}
	// At 5 s it has expired.
	now = now.Add(time.Millisecond)
	if a.Authorize(context.Background(), "tok", "get", "r"); len(k.calls) == calls {
		t.Fatal("a refusal was reused for longer than Deny")
	}
}

func TestAnExpiredAllowDoesNotFallThroughToAnOlderRefusal(t *testing.T) {
	// Allows kept for less time than refusals, and two misses around a grant: the request
	// refused before the grant finishes first, the one allowed after it finishes last. The
	// refusal does not stay cached behind the allow: later the answer comes from a fresh review.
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

func TestOverlappingReviewsThatDisagreeCacheNeitherAnswer(t *testing.T) {
	// Three requests miss one key while a permission changes (#250). Whichever of them is allowed,
	// in whatever order they finish, and whichever answer is the true one afterwards: each
	// answers from its own review and none of the three answers is cached, so the next request
	// is answered by Kubernetes. With no review left that overlaps it, that answer is cached.
	for _, order := range [][3]bool{ // what the first, second and third review to finish are told
		{true, false, false}, {false, true, false}, {false, false, true},
		{false, true, true}, {true, false, true}, {true, true, false},
	} {
		for _, truth := range []bool{true, false} {
			k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}
			a := newAuth(k)
			request := requestTold(t, k, a)
			k.allowed = true
			a.Authorize(context.Background(), "other", "get", "r")
			k.allowed = false
			a.Authorize(context.Background(), "another", "get", "r")
			k.overlapping(func() {
				k.overlapping(func() {
					request(order[0])
				})
				request(order[1])
			})
			request(order[2])
			calls := len(k.calls)
			a.Authorize(context.Background(), "other", "get", "r")
			a.Authorize(context.Background(), "another", "get", "r")
			if len(k.calls) != calls {
				t.Fatalf("%v: another key's cached decision was dropped", order)
			}
			if request(truth); len(k.calls) == calls {
				t.Fatalf("%v, then %v: answered from the cache", order, truth)
			}
			calls = len(k.calls)
			if request(truth); len(k.calls) != calls {
				t.Fatalf("%v, then %v: not cached once no review overlapped", order, truth)
			}
		}
	}
}

func TestOverlappingReviewsThatAgreeAreCached(t *testing.T) {
	// The usual overlap: several requests miss a key together, when its allow has just expired,
	// and Kubernetes tells them all the same.
	for _, allowed := range []bool{true, false} {
		k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}
		a := newAuth(k)
		request := requestTold(t, k, a)
		k.overlapping(func() {
			k.overlapping(func() {
				request(allowed)
			})
			request(allowed)
		})
		request(allowed)
		calls := len(k.calls)
		if request(allowed); len(k.calls) != calls {
			t.Fatalf("told %v three times: not cached", allowed)
		}
	}
}

func TestOverlappingRefusalsOfDifferentKindsAreNotCachedEither(t *testing.T) {
	// One review is told the token is not authenticated, an overlapping one that its user is
	// forbidden: 401 and 403 differ like allow and refusal do.
	k := &stubKube{audiences: []string{"code-intel"}, username: reviewer}
	a := newAuth(k)
	k.during = func(string) { // at the first review's token review, another request is reviewed
		k.during, k.authenticated = nil, true
		if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Forbidden {
			t.Errorf("the overlapping request was %v", d)
		}
		k.authenticated = false
	}
	if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Unauthenticated {
		t.Fatal(d)
	}
	calls := len(k.calls)
	if a.Authorize(context.Background(), "tok", "get", "r"); len(k.calls) == calls {
		t.Fatal("answered from the cache although a 401 and a 403 overlapped")
	}
}

func TestADisagreementIsSeenWithoutTheFirstAnswerInTheCache(t *testing.T) {
	// Refusals, or allows, are not cached at all here, so the first of two overlapping answers
	// leaves nothing in the cache for the second to be compared with. The second is still not
	// cached.
	for _, first := range []bool{true, false} {
		k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}
		a := newAuth(k)
		if first {
			a.Allow = 0
		} else {
			a.Deny = 0
		}
		request := requestTold(t, k, a)
		k.overlapping(func() {
			request(first)
		})
		request(!first)
		calls := len(k.calls)
		if request(first); len(k.calls) == calls {
			t.Fatalf("told %v, then %v: the second answer was cached", first, !first)
		}
	}
}

func TestADecisionIsNotCachedWhileAnOlderReviewThatMayContradictItStillRuns(t *testing.T) {
	// A slow review is under way throughout. Beside it, two reviews disagree, and then two more
	// requests are allowed one after the other. The first of those two differs from the refusal
	// before it, so only the second one's allow is cached. The slow review then refuses: the
	// cached allow goes, and its own answer is not cached either.
	k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer}
	a := newAuth(k)
	request := requestTold(t, k, a)
	reviewed := func(allowed bool) bool {
		t.Helper()
		calls := len(k.calls)
		request(allowed)
		return len(k.calls) != calls
	}
	k.overlapping(func() {
		k.overlapping(func() {
			request(true)
		})
		request(false)
		if !reviewed(true) || !reviewed(true) {
			t.Error("a decision was cached although it differed from the one before it")
		}
		if reviewed(true) {
			t.Error("an allow whose review saw no change was not cached")
		}
	})
	request(false)
	if !reviewed(true) {
		t.Fatal("answered from the cache after the slow review contradicted what was cached")
	}
	if a.flights != nil {
		t.Fatalf("%d flights kept with no review under way", len(a.flights))
	}
}

// requestTold returns a function that makes one request for the same key, with Kubernetes
// telling its review allowed or not, and checks that the request answers just that. When the
// request's review is paused by overlapping, the requests made meanwhile are told their own.
func requestTold(t *testing.T, k *stubKube, a *KubeAuthorizer) func(allowed bool) {
	return func(allowed bool) {
		t.Helper()
		want := Forbidden
		if allowed {
			want = Allowed
		}
		paused := k.during
		if paused != nil {
			k.during = func(path string) {
				if strings.Contains(path, "subjectaccessreviews") {
					paused(path)
					k.allowed = allowed
				}
			}
		}
		k.allowed = allowed
		if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != want {
			t.Fatalf("a request told %v answered %v", want, d)
		}
	}
}

func TestAReviewThatFailsBesideAnAllowLeavesItCached(t *testing.T) {
	// An outage or a token review error is no decision: overlapping an allow, it neither is
	// cached nor counts as a different answer.
	for name, fail := range map[string]func(k *stubKube){
		"outage":             func(k *stubKube) { k.sarErr = errors.New("HTTP 500") },
		"token review error": func(k *stubKube) { k.reviewError, k.authenticated = "backend down", false },
	} {
		k := &stubKube{authenticated: true, audiences: []string{"code-intel"}, username: reviewer, allowed: true}
		a := newAuth(k)
		k.during = func(path string) { // at the failing review's first call, another request is allowed
			k.during = nil
			ok := *k
			fail(k)
			saved := *k
			*k = ok
			a.Authorize(context.Background(), "tok", "get", "r")
			saved.calls = k.calls
			*k = saved
		}
		if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d == Allowed {
			t.Fatalf("%s: the failing review answered %v", name, d)
		}
		calls := len(k.calls)
		if d, _ := a.Authorize(context.Background(), "tok", "get", "r"); d != Allowed || len(k.calls) != calls {
			t.Fatalf("%s: %v; the allow did not stay cached (%d calls, was %d)", name, d, len(k.calls), calls)
		}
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

func TestAReviewThatPanicsLeavesItsKeysFlight(t *testing.T) {
	panics := true
	a := newAuth(nil)
	a.API = kubeFunc(func(_ context.Context, _ string, in, out any) error {
		if panics {
			panic("stub review")
		}
		answerByToken(in, out)
		return nil
	})
	func() {
		defer func() { recover() }()
		a.Authorize(context.Background(), "good", "get", "r")
		t.Error("the panic did not reach the caller")
	}()
	if a.flights != nil {
		t.Fatalf("%d flights kept by a review that panicked", len(a.flights))
	}
	panics = false
	if d, _ := a.Authorize(context.Background(), "good", "get", "r"); d != Allowed {
		t.Fatal(d)
	}
}

func TestARequestNeverWaitsOnAnotherRequestsReview(t *testing.T) {
	// Two requests miss the same key. Each runs a review of its own, held here until it is
	// released or its request's context ends. Cancelling the first request ends that request
	// at once and leaves the second one's review alone.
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
	// entries expire meanwhile: every answer is the one for that request's own token and
	// repository.
	//
	// Every allowed token is the one caller, so an allow's reason does not say whose it is. What
	// tells the allowed tokens apart here is what each may ask about: token good<n> may ask about
	// repository r<n> and no other. An allow for one token and its repository that is served to
	// another token, or for another repository, is then the wrong answer.
	//
	// Two requests that are both allowed get the same answer, so one served the other's cached
	// allow shows in neither. Two checks look for that. An allow must have had an access review
	// of that token and repository at some time before: that catches it the first time only.
	// And the caches themselves are read: whatever they hold must sit under the key of one of
	// the requests made here and be that request's own answer. The table below works the key
	// out as Authorize does, the hash of verb, repository and token, on purpose: change one
	// and the other must follow. An entry that sits under a key of the table and came from
	// another allowed request looks like that key's own, so the one-at-a-time test below
	// (TestAnAllowedTokenIsReviewedForItself) counts the reviews instead.
	var ticks atomic.Int64
	var reviewed sync.Map // "<token> <repository>" of every access review asked
	a := newAuth(nil)
	a.MaxCached = 4
	type answer struct {
		request  string // "<token> asking about <repository>"
		decision Decision
		who      string // an allow's reason, and what a refusal's starts with
	}
	requests := map[[32]byte]answer{}
	for n := 0; n < 6; n++ {
		good, bad, own, next := "good"+strconv.Itoa(n), "bad"+strconv.Itoa(n), "r"+strconv.Itoa(n), "r"+strconv.Itoa((n+1)%6)
		requests[sha256.Sum256([]byte("get\x00"+own+"\x00"+good))] = answer{good + " asking about " + own, Allowed, reviewer}
		requests[sha256.Sum256([]byte("get\x00"+next+"\x00"+good))] = answer{good + " asking about " + next, Forbidden, reviewer}
		requests[sha256.Sum256([]byte("get\x00"+own+"\x00"+bad))] = answer{bad + " asking about " + own, Forbidden, "user-" + bad}
	}
	word := map[Decision]string{Allowed: "an allow", Forbidden: "a refusal", Unauthenticated: "a 401", Unavailable: "an outage"}
	misplaced := func() string {
		a.mu.Lock()
		defer a.mu.Unlock()
		for name, c := range map[string]*cache{"allows": &a.allows, "refusals": &a.refusals} {
			for key, element := range c.byKey {
				held := element.Value.(cached)
				what := fmt.Sprintf("the cache of %s holds %s (%q)", name, word[held.decision], held.reason)
				want, known := requests[key]
				switch {
				case !known:
					return what + " under a key that is the key of no request made here"
				case held.key != key:
					return what + " whose own key is not the key it is stored under, which is the key of " + want.request
				case held.decision != want.decision || (held.decision == Allowed && held.reason != want.who) ||
					(held.decision == Forbidden && !strings.HasPrefix(held.reason, want.who+" ")):
					return fmt.Sprintf("%s under the key of %s, whose answer is %s for %s", what, want.request, word[want.decision], want.who)
				}
			}
		}
		return ""
	}
	a.API = kubeFunc(func(_ context.Context, _ string, in, out any) error {
		runtime.Gosched() // so that reviews overlap, on one processor too
		answerByToken(in, out)
		if asked, ok := in.(*subjectAccessReview); ok {
			token, repo := asked.Spec.UID, asked.Spec.ResourceAttributes.Name
			reviewed.Store(token+" "+repo, true)
			answer := out.(*subjectAccessReview)
			answer.Status.Allowed = answer.Status.Allowed && repo == "r"+strings.TrimPrefix(token, "good")
		}
		return nil
	})
	a.now = func() time.Time { return time.Unix(1000, 0).Add(time.Duration(ticks.Add(1)) * 50 * time.Millisecond) }
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 300; i++ {
				// Three kinds of request: a token asking about its own repository, allowed; the
				// same token asking about the next token's repository, refused by the access
				// review; and another user, refused before it. An allow carries the caller's name
				// and a refusal starts with the refused user's.
				n := (g + i) % 6
				token, repo, want, who := "good"+strconv.Itoa(n), "r"+strconv.Itoa(n), Allowed, reviewer
				switch i % 3 {
				case 1:
					repo, want = "r"+strconv.Itoa((n+1)%6), Forbidden
				case 2:
					token, want = "bad"+strconv.Itoa(n), Forbidden
					who = "user-" + token
				}
				d, reason := a.Authorize(context.Background(), token, "get", repo)
				if d != want || (d == Allowed && reason != who) || (d == Forbidden && !strings.HasPrefix(reason, who+" ")) {
					t.Errorf("%s asking about %s: %v %q", token, repo, d, reason)
					return
				}
				if _, asked := reviewed.Load(token + " " + repo); d == Allowed && !asked {
					t.Errorf("%s asking about %s: allowed, and no access review was asked about it", token, repo)
					return
				}
				if wrong := misplaced(); wrong != "" {
					t.Errorf("after %s asked about %s: %s", token, repo, wrong)
					return
				}
			}
		}()
	}
	wg.Wait()
	// Another user is refused before the access review: none was asked about a bad token.
	reviewed.Range(func(key, _ any) bool {
		if strings.HasPrefix(key.(string), "bad") {
			t.Errorf("an access review was asked about %s", key)
		}
		return true
	})
	for name, c := range map[string]*cache{"allows": &a.allows, "refusals": &a.refusals} {
		if n := c.order.Len(); n > 4 || n != len(c.byKey) {
			t.Errorf("%s: %d in order, %d by key, limit 4", name, n, len(c.byKey))
		}
	}
	if a.flights != nil {
		t.Errorf("%d flights kept with no review under way", len(a.flights))
	}
}

// Every allowed token is the one caller and gets the same answer, so a request that is served
// another token's cached allow looks right. The reviews show it: a token's first request must
// ask Kubernetes about that very token, however many other tokens' allows for the same
// repository are cached, and its second must ask nothing. One request at a time, on a clock
// that stands still.
//
// The tokens are long and alike, as real ones are: they share all but their last byte, and two
// of them differ only in the case of that letter. They all ask about one repository, as the
// reviewer's tokens do from one hour to the next.
func TestAnAllowedTokenIsReviewedForItself(t *testing.T) {
	const alike = "good-Made-Up-Token-of-One-ServiceAccount-in-Mixed-Case-number-"
	tokens := []string{alike + "0", alike + "1", alike + "2", alike + "3", alike + "q", alike + "Q"}
	var asked []string // "<token> <repository>" of each access review, in the order asked
	a := newAuth(nil)
	a.MaxCached = 16 // every allow below stays cached
	a.now = func() time.Time { return time.Unix(1000, 0) }
	a.API = kubeFunc(func(_ context.Context, _ string, in, out any) error {
		answerByToken(in, out)
		if review, ok := in.(*subjectAccessReview); ok {
			asked = append(asked, review.Spec.UID+" "+review.Spec.ResourceAttributes.Name)
		}
		return nil
	})
	var want []string
	for n, token := range tokens {
		if d, reason := a.Authorize(context.Background(), token, "get", "r"); d != Allowed || reason != reviewer {
			t.Fatalf("token %d: %v %q", n, d, reason)
		}
		if want = append(want, token+" r"); !slices.Equal(asked, want) {
			t.Fatalf("token %d asking for the first time: %d access reviews, the last about %q; want %d, the last about itself",
				n, len(asked), asked[max(len(asked)-1, 0):], len(want))
		}
	}
	// Asked again, each is answered from its own entry.
	for n, token := range tokens {
		if d, _ := a.Authorize(context.Background(), token, "get", "r"); d != Allowed || len(asked) != len(tokens) {
			t.Fatalf("token %d asked again: %v after %d access reviews, want an allow and still %d", n, d, len(asked), len(tokens))
		}
	}
	// A token asking about another repository is another question, and no other token's allow
	// for its own repository answers it.
	for n, token := range tokens {
		repo := "r" + strconv.Itoa(n)
		if d, _ := a.Authorize(context.Background(), token, "get", repo); d != Allowed {
			t.Fatalf("token %d asking about %s: %v", n, repo, d)
		}
		if want = append(want, token+" "+repo); !slices.Equal(asked, want) {
			t.Fatalf("token %d asking about %s for the first time: %d access reviews, the last about %q; want %d, the last about itself",
				n, repo, len(asked), asked[max(len(asked)-1, 0):], len(want))
		}
	}
}

func TestAPermissionChangeUnderRequestsAtTheSameTimeLeavesNoOlderAnswerCached(t *testing.T) {
	// Requests for one key run at the same time, with entries expiring all the while, and the
	// permission is revoked or granted once in the middle. A review reads the permission and
	// returns a little later, so answers from before the change arrive after ones from after
	// it. Once a request has been given the new answer by its own review, no later request is
	// given the old one from the cache.
	type reviewedKey struct{}
	for round := 0; round < 20; round++ {
		after := Forbidden // the answer after the change
		if round%2 == 0 {
			after = Allowed
		}
		var ticks, requests atomic.Int64
		var changed, given atomic.Bool
		a := newAuth(nil)
		a.API = kubeFunc(func(ctx context.Context, _ string, in, out any) error {
			answerByToken(in, out)
			if sar, ok := out.(*subjectAccessReview); ok {
				ctx.Value(reviewedKey{}).(*atomic.Bool).Store(true)
				sar.Status.Allowed = changed.Load() == (after == Allowed)
				for i := requests.Load() % 4; i > 0; i-- {
					runtime.Gosched()
				}
			}
			return nil
		})
		a.now = func() time.Time { return time.Unix(1000, 0).Add(time.Duration(ticks.Add(1)) * time.Second) }
		var wg sync.WaitGroup
		for g := 0; g < 8; g++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for i := 0; i < 100; i++ {
					if requests.Add(1) == 400 {
						changed.Store(true)
					}
					var reviewed atomic.Bool
					wasGiven := given.Load()
					d, _ := a.Authorize(context.WithValue(context.Background(), reviewedKey{}, &reviewed), "good", "get", "r")
					switch {
					case reviewed.Load() && d == after:
						given.Store(true)
					case !reviewed.Load() && wasGiven && d != after:
						t.Errorf("round %d: %v from the cache after a review answered %v", round, d, after)
						return
					}
				}
			}()
		}
		wg.Wait()
		if !given.Load() {
			t.Fatalf("round %d: no access review gave the answer after the change, so nothing was tested", round)
		}
		if a.flights != nil {
			t.Fatalf("%d flights kept with no review under way", len(a.flights))
		}
	}
}
