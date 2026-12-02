package main

// The index volume, shared by the API container and the indexing worker:
//
//	queue/<head id>.json                       a request the worker has not finished
//	indexes/<repo id>/<sha>/<toolset>/status.json
//	indexes/<repo id>/<sha>/<toolset>/<language>.scip
//
// The toolset id hashes every indexer's name and version, so an index is stored by (repo, sha,
// indexer versions): an image with other indexers neither reads nor overwrites it.

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

// Tool is one pinned indexer, as the image's toolset file lists it.
type Tool struct {
	Language string `json:"language"`
	Name     string `json:"name"`
	Version  string `json:"version"`
}

type Toolset struct {
	Tools []Tool `json:"tools"`
	// Runtime names what else shapes an index: the Go toolchain, JDK, Node and Cargo the
	// indexers run on, and a revision of the worker's own indexing rules. It is part of the id.
	Runtime string `json:"runtime,omitempty"`
	id      string
}

func (t *Toolset) ID() string { return t.id }

// NewToolset sorts the tools and derives the id.
func NewToolset(tools []Tool, runtime ...string) (*Toolset, error) {
	ts := &Toolset{Tools: append([]Tool(nil), tools...), Runtime: strings.Join(runtime, " ")}
	sort.Slice(ts.Tools, func(i, j int) bool { return ts.Tools[i].Language < ts.Tools[j].Language })
	seen := map[string]bool{}
	for _, t := range ts.Tools {
		if !languageName.MatchString(t.Language) || t.Name == "" || t.Version == "" || seen[t.Language] {
			return nil, fmt.Errorf("toolset: invalid or repeated entry %+v", t)
		}
		seen[t.Language] = true
	}
	b, _ := json.Marshal(ts.Tools)
	if ts.Runtime != "" {
		b = append(b, ts.Runtime...)
	}
	sum := sha256.Sum256(b)
	ts.id = hex.EncodeToString(sum[:])[:16]
	return ts, nil
}

func LoadToolset(path string) (*Toolset, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var raw Toolset
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, fmt.Errorf("toolset %s: %w", path, err)
	}
	return NewToolset(raw.Tools, raw.Runtime)
}

func (t *Toolset) Tool(language string) (Tool, bool) {
	for _, tool := range t.Tools {
		if tool.Language == language {
			return tool, true
		}
	}
	return Tool{}, false
}

var (
	languageName = regexp.MustCompile(`^[a-z]{1,16}$`)
	// A full object name: SHA-1 or SHA-256. Abbreviations and ref names are refused, so a
	// request always names one immutable tree.
	fullSHA = regexp.MustCompile(`^(?:[0-9a-f]{40}|[0-9a-f]{64})$`)
)

// Repo is one repository the service may index, by the name callers use.
type Repo struct {
	Name     string `json:"name"`
	Checkout string `json:"checkout"`
}

type Repos map[string]Repo

// LoadRepos reads {"repos": [{"name": ..., "checkout": ...}]}. Callers can only name a
// repository listed here; they never pass a path.
func LoadRepos(path string) (Repos, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var raw struct {
		Repos []Repo `json:"repos"`
	}
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, fmt.Errorf("repos %s: %w", path, err)
	}
	out := Repos{}
	for _, r := range raw.Repos {
		if r.Name == "" || len(r.Name) > 256 || !filepath.IsAbs(r.Checkout) {
			return nil, fmt.Errorf("repos %s: each entry needs a name (at most 256 bytes) and an absolute checkout", path)
		}
		if _, dup := out[r.Name]; dup {
			return nil, fmt.Errorf("repos %s: %q is listed twice", path, r.Name)
		}
		out[r.Name] = r
	}
	return out, nil
}

// Head states.
const (
	StateQueued  = "queued"
	StateRunning = "running"
	StateReady   = "ready"
	StateFailed  = "failed"
)

type IndexerRun struct {
	Language string `json:"language"`
	Indexer  string `json:"indexer"`
	Version  string `json:"version"`
	State    string `json:"state"` // ok, failed, timeout
	// File is the index file in the head directory; set only when State is ok.
	File string `json:"file,omitempty"`
	// Prefix is the directory, relative to the repository root, that the index's document
	// paths are relative to ("" for the root). The API prepends it.
	Prefix    string  `json:"prefix,omitempty"`
	Seconds   float64 `json:"seconds"`
	Bytes     int64   `json:"bytes,omitempty"`
	Documents int     `json:"documents,omitempty"`
	// PeakRSS is the child's maximum resident set in bytes, where the platform reports it.
	PeakRSS int64 `json:"peak_rss,omitempty"`
	// occurrences counts the index's occurrences, for the head's budget; not stored.
	occurrences int
	Error       string `json:"error,omitempty"`
}

type Status struct {
	Repo    string    `json:"repo"`
	SHA     string    `json:"sha"`
	Toolset string    `json:"toolset"`
	State   string    `json:"state"`
	Updated time.Time `json:"updated"`
	// Attempts counts the runs of this head, including one the worker died in.
	Attempts int          `json:"attempts,omitempty"`
	Snapshot *Snapshot    `json:"snapshot,omitempty"`
	Indexers []IndexerRun `json:"indexers,omitempty"`
	Error    string       `json:"error,omitempty"`
}

type Request struct {
	Repo      string    `json:"repo"`
	SHA       string    `json:"sha"`
	Requested time.Time `json:"requested"`
	// Warm marks a request made ahead of a review (on push, nightly) rather than by one: it waits
	// behind every review-time request and holds at most half the queue.
	Warm bool `json:"warm,omitempty"`
}

type Store struct {
	root    string
	toolset *Toolset
	// lastRepo is the repository Next returned last.
	mu       sync.Mutex
	lastRepo string
}

func repoID(name string) string {
	sum := sha256.Sum256([]byte(name))
	return hex.EncodeToString(sum[:])[:24]
}

func (s *Store) HeadDir(repo, sha string) string {
	return filepath.Join(s.root, "indexes", repoID(repo), sha, s.toolset.ID())
}

func (s *Store) queuePath(repo, sha string) string {
	return filepath.Join(s.root, "queue", repoID(repo)+"-"+sha+"-"+s.toolset.ID()+".json")
}

// writeAtomic writes through a temporary file and a rename, so a reader never sees half a file.
func writeAtomic(path string, data []byte) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o750); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tmp-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

func (s *Store) WriteStatus(st Status) error {
	st.Toolset = s.toolset.ID()
	b, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomic(filepath.Join(s.HeadDir(st.Repo, st.SHA), "status.json"), b)
}

// Status reports a head's state: its status file, else queued if a request waits, else
// not_indexed.
func (s *Store) Status(repo, sha string) (Status, error) {
	b, err := os.ReadFile(filepath.Join(s.HeadDir(repo, sha), "status.json"))
	if err == nil {
		var st Status
		if err := json.Unmarshal(b, &st); err != nil {
			return Status{}, err
		}
		_, qerr := os.Stat(s.queuePath(repo, sha))
		switch {
		case st.State == StateFailed && qerr == nil:
			st.State = StateQueued // a failed head queued again, until the worker takes it
		case st.State == StateQueued && qerr != nil:
			// Written by a worker that shut down mid-run, but its request is gone (moved to
			// another toolset's queue, say): not queued, so a new request queues it.
			st.State = StatusNotIndexed
		}
		return st, nil
	}
	if !errors.Is(err, fs.ErrNotExist) {
		return Status{}, err
	}
	if _, err := os.Stat(s.queuePath(repo, sha)); err == nil {
		return Status{Repo: repo, SHA: sha, Toolset: s.toolset.ID(), State: StateQueued}, nil
	}
	return Status{Repo: repo, SHA: sha, Toolset: s.toolset.ID(), State: StatusNotIndexed}, nil
}

var (
	errQueueFull     = errors.New("the index queue is full")
	errRepoQueueFull = errors.New("this repository's share of the index queue is full")
)

// Enqueue adds a review-time request unless one is already waiting. It refuses beyond limit
// waiting requests, or beyond limit/repos for one repository, unless a warm entry can make room:
// warm entries yield to review-time ones. A warm entry already waiting for the head is made a
// review-time one, keeping its place.
func (s *Store) Enqueue(repo, sha string, limit, repos int, now time.Time) error {
	if _, err := os.Stat(s.queuePath(repo, sha)); err == nil {
		return s.Promote(repo, sha)
	}
	return s.enqueue(repo, sha, limit, repos, now, false)
}

// PromoteRunning makes the run of a head a review now waits for its own: it promotes the head's
// warm entry, or, when a newer warm head or a review took that entry's place, queues a review-time
// one at the same path. Either way the run sees its entry review-time and no longer yields. A head
// no longer running (the worker writes its status before removing its entry) is only promoted.
func (s *Store) PromoteRunning(repo, sha string, limit, repos int, now time.Time) error {
	if st, err := s.Status(repo, sha); err != nil || st.State != StateRunning {
		return s.Promote(repo, sha)
	}
	return s.Enqueue(repo, sha, limit, repos, now)
}

// Promote makes a warm entry waiting for the head a review-time one, keeping its place. With
// no entry it does nothing: it never queues a head the worker has just taken or finished.
func (s *Store) Promote(repo, sha string) error {
	path := s.queuePath(repo, sha)
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var r Request
	if json.Unmarshal(b, &r) != nil || !r.Warm {
		return nil
	}
	r.Warm = false
	b, _ = json.Marshal(r)
	if _, err := os.Stat(path); err != nil {
		return nil // taken meanwhile
	}
	return writeAtomic(path, b)
}

// EnqueueWarm adds a warm request: one made ahead of a review (on push, nightly) for a
// repository's synced head. It replaces the repository's older warm entries, which name heads
// since superseded, and is refused once warm entries hold half the queue, or when the queue or
// the repository's share is full. A review-time request takes a warm entry's place when it
// needs one, so warming never stands in a review's way.
func (s *Store) EnqueueWarm(repo, sha string, limit, repos int, now time.Time) error {
	path := s.queuePath(repo, sha)
	if _, err := os.Stat(path); err == nil {
		return nil
	}
	return s.enqueue(repo, sha, limit, repos, now, true)
}

type queueEntry struct {
	path string
	req  Request
}

// entries reads this toolset's queue. An unreadable entry is left out (the worker removes junk).
func (s *Store) entries() []queueEntry {
	dir := filepath.Join(s.root, "queue")
	names, err := os.ReadDir(dir)
	if err != nil {
		return nil
	}
	suffix := "-" + s.toolset.ID() + ".json"
	var out []queueEntry
	for _, n := range names {
		if !strings.HasSuffix(n.Name(), suffix) {
			continue
		}
		p := filepath.Join(dir, n.Name())
		b, err := os.ReadFile(p)
		var r Request
		if err != nil || json.Unmarshal(b, &r) != nil {
			continue
		}
		out = append(out, queueEntry{p, r})
	}
	return out
}

// writeEntry writes a queue entry; tests replace it.
var writeEntry = writeAtomic

// Restore puts back the entry of a yielded warm run that a review took the place of meanwhile,
// so the head runs after the reviews. A newer warm entry for the repository supersedes it, and it
// is admitted as a warm request is, within the queue's limit, the repository's share and the warm
// half, or dropped: warming is best-effort.
func (s *Store) Restore(req Request, path string, limit, repos int) {
	if _, err := os.Stat(path); err == nil {
		return
	}
	for _, e := range s.entries() {
		if e.req.Warm && e.req.Repo == req.Repo {
			return
		}
	}
	s.enqueue(req.Repo, req.SHA, limit, repos, req.Requested, true)
}

// ReviewWaiting reports a review-time request waiting in this toolset's queue besides the entry
// at own (the run asking), and whether own itself has become a review-time request.
func (s *Store) ReviewWaiting(own string) (other, promoted bool) {
	for _, e := range s.entries() {
		if e.req.Warm {
			continue
		}
		if e.path == own {
			promoted = true
		} else {
			other = true
		}
	}
	return other, promoted
}

func (s *Store) enqueue(repo, sha string, limit, repos int, now time.Time, warm bool) error {
	path := s.queuePath(repo, sha)
	dir := filepath.Dir(path)
	names, err := os.ReadDir(dir)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	// A warm request replaces the repository's older warm entries: they are not counted, and go
	// only once the new one is accepted.
	var superseded []string
	if warm {
		for _, e := range s.entries() {
			if e.req.Warm && e.req.Repo == repo && e.path != path {
				superseded = append(superseded, e.path)
			}
		}
	}
	waiting, mine := -len(superseded), -len(superseded)
	for _, e := range names {
		if filepath.Ext(e.Name()) != ".json" {
			continue
		}
		waiting++
		if strings.HasPrefix(e.Name(), repoID(repo)+"-") {
			mine++
		}
	}
	share := max(1, limit/max(1, repos))
	if !warm && (waiting >= limit || mine >= share) {
		// A warm entry makes room: the oldest of this repository's when its share is full, else
		// the oldest of any.
		var oldest *queueEntry
		for _, e := range s.entries() {
			if e.req.Warm && (mine < share || e.req.Repo == repo) &&
				(oldest == nil || e.req.Requested.Before(oldest.req.Requested)) {
				oldest = &e
			}
		}
		if oldest != nil && os.Remove(oldest.path) == nil {
			waiting--
			if oldest.req.Repo == repo {
				mine--
			}
		}
	}
	if waiting >= limit {
		return errQueueFull
	}
	// Each configured repository may hold its share of the queue, so a caller allowed one
	// repository cannot fill it for the others; with one repository the share is all of it.
	if mine >= share {
		return errRepoQueueFull
	}
	if warm {
		warmWaiting := -len(superseded)
		for _, e := range s.entries() {
			if e.req.Warm {
				warmWaiting++
			}
		}
		if warmWaiting >= max(1, limit/2) {
			return errQueueFull
		}
	}
	b, _ := json.Marshal(Request{Repo: repo, SHA: sha, Requested: now.UTC(), Warm: warm})
	// The replacement first: a failed write keeps the entry it would have superseded.
	if err := writeEntry(path, b); err != nil {
		return err
	}
	for _, old := range superseded {
		os.Remove(old)
	}
	return nil
}

// Next returns the oldest waiting request and its queue file.
func (s *Store) Next() (Request, string, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.next(false)
}

func (s *Store) next(rescanned bool) (Request, string, bool) {
	moved := false
	dir := filepath.Join(s.root, "queue")
	entries, err := os.ReadDir(dir)
	if err != nil {
		return Request{}, "", false
	}
	var best Request
	var bestPath string
	bestOther := false
	suffix := "-" + s.toolset.ID() + ".json"
	for _, e := range entries {
		if filepath.Ext(e.Name()) != ".json" {
			continue
		}
		p := filepath.Join(dir, e.Name())
		if !strings.HasSuffix(e.Name(), suffix) {
			// Queued by an image with other indexers. Its head is indexed again under this
			// toolset only if this toolset has no state for it yet; a head this toolset already
			// indexed (or is indexing) is left as it is. Either way the stale entry goes.
			s.requeue(p)
			moved = true
			continue
		}
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		var r Request
		if json.Unmarshal(b, &r) != nil || !fullSHA.MatchString(r.SHA) {
			os.Remove(p) // not one this service wrote
			continue
		}
		// Review-time requests before warm ones. Then oldest first, but not the repository served
		// last while another has a request waiting: one repository's long runs cannot hold the
		// worker for all the others.
		other := r.Repo != s.lastRepo
		switch {
		case bestPath == "", best.Warm && !r.Warm:
			best, bestPath, bestOther = r, p, other
		case r.Warm && !best.Warm:
		case other && !bestOther || other == bestOther && r.Requested.Before(best.Requested):
			best, bestPath, bestOther = r, p, other
		}
	}
	if moved && !rescanned {
		return s.next(true) // the moved entries are candidates too
	}
	if bestPath != "" {
		s.lastRepo = best.Repo
	}
	return best, bestPath, bestPath != ""
}

// requeue moves a request another toolset queued to this toolset's queue, unless this toolset
// has already indexed that head, and removes the old entry.
func (s *Store) requeue(path string) {
	b, err := os.ReadFile(path)
	if err != nil {
		return // left for the next scan
	}
	var r Request
	if json.Unmarshal(b, &r) != nil || !fullSHA.MatchString(r.SHA) || r.Repo == "" {
		os.Remove(path)
		return
	}
	// Dropped only when this toolset has indexed (or failed) the head, or already has an entry.
	// Anything else, a status left by a run that stopped (queued with no entry, failed,
	// running), is moved: an accepted request is never discarded silently.
	st, err := s.Status(r.Repo, r.SHA)
	if err != nil {
		return // left for the next scan
	}
	_, queuedErr := os.Stat(s.queuePath(r.Repo, r.SHA))
	// Failed under this toolset is an explicit answer too: moving the request would skip the
	// retry gates (failedRetry, maxAttempts) and overwrite the failure's reason.
	if st.State != StateReady && st.State != StateFailed && queuedErr != nil {
		b, _ = json.Marshal(r) // keeps its place: Requested is unchanged
		if writeAtomic(s.queuePath(r.Repo, r.SHA), b) != nil {
			return // the old entry stays, so the request is not lost
		}
	}
	os.Remove(path)
}
