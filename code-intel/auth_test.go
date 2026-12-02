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
