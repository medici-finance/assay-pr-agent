package main

// Caller authentication and authorization through the Kubernetes API, as an aggregated API
// server or a kubelet would do it:
//
//  1. The caller sends a projected ServiceAccount token whose audience is this service's
//     (CODE_INTEL_AUDIENCE). A TokenReview with that audience authenticates it; a token for any
//     other audience, the API server's own included, is refused.
//  2. A SubjectAccessReview asks whether that user may perform the request's verb on the
//     dedicated resource (group code-intel.assay.medici-finance.dev, resource "indexes", in this
//     service's namespace, named after the repository). Only a Role bound to the reviewer's
//     ServiceAccount grants it.
//
// Any failure to reach the API server refuses the request (503); nothing is allowed by default.

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	APIGroup = "code-intel.assay.medici-finance.dev"
	Resource = "indexes"
)

// Decision is the outcome for one request.
type Decision int

const (
	Allowed Decision = iota
	Unauthenticated
	Forbidden
	Unavailable
)

// Authorizer decides whether a bearer token may perform verb on repo.
type Authorizer interface {
	Authorize(ctx context.Context, token, verb, repo string) (Decision, string)
}

// KubeAPI posts one review object and decodes the answer.
type KubeAPI interface {
	Post(ctx context.Context, path string, in, out any) error
}

type UserInfo struct {
	Username string              `json:"username"`
	UID      string              `json:"uid"`
	Groups   []string            `json:"groups"`
	Extra    map[string][]string `json:"extra,omitempty"`
}

type tokenReview struct {
	APIVersion string `json:"apiVersion"`
	Kind       string `json:"kind"`
	Spec       struct {
		Token     string   `json:"token"`
		Audiences []string `json:"audiences"`
	} `json:"spec"`
	Status struct {
		Authenticated bool     `json:"authenticated"`
		User          UserInfo `json:"user"`
		Audiences     []string `json:"audiences"`
		Error         string   `json:"error"`
	} `json:"status"`
}

type resourceAttributes struct {
	Namespace string `json:"namespace"`
	Verb      string `json:"verb"`
	Group     string `json:"group"`
	Resource  string `json:"resource"`
	Name      string `json:"name"`
}

type subjectAccessReview struct {
	APIVersion string `json:"apiVersion"`
	Kind       string `json:"kind"`
	Spec       struct {
		ResourceAttributes resourceAttributes  `json:"resourceAttributes"`
		User               string              `json:"user"`
		UID                string              `json:"uid,omitempty"`
		Groups             []string            `json:"groups"`
		Extra              map[string][]string `json:"extra,omitempty"`
	} `json:"spec"`
	Status struct {
		Allowed bool   `json:"allowed"`
		Denied  bool   `json:"denied"`
		Reason  string `json:"reason"`
	} `json:"status"`
}

type cached struct {
	decision Decision
	reason   string
	expires  time.Time
}

// KubeAuthorizer caches decisions briefly, keyed by a hash of the token: a review per request
// would put the API server on every query's path. Concurrent misses for one key share one
// review, so there is never more than one review of a key in flight and its decision is the
// only one written: no two reviews can write in either order.
type KubeAuthorizer struct {
	API       KubeAPI
	Audience  string
	Namespace string
	Allow     time.Duration // how long an allow is reused
	Deny      time.Duration // how long a refusal is reused
	MaxCached int           // allows kept at most; zero: 1024
	// Refusals kept at most, apart from the allows, so a stream of bad tokens can neither
	// flush the allows nor go uncached when live allows fill theirs. Zero: MaxCached/8.
	MaxRefused    int
	ReviewTimeout time.Duration // a shared review's own limit; zero: authTimeout
	now           func() time.Time

	mu       sync.Mutex
	cache    map[[32]byte]cached // one entry per key: the decision of its latest review
	refusals int                 // entries in cache that are not allows
	inflight map[[32]byte]*inflight
}

// testHookAfterJoin, when set by a test, runs between joining a review and waiting on it.
var testHookAfterJoin func()

// inflight is one review that the requests missing its key wait on. It is cancelled when the
// last of them stops waiting, so a review never outlives every request that wants it.
type inflight struct {
	done     chan struct{} // closed once decision and reason are set
	decision Decision
	reason   string
	timedOut bool // the review stopped at its own time limit; set before done is closed
	waiters  int  // requests waiting on it; guarded by mu
	cancel   context.CancelFunc
}

func (a *KubeAuthorizer) clock() time.Time {
	if a.now != nil {
		return a.now()
	}
	return time.Now()
}

func (a *KubeAuthorizer) Authorize(ctx context.Context, token, verb, repo string) (Decision, string) {
	if token == "" {
		return Unauthenticated, "no bearer token"
	}
	key := sha256.Sum256([]byte(verb + "\x00" + repo + "\x00" + token))
	d, reason, timedOut := a.attempt(ctx, key, token, verb, repo)
	if timedOut && a.timeLeft(ctx) >= a.reviewLimit()/2 {
		// The shared review ran out of its own time, which began with whichever request
		// started it; this request still has a fair share of its own, so it tries once more.
		d, reason, _ = a.attempt(ctx, key, token, verb, repo)
	}
	return d, reason
}

// attempt answers from the cache or from the key's shared review, starting one if none is in
// flight. timedOut says the shared review stopped at its own time limit.
func (a *KubeAuthorizer) attempt(ctx context.Context, key [32]byte, token, verb, repo string) (Decision, string, bool) {
	a.mu.Lock()
	if c, ok := a.cache[key]; ok {
		if a.clock().Before(c.expires) {
			a.mu.Unlock()
			return c.decision, c.reason, false
		}
		a.remove(key)
	}
	if ctx.Err() != nil {
		a.mu.Unlock()
		return Unavailable, "waiting for the access review: " + ctx.Err().Error(), false
	}
	call, ok := a.inflight[key]
	if !ok {
		// The review runs apart from the request that started it, within its own limit: a
		// request that ends early cancels nothing the others wait on.
		reviewCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), a.reviewLimit())
		call = &inflight{done: make(chan struct{}), cancel: cancel}
		if a.inflight == nil {
			a.inflight = map[[32]byte]*inflight{}
		}
		a.inflight[key] = call
		go a.run(reviewCtx, key, call, token, verb, repo)
	}
	call.waiters++
	a.mu.Unlock()
	if testHookAfterJoin != nil {
		testHookAfterJoin()
	}
	select {
	case <-call.done:
	case <-ctx.Done():
	}
	// Both can be ready at once: a request past its own deadline gets no decision, as it would
	// not have had one from a review of its own.
	if ctx.Err() != nil {
		a.mu.Lock()
		call.waiters--
		if call.waiters == 0 && a.inflight[key] == call {
			// Nobody waits any more: stop the review, and let a later request start its own.
			delete(a.inflight, key)
			call.cancel()
		}
		a.mu.Unlock()
		return Unavailable, "waiting for the access review: " + ctx.Err().Error(), false
	}
	return call.decision, call.reason, call.timedOut
}

// run reviews one key, caches the decision and hands it to the waiting requests. A panic in
// the review answers Unavailable rather than leaving them waiting or ending the process.
func (a *KubeAuthorizer) run(ctx context.Context, key [32]byte, call *inflight, token, verb, repo string) {
	d, reason, cacheable := Unavailable, "access review failed", false
	defer func() {
		if p := recover(); p != nil {
			d, reason, cacheable = Unavailable, fmt.Sprintf("access review failed: %v", p), false
		}
		call.cancel()
		ttl := a.Deny
		if d == Allowed {
			ttl = a.Allow
		}
		a.mu.Lock()
		// A review whose waiters all left was cancelled and is no longer the key's: its answer
		// is neither cached nor handed on.
		if a.inflight[key] == call {
			if d != Unavailable && cacheable && ttl > 0 {
				a.store(key, cached{d, reason, a.clock().Add(ttl)})
			}
			delete(a.inflight, key)
		}
		call.decision, call.reason = d, reason
		call.timedOut = d == Unavailable && errors.Is(ctx.Err(), context.DeadlineExceeded)
		close(call.done)
		a.mu.Unlock()
	}()
	d, reason, cacheable = a.review(ctx, token, verb, repo)
}

// remove drops key's entry. Called with mu held.
func (a *KubeAuthorizer) remove(key [32]byte) {
	if c, ok := a.cache[key]; ok {
		if c.decision != Allowed {
			a.refusals--
		}
		delete(a.cache, key)
	}
}

// store writes key's entry within its kind's share: allows up to MaxCached, refusals up to
// MaxRefused. A full share first drops its expired entries, then starts over. Called with mu held.
func (a *KubeAuthorizer) store(key [32]byte, c cached) {
	a.remove(key)
	refusal := c.decision != Allowed
	limit, count := a.maxCached(), len(a.cache)-a.refusals
	if refusal {
		limit, count = a.maxRefused(), a.refusals
	}
	if limit <= 0 {
		return
	}
	if count >= limit {
		// Expired entries of this kind go first, then the oldest live ones, an eighth of the
		// share at a time so that the scan is not repeated on every write.
		now := a.clock()
		var live []aged
		for k, e := range a.cache {
			if (e.decision != Allowed) != refusal {
				continue
			}
			if !now.Before(e.expires) {
				a.remove(k)
				count--
			} else {
				live = append(live, aged{k, e.expires})
			}
		}
		if count >= limit {
			sort.Slice(live, func(i, j int) bool { return live[i].expires.Before(live[j].expires) })
			for _, e := range live[:min(len(live), max(limit/8, count-limit+1))] {
				a.remove(e.key)
			}
		}
	}
	if a.cache == nil {
		a.cache = map[[32]byte]cached{}
	}
	a.cache[key] = c
	if refusal {
		a.refusals++
	}
}

type aged struct {
	key     [32]byte
	expires time.Time
}

func (a *KubeAuthorizer) reviewLimit() time.Duration {
	if a.ReviewTimeout > 0 {
		return a.ReviewTimeout
	}
	return authTimeout
}

// timeLeft is how long ctx has before it ends: none once it has, and the review limit when it
// has no deadline.
func (a *KubeAuthorizer) timeLeft(ctx context.Context) time.Duration {
	if ctx.Err() != nil {
		return 0
	}
	if deadline, ok := ctx.Deadline(); ok {
		return time.Until(deadline)
	}
	return a.reviewLimit()
}

func (a *KubeAuthorizer) maxCached() int {
	if a.MaxCached > 0 {
		return a.MaxCached
	}
	return 1024
}

func (a *KubeAuthorizer) maxRefused() int {
	if a.MaxRefused > 0 {
		return a.MaxRefused
	}
	return max(a.maxCached()/8, 1)
}

// review returns the decision, its reason, and whether it may be cached.
func (a *KubeAuthorizer) review(ctx context.Context, token, verb, repo string) (Decision, string, bool) {
	var tr tokenReview
	tr.APIVersion, tr.Kind = "authentication.k8s.io/v1", "TokenReview"
	tr.Spec.Token = token
	tr.Spec.Audiences = []string{a.Audience}
	if err := a.API.Post(ctx, "/apis/authentication.k8s.io/v1/tokenreviews", &tr, &tr); err != nil {
		return Unavailable, "token review: " + err.Error(), true
	}
	if !tr.Status.Authenticated {
		if tr.Status.Error != "" {
			// The API server copies any authenticator error here: an expired or wrong-audience
			// token, and an authentication backend that failed. Both refuse with 401, but such a
			// refusal is not cached, so a backend that recovers is not answered from a stale
			// refusal.
			return Unauthenticated, "token review error: " + tr.Status.Error, false
		}
		return Unauthenticated, "token not authenticated", true
	}
	// The API server returns the audiences the token is valid for among those asked. An
	// authenticator that ignores audiences returns none: refuse rather than assume.
	if !contains(tr.Status.Audiences, a.Audience) {
		return Unauthenticated, "token not issued for this service's audience", true
	}
	u := tr.Status.User
	if u.Username == "" {
		return Unauthenticated, "token review returned no user", true
	}
	var sar subjectAccessReview
	sar.APIVersion, sar.Kind = "authorization.k8s.io/v1", "SubjectAccessReview"
	sar.Spec.User, sar.Spec.UID, sar.Spec.Groups, sar.Spec.Extra = u.Username, u.UID, u.Groups, u.Extra
	sar.Spec.ResourceAttributes = resourceAttributes{Namespace: a.Namespace, Verb: verb, Group: APIGroup,
		Resource: Resource, Name: repo}
	if err := a.API.Post(ctx, "/apis/authorization.k8s.io/v1/subjectaccessreviews", &sar, &sar); err != nil {
		return Unavailable, "access review: " + err.Error(), true
	}
	if !sar.Status.Allowed || sar.Status.Denied {
		return Forbidden, fmt.Sprintf("%s may not %s %s", u.Username, verb, Resource), true
	}
	return Allowed, u.Username, true
}

func contains(list []string, s string) bool {
	for _, v := range list {
		if v == s {
			return true
		}
	}
	return false
}

// bearer extracts the token of an "Authorization: Bearer <token>" header.
func bearer(r *http.Request) string {
	h := r.Header.Get("Authorization")
	const prefix = "bearer "
	if len(h) <= len(prefix) || !strings.EqualFold(h[:len(prefix)], prefix) {
		return ""
	}
	return strings.TrimSpace(h[len(prefix):])
}

// InCluster talks to the API server with this pod's own ServiceAccount token, which needs
// create on tokenreviews and subjectaccessreviews (system:auth-delegator) and nothing else.
type InCluster struct {
	Host      string // https://host:port
	TokenFile string // re-read on every call: the kubelet rotates projected tokens
	Client    *http.Client
}

const saDir = "/var/run/secrets/kubernetes.io/serviceaccount"

func NewInCluster() (*InCluster, error) {
	host, port := os.Getenv("KUBERNETES_SERVICE_HOST"), os.Getenv("KUBERNETES_SERVICE_PORT")
	if host == "" || port == "" {
		return nil, errors.New("not running in a cluster (KUBERNETES_SERVICE_HOST unset)")
	}
	ca, err := os.ReadFile(saDir + "/ca.crt")
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(ca) {
		return nil, errors.New("no certificate in the ServiceAccount CA bundle")
	}
	return &InCluster{
		Host:      "https://" + net.JoinHostPort(host, port),
		TokenFile: saDir + "/token",
		Client: &http.Client{
			Timeout: 5 * time.Second,
			Transport: &http.Transport{
				TLSClientConfig: &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12},
				Proxy:           nil, // never a proxy from the environment
			},
		},
	}, nil
}

func (c *InCluster) Post(ctx context.Context, path string, in, out any) error {
	token, err := os.ReadFile(c.TokenFile)
	if err != nil {
		return err
	}
	body, err := json.Marshal(in)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.Host+path, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(token)))
	resp, err := c.Client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode != http.StatusCreated && resp.StatusCode != http.StatusOK {
		return fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	return json.Unmarshal(data, out)
}
