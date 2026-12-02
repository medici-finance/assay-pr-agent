package main

// code-intel's own clones. Each configured repository with a remote gets a bare clone under the
// clones directory, and a commit is fetched into it, by its id and one commit deep, when a
// request needs it. The worker then snapshots from that clone. Only the fetch container writes
// the clones and holds fetch credentials; the worker mounts them read-only and asks for a commit
// over a Unix socket on a volume the api container does not mount.

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
)

// A key of the fetch credentials Secret: a file name, never a path.
var credentialName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$`)

// validRemote accepts what repos.json may name as a remote: an https URL with a host and a path,
// and nothing that would carry a credential or change what git reads (user info, a query, a
// fragment, whitespace or control characters).
func validRemote(s string) error {
	if strings.IndexFunc(s, func(r rune) bool { return r <= 0x20 || r == 0x7f }) >= 0 {
		return errors.New("the remote holds whitespace or a control character")
	}
	u, err := url.Parse(s)
	if err != nil {
		return errors.New("the remote is not a URL")
	}
	if u.Scheme != "https" || u.Host == "" || u.Opaque != "" || u.Path == "" || u.Path == "/" {
		return errors.New("the remote must be an https URL of a repository")
	}
	if u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || strings.Contains(s, "#") {
		return errors.New("the remote must hold no user, query or fragment (credentials come from the Secret)")
	}
	return nil
}

// ClonePath is where the clone of a repository lives under root. The name and the remote are
// hashed together, so no repository name can reach outside root or another repository's clone,
// and a name pointed at another remote gets a new clone rather than the old remote's commits.
func ClonePath(root string, repo Repo) string {
	sum := sha256.Sum256([]byte(repo.Name + "\x00" + repo.Remote))
	return filepath.Join(root, hex.EncodeToString(sum[:16])+".git")
}

// Fetcher keeps the clones. It runs in the fetch container only.
type Fetcher struct {
	root        string        // the clones volume
	credentials string        // the mounted fetch credentials Secret ("" when none)
	timeout     time.Duration // one fetch, from start to finish
	home        string        // HOME for git: an empty, writable directory
	logf        func(string, ...any)
	locks       map[string]chan struct{} // one per repository with a remote
	// anyScheme lets tests fetch from file:// and http:// remotes; repos.json accepts https only.
	anyScheme bool
	// minFree is the space a fetch must leave on the clones volume: one is refused below it and
	// killed if it brings the volume below it, so no fetch fills the volume for every other.
	minFree uint64
}

// DefaultMinFree is the space on the clones volume that fetches leave free.
const DefaultMinFree = 1 << 30

func NewFetcher(root, credentials, home string, timeout time.Duration, repos Repos) *Fetcher {
	f := &Fetcher{root: root, credentials: credentials, home: home, timeout: timeout, logf: log.Printf,
		locks: map[string]chan struct{}{}, minFree: DefaultMinFree}
	for name, r := range repos {
		if r.Remote != "" {
			f.locks[name] = make(chan struct{}, 1)
		}
	}
	return f
}

// Ensure makes sure the clone of repo holds commit sha, fetching it if it does not. One fetch per
// repository runs at a time; a caller waiting for another's fetch gives up with its context.
func (f *Fetcher) Ensure(ctx context.Context, repo Repo, sha string) error {
	if !fullSHA.MatchString(sha) {
		return errors.New("not a full commit id")
	}
	if len(sha) != 40 {
		// The clones are SHA-1 repositories (git init's default, and the forges').
		return errors.New("SHA-256 repositories cannot be fetched")
	}
	if err := validRemote(repo.Remote); err != nil && !f.anyScheme {
		return err
	}
	lock, ok := f.locks[repo.Name]
	if !ok {
		return errors.New("repository not configured")
	}
	select {
	case lock <- struct{}{}:
	case <-ctx.Done():
		return ctx.Err()
	}
	defer func() { <-lock }()
	ctx, cancel := context.WithTimeout(ctx, f.timeout)
	defer cancel()
	dir := ClonePath(f.root, repo)
	if err := f.initClone(ctx, dir); err != nil {
		return err
	}
	if hasCommit(ctx, dir, sha, f.home) {
		return nil
	}
	var auth []string
	if repo.Token != "" {
		token, err := f.credential(repo.Token)
		if err != nil {
			return err
		}
		auth = authEnv(repo.Remote, token)
	}
	// What a fetch that was killed (deadline, shutdown, out of memory) left: its shallow.lock
	// would refuse every later fetch, its partial pack takes space. This repository's lock is
	// held, so no other git process is writing into the clone.
	clearLeftovers(dir)
	if free, err := freeBytes(f.root); err != nil || free < f.minFree {
		return errVolumeFull
	}
	// Watch the volume while the fetch runs: one that eats into the reserve is killed.
	fctx, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	full := errors.New("the fetch would fill the clones volume")
	go func() {
		for {
			select {
			case <-fctx.Done():
				return
			case <-time.After(time.Second):
			}
			if free, err := freeBytes(f.root); err == nil && free < f.minFree {
				stop(full)
				return
			}
		}
	}()
	if err := f.git(fctx, dir, repo.Remote, auth, fetchArgs(repo.Remote, sha)...); err != nil {
		clearLeftovers(dir)
		// Killed or failed after index-pack had moved the pack into place (a ref lock, the
		// free-space watcher racing the end): the commit is there whole, since index-pack
		// writes a pack only once it is complete.
		// Checked on its own clock: the fetch may have failed because ctx ran out.
		cctx, ccancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		present := hasCommit(cctx, dir, sha, f.home)
		ccancel()
		if present {
			return nil
		}
		if errors.Is(context.Cause(fctx), full) {
			return full
		}
		return err
	}
	// On its own clock, like the check after a failure: a fetch that finished at the deadline
	// is not reported as missing its commit.
	vctx, vcancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer vcancel()
	if !hasCommit(vctx, dir, sha, f.home) {
		return errors.New("the remote did not send that commit")
	}
	return nil
}

// initClone creates an empty bare repository at dir if none is there, atomically: a clone half
// made by a killed fetch is never mistaken for one.
func (f *Fetcher) initClone(ctx context.Context, dir string) error {
	if _, err := os.Stat(filepath.Join(dir, "objects")); err == nil {
		return nil
	}
	tmp, err := os.MkdirTemp(f.root, ".init-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	// MkdirTemp makes it 0700; the worker reads the clone under the pod's fsGroup, whose setgid
	// bit is kept so what git writes inside stays in that group.
	if err := os.Chmod(tmp, 0o750|os.ModeSetgid); err != nil {
		return err
	}
	// No template: no sample hooks, no description file.
	if err := f.git(ctx, "", "", nil, "init", "--quiet", "--bare", "--template=", tmp); err != nil {
		return err
	}
	if err := os.Rename(tmp, dir); err != nil {
		// Another fetch made it first, or the directory is there but is no repository.
		if _, serr := os.Stat(filepath.Join(dir, "objects")); serr != nil {
			return err
		}
	}
	return nil
}

// credential reads a key of the mounted Secret, fresh on every fetch so a rotated token is used.
func (f *Fetcher) credential(name string) (string, error) {
	if f.credentials == "" || !credentialName.MatchString(name) {
		return "", errNoCredential
	}
	b, err := os.ReadFile(filepath.Join(f.credentials, name))
	token := strings.TrimSpace(string(b))
	if err != nil || token == "" || strings.ContainsAny(token, "\r\n") {
		return "", errNoCredential
	}
	return token, nil
}

// fetchArgs fetches one commit, one commit deep, and nothing else: no tags, no submodules, no
// FETCH_HEAD. The remote and the id are validated before they get here, and "--" ends the
// options in any case. The commit is kept as refs/code-intel/last, so the next fetch offers it
// to the forge and receives only what that commit lacks, not a whole tree again.
func fetchArgs(remote, sha string) []string {
	// --progress: the forge sends progress while it counts objects, so a slow start is not
	// taken for a stalled transfer by http.lowSpeedTime. It goes to the log, truncated.
	return []string{"fetch", "--progress", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
		"--depth=1", "--", remote, "+" + sha + ":refs/code-intel/last"}
}

// authEnv passes the token to git as an HTTP header for this remote's URL only, through the
// environment of that one git process: never in its arguments (which other processes can list)
// or in the clone's configuration.
func authEnv(remote, token string) []string {
	user := "oauth2"
	if u, err := url.Parse(remote); err == nil && strings.EqualFold(u.Hostname(), "github.com") {
		user = "x-access-token"
	}
	return []string{
		"GIT_CONFIG_COUNT=1",
		"GIT_CONFIG_KEY_0=http." + remote + ".extraHeader",
		"GIT_CONFIG_VALUE_0=Authorization: Basic " + base64.StdEncoding.EncodeToString([]byte(user+":"+token)),
	}
}

// fetchConfig hardens every git run of the fetcher: the remote's own scheme only, no redirect
// (a header must not follow one to another host), no credential helper or prompt, no hooks, no
// automatic gc (the worker reads the clone while the next fetch writes it), and a fetch that
// stays below 1 byte/s for two minutes is dropped before the overall deadline.
func (f *Fetcher) fetchConfig(remote string) []string {
	scheme := "https"
	if u, err := url.Parse(remote); err == nil && f.anyScheme && u.Scheme != "" {
		scheme = u.Scheme
	}
	return []string{"-c", "protocol.allow=never", "-c", "protocol." + scheme + ".allow=always",
		"-c", "http.followRedirects=false", "-c", "credential.helper=", "-c", "core.askPass=",
		"-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
		"-c", "fetch.writeCommitGraph=false", "-c", "submodule.recurse=false",
		"-c", "http.lowSpeedLimit=1", "-c", "http.lowSpeedTime=120",
		// Every pack goes through index-pack, which moves it into place whole. unpack-objects
		// (git's choice below 100 objects) writes the commit first, so a fetch killed part way
		// could leave a commit without its tree, and the clone would answer that it has it.
		"-c", "fetch.unpackLimit=1", "-c", "transfer.unpackLimit=1",
		// index-pack otherwise sizes its threads, and their delta caches, by the node's CPUs,
		// not the container's limit.
		"-c", "pack.threads=1"}
}

// git runs one git command in its own process group with the fetcher's environment plus extra,
// killing the group at the deadline. Its output goes to the log, truncated, never to callers.
func (f *Fetcher) git(ctx context.Context, dir, remote string, extra []string, args ...string) error {
	argv := append(f.fetchConfig(remote), args...)
	if dir != "" {
		argv = append([]string{"-C", dir}, argv...)
	}
	cmd := exec.Command("git", argv...)
	env := gitEnv(f.home)
	for _, k := range []string{"HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "GIT_SSL_CAINFO"} {
		if v, ok := os.LookupEnv(k); ok {
			env = append(env, k+"="+v)
		}
	}
	cmd.Env = append(env, extra...)
	// The end of the output: with --progress the start is all progress meter, and git's
	// error comes last.
	lw := &tailWriter{max: 2048}
	cmd.Stdout, cmd.Stderr = lw, lw
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.WaitDelay = 5 * time.Second
	if err := cmd.Start(); err != nil {
		return err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	var err error
	select {
	case err = <-done:
	case <-ctx.Done():
		_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		<-done
		err = ctx.Err()
	}
	// git's helpers (git-remote-https, index-pack) are in the group: none outlives the run.
	_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	if err != nil {
		f.logf("git %s: %v: %s", args[0], err, lastLine(strings.ReplaceAll(lw.String(), "\r", "\n")))
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			return fmt.Errorf("git %s: %w", args[0], err)
		}
		// Callers see the exit status only; git's own messages go to the fetcher's log.
		return fmt.Errorf("git %s failed: %v", args[0], err)
	}
	return nil
}

// clearLeftovers removes the locks and partial pack a killed fetch leaves in a clone. Call it only
// while holding the repository's lock.
func clearLeftovers(dir string) {
	for _, lock := range []string{"shallow.lock", "packed-refs.lock", "refs/code-intel/last.lock"} {
		os.Remove(filepath.Join(dir, filepath.FromSlash(lock)))
	}
	if tmp, err := filepath.Glob(filepath.Join(dir, "objects", "pack", "tmp_*")); err == nil {
		for _, p := range tmp {
			os.Remove(p)
		}
	}
}

// freeBytes is the space an unprivileged writer has left on the volume holding dir.
func freeBytes(dir string) (uint64, error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return 0, err
	}
	return uint64(st.Bavail) * uint64(st.Bsize), nil
}

// hasCommit reports whether the clone has sha as a commit of its own.
func hasCommit(ctx context.Context, dir, sha, home string) bool {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", dir, "cat-file", "-t", sha)
	cmd.Env = gitEnv(home)
	out, err := cmd.Output()
	return err == nil && strings.TrimSpace(string(out)) == "commit"
}

// The socket protocol: one JSON request line, one JSON answer line, per connection.
type fetchRequest struct {
	Repo string `json:"repo"`
	// The remote the asker's repos.json names: a fetcher that read another (one container
	// restarted after the ConfigMap changed) refuses, rather than fill a clone the asker will
	// not read.
	Remote string `json:"remote"`
	SHA    string `json:"sha"`
}

type fetchAnswer struct {
	Error string `json:"error,omitempty"`
	// Unavailable: no fetch ran, for a reason that is not the commit's (the configuration, a
	// missing credential, a full volume). The head does not spend an attempt on it.
	Unavailable bool `json:"unavailable,omitempty"`
}

var (
	errVolumeFull   = errors.New("the clones volume is full")
	errNoCredential = errors.New("the repository's credential is not available")
)

// maxFetchClients bounds the connections served at once; the worker makes one at a time.
const maxFetchClients = 4

// Serve answers fetch requests on the listener until ctx ends.
func (f *Fetcher) Serve(ctx context.Context, l net.Listener, repos Repos) error {
	go func() { <-ctx.Done(); l.Close() }()
	slots := make(chan struct{}, maxFetchClients)
	for {
		conn, err := l.Accept()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			if errors.Is(err, net.ErrClosed) {
				return err
			}
			// Out of file descriptors, say: keep serving rather than kill the fetches running.
			f.logf("accept: %v", err)
			time.Sleep(time.Second)
			continue
		}
		select {
		case slots <- struct{}{}:
			go func() {
				defer func() { <-slots }()
				f.handle(ctx, conn, repos)
			}()
		default:
			conn.SetWriteDeadline(time.Now().Add(time.Second))
			json.NewEncoder(conn).Encode(fetchAnswer{Error: busyAnswer})
			conn.Close()
		}
	}
}

func (f *Fetcher) handle(ctx context.Context, conn net.Conn, repos Repos) {
	defer conn.Close()
	conn.SetReadDeadline(time.Now().Add(5 * time.Second))
	line, err := bufio.NewReader(&limitedReader{r: conn, left: 4096}).ReadBytes('\n')
	if err != nil {
		return
	}
	// A client that hangs up (it gave up, or the worker restarted) cancels its fetch, so no
	// orphan holds the repository's lock or a connection slot.
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	conn.SetReadDeadline(time.Time{})
	go func() {
		var b [1]byte
		for {
			if _, err := conn.Read(b[:]); err != nil {
				cancel()
				return
			}
		}
	}()
	var req fetchRequest
	answer := fetchAnswer{}
	if err := json.Unmarshal(line, &req); err != nil {
		answer.Error = "bad request"
	} else if repo, ok := repos[req.Repo]; !ok || repo.Remote == "" {
		answer.Error, answer.Unavailable = "repository not configured for fetching", true
	} else if repo.Remote != req.Remote {
		answer.Error, answer.Unavailable = "the fetch service has another remote for this repository; restart the pod after changing repos.json", true
	} else if err := f.Ensure(ctx, repo, req.SHA); err != nil {
		answer.Error = err.Error()
		answer.Unavailable = errors.Is(err, errVolumeFull) || errors.Is(err, errNoCredential)
	}
	conn.SetWriteDeadline(time.Now().Add(5 * time.Second))
	json.NewEncoder(conn).Encode(answer)
}

// FetchClient asks the fetch container for a commit, waiting at most wait (and never past ctx).
func FetchClient(socket string, wait time.Duration) func(context.Context, Repo, string) error {
	return func(ctx context.Context, repo Repo, sha string) error {
		ctx, cancel := context.WithTimeout(ctx, wait)
		defer cancel()
		conn, err := dialFetch(ctx, socket)
		if err != nil {
			return fmt.Errorf("%w: %v", ErrFetchUnavailable, err)
		}
		defer conn.Close()
		if dl, ok := ctx.Deadline(); ok {
			conn.SetDeadline(dl)
		}
		stop := context.AfterFunc(ctx, func() { conn.SetDeadline(time.Unix(1, 0)) })
		defer stop()
		if err := json.NewEncoder(conn).Encode(fetchRequest{Repo: repo.Name, Remote: repo.Remote, SHA: sha}); err != nil {
			// Nothing has started: the service closed the connection (busy) before the request.
			return fmt.Errorf("%w: %v", ErrFetchUnavailable, err)
		}
		line, err := bufio.NewReader(&limitedReader{r: conn, left: 4096}).ReadBytes('\n')
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return fmt.Errorf("the fetch service did not answer: %w", err)
		}
		var answer fetchAnswer
		if err := json.Unmarshal(line, &answer); err != nil {
			return errors.New("the fetch service sent a bad answer")
		}
		if answer.Error == busyAnswer || answer.Unavailable {
			return fmt.Errorf("%w: %s", ErrFetchUnavailable, answer.Error)
		}
		if answer.Error != "" {
			return errors.New(answer.Error)
		}
		return nil
	}
}

// fetchDialWait is how long a client keeps trying to reach the socket: the fetch container may
// be starting or restarting, and a head must not fail for that alone.
var fetchDialWait = time.Minute

func dialFetch(ctx context.Context, socket string) (net.Conn, error) {
	ctx, cancel := context.WithTimeout(ctx, fetchDialWait)
	defer cancel()
	var d net.Dialer
	for {
		conn, err := d.DialContext(ctx, "unix", socket)
		if err == nil {
			return conn, nil
		}
		select {
		case <-ctx.Done():
			return nil, err
		case <-time.After(time.Second):
		}
	}
}

// ErrFetchUnavailable is a fetch that never started: the fetch service could not be reached or
// had no free connection. It says nothing about the commit.
var ErrFetchUnavailable = errors.New("the fetch service is not available")

const busyAnswer = "busy"

// tailWriter keeps the last max bytes written.
type tailWriter struct {
	max int
	b   []byte
	mu  sync.Mutex
}

func (t *tailWriter) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.b = append(t.b, p...)
	if len(t.b) > t.max {
		t.b = append(t.b[:0], t.b[len(t.b)-t.max:]...)
	}
	return len(p), nil
}

func (t *tailWriter) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return string(t.b)
}

type limitedReader struct {
	r    interface{ Read([]byte) (int, error) }
	left int
}

func (l *limitedReader) Read(p []byte) (int, error) {
	if l.left <= 0 {
		return 0, errors.New("line too long")
	}
	if len(p) > l.left {
		p = p[:l.left]
	}
	n, err := l.r.Read(p)
	l.left -= n
	return n, err
}

// serveFetch is `code-intel fetch`: it listens on the socket and fetches into the clones volume.
func serveFetch(ctx context.Context, socket string, f *Fetcher, repos Repos) error {
	if err := os.MkdirAll(f.root, 0o750); err != nil {
		return err
	}
	// Clones half made by a fetcher that was killed.
	if old, err := filepath.Glob(filepath.Join(f.root, ".init-*")); err == nil {
		for _, dir := range old {
			os.RemoveAll(dir)
		}
	}
	os.Remove(socket) // a socket a killed fetcher left
	l, err := net.Listen("unix", socket)
	if err != nil {
		return err
	}
	if err := os.Chmod(socket, 0o660); err != nil {
		l.Close()
		return err
	}
	f.logf("fetcher listening on %s (%d repositories with a remote)", socket, len(f.locks))
	return f.Serve(ctx, l, repos)
}
