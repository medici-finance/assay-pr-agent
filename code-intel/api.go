package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type APIConfig struct {
	QueryTimeout time.Duration // per query, including loading the head's indexes
	LoadTimeout  time.Duration // one load, which outlives the request that started it
	MaxResults   int
	MaxQueue     int
	MaxLoaded    int   // heads kept decoded in memory
	MaxLoadBytes int64 // total .scip bytes of one head that may be loaded
}

// failedRetry is how long a failed head's status stands before a new request queues it again.
const failedRetry = 10 * time.Minute

var DefaultAPIConfig = APIConfig{QueryTimeout: 2 * time.Second, LoadTimeout: 60 * time.Second, MaxResults: 100,
	MaxQueue: 64, MaxLoaded: 4, MaxLoadBytes: 512 << 20}

type API struct {
	cfg      APIConfig
	store    *Store
	repos    Repos
	auth     Authorizer
	draining atomic.Bool
	logf     func(string, ...any)
	// loader decodes a head's indexes; tests replace it.
	loader func(ctx context.Context, dir string, st Status) (*Head, error)

	mu     sync.Mutex
	loaded map[string]*loading // by head directory
	order  []string            // least recently used first
}

type loading struct {
	done chan struct{}
	head *Head
	err  error
}

func NewAPI(cfg APIConfig, store *Store, repos Repos, auth Authorizer) *API {
	a := &API{cfg: cfg, store: store, repos: repos, auth: auth, logf: log.Printf, loaded: map[string]*loading{}}
	a.loader = a.load
	return a
}

func (a *API) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		if a.draining.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	})
	mux.HandleFunc("POST /v1/index", a.postIndex)
	mux.HandleFunc("GET /v1/index/{rest...}", a.getIndex)
	for _, kind := range []string{"definition", "references", "enclosing"} {
		mux.HandleFunc("POST /v1/"+kind, a.query(kind))
	}
	return mux
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func errorJSON(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, map[string]string{"error": msg})
}

// authorize answers the request itself when the caller may not go on.
func (a *API) authorize(w http.ResponseWriter, r *http.Request, verb, repo string) bool {
	d, reason := a.auth.Authorize(r.Context(), bearer(r), verb, repo)
	switch d {
	case Allowed:
		return true
	case Unauthenticated:
		w.Header().Set("WWW-Authenticate", `Bearer realm="code-intel"`)
		errorJSON(w, http.StatusUnauthorized, "unauthenticated")
	case Forbidden:
		errorJSON(w, http.StatusForbidden, "forbidden")
	default:
		errorJSON(w, http.StatusServiceUnavailable, "authorization unavailable")
	}
	if d != Allowed {
		a.logf("refused %s %s for %q: %s", r.Method, r.URL.Path, repo, reason)
	}
	return false
}

// decode reads a small JSON body with no unknown fields.
func decode(w http.ResponseWriter, r *http.Request, v any) bool {
	if ct := r.Header.Get("Content-Type"); ct != "" && !strings.HasPrefix(ct, "application/json") {
		errorJSON(w, http.StatusUnsupportedMediaType, "expected application/json")
		return false
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16<<10))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		errorJSON(w, http.StatusBadRequest, "invalid request body")
		return false
	}
	return true
}

// head validates repo and sha. It is checked before authorization, so an unknown repository
// gets the same 404 whoever asks; the repository names are not secret within the cluster.
func (a *API) known(w http.ResponseWriter, repo, sha string) bool {
	if _, ok := a.repos[repo]; !ok {
		errorJSON(w, http.StatusNotFound, "repository not configured")
		return false
	}
	if !fullSHA.MatchString(sha) {
		errorJSON(w, http.StatusBadRequest, "sha must be a full lowercase commit id")
		return false
	}
	return true
}

func (a *API) postIndex(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Repo string `json:"repo"`
		SHA  string `json:"sha"`
	}
	if !decode(w, r, &body) || !a.known(w, body.Repo, body.SHA) || !a.authorize(w, r, "create", body.Repo) {
		return
	}
	st, err := a.store.Status(body.Repo, body.SHA)
	if err != nil {
		errorJSON(w, http.StatusInternalServerError, "status unreadable")
		return
	}
	switch {
	case st.State == StateReady || st.State == StateRunning || st.State == StateQueued,
		// A failed head is retried, but not more often than failedRetry.
		st.State == StateFailed && time.Since(st.Updated) < failedRetry:
		writeJSON(w, http.StatusOK, st)
		return
	}
	// not indexed, or failed long enough ago: (re)queue.
	if err := a.store.Enqueue(body.Repo, body.SHA, a.cfg.MaxQueue, time.Now()); err != nil {
		if errors.Is(err, errQueueFull) {
			errorJSON(w, http.StatusTooManyRequests, err.Error())
			return
		}
		errorJSON(w, http.StatusInternalServerError, "could not queue")
		return
	}
	st.State = StateQueued
	writeJSON(w, http.StatusAccepted, st)
}

func (a *API) getIndex(w http.ResponseWriter, r *http.Request) {
	rest := r.PathValue("rest")
	i := strings.LastIndexByte(rest, '/')
	if i <= 0 {
		errorJSON(w, http.StatusNotFound, "expected /v1/index/{repo}/{sha}")
		return
	}
	repo, sha := rest[:i], rest[i+1:]
	if !a.known(w, repo, sha) || !a.authorize(w, r, "get", repo) {
		return
	}
	st, err := a.store.Status(repo, sha)
	if err != nil {
		errorJSON(w, http.StatusInternalServerError, "status unreadable")
		return
	}
	writeJSON(w, http.StatusOK, st)
}

type queryRequest struct {
	Repo string `json:"repo"`
	SHA  string `json:"sha"`
	Position
	Limit int `json:"limit"`
}

func (a *API) query(kind string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var q queryRequest
		if !decode(w, r, &q) || !a.known(w, q.Repo, q.SHA) || !a.authorize(w, r, "get", q.Repo) {
			return
		}
		valid := q.Symbol != "" || q.Path != "" && q.Line >= 1 && q.Column >= 1
		if kind == "enclosing" {
			valid = q.Path != "" && q.Line >= 1
		}
		if !valid || len(q.Path) > 4096 || len(q.Symbol) > 4096 {
			errorJSON(w, http.StatusBadRequest, "need path and a one-based line (and column), or symbol")
			return
		}
		limit := a.cfg.MaxResults
		if q.Limit > 0 && q.Limit < limit {
			limit = q.Limit
		}
		start := time.Now()
		ctx, cancel := context.WithTimeout(r.Context(), a.cfg.QueryTimeout)
		defer cancel()
		res := a.answer(ctx, kind, q, limit)
		w.Header().Set("Server-Timing", "query;dur="+strings.TrimSuffix(time.Since(start).Round(time.Microsecond).String(), "s"))
		writeJSON(w, http.StatusOK, res)
	}
}

func (a *API) answer(ctx context.Context, kind string, q queryRequest, limit int) Result {
	head, status, err := a.head(ctx, q.Repo, q.SHA)
	if status != "" {
		return Result{Status: status}
	}
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return Result{Status: StatusTimeout}
		}
		a.logf("loading %s@%s: %v", q.Repo, q.SHA, err)
		return Result{Status: StatusNotIndexed}
	}
	var res Result
	switch kind {
	case "definition":
		res, err = head.Definition(ctx, q.Position, limit)
	case "references":
		res, err = head.References(ctx, q.Position, limit)
	default:
		res, err = head.Enclosing(ctx, q.Position)
	}
	if err != nil {
		// Only the deadline stops a query part way; a partial answer is never returned.
		return Result{Status: StatusTimeout}
	}
	return res
}

// head returns the decoded indexes of a ready head, loading them once. A load that outlives
// the request goes on in the background, so the next query finds it.
func (a *API) head(ctx context.Context, repo, sha string) (*Head, string, error) {
	st, err := a.store.Status(repo, sha)
	if err != nil || st.State != StateReady {
		return nil, StatusNotIndexed, nil
	}
	dir := a.store.HeadDir(repo, sha)
	key := dir + "\x00" + st.Updated.String()
	a.mu.Lock()
	l, ok := a.loaded[key]
	if !ok {
		l = &loading{done: make(chan struct{})}
		a.loaded[key] = l
		a.order = append(a.order, key)
		for len(a.order) > a.cfg.MaxLoaded {
			delete(a.loaded, a.order[0])
			a.order = a.order[1:]
		}
		go func() {
			lctx, cancel := context.WithTimeout(context.Background(), a.cfg.LoadTimeout)
			defer cancel()
			l.head, l.err = a.loader(lctx, dir, st)
			close(l.done)
			if l.err != nil {
				a.mu.Lock()
				if a.loaded[key] == l {
					delete(a.loaded, key)
				}
				a.mu.Unlock()
			}
		}()
	} else {
		a.touch(key)
	}
	a.mu.Unlock()
	select {
	case <-l.done:
		return l.head, "", l.err
	case <-ctx.Done():
		return nil, "", ctx.Err()
	}
}

func (a *API) touch(key string) {
	for i, k := range a.order {
		if k == key {
			a.order = append(append(a.order[:i:i], a.order[i+1:]...), key)
			return
		}
	}
}

func (a *API) load(ctx context.Context, dir string, st Status) (*Head, error) {
	var indexes []*Index
	var total int64
	for _, run := range st.Indexers {
		if run.State != "ok" || run.File == "" || filepath.Base(run.File) != run.File {
			continue
		}
		b, err := os.ReadFile(filepath.Join(dir, run.File))
		if err != nil {
			return nil, err
		}
		total += int64(len(b))
		if total > a.cfg.MaxLoadBytes {
			return nil, errors.New("indexes over the load limit")
		}
		ix, err := DecodeIndex(ctx, b)
		if err != nil {
			return nil, err
		}
		ix.Documents = inside(ix.Documents, run.Prefix)
		indexes = append(indexes, ix)
	}
	return NewHead(ctx, indexes, total)
}

// inside rebases document paths onto the repository root and drops any document outside it. A
// repository's own configuration (a tsconfig include, a go.mod replace, a Pyright extraPaths)
// can point an indexer at files elsewhere in the worker, such as another repository's
// checkout; their symbols must not be served to callers allowed only this repository.
func inside(docs []Document, prefix string) []Document {
	kept := docs[:0]
	for _, d := range docs {
		p := path.Clean(path.Join(prefix, d.Path))
		if d.Path == "" || path.IsAbs(d.Path) || p == "." || p == ".." || strings.HasPrefix(p, "../") {
			continue
		}
		d.Path = p
		kept = append(kept, d)
	}
	return kept
}
