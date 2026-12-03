package main

// Eviction of old heads from the index volume. The worker runs it between requests, so the head
// it is indexing is never a candidate. It fails closed: a head it cannot judge is kept, and each
// candidate is checked again just before it is removed.
//
// A head is kept when
//   - it is queued, running or failed, or a queue entry names it (under any toolset);
//   - it is the tip of a ref in its repository's checkout (the default branch, and pull request
//     heads the checkout has fetched), or those refs cannot be read or there are none. A
//     repository fetched from its remote has no checkout here: its tip is the default-branch
//     head of its latest warm request to be indexed;
//   - it was used within Recent: the API marks a head when it serves a query from it or answers
//     an index request for it, so a head a query holds was marked moments before;
//   - its status cannot be read, or its repository is no longer configured.
//
// Any other head unused for MaxAge is evicted; then, while the volume holds more than MaxBytes,
// the least recently used. A head is renamed out of the index tree in one step before it is
// removed, so no reader ever sees half of one: a load that races the eviction fails and answers
// not_indexed, never a wrong result. The api reads a head's status before its memory, so a removed
// head answers not_indexed even while it is still loaded.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type EvictPolicy struct {
	MaxAge   time.Duration // a head unused this long is evicted; 0 turns age eviction off
	MaxBytes int64         // the index tree's budget; 0 turns size eviction off
	Recent   time.Duration // a head used within this is never evicted
}

func (p EvictPolicy) enabled() bool { return p.MaxAge > 0 || p.MaxBytes > 0 }

// evictEvery is how often the idle worker runs an eviction pass.
const evictEvery = time.Hour

// usedMarker is the file the API touches when it uses a head; its time is the head's last use.
const usedMarker = "used"

// markerMode lets the group write a use mark, so the api can refresh a mark the worker made even
// when the two run as different users that share the volume's group.
const markerMode = 0o660

// MarkUsed records that a head was used at t. A ready head already has its mark, made with its
// status, so this only changes a time and needs no new file. It never creates a head directory.
// Setting an explicit time needs the file's owner; when the api does not own the mark, it sets the
// mark to the current time, which needs only write permission.
func (s *Store) MarkUsed(repo, sha string, t time.Time) error {
	dir := s.HeadDir(repo, sha)
	if _, err := os.Stat(dir); err != nil {
		return err
	}
	path := filepath.Join(dir, usedMarker)
	if err := setUse(path, t); !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY, markerMode)
	if err != nil {
		return err
	}
	f.Chmod(markerMode) // the umask may have taken the group's write bit
	if err := f.Close(); err != nil {
		return err
	}
	return setUse(path, t) // the worker may have made the mark meanwhile
}

// setUse dates a mark at t, or at the current time when this user may write the mark but does not
// own it.
func setUse(path string, t time.Time) error {
	err := os.Chtimes(path, t, t)
	if errors.Is(err, fs.ErrPermission) {
		return touchNow(path)
	}
	return err
}

// touchNow sets a file's times to the current time (utimensat with UTIME_NOW), which a user who
// may write the file can do without owning it.
func touchNow(path string) error {
	// Constants, so Nsec takes them at whatever width the platform gives it (int32 on 32-bit ones).
	var now syscall.Timespec
	switch runtime.GOOS {
	case "linux":
		now.Nsec = 1<<30 - 1
	case "darwin", "freebsd":
		now.Nsec = -1
	default:
		// Elsewhere the value differs (on OpenBSD -1 leaves the time as it is): refuse, not pretend.
		return &fs.PathError{Op: "touch", Path: path, Err: errors.ErrUnsupported}
	}
	ts := []syscall.Timespec{now, now}
	if err := syscall.UtimesNano(path, ts); err != nil {
		return &fs.PathError{Op: "touch", Path: path, Err: err}
	}
	return nil
}

// tipsDir holds, per repository fetched from its remote, the default-branch head of its latest
// warm request to be indexed: what a checkout's refs would say for a repository with one.
func (s *Store) tipsDir() string { return filepath.Join(s.root, "tips") }

// RecordTip records sha, indexed, as the default-branch head of repo, as a warm request admitted
// with sequence number seq named it. Only the worker writes tips, one at a time, and a tip only
// replaces one of a lower sequence: a warm head that finishes after a newer one was recorded
// does not take the tip back, whatever order the runs end in.
func (s *Store) RecordTip(repo, sha string, seq int64) error {
	if !fullSHA.MatchString(sha) || seq <= 0 {
		return errors.New("not a full commit id and sequence")
	}
	s.tipMu.Lock()
	defer s.tipMu.Unlock()
	path := filepath.Join(s.tipsDir(), repoID(repo))
	if _, old, err := readTip(path); err == nil && old >= seq {
		return nil
	}
	return writeAtomic(path, []byte(sha+" "+strconv.FormatInt(seq, 10)+"\n"))
}

// readTip reads a tip file: the head and the sequence of the warm request that named it.
func readTip(path string) (string, int64, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", 0, err
	}
	sha, n, _ := strings.Cut(strings.TrimSpace(string(b)), " ")
	seq, err := strconv.ParseInt(n, 10, 64)
	if !fullSHA.MatchString(sha) || err != nil {
		return "", 0, fmt.Errorf("recorded tip %q is not a commit id and sequence", b)
	}
	return sha, seq, nil
}

// TipSeq is the sequence number of repo's recorded tip, 0 for none or one that cannot be read.
func (s *Store) TipSeq(repo string) int64 {
	_, seq, err := readTip(filepath.Join(s.tipsDir(), repoID(repo)))
	if err != nil {
		return 0
	}
	return seq
}

// tipIntentsDir holds the warm requests that named a head that already had a state (indexed,
// queued or running): the API adds one there, the worker records it as the tip once the head is
// indexed (ApplyTipIntents). So the API never rewrites a queue entry to carry a tip, which the
// worker in the other container may be rewriting or removing at the same moment. (A review's
// promotion of a warm entry is the one rewrite left, and keeps the entry's tip.)
func (s *Store) tipIntentsDir() string { return filepath.Join(s.root, "tip-intents") }

// notes lists the notes whose names start with prefix, in name order. Listed, not globbed: the
// store root's own name is never read as a pattern.
func (s *Store) notes(prefix string) []string {
	entries, err := os.ReadDir(s.tipIntentsDir())
	if err != nil {
		return nil
	}
	var paths []string
	for _, e := range entries {
		if name := e.Name(); strings.HasPrefix(name, prefix) && strings.HasSuffix(name, ".json") {
			paths = append(paths, filepath.Join(s.tipIntentsDir(), name))
		}
	}
	return paths
}

// tipIntentMaxAge is how long an intent waits for its head to be indexed: one for a head that
// failed, or whose queue entry was lost, goes after it.
const tipIntentMaxAge = 24 * time.Hour

// tipIntentUnreadableAge is how long after it was written a note waits while its head's status
// cannot be read.
const tipIntentUnreadableAge = 7 * tipIntentMaxAge

type tipIntent struct {
	Repo string `json:"repo"`
	SHA  string `json:"sha"`
	Tip  int64  `json:"tip"`
}

// NoteTip is the API's side: a warm request with sequence number seq named sha, which already
// has a state. It adds a record of its own, never rewriting one, then removes its head's records
// of lower sequence, which the new one replaces. Records for other heads stay: the newer head
// may never be indexed, and an older one already indexed must still become the tip until a
// newer one is recorded. The worker removes those (ApplyTipIntents). Pending notes are bounded as
// the queue is (limit; 0 for none): at the bound a note for a head with none is refused
// (errQueueFull), as a full queue refuses an entry; a head whose note holds a place gets its newer
// one in that place. Nothing is pruned: no note is removed to make room.
func (s *Store) NoteTip(repo, sha string, seq int64, limit int) error {
	if !fullSHA.MatchString(sha) || seq <= 0 {
		return errors.New("not a full commit id and sequence")
	}
	dir := s.tipIntentsDir()
	prefix := repoID(repo) + "-"
	// Zero-padded, so the names of one repository sort by sequence.
	name := fmt.Sprintf("%s%020d-%s.json", prefix, seq, sha)
	// Fewer notes than the bound on disk is room, read no further.
	if limit > 0 && len(s.notes("")) >= limit {
		// Past the bound only in the place of a note of this head that holds one itself.
		replaces := false
		tips := map[string]int64{}
		for _, p := range s.notes(prefix) {
			if strings.HasSuffix(filepath.Base(p), "-"+sha+".json") && s.noteCounts(p, tips) {
				replaces = true
				break
			}
		}
		if !replaces && s.liveNotes(limit) >= limit {
			return errQueueFull
		}
	}
	b, _ := json.Marshal(tipIntent{Repo: repo, SHA: sha, Tip: seq})
	if err := writeAtomic(filepath.Join(dir, name), b); err != nil {
		return err
	}
	for _, p := range s.notes(prefix) {
		if base := filepath.Base(p); strings.HasSuffix(base, "-"+sha+".json") && base < name {
			os.Remove(p)
		}
	}
	return nil
}

// liveNotes counts the pending notes that can still become a tip: above their repository's
// recorded tip, for a head indexed, queued or running. The rest (a head that failed or has no
// state, a note a newer tip has passed) only wait for the worker to drop them, and hold no place
// under the bound. It reads them only when there are limit notes at all, and stops at limit.
func (s *Store) liveNotes(limit int) int {
	all := s.notes("")
	if len(all) < limit {
		return len(all)
	}
	n := 0
	tips := map[string]int64{} // each repository's recorded tip, read once
	for _, p := range all {
		if n >= limit {
			break
		}
		if s.noteCounts(p, tips) {
			n++
		}
	}
	return n
}

// noteCounts says whether the note at p holds a place under the bound (see liveNotes). tips
// caches each repository's recorded tip across calls.
func (s *Store) noteCounts(p string, tips map[string]int64) bool {
	b, err := os.ReadFile(p)
	var in tipIntent
	if err != nil || json.Unmarshal(b, &in) != nil {
		return false
	}
	tip, ok := tips[in.Repo]
	if !ok {
		tip = s.TipSeq(in.Repo)
		tips[in.Repo] = tip
	}
	if in.Tip <= tip {
		return false
	}
	st, err := s.Status(in.Repo, in.SHA)
	return err == nil && (st.State == StateReady || st.State == StateQueued || st.State == StateRunning)
}

// TipFloor is the number a new warm request for repo must stay above: the highest of its pending
// notes and its recorded tip. The notes are read first. The worker records a note's tip before
// it removes the note, so a note applied while this runs is seen by one read or the other.
func (s *Store) TipFloor(repo string) int64 {
	noted := s.NotedSeq(repo)
	if s.betweenTipReads != nil {
		s.betweenTipReads()
	}
	return max(noted, s.TipSeq(repo))
}

// NotedSeq is the highest sequence number of repo's pending notes, 0 for none: the API numbers
// a new warm request above it, so an API restarted with its clock behind does not leave an older
// note to decide the tip.
func (s *Store) NotedSeq(repo string) int64 {
	var top int64
	for _, p := range s.notes(repoID(repo) + "-") {
		f := strings.SplitN(strings.TrimPrefix(filepath.Base(p), repoID(repo)+"-"), "-", 2)
		if n, err := strconv.ParseInt(f[0], 10, 64); err == nil && n > top {
			top = n
		}
	}
	return top
}

// ApplyTipIntents is the worker's side, between requests: each noted head now indexed is
// recorded as its repository's tip (RecordTip, so the sequence decides, not the order) and its
// record removed. A record numbered at or below the recorded tip is removed: it can no longer
// become the tip. A record whose head is still queued or running waits for it, however long
// that takes. Any other record older than
// tipIntentMaxAge (its head failed, its entry was lost, or the tip could not be written all that
// time) is removed, and so is one that cannot be read.
func (s *Store) ApplyTipIntents(now time.Time) {
	paths := s.notes("")
	// Failures logged for notes gone since (applied, replaced or expired) are forgotten.
	s.tipMu.Lock()
	for p := range s.tipLogged {
		if !slices.Contains(paths, p) {
			delete(s.tipLogged, p)
		}
	}
	s.tipMu.Unlock()
	for _, p := range paths {
		info, err := os.Stat(p)
		if err != nil {
			continue // removed meanwhile
		}
		old := now.Sub(info.ModTime()) > tipIntentMaxAge
		b, err := os.ReadFile(p)
		if err != nil {
			if old {
				os.Remove(p)
			}
			continue
		}
		var in tipIntent
		if json.Unmarshal(b, &in) != nil || !fullSHA.MatchString(in.SHA) || in.Tip <= 0 {
			os.Remove(p)
			continue
		}
		if in.Tip <= s.TipSeq(in.Repo) {
			// A newer tip is recorded: this one can no longer become it.
			os.Remove(p)
			continue
		}
		st, err := s.Status(in.Repo, in.SHA)
		switch {
		case err == nil && st.State == StateReady:
			if err := s.RecordTip(in.Repo, in.SHA, in.Tip); err != nil && !old {
				// Once per note: it is retried on every pass.
				s.tipMu.Lock()
				if !s.tipLogged[p] {
					if s.tipLogged == nil {
						s.tipLogged = map[string]bool{}
					}
					s.tipLogged[p] = true
					log.Printf("recording the tip of %s: %v (retried until it works or for a day)", in.Repo, err)
				}
				s.tipMu.Unlock()
				continue
			}
			os.Remove(p)
			s.tipMu.Lock()
			delete(s.tipLogged, p)
			s.tipMu.Unlock()
		case err != nil:
			// The head may still be queued or running: the note waits, but not for ever.
			if now.Sub(info.ModTime()) > tipIntentUnreadableAge {
				log.Printf("dropping the tip note of %s at %s, written a week ago: its status cannot be read: %v", in.Repo, in.SHA, err)
				os.Remove(p)
			}
		case st.State == StateQueued || st.State == StateRunning:
		case old:
			os.Remove(p)
		}
	}
}

// recordedTip is the head RecordTip last recorded for a repository's index directory, as a ref
// tip set: none recorded is an empty set (nothing warmed yet), and one that cannot be read keeps
// every head of the repository, as unreadable refs do.
func (s *Store) recordedTip(repoKey string) (map[string]bool, error) {
	sha, _, err := readTip(filepath.Join(s.tipsDir(), repoKey))
	if errors.Is(err, fs.ErrNotExist) {
		return map[string]bool{}, nil
	}
	if err != nil {
		return nil, err
	}
	return map[string]bool{sha: true}, nil
}

// A head is renamed to the top of the index tree, under a name that says where it came from:
// indexes/evicting-pending-<repository id>-<sha>-<toolset>-<n>, then evicting-delete-<...> once
// confirmed. A rename within a directory that already exists needs no data block (unless that
// directory's own blocks are full of names), unlike a record
// written beside the head or a new trash directory, so a full volume can still be evicted, and a
// pass that stopped can put the head back without reading its status. An earlier version's
// recovery never looks at them. Whoever can write the index tree (the worker, and the volume's
// group when the volume is shared that way) is trusted with what it serves.
const (
	pendingPrefix = "evicting-pending-"
	deletePrefix  = "evicting-delete-"
)

var pendingName = regexp.MustCompile(`^evicting-pending-([0-9a-f]{24})-([0-9a-f]{40}|[0-9a-f]{64})-([0-9a-f]{16})-[0-9]+$`)

// placeOf is the place a pending trash entry came from, or "" for an entry whose name does not say.
func (s *Store) placeOf(name string) string {
	m := pendingName.FindStringSubmatch(name)
	if m == nil {
		return ""
	}
	return filepath.Join(s.root, "indexes", m[1], m[2], m[3])
}

// statusPlace is where a head's status says it belongs: for an entry an earlier version left as
// pending-*/head, whose name does not say.
func (s *Store) statusPlace(moved string) (string, error) {
	b, err := os.ReadFile(filepath.Join(moved, "status.json"))
	if err != nil {
		return "", err
	}
	var st Status
	if err := json.Unmarshal(b, &st); err != nil {
		return "", err
	}
	if st.Repo == "" || !fullSHA.MatchString(st.SHA) || !toolsetID.MatchString(st.Toolset) {
		return "", errors.New("the status does not say where the head belongs")
	}
	return filepath.Join(s.root, "indexes", repoID(st.Repo), st.SHA, st.Toolset), nil
}

// restore puts a head moved out by a pass that stopped before confirming it back at dst. It never
// replaces a head that is there. Only a real directory goes back: a pass only ever moves one, so a
// link or a file under a trash name is not a head, and it is left where it is.
func (s *Store) restore(moved, dst string) error {
	if info, err := os.Lstat(moved); err != nil {
		return err
	} else if !info.IsDir() {
		return errNotAHead
	}
	if _, err := os.Lstat(dst); err == nil {
		// Only a ready head of the same commit makes this copy redundant; anything else in its place
		// (a failed or partial run) leaves the copy kept and reported.
		if b, err := os.ReadFile(filepath.Join(dst, "status.json")); err == nil {
			var there Status
			if json.Unmarshal(b, &there) == nil && there.State == StateReady &&
				there.SHA == filepath.Base(filepath.Dir(dst)) && repoID(there.Repo) == filepath.Base(filepath.Dir(filepath.Dir(dst))) {
				return errPlaceTaken
			}
		}
		return errors.New("its place holds no ready head")
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o750); err != nil {
		return err
	}
	return os.Rename(moved, dst)
}

var toolsetID = regexp.MustCompile(`^[0-9a-f]{16}$`)

// errPlaceTaken is a pending head whose place holds the same head, indexed again since it moved.
var errPlaceTaken = errors.New("the head was indexed again in its place")

// errNotAHead is a pending trash entry that is not a directory, so no pass moved it there.
var errNotAHead = errors.New("it is not a directory, so it is left in the trash")

// RefTips lists the commits the checkout's refs and HEAD point at, every tag peeled however deeply
// tags nest. A tag of a tree or a blob names no commit, so no head, and is skipped. A checkout with no
// ref at all is an error: its default branch is unknown, not absent. So is a ref whose object is
// missing.
func RefTips(ctx context.Context, checkout, home string) (map[string]bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	// Git must not find a repository above the checkout and read that one's refs.
	env := append(gitEnv(home), "GIT_CEILING_DIRECTORIES="+filepath.Dir(filepath.Clean(checkout)))
	tips := map[string]bool{}
	// Git skips a ref it cannot read with a warning and lists the rest: any message makes the refs
	// unreadable, so a head named only by the skipped ref is not taken for unprotected.
	var warnings bytes.Buffer
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "for-each-ref",
		"--format=%(objectname)")
	// WaitDelay bounds the wait for anything git leaves holding its output after the deadline.
	cmd.Env, cmd.Stderr, cmd.WaitDelay = env, &warnings, 5*time.Second
	out, err := cmd.Output()
	if err != nil {
		return nil, err
	}
	if warnings.Len() > 0 {
		return nil, fmt.Errorf("git warned while listing the refs: %q", strings.TrimSpace(warnings.String()))
	}
	objects := strings.Fields(string(out))
	if len(objects) == 0 {
		return nil, errors.New("the checkout has no refs")
	}
	// One batch peels every ref: <object>^{} follows any chain of tags to the object at its end.
	var in bytes.Buffer
	for _, oid := range objects {
		in.WriteString(oid + "^{}\n")
	}
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "cat-file", "--batch-check")
	cmd.Env, cmd.Stdin, cmd.Stderr, cmd.WaitDelay = env, &in, &warnings, 5*time.Second
	if out, err = cmd.Output(); err != nil {
		return nil, err
	}
	if warnings.Len() > 0 {
		return nil, fmt.Errorf("git warned while peeling the refs: %q", strings.TrimSpace(warnings.String()))
	}
	lines := strings.Split(strings.TrimSpace(string(out)), "\n")
	if len(lines) != len(objects) {
		return nil, errors.New("the refs could not all be peeled")
	}
	for _, line := range lines {
		f := strings.Fields(line)
		if len(f) != 3 || !fullSHA.MatchString(f[0]) {
			return nil, fmt.Errorf("a ref could not be peeled: %q", line)
		}
		switch f[1] {
		case "commit":
			tips[f[0]] = true
		case "tree", "blob":
		default:
			return nil, fmt.Errorf("a ref peels to a %s", f[1])
		}
	}
	// A detached HEAD is on no ref. Only an unborn branch names nothing; a HEAD that cannot be read
	// otherwise makes the refs unreadable.
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "rev-parse", "-q", "--verify",
		"HEAD^{commit}")
	cmd.Env, cmd.WaitDelay = env, 5*time.Second
	if out, err := cmd.Output(); err == nil {
		tips[string(bytes.TrimSpace(out))] = true
		return tips, nil
	} else if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "symbolic-ref", "-q", "HEAD")
	cmd.Env, cmd.WaitDelay = env, 5*time.Second
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("HEAD cannot be read: %w", err)
	}
	return tips, nil // on a branch with no commit yet
}

type evictable struct {
	dir, repoKey, sha, checkout, name string
	size                              int64
	lastUse                           time.Time
	kept, judged                      bool
	// current is a head of this toolset. The api serves only those, so a ref tip protects only
	// them: a copy an older toolset built of the same commit is never served again.
	current bool
}

// errOverBudget reports a pass that kept more than the budget: every head left was protected.
var errOverBudget = errors.New("the index tree is over its budget; every head left is kept")

// errRuleWaits reports a pass over budget whose size rule waited for refs or directories it could
// not read.
var errRuleWaits = errors.New("the index tree is over its budget, and the size rule waits for what the pass could not read")

// errDeleteFailed reports a pass over budget whose size rule stopped after a deletion failed.
var errDeleteFailed = errors.New("the index tree is over its budget, and the size rule stopped for this pass after a deletion failed")

// trashSlack: trash left by earlier passes holding more than 1/trashSlack of the budget makes the
// size rule wait.
const trashSlack = 100

// trashSlackEntries: more trash entries than this, left by earlier passes, also make the size rule
// wait, however few bytes they hold: deletions that keep failing while leaving almost nothing
// (an empty directory that cannot be removed) would otherwise pile up one entry a pass, and every
// pass would retry and report each of them.
const trashSlackEntries = 16

// errTrashWaits reports a pass over budget whose size rule waits for trash earlier passes left.
var errTrashWaits = errors.New("the index tree is over its budget, and the size rule waits for trash the pass could not empty")

// errBudgetUnknown reports a pass whose counted bytes fit the budget while some could not be
// counted, so whether the tree fits cannot be told.
var errBudgetUnknown = errors.New("the index tree may be over its budget: some bytes could not be counted")

// errTrashHolds reports a pass whose live heads fit the budget but whose trash, which it could not
// delete, takes the volume over it. No head is taken for those bytes.
var errTrashHolds = errors.New("the index tree is over its budget because of trash the pass could not delete or leaves in place")

// busy covers a failed head too: its status holds the attempt count that stops a commit which kills
// the worker from being run again, and it is only a small file.
func busy(st Status) bool {
	return st.State == StateQueued || st.State == StateRunning || st.State == StateFailed
}

// queuedHead reports whether a queue entry, under any toolset, names the head. An unreadable queue
// counts as naming it.
func (s *Store) queuedHead(repoKey, sha string) bool {
	entries, err := os.ReadDir(filepath.Join(s.root, "queue"))
	if errors.Is(err, fs.ErrNotExist) {
		return false
	} else if err != nil {
		return true
	}
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), repoKey+"-"+sha+"-") {
			return true
		}
	}
	return false
}

// Evict runs one pass and returns the heads it removed, as repo@sha.
func (s *Store) Evict(ctx context.Context, p EvictPolicy, repos Repos,
	tips func(context.Context, string) (map[string]bool, error), now time.Time) ([]string, error) {
	var failures []error
	// What an interrupted pass left. A head is renamed evicting-pending-* and evicting-delete-* only
	// once its last check passed: a pending head was never confirmed, so it goes back to its place; an
	// approved one is deleted. What can do neither is reported and left; it does not stop the pass.
	// live is what the heads this pass can judge hold, trash what it could not delete. Trash still
	// takes room, but no removal can give it back, so the size rule never takes a head for it: the
	// rule weighs live bytes against the budget alone. A small remnant does not pause the rule while
	// the live heads are over the budget on their own; trash earlier passes left past 1/trashSlack of
	// the budget or trashSlackEntries entries does (see below).
	var live, trash int64
	var stray int64   // files under trash names: reported, never waited for
	unwalked := false // a walk of the trash failed, so its byte count is an estimate
	trashEntries := 0
	// A deletion that fails in this pass stops the size rule for the rest of it: its cause may hold
	// for every head, and the rule must not take one served head after another out of the tree
	// while freeing nothing. What it left is trash to the next pass, which waits for it only past
	// its share of the budget (1/trashSlack), past trashSlackEntries entries, or when it cannot be
	// measured.
	failedDelete := false
	// A directory the scan cannot list hides bytes it cannot count: the size rule waits for it, as it
	// does for unreadable refs.
	hidden := false
	// Trash the pass cannot list or measure holds bytes it cannot count: the size rule waits for it,
	// as for trash past its share of the budget.
	trashUnread := false
	left := func(name, entry string, err error) {
		failures = append(failures, fmt.Errorf("trash %s: %w", name, err))
		// A link or file under a trash name is no head a pass moved there and no pass will empty it:
		// reported, but it never makes the size rule wait. A real directory is counted, without
		// following any link inside it (an earlier version's entry whose head is a link still holds
		// whatever files sit beside it).
		// A file's bytes still show in the over-budget report.
		info, lerr := os.Lstat(entry)
		if errors.Is(lerr, fs.ErrNotExist) {
			return // gone since it was listed: nothing left to count or wait for
		}
		if lerr == nil && !info.IsDir() {
			if info.Mode().IsRegular() {
				stray += info.Size()
			}
			return
		}
		if p.MaxBytes > 0 {
			n, err := treeSize(ctx, entry)
			trash += n
			trashEntries++
			// A root gone mid-walk was removed by someone else: nothing to wait for.
			if errors.Is(err, fs.ErrNotExist) {
				if _, lerr := os.Lstat(entry); errors.Is(lerr, fs.ErrNotExist) {
					err = nil
				}
			}
			trashUnread = trashUnread || (err != nil && ctx.Err() == nil)
		}
	}
	indexes := filepath.Join(s.root, "indexes")
	rootEntries, err := os.ReadDir(indexes)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		failures = append(failures, err)
		trashUnread = true
	}
	for _, e := range rootEntries {
		if ctx.Err() != nil {
			// What is left stays named and is finished by the next pass.
			return nil, errors.Join(append(failures, ctx.Err())...)
		}
		entry := filepath.Join(indexes, e.Name())
		switch {
		case strings.HasPrefix(e.Name(), pendingPrefix):
			dst := s.placeOf(e.Name())
			if dst == "" {
				err = errors.New("its name does not say where it belongs")
			} else if err = s.restore(entry, dst); errors.Is(err, errPlaceTaken) {
				err = os.RemoveAll(entry) // indexed again since: this copy is no longer needed
			}
		case strings.HasPrefix(e.Name(), deletePrefix):
			err = os.RemoveAll(entry)
		default:
			continue
		}
		if err != nil {
			left(e.Name(), entry, err)
		}
	}
	// The trash directory an earlier version used: pending-*/head goes back where its status says,
	// anything else is deleted, and the directory goes once empty.
	legacy := filepath.Join(s.root, "evicting")
	var entries []os.DirEntry
	info, lerr := os.Lstat(legacy)
	changed := false
	if lerr == nil && !info.IsDir() {
		// A link (or anything but a directory) in its place is never followed: what it names is not
		// trash, so it holds no trash bytes either and does not hold the size rule.
		failures = append(failures, fmt.Errorf("%s is not a directory, so it is left alone", legacy))
		err = nil
	} else {
		entries, err = os.ReadDir(legacy)
	}
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		failures = append(failures, err)
		trashUnread = true
	}
	for _, e := range entries {
		if ctx.Err() != nil {
			return nil, errors.Join(append(failures, ctx.Err())...)
		}
		// Checked again before each entry, so a link swapped in after the first look is not followed
		// either (a narrower window; whoever can do it is trusted with the volume anyway).
		if now, err := os.Lstat(legacy); err != nil || !os.SameFile(info, now) {
			failures = append(failures, fmt.Errorf("%s changed during the pass, so it is left for the next", legacy))
			changed = true
			break
		}
		entry := filepath.Join(legacy, e.Name())
		if strings.HasPrefix(e.Name(), "pending-") {
			moved := filepath.Join(entry, "head")
			var dst string
			// Neither the entry nor its head is read through a link: only a real directory is a head.
			if info, lerr := os.Lstat(entry); lerr == nil && !info.IsDir() {
				err = errNotAHead
			} else if info, lerr := os.Lstat(moved); errors.Is(lerr, fs.ErrNotExist) {
				err = os.RemoveAll(entry) // stopped before the head moved in, or after it went back
			} else if lerr == nil && !info.IsDir() {
				// The entry is a directory; its head is not. Kept, and counted, until removed by hand.
				err = fmt.Errorf("its head: %w; remove the entry by hand", errNotAHead)
			} else if dst, err = s.statusPlace(moved); err == nil {
				if err = s.restore(moved, dst); err == nil {
					err = os.Remove(entry)
				} else if errors.Is(err, errPlaceTaken) {
					err = os.RemoveAll(entry)
				}
			}
		} else {
			err = os.RemoveAll(entry)
		}
		if err != nil {
			left(e.Name(), entry, err)
		}
	}
	if lerr == nil && info.IsDir() && !changed {
		os.Remove(legacy) // once empty
	}
	startTrash := trash // what earlier passes left and this one could not delete either
	// Recovery runs even with both rules off: a head a stopped pass left pending is put back.
	if !p.enabled() {
		return nil, errors.Join(failures...)
	}
	byID := map[string]Repo{}
	for _, r := range repos {
		byID[repoID(r.Name)] = r
	}
	// The queue is read once for the scan; each candidate reads it again before it is removed.
	queued := map[string]bool{}
	if entries, err := os.ReadDir(filepath.Join(s.root, "queue")); err == nil {
		for _, e := range entries {
			queued[e.Name()] = true
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return nil, errors.Join(append(failures, err)...)
	}
	inQueue := func(repoKey, sha string) bool {
		for name := range queued {
			if strings.HasPrefix(name, repoKey+"-"+sha+"-") {
				return true
			}
		}
		return false
	}
	root := filepath.Join(s.root, "indexes")
	repoDirs, err := os.ReadDir(root)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, errors.Join(failures...)
	} else if err != nil {
		return nil, errors.Join(append(failures, err)...)
	}
	var heads []*evictable
	// Only plain directories are walked: a symbolic link on the volume is never followed.
	for _, rd := range repoDirs {
		if !rd.IsDir() || strings.HasPrefix(rd.Name(), "evicting-") {
			continue // trash is handled and counted above
		}
		repo, known := byID[rd.Name()]
		// A directory that cannot be listed hides heads the pass can neither judge nor count: they
		// are kept, and the failure is reported.
		shaDirs, err := os.ReadDir(filepath.Join(root, rd.Name()))
		if err != nil {
			failures = append(failures, err)
			// Only a configured repository's bytes count toward the budget; a removed one's are
			// left alone and do not hold the rule.
			hidden = hidden || known
		}
		for _, sd := range shaDirs {
			if !sd.IsDir() {
				continue
			}
			toolDirs, err := os.ReadDir(filepath.Join(root, rd.Name(), sd.Name()))
			if err != nil {
				failures = append(failures, err)
				hidden = hidden || known
			}
			for _, td := range toolDirs {
				if ctx.Err() != nil {
					return nil, errors.Join(append(failures, ctx.Err())...)
				}
				if !td.IsDir() {
					continue
				}
				h := &evictable{dir: filepath.Join(root, rd.Name(), sd.Name(), td.Name()), repoKey: rd.Name(),
					sha: sd.Name(), checkout: repo.Checkout, name: repo.Name + "@" + sd.Name(),
					current: td.Name() == s.toolset.ID()}
				var sizeErr error
				if p.MaxBytes > 0 {
					h.size, sizeErr = treeSize(ctx, h.dir)
				}
				st, use, statusErr := lastUse(h.dir)
				if errors.Is(statusErr, errNoMark) && known && fullSHA.MatchString(sd.Name()) {
					// Written before heads were marked, or the mark could not be made: kept this pass, and
					// given a mark dated now, so it has a full MaxAge before a later pass can remove it
					// (its earlier use was never recorded). Only heads this pass judges are touched.
					// Dated first under another name, then linked into place: a link never replaces a mark
					// the api made meanwhile.
					// The mark is left group-writable, so an api of another user can refresh it.
					f, err := os.CreateTemp(h.dir, ".used-*")
					if err == nil {
						err = f.Chmod(markerMode) // through the descriptor: the name could be swapped
						f.Close()
						if err == nil {
							if err = os.Chtimes(f.Name(), now, now); err == nil {
								err = os.Link(f.Name(), filepath.Join(h.dir, usedMarker))
							}
						}
						os.Remove(f.Name())
					}
					if err != nil && !errors.Is(err, fs.ErrExist) {
						failures = append(failures, fmt.Errorf("marking %s, kept until it has a mark: %w", h.name, err))
					}
				}
				if statusErr == nil {
					// A mark made before marks were group-writable is widened, so an api running as
					// another user can refresh it. Only the mark's owner can; others are left as they are.
					// Opened without following a link or waiting on a FIFO, and changed through that
					// descriptor, so nothing but the mark itself is widened.
					if f, err := os.OpenFile(filepath.Join(h.dir, usedMarker),
						os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0); err == nil {
						if info, err := f.Stat(); err == nil && info.Mode().IsRegular() && info.Mode().Perm()&0o020 == 0 {
							f.Chmod(markerMode)
						}
						f.Close()
					}
				}
				h.lastUse = use
				// Only heads this pass could ever remove count toward the budget: a head it can never
				// judge (another repository's, an unreadable one) must not push out the rest.
				judged := known && sizeErr == nil && statusErr == nil && fullSHA.MatchString(sd.Name())
				if judged {
					live += h.size
				}
				h.judged = judged
				h.kept = !judged || busy(st) || now.Sub(use) < p.Recent || inQueue(rd.Name(), sd.Name())
				heads = append(heads, h)
			}
		}
	}
	refTips := map[string]map[string]bool{} // nil when a repository's refs cannot be read
	// tipsOf reads a repository's refs once per pass, and reports a failure once.
	tipsOf := func(h *evictable) map[string]bool {
		t, read := refTips[h.repoKey]
		if !read {
			err := errors.New("no ref reader")
			if h.checkout == "" {
				// Fetched from a remote: code-intel has no checkout of the repository's branches.
				// Its tip is the indexed default-branch head a warm request named (RecordTip).
				t, err = s.recordedTip(h.repoKey)
			} else if tips != nil {
				t, err = tips(ctx, h.checkout)
			}
			if err != nil {
				t = nil
				failures = append(failures, fmt.Errorf("refs of %s, whose heads are all kept: %w",
					strings.TrimSuffix(h.name, "@"+h.sha), err))
			}
			refTips[h.repoKey] = t
		}
		return t
	}
	// idle checks a candidate again just before it is removed: the scan may be minutes old.
	idle := func(h *evictable) bool {
		if h.current {
			if t := tipsOf(h); t == nil || t[h.sha] {
				return false
			}
		}
		if ctx.Err() != nil {
			return false
		}
		st, use, err := lastUse(h.dir)
		return err == nil && !busy(st) && now.Sub(use) >= p.Recent && !s.queuedHead(h.repoKey, h.sha)
	}
	var evicted []string
	remove := func(h *evictable) {
		if !idle(h) {
			h.kept = true
			return
		}
		h.kept = true // tried once, whatever happens
		// The name records where the head came from; nothing is written for it. A rename onto an
		// existing empty directory would replace it, so the name must be new.
		var moved string
		for n := now.UnixNano(); moved == ""; n++ {
			name := filepath.Join(root, fmt.Sprintf("%s%s-%s-%s-%d", pendingPrefix, h.repoKey, h.sha, filepath.Base(h.dir), n))
			if _, err := os.Lstat(name); errors.Is(err, fs.ErrNotExist) {
				moved = name
			} else if err != nil {
				failures = append(failures, fmt.Errorf("%s: %w", h.name, err))
				return
			}
		}
		if s.placeOf(filepath.Base(moved)) != h.dir {
			failures = append(failures, fmt.Errorf("%s: its place cannot be named in a trash entry", h.name))
			return
		}
		if s.beforeRename != nil {
			s.beforeRename(h.dir, moved)
		}
		if err := os.Rename(h.dir, moved); err != nil {
			failures = append(failures, fmt.Errorf("%s: %w", h.name, err))
			return
		}
		// The api marks a head before it reads the head's status. A mark made between the last check
		// and the rename is seen here, and the head goes back, so a request that read it as ready was
		// right; one that reads the status after the rename finds it gone and queues it again.
		// A head that cannot be judged here goes back too. If it cannot go back, it is left in the trash
		// and reported, not deleted in this pass.
		if _, use, err := lastUse(moved); err != nil || now.Sub(use) < p.Recent {
			if err := os.Rename(moved, h.dir); err != nil {
				failures = append(failures, fmt.Errorf("%s was marked used while it was removed: %w", h.name, err))
			}
			return
		}
		// Confirmed: from here on a stop leaves an approved deletion, which the next pass finishes. If
		// it cannot be approved, it stays pending and the next pass puts it back.
		out := filepath.Join(root, deletePrefix+strings.TrimPrefix(filepath.Base(moved), pendingPrefix))
		if err := os.Rename(moved, out); err != nil {
			failures = append(failures, fmt.Errorf("%s: %w", h.name, err))
			return
		}
		if err := os.RemoveAll(out); err != nil {
			// Out of the tree, so no longer served. What could not be deleted is trash now: it is
			// reported against the budget, and the next pass tries again.
			// A remnant it cannot walk is taken as the whole head: nothing it could not count is
			// reported as freed. The report then says its figure is an estimate.
			left, serr := treeSize(ctx, out)
			if serr != nil {
				left = h.size
				unwalked = true
			}
			live -= h.size
			trash += min(left, h.size)
			failures = append(failures, fmt.Errorf("%s: %w", h.name, err))
			failedDelete = true
			return
		}
		os.Remove(filepath.Dir(h.dir))               // the commit's directory, once empty
		os.Remove(filepath.Dir(filepath.Dir(h.dir))) // the repository's, once empty
		live -= h.size
		evicted = append(evicted, h.name)
	}
	if p.MaxAge > 0 {
		for _, h := range heads {
			if ctx.Err() != nil {
				break
			}
			if !h.kept && now.Sub(h.lastUse) >= p.MaxAge {
				remove(h)
			}
		}
	}
	// The size rule needs every counted repository's refs: a repository it cannot judge would hold
	// bytes it can never give back, and the rule would take them from the others instead.
	// Trash that earlier passes left, past a small share of the budget, means deletions keep failing:
	// the rule waits, so it does not move served heads into trash pass after pass until the volume
	// fills. Below that share a remnant never stalls it.
	trashWaits := trashUnread || startTrash > p.MaxBytes/trashSlack || trashEntries > trashSlackEntries
	sizeRule := p.MaxBytes > 0 && live > p.MaxBytes && !hidden && !trashWaits
	for _, h := range heads {
		// Tips protect only current-toolset heads, so only theirs make the rule wait.
		if sizeRule && h.judged && h.current && tipsOf(h) == nil {
			sizeRule = false
		}
	}
	if sizeRule {
		sort.SliceStable(heads, func(i, j int) bool { return heads[i].lastUse.Before(heads[j].lastUse) })
		for _, h := range heads {
			if live <= p.MaxBytes || failedDelete || ctx.Err() != nil {
				break
			}
			if !h.kept {
				remove(h)
			}
		}
	}
	// Over budget is reported whether the rule ran or waited, and says why: live heads it kept or
	// waited for, or trash it could not empty.
	if total := live + trash + stray; p.MaxBytes > 0 && total > p.MaxBytes && ctx.Err() == nil {
		why := errTrashHolds
		switch {
		case live > p.MaxBytes && sizeRule && failedDelete:
			why = errDeleteFailed
		case live > p.MaxBytes && hidden:
			// A directory it cannot list may hide live bytes: named first, whatever the trash holds.
			why = errRuleWaits
		case live > p.MaxBytes && trashWaits:
			why = errTrashWaits
		case live > p.MaxBytes && !sizeRule, hidden:
			// A directory it cannot list may hide live bytes, so trash may not be the only cause.
			why = errRuleWaits
		case live > p.MaxBytes:
			why = errOverBudget
		}
		if unwalked || trashUnread || hidden {
			// What a failed listing or walk could not count is guessed: the whole head for a remnant,
			// nothing for anything else. The rule acts on the guess; the report says so.
			failures = append(failures, fmt.Errorf("%w (an estimated %d bytes over %d: some bytes could not be counted)",
				why, total-p.MaxBytes, p.MaxBytes))
		} else {
			failures = append(failures, fmt.Errorf("%w (%d bytes over %d)", why, total-p.MaxBytes, p.MaxBytes))
		}
	} else if p.MaxBytes > 0 && (trashUnread || hidden) && ctx.Err() == nil {
		// Under budget only by what it could count: whether the tree fits cannot be told.
		failures = append(failures, fmt.Errorf("%w (%d bytes counted of %d)", errBudgetUnknown, total, p.MaxBytes))
	}
	return evicted, errors.Join(append(failures, ctx.Err())...)
}

// treeSize adds up the regular files under dir.
func treeSize(ctx context.Context, dir string) (int64, error) {
	var total int64
	err := filepath.WalkDir(dir, func(_ string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if d.Type().IsRegular() {
			info, err := d.Info()
			if err != nil {
				return err
			}
			total += info.Size()
		}
		return nil
	})
	return total, err
}

// errNoMark is a head without a use mark: whether it was used cannot be told, so it is kept.
var errNoMark = errors.New("the head has no use mark")

// lastUse reads a head's status and the latest of its update time, its status file's time and
// its use marker's time. A head without a use mark is an error, with the status and time read so far.
func lastUse(dir string) (Status, time.Time, error) {
	path := filepath.Join(dir, "status.json")
	info, err := os.Stat(path)
	if err != nil {
		return Status{}, time.Time{}, err
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return Status{}, time.Time{}, err
	}
	var st Status
	if err := json.Unmarshal(b, &st); err != nil {
		return Status{}, time.Time{}, err
	}
	use := info.ModTime()
	if st.Updated.After(use) {
		use = st.Updated
	}
	marker, err := os.Stat(filepath.Join(dir, usedMarker))
	if errors.Is(err, fs.ErrNotExist) {
		return st, use, errNoMark
	} else if err != nil {
		return st, use, err
	}
	if marker.ModTime().After(use) {
		use = marker.ModTime()
	}
	return st, use, nil
}
