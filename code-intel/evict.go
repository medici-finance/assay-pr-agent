package main

// Eviction of old heads from the index volume. The worker runs it between requests, so the head
// it is indexing is never a candidate. It fails closed: a head it cannot judge is kept.
//
// A head is kept when
//   - it is queued or running, or a queue entry names it (under any toolset);
//   - it is the tip of a ref in its repository's checkout (the default branch, and pull request
//     heads the checkout has fetched), or those refs cannot be read;
//   - it was used within Recent: the API marks a head when it serves a query from it or answers
//     an index request for it, so a head a query holds was marked moments before;
//   - its status cannot be read, or its repository is no longer configured.
//
// Any other head unused for MaxAge is evicted; then, while the volume holds more than MaxBytes,
// the least recently used. A head is renamed out of the index tree in one step before it is
// removed, so no reader ever sees half of one: a load that races the eviction fails and answers
// not_indexed, never a wrong result. A head already loaded keeps serving from memory.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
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

// MarkUsed records that a head was used at t. It never creates a head directory.
func (s *Store) MarkUsed(repo, sha string, t time.Time) error {
	dir := s.HeadDir(repo, sha)
	if _, err := os.Stat(dir); err != nil {
		return err
	}
	path := filepath.Join(dir, usedMarker)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY, 0o640)
	if err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	return os.Chtimes(path, t, t)
}

// RefTips lists the commits the checkout's refs and HEAD point at, tags peeled.
func RefTips(ctx context.Context, checkout, home string) (map[string]bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	tips := map[string]bool{}
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "for-each-ref",
		"--format=%(objectname) %(*objectname)")
	cmd.Env = gitEnv(home)
	out, err := cmd.Output()
	if err != nil {
		return nil, err
	}
	for _, field := range strings.Fields(string(out)) {
		tips[field] = true
	}
	// A detached HEAD is on no ref; an unborn one names nothing.
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "rev-parse", "-q", "--verify",
		"HEAD^{commit}")
	cmd.Env = gitEnv(home)
	if out, err := cmd.Output(); err == nil {
		tips[string(bytes.TrimSpace(out))] = true
	} else if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	return tips, nil
}

type evictable struct {
	dir, name string
	size      int64
	lastUse   time.Time
	kept      bool
}

// Evict runs one pass and returns the heads it removed, as repo@sha.
func (s *Store) Evict(ctx context.Context, p EvictPolicy, repos Repos,
	tips func(context.Context, string) (map[string]bool, error), now time.Time) ([]string, error) {
	if !p.enabled() {
		return nil, nil
	}
	trash := filepath.Join(s.root, "evicting")
	// What an interrupted pass had already taken out of the tree.
	if err := os.RemoveAll(trash); err != nil {
		return nil, err
	}
	byID := map[string]Repo{}
	for _, r := range repos {
		byID[repoID(r.Name)] = r
	}
	queued := map[string]bool{}
	if entries, err := os.ReadDir(filepath.Join(s.root, "queue")); err == nil {
		for _, e := range entries {
			if parts := strings.SplitN(e.Name(), "-", 3); len(parts) == 3 {
				queued[parts[0]+"-"+parts[1]] = true
			}
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return nil, err // the queue cannot be read: nothing is known to be idle
	}
	root := filepath.Join(s.root, "indexes")
	repoDirs, err := os.ReadDir(root)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	} else if err != nil {
		return nil, err
	}
	var heads []*evictable
	var total int64
	for _, rd := range repoDirs {
		repo, known := byID[rd.Name()]
		var refTips map[string]bool
		tipsErr := errors.New("no reader")
		if known && tips != nil {
			refTips, tipsErr = tips(ctx, repo.Checkout)
		}
		shaDirs, _ := os.ReadDir(filepath.Join(root, rd.Name()))
		for _, sd := range shaDirs {
			toolDirs, _ := os.ReadDir(filepath.Join(root, rd.Name(), sd.Name()))
			for _, td := range toolDirs {
				if ctx.Err() != nil {
					return nil, ctx.Err()
				}
				h := &evictable{dir: filepath.Join(root, rd.Name(), sd.Name(), td.Name()),
					name: repo.Name + "@" + sd.Name()}
				var sizeErr error
				h.size, sizeErr = treeSize(h.dir)
				total += h.size
				st, use, statusErr := lastUse(h.dir)
				h.lastUse = use
				h.kept = !known || tipsErr != nil || sizeErr != nil || statusErr != nil || !fullSHA.MatchString(sd.Name()) ||
					!td.IsDir() || refTips[sd.Name()] || queued[rd.Name()+"-"+sd.Name()] ||
					st.State == StateQueued || st.State == StateRunning || now.Sub(use) < p.Recent
				heads = append(heads, h)
			}
		}
	}
	var evicted []string
	remove := func(h *evictable) {
		if err := os.MkdirAll(trash, 0o750); err != nil {
			return
		}
		out, err := os.MkdirTemp(trash, "head-")
		if err != nil {
			return
		}
		if err := os.Rename(h.dir, filepath.Join(out, "head")); err != nil {
			os.Remove(out)
			return
		}
		os.RemoveAll(out)
		os.Remove(filepath.Dir(h.dir))               // the commit's directory, once empty
		os.Remove(filepath.Dir(filepath.Dir(h.dir))) // the repository's, once empty
		total -= h.size
		h.kept = true
		evicted = append(evicted, h.name)
	}
	if p.MaxAge > 0 {
		for _, h := range heads {
			if !h.kept && now.Sub(h.lastUse) >= p.MaxAge {
				remove(h)
			}
		}
	}
	if p.MaxBytes > 0 && total > p.MaxBytes {
		sort.SliceStable(heads, func(i, j int) bool { return heads[i].lastUse.Before(heads[j].lastUse) })
		for _, h := range heads {
			if total <= p.MaxBytes || ctx.Err() != nil {
				break
			}
			if !h.kept {
				remove(h)
			}
		}
	}
	os.Remove(trash)
	return evicted, nil
}

// treeSize adds up the regular files under dir.
func treeSize(dir string) (int64, error) {
	var total int64
	err := filepath.WalkDir(dir, func(_ string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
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

// lastUse reads a head's status and the latest of its update time, its status file's time and
// its use marker's time.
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
	if marker, err := os.Stat(filepath.Join(dir, usedMarker)); err == nil && marker.ModTime().After(use) {
		use = marker.ModTime()
	} else if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return st, use, err
	}
	return st, use, nil
}
