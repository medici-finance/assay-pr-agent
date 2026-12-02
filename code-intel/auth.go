package main

// Caller authentication and authorization through the Kubernetes API, as an aggregated API
// server or a kubelet would do it:
//
//  1. The caller sends a projected ServiceAccount token whose audience is this service's
//     (CODE_INTEL_AUDIENCE). A TokenReview with that audience authenticates it; a token for any
//     other audience, the API server's own included, is refused.
//  2. The authenticated user must be the one ServiceAccount this service is told to accept
//     (CODE_INTEL_CALLER_SERVICEACCOUNT, in this service's namespace). Anyone else is refused,
//     whatever RBAC grants them.
//  3. A SubjectAccessReview asks whether that user may perform the request's verb on the
//     dedicated resource (group code-intel.assay.medici-finance.dev, resource "indexes", in this
//     service's namespace, named after the repository). A Role bound to the reviewer's
//     ServiceAccount grants it, for the repositories it names.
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
// their reviews can finish in any order. When one allows and another refuses, a permission
// changed while they ran and nothing tells which answer is the newer one. So a decision is
// cached only if no decision for its key changed while its review ran: each decision returned
// meanwhile, its own included, was the same as the one before. The reviews of a key that are
// under way keep that record between them (flight), for as long as any of them runs. After a
// change, the requests that follow ask Kubernetes until one of their reviews runs without one.
//
// Allows and refusals are kept apart, each up to MaxCached, so refused tokens cannot push out
// an allow, and a refusal is cached however many allows there are.
type KubeAuthorizer struct {
	API       KubeAPI
	Audience  string
	Namespace string
	Caller    string        // the one username that may call (callerUsername); empty refuses everyone
	Allow     time.Duration // how long an allow is reused
	Deny      time.Duration // how long a refusal is reused
	MaxCached int           // allows kept at most, and refusals kept at most; zero: 1024
	now       func() time.Time

	mu       sync.Mutex
	allows   cache
	refusals cache                // never one for a key that has an allow
	flights  map[[32]byte]*flight // the keys that have a review under way; nil when none has
}

// flight is what the reviews of one key that are under way know of each other.
type flight struct {
	reviews int      // how many are under way
	last    Decision // the latest decision one of them returned; Unavailable: none yet
	changes int      // how many of their decisions differed from the one before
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
	c, changes, ok := a.begin(key)
	if ok {
		return c.decision, c.reason
	}
	d, reason, cacheable := Unavailable, "", false
	// Deferred, so that a review that panics still leaves its key's flight.
	defer func() { a.finish(key, changes, d, reason, cacheable) }()
	d, reason, cacheable = a.review(ctx, token, verb, repo)
	return d, reason
}

// begin returns key's live cached decision. If there is none, it counts the caller's review
// into the key's flight and returns the flight's changes so far, for finish.
func (a *KubeAuthorizer) begin(key [32]byte) (cached, int, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	now := a.clock()
	if c, ok := a.allows.get(key, now); ok {
		return c, 0, true
	}
	if c, ok := a.refusals.get(key, now); ok {
		return c, 0, true
	}
	f := a.flights[key]
	if f == nil {
		if a.flights == nil {
			a.flights = map[[32]byte]*flight{}
		}
		f = &flight{last: Unavailable}
		a.flights[key] = f
	}
	f.reviews++
	return cached{}, f.changes, false
}

// finish takes a review out of its key's flight and caches its decision, unless a decision
// for the key has changed since the review began, when begin returned changes. A change also
// drops what is cached for the key. An outage or an uncacheable refusal is no decision: it
// changes nothing and is not cached.
func (a *KubeAuthorizer) finish(key [32]byte, changes int, d Decision, reason string, cacheable bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	f := a.flights[key]
	if f.reviews--; f.reviews == 0 {
		// A map keeps the room of its largest size, so the last flight to go takes the map along.
		if delete(a.flights, key); len(a.flights) == 0 {
			a.flights = nil
		}
	}
	if d == Unavailable || !cacheable {
		return
	}
	if f.last != Unavailable && f.last != d {
		f.changes++
		a.allows.remove(key)
		a.refusals.remove(key)
	}
	f.last = d
	if f.changes != changes {
		return
	}
	now := a.clock()
	if d == Allowed && a.Allow > 0 {
		a.allows.put(cached{key, d, reason, now.Add(a.Allow)}, a.maxCached())
	}
	if d != Allowed && a.Deny > 0 {
		a.refusals.put(cached{key, d, reason, now.Add(a.Deny)}, a.maxCached())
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
	// The access review below also passes every subject with wildcard rights (cluster-admin, some
	// controllers), and a pod can ask for a token of this audience for its own ServiceAccount. So
	// one username is a caller and no other is asked about.
	if a.Caller == "" || u.Username != a.Caller {
		return Forbidden, u.Username + " is not the caller this service accepts", true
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

// authSettings reads what the service needs to tell its one caller: the audience its tokens
// carry, the service's namespace and that caller's username. There is no default for any of them.
func authSettings(getenv func(string) string) (audience, namespace, caller string, err error) {
	audience, namespace = getenv("CODE_INTEL_AUDIENCE"), getenv("CODE_INTEL_NAMESPACE")
	if audience == "" || namespace == "" {
		return "", "", "", errors.New("CODE_INTEL_AUDIENCE and CODE_INTEL_NAMESPACE are required")
	}
	account := getenv("CODE_INTEL_CALLER_SERVICEACCOUNT")
	if account == "" {
		// What a Deployment from before this setting gives a newer image: say what to add, and where.
		return "", "", "", errors.New("CODE_INTEL_CALLER_SERVICEACCOUNT is not set: set it on the api container to the name of the one " +
			"ServiceAccount of this namespace that may call the service (pr-agent in k8s/code-intel/deployment.yaml)")
	}
	if caller, err = callerUsername(namespace, account); err != nil {
		return "", "", "", err
	}
	return audience, namespace, caller, nil
}

// callerUsername is the username the API server gives a ServiceAccount of the service's own
// namespace. The caller is set by that account's name alone, so no setting can name a user, a
// group, a wildcard or an account of another namespace.
func callerUsername(namespace, serviceAccount string) (string, error) {
	if !dnsName(namespace, 63, false) {
		return "", fmt.Errorf("CODE_INTEL_NAMESPACE must be a namespace name, got %q", namespace)
	}
	if !dnsName(serviceAccount, 253, true) {
		return "", fmt.Errorf("CODE_INTEL_CALLER_SERVICEACCOUNT must be the name of the one ServiceAccount that may call, got %q", serviceAccount)
	}
	return "system:serviceaccount:" + namespace + ":" + serviceAccount, nil
}

// dnsName reports whether s is a lower-case DNS label, or with dots a DNS subdomain, as
// Kubernetes names namespaces and ServiceAccounts.
func dnsName(s string, max int, dots bool) bool {
	if s == "" || len(s) > max {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		alnum := c >= 'a' && c <= 'z' || c >= '0' && c <= '9'
		edge := i == 0 || i == len(s)-1 || s[i-1] == '.' || s[i+1] == '.'
		if !alnum && (edge || c != '-' && !(dots && c == '.')) {
			return false
		}
	}
	return true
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
