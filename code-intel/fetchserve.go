package main

// The fetch service runs in a pod of its own (code-intel-fetch), the only code-intel pod that
// reaches the forge. It answers one request: given a configured repository and a commit id, it
// fetches the commit into its clone (fetch.go) and streams the commit's tree as a tar, made by the
// same code as a local snapshot. The worker extracts it with Extract, which treats it as
// untrusted: no absolute or climbing paths, no links, and the snapshot limits.
//
// Callers authenticate with a shared secret (the code-intel-fetch-auth Secret, mounted into the
// worker container and the fetch pod only). A TokenReview would need the fetch pod, the one with
// forge egress, to hold an API token and reach the API server; the secret needs neither.

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

// ErrFetchUnavailable is a snapshot the fetch service could not give for a reason that is not the
// commit's: the service unreachable, busy or misconfigured, the connection lost, a missing
// credential, a full clones volume. The head does not spend an attempt on it.
var ErrFetchUnavailable = errors.New("the fetch service is not available")

var (
	errVolumeFull   = errors.New("the clones volume is full")
	errNoCredential = errors.New("the repository's credential is not available")
)

// snapshotEntriesTrailer carries the number of tar entries sent, after the last one: a stream cut
// at an entry boundary still reads as a complete tar, so the count is what says it is whole.
const snapshotEntriesTrailer = "X-Snapshot-Entries"

// snapshotErrorTrailer, sent instead of the count, says the service could not read the tree it
// had started to send. That is the commit's (or the clone's), not the connection's: the head
// spends an attempt, as for any snapshot that fails.
const snapshotErrorTrailer = "X-Snapshot-Error"

// minAuthSecret is the shortest shared secret the service accepts.
const minAuthSecret = 32

type fetchRequest struct {
	Repo string `json:"repo"`
	// The remote the asker's repos.json names: a fetch service that read another refuses, rather
	// than send a commit of a remote the asker did not mean.
	Remote string `json:"remote"`
	SHA    string `json:"sha"`
}

type fetchError struct {
	Error       string `json:"error"`
	Unavailable bool   `json:"unavailable,omitempty"`
}

// FetchServer is the fetch service's HTTP side.
type FetchServer struct {
	f        *Fetcher
	repos    Repos
	authFile string         // the shared secret, read on every request so a rotation applies at once
	lim      SnapshotLimits // the same limits the worker applies
	stream   time.Duration  // streaming one snapshot, after the fetch
	slots    chan struct{}
	// stall bounds each read of the request and each write of the answer: a peer that stops
	// sending or reading loses its connection, and its slot, after this long.
	stall time.Duration
	logf  func(string, ...any)
	// ensure brings the commit into the clone and holds a read lease on it until release is
	// called: the Fetcher's EnsureLeased; tests replace it.
	ensure func(context.Context, Repo, string) (release func(), err error)
}

// maxFetchClients bounds the requests served at once; the worker makes one at a time.
const maxFetchClients = 4

func NewFetchServer(f *Fetcher, repos Repos, authFile string, lim SnapshotLimits, stream time.Duration) *FetchServer {
	return &FetchServer{f: f, repos: repos, authFile: authFile, lim: lim, stream: stream,
		slots: make(chan struct{}, maxFetchClients), stall: 30 * time.Second, logf: log.Printf, ensure: f.EnsureLeased}
}

func (s *FetchServer) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc("POST /v1/snapshot", s.snapshot)
	return mux
}

func readSecret(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	secret := strings.TrimSpace(string(b))
	if len(secret) < minAuthSecret || strings.ContainsAny(secret, "\r\n") {
		return "", fmt.Errorf("the shared secret must be one line of at least %d bytes", minAuthSecret)
	}
	return secret, nil
}

func (s *FetchServer) authorized(r *http.Request) bool {
	secret, err := readSecret(s.authFile)
	if err != nil {
		s.logf("fetch auth: %v", err)
		return false
	}
	given, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	return ok && subtle.ConstantTimeCompare([]byte(given), []byte(secret)) == 1
}

func refuse(w http.ResponseWriter, status int, unavailable bool, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(fetchError{Error: msg, Unavailable: unavailable})
}

func (s *FetchServer) snapshot(w http.ResponseWriter, r *http.Request) {
	rc := http.NewResponseController(w)
	// The request is read whole, within the stall bound, before it may take a slot: a peer that
	// stops sending holds no slot, only its own connection, and that not for long. Set before
	// anything is answered, so a refused request's unread body is not waited for without end.
	rc.SetReadDeadline(time.Now().Add(s.stall))
	if !s.authorized(r) {
		refuse(w, http.StatusUnauthorized, true, "unauthorized")
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 4097))
	if err != nil || len(body) > 4096 {
		refuse(w, http.StatusBadRequest, true, "bad request")
		return
	}
	// Cleared once the body is in: a read deadline that passes later ends the request's context,
	// and the fetch with it.
	rc.SetReadDeadline(time.Time{})
	var req fetchRequest
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		// Not the commit's fault: a worker and a fetch service of different versions, say.
		refuse(w, http.StatusBadRequest, true, "bad request")
		return
	}
	select {
	case s.slots <- struct{}{}:
		defer func() { <-s.slots }()
	default:
		refuse(w, http.StatusServiceUnavailable, true, "busy")
		return
	}
	repo, ok := s.repos[req.Repo]
	switch {
	case !ok || repo.Remote == "":
		refuse(w, http.StatusNotFound, true, "repository not configured for fetching")
		return
	case repo.Remote != req.Remote:
		refuse(w, http.StatusConflict, true, "the fetch service has another remote for this repository; restart both pods after changing repos.json")
		return
	case !fullSHA.MatchString(req.SHA):
		refuse(w, http.StatusBadRequest, false, "not a full commit id")
		return
	}
	// The request's context ends when the worker hangs up: the fetch stops with it.
	ctx := r.Context()
	release, err := s.ensure(ctx, repo, req.SHA)
	if err != nil {
		if ctx.Err() != nil {
			// The worker hung up, or the service is stopping: nothing to answer.
			panic(http.ErrAbortHandler)
		}
		// Only the forge saying it has no such commit is the commit's. Anything else (the forge
		// or the way to it, a credential, the volume, the clone itself) is not.
		if errors.Is(err, errNoSuchCommit) {
			refuse(w, http.StatusUnprocessableEntity, false, err.Error())
			return
		}
		refuse(w, http.StatusServiceUnavailable, true, err.Error())
		return
	}
	// Held until the snapshot is sent: no other request's fetch removes the clone under it.
	defer release()
	dir := ClonePath(s.f.root, repo, len(req.SHA) == 64)
	entries, err := snapshotEntries(ctx, dir, req.SHA, s.f.home, s.lim)
	if err != nil {
		if ctx.Err() != nil {
			panic(http.ErrAbortHandler) // the worker hung up, or the service is stopping
		}
		if !errors.Is(err, errSnapshotLimit) {
			// The fetch checked the commit, and git's connectivity check its tree: a listing
			// that fails anyway is git or the clone (killed, out of files), not the commit.
			refuse(w, http.StatusServiceUnavailable, true, "listing the tree: "+err.Error())
			return
		}
		refuse(w, http.StatusUnprocessableEntity, false, err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/x-tar")
	w.Header().Set("Trailer", snapshotEntriesTrailer+", "+snapshotErrorTrailer)
	w.WriteHeader(http.StatusOK)
	sctx, cancel := context.WithTimeout(ctx, s.stream)
	defer cancel()
	// Each write must finish within the stall bound and before the stream's deadline: a worker
	// that stops reading cannot hold the slot by blocking a write, which no context interrupts.
	out := &deadlineWriter{w: w, rc: rc, stall: s.stall, end: time.Now().Add(s.stream)}
	err = writeTar(sctx, out, dir, s.f.home, entries, s.lim)
	// net/http flushes the rest, the last chunk and the trailer after the handler returns, under
	// the write deadline in force then: one fresh stall bound, not what was left of the last write's.
	rc.SetWriteDeadline(time.Now().Add(s.stall))
	if err != nil {
		s.logf("%s@%s: streaming the snapshot: %v", req.Repo, req.SHA[:12], err)
		if sctx.Err() != nil || out.failed {
			// The worker hung up, the service is stopping, or the stream outran its deadline (a
			// slow network or worker): none of it the commit's.
			panic(http.ErrAbortHandler)
		}
		// Ended with the reason and no count: the worker never takes it for a whole snapshot.
		w.Header().Set(snapshotErrorTrailer, strings.Map(func(r rune) rune {
			if r < 0x20 || r == 0x7f {
				return ' '
			}
			return r
		}, err.Error()))
		return
	}
	w.Header().Set(snapshotEntriesTrailer, strconv.Itoa(len(entries)))
}

// httpServer serves the handler with a bound on reading the request's headers; its body is read
// through a 4 KiB limit, and the response is bounded by the fetch and stream deadlines. No
// ReadTimeout: once it passes, net/http ends the request's context, and with it a fetch or
// stream that legitimately runs longer.
func (s *FetchServer) httpServer(addr string) *http.Server {
	return &http.Server{Addr: addr, Handler: s.Handler(), ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout: 60 * time.Second, MaxHeaderBytes: 16 << 10}
}

// serveFetch is `code-intel fetch`: the fetch service, until ctx ends.
func serveFetch(ctx context.Context, addr string, s *FetchServer) error {
	if err := os.MkdirAll(s.f.root, 0o750); err != nil {
		return err
	}
	// Nothing is fetching yet: what a fetch service killed part way (out of memory, say) left in
	// any clone goes now, not only when its own repository is next asked for.
	clearAllLeftovers(s.f.root)
	srv := s.httpServer(addr)
	// Stopping ends every request's context, so a running fetch is killed rather than waited for.
	srv.BaseContext = func(net.Listener) context.Context { return ctx }
	failed := make(chan error, 1)
	go func() {
		s.logf("fetch service listening on %s (%d repositories with a remote)", addr, len(s.f.locks))
		if err := srv.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			failed <- err
		}
	}()
	select {
	case err := <-failed:
		return err
	case <-ctx.Done():
	}
	shutdown, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	return srv.Shutdown(shutdown)
}

// SnapshotClient asks the fetch service for a commit's tree and extracts it.
type SnapshotClient struct {
	URL      string // the fetch service's base URL
	AuthFile string // the shared secret
	Wait     time.Duration
	Client   *http.Client
}

func unavailable(format string, args ...any) error {
	return fmt.Errorf("%w: %s", ErrFetchUnavailable, fmt.Sprintf(format, args...))
}

// Snapshot writes the tree of sha into dir, which must exist and be empty, checking the stream
// as untrusted input: Extract's path and type rules and the snapshot limits, and the entry count
// the service sends after the last entry.
func (c *SnapshotClient) Snapshot(ctx context.Context, repo Repo, sha, dir string, lim SnapshotLimits) (Snapshot, error) {
	start := time.Now()
	if c.URL == "" {
		return Snapshot{}, unavailable("no fetch service address")
	}
	secret, err := readSecret(c.AuthFile)
	if err != nil {
		return Snapshot{}, unavailable("the shared secret: %v", err)
	}
	parent := ctx
	ctx, cancel := context.WithTimeout(ctx, c.Wait)
	defer cancel()
	// The worker stopping is reported as itself; the service taking longer than its own bounds
	// allow is not the commit's fault.
	gone := func(err error) error {
		if parent.Err() != nil {
			return parent.Err()
		}
		return unavailable("%v", err)
	}
	body, _ := json.Marshal(fetchRequest{Repo: repo.Name, Remote: repo.Remote, SHA: sha})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimSuffix(c.URL, "/")+"/v1/snapshot",
		bytes.NewReader(body))
	if err != nil {
		return Snapshot{}, unavailable("%v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+secret)
	client := c.Client
	if client == nil {
		client = fetchHTTPClient
	}
	resp, err := client.Do(req)
	if err != nil {
		return Snapshot{}, gone(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		var e fetchError
		if err := json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&e); err != nil || e.Error == "" {
			// Not the service's own answer (a route of another version, a proxy): not the commit's.
			return Snapshot{}, unavailable("%s", resp.Status)
		}
		if e.Unavailable || resp.StatusCode >= 500 || resp.StatusCode == http.StatusUnauthorized {
			return Snapshot{}, unavailable("%s", e.Error)
		}
		return Snapshot{}, errors.New(e.Error)
	}
	// Headers, extended headers (a long path takes several blocks) and padding for every entry the
	// limits allow, on top of the bytes: 8 KiB each, a path of several KiB included.
	limit := lim.MaxBytes + int64(lim.MaxFiles+1)*16*512 + 1<<20
	stream := &streamReader{r: io.LimitReader(resp.Body, limit)}
	snap, err := Extract(stream, dir, lim)
	snap.Seconds = time.Since(start).Seconds()
	if err != nil {
		if ctx.Err() != nil {
			return snap, gone(ctx.Err())
		}
		if stream.err != nil {
			// The stream broke (the service restarted, the connection dropped): not the commit's
			// fault. An error writing the snapshot here, or a tree over the limits, is.
			return snap, unavailable("the snapshot stream broke: %v", stream.err)
		}
		// The service may have said why it stopped, after what it sent.
		io.Copy(io.Discard, io.LimitReader(resp.Body, 1<<20))
		if msg := resp.Trailer.Get(snapshotErrorTrailer); msg != "" {
			return snap, fmt.Errorf("the fetch service could not read the snapshot: %s", msg)
		}
		return snap, err
	}
	// Read to the end, so the trailer arrives; anything after the tar is ignored.
	if _, err := io.Copy(io.Discard, io.LimitReader(resp.Body, 1<<20)); err != nil {
		return snap, unavailable("the snapshot stream broke: %v", err)
	}
	if msg := resp.Trailer.Get(snapshotErrorTrailer); msg != "" {
		return snap, fmt.Errorf("the fetch service could not read the snapshot: %s", msg)
	}
	if got := resp.Trailer.Get(snapshotEntriesTrailer); got == "" || got != strconv.Itoa(snap.Files+snap.Skipped) {
		return snap, unavailable("the snapshot was incomplete")
	}
	return snap, nil
}

// streamReader keeps the first error reading the stream other than its end, so a broken
// connection can be told from an error in what the stream holds or in writing it out.
type streamReader struct {
	r   io.Reader
	err error
}

func (s *streamReader) Read(p []byte) (int, error) {
	n, err := s.r.Read(p)
	if err != nil && !errors.Is(err, io.EOF) && s.err == nil {
		s.err = err
	}
	return n, err
}

// fetchHTTPClient talks to the fetch service directly: no proxy from the environment (it would see
// the shared secret, and the pod has no route to one), and no redirect (which could carry the
// secret elsewhere).
var fetchHTTPClient = &http.Client{
	// A connection that is dropped rather than refused (no ready fetch pod) fails in seconds.
	// Idle connections are dropped well before the service drops them (60 s), so a request never
	// goes out on a connection the service is closing.
	Transport: &http.Transport{Proxy: nil, MaxIdleConns: 2, IdleConnTimeout: 30 * time.Second,
		DialContext: (&net.Dialer{Timeout: 10 * time.Second}).DialContext},
	CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("the fetch service redirected")
	},
}

// deadlineWriter sets the connection's write deadline before every write: stall from now, and
// never past end.
type deadlineWriter struct {
	w      io.Writer
	rc     *http.ResponseController
	stall  time.Duration
	end    time.Time
	failed bool // a write failed: the connection is gone or stalled, not the tree
}

func (d *deadlineWriter) Write(p []byte) (int, error) {
	dl := time.Now().Add(d.stall)
	if dl.After(d.end) {
		dl = d.end
	}
	d.rc.SetWriteDeadline(dl)
	n, err := d.w.Write(p)
	if err != nil {
		d.failed = true
	}
	return n, err
}
