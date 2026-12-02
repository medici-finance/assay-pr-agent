package main

// An immutable snapshot of one commit: its tree read from the read-only checkout, unpacked into the
// worker's scratch directory. Only regular files and directories are written. Symbolic links are
// left out, so an indexer can never be pointed at a file outside the snapshot (another
// repository on the same volume, or the worker's own files).

import (
	"archive/tar"
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

type SnapshotLimits struct {
	MaxFiles int
	MaxBytes int64
	MaxFile  int64
}

var DefaultSnapshotLimits = SnapshotLimits{MaxFiles: 100_000, MaxBytes: 2 << 30, MaxFile: 32 << 20}

type Snapshot struct {
	Files    int      `json:"files"`
	Bytes    int64    `json:"bytes"`
	Skipped  int      `json:"skipped"`
	Seconds  float64  `json:"seconds"`
	Language []string `json:"languages,omitempty"`
}

var errSnapshotLimit = errors.New("snapshot limit")

// Extract unpacks a tar stream into dir, which must exist and be empty. Entries other than
// regular files and directories, and any path that is absolute or climbs out, are skipped.
func Extract(r io.Reader, dir string, lim SnapshotLimits) (Snapshot, error) {
	var snap Snapshot
	tr := tar.NewReader(r)
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return snap, nil
		}
		if err != nil {
			return snap, err
		}
		name := path.Clean(strings.TrimPrefix(hdr.Name, "./"))
		// A name with a control character (Git allows a newline) could split into several
		// arguments where an indexer's file list is line-based, such as javac's @argfile.
		if name == "." || path.IsAbs(name) || name == ".." || strings.HasPrefix(name, "../") ||
			strings.IndexFunc(name, func(r rune) bool { return r < 0x20 || r == 0x7f }) >= 0 {
			snap.Skipped++
			continue
		}
		target := filepath.Join(dir, filepath.FromSlash(name))
		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(target, 0o750); err != nil {
				return snap, err
			}
		case tar.TypeReg:
			if hdr.Size > lim.MaxFile {
				snap.Skipped++
				continue
			}
			if snap.Files+1 > lim.MaxFiles || snap.Bytes+hdr.Size > lim.MaxBytes {
				return snap, fmt.Errorf("%w: more than %d files or %d bytes", errSnapshotLimit, lim.MaxFiles, lim.MaxBytes)
			}
			if err := os.MkdirAll(filepath.Dir(target), 0o750); err != nil {
				return snap, err
			}
			// O_EXCL: a second entry for one path (or a directory entry that is a path prefix
			// of a file already written) fails instead of following anything.
			f, err := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o640)
			if err != nil {
				return snap, err
			}
			n, err := io.Copy(f, io.LimitReader(tr, hdr.Size))
			if cerr := f.Close(); err == nil {
				err = cerr
			}
			if err != nil {
				return snap, err
			}
			snap.Files++
			snap.Bytes += n
		default:
			// Symbolic and hard links, devices, FIFOs, and a pax global header.
			if hdr.Typeflag != tar.TypeXGlobalHeader {
				snap.Skipped++
			}
		}
	}
}

// gitEnv runs git without the system or global configuration and without a terminal. The
// checkout belongs to the reviewer's user, so safe.directory is set on the command line.
func gitEnv(home string) []string {
	return []string{
		"PATH=" + os.Getenv("PATH"),
		"HOME=" + home,
		"GIT_CONFIG_NOSYSTEM=1",
		"GIT_CONFIG_GLOBAL=/dev/null",
		"GIT_TERMINAL_PROMPT=0",
		"GIT_NO_REPLACE_OBJECTS=1",
		// git 2.44 and later: never fetch a missing object (older git ignores it; partial
		// clones are refused instead).
		"GIT_NO_LAZY_FETCH=1",
		"LC_ALL=C",
	}
}

// TakeSnapshot writes the tree of sha into dir. It reads the tree with `git ls-tree` and the
// blobs with `git cat-file --batch`, not `git archive`: archive applies the tree's own
// .gitattributes (export-ignore would let a commit hide files from the index, and text/eol
// rules rewrite content). Git only reads objects here and starts no hook; the checkout is
// mounted read-only.
func TakeSnapshot(ctx context.Context, checkout, sha, dir, home string, lim SnapshotLimits) (Snapshot, error) {
	start := time.Now()
	entries, err := snapshotEntries(ctx, checkout, sha, home, lim)
	if err != nil {
		return Snapshot{}, err
	}
	pr, pw := io.Pipe()
	errc := make(chan error, 1)
	go func() {
		err := writeTar(ctx, pw, checkout, home, entries, lim)
		pw.CloseWithError(err)
		errc <- err
	}()
	snap, xerr := Extract(pr, dir, lim)
	pr.CloseWithError(errors.New("extraction stopped"))
	werr := <-errc
	snap.Seconds = time.Since(start).Seconds()
	if xerr != nil {
		return snap, xerr
	}
	if werr != nil {
		return snap, werr
	}
	return snap, nil
}

// snapshotEntries checks that sha is a commit of the checkout's own and lists its tree, refusing
// a tree over the limits before any of it is read. The fetch service streams the same entries.
func snapshotEntries(ctx context.Context, checkout, sha, home string, lim SnapshotLimits) ([]treeEntry, error) {
	if !fullSHA.MatchString(sha) {
		return nil, fmt.Errorf("not a full commit id")
	}
	if partialClone(ctx, checkout, home) {
		return nil, errors.New("the checkout is a partial clone; its missing objects would be fetched")
	}
	if err := ownCommit(ctx, checkout, sha, home); err != nil {
		return nil, err
	}
	entries, err := treeEntries(ctx, checkout, sha, home, lim.MaxFiles)
	if err != nil {
		return nil, err
	}
	// The sizes are known: refuse a tree over the byte limit before reading any of it.
	var total int64
	for _, e := range entries {
		if e.mode != "120000" && e.size <= lim.MaxFile {
			total += e.size
		}
	}
	if total > lim.MaxBytes {
		return nil, fmt.Errorf("%w: %d bytes of files, over %d", errSnapshotLimit, total, lim.MaxBytes)
	}
	return entries, nil
}

type treeEntry struct {
	mode, oid, path string
	size            int64
}

// treeEntries lists the blobs and links of a commit's tree, at most max+1 of them. It uses
// ls-tree's default format: with -z its paths are never quoted (--format quotes them in newer
// git), and it streams, so a tree that expands to millions of paths stops at the limit.
func treeEntries(ctx context.Context, checkout, sha, home string, max int) ([]treeEntry, error) {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "ls-tree", "-r", "-z", "-l",
		sha+"^{tree}")
	cmd.Env = gitEnv(home)
	var stderr strings.Builder
	cmd.Stderr = &limitedWriter{w: &stderr, left: 4096}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	defer cmd.Wait()
	defer cmd.Process.Kill()
	sc := bufio.NewScanner(out)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	sc.Split(func(data []byte, atEOF bool) (int, []byte, error) {
		if i := bytes.IndexByte(data, 0); i >= 0 {
			return i + 1, data[:i], nil
		}
		if atEOF && len(data) > 0 {
			return len(data), data, nil
		}
		return 0, nil, nil
	})
	var entries []treeEntry
	for sc.Scan() {
		meta, name, ok := strings.Cut(sc.Text(), "\t")
		if !ok {
			continue
		}
		f := strings.Fields(meta) // mode type oid size
		if len(f) != 4 || f[1] != "blob" {
			continue // submodules (commit entries)
		}
		size, _ := strconv.ParseInt(f[3], 10, 64)
		entries = append(entries, treeEntry{mode: f[0], oid: f[2], path: name, size: size})
		if len(entries) > max {
			return nil, fmt.Errorf("%w: more than %d files", errSnapshotLimit, max)
		}
	}
	if err := sc.Err(); err != nil {
		return nil, err
	}
	if err := cmd.Wait(); err != nil {
		return nil, fmt.Errorf("git ls-tree: %v: %s", err, strings.TrimSpace(stderr.String()))
	}
	return entries, nil
}

// partialClone reports whether the checkout may be missing objects. git 2.39 has no way to
// forbid lazy fetching, so such a checkout is refused rather than read.
func partialClone(ctx context.Context, checkout, home string) bool {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "config", "--get", "extensions.partialclone")
	cmd.Env = gitEnv(home)
	if out, err := cmd.Output(); err == nil && strings.TrimSpace(string(out)) != "" {
		return true
	}
	// remote.<name>.promisor, read as git reads it: a boolean, so "false" is not a promisor.
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "config", "--type=bool",
		"--get-regexp", `^remote\..*\.promisor$`)
	cmd.Env = gitEnv(home)
	out, _ := cmd.Output()
	for _, line := range strings.Split(string(out), "\n") {
		if strings.HasSuffix(strings.TrimSpace(line), " true") {
			return true
		}
	}
	return false
}

// ownCommit reports whether sha is a commit of this checkout's own object store. A checkout
// that borrows objects from others (objects/info/alternates) is refused, since a commit found
// there may be another repository's; a tree or tag id is not a commit. Reachability from a ref
// is not required: the reviewer may fetch a pull request head by its id alone.
func ownCommit(ctx context.Context, checkout, sha, home string) error {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "rev-parse", "--git-common-dir")
	cmd.Env = gitEnv(home)
	out, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("git rev-parse: %v", err)
	}
	common := strings.TrimSpace(string(out))
	if !filepath.IsAbs(common) {
		common = filepath.Join(checkout, common)
	}
	if b, err := os.ReadFile(filepath.Join(common, "objects", "info", "alternates")); err == nil && strings.TrimSpace(string(b)) != "" {
		return errors.New("the checkout borrows objects from other repositories (alternates)")
	}
	cmd = exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "cat-file", "-t", sha)
	cmd.Env = gitEnv(home)
	if out, err := cmd.Output(); err != nil || strings.TrimSpace(string(out)) != "commit" {
		return errors.New("not a commit in this repository")
	}
	return nil
}

// writeTar streams the entries as a tar archive for Extract: links as links (Extract skips
// them), and files over the per-file limit as headers only (Extract skips those too), so their
// content is never read.
func writeTar(ctx context.Context, w io.Writer, checkout, home string, entries []treeEntry, lim SnapshotLimits) error {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "cat-file", "--batch")
	cmd.Env = gitEnv(home)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	defer cmd.Wait()
	defer cmd.Process.Kill()
	var wanted []treeEntry
	for _, e := range entries {
		if e.mode != "120000" && e.size <= lim.MaxFile {
			wanted = append(wanted, e)
		}
	}
	go func() {
		bw := bufio.NewWriter(stdin)
		for _, e := range wanted {
			fmt.Fprintln(bw, e.oid)
		}
		bw.Flush()
		stdin.Close()
	}()
	br := bufio.NewReaderSize(stdout, 64<<10)
	tw := tar.NewWriter(w)
	next := 0
	for _, e := range entries {
		hdr := &tar.Header{Name: e.path, Mode: 0o644, Size: e.size, Typeflag: tar.TypeReg, Format: tar.FormatPAX}
		if e.mode == "120000" {
			hdr.Typeflag, hdr.Size, hdr.Linkname = tar.TypeSymlink, 0, "?"
		}
		if hdr.Typeflag == tar.TypeReg && e.size > lim.MaxFile {
			// Over the per-file limit: a header Extract skips and counts, with no content.
			hdr.Typeflag, hdr.Size = tar.TypeChar, 0
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		if hdr.Typeflag != tar.TypeReg {
			continue
		}
		head, err := br.ReadString('\n')
		if err != nil {
			return fmt.Errorf("git cat-file: %v", err)
		}
		if f := strings.Fields(head); len(f) != 3 || f[0] != wanted[next].oid || f[1] != "blob" {
			return fmt.Errorf("git cat-file: unexpected %q", strings.TrimSpace(head))
		}
		next++
		if _, err := io.CopyN(tw, br, e.size); err != nil {
			return err
		}
		if _, err := br.Discard(1); err != nil { // the newline after the content
			return err
		}
	}
	return tw.Close()
}

type limitedWriter struct {
	w    io.Writer
	left int
}

func (l *limitedWriter) Write(p []byte) (int, error) {
	n := len(p)
	if l.left > 0 {
		k := min(len(p), l.left)
		l.w.Write(p[:k])
		l.left -= k
	}
	return n, nil
}
