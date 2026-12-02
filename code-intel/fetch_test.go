package main

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"net/http"
	"net/http/cgi"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// remoteRepo is a bare repository standing in for the forge: main has one commit, and a pull
// request head that is not on main is under refs/pull/1/head, as GitHub keeps it.
func remoteRepo(t *testing.T) (bare, mainSHA, prSHA string) {
	t.Helper()
	work, mainSHA := gitRepo(t)
	bare = filepath.Join(t.TempDir(), "remote.git")
	run := func(dir string, args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = append(gitEnv(t.TempDir()), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@e", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@e")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	run(work, "init", "-q", "--bare", bare)
	run(work, "push", "-q", bare, "HEAD:refs/heads/main")
	run(work, "checkout", "-q", "-b", "pr")
	os.WriteFile(filepath.Join(work, "pkg", "b.py"), []byte("def g():\n    return 2\n"), 0o640)
	run(work, "add", "-A")
	run(work, "commit", "-q", "-m", "two")
	prSHA = run(work, "rev-parse", "HEAD")
	run(work, "push", "-q", bare, "HEAD:refs/pull/1/head")
	run(bare, "symbolic-ref", "HEAD", "refs/heads/main")
	return bare, mainSHA, prSHA
}

func testFetcher(t *testing.T, repo Repo) (*Fetcher, *strings.Builder) {
	t.Helper()
	var logs strings.Builder
	var mu sync.Mutex
	f := NewFetcher(t.TempDir(), "", t.TempDir(), 30*time.Second, Repos{repo.Name: repo})
	f.anyScheme = true
	f.minFree = 0
	f.logf = func(format string, args ...any) {
		mu.Lock()
		defer mu.Unlock()
		logs.WriteString(strings.TrimSpace(fmt.Sprintf(format, args...)) + "\n")
	}
	return f, &logs
}

func TestFetchClonesTheCommitByIDAndSnapshotsFromIt(t *testing.T) {
	bare, mainSHA, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	for _, sha := range []string{prSHA, mainSHA} {
		if err := f.Ensure(context.Background(), repo, sha); err != nil {
			t.Fatalf("%s: %v", sha, err)
		}
	}
	clone := ClonePath(f.root, repo, false)
	if partialClone(context.Background(), clone, t.TempDir()) {
		t.Fatal("the clone is partial: the snapshot would refuse it")
	}
	dir := t.TempDir()
	snap, err := TakeSnapshot(context.Background(), clone, prSHA, dir, t.TempDir(), DefaultSnapshotLimits)
	if err != nil || snap.Files != 2 {
		t.Fatalf("%+v %v", snap, err)
	}
	// A fetch killed part way leaves shallow.lock and a partial pack; the next one still runs.
	os.WriteFile(filepath.Join(clone, "shallow.lock"), nil, 0o640)
	os.WriteFile(filepath.Join(clone, "objects", "pack", "tmp_pack_x"), []byte("partial"), 0o640)
	other := strings.Repeat("4", 40)
	if err := f.Ensure(context.Background(), repo, other); err == nil {
		t.Fatal("a missing commit was fetched")
	}
	if _, err := os.Stat(filepath.Join(clone, "objects", "pack", "tmp_pack_x")); err == nil {
		t.Fatal("a partial pack was left")
	}
	// In a clone that holds main only, a stale shallow.lock does not block fetching the pull
	// request head.
	f2, _ := testFetcher(t, repo)
	clone2 := ClonePath(f2.root, repo, false)
	if err := f2.Ensure(context.Background(), repo, mainSHA); err != nil {
		t.Fatal(err)
	}
	os.WriteFile(filepath.Join(clone2, "shallow.lock"), nil, 0o640)
	os.WriteFile(filepath.Join(clone2, "refs", "code-intel", "last.lock"), nil, 0o640)
	if err := f2.Ensure(context.Background(), repo, prSHA); err != nil {
		t.Fatalf("a stale lock blocked the fetch: %v", err)
	}
	// A commit already in the clone is not fetched again: with the remote gone it still answers.
	os.RemoveAll(bare)
	if err := f.Ensure(context.Background(), repo, prSHA); err != nil {
		t.Fatal(err)
	}
	// One commit deep: the clone holds the commits asked for, recorded as shallow.
	if b, err := os.ReadFile(filepath.Join(clone, "shallow")); err != nil || !strings.Contains(string(b), prSHA) {
		t.Fatalf("shallow: %q %v", b, err)
	}
	if info, err := os.Stat(clone); err != nil || info.Mode().Perm() != 0o750 {
		t.Fatalf("clone mode: %v %v", info.Mode(), err)
	}
	if _, err := os.Stat(filepath.Join(clone, "hooks")); err == nil {
		t.Fatal("the clone has a hooks directory from a template")
	}
}

func TestFetchFailsClosed(t *testing.T) {
	bare, _, _ := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	missing := strings.Repeat("1", 40)
	if err := f.Ensure(context.Background(), repo, missing); err == nil {
		t.Fatal("a commit the remote does not have was reported fetched")
	}
	for _, sha := range []string{"main", "HEAD", "--upload-pack=touch /tmp/x", strings.Repeat("a", 39)} {
		if err := f.Ensure(context.Background(), repo, sha); err == nil {
			t.Fatalf("%q accepted", sha)
		}
	}
	gone := Repo{Name: repoName, Remote: "file://" + filepath.Join(t.TempDir(), "nothing.git")}
	if err := f.Ensure(context.Background(), gone, missing); err == nil {
		t.Fatal("an unreachable remote was reported fetched")
	}
	if err := f.Ensure(context.Background(), Repo{Name: "other", Remote: "file://" + bare}, missing); err == nil {
		t.Fatal("an unconfigured repository was fetched")
	}
	// A volume without the reserve left is not fetched into.
	f.minFree = 1 << 62
	if err := f.Ensure(context.Background(), repo, missing); err == nil || !strings.Contains(err.Error(), "full") {
		t.Fatalf("fetched into a full volume: %v", err)
	}
	f.minFree = 0
	// repos.json's https-only rule holds outside tests.
	f.anyScheme = false
	if err := f.Ensure(context.Background(), repo, missing); err == nil || !strings.Contains(err.Error(), "https") {
		t.Fatalf("a file:// remote was fetched: %v", err)
	}
}

func TestFetchIsBounded(t *testing.T) {
	// A server that accepts the connection and never answers.
	hold := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { <-hold }))
	defer srv.Close()
	defer close(hold)
	repo := Repo{Name: repoName, Remote: srv.URL + "/o/r.git"}
	f, _ := testFetcher(t, repo)
	f.timeout = 2 * time.Second
	start := time.Now()
	err := f.Ensure(context.Background(), repo, strings.Repeat("1", 40))
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("%v", err)
	}
	if took := time.Since(start); took > 15*time.Second {
		t.Fatalf("the fetch took %s past its 2s deadline", took)
	}
	// A caller waiting for the repository's lock gives up with its own context.
	f.locks[repoName] <- struct{}{}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	if err := f.Ensure(ctx, repo, strings.Repeat("1", 40)); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("waiting for the lock: %v", err)
	}
	<-f.locks[repoName]
}

// gitHTTPServer serves a bare repository over git's smart HTTP protocol through
// git-http-backend, recording each request's Authorization header.
func gitHTTPServer(t *testing.T, bare string) (*httptest.Server, func() []string) {
	t.Helper()
	out, err := exec.Command("git", "--exec-path").Output()
	if err != nil {
		t.Skip("git not installed")
	}
	backend := filepath.Join(strings.TrimSpace(string(out)), "git-http-backend")
	if _, err := os.Stat(backend); err != nil {
		t.Skip("git-http-backend not installed")
	}
	var mu sync.Mutex
	var seen []string
	h := &cgi.Handler{Path: backend, Env: []string{"GIT_PROJECT_ROOT=" + filepath.Dir(bare), "GIT_HTTP_EXPORT_ALL=1",
		"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null"}}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seen = append(seen, r.Header.Get("Authorization"))
		mu.Unlock()
		h.ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv, func() []string {
		mu.Lock()
		defer mu.Unlock()
		return append([]string(nil), seen...)
	}
}

func TestFetchCredentialGoesInAHeaderOnly(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	srv, seen := gitHTTPServer(t, bare)
	const token = "not-a-real-token-for-tests"
	creds := t.TempDir()
	os.WriteFile(filepath.Join(creds, "forge"), []byte(token+"\n"), 0o600)
	private := Repo{Name: repoName, Remote: srv.URL + "/remote.git", Token: "forge"}
	f, logs := testFetcher(t, private)
	f.credentials = creds
	if err := f.Ensure(context.Background(), private, prSHA); err != nil {
		t.Fatal(err)
	}
	want := "Basic " + base64.StdEncoding.EncodeToString([]byte("oauth2:"+token))
	got := seen()
	if len(got) == 0 {
		t.Fatal("no request reached the server")
	}
	for _, h := range got {
		if h != want {
			t.Fatalf("Authorization %q", h)
		}
	}
	// Never in argv or the clone's configuration.
	for _, a := range append(f.fetchConfig(private.Remote), fetchArgs(private.Remote, prSHA)...) {
		if strings.Contains(a, token) {
			t.Fatalf("the token is in an argument: %q", a)
		}
	}
	b, _ := os.ReadFile(filepath.Join(ClonePath(f.root, private, false), "config"))
	if strings.Contains(string(b), token) || strings.Contains(string(b), base64.StdEncoding.EncodeToString([]byte("oauth2:"+token))) {
		t.Fatal("the token is in the clone's configuration")
	}
	// A failed fetch neither returns nor logs the token.
	missing := strings.Repeat("2", 40)
	err := f.Ensure(context.Background(), private, missing)
	if err == nil {
		t.Fatal("a missing commit was fetched")
	}
	encoded := base64.StdEncoding.EncodeToString([]byte("oauth2:" + token))
	for _, s := range []string{err.Error(), logs.String()} {
		if strings.Contains(s, token) || strings.Contains(s, encoded) {
			t.Fatalf("the token leaked: %q", s)
		}
	}

	// A public repository sends no header at all.
	public := Repo{Name: "public", Remote: srv.URL + "/remote.git"}
	g, _ := testFetcher(t, public)
	g.credentials = creds
	n := len(seen())
	if err := g.Ensure(context.Background(), public, prSHA); err != nil {
		t.Fatal(err)
	}
	for _, h := range seen()[n:] {
		if h != "" {
			t.Fatalf("a public repository sent %q", h)
		}
	}

	// A private repository whose credential is missing is not fetched at all.
	missingKey := Repo{Name: "private2", Remote: srv.URL + "/remote.git", Token: "absent"}
	h, _ := testFetcher(t, missingKey)
	h.credentials = creds
	n = len(seen())
	if err := h.Ensure(context.Background(), missingKey, prSHA); err == nil {
		t.Fatal("fetched without its credential")
	}
	if len(seen()) != n {
		t.Fatal("a request went out without the credential")
	}
}

func TestAuthHeaderIsScopedToTheRemote(t *testing.T) {
	env := authEnv("https://github.com/o/r.git", "t0k")
	if env[1] != "GIT_CONFIG_KEY_0=http.https://github.com/o/r.git.extraHeader" {
		t.Fatal(env[1])
	}
	if env[2] != "GIT_CONFIG_VALUE_0=Authorization: Basic "+base64.StdEncoding.EncodeToString([]byte("x-access-token:t0k")) {
		t.Fatal(env[2])
	}
}

func TestClonePathStaysUnderRoot(t *testing.T) {
	root := "/clones"
	seen := map[string]bool{}
	for _, name := range []string{"github.com/o/r", "../../etc", "/abs", "a/../../b", "github.com/o/R"} {
		p := ClonePath(root, Repo{Name: name, Remote: "https://h/o/r"}, false)
		if filepath.Dir(p) != root || seen[p] {
			t.Fatalf("%q -> %q", name, p)
		}
		seen[p] = true
	}
}

func TestCloneFollowsTheRemote(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	repo := Repo{Name: repoName, Remote: "file://" + bare}
	f, _ := testFetcher(t, repo)
	if err := f.Ensure(context.Background(), repo, prSHA); err != nil {
		t.Fatal(err)
	}
	// The name now points at another remote, which lacks the commit: the old clone's copy of it
	// is not served under the name.
	moved := Repo{Name: repoName, Remote: "file://" + filepath.Join(t.TempDir(), "other.git")}
	if err := f.Ensure(context.Background(), moved, prSHA); err == nil {
		t.Fatal("a commit of the old remote was served after the name moved")
	}
}

func TestTailWriterKeepsTheEnd(t *testing.T) {
	w := &tailWriter{max: 8}
	w.Write([]byte("Receiving objects: 1%\rReceiving objects: 2%\r"))
	w.Write([]byte("fatal: x"))
	if w.String() != "fatal: x" {
		t.Fatalf("%q", w.String())
	}
}

func TestValidRemote(t *testing.T) {
	if err := validRemote("https://github.com/medici-finance/assay-pr-agent.git"); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"http://github.com/o/r", "file:///repos/r", "ssh://git@github.com/o/r",
		"https://user:pass@github.com/o/r", "https://tok@github.com/o/r", "https://github.com/o/r?x=1",
		"https://github.com/o/r#frag", "https://github.com", "https://github.com/", "https:///o/r",
		"https://github.com/o/r\n", "https://github.com/o r", "-uhttps://github.com/o/r", "ext::sh -c touch% /tmp/x",
		"github.com/o/r"} {
		if validRemote(bad) == nil {
			t.Errorf("%q accepted", bad)
		}
	}
}

func TestLoadReposRemotes(t *testing.T) {
	p := filepath.Join(t.TempDir(), "repos.json")
	os.WriteFile(p, []byte(`{"repos":[{"name":"github.com/o/r","remote":"https://github.com/o/r.git","token":"github"}]}`), 0o640)
	repos, err := LoadRepos(p)
	if err != nil || repos["github.com/o/r"].Remote != "https://github.com/o/r.git" || repos["github.com/o/r"].Token != "github" {
		t.Fatalf("%v %v", repos, err)
	}
	for _, bad := range []string{
		`{"repos":[{"name":"a"}]}`,
		`{"repos":[{"name":"a","checkout":"/x","remote":"https://h/o/r"}]}`,
		`{"repos":[{"name":"a","remote":"http://h/o/r"}]}`,
		`{"repos":[{"name":"a","remote":"https://u:p@h/o/r"}]}`,
		`{"repos":[{"name":"a","checkout":"/x","token":"t"}]}`,
		`{"repos":[{"name":"a","remote":"https://h/o/r","token":"../t"}]}`,
		`{"repos":[{"name":"a","remote":"https://h/o/r","token":".hidden"}]}`,
	} {
		os.WriteFile(p, []byte(bad), 0o640)
		if _, err := LoadRepos(p); err == nil {
			t.Errorf("%s accepted", bad)
		}
	}
}

// Only a clone that answers "no such object" makes a commit missing: a check that could not run
// is an error, which the fetch reports as unavailable and the worker does not charge.
func TestCommitPresentTellsMissingFromUnknown(t *testing.T) {
	bare, _, prSHA := remoteRepo(t)
	home := t.TempDir()
	if ok, err := commitPresent(context.Background(), bare, prSHA, home); !ok || err != nil {
		t.Fatalf("present commit: %v %v", ok, err)
	}
	if ok, err := commitPresent(context.Background(), bare, strings.Repeat("1", 40), home); ok || err != nil {
		t.Fatalf("missing commit: %v %v", ok, err)
	}
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := commitPresent(cancelled, bare, prSHA, home); err == nil {
		t.Fatal("a check that never ran reported an answer")
	}
	if _, err := commitPresent(context.Background(), t.TempDir(), prSHA, home); err == nil {
		t.Fatal("a check git could not run reported an answer")
	}
}

// Only a remote that says it has no such commit charges the head. One that will not serve
// commits by id at all (protocol v0 without allowReachableSHA1InWant) refuses every head alike:
// that is its configuration, retried uncharged, not the commit's fault.
func TestAForgeThatServesNoCommitByIDIsNotCharged(t *testing.T) {
	for out, absent := range map[string]bool{
		"fatal: remote error: upload-pack: not our ref 1234":                      true,
		"fatal: couldn't find remote ref 1234":                                    true,
		"fatal: mismatched algorithms: client sha256; server sha1":                true,
		"error: Server does not allow request for unadvertised object 1234":       false,
		"fatal: unable to access 'https://h/o/r/': Could not resolve host: h":     false,
		"remote: Invalid username or token. fatal: Authentication failed for 'x'": false,
	} {
		if commitAbsent.MatchString(out) != absent {
			t.Errorf("%q: absent=%v", out, !absent)
		}
	}
}
