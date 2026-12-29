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
	"slices"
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
	// fetching counts the git fetches running.
	fetching int
	// reclaimMu runs one volume-wide reclaim at a time.
	reclaimMu sync.Mutex

	// Tests: beforeTake runs as reclaim is about to take a clone in use, and afterClear after a
	// failed fetch's leftovers are cleared.
	beforeTake, afterClear, removing func()
}

// DefaultMinFree is the space on the clones volume that fetches leave free.
const DefaultMinFree = 1 << 30

func NewFetcher(root, credentials, home string, timeout time.Duration, repos Repos) *Fetcher {
	f := &Fetcher{root: root, credentials: credentials, home: home, timeout: timeout, logf: log.Printf,
		locks: map[string]chan struct{}{}, minFree: DefaultMinFree, free: freeBytes, repos: repos,
		readers: map[string]int{}}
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
// between the check and the removal. With forRoom (a clone taken to make room) it also keeps the
// clone unless the volume is still inside its reserve and no fetch runs, and reports unsure when
// a fetch runs or the free space cannot be read. These checks and the rename that takes the clone
// away are made together under f.mu, which a fetch takes to count itself as running and to stop
// counting once its leftovers are cleared, so no fetch begins or ends between them.
func (f *Fetcher) dropUnread(dir string, forRoom bool) (dropped, unsure bool) {
	gone, dropped, unsure := f.detachUnread(dir, forRoom, false)
	if dropped {
		f.removeDetached(gone)
	}
	return dropped, unsure
}

// detachUnread is dropUnread up to the removal: it returns where the clone was renamed to (or dir
// itself, to be removed in place), for the caller to remove once it has released its locks.
//
// otherRepo is a clone of a repository other than the requester's: it is taken only if it carries
// the service's marker, checked under f.mu with the rest. An unmarked clone (made before the
// marker, or a directory someone else put at that path) goes only by its own repository's
// requests.
func (f *Fetcher) detachUnread(dir string, forRoom, otherRepo bool) (gone string, dropped, unsure bool) {
	f.mu.Lock()
	read := f.readers[dir] > 0
	if otherRepo && !marked(dir) {
		f.mu.Unlock()
		return "", false, false
	}
	out := false
	if forRoom && !read {
		unsure = f.fetching > 0
		if !unsure {
			free, err := f.free(f.root)
			unsure, out = err != nil, err == nil && free >= f.minFree
		}
	}
	if !read && !unsure && !out {
		gone = f.detach(dir)
	}
	f.mu.Unlock()
	switch {
	case read:
		f.logf("keeping a clone a snapshot is being read from, inside the clones volume's reserve")
		return "", false, false
	case unsure, out:
		return "", false, unsure
	case gone == "" && forRoom:
		return "", false, false // removed in place, it could outlast the checks
	case gone == "":
		gone = dir
	}
	return gone, true, false
}

// ensureLocked is Ensure's work, under the repository's lock.
func (f *Fetcher) ensureLocked(ctx context.Context, repo Repo, sha, dir string, sha256Objects bool) (err error) {
	if err := f.initClone(ctx, dir, sha256Objects); err != nil {
		if free, ferr := f.free(f.root); ferr == nil && free < f.minFree {
			// Room for the next request, if other clones can give it. A request that is already
			// gone takes nothing more: reclaim stops for it, and the volume stays as it is.
			took := false
			if f.reclaim(ctx, dir, &took) == reclaimCanceled {
				// The request is gone: it ends as its context did, not as a full volume.
				return fmt.Errorf("%w: %w", ctx.Err(), err)
			}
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
	// the room from other clones (reclaim). If that is not enough, or the fetch was killed for
	// eating into the reserve (then clones of no configured repository go too), the room comes
	// back the one way that needs no free blocks: this repository's clone goes whole, the head
	// is answered as a full volume, uncharged, and the next request clones again. When the
	// reclaim cannot tell (another reclaim or fetch is running, or the free space cannot be
	// read), the clone stays: a fetch that worked keeps its answer, anything else is a full
	// volume, uncharged. So the volume never stays inside the reserve for good, and no clone a
	// snapshot is being read from is removed.
	free, ferr := f.free(f.root)
	if ferr != nil {
		return errVolumeFull // cannot tell: fetch nothing, remove nothing
	}
	// unsure: another reclaim is running, or the free space could not be read during this one.
	// The head is a full volume then, and this clone is kept.
	inReserve, unsure := false, false
	took := false // a clone in use was taken for this request
	if free < f.minFree {
		r := f.reclaim(ctx, dir, &took)
		if r == reclaimCanceled {
			// The request is gone: its clone stays, and it ends as its context did.
			return fmt.Errorf("making room on the clones volume: %w", ctx.Err())
		}
		inReserve, unsure = r == reclaimInside, r == reclaimUnsure
	}
	killed := false
	defer func() {
		switch {
		case killed:
			// What it freed by clearing its partial pack says nothing of what the next fetch
			// needs: clones of no configured repository go, and so does this one. Clones in
			// use stay: a repository that does not fit beside them needs a larger volume.
			f.dropRetired(dir)
			inReserve = true
		case !inReserve && !unsure:
			if free, ferr := f.free(f.root); ferr != nil {
				unsure = true // cannot tell, as before the fetch
			} else if free < f.minFree {
				r := f.reclaim(ctx, dir, &took)
				inReserve, unsure = r == reclaimInside, r == reclaimUnsure
				if r == reclaimCanceled && err != nil {
					// The request is gone: its clone stays, and it ends as its context did.
					err = fmt.Errorf("%w: %w", ctx.Err(), err)
				}
			}
		}
		if unsure && !inReserve && err != nil && !errors.Is(err, errVolumeFull) {
			// A fetch that failed with the volume in its reserve: the volume's, not the commit's.
			err = fmt.Errorf("%w: the clones volume is inside its reserve: %v", errVolumeFull, err)
		}
		if inReserve {
			msg := "this repository's clone was removed"
			if dropped, _ := f.dropUnread(dir, false); !dropped {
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
	f.mu.Lock()
	f.fetching++
	f.mu.Unlock()
	err = f.git(fctx, dir, repo.Remote, auth, fetchArgs(repo.Remote, sha)...)
	// Read as git returns, before the watcher can fire during the checks below.
	killed = errors.Is(context.Cause(fctx), errVolumeFull)
	stop(nil)
	// The watcher is gone before anything else looks at the volume: no check of it outlives
	// the fetch.
	<-watching
	if err != nil {
		clearLeftovers(dir)
		if f.afterClear != nil {
			f.afterClear()
		}
	}
	// Counted as running until a failed fetch's partial pack is cleared: until then it may be what
	// holds the volume in the reserve.
	f.mu.Lock()
	f.fetching--
	f.mu.Unlock()
	if err != nil {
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
	gone := f.detach(dir)
	if gone == "" {
		gone = dir
	}
	f.removeDetached(gone)
}

// detach renames the clone at dir into the work directory, and returns its new path, or "" when
// it could not.
func (f *Fetcher) detach(dir string) string {
	work := ownWorkDir(f.root)
	if work == "" {
		return ""
	}
	gone := filepath.Join(work, dropPrefix+strconv.FormatInt(time.Now().UnixNano(), 36))
	if err := os.Rename(dir, gone); err != nil {
		return ""
	}
	return gone
}

func (f *Fetcher) removeDetached(gone string) {
	if f.removing != nil {
		f.removing()
	}
	if err := os.RemoveAll(gone); err != nil {
		f.logf("removing a clone to keep the reserve: %v", err)
	}
}

// The service's own work on the clones volume: clones being made (initPrefix) and being removed
// (dropPrefix) live in one directory it owns, workDir. Nothing outside it is swept (a name is
// no proof of ownership), but for the previous version's exactly named leftovers at the
// volume's top, removed at start (previousLeftover). Each clone the service makes carries cloneMarker, and a clone
// of no configured repository is removed only if it does: a directory someone else put on the
// volume, or a clone made before the marker, never is.
const (
	workDirName = ".code-intel"
	initPrefix  = "init-"
	dropPrefix  = "drop-"
	cloneMarker = "code-intel-clone"
)

func workDir(root string) string { return filepath.Join(root, workDirName) }

// workMarker marks the work directory as the service's, as cloneMarker marks a clone.
const workMarker = "code-intel-work"

var workDirMu sync.Mutex

// writeWorkMarker writes the work directory's marker; tests replace it.
var writeWorkMarker = defaultWriteWorkMarker

func defaultWriteWorkMarker(path string) error { return os.WriteFile(path, nil, 0o640) }

// ownWorkDir returns the work directory, made with its marker if nothing of that name is there,
// or "" when what is there is not the service's (no marker, not a plain directory) or cannot be
// made: then nothing is made, renamed or swept through it.
func ownWorkDir(root string) string {
	workDirMu.Lock()
	defer workDirMu.Unlock()
	work := workDir(root)
	if _, err := os.Lstat(work); errors.Is(err, fs.ErrNotExist) {
		// Made beside it with its marker and renamed into place, so a half-made one (a full
		// volume, a kill) never stands at its name and locks the service out.
		tmp, err := os.MkdirTemp(root, workDirName+"-new-")
		if err != nil {
			return ""
		}
		if err := writeWorkMarker(filepath.Join(tmp, workMarker)); err != nil {
			os.RemoveAll(tmp)
			return ""
		}
		if err := os.Chmod(tmp, 0o750); err != nil || os.Rename(tmp, work) != nil {
			os.RemoveAll(tmp)
			return ""
		}
		return work
	} else if err != nil {
		return ""
	}
	if info, err := os.Lstat(work); err != nil || !info.IsDir() {
		return ""
	}
	if info, err := os.Lstat(filepath.Join(work, workMarker)); err != nil || !info.Mode().IsRegular() {
		return ""
	}
	return work
}

// marked reports whether the clone at dir carries the service's marker.
func marked(dir string) bool {
	info, err := os.Lstat(filepath.Join(dir, cloneMarker))
	return err == nil && info.Mode().IsRegular()
}

// cloneDirs lists the entries of root named as ClonePath names clones. Listed, not globbed: the
// root's own name is never read as a pattern.
func cloneDirs(root string) []string {
	entries, err := os.ReadDir(root)
	if err != nil {
		return nil
	}
	var dirs []string
	for _, e := range entries {
		if cloneName.MatchString(e.Name()) {
			dirs = append(dirs, filepath.Join(root, e.Name()))
		}
	}
	return dirs
}

// sweep removes the entries of the work directory whose names start with prefix ("" for all).
func sweep(root, prefix string) {
	work := ownWorkDir(root)
	if work == "" {
		return
	}
	entries, err := os.ReadDir(work)
	if err != nil {
		return
	}
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), prefix) && e.Name() != workMarker {
			os.RemoveAll(filepath.Join(work, e.Name()))
		}
	}
}

// reclaim makes room on the clones volume while it is inside its reserve, from clones other than
// keep (the requester's). First those no configured repository uses (a repository dropped from
// repos.json, or one whose remote changed), oldest first, until the volume is out of the
// reserve. Then, if it is still inside, at most one clone in use: the least recently used idle
// clone of another repository, or the requester's own clone of the other object format. None
// is taken while another fetch is writing its pack, which may be all that holds the volume in
// the reserve, nor one whose repository's fetch runs or that a snapshot is read from. It never
// waits, and removes nothing once the free space cannot be read. It reports whether the volume
// is out of the reserve, still inside it, or unsure: another reclaim or fetch is running (and
// may yet change it, so a volume inside the reserve while another fetch runs is unsure), or the
// free space could not be read.
//
// took is the request's own: once a clone in use is taken for it, a later reclaim of the same
// request takes none. ctx is the request's: once it is done (the caller hung up, the deadline
// passed) no further clone is taken; a volume still inside its reserve then is reclaimCanceled.
func (f *Fetcher) reclaim(ctx context.Context, keep string, took *bool) reclaimResult {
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
	if s := state(); s != reclaimInside {
		return s
	}
	// What an earlier removal could not finish.
	sweep(f.root, dropPrefix)
	stopped := false // a clone was left for the request being gone
	owner := f.cloneOwners()
	retired, inUse := f.otherClones(keep, owner)
	for _, c := range retired {
		if ctx.Err() != nil {
			stopped = true
			break // the request is gone: it takes no more
		}
		if s := state(); s != reclaimInside {
			return s
		}
		f.dropClone(c.dir)
		f.logf("removed the clone %s of no configured repository, for the clones volume's reserve", filepath.Base(c.dir))
	}
	// Least recently used first, by each candidate's use as listed, once per pass. Each
	// candidate's use is read once more under its repository's lock before it is taken (the
	// requester's own clone of the other object format included, whose lock the request holds
	// already): a request holds that lock to mark a clone used. None is taken over one known to
	// be older: a candidate is measured against the next one's use as listed and against the
	// earliest use read again of those that went back. One used more recently than that goes
	// back to the end of the list once, with the use read again. A candidate whose repository is
	// busy (its fetch runs, or a snapshot is read from it) is passed over and bars nothing: the
	// pass goes on to the next candidate, which may be used more recently than it. When only
	// those that went back are left, reclaimDeferred walks them once, in the order of the use read
	// again, and takes the oldest it could. Each candidate is visited at most twice.
	remaining := inUse
	deferred := map[string]bool{}                  // those that went back, to the end of the list
	var oldest time.Time                           // the earliest use read again, of those that went back
	for len(remaining) > 0 && !stopped && !*took { // one per request: then none would be taken
		if ctx.Err() != nil {
			stopped = true
			break
		}
		if deferred[remaining[0].dir] { // only those that went back are left
			sort.SliceStable(remaining, func(i, j int) bool { return remaining[i].used.Before(remaining[j].used) })
			s := f.reclaimDeferred(ctx, remaining, owner[keep], state, took)
			if s == reclaimUnsure || s == reclaimOut {
				return s
			}
			stopped = s == reclaimCanceled
			break
		}
		if state() != reclaimInside {
			break // the last answer below sees a fetch that runs meanwhile too
		}
		c := remaining[0]
		remaining = remaining[1:]
		if f.beforeTake != nil {
			f.beforeTake()
		}
		// The next candidate's use as listed, or the earliest read again, whichever is older.
		var bar time.Time
		if len(remaining) > 0 {
			bar = remaining[0].used
		}
		if !oldest.IsZero() && (bar.IsZero() || oldest.Before(bar)) {
			bar = oldest
		}
		dropped, unsure, passed, used := f.dropIdle(c.repo, c.dir, bar, c.repo == owner[keep])
		switch {
		case passed && used.IsZero(): // its repository is busy: not tried again in this pass
		case passed: // used since the listing: it goes back once
			deferred[c.dir] = true
			c.used = used
			if oldest.IsZero() || used.Before(oldest) {
				oldest = used
			}
			remaining = append(remaining, c)
		}
		if unsure {
			return reclaimUnsure
		}
		if dropped {
			f.logf("removed the least recently used clone of %s, for the clones volume's reserve", c.repo)
			*took = true // one per request
		}
	}
	// The count is read on both sides of the reading: a fetch that ends during it may have
	// cleared the pack the reading holds.
	before := f.fetchesRunning()
	s := state()
	if s == reclaimInside && stopped {
		return reclaimCanceled // stopped for the request, not for want of clones
	}
	if s != reclaimInside || before+f.fetchesRunning() == 0 {
		return s
	}
	return reclaimUnsure
}

// reclaimDeferred takes the least recently used of the clones that went back, given in the order
// of the use read again. It reads each one's use once more under its repository's lock, and keeps
// every clone it could take, with that lock, until it has taken one: an older one that cannot be
// removed after all leaves the next. It reads no further once the next listed use cannot beat the
// oldest it keeps, and only tries the locks, so it waits for nothing while it holds them. The
// requester's own lock is held already, and a repository's two clones share one.
func (f *Fetcher) reclaimDeferred(ctx context.Context, remaining []cloneDir, requester string, state func() reclaimResult, took *bool) reclaimResult {
	var eligible []cloneDir   // the least recently used last
	held := map[string]bool{} // the repositories whose lock is taken here
	release := func() {
		for repo := range held {
			<-f.locks[repo]
		}
		clear(held)
	}
	defer release()

	for len(eligible) > 0 || len(remaining) > 0 {
		if ctx.Err() != nil {
			return reclaimCanceled
		}
		if s := state(); s != reclaimInside {
			return s
		}
		if last := len(eligible) - 1; last >= 0 && (len(remaining) == 0 || !remaining[0].used.Before(eligible[last].used)) {
			best := eligible[last]
			eligible = eligible[:last]
			gone, dropped, unsure := f.detachUnread(best.dir, true, best.repo != requester)
			if unsure {
				return reclaimUnsure
			}
			if dropped {
				release() // the clone is renamed away: no repository need wait for the removal
				f.removeDetached(gone)
				f.logf("removed the least recently used clone of %s, for the clones volume's reserve", best.repo)
				*took = true
				return reclaimInside
			}
			continue
		}

		c := remaining[0]
		remaining = remaining[1:]
		if f.beforeTake != nil {
			f.beforeTake()
		}
		locked := c.repo == requester || held[c.repo]
		if !locked {
			select {
			case f.locks[c.repo] <- struct{}{}:
			default:
				continue
			}
		}
		if info, err := lstat(c.dir); err == nil && info.IsDir() && f.takeable(c, requester) {
			if !locked {
				held[c.repo] = true
			}
			c.used = info.ModTime()
			at := sort.Search(len(eligible), func(i int) bool { return !eligible[i].used.After(c.used) })
			eligible = slices.Insert(eligible, at, c)
		} else if !locked {
			<-f.locks[c.repo]
		}
	}
	return reclaimInside
}

// takeable reports whether no snapshot is read from the clone, and whether it carries the
// service's marker if it is not the requester's own. The caller holds its repository's lock.
func (f *Fetcher) takeable(c cloneDir, requester string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.readers[c.dir] == 0 && (c.repo == requester || marked(c.dir))
}

// dropRetired removes every clone of no configured repository: after a fetch killed for the
// reserve, whose partial pack, now cleared, says nothing of what the next fetch needs. It does
// nothing while another reclaim runs or once the free space cannot be read.
func (f *Fetcher) dropRetired(keep string) {
	if !f.reclaimMu.TryLock() {
		return
	}
	defer f.reclaimMu.Unlock()
	retired, _ := f.otherClones(keep, f.cloneOwners())
	for _, c := range retired {
		if _, err := f.free(f.root); err != nil {
			return
		}
		f.dropClone(c.dir)
		f.logf("removed the clone %s of no configured repository, for the clones volume's reserve", filepath.Base(c.dir))
	}
}

type cloneDir struct {
	dir, repo string
	used      time.Time
}

// cloneOwners maps each configured repository's clone paths, of both object formats, to its name.
func (f *Fetcher) cloneOwners() map[string]string {
	owner := map[string]string{}
	for name, r := range f.repos {
		if r.Remote != "" {
			owner[ClonePath(f.root, r, false)] = name
			owner[ClonePath(f.root, r, true)] = name
		}
	}
	return owner
}

// cloneName is the name ClonePath gives a clone. Apart from clones, the work directory's entries
// and, at start, the previous version's exactly named leftovers (previousLeftover), nothing on
// the volume is ever removed.
var cloneName = regexp.MustCompile(`^[0-9a-f]{32}(-sha256)?\.git$`)

// lstat reads a clone's use, its modification time; tests count the reads.
var lstat = os.Lstat

// otherClones lists the clones other than keep, those of no configured repository apart from the
// rest, each least recently used first.
func (f *Fetcher) otherClones(keep string, owner map[string]string) (retired, inUse []cloneDir) {
	for _, dir := range cloneDirs(f.root) {
		info, err := lstat(dir)
		if dir == keep || err != nil || !info.IsDir() {
			continue
		}
		c := cloneDir{dir, owner[dir], info.ModTime()}
		if c.repo == "" {
			if marked(dir) {
				retired = append(retired, c)
			}
		} else {
			inUse = append(inUse, c)
		}
	}
	for _, list := range [][]cloneDir{retired, inUse} {
		sort.Slice(list, func(i, j int) bool { return list[i].used.Before(list[j].used) })
	}
	return retired, inUse
}

type reclaimResult int

const (
	reclaimOut reclaimResult = iota
	reclaimInside
	reclaimUnsure
	// reclaimCanceled: the request was gone while the volume was still inside its reserve, so
	// the reclaim stopped taking for it. Not a reading of the volume: the requester's clone stays.
	reclaimCanceled
)

// fetchesRunning is the number of git fetches writing into a clone now.
func (f *Fetcher) fetchesRunning() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.fetching
}

// dropIdle removes a clone of the requester's repository's other object format, or another
// repository's clone, if no fetch of that repository runs (its lock is free) and no snapshot is
// read from the clone; it never waits for either. With held, the clone is the requester's own
// and its repository's lock is held already.
//
// Its use is read again under the lock, which a request holds to mark a clone used: one used
// more recently than bar is passed over, with the use read again returned; reclaim tries it once
// more after the rest, where it is taken if none of them could be. A clone whose repository is
// busy is passed over with no use read (zero).
func (f *Fetcher) dropIdle(repo, dir string, bar time.Time, held bool) (dropped, unsure, passed bool, used time.Time) {
	release := func() {}
	if !held {
		lock, ok := f.locks[repo]
		if !ok {
			return false, false, false, time.Time{}
		}
		select {
		case lock <- struct{}{}:
		default:
			return false, false, true, time.Time{}
		}
		release = func() { <-lock }
	}
	info, err := lstat(dir)
	if err != nil {
		release()
		return false, false, false, time.Time{}
	}
	if !bar.IsZero() && info.ModTime().After(bar) {
		release()
		return false, false, true, info.ModTime()
	}
	gone, dropped, unsure := f.detachUnread(dir, true, !held)
	release() // the clone is renamed away: its repository need not wait for the removal
	if dropped {
		f.removeDetached(gone)
	}
	return dropped, unsure, false, time.Time{}
}

// initClone creates an empty bare repository at dir if none is there, atomically: a clone half
// made by a killed fetch is never mistaken for one.
func (f *Fetcher) initClone(ctx context.Context, dir string, sha256Objects bool) error {
	if _, err := os.Stat(filepath.Join(dir, "objects")); err == nil {
		return nil
	}
	work := ownWorkDir(f.root)
	if work == "" {
		return fmt.Errorf("the clones volume's %s cannot be used (it could not be made or read, or this service did not make it): no clone is made through it", workDirName)
	}
	tmp, err := os.MkdirTemp(work, initPrefix)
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
	if err := os.WriteFile(filepath.Join(tmp, cloneMarker), []byte("made by the code-intel fetch service\n"), 0o640); err != nil {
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

// The names the previous version (before the work directory) gave its leftovers at the volume's
// top: .drop-<UnixNano in base 36> for a clone being removed (strconv.FormatInt, so no leading
// zero), and .init-<a uint32 in decimal> for one being made (os.MkdirTemp's suffix,
// strconv.FormatUint, so no leading zero). No clone name is part of either.
var (
	previousDrop = regexp.MustCompile(`^\.drop-([1-9a-z][0-9a-z]*)$`)
	previousInit = regexp.MustCompile(`^\.init-(0|[1-9][0-9]{0,9})$`)
	// previousSince is before the previous version could have run: a stamp older is not its.
	previousSince = time.Date(2024, 1, 1, 0, 0, 0, 0, time.UTC)
)

// previousLeftover reports whether the entry name at the volume's top is one the previous version
// left: named exactly as it named them (a .drop- stamp no later than now), a real directory, not
// a symbolic link, owned by this process's user.
func previousLeftover(root, name string) bool {
	switch m := previousDrop.FindStringSubmatch(name); {
	case m != nil:
		n, err := strconv.ParseInt(m[1], 36, 64)
		if err != nil || n < previousSince.UnixNano() || n > time.Now().UnixNano() {
			return false
		}
	default:
		m = previousInit.FindStringSubmatch(name)
		if m == nil {
			return false
		}
		if _, err := strconv.ParseUint(m[1], 10, 32); err != nil {
			return false
		}
	}
	info, err := os.Lstat(filepath.Join(root, name))
	if err != nil || !info.IsDir() {
		return false
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	return ok && int(st.Uid) == os.Geteuid()
}

// clearAllLeftovers empties the work directory (clones half made by an init that was killed, or
// half removed) and runs clearLeftovers on every clone that is the service's: one it marked, or
// a configured repository's, which it fetches into. For the start of the fetch service, before
// any fetch runs. What it leaves alone that looks like its own is logged, for an operator to
// remove by hand if it is no longer wanted: it may be what keeps the volume in its reserve.
func (f *Fetcher) clearAllLeftovers() {
	root := f.root
	if _, err := os.Lstat(workDir(root)); err == nil && ownWorkDir(root) == "" {
		f.logf("%s on the clones volume cannot be used (no readable marker of this service, or not a plain directory): left alone, and no clone can be made through it until it is fixed or removed", workDirName)
	}
	sweep(root, "")
	owner := f.cloneOwners()
	for _, dir := range cloneDirs(root) {
		if marked(dir) || owner[dir] != "" {
			clearLeftovers(dir)
		} else {
			f.logf("left alone on the clones volume, not marked as this service's: %s", filepath.Base(dir))
		}
	}
	if entries, err := os.ReadDir(root); err == nil {
		for _, e := range entries {
			switch name := e.Name(); {
			case strings.HasPrefix(name, workDirName+"-new-"):
				f.logf("left alone on the clones volume: %s, likely a work directory this service began but did not finish (at most an empty marker file; safe to remove if so)", name)
			case previousLeftover(root, name):
				// Once, at start: the previous version's leftovers (a pod stopped mid-removal or
				// mid-init), which it swept at its own start and which may fill the volume.
				if err := os.RemoveAll(filepath.Join(root, name)); err != nil {
					f.logf("removing the previous version's leftover %s: %v", name, err)
				} else {
					f.logf("removed the previous version's leftover %s", name)
				}
			case strings.HasPrefix(name, ".drop-") || strings.HasPrefix(name, ".init-"):
				f.logf("left alone on the clones volume (not named as the previous version named its leftovers, or not its own): %s", name)
			}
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
