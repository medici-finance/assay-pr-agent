package main

import (
	"archive/tar"
	"bufio"
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const testFetchSecret = "a-test-secret-that-is-long-enough-0123456789"

// testFetchService runs a fetch service for repos with the server settings serveFetch uses, and
// returns a client holding the shared secret.
func testFetchService(t *testing.T, repos Repos, repo Repo, setup ...func(*FetchServer, *http.Server)) (*FetchServer, *SnapshotClient) {
	t.Helper()
	f, _ := testFetcher(t, repo)
	auth := filepath.Join(t.TempDir(), "secret")
	if err := os.WriteFile(auth, []byte(testFetchSecret+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	s := NewFetchServer(f, repos, auth, DefaultSnapshotLimits, 30*time.Second)
	s.logf = func(string, ...any) {}
	srv := httptest.NewUnstartedServer(nil)
	srv.Config = s.httpServer("")
	for _, f := range setup {
		f(s, srv.Config)
	}
	srv.Start()
	t.Cleanup(srv.Close)
	return s, &SnapshotClient{URL: srv.URL, AuthFile: auth, Wait: 30 * time.Second}
}

func TestFetchServiceStreamsTheCommit(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	_, client := testFetchService(t, Repos{repoName: repo}, repo)
	for _, sha := range []string{prSHA, mainSHA} {
		dir := t.TempDir()
		snap, err := client.Snapshot(context.Background(), repo, sha, dir, DefaultSnapshotLimits)
		if err != nil {
			t.Fatalf("%s: %v", sha, err)
		}
		if sha == prSHA {
			b, err := os.ReadFile(filepath.Join(dir, "pkg", "b.py"))
			if snap.Files != 2 || err != nil || string(b) != "def g():\n    return 2\n" {
				t.Fatalf("%+v %q %v", snap, b, err)
			}
		}
	}
}

func TestFetchServiceRefusals(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	private := Repo{Name: "private", Remote: "file://" + bare, Token: "absent"}
	repos := Repos{repoName: repo, "private": private, "local": {Name: "local", Checkout: "/x"}}
	s, client := testFetchService(t, repos, repo)
	s.f.locks["private"] = make(chan struct{}, 1)
	get := func(c *SnapshotClient, r Repo, sha string) error {
		_, err := c.Snapshot(context.Background(), r, sha, t.TempDir(), DefaultSnapshotLimits)
		return err
	}
	// Not the commit's fault: no attempt is spent on these.
	wrong := filepath.Join(t.TempDir(), "wrong")
	os.WriteFile(wrong, []byte(strings.Repeat("x", 40)), 0o600)
	for name, err := range map[string]error{
		"a wrong secret":        get(&SnapshotClient{URL: client.URL, AuthFile: wrong, Wait: time.Minute}, repo, prSHA),
		"no secret":             get(&SnapshotClient{URL: client.URL, AuthFile: wrong + "-none", Wait: time.Minute}, repo, prSHA),
		"an unknown repository": get(client, Repo{Name: "nope", Remote: repo.Remote}, prSHA),
		"a checkout only":       get(client, repos["local"], prSHA),
		"another remote":        get(client, Repo{Name: repoName, Remote: "file:///elsewhere.git"}, prSHA),
		"a missing credential":  get(client, private, prSHA),
	} {
		if !errors.Is(err, ErrFetchUnavailable) {
			t.Errorf("%s: %v", name, err)
		}
	}
	s.f.minFree = 1 << 62
	if err := get(client, repo, strings.Repeat("6", 40)); !errors.Is(err, ErrFetchUnavailable) {
		t.Errorf("a full volume: %v", err)
	}
	s.f.minFree = 0
	// The commit's fault: these spend an attempt.
	for _, sha := range []string{"main", strings.Repeat("7", 40)} {
		if err := get(client, repo, sha); err == nil || errors.Is(err, ErrFetchUnavailable) {
			t.Errorf("%s: %v", sha, err)
		}
	}
}

func TestFetchServiceOutlivesItsReadTimeout(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	// Past ReadTimeout, net/http would end the request's context, and the fetch with it.
	if srv := (&FetchServer{}).httpServer(""); srv.ReadTimeout != 0 || srv.WriteTimeout != 0 {
		t.Fatalf("read %s, write %s", srv.ReadTimeout, srv.WriteTimeout)
	}
	_, client := testFetchService(t, Repos{repoName: repo}, repo, func(s *FetchServer, srv *http.Server) {
		// A fetch that takes longer than reading a request may.
		s.ensure = func(ctx context.Context, r Repo, sha string) error {
			select {
			case <-time.After(time.Second):
			case <-ctx.Done():
				return ctx.Err()
			}
			return s.f.Ensure(ctx, r, sha)
		}
	})
	if _, err := client.Snapshot(context.Background(), repo, prSHA, t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Fatal(err)
	}
}

// fakeSnapshotServer answers every request with handle, given the raw connection.
func fakeSnapshotServer(t *testing.T, handle func(c net.Conn, rw *bufio.ReadWriter)) *SnapshotClient {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, rw, err := http.NewResponseController(w).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer c.Close()
		handle(c, rw)
	}))
	t.Cleanup(srv.Close)
	auth := filepath.Join(t.TempDir(), "secret")
	os.WriteFile(auth, []byte(testFetchSecret), 0o600)
	return &SnapshotClient{URL: srv.URL, AuthFile: auth, Wait: 10 * time.Second}
}

func chunked(rw *bufio.ReadWriter, b []byte) {
	fmt.Fprintf(rw, "%x\r\n%s\r\n", len(b), b)
}

func TestSnapshotClientTellsALostServiceFromABadCommit(t *testing.T) {
	repo := Repo{Name: repoName, Remote: "https://h/o/r"}
	sha := strings.Repeat("8", 40)
	whole := tarball(t, entry{name: "a.py", body: "x = 1\n", kind: tar.TypeReg}, entry{name: "b.py", body: "y = 2\n", kind: tar.TypeReg}).Bytes()
	head := "HTTP/1.1 200 OK\r\nContent-Type: application/x-tar\r\nTrailer: X-Snapshot-Entries\r\nTransfer-Encoding: chunked\r\n\r\n"
	for name, c := range map[string]struct {
		handle      func(c net.Conn, rw *bufio.ReadWriter)
		unavailable bool
	}{
		// The fetch service restarted (or was killed) before it answered.
		"closed before an answer": {func(net.Conn, *bufio.ReadWriter) {}, true},
		// ...or part way through the snapshot.
		"cut mid-stream": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString(head)
			chunked(rw, whole[:700])
			rw.Flush()
		}, true},
		// A stream cut at an entry boundary reads as a whole tar: the count says it is not.
		"short count": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString(head)
			chunked(rw, whole)
			rw.WriteString("0\r\nX-Snapshot-Entries: 3\r\n\r\n")
			rw.Flush()
		}, true},
		// The service could not read the tree it had started to send: the commit's, not the
		// connection's, whether it stopped at an entry boundary or inside one.
		"a tree the service could not read": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString(strings.Replace(head, "X-Snapshot-Entries", "X-Snapshot-Entries, X-Snapshot-Error", 1))
			chunked(rw, whole[:1024])
			rw.WriteString("0\r\nX-Snapshot-Error: git cat-file: unexpected\r\n\r\n")
			rw.Flush()
		}, false},
		"a tree the service stopped inside": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString(strings.Replace(head, "X-Snapshot-Entries", "X-Snapshot-Entries, X-Snapshot-Error", 1))
			chunked(rw, whole[:700])
			rw.WriteString("0\r\nX-Snapshot-Error: git cat-file: unexpected\r\n\r\n")
			rw.Flush()
		}, false},
		// Not the service's own answer (another version's routes): not the commit's.
		"a plain 404": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString("HTTP/1.1 404 Not Found\r\nContent-Type: text/plain\r\nContent-Length: 19\r\n\r\n404 page not found\n")
			rw.Flush()
		}, true},
		"whole": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString(head)
			chunked(rw, whole)
			rw.WriteString("0\r\nX-Snapshot-Entries: 2\r\n\r\n")
			rw.Flush()
		}, false},
		// The tree itself is bad (one path twice): writing it fails here, whatever the attempt.
		"a tree that cannot be written": {func(_ net.Conn, rw *bufio.ReadWriter) {
			rw.WriteString(head)
			chunked(rw, tarball(t, entry{name: "a.py", body: "1", kind: tar.TypeReg}, entry{name: "a.py", body: "2", kind: tar.TypeReg}).Bytes())
			rw.WriteString("0\r\nX-Snapshot-Entries: 2\r\n\r\n")
			rw.Flush()
		}, false},
	} {
		_, err := fakeSnapshotServer(t, c.handle).Snapshot(context.Background(), repo, sha, t.TempDir(), DefaultSnapshotLimits)
		if name == "whole" {
			if err != nil {
				t.Errorf("%s: %v", name, err)
			}
			continue
		}
		if err == nil || errors.Is(err, ErrFetchUnavailable) != c.unavailable {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestFillingTheVolumeMidFetchIsAFullVolume(t *testing.T) {
	// A forge that accepts the connection and never answers, while the volume fills up.
	hold := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { <-hold }))
	defer srv.Close()
	defer close(hold)
	repo := Repo{Name: repoName, Remote: srv.URL + "/o/r.git"}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 1 {
			return 1 << 30, nil // before the fetch
		}
		return 0, nil // while it runs
	}
	err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40))
	if !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
}

func TestStartClearsWhatAKilledFetchLeftInEveryClone(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "other", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.locks["other"] = make(chan struct{}, 1)
	for _, r := range []Repo{a, b} {
		if err := f.Ensure(context.Background(), r, prSHA); err != nil {
			t.Fatal(err)
		}
	}
	// Killed while fetching into b: a temporary pack, a pack moved into place without its index,
	// a stale lock, and a clone half made.
	packs := filepath.Join(ClonePath(f.root, b, false), "objects", "pack")
	left := []string{filepath.Join(packs, "tmp_pack_x"), filepath.Join(packs, "pack-dead.pack"),
		filepath.Join(ClonePath(f.root, b, false), "shallow.lock"), filepath.Join(f.root, ".init-x", "objects")}
	for _, p := range left {
		os.MkdirAll(filepath.Dir(p), 0o750)
		os.WriteFile(p, []byte("partial"), 0o640)
	}
	auth := filepath.Join(t.TempDir(), "secret")
	os.WriteFile(auth, []byte(testFetchSecret), 0o600)
	s := NewFetchServer(f, Repos{repoName: a, "other": b}, auth, DefaultSnapshotLimits, time.Minute)
	s.logf = func(string, ...any) {}
	ctx, cancel := context.WithCancel(context.Background())
	cancel() // start, clear, and stop
	if err := serveFetch(ctx, "127.0.0.1:0", s); err != nil {
		t.Fatal(err)
	}
	for _, p := range left {
		if _, err := os.Stat(p); err == nil {
			t.Errorf("%s was left", p)
		}
	}
	// The complete packs stay, with the commit.
	if !hasCommit(context.Background(), ClonePath(f.root, b, false), prSHA, t.TempDir()) {
		t.Fatal("a complete pack was removed")
	}
}

func TestFetchSHA256Repository(t *testing.T) {
	work := t.TempDir()
	run := func(dir string, args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@e", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@e")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Skipf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	run(work, "init", "-q", "--object-format=sha256", ".")
	os.WriteFile(filepath.Join(work, "a.py"), []byte("x = 1\n"), 0o640)
	run(work, "add", "-A")
	run(work, "commit", "-q", "-m", "one")
	sha := run(work, "rev-parse", "HEAD")
	if len(sha) != 64 {
		t.Fatalf("not a SHA-256 id: %q", sha)
	}
	repo := Repo{Name: repoName, Remote: "file://" + work}
	_, client := testFetchService(t, Repos{repoName: repo}, repo)
	dir := t.TempDir()
	snap, err := client.Snapshot(context.Background(), repo, sha, dir, DefaultSnapshotLimits)
	if err != nil || snap.Files != 1 {
		t.Fatalf("%+v %v", snap, err)
	}
}

func TestWorkerIndexesFromTheFetchService(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	_, client := testFetchService(t, Repos{repoName: repo}, repo)
	w, _ := testWorker(t, "", Tools{ScipPython: stubTool(t, "ok")}, 10*time.Second)
	w.repos = Repos{repoName: repo}
	w.remote = client.Snapshot
	st := w.Index(context.Background(), Request{Repo: repoName, SHA: prSHA})
	if st.State != StateReady || st.Snapshot.Files != 2 {
		t.Fatalf("%+v", st)
	}
	// A failed fetch fails the head; nothing is indexed from anywhere else.
	other := strings.Repeat("3", 40)
	st = w.Index(context.Background(), Request{Repo: repoName, SHA: other})
	if st.State != StateFailed || !strings.HasPrefix(st.Error, "fetch: ") || len(st.Indexers) != 0 || st.Attempts != 1 {
		t.Fatalf("%+v", st)
	}
	// A fetch service that could not be reached does not use up an attempt.
	down := &SnapshotClient{URL: "http://127.0.0.1:1", AuthFile: client.AuthFile, Wait: 5 * time.Second}
	w.remote = down.Snapshot
	st = w.Index(context.Background(), Request{Repo: repoName, SHA: strings.Repeat("5", 40)})
	if st.State != StateFailed || st.Attempts != 0 {
		t.Fatalf("%+v", st)
	}
	w.remote = nil
	if st = w.Index(context.Background(), Request{Repo: repoName, SHA: prSHA}); st.State != StateFailed {
		t.Fatalf("indexed with no fetch service: %+v", st)
	}
}

func TestFetchServiceURL(t *testing.T) {
	t.Setenv("CODE_INTEL_FETCH_URL", "")
	t.Setenv("CODE_INTEL_FETCH_SERVICE_HOST", "")
	t.Setenv("CODE_INTEL_FETCH_SERVICE_PORT", "")
	if _, err := fetchServiceURL(); err == nil {
		t.Fatal("an address from nowhere")
	}
	t.Setenv("CODE_INTEL_FETCH_SERVICE_HOST", "fd00::1")
	t.Setenv("CODE_INTEL_FETCH_SERVICE_PORT", "8081")
	if u, err := fetchServiceURL(); err != nil || u != "http://[fd00::1]:8081" {
		t.Fatalf("%q %v", u, err)
	}
	t.Setenv("CODE_INTEL_FETCH_URL", "http://127.0.0.1:9")
	if u, _ := fetchServiceURL(); u != "http://127.0.0.1:9" {
		t.Fatal(u)
	}
}

func TestSnapshotClientWaitIsNotTheCommits(t *testing.T) {
	hold := make(chan struct{})
	defer close(hold)
	client := fakeSnapshotServer(t, func(net.Conn, *bufio.ReadWriter) { <-hold })
	client.Wait = 300 * time.Millisecond
	repo := Repo{Name: repoName, Remote: "https://h/o/r"}
	sha := strings.Repeat("8", 40)
	// The service took longer than its own bounds allow: no attempt is spent.
	if _, err := client.Snapshot(context.Background(), repo, sha, t.TempDir(), DefaultSnapshotLimits); !errors.Is(err, ErrFetchUnavailable) {
		t.Fatalf("%v", err)
	}
	// The worker stopping is reported as itself.
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	client.Wait = time.Minute
	if _, err := client.Snapshot(ctx, repo, sha, t.TempDir(), DefaultSnapshotLimits); !errors.Is(err, context.DeadlineExceeded) || errors.Is(err, ErrFetchUnavailable) {
		t.Fatalf("%v", err)
	}
}

func TestStoppingTheServiceStopsItsFetches(t *testing.T) {
	repo := Repo{Name: repoName, Remote: "https://h/o/r"}
	f, _ := testFetcher(t, repo)
	auth := filepath.Join(t.TempDir(), "secret")
	os.WriteFile(auth, []byte(testFetchSecret), 0o600)
	s := NewFetchServer(f, Repos{repoName: repo}, auth, DefaultSnapshotLimits, time.Minute)
	s.logf = func(string, ...any) {}
	started := make(chan struct{})
	s.ensure = func(ctx context.Context, _ Repo, _ string) error {
		close(started)
		<-ctx.Done() // a fetch that would run for minutes
		return ctx.Err()
	}
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := l.Addr().String()
	l.Close()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- serveFetch(ctx, addr, s) }()
	client := &SnapshotClient{URL: "http://" + addr, AuthFile: auth, Wait: time.Minute}
	go func() {
		for i := 0; i < 100; i++ {
			if _, err := client.Snapshot(context.Background(), repo, strings.Repeat("8", 40), t.TempDir(), DefaultSnapshotLimits); err != nil &&
				strings.Contains(err.Error(), "refused") {
				time.Sleep(20 * time.Millisecond)
				continue
			}
			return
		}
	}()
	<-started
	start := time.Now()
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if took := time.Since(start); took > 5*time.Second {
		t.Fatalf("stopping waited %s for a fetch", took)
	}
}

func TestSnapshotClientFollowsNoRedirect(t *testing.T) {
	var seen atomic.Int32
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { seen.Add(1) }))
	defer elsewhere.Close()
	client := fakeSnapshotServer(t, func(_ net.Conn, rw *bufio.ReadWriter) {
		rw.WriteString("HTTP/1.1 307 Temporary Redirect\r\nLocation: " + elsewhere.URL + "/v1/snapshot\r\nContent-Length: 0\r\n\r\n")
		rw.Flush()
	})
	_, err := client.Snapshot(context.Background(), Repo{Name: repoName, Remote: "https://h/o/r"}, strings.Repeat("8", 40), t.TempDir(), DefaultSnapshotLimits)
	if err == nil || seen.Load() != 0 {
		t.Fatalf("followed a redirect: %v (%d requests elsewhere)", err, seen.Load())
	}
}

func TestAClonesVolumeTooFullToInitIsAFullVolume(t *testing.T) {
	repo := Repo{Name: repoName, Remote: "file:///nowhere.git"}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil }
	f.root = filepath.Join(t.TempDir(), "missing", "root") // init fails, as on ENOSPC
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40)); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
}
