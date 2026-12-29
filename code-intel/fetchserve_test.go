package main

import (
	"archive/tar"
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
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
		s.ensure = func(ctx context.Context, r Repo, sha string) (func(), error) {
			select {
			case <-time.After(time.Second):
			case <-ctx.Done():
				return nil, ctx.Err()
			}
			return s.f.EnsureLeased(ctx, r, sha)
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

// A fetch the watcher killed is a full volume, and drops its clone, even when removing its partial
// pack made room again: the next one would cross the reserve the same way.
func TestAFetchKilledForTheReserveIsAFullVolume(t *testing.T) {
	hold := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { <-hold }))
	defer srv.Close()
	defer close(hold)
	repo := Repo{Name: repoName, Remote: srv.URL + "/o/r.git"}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 2 {
			return 0, nil // the watcher's first look
		}
		return 1 << 30, nil
	}
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40)); !errors.Is(err, errVolumeFull) ||
		errors.Is(err, errForgeUnavailable) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, repo, false)); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone was kept: %v", err)
	}
}

// A volume already inside its reserve when a fetch is needed drops that repository's clone, so it
// does not stay there for good; one whose free space cannot be read drops nothing.
func TestAVolumeInsideTheReserveDropsTheClone(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatal(err)
	}
	dir := ClonePath(f.root, repo, false)
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, errors.New("statfs") }
	if err := f.Ensure(context.Background(), repo, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("an unreadable volume dropped the clone: %v", err)
	}
	f.free = func(string) (uint64, error) { return 0, nil }
	if err := f.Ensure(context.Background(), repo, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone was kept: %v", err)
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
		filepath.Join(ClonePath(f.root, b, false), "shallow.lock"), filepath.Join(workDir(f.root), "init-1234567", "objects"),
		filepath.Join(workDir(f.root), "drop-"+strconv.FormatInt(time.Now().UnixNano(), 36), "objects", "pack", "pack-a.pack")}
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
	if st.State != StateFailed || !strings.HasPrefix(st.Error, "fetch: ") || len(st.Indexers) != 0 || st.Attempts != 1 ||
		st.Unavailable {
		t.Fatalf("%+v", st)
	}
	// A fetch service that could not be reached does not use up an attempt.
	down := &SnapshotClient{URL: "http://127.0.0.1:1", AuthFile: client.AuthFile, Wait: 5 * time.Second}
	w.remote = down.Snapshot
	st = w.Index(context.Background(), Request{Repo: repoName, SHA: strings.Repeat("5", 40)})
	if st.State != StateFailed || st.Attempts != 0 || !st.Unavailable {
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
	s.ensure = func(ctx context.Context, _ Repo, _ string) (func(), error) {
		close(started)
		<-ctx.Done() // a fetch that would run for minutes
		return nil, ctx.Err()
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

func TestOnlyAMissingCommitIsTheCommits(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40)); !errors.Is(err, errNoSuchCommit) || errors.Is(err, errForgeUnavailable) {
		t.Fatalf("a missing commit: %v", err)
	}
	// A 64-character id for a SHA-1 repository is no commit of it either.
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 64)); !errors.Is(err, errNoSuchCommit) {
		t.Fatalf("an id of the other format: %v", err)
	}
	// The forge down, refusing the token, or not there at all: not the commit's.
	down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "unavailable", http.StatusServiceUnavailable)
	}))
	defer down.Close()
	refused := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "no", http.StatusUnauthorized)
	}))
	defer refused.Close()
	for _, remote := range []string{down.URL + "/o/r.git", refused.URL + "/o/r.git", "file://" + filepath.Join(t.TempDir(), "gone.git")} {
		r := Repo{Name: repoName, Remote: remote}
		if err := f.Ensure(context.Background(), r, strings.Repeat("1", 40)); !errors.Is(err, errForgeUnavailable) {
			t.Errorf("%s: %v", remote, err)
		}
	}
	// Through the service, a forge outage spends no attempt.
	outage := Repo{Name: repoName, Remote: down.URL + "/o/r.git"}
	_, client := testFetchService(t, Repos{repoName: outage}, outage)
	if _, err := client.Snapshot(context.Background(), outage, strings.Repeat("1", 40), t.TempDir(), DefaultSnapshotLimits); !errors.Is(err, ErrFetchUnavailable) {
		t.Fatalf("%v", err)
	}
}

// However a fetch ends, one that left the clones volume inside its reserve gets the room back
// by removing that repository's clone, which needs no free blocks; the next request clones again.
func TestAFetchThatEndsInsideTheReserveDropsItsClone(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	for _, tc := range []struct {
		name string
		sha  string
	}{{"a fetch that worked", prSHA}, {"a fetch of no such commit", strings.Repeat("1", 40)}} {
		f, _ := testFetcher(t, repo)
		if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
			t.Fatal(err)
		}
		dir := ClonePath(f.root, repo, false)
		// The pack lands between two checks of the watcher: free before, short after.
		f.minFree = 1 << 20
		var calls atomic.Int32
		f.free = func(string) (uint64, error) {
			if calls.Add(1) > 1 { // every check after the one before the fetch
				return 0, nil
			}
			return 1 << 30, nil
		}
		f.logf = func(string, ...any) {}
		if err := f.Ensure(context.Background(), repo, tc.sha); !errors.Is(err, errVolumeFull) {
			t.Fatalf("%s: %v", tc.name, err)
		}
		if _, err := os.Stat(dir); !errors.Is(err, fs.ErrNotExist) {
			t.Fatalf("%s: the clone was kept: %v", tc.name, err)
		}
		if left, _ := filepath.Glob(filepath.Join(workDir(f.root), dropPrefix+"*")); len(left) != 0 {
			t.Fatalf("%s: %v left", tc.name, left)
		}
		// Once there is room, the next request clones again.
		f.free = func(string) (uint64, error) { return 1 << 30, nil }
		for _, sha := range []string{mainSHA, prSHA} {
			if err := f.Ensure(context.Background(), repo, sha); err != nil {
				t.Fatalf("%s: %s: %v", tc.name, sha, err)
			}
		}
	}
}

// A repository whose fetch leaves room keeps its clone.
func TestAFetchThatLeavesRoomKeepsItsClone(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	f.free = func(string) (uint64, error) { return 1 << 30, nil }
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40)); !errors.Is(err, errNoSuchCommit) {
		t.Fatal(err)
	}
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatal(err)
	}
	if !hasCommit(context.Background(), ClonePath(f.root, repo, false), mainSHA, t.TempDir()) {
		t.Fatal("the clone was dropped")
	}
}

// rawSnapshotRequest opens a connection to the service and sends a request's headers, and its
// body when withBody, then leaves the connection as it is.
func rawSnapshotRequest(t *testing.T, url string, repo Repo, sha string, withBody bool) net.Conn {
	t.Helper()
	c, err := net.Dial("tcp", strings.TrimPrefix(url, "http://"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { c.Close() })
	body := fmt.Sprintf(`{"repo":%q,"remote":%q,"sha":%q}`, repo.Name, repo.Remote, sha)
	fmt.Fprintf(c, "POST /v1/snapshot HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n",
		testFetchSecret, len(body))
	if withBody {
		c.Write([]byte(body))
	}
	return c
}

func TestStalledPeersDoNotHoldTheService(t *testing.T) {
	// A commit large enough that its stream fills the socket buffers of a peer that never reads.
	work := t.TempDir()
	run := func(args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = work
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@e", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@e")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	run("init", "-q", ".")
	big := make([]byte, 24<<20)
	for i := range big {
		big[i] = byte(i*7919 + i>>8)
	}
	os.WriteFile(filepath.Join(work, "big.txt"), big, 0o640)
	run("add", "-A")
	run("commit", "-q", "-m", "big")
	sha := run("rev-parse", "HEAD")
	repo := Repo{Name: repoName, Remote: "file://" + work}
	lim := SnapshotLimits{MaxFiles: 10, MaxBytes: 64 << 20, MaxFile: 32 << 20}
	_, client := testFetchService(t, Repos{repoName: repo}, repo, func(s *FetchServer, _ *http.Server) {
		s.slots = make(chan struct{}, 1)
		s.stall = 500 * time.Millisecond
		s.lim = lim
	})
	// Peers that send their headers and never their body hold no slot.
	for i := 0; i < 3; i++ {
		rawSnapshotRequest(t, client.URL, repo, sha, false)
	}
	if _, err := client.Snapshot(context.Background(), repo, sha, t.TempDir(), lim); err != nil {
		t.Fatalf("behind peers that never sent a body: %v", err)
	}
	// A peer that stops reading the stream loses its slot after the stall bound.
	rawSnapshotRequest(t, client.URL, repo, sha, true)
	time.Sleep(200 * time.Millisecond) // it has the slot
	deadline := time.Now().Add(10 * time.Second)
	for {
		_, err := client.Snapshot(context.Background(), repo, sha, t.TempDir(), lim)
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("a peer that stopped reading still holds the service: %v", err)
		}
		time.Sleep(200 * time.Millisecond)
	}
}

func TestAKeptAliveConnectionStartsWithoutTheLastWriteDeadline(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	var conns atomic.Int32
	_, client := testFetchService(t, Repos{repoName: repo}, repo, func(s *FetchServer, srv *http.Server) {
		s.stall = 300 * time.Millisecond
		srv.ConnState = func(_ net.Conn, st http.ConnState) {
			if st == http.StateNew {
				conns.Add(1)
			}
		}
	})
	if _, err := client.Snapshot(context.Background(), repo, prSHA, t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Fatal(err)
	}
	time.Sleep(time.Second) // past the last write's deadline, within the idle timeout
	if _, err := client.Snapshot(context.Background(), repo, mainSHA, t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Fatalf("on the kept-alive connection: %v", err)
	}
	if conns.Load() != 1 {
		t.Fatalf("%d connections: the second request did not reuse the first", conns.Load())
	}
}

func TestARefusedPeerThatStopsSendingIsDropped(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	_, client := testFetchService(t, Repos{repoName: repo}, repo, func(s *FetchServer, _ *http.Server) {
		s.stall = 300 * time.Millisecond
	})
	c, err := net.Dial("tcp", strings.TrimPrefix(client.URL, "http://"))
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	// No secret, a body announced and never sent.
	fmt.Fprintf(c, "POST /v1/snapshot HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
	c.SetReadDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.ReadAll(c); err != nil {
		t.Fatalf("the service kept a refused peer's connection: %v", err)
	}
}

// slowWriter is a response whose writes take longer than the stall bound, and which records the
// write deadlines the handler sets.
type slowWriter struct {
	header   http.Header
	deadline time.Time
	wrote    time.Time // when the last write ended
	body     []byte
}

func (s *slowWriter) Header() http.Header { return s.header }
func (s *slowWriter) WriteHeader(int)     {}
func (s *slowWriter) Write(p []byte) (int, error) {
	time.Sleep(20 * time.Millisecond)
	s.wrote = time.Now()
	s.body = append(s.body, p...)
	return len(p), nil
}
func (s *slowWriter) SetReadDeadline(time.Time) error    { return nil }
func (s *slowWriter) SetWriteDeadline(t time.Time) error { s.deadline = t; return nil }

// The trailer goes out in net/http's flush after the handler returns, under the write deadline
// in force then: a deadline set for the last write, and already past, would cut the trailer off.
func TestTheTrailerIsWrittenUnderAFreshDeadline(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	auth := filepath.Join(t.TempDir(), "secret")
	if err := os.WriteFile(auth, []byte(testFetchSecret+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	s := NewFetchServer(f, Repos{repoName: repo}, auth, DefaultSnapshotLimits, 30*time.Second)
	s.logf = func(string, ...any) {}
	s.stall = 5 * time.Millisecond
	req := httptest.NewRequest("POST", "/v1/snapshot",
		strings.NewReader(`{"repo":"`+repoName+`","remote":"file://`+bare+`","sha":"`+prSHA+`"}`))
	req.Header.Set("Authorization", "Bearer "+testFetchSecret)
	w := &slowWriter{header: http.Header{}}
	s.Handler().ServeHTTP(w, req)
	if w.header.Get(snapshotEntriesTrailer) == "" {
		t.Fatalf("no snapshot was streamed: %v %.300s", w.header, w.body)
	}
	if !w.deadline.After(w.wrote) {
		t.Fatalf("the trailer would be flushed under a deadline already past (%v before %v)",
			w.deadline, w.wrote)
	}
}

// A tree over the limits is the commit's; a listing that could not run (git killed, a broken
// clone) is not, and is answered as unavailable.
func TestAListingThatCouldNotRunIsNotCharged(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	_, client := testFetchService(t, Repos{repoName: repo}, repo, func(s *FetchServer, _ *http.Server) {
		s.ensure = func(context.Context, Repo, string) (func(), error) { return func() {}, nil } // no clone to list
	})
	_, err := client.Snapshot(context.Background(), repo, prSHA, t.TempDir(), DefaultSnapshotLimits)
	if !errors.Is(err, ErrFetchUnavailable) {
		t.Fatalf("a listing that could not run was charged: %v", err)
	}
}

// fullWhile reports the clones volume inside the reserve while any of dirs is there.
// madeClone makes a directory that stands for a clone the service made: marked as its own.
func madeClone(t *testing.T, dir string) string {
	t.Helper()
	os.MkdirAll(filepath.Join(dir, "objects", "pack"), 0o750)
	if err := os.WriteFile(filepath.Join(dir, cloneMarker), nil, 0o640); err != nil {
		t.Fatal(err)
	}
	return dir
}

func fullWhile(dirs ...string) func(string) (uint64, error) {
	return func(string) (uint64, error) {
		for _, d := range dirs {
			if _, err := os.Stat(d); err == nil {
				return 0, nil
			}
		}
		return 1 << 30, nil
	}
}

// Clones of a repository no longer configured (or of a remote it no longer has) keep the volume
// inside its reserve: a request for a new repository removes them, oldest first, rather than
// only its own empty clone, and goes on to fetch.
func TestAFullVolumeGivesUpRetiredClonesFirst(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	retired := filepath.Join(f.root, strings.Repeat("ab", 16)+".git")
	madeClone(t, retired)
	// What an earlier removal could not finish goes too, not only at the next start.
	dropped := filepath.Join(ownWorkDir(f.root), dropPrefix+strconv.FormatInt(time.Now().UnixNano(), 36))
	os.MkdirAll(filepath.Join(dropped, "objects"), 0o750)
	f.minFree = 1 << 20
	f.free = fullWhile(retired, dropped)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatalf("a retired clone kept the volume full: %v", err)
	}
	for _, dir := range []string{retired, dropped} {
		if _, err := os.Stat(dir); !errors.Is(err, fs.ErrNotExist) {
			t.Fatalf("%s was kept: %v", dir, err)
		}
	}
	if !hasCommit(context.Background(), ClonePath(f.root, repo, false), mainSHA, t.TempDir()) {
		t.Fatal("the requested commit was not fetched")
	}
}

// Only directories named as this service names its clones are taken: a mirror someone else put
// on the volume stays, even when it is older than every clone.
func TestAFullVolumeTakesOnlyItsOwnClones(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	retired := filepath.Join(f.root, strings.Repeat("ab", 16)+".git")
	madeClone(t, retired)
	mirror := filepath.Join(f.root, "mirror.git")
	os.MkdirAll(filepath.Join(mirror, "objects"), 0o750)
	long := time.Now().Add(-time.Hour)
	os.Chtimes(mirror, long, long)
	f.minFree = 1 << 20
	f.free = fullWhile(retired)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(mirror); err != nil {
		t.Fatalf("a directory this service did not make was removed: %v", err)
	}
}

// What the service sweeps as its own leftovers is only what is in its work directory: a removal
// renamed out of the way, an init a kill cut short. Entries at the root that share a name stay.
func TestOnlyThisServicesLeftoversAreSwept(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	foreign := []string{filepath.Join(f.root, ".drop-backup"), filepath.Join(f.root, ".init-notes")}
	for _, dir := range foreign {
		os.MkdirAll(dir, 0o750)
	}
	ours := func() (string, string) {
		drop := filepath.Join(ownWorkDir(f.root), dropPrefix+strconv.FormatInt(time.Now().UnixNano(), 36))
		os.MkdirAll(filepath.Join(drop, "objects"), 0o750)
		init, err := os.MkdirTemp(workDir(f.root), initPrefix)
		if err != nil {
			t.Fatal(err)
		}
		return drop, init
	}
	drop, init := ours()
	f.clearAllLeftovers()
	for _, dir := range []string{drop, init} {
		if _, err := os.Stat(dir); !errors.Is(err, fs.ErrNotExist) {
			t.Fatalf("%s was kept at the start: %v", dir, err)
		}
	}
	for _, dir := range foreign {
		if _, err := os.Stat(dir); err != nil {
			t.Fatalf("%s was removed at the start: %v", dir, err)
		}
	}
	drop, _ = ours()
	f.minFree = 1 << 20
	f.free = fullWhile(drop)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatalf("%v", err)
	}
	for _, dir := range foreign {
		if _, err := os.Stat(dir); err != nil {
			t.Fatalf("%s was removed by a reclaim: %v", dir, err)
		}
	}
}

// A fetch that begins as a reclaim is about to take a clone in use is seen by it: the clone is
// never taken once another fetch has begun.
func TestAFetchBeginningAsAReclaimTakesACloneKeepsIt(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, c.Name: c}
	for _, r := range []Repo{a, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil }
	f.beforeTake = func() { // another repository's fetch begins
		f.mu.Lock()
		f.fetching++
		f.mu.Unlock()
	}
	if err := f.Ensure(context.Background(), a, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, c, false)); err != nil {
		t.Fatalf("a clone in use was taken after another fetch began: %v", err)
	}
}

// A request that already took its one clone in use still answers unsure, not inside, while
// another fetch runs: its own clone and answer are kept.
func TestARequestThatTookACloneIsUnsureWhileAnotherFetchRuns(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, c.Name: c}
	for _, r := range []Repo{a, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil }
	f.mu.Lock()
	f.fetching = 1 // another repository's fetch
	f.mu.Unlock()
	took := true // the request's earlier reclaim took one
	if r := f.reclaim(context.Background(), ClonePath(f.root, a, false), &took); r != reclaimUnsure {
		t.Fatalf("reclaim answered %v while another fetch ran", r)
	}
}

// Another repository's lock is released as soon as its clone is renamed away, not held through
// the removal of the tree: a request for that repository does not wait on it.
func TestAnotherRepositorysLockIsFreeWhileItsCloneIsRemoved(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, c.Name: c}
	for _, r := range []Repo{a, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	cDir := ClonePath(f.root, c, false)
	f.minFree = 1 << 20
	f.free = fullWhile(cDir)
	held := -1
	f.removing = func() {
		if _, err := os.Stat(cDir); errors.Is(err, fs.ErrNotExist) {
			held = len(f.locks[c.Name])
		}
	}
	if err := f.Ensure(context.Background(), a, prSHA); err != nil {
		t.Fatalf("%v", err)
	}
	if held != 0 {
		t.Fatalf("c's lock was held while its clone was removed: %d", held)
	}
}

// A clones root whose name holds pattern characters is listed as it is: a directory the pattern
// would match beside it is never taken for a clone.
func TestAClonesRootIsListedNotMatched(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	parent := t.TempDir()
	f.root = filepath.Join(parent, "clones[1]")
	os.MkdirAll(f.root, 0o750)
	beside := filepath.Join(parent, "clones1", strings.Repeat("ab", 16)+".git")
	madeClone(t, beside)
	retired := filepath.Join(f.root, strings.Repeat("cd", 16)+".git")
	madeClone(t, retired)
	f.minFree = 1 << 20
	f.free = fullWhile(retired, beside)
	f.Ensure(context.Background(), repo, mainSHA)
	if _, err := os.Stat(beside); err != nil {
		t.Fatalf("a directory beside the clones root was removed: %v", err)
	}
	if _, err := os.Stat(retired); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the retired clone was kept: %v", err)
	}
}

// A fetch that failed when the volume's free space can no longer be read is the volume's, not
// the commit's: answered as a full volume, uncharged.
func TestAFailedFetchOnAnUnreadableVolumeIsNotCharged(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 1 {
			return 1 << 30, nil // before the fetch
		}
		return 0, errors.New("statfs failed")
	}
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40)); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, repo, false)); err != nil {
		t.Fatalf("the clone was removed: %v", err)
	}
}

// A fetch that ends while reclaim reads the free space is still seen: the reading may hold its
// partial pack, so the answer is unsure, not inside.
func TestAFetchEndingAsTheVolumeIsReadIsSeen(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	f.fetching = 1 // another repository's failed fetch, its pack still on the volume
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 2 { // the last reading: the other fetch clears its pack and ends
			f.mu.Lock()
			f.fetching--
			f.mu.Unlock()
		}
		return 0, nil
	}
	took := false
	if r := f.reclaim(context.Background(), ClonePath(f.root, repo, false), &took); r != reclaimUnsure {
		t.Fatalf("reclaim answered %v from a reading a fetch ended during", r)
	}
}

// A directory on the clones volume that looks like a clone but that the service did not make is
// never removed or cleaned, at start or by a reclaim, nor are leftovers-shaped names at the root.
func TestALookAlikeCloneTheServiceDidNotMakeStays(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	lookAlike := filepath.Join(f.root, strings.Repeat("ef", 16)+".git")
	partial := filepath.Join(lookAlike, "objects", "pack", "tmp_pack_x")
	os.MkdirAll(filepath.Dir(partial), 0o750)
	os.WriteFile(partial, []byte("operator data"), 0o640)
	named := []string{filepath.Join(f.root, ".drop-backup"), filepath.Join(f.root, ".init-notes")}
	for _, dir := range named {
		os.MkdirAll(dir, 0o750)
	}
	f.clearAllLeftovers()
	f.minFree = 1 << 20
	f.free = fullWhile(lookAlike)
	f.Ensure(context.Background(), repo, mainSHA)
	for _, p := range append(named, partial) {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("%s, not the service's, was removed: %v", p, err)
		}
	}
}

// A fetch that clears its pack between reclaim's reading and its take is seen: the free space is
// read again with the take, and a volume out of the reserve gives up no clone in use.
func TestAReclaimReadsTheVolumeAgainAsItTakes(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, c.Name: c}
	for _, r := range []Repo{a, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	f.minFree = 1 << 20
	var cleared atomic.Bool
	f.free = func(string) (uint64, error) {
		if cleared.Load() {
			return 1 << 30, nil
		}
		return 0, nil
	}
	f.beforeTake = func() { cleared.Store(true) } // another fetch clears its pack and ends
	f.Ensure(context.Background(), a, prSHA)
	if _, err := os.Stat(ClonePath(f.root, c, false)); err != nil {
		t.Fatalf("a clone in use was taken though the volume was out of the reserve: %v", err)
	}
}

// At start, a configured repository's clone made before the marker is cleared too: the service
// fetches into it, so what a killed fetch left in it is the service's.
func TestStartClearsAConfiguredCloneWithoutTheMarker(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatal(err)
	}
	dir := ClonePath(f.root, repo, false)
	os.Remove(filepath.Join(dir, cloneMarker)) // made by an earlier version
	partial := filepath.Join(dir, "objects", "pack", "tmp_pack_x")
	os.WriteFile(partial, []byte("partial"), 0o640)
	f.clearAllLeftovers()
	if _, err := os.Stat(partial); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("a configured clone's partial pack was left: %v", err)
	}
}

// A .code-intel directory the service did not make is not its work directory: nothing in it is
// swept, and the service makes no clone in it.
func TestAWorkDirectoryTheServiceDidNotMakeIsLeftAlone(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	theirs := filepath.Join(workDir(f.root), "drop-notes")
	os.MkdirAll(theirs, 0o750)
	f.clearAllLeftovers()
	if _, err := os.Stat(theirs); err != nil {
		t.Fatalf("an entry in a directory the service did not make was swept: %v", err)
	}
	if err := f.Ensure(context.Background(), repo, mainSHA); err == nil {
		t.Fatal("a clone was made through a work directory the service did not make")
	}
	if _, err := os.Stat(theirs); err != nil {
		t.Fatalf("%v", err)
	}
}

// A work directory the service could not finish making is not left behind to lock it out: once
// the volume lets it, the next call makes it.
func TestAWorkDirectoryNotFinishedIsMadeAgain(t *testing.T) {
	root := t.TempDir()
	fail := true
	writeWorkMarker = func(path string) error {
		if fail {
			return errors.New("no space left on device")
		}
		return os.WriteFile(path, nil, 0o640)
	}
	defer func() { writeWorkMarker = defaultWriteWorkMarker }()
	if work := ownWorkDir(root); work != "" {
		t.Fatalf("made without its marker: %s", work)
	}
	fail = false
	if work := ownWorkDir(root); work != workDir(root) {
		t.Fatalf("the work directory was not made once it could be: %q", work)
	}
}

// Another repository's clone is taken for room only if it carries the service's marker: an
// unmarked directory at a configured repository's clone path (made before the marker, or by
// someone else) is removed only by its own repository's requests.
func TestAnUnmarkedCloneOfAnotherRepositoryStays(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b}
	f.locks[b.Name] = make(chan struct{}, 1)
	bDir := ClonePath(f.root, b, false)
	data := filepath.Join(bDir, "objects", "operator-data")
	os.MkdirAll(filepath.Dir(data), 0o750)
	os.WriteFile(data, []byte("not the service's"), 0o640)
	long := time.Now().Add(-time.Hour)
	os.Chtimes(bDir, long, long)
	f.minFree = 1 << 20
	f.free = fullWhile(bDir)
	f.Ensure(context.Background(), a, mainSHA)
	if _, err := os.Stat(data); err != nil {
		t.Fatalf("an unmarked directory at another repository's clone path was removed: %v", err)
	}
}

// At start, what the previous version left at the volume's top when a pod stopped mid-way goes:
// a .drop-<base-36 UnixNano> or .init-<os.MkdirTemp digits> directory, named exactly as it named
// them, a real directory owned by the service's user. A look-alike in any other form, or a
// symbolic link, stays.
func TestStartRemovesThePreviousVersionsLeftovers(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	stamp := func(at time.Time) string { return strconv.FormatInt(at.UnixNano(), 36) }
	legacy := []string{
		filepath.Join(f.root, ".drop-"+stamp(time.Now().Add(-time.Hour))),
		filepath.Join(f.root, ".init-1234567"),
		filepath.Join(f.root, ".init-4294967295"),
	}
	for _, dir := range legacy {
		os.MkdirAll(filepath.Join(dir, "objects", "pack"), 0o750)
		os.WriteFile(filepath.Join(dir, "objects", "pack", "pack-a.pack"), []byte("x"), 0o640)
	}
	target := t.TempDir()
	os.WriteFile(filepath.Join(target, "keep"), []byte("theirs"), 0o640)
	link := filepath.Join(f.root, ".drop-"+stamp(time.Now().Add(-2*time.Hour)))
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(f.root, ".init-42")
	os.WriteFile(file, []byte("theirs"), 0o640)
	stay := []string{
		filepath.Join(f.root, ".drop-backup"),
		filepath.Join(f.root, ".drop-backup2024ab"),
		filepath.Join(f.root, ".drop-"+stamp(time.Date(2010, 1, 1, 0, 0, 0, 0, time.UTC))),
		filepath.Join(f.root, ".drop-"+stamp(time.Now().Add(time.Hour))),
		filepath.Join(f.root, ".init-12345678901"),
		filepath.Join(f.root, ".init-4294967296"),
		filepath.Join(f.root, ".init-01"),
	}
	for _, dir := range stay {
		os.MkdirAll(dir, 0o750)
	}
	f.clearAllLeftovers()
	for _, dir := range legacy {
		if _, err := os.Lstat(dir); !errors.Is(err, fs.ErrNotExist) {
			t.Errorf("%s, the previous version's, was left: %v", filepath.Base(dir), err)
		}
	}
	for _, p := range append(stay, link, file, filepath.Join(target, "keep")) {
		if _, err := os.Lstat(p); err != nil {
			t.Errorf("%s, not the previous version's, was removed: %v", filepath.Base(p), err)
		}
	}
}

// A reclaim whose request is gone (the caller hung up, the deadline passed) takes no further
// clone: it stops before the next one.
func TestACanceledReclaimTakesNoMoreClones(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	var retired []string
	for _, c := range []string{"ab", "cd", "ef"} {
		retired = append(retired, madeClone(t, filepath.Join(f.root, strings.Repeat(c, 16)+".git")))
	}
	f.minFree = 1 << 20
	f.free = fullWhile(retired...)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f.removing = func() { cancel() } // the caller hangs up during the first removal
	took := false
	if r := f.reclaim(ctx, ClonePath(f.root, repo, false), &took); r != reclaimCanceled {
		t.Fatalf("a canceled reclaim answered %v", r)
	}
	left := 0
	for _, dir := range retired {
		if _, err := os.Stat(dir); err == nil {
			left++
		}
	}
	if left != 2 {
		t.Fatalf("%d of 3 clones left: a canceled reclaim went on", left)
	}
}

// A clone used after reclaim listed the candidates is judged by when it was used, read again
// under its repository's lock: one now newer than the next candidate is skipped for that one.
func TestAReclaimReadsACandidatesUseAgainUnderItsLock(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{a, b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	bDir, cDir := ClonePath(f.root, b, false), ClonePath(f.root, c, false)
	older, old := time.Now().Add(-2*time.Hour), time.Now().Add(-time.Hour)
	os.Chtimes(bDir, older, older)
	os.Chtimes(cDir, old, old)
	f.minFree = 1 << 20
	f.free = fullWhile(bDir, cDir)
	used := false
	f.beforeTake = func() {
		if !used { // b's snapshot is served after the candidates were listed
			used = true
			now := time.Now()
			os.Chtimes(bDir, now, now)
		}
	}
	f.Ensure(context.Background(), a, prSHA)
	if _, err := os.Stat(bDir); err != nil {
		t.Fatalf("the clone just used was taken: %v", err)
	}
	if _, err := os.Stat(cDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the least recently used clone was kept: %v", err)
	}
}

// A clone skipped for a use since the listing is still taken when no later one can be: the
// next candidate's fetch is running, so the clone just used is the room there is. The busy
// candidate bars nothing: the pass goes on to the next and, finding none idle, comes back to it.
func TestASkippedCandidateIsTakenWhenNoLaterOneIs(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{a, b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	bDir, cDir := ClonePath(f.root, b, false), ClonePath(f.root, c, false)
	older, old := time.Now().Add(-2*time.Hour), time.Now().Add(-time.Hour)
	os.Chtimes(bDir, older, older)
	os.Chtimes(cDir, old, old)
	f.minFree = 1 << 20
	f.free = fullWhile(bDir, cDir)
	used := false
	f.beforeTake = func() {
		if !used {
			used = true
			now := time.Now()
			os.Chtimes(bDir, now, now)
		}
	}
	f.locks[c.Name] <- struct{}{} // c's fetch runs
	defer func() { <-f.locks[c.Name] }()
	f.Ensure(context.Background(), a, prSHA)
	if _, err := os.Stat(bDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the skipped clone was kept though no later one could be taken: %v", err)
	}
	if _, err := os.Stat(cDir); err != nil {
		t.Fatalf("the clone under a running fetch was taken: %v", err)
	}
}

// A reclaim orders the candidates as listed and reads a candidate's use again under its lock
// before it is taken, once more if it went back; it never reads and orders every candidate again
// before each take, which grew with the square of the busy candidates, under the reclaim lock.
// Here none goes back: each is read at most twice.
func TestAReclaimReadsEachCandidatesUseOncePerPass(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a}
	const busy = 40
	var dirs []string
	for i := 0; i < busy; i++ {
		r := Repo{Name: fmt.Sprintf("b%02d", i), Remote: "file://" + bare}
		f.repos[r.Name] = r
		f.locks[r.Name] = make(chan struct{}, 1)
		f.locks[r.Name] <- struct{}{} // its fetch runs
		dirs = append(dirs, madeClone(t, ClonePath(f.root, r, false)))
	}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f.repos[c.Name] = c
	f.locks[c.Name] = make(chan struct{}, 1)
	cDir := madeClone(t, ClonePath(f.root, c, false))
	dirs = append(dirs, cDir) // listed last: the most recently used, so tried last
	for i, d := range dirs {
		at := time.Now().Add(-time.Duration(len(dirs)-i) * time.Minute)
		if err := os.Chtimes(d, at, at); err != nil {
			t.Fatal(err)
		}
	}
	f.minFree = 1 << 20
	f.free = fullWhile(cDir)
	var reads atomic.Int32
	prev := lstat
	lstat = func(p string) (fs.FileInfo, error) {
		reads.Add(1)
		return os.Lstat(p)
	}
	defer func() { lstat = prev }()
	took := false
	if r := f.reclaim(context.Background(), ClonePath(f.root, a, false), &took); r != reclaimOut {
		t.Fatalf("the reclaim answered %v", r)
	}
	if !took {
		t.Fatal("the idle clone was not taken")
	}
	if n := reads.Load(); n > 2*int32(len(dirs)) {
		t.Fatalf("%d reads of the candidates' uses for %d candidates: more than two each", n, len(dirs))
	}
}

// A reclaim whose request is already gone (a fetch that timed out) takes nothing and, with the
// volume still inside its reserve, says it stopped for the request (reclaimCanceled), not that
// there was nothing to take: the caller then keeps its own clone.
func TestAReclaimForAGoneRequestStillReadsTheVolume(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	retired := madeClone(t, filepath.Join(f.root, strings.Repeat("ab", 16)+".git"))
	f.minFree = 1 << 20
	f.free = fullWhile(retired)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	took := false
	if r := f.reclaim(ctx, ClonePath(f.root, repo, false), &took); r != reclaimCanceled {
		t.Fatalf("a reclaim for a gone request answered %v", r)
	}
	if _, err := os.Stat(retired); err != nil {
		t.Fatalf("a reclaim for a gone request took a clone: %v", err)
	}
}

// A request that is gone while its reclaim runs keeps its own clone: the reclaim stopped taking
// for it, not for want of clones to take, and it is answered with its own end, uncharged.
func TestAGoneRequestKeepsItsOwnClone(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatal(err)
	}
	own := ClonePath(f.root, repo, false)
	retired := madeClone(t, filepath.Join(f.root, strings.Repeat("ab", 16)+".git"))
	f.minFree = 1 << 20
	full := fullWhile(retired)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f.free = func(p string) (uint64, error) {
		cancel() // the caller hangs up as the volume is read before the fetch
		return full(p)
	}
	err := f.Ensure(ctx, repo, prSHA)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("a gone request was answered %v", err)
	}
	if _, err := os.Stat(own); err != nil {
		t.Fatalf("a gone request's own clone was removed: %v", err)
	}
}

// A request gone while its clone could not be made, with the volume in its reserve, ends with
// its context's error too, as one gone while its clone is kept does: its reclaim stopped for it.
func TestAGoneRequestWhoseCloneWasNotMadeEndsAsItsContextDid(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	os.MkdirAll(filepath.Join(workDir(f.root), "theirs"), 0o750) // no clone is made through it
	retired := madeClone(t, filepath.Join(f.root, strings.Repeat("ab", 16)+".git"))
	f.minFree = 1 << 20
	full := fullWhile(retired)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f.free = func(p string) (uint64, error) {
		cancel() // the caller hangs up as the volume is read
		return full(p)
	}
	if err := f.Ensure(ctx, repo, prSHA); !errors.Is(err, context.Canceled) {
		t.Fatalf("a gone request was answered %v", err)
	}
}

// The candidates are ordered as listed, once per pass; the order is not read again for each
// take. A candidate used after the listing is judged by the use read again under its lock
// against the next candidate's as listed: one still older than that is taken, used since or not.
func TestAReclaimTakesTheListedLeastRecentlyUsedThoughUsedSince(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{a, b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	bDir, cDir := ClonePath(f.root, b, false), ClonePath(f.root, c, false)
	older, old := time.Now().Add(-2*time.Hour), time.Now().Add(-time.Hour)
	os.Chtimes(bDir, older, older)
	os.Chtimes(cDir, old, old)
	f.minFree = 1 << 20
	f.free = fullWhile(bDir, cDir)
	used := false
	f.beforeTake = func() {
		if !used { // b is used after the listing, still before c's use
			used = true
			since := time.Now().Add(-90 * time.Minute)
			os.Chtimes(bDir, since, since)
		}
	}
	f.Ensure(context.Background(), a, prSHA)
	if _, err := os.Stat(cDir); err != nil {
		t.Fatalf("the clone used more recently as listed was taken: %v", err)
	}
	if _, err := os.Stat(bDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone listed least recently used was kept: %v", err)
	}
}

// Every candidate is used after the listing, the least recently used as listed first and the
// most recently last. Each is compared under its lock with the next one's use, as listed or as
// read again for one that went back, and so each goes back once. The one taken in the end is the
// one used least recently, now as listed: not the one whose turn came with only deferred
// candidates after it, which a comparison skipped altogether would have taken.
func TestAReclaimTakesTheOldestAsListedWhenAllWereUsedSince(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a}
	var dirs []string
	for i, name := range []string{"b", "c", "d"} {
		r := Repo{Name: name, Remote: "file://" + bare}
		f.repos[r.Name] = r
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
		dir := ClonePath(f.root, r, false)
		at := time.Now().Add(-time.Duration(4-i) * time.Hour)
		if err := os.Chtimes(dir, at, at); err != nil {
			t.Fatal(err)
		}
		dirs = append(dirs, dir)
	}
	f.minFree = 1 << 20
	f.free = fullWhile(dirs...)
	used := false
	f.beforeTake = func() {
		if !used { // all three are used after the listing, the least recently used as listed first
			used = true
			for i, dir := range dirs {
				at := time.Now().Add(-time.Duration(3-i) * time.Minute)
				if err := os.Chtimes(dir, at, at); err != nil {
					t.Error(err)
				}
			}
		}
	}
	f.Ensure(context.Background(), a, prSHA)
	if _, err := os.Stat(dirs[0]); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone listed least recently used was kept: %v", err)
	}
	if _, err := os.Stat(dirs[2]); err != nil {
		t.Fatalf("the clone listed most recently used, used moments ago, was taken: %v", err)
	}
}

// Three candidates used after the listing, not in their listed order: the first listed is used
// last, the second first and the third between. Each goes back: the third is older than the
// first, as read again, but newer than the second. The one taken is the second, read least
// recently used, not the third, which a comparison with the first alone would have taken.
func TestAReclaimTakesTheLeastRecentlyUsedOfThoseThatWentBack(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a}
	var dirs []string
	for i, name := range []string{"b", "c", "d"} {
		r := Repo{Name: name, Remote: "file://" + bare}
		f.repos[r.Name] = r
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
		dir := ClonePath(f.root, r, false)
		at := time.Now().Add(-time.Duration(4-i) * time.Hour)
		if err := os.Chtimes(dir, at, at); err != nil {
			t.Fatal(err)
		}
		dirs = append(dirs, dir)
	}
	f.minFree = 1 << 20
	f.free = fullWhile(dirs...)
	used := false
	f.beforeTake = func() {
		if !used {
			used = true
			for i, dir := range dirs { // a minute ago, three minutes ago, two minutes ago
				at := time.Now().Add(-time.Duration([]int{1, 3, 2}[i]) * time.Minute)
				if err := os.Chtimes(dir, at, at); err != nil {
					t.Error(err)
				}
			}
		}
	}
	f.Ensure(context.Background(), a, prSHA)
	if _, err := os.Stat(dirs[1]); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone read least recently used was kept: %v", err)
	}
	for i, dir := range []string{dirs[0], dirs[2]} {
		if _, err := os.Stat(dir); err != nil {
			t.Fatalf("the clone used more recently, %d, was taken: %v", i, err)
		}
	}
}

// wentBack is a fetcher whose candidates b, c and d all go back to the end of the list: each is
// used after the listing, b three minutes ago, c two and d one. It returns their directories, and
// calls second before each candidate's second turn, with the number of that turn from 1.
func wentBack(t *testing.T, second func(dirs []string, turn int)) (f *Fetcher, a Repo, prSHA string, dirs []string) {
	t.Helper()
	bare, mainSHA, prSHA := remoteRepo(t)
	a = Repo{Name: repoName, Remote: "file://" + bare}
	f, _ = testFetcher(t, a)
	f.repos = Repos{a.Name: a}
	for i, name := range []string{"b", "c", "d"} {
		r := Repo{Name: name, Remote: "file://" + bare}
		f.repos[r.Name] = r
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
		dir := ClonePath(f.root, r, false)
		usedAgo(t, dir, time.Duration(4-i)*time.Hour)
		dirs = append(dirs, dir)
	}
	f.minFree = 1 << 20
	f.free = fullWhile(dirs...)
	taken := 0
	f.beforeTake = func() {
		if taken++; taken == 1 {
			for i, dir := range dirs {
				usedAgo(t, dir, time.Duration(3-i)*time.Minute)
			}
		}
		if taken > len(dirs) {
			second(dirs, taken-len(dirs))
		}
	}
	return f, a, prSHA, dirs
}

func usedAgo(t *testing.T, dir string, ago time.Duration) {
	t.Helper()
	at := time.Now().Add(-ago)
	if err := os.Chtimes(dir, at, at); err != nil {
		t.Error(err)
	}
}

// onlyTaken fails unless dirs[taken] is the one clone removed, and every lock is free again.
func onlyTaken(t *testing.T, f *Fetcher, dirs []string, taken int) {
	t.Helper()
	for i, dir := range dirs {
		if _, err := os.Stat(dir); errors.Is(err, fs.ErrNotExist) != (i == taken) {
			t.Errorf("clone %d: %v, want only clone %d removed", i, err, taken)
		}
	}
	for repo, lock := range f.locks {
		if len(lock) != 0 {
			t.Errorf("the lock of %s is still held", repo)
		}
	}
}

// Of those that went back, the first is used once more before its second turn: the next, now
// the least recently used, is taken in its place.
func TestADeferredCloneUsedOnceMoreIsNotTakenOverAnOlderOne(t *testing.T) {
	f, a, prSHA, dirs := wentBack(t, func(dirs []string, turn int) {
		if turn == 1 {
			usedAgo(t, dirs[0], 0)
		}
	})
	f.Ensure(context.Background(), a, prSHA)
	onlyTaken(t, f, dirs, 1)
}

// The least recently used of those that went back cannot be removed after all (its marker goes
// once it was found takeable; a rename that fails ends the same way). The ones read before it are
// still there to take, the least recently used first, so the request finds the room there is.
func TestADeferredCloneThatCannotBeRemovedLeavesTheNext(t *testing.T) {
	turns := 0
	f, a, prSHA, dirs := wentBack(t, func(dirs []string, turn int) {
		turns = turn
		if turn <= 2 { // b and then c are used again, c less recently: d is now the oldest
			usedAgo(t, dirs[turn-1], time.Duration(10*(turn-1))*time.Second)
		}
	})
	full := f.free
	f.free = func(root string) (uint64, error) {
		if turns == 3 { // read after d was found takeable, before it is taken
			os.Remove(filepath.Join(dirs[2], cloneMarker))
		}
		return full(root)
	}
	f.Ensure(context.Background(), a, prSHA)
	if turns != 3 {
		t.Fatalf("%d second turns, want one for each of the three", turns)
	}
	onlyTaken(t, f, dirs, 1)
}

// A candidate whose repository is busy (its fetch runs, or a snapshot is read from it) is passed
// over and the pass goes on to the next candidate, as it always did: a busy clone's use as
// listed bars nothing. So the least recently used clone busy, the next idle one is the room
// there is. Held to the bar of the busy one, every later candidate would be passed over, the
// request answered as a full volume and its own clone removed, with an idle clone left on the
// volume.
func TestABusyOldestCloneIsSkippedForTheNextIdleOne(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{a, b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	aDir, bDir, cDir := ClonePath(f.root, a, false), ClonePath(f.root, b, false), ClonePath(f.root, c, false)
	older, old := time.Now().Add(-2*time.Hour), time.Now().Add(-time.Hour)
	os.Chtimes(bDir, older, older)
	os.Chtimes(cDir, old, old)
	f.minFree = 1 << 20
	f.free = fullWhile(cDir)      // room once the idle clone is gone
	f.locks[b.Name] <- struct{}{} // b's fetch runs
	defer func() { <-f.locks[b.Name] }()
	if err := f.Ensure(context.Background(), a, prSHA); err != nil {
		t.Fatalf("a busy clone barred the idle one: %v", err)
	}
	if _, err := os.Stat(cDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the idle clone was kept: %v", err)
	}
	if _, err := os.Stat(bDir); err != nil {
		t.Fatalf("the clone under a running fetch was taken: %v", err)
	}
	if !hasCommit(context.Background(), aDir, prSHA, t.TempDir()) {
		t.Fatal("the requested commit was not fetched")
	}
}

// The requester's own clone of the other object format is judged like any other candidate, by
// its use read under the requester's lock, and is not taken over a clone known to be older. A
// busy candidate (its repository's fetch runs) between them is passed over and bars nothing: a
// clone passed over because it was used since the listing, still older than the requester's
// other clone, goes back and is taken before it; the requester's other clone stays.
func TestABusyCandidateIsSkippedForTheRequestersOtherClone(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	other := ClonePath(f.root, a, true)
	madeClone(t, other)
	bDir, cDir := ClonePath(f.root, b, false), ClonePath(f.root, c, false)
	oldest, middle, newest := time.Now().Add(-3*time.Hour), time.Now().Add(-2*time.Hour), time.Now().Add(-time.Hour)
	os.Chtimes(bDir, oldest, oldest)
	os.Chtimes(cDir, middle, middle)
	os.Chtimes(other, newest, newest)
	f.minFree = 1 << 20
	f.free = fullWhile(bDir) // room once the least recently used clone is gone
	used := false
	f.beforeTake = func() {
		if !used { // b is used after the listing: newer than c as listed, older than the requester's other clone
			used = true
			since := time.Now().Add(-90 * time.Minute)
			os.Chtimes(bDir, since, since)
		}
	}
	f.locks[c.Name] <- struct{}{} // c's fetch runs
	defer func() { <-f.locks[c.Name] }()
	if err := f.Ensure(context.Background(), a, prSHA); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(bDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone still older than the requester's other clone was kept: %v", err)
	}
	for _, dir := range []string{cDir, other} {
		if _, err := os.Stat(dir); err != nil {
			t.Fatalf("%s was taken: %v", filepath.Base(dir), err)
		}
	}
}

// A reclaim that took every clone it could, with its request gone only during the last one, was
// not enough: it answers inside, not that it stopped for the request.
func TestAReclaimThatRanOutIsNotCanceled(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	retired := madeClone(t, filepath.Join(f.root, strings.Repeat("ab", 16)+".git"))
	f.minFree = 1 << 20
	f.free = fullWhile(retired, f.root) // inside, whatever is taken
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f.removing = func() { cancel() }
	took := false
	if r := f.reclaim(ctx, ClonePath(f.root, repo, false), &took); r != reclaimInside {
		t.Fatalf("a reclaim that ran out answered %v", r)
	}
}

// A request that already took its one clone in use would take no more anyway: its request
// being gone is not what stopped the reclaim, so it is not answered canceled.
func TestAReclaimThatHadTakenItsCloneIsNotCanceled(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b}
	f.locks[b.Name] = make(chan struct{}, 1)
	bDir := madeClone(t, ClonePath(f.root, b, false))
	f.minFree = 1 << 20
	f.free = fullWhile(bDir)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	took := true
	if r := f.reclaim(ctx, ClonePath(f.root, a, false), &took); r != reclaimInside {
		t.Fatalf("a reclaim that had taken its clone answered %v", r)
	}
}

// A failed fetch counts as running until its partial pack is cleared: until then that pack may be
// what holds the volume in its reserve.
func TestAFailedFetchRunsUntilItsLeftoversAreCleared(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	running := -1
	f.afterClear = func() { running = f.fetchesRunning() }
	if err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40)); err == nil {
		t.Fatal("a missing commit was fetched")
	}
	if running != 1 {
		t.Fatalf("fetches running as the leftovers were cleared: %d", running)
	}
	if n := f.fetchesRunning(); n != 0 {
		t.Fatalf("fetches running after: %d", n)
	}
}

// Another configured repository's clone, least recently used first, makes room too, but never one
// a snapshot is being read from, nor one whose fetch is running.
func TestAFullVolumeGivesUpAnotherRepositorysIdleClone(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "other", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b}
	f.locks[b.Name] = make(chan struct{}, 1)
	release, err := f.EnsureLeased(context.Background(), b, mainSHA)
	if err != nil {
		t.Fatal(err)
	}
	other := ClonePath(f.root, b, false)
	f.minFree = 1 << 20
	f.free = fullWhile(other)
	// b's snapshot is being read: kept, and a is answered as a full volume, uncharged.
	if err := f.Ensure(context.Background(), a, mainSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(other); err != nil {
		t.Fatalf("a clone was removed under its reader: %v", err)
	}
	release()
	// b's fetch is running: kept as well.
	f.locks[b.Name] <- struct{}{}
	if err := f.Ensure(context.Background(), a, mainSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(other); err != nil {
		t.Fatalf("a clone was removed under its fetch: %v", err)
	}
	<-f.locks[b.Name]
	// Idle: it goes, and a is fetched.
	if err := f.Ensure(context.Background(), a, prSHA); err != nil {
		t.Fatalf("an idle clone kept the volume full: %v", err)
	}
	if _, err := os.Stat(other); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the idle clone was kept: %v", err)
	}
}

// A fetch that finds the volume inside its reserve does not remove its own repository's clone
// while a snapshot is being read from it; once the reader is done, it does.
func TestAClonesReaderKeepsItFromTheReserve(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	release, err := f.EnsureLeased(context.Background(), repo, mainSHA)
	if err != nil {
		t.Fatal(err)
	}
	dir := ClonePath(f.root, repo, false)
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil }
	if err := f.Ensure(context.Background(), repo, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("the clone was removed under its reader: %v", err)
	}
	release()
	release() // a second call changes nothing
	if err := f.Ensure(context.Background(), repo, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(dir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the clone was kept once read: %v", err)
	}
}

// Through the service: a request for the same repository that finds the volume inside its
// reserve, between the first request's fetch and its stream, leaves the first one's clone to it.
func TestASnapshotIsStreamedFromAClonesItsLeaseKeeps(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	_, client := testFetchService(t, Repos{repoName: repo}, repo, func(s *FetchServer, _ *http.Server) {
		s.ensure = func(ctx context.Context, r Repo, sha string) (func(), error) {
			release, err := s.f.EnsureLeased(ctx, r, sha)
			if err != nil {
				return nil, err
			}
			// Another request comes in now, with the volume inside its reserve.
			s.f.minFree = 1 << 20
			s.f.free = func(string) (uint64, error) { return 0, nil }
			if err := s.f.Ensure(ctx, r, prSHA); !errors.Is(err, errVolumeFull) {
				t.Errorf("the second request: %v", err)
			}
			s.f.minFree = 0
			return release, nil
		}
	})
	if _, err := client.Snapshot(context.Background(), repo, mainSHA, t.TempDir(), DefaultSnapshotLimits); err != nil {
		t.Fatalf("the clone went under the stream: %v", err)
	}
}

// A per-commit deadline that does not cover the wait for the fetch service is reported at start.
func TestAShortRequestDeadlineIsReported(t *testing.T) {
	wait, index := 3*600*time.Second+2*time.Minute, 900*time.Second
	if msg := fetchWaitWarning(3600*time.Second, wait, index); msg != "" {
		t.Fatalf("the shipped settings: %q", msg)
	}
	// Above the wait, but with no time left to index.
	if msg := fetchWaitWarning(wait+time.Second, wait, index); !strings.Contains(msg, "CODE_INTEL_REQUEST_TIMEOUT_SECONDS") {
		t.Fatalf("%q", msg)
	}
}

// A volume whose free space stops being readable part way through a reclaim loses nothing more.
func TestAReclaimThatCannotReadTheVolumeStops(t *testing.T) {
	f, _ := testFetcher(t, Repo{Name: repoName, Remote: "file:///nowhere.git"})
	var retired []string
	for _, c := range []string{"ab", "cd", "ef"} {
		retired = append(retired, madeClone(t, filepath.Join(f.root, strings.Repeat(c, 16)+".git")))
	}
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 1 {
			return 0, nil
		}
		return 0, errors.New("statfs")
	}
	if r := f.reclaim(context.Background(), ClonePath(f.root, Repo{Name: repoName, Remote: "file:///nowhere.git"}, false), new(bool)); r != reclaimUnsure {
		t.Fatalf("reported %v", r)
	}
	// Nor after a killed fetch.
	f.free = func(string) (uint64, error) { return 0, errors.New("statfs") }
	f.dropRetired("")
	for _, dir := range retired {
		if _, err := os.Stat(dir); err != nil {
			t.Fatalf("removed although the volume could not be read: %v", err)
		}
	}
	// While another reclaim runs, one does not wait for it.
	f.free = func(string) (uint64, error) { return 0, nil }
	f.reclaimMu.Lock()
	done := make(chan reclaimResult)
	go func() { done <- f.reclaim(context.Background(), "", new(bool)) }()
	select {
	case r := <-done:
		if r != reclaimUnsure {
			t.Fatalf("reported %v while another reclaim ran", r)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("a reclaim waited for another")
	}
	f.reclaimMu.Unlock()
}

// A fetch that finds the volume inside its reserve while another repository's reclaim runs keeps
// its own clone: that reclaim may yet make the room. It is answered as a full volume, uncharged.
func TestAFetchKeepsItsCloneWhileAnotherReclaimRuns(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatal(err)
	}
	dir := ClonePath(f.root, repo, false)
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil }
	f.reclaimMu.Lock()
	err := f.Ensure(context.Background(), repo, prSHA)
	f.reclaimMu.Unlock()
	if !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("the clone was removed while another reclaim ran: %v", err)
	}
}

// The requester's own clone of the other object format is reclaimed like another repository's,
// although its lock is the requester's.
func TestAFullVolumeGivesUpTheRequestersOtherFormatClone(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	other := ClonePath(f.root, repo, true)
	os.MkdirAll(filepath.Join(other, "objects"), 0o750)
	f.minFree = 1 << 20
	f.free = fullWhile(other)
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatalf("the other-format clone kept the volume full: %v", err)
	}
	if _, err := os.Stat(other); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the other-format clone was kept: %v", err)
	}
}

// A fetch that worked and leaves the volume inside its reserve while another reclaim runs keeps
// its clone and its answer: the snapshot can be served.
func TestAFetchThatWorkedKeepsItsAnswerWhileAnotherReclaimRuns(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 1 {
			return 1 << 30, nil // before the fetch
		}
		return 0, nil
	}
	f.reclaimMu.Lock()
	err := f.Ensure(context.Background(), repo, mainSHA)
	f.reclaimMu.Unlock()
	if err != nil {
		t.Fatalf("%v", err)
	}
	if !hasCommit(context.Background(), ClonePath(f.root, repo, false), mainSHA, t.TempDir()) {
		t.Fatal("the clone was dropped")
	}
}

// A fetch that worked and leaves the volume inside its reserve while another repository's fetch
// writes its pack keeps its clone and its answer, though no clone in use is left to take: that
// pack may be all that holds the volume in the reserve.
func TestAFetchThatWorkedKeepsItsAnswerWhileAnotherFetchRuns(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 1 {
			return 1 << 30, nil // before the fetch
		}
		return 0, nil
	}
	f.mu.Lock()
	f.fetching = 1 // another repository's fetch
	f.mu.Unlock()
	if err := f.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatalf("%v", err)
	}
	if !hasCommit(context.Background(), ClonePath(f.root, repo, false), mainSHA, t.TempDir()) {
		t.Fatal("the clone was dropped")
	}
}

// While another repository's fetch runs, its partial pack may be all that holds the volume in its
// reserve: a request then takes no clone in use from other repositories, and keeps its own.
func TestAnotherFetchRunningKeepsOtherClones(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{a, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	f.locks[b.Name] = make(chan struct{}, 1)
	f.fetching = 1 // b's fetch is writing its pack
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil }
	if err := f.Ensure(context.Background(), a, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	for _, dir := range []string{ClonePath(f.root, a, false), ClonePath(f.root, c, false)} {
		if _, err := os.Stat(dir); err != nil {
			t.Fatalf("%s removed while another fetch ran: %v", dir, err)
		}
	}
	// Another request that holds its repository's lock but writes no pack does not stop it.
	f.fetching = 0
	f.locks[b.Name] <- struct{}{}
	defer func() { <-f.locks[b.Name] }()
	if err := f.Ensure(context.Background(), a, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, c, false)); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("an idle clone was kept although no other fetch ran: %v", err)
	}
}

// A fetch killed for the reserve removes every clone of no configured repository, and its own,
// but no clone in use by another repository: a repository that does not fit beside them needs a
// larger volume, and does not empty it of every other clone.
func TestAKilledFetchTakesOnlyRetiredClones(t *testing.T) {
	bare, mainSHA, _ := remoteRepo(t)
	b := Repo{Name: "b", Remote: "file://" + bare}
	hold := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { <-hold }))
	defer srv.Close()
	defer close(hold)
	slow := Repo{Name: repoName, Remote: srv.URL + "/o/r.git"}
	f, _ := testFetcher(t, slow)
	f.repos = Repos{slow.Name: slow, b.Name: b}
	f.locks[b.Name] = make(chan struct{}, 1)
	if err := f.Ensure(context.Background(), b, mainSHA); err != nil {
		t.Fatal(err)
	}
	retired := filepath.Join(f.root, strings.Repeat("ab", 16)+".git")
	madeClone(t, retired)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 2 {
			return 0, nil // the watcher's first look
		}
		return 1 << 30, nil
	}
	if err := f.Ensure(context.Background(), slow, strings.Repeat("1", 40)); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	for dir, want := range map[string]bool{retired: false, ClonePath(f.root, b, false): true, ClonePath(f.root, slow, false): false} {
		if _, err := os.Stat(dir); (err == nil) != want {
			t.Errorf("%s: kept %v, want %v", dir, err == nil, want)
		}
	}
}

// One request takes at most one clone in use from the others, so a free-space count that lags
// behind removals (some storage frees blocks later) does not cost every other repository its
// clone.
func TestARequestTakesAtMostOneCloneInUse(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	long := time.Now().Add(-time.Hour)
	os.Chtimes(ClonePath(f.root, b, false), long, long)
	f.minFree = 1 << 20
	f.free = func(string) (uint64, error) { return 0, nil } // never shows the room
	if err := f.Ensure(context.Background(), a, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, b, false)); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the least recently used clone was kept: %v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, c, false)); err != nil {
		t.Fatalf("a second clone in use was taken: %v", err)
	}
}

// A fetch that failed, with the volume inside its reserve and the reclaim after it unsure, is the
// volume's, not the commit's: it is answered as a full volume, uncharged.
func TestAFailedFetchInAFullVolumeIsNotCharged(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	f.minFree = 1 << 20
	var calls atomic.Int32
	f.free = func(string) (uint64, error) {
		if calls.Add(1) == 1 {
			return 1 << 30, nil // before the fetch
		}
		return 0, nil
	}
	f.reclaimMu.Lock()
	err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40))
	f.reclaimMu.Unlock()
	if !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, repo, false)); err != nil {
		t.Fatalf("the clone was removed while another reclaim ran: %v", err)
	}
}

// A request whose reclaim before the fetch took a clone in use takes none after it, even if the
// fetch leaves the volume inside its reserve again.
func TestOneCloneInUseAcrossBothReclaimsOfARequest(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	a := Repo{Name: repoName, Remote: "file://" + bare}
	b := Repo{Name: "b", Remote: "file://" + bare}
	c := Repo{Name: "c", Remote: "file://" + bare}
	f, _ := testFetcher(t, a)
	f.repos = Repos{a.Name: a, b.Name: b, c.Name: c}
	for _, r := range []Repo{b, c} {
		f.locks[r.Name] = make(chan struct{}, 1)
		if err := f.Ensure(context.Background(), r, mainSHA); err != nil {
			t.Fatal(err)
		}
	}
	long := time.Now().Add(-time.Hour)
	os.Chtimes(ClonePath(f.root, b, false), long, long)
	bDir := ClonePath(f.root, b, false)
	f.minFree = 1 << 20
	var afterB atomic.Int32
	f.free = func(string) (uint64, error) {
		if _, err := os.Stat(bDir); err == nil {
			return 0, nil
		}
		if afterB.Add(1) == 1 {
			return 1 << 30, nil // taking b made room, for the fetch
		}
		return 0, nil // and the fetch filled it again
	}
	if err := f.Ensure(context.Background(), a, prSHA); !errors.Is(err, errVolumeFull) {
		t.Fatalf("%v", err)
	}
	if _, err := os.Stat(bDir); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("b was kept: %v", err)
	}
	if _, err := os.Stat(ClonePath(f.root, c, false)); err != nil {
		t.Fatalf("a second clone in use was taken by the same request: %v", err)
	}
}
