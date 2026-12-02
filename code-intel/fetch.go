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
	"sort"
	"strconv"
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
	repos   Repos                            // the configured repositories, to tell their clones from others

	// readers counts the snapshots being streamed from each clone (by its path). A clone with a
	// reader is never removed: a new one is taken only under the repository's lock, which the
	// removal holds too.
	mu      sync.Mutex
	readers map[string]int
	// kills counts each repository's fetches killed for the reserve since its last success.
	kills map[string]int
	// reclaimMu runs one volume-wide reclaim at a time.
	reclaimMu sync.Mutex
}

// maxCollateralKills is how many fetches of a repository in a row, killed for the reserve, may
// each take another repository's idle clone with them.
const maxCollateralKills = 2

// DefaultMinFree is the space on the clones volume that fetches leave free.
const DefaultMinFree = 1 << 30

func NewFetcher(root, credentials, home string, timeout time.Duration, repos Repos) *Fetcher {
	f := &Fetcher{root: root, credentials: credentials, home: home, timeout: timeout, logf: log.Printf,
		locks: map[string]chan struct{}{}, minFree: DefaultMinFree, free: freeBytes, repos: repos,
		readers: map[string]int{}, kills: map[string]int{}}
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
	release, err := f.EnsureLeased(ctx, repo, sha)
	if err == nil {
		release()
	}
	return err
}

// EnsureLeased is Ensure that, when it succeeds, also holds a read lease on the clone, taken
// before the repository's lock is let go: until release is called, nothing removes the clone,
// so a snapshot streamed from it is not cut short by another request's fetch.
func (f *Fetcher) EnsureLeased(ctx context.Context, repo Repo, sha string) (release func(), err error) {
	if !fullSHA.MatchString(sha) {
		return nil, errors.New("not a full commit id")
	}
	if err := validRemote(repo.Remote); err != nil && !f.anyScheme {
		return nil, err
	}
	lock, ok := f.locks[repo.Name]
	if !ok {
		return nil, errors.New("repository not configured")
	}
	select {
	case lock <- struct{}{}:
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	defer func() { <-lock }()
	sha256Objects := len(sha) == 64
	dir := ClonePath(f.root, repo, sha256Objects)
	// Runs before the lock is let go.
	defer func() {
		if err == nil {
			f.mu.Lock()
			delete(f.kills, repo.Name)
			f.mu.Unlock()
			release = f.lease(dir)
			// Its last use, which the volume-wide reclaim goes by.
			now := time.Now()
			os.Chtimes(dir, now, now)
		}
	}()
	ctx, cancel := context.WithTimeout(ctx, f.timeout)
	defer cancel()
	return nil, f.ensureLocked(ctx, repo, sha, dir, sha256Objects)
}

// lease takes a read lease on the clone at dir; the caller holds its repository's lock.
func (f *Fetcher) lease(dir string) func() {
	f.mu.Lock()
	f.readers[dir]++
	f.mu.Unlock()
	var once sync.Once
	return func() {
		once.Do(func() {
			f.mu.Lock()
			defer f.mu.Unlock()
			if f.readers[dir]--; f.readers[dir] <= 0 {
				delete(f.readers, dir)
			}
		})
	}
}

// dropUnread removes the clone at dir unless a snapshot is being streamed from it, and reports
// whether it did. The caller holds the clone's repository's lock, so no new lease is taken
// between the check and the removal.
func (f *Fetcher) dropUnread(dir string) bool {
	f.mu.Lock()
	read := f.readers[dir] > 0
	f.mu.Unlock()
	if read {
		f.logf("keeping a clone a snapshot is being read from, inside the clones volume's reserve")
		return false
	}
	f.dropClone(dir)
	return true
}

// ensureLocked is Ensure's work, under the repository's lock.
func (f *Fetcher) ensureLocked(ctx context.Context, repo Repo, sha, dir string, sha256Objects bool) (err error) {
	if err := f.initClone(ctx, dir, sha256Objects); err != nil {
		if free, ferr := f.free(f.root); ferr == nil && free < f.minFree {
			// Room for the next request, if other clones can give it.
			f.reclaim(dir, false, true)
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
	// A fetch that finds the clones volume inside its reserve, or leaves it there, first takes
	// the room from other clones (reclaim): those of repositories no longer configured, then
	// other repositories' least recently used ones. If that is not enough, or the fetch was
	// killed for eating into the reserve, the room comes back the one way that needs no free
	// blocks: this repository's clone goes whole, the head is answered as a full volume,
	// uncharged, and the next request clones again. When the reclaim cannot tell (another is
	// running, or the free space cannot be read), the clone stays: before the fetch, the head
	// is answered as a full volume, uncharged; after it, with the fetch's own answer. So the volume never stays inside the
	// reserve for good, and no clone a snapshot is being read from is removed.
	free, ferr := f.free(f.root)
	if ferr != nil {
		return errVolumeFull // cannot tell: fetch nothing, remove nothing
	}
	// unsure: another reclaim is running, or the free space could not be read during this one.
	// The head is a full volume then, and this clone is kept.
	inReserve, unsure := false, false
	if free < f.minFree {
		r := f.reclaim(dir, false, true)
		inReserve, unsure = r == reclaimInside, r == reclaimUnsure
	}
	killed := false
	defer func() {
		switch {
		case killed:
			// What it freed by clearing its partial pack says nothing of what the next fetch
			// needs: retired clones go, another repository's least recently used one (for
			// the first maxCollateralKills kills in a row only, so a repository that never
			// fits the volume does not take every other clone with it), and this one.
			f.mu.Lock()
			f.kills[repo.Name]++
			streak := f.kills[repo.Name]
			f.mu.Unlock()
			f.reclaim(dir, true, streak <= maxCollateralKills)
			inReserve = true
		case !inReserve && !unsure:
			if free, ferr := f.free(f.root); ferr == nil && free < f.minFree {
				r := f.reclaim(dir, false, true)
				inReserve, unsure = r == reclaimInside, r == reclaimUnsure
			}
		}
		// After the fetch, an unsure reclaim keeps the clone and the fetch's own answer: the
		// next request finds the volume as it is then.
		if inReserve {
			msg := "this repository's clone was removed"
			if !f.dropUnread(dir) {
				msg = "a snapshot is being read from this repository's clone"
			}
			err = fmt.Errorf("%w: the clones volume is inside its reserve; %s", errVolumeFull, msg)
		}
	}()
	if inReserve || unsure {
		return errVolumeFull
	}
	// Watch the volume while the fetch runs: one that eats into the reserve is killed.
	fctx, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	watching := make(chan struct{})
	go func() {
		defer close(watching)
		for {
			select {
			case <-fctx.Done():
				return
			case <-time.After(time.Second):
			}
			if free, err := f.free(f.root); err == nil && free < f.minFree {
				stop(errVolumeFull)
				return
			}
		}
	}()
	err = f.git(fctx, dir, repo.Remote, auth, fetchArgs(repo.Remote, sha)...)
	// Read as git returns, before the watcher can fire during the checks below.
	killed = errors.Is(context.Cause(fctx), errVolumeFull)
	stop(nil)
	// The watcher is gone before anything else looks at the volume: no check of it outlives
	// the fetch.
	<-watching
	if err != nil {
		clearLeftovers(dir)
		// Killed or failed after index-pack had moved the pack into place (a ref lock): the
		// commit is there whole, since index-pack writes a pack only once it is complete.
		// Checked on its own clock: the fetch may have failed because ctx ran out.
		cctx, ccancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		present := hasCommit(cctx, dir, sha, f.home)
		ccancel()
		if present {
			return nil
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
	return nil
}

// dropClone removes a clone whole. It is renamed out of the way first, in one step, so a clone
// half removed is never taken for one; what a stop leaves of it goes when the service starts.
func (f *Fetcher) dropClone(dir string) {
	gone := filepath.Join(f.root, ".drop-"+strconv.FormatInt(time.Now().UnixNano(), 36))
	if err := os.Rename(dir, gone); err != nil {
		gone = dir
	}
	if err := os.RemoveAll(gone); err != nil {
		f.logf("removing a clone to keep the reserve: %v", err)
	}
}

// reclaim makes room on the clones volume while it is inside its reserve, from clones other than
// keep (the requester's): first those no configured repository uses (a repository dropped from
// repos.json, or one whose remote changed), then other repositories' clones, least recently used
// first, each only while no fetch of that repository runs and no snapshot is read from it. It
// stops as soon as the volume is out of the reserve, and removes nothing more once its free
// space cannot be read. The requester's own clone of the other object format goes like another
// repository's (its lock is the requester's, held already). With killed (a fetch was killed for
// eating into the reserve, so the free space now says nothing of what the next one needs),
// every clone of no configured repository goes, and, with others, the least recently used idle
// clone of one other repository: each such kill frees more, so a fetch that fits the volume
// gets room within a few retries (unless another reclaim is running then). It never waits:
// when another reclaim is running, it leaves the room to that one. It reports whether the
// volume is out of the reserve, still inside it, or unsure: another reclaim is running (it may
// yet make the room), or the free space could not be read.
func (f *Fetcher) reclaim(keep string, killed, others bool) reclaimResult {
	state := func() reclaimResult {
		free, err := f.free(f.root)
		switch {
		case err != nil:
			return reclaimUnsure
		case free >= f.minFree:
			return reclaimOut
		}
		return reclaimInside
	}
	if !f.reclaimMu.TryLock() {
		if s := state(); s == reclaimOut {
			return s
		}
		return reclaimUnsure
	}
	defer f.reclaimMu.Unlock()
	if s := state(); s == reclaimUnsure || s == reclaimOut && !killed {
		return s
	}
	// What an earlier removal could not finish.
	if left, err := filepath.Glob(filepath.Join(f.root, ".drop-*")); err == nil {
		for _, dir := range left {
			os.RemoveAll(dir)
		}
	}
	owner := map[string]string{} // clone path -> repository name
	for name, r := range f.repos {
		if r.Remote != "" {
			owner[ClonePath(f.root, r, false)] = name
			owner[ClonePath(f.root, r, true)] = name
		}
	}
	type clone struct {
		dir, repo string
		used      time.Time
	}
	var retired, rest []clone
	dirs, _ := filepath.Glob(filepath.Join(f.root, "*.git"))
	for _, dir := range dirs {
		info, err := os.Lstat(dir)
		if dir == keep || err != nil || !info.IsDir() {
			continue
		}
		c := clone{dir, owner[dir], info.ModTime()}
		if c.repo == "" {
			retired = append(retired, c)
		} else {
			rest = append(rest, c)
		}
	}
	for _, list := range [][]clone{retired, rest} {
		sort.Slice(list, func(i, j int) bool { return list[i].used.Before(list[j].used) })
	}
	for _, c := range retired {
		if s := state(); s == reclaimUnsure || s == reclaimOut && !killed {
			return s
		}
		f.dropClone(c.dir)
		f.logf("removed the clone %s of no configured repository, for the clones volume's reserve", filepath.Base(c.dir))
	}
	if !killed && len(rest) > 0 && f.otherFetchRuns(owner[keep]) {
		// Another repository's fetch may be what holds the volume in its reserve, for as long
		// as its pack is being written: its own watcher deals with that. Clones that are in use
		// are left alone until it is done.
		if s := state(); s == reclaimOut {
			return s
		}
		return reclaimUnsure
	}
	for _, c := range rest {
		if killed && !others {
			break
		}
		if s := state(); s == reclaimUnsure || s == reclaimOut && !killed {
			return s
		}
		var dropped bool
		if c.repo == owner[keep] {
			dropped = f.dropUnread(c.dir) // the requester's lock, held already
		} else {
			dropped = f.dropIdle(c.repo, c.dir)
		}
		if dropped {
			f.logf("removed the least recently used clone of %s, for the clones volume's reserve", c.repo)
			if killed {
				break // one per kill
			}
		}
	}
	return state()
}

type reclaimResult int

const (
	reclaimOut reclaimResult = iota
	reclaimInside
	reclaimUnsure
)

// otherFetchRuns reports a fetch running for a repository other than repo.
func (f *Fetcher) otherFetchRuns(repo string) bool {
	for name, lock := range f.locks {
		if name != repo && len(lock) > 0 {
			return true
		}
	}
	return false
}

// dropIdle removes another repository's clone if no fetch of that repository runs (its lock is
// free) and no snapshot is read from the clone; it never waits for either.
func (f *Fetcher) dropIdle(repo, dir string) bool {
	lock, ok := f.locks[repo]
	if !ok {
		return false
	}
	select {
	case lock <- struct{}{}:
	default:
		return false
	}
	defer func() { <-lock }()
	return f.dropUnread(dir)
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
	for _, pattern := range []string{".init-*", ".drop-*"} {
		if old, err := filepath.Glob(filepath.Join(root, pattern)); err == nil {
			for _, dir := range old {
				os.RemoveAll(dir)
			}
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
