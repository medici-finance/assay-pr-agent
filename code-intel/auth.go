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

type cached struct {
	decision Decision
	reason   string
	expires  time.Time
}

// KubeAuthorizer caches decisions briefly, keyed by a hash of the token: a review per request
// would put the API server on every query's path.
type KubeAuthorizer struct {
	API       KubeAPI
	Audience  string
	Namespace string
	Caller    string        // the one username that may call (callerUsername); empty refuses everyone
	Allow     time.Duration // how long an allow is reused
	Deny      time.Duration // how long a refusal is reused
	MaxCached int
	now       func() time.Time

	mu    sync.Mutex
	cache map[[32]byte]cached // one entry per key: the latest decision written for it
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
	a.mu.Lock()
	// One entry per key, so an expired decision has nothing behind it to fall through to: past
	// its expiry the answer comes from a fresh review. Two misses for one key that overlap
	// write in either order, so the earlier decision can stand for one TTL (#250).
	if c, ok := a.cache[key]; ok {
		if a.clock().Before(c.expires) {
			a.mu.Unlock()
			return c.decision, c.reason
		}
		delete(a.cache, key)
	}
	a.mu.Unlock()
	d, reason, cacheable := a.review(ctx, token, verb, repo)
	ttl := a.Deny
	if d == Allowed {
		ttl = a.Allow
	}
	if d != Unavailable && cacheable && ttl > 0 {
		a.mu.Lock()
		if a.cache == nil {
			a.cache = map[[32]byte]cached{}
		}
		store := true
		if _, ok := a.cache[key]; !ok && len(a.cache) >= a.MaxCached {
			// Full: expired entries and refusals go first. If live allows still fill the map, an
			// allow starts over and a refusal is not cached, so a stream of bad tokens cannot
			// flush the allows.
			now := a.clock()
			for k, c := range a.cache {
				if c.decision != Allowed || !now.Before(c.expires) {
					delete(a.cache, k)
				}
			}
			if len(a.cache) >= a.MaxCached {
				if d == Allowed {
					a.cache = map[[32]byte]cached{}
				} else {
					store = false
				}
			}
		}
		if store {
			a.cache[key] = cached{d, reason, a.clock().Add(ttl)}
		}
		a.mu.Unlock()
	}
	return d, reason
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
