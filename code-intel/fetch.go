package main

// code-intel's own clones, kept by the fetch service (fetchserve.go) in a pod of its own. Each
// configured repository gets a bare clone under the clones directory, and a commit is fetched
// into it, by its id and one commit deep, when the worker asks for it. Only the fetch service
// writes the clones, holds forge credentials and reaches the forge; the worker gets a snapshot
// of the commit over the pod network and never mounts the clones.

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"log"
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
// and a name pointed at another remote gets a new clone rather than the old remote's commits. A
// SHA-256 repository's commits go into a SHA-256 clone of its own.
func ClonePath(root string, repo Repo, sha256Objects bool) string {
	sum := sha256.Sum256([]byte(repo.Name + "\x00" + repo.Remote))
	name := hex.EncodeToString(sum[:16])
	if sha256Objects {
		name += "-sha256"
	}
	return filepath.Join(root, name+".git")
}

// Fetcher keeps the clones. It runs in the fetch service only.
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
	free    func(dir string) (uint64, error) // freeBytes; tests replace it
}

// DefaultMinFree is the space on the clones volume that fetches leave free.
const DefaultMinFree = 1 << 30

func NewFetcher(root, credentials, home string, timeout time.Duration, repos Repos) *Fetcher {
	f := &Fetcher{root: root, credentials: credentials, home: home, timeout: timeout, logf: log.Printf,
		locks: map[string]chan struct{}{}, minFree: DefaultMinFree, free: freeBytes}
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
	sha256Objects := len(sha) == 64
	dir := ClonePath(f.root, repo, sha256Objects)
	if err := f.initClone(ctx, dir, sha256Objects); err != nil {
		if free, ferr := f.free(f.root); ferr == nil && free < f.minFree {
			return fmt.Errorf("%w: %v", errVolumeFull, err)
		}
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
	if free, err := f.free(f.root); err != nil || free < f.minFree {
		return errVolumeFull
	}
	// What the clone holds now, so a fetch that ends inside the reserve can be taken back.
	before := takeState(dir)
	// Watch the volume while the fetch runs: one that eats into the reserve is killed.
	fctx, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	full := fmt.Errorf("%w: the fetch would fill it", errVolumeFull)
	go func() {
		for {
			select {
			case <-fctx.Done():
				return
			case <-time.After(time.Second):
			}
			if free, err := f.free(f.root); err == nil && free < f.minFree {
				stop(full)
				return
			}
		}
	}()
	err := f.git(fctx, dir, repo.Remote, auth, fetchArgs(repo.Remote, sha)...)
	// Whether the watcher stopped this fetch, read as git returns: the volume crossing the
	// reserve during the checks below does not turn the forge's answer into a full volume.
	killedFull := errors.Is(context.Cause(fctx), full)
	stop(nil)
	if err != nil {
		clearLeftovers(dir)
		// Killed or failed after index-pack had moved the pack into place (a ref lock, the
		// free-space watcher racing the end): the commit is there whole, since index-pack
		// writes a pack only once it is complete.
		// Checked on its own clock: the fetch may have failed because ctx ran out.
		cctx, ccancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		present := hasCommit(cctx, dir, sha, f.home)
		ccancel()
		if present {
			return f.keepReserve(dir, before)
		}
		if killedFull {
			return full
		}
		if errors.Is(err, errNoSuchCommit) {
			return err
		}
		// Anything else is the forge or the way to it (DNS, a connection, a 5xx, a refused or
		// expired token, the deadline), not the commit: the head keeps its attempts.
		return fmt.Errorf("%w: %w", errForgeUnavailable, err)
	}
	// On its own clock, like the check after a failure: a fetch that finished at the deadline
	// is not reported as missing its commit.
	vctx, vcancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer vcancel()
	present, err := commitPresent(vctx, dir, sha, f.home)
	if err != nil {
		// The check itself failed (its deadline, the pod's memory): nothing says the commit is
		// missing, so the head is not charged.
		return fmt.Errorf("%w: checking the fetched commit: %w", errForgeUnavailable, err)
	}
	if !present {
		return fmt.Errorf("%w: the remote did not send it", errNoSuchCommit)
	}
	return f.keepReserve(dir, before)
}

// cloneState is what a fetch changes in a clone: the packs, the shallow list and the last ref.
type cloneState struct {
	packs         map[string]bool
	shallow, last []byte // nil when absent
}

func takeState(dir string) cloneState {
	st := cloneState{packs: map[string]bool{}}
	if names, err := filepath.Glob(filepath.Join(dir, "objects", "pack", "pack-*")); err == nil {
		for _, n := range names {
			st.packs[n] = true
		}
	}
	st.shallow, _ = os.ReadFile(filepath.Join(dir, "shallow"))
	st.last, _ = os.ReadFile(filepath.Join(dir, "refs", "code-intel", "last"))
	return st
}

// keepReserve takes back a fetch that left the clones volume inside its reserve (it crossed it
// between two checks of the watcher), so no single fetch leaves every other refused: the packs
// it added are removed and the shallow list and last ref put back as they were. Nothing reads
// the new packs: the repository's lock is held, and earlier commits' objects are in older packs.
func (f *Fetcher) keepReserve(dir string, before cloneState) error {
	if free, err := f.free(f.root); err != nil || free >= f.minFree {
		return nil
	}
	restore := func(name string, b []byte) error {
		path := filepath.Join(dir, filepath.FromSlash(name))
		if b == nil {
			if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
				return err
			}
			return nil
		}
		return writeAtomic(path, b)
	}
	// The references first: they must never name a commit whose objects are gone.
	err := errors.Join(restore("refs/code-intel/last", before.last), restore("shallow", before.shallow))
	if err == nil {
		if names, gerr := filepath.Glob(filepath.Join(dir, "objects", "pack", "pack-*")); gerr == nil {
			for _, n := range names {
				if !before.packs[n] {
					err = errors.Join(err, os.Remove(n))
				}
			}
		}
	}
	if err != nil {
		f.logf("taking back a fetch that filled the clones volume: %v", err)
	}
	return fmt.Errorf("%w: the fetch left less than the reserve free, and was taken back", errVolumeFull)
}

// initClone creates an empty bare repository at dir if none is there, atomically: a clone half
// made by a killed fetch is never mistaken for one.
func (f *Fetcher) initClone(ctx context.Context, dir string, sha256Objects bool) error {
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
	format := "--object-format=sha1"
	if sha256Objects {
		format = "--object-format=sha256"
	}
	if err := f.git(ctx, "", "", nil, "init", "--quiet", "--bare", "--template=", format, tmp); err != nil {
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
		out := strings.ReplaceAll(lw.String(), "\r", "\n")
		f.logf("git %s: %v: %s", args[0], err, lastLine(out))
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			return fmt.Errorf("git %s: %w", args[0], err)
		}
		if args[0] == "fetch" && commitAbsent.MatchString(out) {
			return fmt.Errorf("%w (git fetch failed: %v)", errNoSuchCommit, err)
		}
		// Callers see the exit status only; git's own messages go to the fetcher's log.
		return fmt.Errorf("git %s failed: %v", args[0], err)
	}
	return nil
}

// clearLeftovers removes what a killed fetch leaves in a clone: its locks, its temporary pack
// files, and a pack stranded without its index (index-pack moves the .pack into place before the
// .idx). Call it only while no fetch writes into the clone: holding the repository's lock, or at
// start.
func clearLeftovers(dir string) {
	for _, lock := range []string{"shallow.lock", "packed-refs.lock", "refs/code-intel/last.lock"} {
		os.Remove(filepath.Join(dir, filepath.FromSlash(lock)))
	}
	packs := filepath.Join(dir, "objects", "pack")
	if tmp, err := filepath.Glob(filepath.Join(packs, "tmp_*")); err == nil {
		for _, p := range tmp {
			os.Remove(p)
		}
	}
	if stranded, err := filepath.Glob(filepath.Join(packs, "pack-*.pack")); err == nil {
		for _, p := range stranded {
			base := strings.TrimSuffix(p, ".pack")
			if _, err := os.Stat(base + ".idx"); errors.Is(err, fs.ErrNotExist) {
				for _, ext := range []string{".pack", ".rev", ".keep"} {
					os.Remove(base + ext)
				}
			}
		}
	}
}

// clearAllLeftovers runs clearLeftovers on every clone, and removes clones half made by an init
// that was killed. For the start of the fetch service, before any fetch runs.
func clearAllLeftovers(root string) {
	if old, err := filepath.Glob(filepath.Join(root, ".init-*")); err == nil {
		for _, dir := range old {
			os.RemoveAll(dir)
		}
	}
	if clones, err := filepath.Glob(filepath.Join(root, "*.git")); err == nil {
		for _, dir := range clones {
			clearLeftovers(dir)
		}
	}
}

var (
	// errNoSuchCommit is the forge saying it has no such commit: the one fetch failure that is
	// the commit's.
	errNoSuchCommit = errors.New("the remote has no such commit")
	// errForgeUnavailable is any other failed fetch.
	errForgeUnavailable = errors.New("the forge did not serve the fetch")
	// What git prints when the remote does not have the commit asked for, or has objects of the
	// other format than the id's length says. Not "unadvertised object": that is a remote that
	// serves no commit by id at all, a configuration refused alike for every head.
	commitAbsent = regexp.MustCompile(`not our ref|couldn't find remote ref|no such remote ref|mismatched algorithms`)
)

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

// commitPresent is hasCommit that tells "not there" from "could not tell": git cat-file -e exits 1,
// and only 1, for an object the clone does not have. Any other failure is returned.
func commitPresent(ctx context.Context, dir, sha, home string) (bool, error) {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", dir, "cat-file", "-e", sha)
	cmd.Env = gitEnv(home)
	if err := cmd.Run(); err != nil {
		var exit *exec.ExitError
		if ctx.Err() == nil && errors.As(err, &exit) && exit.ExitCode() == 1 {
			return false, nil
		}
		return false, err
	}
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", dir, "cat-file", "-t", sha)
	cmd.Env = gitEnv(home)
	out, err := cmd.Output()
	if err != nil {
		return false, err
	}
	return strings.TrimSpace(string(out)) == "commit", nil
}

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
