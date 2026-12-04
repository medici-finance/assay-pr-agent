package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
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
	MaxLoaded    int   // heads (or modules of a head loaded module by module) kept decoded in memory
	MaxLoadBytes int64 // total .scip bytes loaded at once: a whole head, or one module
	// MaxResident bounds the estimated heap (Head.Resident) of the heads kept decoded; 0: no bound.
	MaxResident int64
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
	MaxQueue: 64, MaxLoaded: 128, MaxLoadBytes: MaxIndexBytes, MaxResident: DefaultMaxResident, WarmMinFree: 0.25}

// MaxIndexBytes bounds the .scip bytes the API loads at once: a whole head, or, for a head over
// it, one Go module or the head's other units together (modules.go). The worker refuses a
// larger index. See DefaultMaxResident for what a load costs.
const MaxIndexBytes = 160 << 20

// DefaultMaxResident bounds the estimated heap of the heads kept loaded. Measured on assay's
// largest Go module (tools/desk, 147 MB of index): loaded, it keeps 185 MiB (1.3 times its
// file); loading it peaks at 428 MiB resident (2.9 times), the file, the decoded index and the
// tables being built at once. So the heads kept (1024 MiB), one load at MaxIndexBytes (about
// 500 MiB) and evicted heads that running queries still hold (a few of about 210 MiB each, up
// to the 2 s deadline) stay under the api container's GOMEMLIMIT (2400MiB of a 3Gi limit).
// See code-intel/README.md, Large heads and memory.
const DefaultMaxResident = 1024 << 20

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

	slots  chan struct{} // one load at a time
	queue  sync.Mutex    // serializes the queue's count and write
	tipSeq int64         // the last warm request's sequence number, under queue

	mu     sync.Mutex
	loaded map[string]*loading // by head directory
	// failures remembers heads whose load failed, for failedLoad.
	failures map[string]failure
	// resident remembers each group's estimated heap once loaded, evicted or not, so a search
	// can tell whether its modules fit the cache together (answerByModule).
	resident map[string]int64
	order    []string // least recently used first

	usedMu sync.Mutex
	used   map[string]time.Time // when each head was last marked used, by repo and sha
	// afterStatus, when set, runs right after an index request reads the head's status (tests).
	afterStatus func()
}

// markEvery is how often one head's use marker is refreshed; the worker keeps any head used within
// an hour, so a minute's staleness never exposes a head a query holds.
const markEvery = time.Minute

// markUsed refreshes a ready head's use marker, which keeps the worker from evicting it.
func (a *API) markUsed(repo, sha string) {
	key, now := repo+"\x00"+sha, time.Now()
	a.usedMu.Lock()
	if now.Sub(a.used[key]) < markEvery {
		a.usedMu.Unlock()
		return
	}
	a.usedMu.Unlock()
	if err := a.store.MarkUsed(repo, sha, now); err != nil {
		if !errors.Is(err, fs.ErrNotExist) { // a head never indexed, or removed, has nothing to mark
			a.logf("marking %s@%s used: %v", repo, sha, err)
		}
		return // not remembered: the next use tries again
	}
	a.usedMu.Lock()
	if len(a.used) >= 4096 {
		a.used = map[string]time.Time{}
	}
	a.used[key] = now
	a.usedMu.Unlock()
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
		failures: map[string]failure{}, resident: map[string]int64{}, slots: make(chan struct{}, 1), used: map[string]time.Time{}}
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
	// Marked before the status is read: the worker checks the mark just before it removes a head, and
	// again just after, so either it keeps the head or the status read below finds it gone and queues
	// it again. Asked for again, warm or not, means still wanted.
	a.markUsed(body.Repo, body.SHA)
	// The status is read and acted on under one lock, so no other request of this API (a newer
	// warm head superseding this one, say) changes the queue between the two.
	a.queue.Lock()
	st, code, msg := a.admit(body.Repo, body.SHA, body.Warm)
	a.queue.Unlock()
	if msg != "" {
		errorJSON(w, code, msg)
		return
	}
	writeJSON(w, code, st)
}

// admit decides a POST /v1/index under the queue lock: the head's status as it stands, or the
// head queued, and the HTTP code; msg is set for an error.
func (a *API) admit(repo, sha string, warm bool) (st Status, code int, msg string) {
	st, err := a.store.Status(repo, sha)
	if err != nil {
		return st, http.StatusInternalServerError, "status unreadable"
	}
	if a.afterStatus != nil {
		a.afterStatus()
	}
	// A warm request names its repository's default-branch head. For a repository code-intel
	// fetches, eviction keeps that head's index as a checkout's ref tip would be kept. The API
	// never writes the tip, nor puts one into an existing queue entry: a new queue entry for the head carries
	// this request's sequence number, and the worker records the tip once the head is indexed.
	// A head that already has a state (indexed, queued or running, for a review or warm) gets a
	// record of the request's number of its own instead (NoteTip), which the worker applies once
	// the head is indexed: so the newest warm request's number holds even when its head's entry
	// carries an older one, or none.
	var tip int64
	if warm {
		// From the clock, and above the last one, the recorded tip's and any pending note's,
		// whatever the clock did.
		a.tipSeq = max(time.Now().UnixNano(), a.tipSeq+1, a.store.TipFloor(repo)+1)
		tip = a.tipSeq
		switch st.State {
		case StateReady, StateQueued, StateRunning:
			err := a.store.NoteTip(repo, sha, tip, a.cfg.MaxQueue)
			// The note is what would make this head the tip, so a head that is not the recorded
			// tip is told when the bound refused it, not answered as if the tip were taken; it
			// can warm again once the worker has applied what is pending. The recorded tip's
			// head asks for nothing new: its note would only carry this request's number, so it
			// is answered with its status whatever the bound holds.
			if errors.Is(err, errQueueFull) && a.store.TipHead(repo) != sha {
				return st, http.StatusTooManyRequests, "too many tip notes are pending: " + err.Error()
			}
			if err != nil {
				a.logf("noting the tip of %s: %v", repo, err)
			}
		}
	}
	switch {
	case st.State == StateRunning || st.State == StateQueued,
		// A failed head is retried, but not more often than failedRetry, and not after
		// maxAttempts: a commit that kills the worker would otherwise stall the queue for good.
		// A warm request retries only a failure that spent no attempt (the fetch service or the
		// forge was unavailable): it never spends one of a head's attempts.
		st.State == StateFailed && (warm && !st.Unavailable || time.Since(st.Updated) < failedRetry ||
			st.Attempts >= maxAttempts),
		// A ready head stays as it is, failed units and all: re-indexing it would take down
		// the answers that work, and most unit failures repeat.
		st.State == StateReady:
		if st.State == StateQueued && !warm {
			// A review now waits for a head queued warm: it leaves the warm tier, in its place.
			// A running head is left to finish: a warm run is never preempted.
			if err := a.store.Promote(repo, sha); err != nil {
				return st, http.StatusInternalServerError, "could not queue"
			}
		}
		return st, http.StatusOK, ""
	}
	// not indexed, or failed long enough ago: (re)queue.
	enqueue := a.store.Enqueue
	if warm {
		// Fail closed: a volume that is short of room, or that cannot be measured, takes no warm head.
		if free, err := a.free(); err != nil || free < a.cfg.WarmMinFree {
			return st, http.StatusTooManyRequests, "the index volume has too little room to warm"
		}
		enqueue = func(repo, sha string, limit, repos int, now time.Time) error {
			return a.store.EnqueueTip(repo, sha, tip, limit, repos, now)
		}
	}
	if err := enqueue(repo, sha, a.cfg.MaxQueue, len(a.repos), time.Now()); err != nil {
		if errors.Is(err, errQueueFull) || errors.Is(err, errRepoQueueFull) {
			return st, http.StatusTooManyRequests, err.Error()
		}
		return st, http.StatusInternalServerError, "could not queue"
	}
	st.State = StateQueued
	return st, http.StatusAccepted, ""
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
	// Marked before the status is read, as in head: the worker either sees the mark and keeps the
	// head, or removed it first and the status below says so.
	a.markUsed(q.Repo, q.SHA)
	st, err := a.store.Status(q.Repo, q.SHA)
	if err != nil || st.State != StateReady {
		return Result{Status: StatusNotIndexed}
	}
	dir := a.store.HeadDir(q.Repo, q.SHA)
	var res Result
	var head *Head
	var unsearched []string
	if a.byModule(st) {
		res, head, unsearched, err = a.answerByModule(ctx, dir, st, kind, q.Position, limit)
	} else if head, err = a.group(ctx, dir, st, ""); err == nil {
		res, err = ask(ctx, head, kind, q.Position, limit)
	}
	if err != nil {
		// A deadline while loading or querying: a partial answer is never returned.
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			return Result{Status: StatusTimeout}
		}
		a.logf("loading %s@%s: %v", q.Repo, q.SHA, err)
		return Result{Status: StatusNotIndexed}
	}
	if ctx.Err() != nil {
		// Past the deadline the answer is timeout, whatever the head holds.
		return Result{Status: StatusTimeout}
	}
	if head == nil {
		// No module of a head loaded by module holds the file or names the symbol's module.
		return Result{Status: res.Status, Incomplete: failedUnits(st)}
	}
	if res.Status == StatusNotFound && q.Path != "" && (unindexed(st, q.Path) ||
		!head.HasPath(q.Path) && languageOf[path.Ext(q.Path)] != "") {
		// The head is ready, but no indexer covered this file, its indexer failed, or the
		// indexer emitted nothing for it (outside tsconfig's include, another GOOS's build
		// constraint, a file the snapshot skipped): say so rather than "nothing there". The
		// answer goes on through the shared checks below, so it names the failed units.
		res = Result{Status: StatusNotIndexed}
	}
	// Some units failed, or were not searched: references (or a symbol's definition) there are
	// missing, so the answer says which, rather than passing for complete. All from the status
	// the load used: no further reads, and past the deadline the answer is timeout.
	res.Incomplete = append(failedUnits(st), unsearched...)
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

// head returns the decoded indexes of a ready head, loaded whole.
func (a *API) head(ctx context.Context, repo, sha string) (*Head, Status, string, error) {
	// Marked before the status is read, as for an index request: the worker either sees the mark and
	// keeps the head, or removed it first and the status below says so.
	a.markUsed(repo, sha)
	st, err := a.store.Status(repo, sha)
	if err != nil || st.State != StateReady {
		return nil, st, StatusNotIndexed, nil
	}
	h, err := a.group(ctx, a.store.HeadDir(repo, sha), st, "")
	return h, st, "", err
}

// group returns the decoded indexes of one load group of a ready head, loading them once: ""
// for the whole head, or a group of a head loaded module by module (groupStatus). A load that
// outlives the request goes on in the background, so the next query finds it. Loads run one
// at a time, a group still loading is never evicted, and no load starts while maxPending are
// waiting or running.
func (a *API) group(ctx context.Context, dir string, st Status, id string) (*Head, error) {
	key := groupKey(dir, st, id)
	a.mu.Lock()
	if f, failed := a.failures[key]; failed && time.Since(f.at) < f.ttl {
		a.mu.Unlock()
		return nil, f.err
	}
	l, ok := a.loaded[key]
	if !ok {
		// One load runs and one waits; a third new head is turned away (timeout) until one
		// finishes. Waiting entries hold no memory and evict nothing.
		if a.pending() >= maxPending {
			a.mu.Unlock()
			return nil, context.DeadlineExceeded
		}
		l = &loading{done: make(chan struct{})}
		a.loaded[key] = l
		a.order = append(a.order, key)
		go func() {
			a.slots <- struct{}{}
			defer func() { <-a.slots }()
			lctx, cancel := context.WithTimeout(context.Background(), a.cfg.LoadTimeout)
			defer cancel()
			start := time.Now()
			head, err := a.loader(lctx, dir, groupStatus(st, id))
			if err == nil {
				a.logf("loaded %s@%s %s: %d MiB of index, about %d MiB resident, in %.1fs", st.Repo, short(st.SHA),
					groupName(id), head.bytes>>20, head.Resident()>>20, time.Since(start).Seconds())
			}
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
				if len(a.resident) >= 4096 {
					// Forget all but what is loaded now: those are the estimates searches need.
					kept := map[string]int64{}
					for k := range a.loaded {
						if n, ok := a.resident[k]; ok {
							kept[k] = n
						}
					}
					a.resident = kept
				}
				a.resident[key] = head.Resident()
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
		return l.head, l.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func groupKey(dir string, st Status, id string) string {
	return dir + "\x00" + st.Updated.String() + "\x00" + id
}

// knownResident is the estimated heap of a group loaded before, whether still loaded or not.
func (a *API) knownResident(dir string, st Status, id string) (int64, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	n, ok := a.resident[groupKey(dir, st, id)]
	return n, ok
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

// evict drops the least recently used loaded heads beyond MaxLoaded, or beyond MaxResident
// bytes together, so memory holds at most that plus the one load running. The most recently
// used stays even alone over the budget: the query that loaded it is about to use it, and
// dropping it would only load it again for the next. Called with mu held.
func (a *API) evict() {
	finished, resident := 0, int64(0)
	for _, k := range a.order {
		if l := a.loaded[k]; done(l) {
			finished++
			if l.head != nil {
				resident += l.head.Resident()
			}
		}
	}
	over := func() bool {
		return finished > a.cfg.MaxLoaded || a.cfg.MaxResident > 0 && resident > a.cfg.MaxResident
	}
	for i := 0; over() && i < len(a.order)-1; {
		l := a.loaded[a.order[i]]
		if !done(l) {
			i++
			continue
		}
		if l.head != nil {
			resident -= l.head.Resident()
		}
		a.drop(a.order[i])
		finished--
	}
}

func done(l *loading) bool {
	select {
	case <-l.done:
		return true
	default:
		return false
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
	in := interner{}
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
		ix, err := decodeIndex(ctx, b, MaxOccurrences-occurrences, in)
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
