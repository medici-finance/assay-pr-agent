package main

// The indexing worker: takes the oldest waiting request, snapshots the commit, runs one indexer
// per unit with a deadline, and records the result. One request at a time, so the worker
// container's memory limit is the memory cap of the indexer it runs.

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime/debug"
	"strings"
	"sync/atomic"
	"time"
)

type Worker struct {
	store    *Store
	repos    Repos
	tools    Tools
	limits   Limits
	snapshot SnapshotLimits
	scratch  string        // emptyDir for snapshots and indexer scratch files
	total    time.Duration // the whole request: snapshot and every unit
	// only, when set, restricts indexing to these languages (the local index command).
	only map[string]bool
	logf func(string, ...any)
	// free is the share of the index volume left free (freeShare when nil); tests replace it.
	free func() (float64, error)
}

// Index builds the indexes of one head into its head directory and returns its status.
func (w *Worker) Index(ctx context.Context, req Request) Status {
	st := Status{Repo: req.Repo, SHA: req.SHA, Toolset: w.store.toolset.ID(), State: StateRunning, Updated: time.Now().UTC()}
	if prev, err := w.store.Status(req.Repo, req.SHA); err == nil {
		st.Attempts = prev.Attempts
	}
	st.Attempts++
	fail := func(err error) Status {
		st.State, st.Error, st.Updated = StateFailed, err.Error(), time.Now().UTC()
		return st
	}
	repo, ok := w.repos[req.Repo]
	if !ok {
		return fail(errors.New("repository not configured"))
	}
	if !fullSHA.MatchString(req.SHA) {
		return fail(errors.New("not a full commit id"))
	}
	if err := w.store.WriteStatus(st); err != nil {
		return fail(err)
	}
	parent := ctx
	ctx, cancel := context.WithTimeout(ctx, w.total)
	defer cancel()
	job, err := os.MkdirTemp(w.scratch, "job-")
	if err != nil {
		return fail(err)
	}
	defer func() {
		// On shutdown the status comes first: Loop removes leftover job directories on start,
		// and a large snapshot can take longer to delete than the grace period.
		if parent.Err() == nil {
			os.RemoveAll(job)
		}
	}()
	src := filepath.Join(job, "src")
	if err := os.Mkdir(src, 0o750); err != nil {
		return fail(err)
	}
	snap, err := TakeSnapshot(ctx, repo.Checkout, req.SHA, src, job, w.snapshot)
	st.Snapshot = &snap
	if err != nil {
		return fail(fmt.Errorf("snapshot: %w", err))
	}
	var over []Unit
	units, err := Detect(ctx, src, &over, func(lang string) bool {
		_, ok := w.store.toolset.Tool(lang)
		return ok && (w.only == nil || w.only[lang])
	})
	if err != nil {
		return fail(err)
	}
	for _, u := range units {
		snap.Language = append(snap.Language, u.Language+":"+u.Dir)
	}
	// Units over the module cap: one failed entry per unit would make status.json (read on
	// every query) and every answer's incomplete list grow with the repository. One entry per
	// language says how many; their files answer not_indexed, since no index holds them.
	overCount := map[string]int{}
	for _, u := range over {
		overCount[u.Language]++
	}
	for _, lang := range []string{"go", "rust"} {
		if n := overCount[lang]; n > 0 {
			tool, _ := w.store.toolset.Tool(lang)
			st.Indexers = append(st.Indexers, IndexerRun{Language: lang + ":(over the module limit)", Indexer: tool.Name,
				Version: tool.Version, State: "failed", Error: fmt.Sprintf("%d more units, over the limit of %d", n, maxModules)})
		}
	}
	head := w.store.HeadDir(req.Repo, req.SHA)
	if err := os.MkdirAll(head, 0o750); err != nil {
		return fail(err)
	}
	// Indexes an earlier attempt left are not this attempt's: a unit that fails now must not
	// leave its old file behind, unlisted and never deleted.
	if old, err := filepath.Glob(filepath.Join(head, "*.scip")); err == nil {
		for _, f := range old {
			os.Remove(f)
		}
	}
	var total int64
	occurrences := 0
	for i, u := range units {
		if ctx.Err() != nil {
			// Out of time: the units already indexed stand, the rest are recorded as timed out.
			for _, rest := range units[i:] {
				tool, _ := w.store.toolset.Tool(rest.Language)
				st.Indexers = append(st.Indexers, IndexerRun{Language: rest.Label(), Indexer: tool.Name, Version: tool.Version,
					State: "timeout", Error: "the commit's time limit was reached first"})
			}
			break
		}
		tool, _ := w.store.toolset.Tool(u.Language)
		work := filepath.Join(job, fmt.Sprintf("unit-%d", i))
		out := filepath.Join(head, u.OutputName())
		if total >= w.limits.MaxOutput || occurrences >= MaxOccurrences {
			// Nothing left of the head's budget: running the indexer could only be thrown away.
			st.Indexers = append(st.Indexers, IndexerRun{Language: u.Label(), Indexer: tool.Name, Version: tool.Version,
				State: "failed", Error: "the head's size budget was spent by earlier units"})
			continue
		}
		// The API loads a head's indexes together: each unit gets what the others left.
		res := w.runUnit(ctx, u, tool, req, src, work, out, w.limits.MaxOutput-total, MaxOccurrences-occurrences)
		total += res.Bytes
		occurrences += res.occurrences
		st.Indexers = append(st.Indexers, res)
		os.RemoveAll(work)
		w.logf("%s@%s %s:%s %s in %.1fs (%d documents, %d bytes, peak %d MiB)%s", req.Repo, req.SHA[:12],
			u.Language, u.Dir, res.State, res.Seconds, res.Documents, res.Bytes, res.PeakRSS>>20, suffix(res.Error))
	}
	st.State, st.Updated = StateFailed, time.Now().UTC()
	for _, r := range st.Indexers {
		if r.State == "ok" {
			st.State = StateReady
		}
	}
	if len(units) == 0 {
		st.Error = "no language this service indexes"
	}
	return st
}

func suffix(s string) string {
	if s == "" {
		return ""
	}
	return ": " + s
}

func (w *Worker) runUnit(ctx context.Context, u Unit, tool Tool, req Request, src, work, out string, budget int64,
	occurrenceBudget int) (res IndexerRun) {
	res = IndexerRun{Language: u.Label(), Indexer: tool.Name, Version: tool.Version}
	start := time.Now()
	defer func() { res.Seconds = time.Since(start).Seconds() }()
	// The indexer writes into scratch, not the index volume: a runaway output fills the
	// emptyDir (and gets the pod evicted) rather than the volume every head shares.
	tmp := filepath.Join(work, "out.scip")
	steps, err := plan(u, w.tools, w.limits, req.Repo, req.SHA, src, work, tmp)
	if err != nil {
		res.State, res.Error = "failed", err.Error()
		return res
	}
	uctx, cancel := context.WithTimeout(ctx, w.limits.Timeout)
	defer cancel()
	var output strings.Builder
	logw := &limitedWriter{w: &output, left: 2048}
	for _, s := range steps {
		rss, err := run(uctx, s, logw)
		res.PeakRSS = max(res.PeakRSS, rss)
		if exitedWithCode(err) && uctx.Err() == nil && withGoFlag(&s, "-mod=vendor", "-mod=mod") {
			// A vendor tree that does not match go.mod fails the whole module in vendor mode;
			// without it the module's own packages still index.
			w.logf("%s %s: vendor mode failed, retrying with -mod=mod", req.Repo, u.Language)
			os.Remove(tmp)
			rss, err = run(uctx, s, logw)
			res.PeakRSS = max(res.PeakRSS, rss)
		}
		if err != nil {
			res.State = "failed"
			if errors.Is(err, context.DeadlineExceeded) {
				res.State = "timeout"
			}
			// Callers see only the exit status; the indexer's own output can name files outside
			// the snapshot, so it goes to the worker's log only.
			res.Error = err.Error()
			w.logf("%s %s output: %s", req.Repo, u.Language, lastLine(output.String()))
			os.Remove(tmp)
			return res
		}
	}
	info, err := os.Stat(tmp)
	if err != nil {
		res.State, res.Error = "failed", "no index written"
		return res
	}
	if info.Size() > budget {
		os.Remove(tmp)
		res.State, res.Error = "failed", fmt.Sprintf("index of %d bytes is over what is left of the head's %d byte limit",
			info.Size(), w.limits.MaxOutput)
		return res
	}
	occurrences := 0
	b, err := os.ReadFile(tmp)
	if err == nil {
		var ix *Index
		// The head's occurrences are loaded together: each unit gets what the others left.
		// Checked on its own clock: an indexer that finished is not lost to the commit's deadline
		// passing during the check.
		dctx, dcancel := context.WithTimeout(context.Background(), time.Minute)
		ix, err = DecodeIndexLimit(dctx, b, occurrenceBudget)
		dcancel()
		if err == nil {
			res.Documents, occurrences = len(ix.Documents), ix.Occurrences
			res.Prefix, err = documentPrefix(ix.ProjectRoot, src)
		}
	}
	debug.FreeOSMemory() // the decoded copy is garbage now; give it back before the next indexer
	if err != nil {
		os.Remove(tmp)
		res.State, res.Error = "failed", "unreadable index: "+err.Error()
		return res
	}
	if res.Documents == 0 {
		res.State, res.Error = "failed", "the index has no documents"
		return res
	}
	if err := publish(tmp, out); err != nil {
		res.State, res.Error = "failed", err.Error()
		return res
	}
	// Only a published index counts against the head's budgets.
	res.State, res.Bytes, res.File, res.occurrences = "ok", info.Size(), filepath.Base(out), occurrences
	return res
}

func lastLine(s string) string {
	s = strings.TrimSpace(s)
	if i := strings.LastIndexByte(s, '\n'); i >= 0 {
		s = s[i+1:]
	}
	if len(s) > 300 {
		s = s[:300]
	}
	return s
}

// publish copies an index from scratch into the head directory, atomically.
func publish(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	tmp, err := os.CreateTemp(filepath.Dir(dst), ".tmp-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := io.Copy(tmp, in); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), dst)
}

// Loop processes requests until ctx ends, polling the queue.
func (w *Worker) Loop(ctx context.Context, poll time.Duration) {
	// A worker that was killed leaves its job directory behind; the emptyDir outlives it.
	if old, err := filepath.Glob(filepath.Join(w.scratch, "job-*")); err == nil {
		for _, dir := range old {
			os.RemoveAll(dir)
		}
	}
	for ctx.Err() == nil {
		req, path, ok := w.store.Next()
		if !ok {
			select {
			case <-ctx.Done():
			case <-time.After(poll):
			}
			continue
		}
		// A head still marked running was being indexed when the worker died, most likely
		// killed for memory. Running it again would kill it again and block the queue.
		if st, err := w.store.Status(req.Repo, req.SHA); err == nil && st.State == StateReady {
			removeOrWait(ctx, path, poll) // already indexed: a leftover entry must not rebuild it
			continue
		}
		if st, err := w.store.Status(req.Repo, req.SHA); err == nil && (st.State == StateRunning ||
			st.Attempts >= maxAttempts) {
			st.State, st.Updated = StateFailed, time.Now().UTC()
			st.Error = "the worker stopped while indexing this commit (out of memory or time?)"
			if err := w.store.WriteStatus(st); err != nil {
				log.Printf("status for %s@%s: %v", req.Repo, req.SHA, err)
				select {
				case <-ctx.Done():
				case <-time.After(poll):
				}
				continue
			}
			removeOrWait(ctx, path, poll)
			continue
		}
		if req.Warm && !w.roomToWarm() {
			// The volume filled since the request was accepted: a warm head is dropped, never run.
			removeOrWait(ctx, path, poll)
			continue
		}
		run, yielded, stop := w.yieldable(ctx, req, path, poll)
		st := w.Index(run, req)
		stop()
		if yielded() {
			// Index leaves its job directory to a cancelled run's caller, finished or not: it goes
			// before the review starts, so two snapshots never share the scratch volume.
			if old, err := filepath.Glob(filepath.Join(w.scratch, "job-*")); err == nil {
				for _, dir := range old {
					os.RemoveAll(dir)
				}
			}
		}
		if yielded() && ctx.Err() == nil && !complete(st) {
			// A warm run gave the worker up to a waiting review: it is queued again, not counted as
			// an attempt, and its entry stays, behind the review. What it wrote goes: the indexes it
			// published (no status lists them) and its job directory.
			st.State, st.Indexers, st.Error, st.Updated = StateQueued, nil, "", time.Now().UTC()
			st.Attempts--
			if err := w.store.WriteStatus(st); err != nil {
				log.Printf("status for %s@%s: %v", req.Repo, req.SHA, err)
			}
			w.store.Restore(req, path, DefaultAPIConfig.MaxQueue, len(w.repos))
			if published, err := filepath.Glob(filepath.Join(w.store.HeadDir(req.Repo, req.SHA), "*.scip")); err == nil {
				for _, file := range published {
					os.Remove(file)
				}
			}
			continue
		}
		if ctx.Err() != nil && !complete(st) {
			// Shutting down: the request stays queued and runs again. Its status says queued,
			// keeping the attempt count, so the next worker neither takes it for a run that
			// killed the worker nor retries it past maxAttempts.
			// An interrupted run is not an attempt.
			st.State, st.Indexers, st.Error, st.Updated = StateQueued, nil, "", time.Now().UTC()
			st.Attempts--
			if err := w.store.WriteStatus(st); err != nil {
				log.Printf("status for %s@%s: %v", req.Repo, req.SHA, err)
			}
			return
		}
		if err := w.store.WriteStatus(st); err != nil {
			// Left queued: the next pass finds it running and records it failed.
			log.Printf("status for %s@%s: %v", req.Repo, req.SHA, err)
			select {
			case <-ctx.Done():
			case <-time.After(poll):
			}
			continue
		}
		removeOrWait(ctx, path, poll)
	}
}

// roomToWarm reports at least WarmMinFree of the index volume free; an unreadable volume has none.
func (w *Worker) roomToWarm() bool {
	free := w.free
	if free == nil {
		free = func() (float64, error) { return freeShare(w.store.root) }
	}
	share, err := free()
	return err == nil && share >= DefaultAPIConfig.WarmMinFree
}

// yieldable gives a warm request's run a context that ends as soon as a review-time request
// waits, so warming never holds the worker from a review. For a review-time request it is ctx.
func (w *Worker) yieldable(ctx context.Context, req Request, own string, poll time.Duration) (context.Context, func() bool, func()) {
	if !req.Warm {
		return ctx, func() bool { return false }, func() {}
	}
	run, cancel := context.WithCancel(ctx)
	var yielded atomic.Bool
	done := make(chan struct{})
	go func() {
		tick := time.NewTicker(poll)
		defer tick.Stop()
		for {
			select {
			case <-done:
				return
			case <-run.Done():
				return
			case <-tick.C:
				other, promoted := w.store.ReviewWaiting(own)
				if promoted {
					return // a review now waits for this very head: it runs to the end
				}
				if other {
					yielded.Store(true)
					cancel()
					return
				}
			}
		}
	}()
	return run, yielded.Load, func() { close(done); cancel() }
}

// documentPrefix is where an index's document paths start, relative to the snapshot root:
// indexers write them relative to their project root, which for a Go module or a Cargo
// workspace in a subdirectory is that subdirectory.
func documentPrefix(projectRoot, src string) (string, error) {
	u, err := url.Parse(projectRoot)
	if err != nil || u.Scheme != "file" {
		return "", fmt.Errorf("project root %q is not a file URI", projectRoot)
	}
	root, err := filepath.EvalSymlinks(src)
	if err != nil {
		return "", err
	}
	dir := filepath.Clean(u.Path)
	if real, err := filepath.EvalSymlinks(dir); err == nil {
		dir = real
	}
	rel, err := filepath.Rel(root, dir)
	if err != nil || rel == ".." || strings.HasPrefix(rel, "../") {
		return "", fmt.Errorf("project root %q is outside the snapshot", projectRoot)
	}
	if rel == "." {
		return "", nil
	}
	return filepath.ToSlash(rel), nil
}

// withGoFlag replaces GOFLAGS=from with GOFLAGS=to in a step's environment, reporting whether it did.
func withGoFlag(s *step, from, to string) bool {
	for i, e := range s.env {
		if e == "GOFLAGS="+from {
			env := append([]string(nil), s.env...)
			env[i] = "GOFLAGS=" + to
			s.env = env
			return true
		}
	}
	return false
}

// complete reports whether a run finished whole: ready with every unit indexed. Such a run
// stands even when a shutdown arrives just after it.
func complete(st Status) bool {
	if st.State != StateReady {
		return false
	}
	for _, r := range st.Indexers {
		if r.State != "ok" {
			return false
		}
	}
	return true
}

// removeOrWait removes a queue entry; if it cannot, it waits a poll interval so the loop does
// not spin on an entry it keeps picking up.
func removeOrWait(ctx context.Context, path string, poll time.Duration) {
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		log.Printf("queue entry %s: %v", filepath.Base(path), err)
		select {
		case <-ctx.Done():
		case <-time.After(poll):
		}
	}
}

// exitedWithCode reports a process that exited on its own with a non-zero status, as opposed
// to one killed by a signal (out of memory, say): only the former is worth another mode.
func exitedWithCode(err error) bool {
	var exit *exec.ExitError
	return errors.As(err, &exit) && exit.ExitCode() > 0
}
