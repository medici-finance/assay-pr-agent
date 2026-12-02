package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type APIConfig struct {
	QueryTimeout time.Duration // per query, including loading the head's indexes
	LoadTimeout  time.Duration // one load, which outlives the request that started it
	MaxResults   int
	MaxQueue     int
	MaxLoaded    int   // heads kept decoded in memory
	MaxLoadBytes int64 // total .scip bytes of one head that may be loaded
	// WarmMinFree is the share of the index volume that must be free for a warm request to be
	// queued: warming never fills the volume that review-time indexing needs.
	WarmMinFree float64
}

// maxAttempts is how many times a head is indexed before a failure stands.
const maxAttempts = 3

// authTimeout bounds the TokenReview and SubjectAccessReview of one request together.
const authTimeout = 3 * time.Second

// failedRetry is how long a failed head's status stands before a new request queues it again.
const failedRetry = 10 * time.Minute

var DefaultAPIConfig = APIConfig{QueryTimeout: 2 * time.Second, LoadTimeout: 60 * time.Second, MaxResults: 100,
	MaxQueue: 64, MaxLoaded: 2, MaxLoadBytes: MaxIndexBytes, WarmMinFree: 0.25}

// MaxIndexBytes bounds the .scip bytes of one head: the worker refuses a larger index and the
// API never loads more. Loading takes about 3 times the file size at its peak (a 147 MB Go
// index: 446 MB resident, 0.5 s, with symbol strings shared), so MaxLoaded (2) heads plus one load at this bound (about
// 550 MB each) fit under
// the api container's GOMEMLIMIT (2400MiB of a 3Gi limit); typical heads are a few MB.
const MaxIndexBytes = 160 << 20

type API struct {
	cfg      APIConfig
	store    *Store
	repos    Repos
	auth     Authorizer
	draining atomic.Bool
	logf     func(string, ...any)
	// loader decodes a head's indexes; tests replace it.
	loader func(ctx context.Context, dir string, st Status) (*Head, error)
	// free is the share of the index volume left free; tests replace it.
	free func() (float64, error)

	slots chan struct{} // one load at a time
	queue sync.Mutex    // serializes the queue's count and write

	mu     sync.Mutex
	loaded map[string]*loading // by head directory
	// failures remembers heads whose load failed, for failedLoad.
	failures map[string]failure
	order    []string // least recently used first
}

type failure struct {
	at  time.Time
	err error
	ttl time.Duration
}

type loading struct {
	done     chan struct{}
	head     *Head
	err      error
	finished time.Time
}

func NewAPI(cfg APIConfig, store *Store, repos Repos, auth Authorizer) *API {
	a := &API{cfg: cfg, store: store, repos: repos, auth: auth, logf: log.Printf, loaded: map[string]*loading{},
		failures: map[string]failure{}, slots: make(chan struct{}, 1)}
	a.loader = a.load
	a.free = func() (float64, error) { return freeShare(store.root) }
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
	// The reviews have their own budget, outside the query deadline.
	ctx, cancel := context.WithTimeout(r.Context(), authTimeout)
	defer cancel()
	d, reason := a.auth.Authorize(ctx, bearer(r), verb, repo)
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
		// Warm: asked ahead of a review (on push, nightly). It waits behind review-time requests,
		// holds at most half the queue, and never retries a failed head.
		Warm bool `json:"warm"`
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
	case st.State == StateRunning || st.State == StateQueued,
		// A failed head is retried, but not more often than failedRetry, and not after
		// maxAttempts: a commit that kills the worker would otherwise stall the queue for good.
		st.State == StateFailed && (body.Warm || time.Since(st.Updated) < failedRetry || st.Attempts >= maxAttempts),
		// A ready head stays as it is, failed units and all: re-indexing it would take down
		// the answers that work, and most unit failures repeat.
		st.State == StateReady:
		if (st.State == StateQueued || st.State == StateRunning) && !body.Warm {
			// A review now waits for a head warming queued or is running: it leaves the warm tier, in its
			// place, and a running warm run no longer yields.
			// Promote only rewrites a waiting entry: one the worker has taken meanwhile stays taken.
			// A running head's entry may be gone (superseded, or taken for a review's room): its
			// run is promoted with a review-time entry of its own, or, in a queue full of reviews
			// it would yield to anyway, left as it is.
			a.queue.Lock()
			if st.State == StateRunning {
				err = a.store.PromoteRunning(body.Repo, body.SHA, a.cfg.MaxQueue, len(a.repos), time.Now())
				if errors.Is(err, errQueueFull) || errors.Is(err, errRepoQueueFull) {
					err = nil
				}
			} else {
				err = a.store.Promote(body.Repo, body.SHA)
			}
			a.queue.Unlock()
			if err != nil {
				errorJSON(w, http.StatusInternalServerError, "could not queue")
				return
			}
		}
		writeJSON(w, http.StatusOK, st)
		return
	}
	// not indexed, or failed long enough ago: (re)queue.
	enqueue := a.store.Enqueue
	if body.Warm {
		// Fail closed: a volume that is short of room, or that cannot be measured, takes no warm head.
		if free, err := a.free(); err != nil || free < a.cfg.WarmMinFree {
			errorJSON(w, http.StatusTooManyRequests, "the index volume has too little room to warm")
			return
		}
		enqueue = a.store.EnqueueWarm
	}
	a.queue.Lock()
	err = enqueue(body.Repo, body.SHA, a.cfg.MaxQueue, len(a.repos), time.Now())
	a.queue.Unlock()
	if err != nil {
		if errors.Is(err, errQueueFull) || errors.Is(err, errRepoQueueFull) {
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
	head, st, status, err := a.head(ctx, q.Repo, q.SHA)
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
	if res.Status == StatusNotFound && q.Path != "" && (unindexed(st, q.Path) ||
		!head.HasPath(q.Path) && languageOf[path.Ext(q.Path)] != "") {
		// The head is ready, but no indexer covered this file, its indexer failed, or the
		// indexer emitted nothing for it (outside tsconfig's include, another GOOS's build
		// constraint, a file the snapshot skipped): say so rather than "nothing there". The
		// answer goes on through the shared checks below, so it names the failed units.
		res = Result{Status: StatusNotIndexed}
	}
	// Some units failed: references (or a symbol's definition) there are missing, so the
	// answer says which, rather than passing for complete. All from the status the load used:
	// no further reads, and past the deadline the answer is timeout.
	res.Incomplete = failedUnits(st)
	if ctx.Err() != nil {
		return Result{Status: StatusTimeout}
	}
	if len(res.Incomplete) > 0 {
		// No definition among the units that worked does not make a symbol external: it may
		// be defined in one that failed.
		res.External = false
	}
	return res
}

func failedUnits(st Status) []string {
	var out []string
	for _, run := range st.Indexers {
		if run.State != "ok" {
			out = append(out, run.Language)
		}
	}
	return out
}

var languageOf = map[string]string{".py": "python", ".pyi": "python", ".ts": "typescript", ".tsx": "typescript",
	".js": "typescript", ".jsx": "typescript", ".mjs": "typescript", ".cjs": "typescript", ".mts": "typescript",
	".cts": "typescript", ".go": "go", ".java": "java", ".rs": "rust"}

// unindexed reports whether a run that failed covers path: same language, and for a Go module
// or Cargo workspace, path inside its directory.
func unindexed(st Status, file string) bool {
	lang := languageOf[path.Ext(file)]
	if lang == "" {
		return false
	}
	// The run whose directory is the longest prefix of file decides: a nested Go module that
	// indexed fine answers for its files even when the root module failed.
	best, bestDir := "", -1
	for _, run := range st.Indexers {
		l, dir, _ := strings.Cut(run.Language, ":")
		if l == lang && (dir == "" || strings.HasPrefix(file, dir+"/")) && len(dir) > bestDir {
			best, bestDir = run.State, len(dir)
		}
	}
	// A source file no run covers (outside every Go module, a language the toolset lacks, a
	// file the snapshot skipped) was not indexed either.
	return bestDir < 0 || best != "ok"
}

// failedLoad is how long a head whose load failed answers not_indexed before it is tried again.
const failedLoad = time.Minute

// head returns the decoded indexes of a ready head, loading them once. A load that outlives
// the request goes on in the background, so the next query finds it. Loads run one at a time,
// a head still loading is never evicted, and no load starts while MaxLoaded+1 entries are held.
func (a *API) head(ctx context.Context, repo, sha string) (*Head, Status, string, error) {
	st, err := a.store.Status(repo, sha)
	if err != nil || st.State != StateReady {
		return nil, st, StatusNotIndexed, nil
	}
	dir := a.store.HeadDir(repo, sha)
	key := dir + "\x00" + st.Updated.String()
	a.mu.Lock()
	if f, failed := a.failures[key]; failed && time.Since(f.at) < f.ttl {
		a.mu.Unlock()
		return nil, st, "", f.err
	}
	l, ok := a.loaded[key]
	if !ok {
		// One load runs and one waits; a third new head is turned away (timeout) until one
		// finishes. Waiting entries hold no memory and evict nothing.
		if a.pending() >= maxPending {
			a.mu.Unlock()
			return nil, st, "", context.DeadlineExceeded
		}
		l = &loading{done: make(chan struct{})}
		a.loaded[key] = l
		a.order = append(a.order, key)
		go func() {
			a.slots <- struct{}{}
			defer func() { <-a.slots }()
			lctx, cancel := context.WithTimeout(context.Background(), a.cfg.LoadTimeout)
			defer cancel()
			head, err := a.loader(lctx, dir, st)
			a.mu.Lock()
			l.head, l.err, l.finished = head, err, time.Now()
			close(l.done)
			if err != nil {
				// Remembered apart from the heads, so it holds no slot and survives eviction.
				if len(a.failures) >= 1024 {
					a.failures = map[string]failure{}
				}
				// Not a deadline error any more: the caller is told not_indexed, not to retry.
				// A load that ran out of time will most likely do so again: it waits longer
				// before holding the only load slot for a whole LoadTimeout again.
				ttl := failedLoad
				if errors.Is(err, context.DeadlineExceeded) {
					ttl = 10 * failedLoad
				}
				a.failures[key] = failure{time.Now(), fmt.Errorf("loading the head: %v", err), ttl}
				a.drop(key)
			} else {
				a.touch(key)
			}
			a.evict()
			a.mu.Unlock()
		}()
	} else {
		a.touch(key)
	}
	a.mu.Unlock()
	select {
	case <-l.done:
		return l.head, st, "", l.err
	case <-ctx.Done():
		return nil, st, "", ctx.Err()
	}
}

// maxPending bounds the heads waiting for or running a load.
const maxPending = 2

// pending counts entries whose load has not finished. Called with mu held.
func (a *API) pending() int {
	n := 0
	for _, l := range a.loaded {
		select {
		case <-l.done:
		default:
			n++
		}
	}
	return n
}

// evict drops the least recently used loaded heads beyond MaxLoaded, so memory holds at most
// MaxLoaded heads plus the one load running. Called with mu held.
func (a *API) evict() {
	finished := len(a.order) - a.pending()
	for i := 0; finished > a.cfg.MaxLoaded && i < len(a.order); {
		select {
		case <-a.loaded[a.order[i]].done:
			a.drop(a.order[i])
			finished--
		default:
			i++
		}
	}
}

// drop removes key. Called with mu held.
func (a *API) drop(key string) {
	delete(a.loaded, key)
	for i, k := range a.order {
		if k == key {
			a.order = append(a.order[:i:i], a.order[i+1:]...)
			return
		}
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
	occurrences := 0
	for _, run := range st.Indexers {
		if run.State != "ok" || run.File == "" || filepath.Base(run.File) != run.File {
			continue
		}
		file := filepath.Join(dir, run.File)
		info, err := os.Stat(file)
		if err != nil {
			return nil, err
		}
		// Checked before reading: a file over the limit is never allocated.
		total += info.Size()
		if total > a.cfg.MaxLoadBytes {
			return nil, errors.New("indexes over the load limit")
		}
		b, err := os.ReadFile(file)
		if err != nil {
			return nil, err
		}
		if int64(len(b)) != info.Size() {
			return nil, errors.New("index changed while loading")
		}
		// The head's occurrence budget is shared: decoding stops as soon as it is spent.
		ix, err := DecodeIndexLimit(ctx, b, MaxOccurrences-occurrences)
		if err != nil {
			return nil, err
		}
		occurrences += ix.Occurrences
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

// freeShare is the share of the file system holding dir that an unprivileged writer may still use.
func freeShare(dir string) (float64, error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return 0, err
	}
	if st.Blocks == 0 {
		return 0, errors.New("file system reports no blocks")
	}
	return float64(st.Bavail) / float64(st.Blocks), nil
}
