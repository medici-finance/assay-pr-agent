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
	"container/list"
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

// KubeAuthorizer caches decisions briefly, keyed by a hash of the token: a review per request
// would put the API server on every query's path.
//
// A request that misses the cache runs its own review under its own context and waits for
// nobody else's, so one request's deadline, cancellation or stalled review never reaches
// another. Requests that miss one key at the same time therefore each ask Kubernetes, and
// their reviews can finish in any order. When they agree, that order does not matter. When one
// allows and another refuses, a permission changed while they ran and nothing tells which
// answer is the newer one, so neither is cached: the key stays uncached for authTimeout, by
// when every review that overlapped them has ended, and each request in that time asks
// Kubernetes. An extra review is the price; a stale allow or a stale refusal is not served.
//
// Allows and refusals are kept apart, each up to MaxCached, so no number of refused tokens can
// push out an allow or leave a refusal uncached.
type KubeAuthorizer struct {
	API       KubeAPI
	Audience  string
	Namespace string
	Allow     time.Duration // how long an allow is reused
	Deny      time.Duration // how long a refusal is reused
	MaxCached int           // allows kept at most, and refusals kept at most; zero: 1024
	now       func() time.Time

	mu        sync.Mutex
	allows    cache
	refusals  cache // never one for a key that has an allow
	contested cache // keys whose overlapping reviews disagreed; nothing is cached for one
}

func (a *KubeAuthorizer) clock() time.Time {
	if a.now != nil {
		return a.now()
	}
	return time.Now()
}

func (a *KubeAuthorizer) maxCached() int {
	if a.MaxCached > 0 {
		return a.MaxCached
	}
	return 1024
}

func (a *KubeAuthorizer) Authorize(ctx context.Context, token, verb, repo string) (Decision, string) {
	if token == "" {
		return Unauthenticated, "no bearer token"
	}
	key := sha256.Sum256([]byte(verb + "\x00" + repo + "\x00" + token))
	if c, ok := a.lookup(key); ok {
		return c.decision, c.reason
	}
	d, reason, cacheable := a.review(ctx, token, verb, repo)
	if d != Unavailable && cacheable {
		a.store(key, d, reason)
	}
	return d, reason
}

// lookup returns key's live cached decision.
func (a *KubeAuthorizer) lookup(key [32]byte) (cached, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	now := a.clock()
	if c, ok := a.allows.get(key, now); ok {
		return c, true
	}
	return a.refusals.get(key, now)
}

// store caches the decision of a finished review, unless a review of the same key that
// overlapped it decided the opposite. A review runs only after a miss, so a live entry of the
// other kind can only come from such a review.
func (a *KubeAuthorizer) store(key [32]byte, d Decision, reason string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	now := a.clock()
	if _, ok := a.contested.get(key, now); ok {
		return
	}
	same, other, ttl := &a.refusals, &a.allows, a.Deny
	if d == Allowed {
		same, other, ttl = &a.allows, &a.refusals, a.Allow
	}
	if _, ok := other.get(key, now); ok {
		other.remove(key)
		a.contested.put(cached{key: key, expires: now.Add(authTimeout)}, a.maxCached())
		return
	}
	if ttl > 0 {
		same.put(cached{key, d, reason, now.Add(ttl)}, a.maxCached())
	}
}

type cached struct {
	key      [32]byte
	decision Decision
	reason   string
	expires  time.Time
}

// cache holds entries that are all kept for the same time, in the order they were written. The
// oldest is therefore the first to expire, and it is the one a full cache drops. Every
// operation takes constant time. A cache is not safe for concurrent use.
type cache struct {
	byKey map[[32]byte]*list.Element
	order list.List // of cached, oldest at the front
}

// get returns key's entry if it has not expired, and forgets it if it has.
func (c *cache) get(key [32]byte, now time.Time) (cached, bool) {
	el, ok := c.byKey[key]
	if !ok {
		return cached{}, false
	}
	e := el.Value.(cached)
	if !now.Before(e.expires) {
		c.remove(key)
		return cached{}, false
	}
	return e, true
}

// put writes e as the newest entry and drops the oldest ones beyond limit, which is at least
// one.
func (c *cache) put(e cached, limit int) {
	c.remove(e.key)
	for c.order.Len() >= limit {
		c.remove(c.order.Front().Value.(cached).key)
	}
	if c.byKey == nil {
		c.byKey = map[[32]byte]*list.Element{}
	}
	c.byKey[e.key] = c.order.PushBack(e)
}

func (c *cache) remove(key [32]byte) {
	if el, ok := c.byKey[key]; ok {
		c.order.Remove(el)
		delete(c.byKey, key)
	}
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
