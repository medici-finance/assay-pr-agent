package main

// An immutable snapshot of one commit: `git archive` of the read-only checkout, unpacked into the
// worker's scratch directory. Only regular files and directories are written. Symbolic links are
// left out, so an indexer can never be pointed at a file outside the snapshot (another
// repository on the same volume, or the worker's own files).

import (
	"archive/tar"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"path/filepath"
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
			// Symbolic and hard links, devices, FIFOs, and git archive's pax global header.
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
		// A partial clone must not fetch missing objects: the worker has no network anyway.
		"GIT_NO_LAZY_FETCH=1",
		"LC_ALL=C",
	}
}

// TakeSnapshot writes the tree of sha into dir. Git only reads objects here: `git archive`
// starts no hook, and the checkout is mounted read-only.
func TakeSnapshot(ctx context.Context, checkout, sha, dir, home string, lim SnapshotLimits) (Snapshot, error) {
	start := time.Now()
	if !fullSHA.MatchString(sha) {
		return Snapshot{}, fmt.Errorf("not a full commit id")
	}
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-c", "core.fsmonitor=false",
		"-C", checkout, "archive", "--format=tar", sha+"^{tree}")
	cmd.Env = gitEnv(home)
	var stderr strings.Builder
	cmd.Stderr = &limitedWriter{w: &stderr, left: 4096}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return Snapshot{}, err
	}
	if err := cmd.Start(); err != nil {
		return Snapshot{}, err
	}
	snap, xerr := Extract(out, dir, lim)
	if xerr != nil {
		_ = cmd.Process.Kill()
	}
	// Drain what is left so git can exit, then wait.
	_, _ = io.Copy(io.Discard, out)
	werr := cmd.Wait()
	snap.Seconds = time.Since(start).Seconds()
	if xerr != nil {
		return snap, xerr
	}
	if werr != nil {
		return snap, fmt.Errorf("git archive: %v: %s", werr, strings.TrimSpace(stderr.String()))
	}
	// git archive honours the tree's own .gitattributes, so export-ignore can leave files out.
	// A snapshot with fewer files than the tree is refused: missing code would read as absent.
	blobs, err := treeFiles(ctx, checkout, sha, home)
	if err != nil {
		return snap, err
	}
	if snap.Files+snap.Skipped < blobs {
		return snap, fmt.Errorf("git archive wrote %d of the tree's %d files (export-ignore attributes?)",
			snap.Files+snap.Skipped, blobs)
	}
	return snap, nil
}

// treeFiles counts the regular files and links in a commit's tree: what git archive should emit.
func treeFiles(ctx context.Context, checkout, sha, home string) (int, error) {
	cmd := exec.CommandContext(ctx, "git", "-c", "safe.directory=*", "-C", checkout, "ls-tree", "-r", "-z",
		"--format=%(objectmode)", sha+"^{tree}")
	cmd.Env = gitEnv(home)
	out, err := cmd.Output()
	if err != nil {
		return 0, fmt.Errorf("git ls-tree: %v", err)
	}
	n := 0
	for _, mode := range strings.Split(string(out), "\x00") {
		if mode == "100644" || mode == "100755" || mode == "120000" {
			n++
		}
	}
	return n, nil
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
