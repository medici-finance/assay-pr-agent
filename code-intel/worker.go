package main

// The indexing worker: takes the oldest waiting request, snapshots the commit, runs one indexer
// per unit with a deadline, and records the result. One request at a time, so the worker
// container's memory limit is the memory cap of the indexer it runs.

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/url"
	"os"
	"path/filepath"
	"strings"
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
}

// Index builds the indexes of one head into its head directory and returns its status.
func (w *Worker) Index(ctx context.Context, req Request) Status {
	st := Status{Repo: req.Repo, SHA: req.SHA, Toolset: w.store.toolset.ID(), State: StateRunning, Updated: time.Now().UTC()}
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
	ctx, cancel := context.WithTimeout(ctx, w.total)
	defer cancel()
	job, err := os.MkdirTemp(w.scratch, "job-")
	if err != nil {
		return fail(err)
	}
	defer os.RemoveAll(job)
	src := filepath.Join(job, "src")
	if err := os.Mkdir(src, 0o750); err != nil {
		return fail(err)
	}
	snap, err := TakeSnapshot(ctx, repo.Checkout, req.SHA, src, job, w.snapshot)
	st.Snapshot = &snap
	if err != nil {
		return fail(fmt.Errorf("snapshot: %w", err))
	}
	units, err := Detect(src, func(lang string) bool {
		_, ok := w.store.toolset.Tool(lang)
		return ok && (w.only == nil || w.only[lang])
	})
	if err != nil {
		return fail(err)
	}
	for _, u := range units {
		snap.Language = append(snap.Language, u.Language+":"+u.Dir)
	}
	head := w.store.HeadDir(req.Repo, req.SHA)
	if err := os.MkdirAll(head, 0o750); err != nil {
		return fail(err)
	}
	for i, u := range units {
		tool, _ := w.store.toolset.Tool(u.Language)
		work := filepath.Join(job, fmt.Sprintf("unit-%d", i))
		res := w.runUnit(ctx, u, tool, req, src, work, filepath.Join(head, u.OutputName()))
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

func (w *Worker) runUnit(ctx context.Context, u Unit, tool Tool, req Request, src, work, out string) (res IndexerRun) {
	res = IndexerRun{Language: u.Language, Indexer: tool.Name, Version: tool.Version}
	if u.Dir != "." {
		res.Language += ":" + u.Dir
	}
	start := time.Now()
	defer func() { res.Seconds = time.Since(start).Seconds() }()
	tmp := out + ".partial"
	os.Remove(tmp)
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
		if err != nil {
			res.State = "failed"
			if errors.Is(err, context.DeadlineExceeded) {
				res.State = "timeout"
			}
			res.Error = strings.TrimSpace(err.Error() + " " + lastLine(output.String()))
			os.Remove(tmp)
			return res
		}
	}
	info, err := os.Stat(tmp)
	if err != nil {
		res.State, res.Error = "failed", "no index written "+lastLine(output.String())
		return res
	}
	if info.Size() > w.limits.MaxOutput {
		os.Remove(tmp)
		res.State, res.Error = "failed", fmt.Sprintf("index of %d bytes is over the %d byte limit", info.Size(), w.limits.MaxOutput)
		return res
	}
	b, err := os.ReadFile(tmp)
	if err == nil {
		var ix *Index
		ix, err = DecodeIndex(ctx, b)
		if err == nil {
			res.Documents = len(ix.Documents)
			res.Prefix, err = documentPrefix(ix.ProjectRoot, src)
		}
	}
	if err != nil {
		os.Remove(tmp)
		res.State, res.Error = "failed", "unreadable index: "+err.Error()
		return res
	}
	if err := os.Rename(tmp, out); err != nil {
		res.State, res.Error = "failed", err.Error()
		return res
	}
	res.State, res.Bytes, res.File = "ok", info.Size(), filepath.Base(out)
	if res.Documents == 0 {
		res.State, res.File, res.Error = "failed", "", "the index has no documents "+lastLine(output.String())
		os.Remove(out)
	}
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

// Loop processes requests until ctx ends, polling the queue.
func (w *Worker) Loop(ctx context.Context, poll time.Duration) {
	for ctx.Err() == nil {
		req, path, ok := w.store.Next()
		if !ok {
			select {
			case <-ctx.Done():
			case <-time.After(poll):
			}
			continue
		}
		st := w.Index(ctx, req)
		if ctx.Err() != nil {
			return // shutting down: the request stays queued and runs again
		}
		if err := w.store.WriteStatus(st); err != nil {
			log.Printf("status for %s@%s: %v", req.Repo, req.SHA, err)
		}
		os.Remove(path)
	}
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
