// Command laya-calibrate fits one temperature per question for laya-service from labelled
// examples. It asks the running service for each example's probabilities, uncalibrated, fits a
// temperature on a training split by minimising the negative log-likelihood, checks the fit on a
// held-out split, and writes a calibration file the service loads with LAYA_CALIBRATION.
//
// It refuses (exit 2, nothing written) when a question has too few examples of an option or
// when the temperature makes the held-out NLL worse. Exit 3 is an error a retry would meet again
// (bad input, a 4xx, a wrong answer); exit 1 is any other, such as a service still busy after the
// retries.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	os.Exit(run(ctx, os.Args[1:], os.Stdout, os.Stderr, env{now: time.Now, sleep: sleepCtx}))
}

// env is what run takes from the outside world, so the tests can stand in for it.
type env struct {
	now   func() time.Time
	sleep func(context.Context, time.Duration) error
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Exit codes.
const (
	exitOK      = 0
	exitError   = 1 // worth retrying: the service was unreachable or busy past the retries
	exitRefused = 2
	// exitInvalid is an error a retry would meet again: bad flags or input, a 4xx, an answer that
	// is not what was asked, a model change. The CronJob does not retry it.
	exitInvalid = 3
)

func run(ctx context.Context, args []string, stdout, stderr io.Writer, e env) int {
	opts, err := parseFlags(args, stderr)
	if err != nil {
		if err == errHelp {
			return exitOK
		}
		fmt.Fprintf(stderr, "laya-calibrate: %v\n", err)
		return exitInvalid
	}
	// First the output: fail now, not after hours of requests, when the result could not be
	// written, and remove an earlier run's file before anything else can fail. That file was never
	// installed (the service reads a ConfigMap), and after this run a file at --out must be this
	// run's result or nothing.
	// The job writes under a directory named by its Job UID, made here on its first run.
	if err := os.MkdirAll(filepath.Dir(opts.out), 0o700); err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: --out %s cannot be written: %v\n", opts.out, err)
		return exitInvalid
	}
	if info, err := os.Stat(opts.out); err == nil && info.IsDir() {
		fmt.Fprintf(stderr, "laya-calibrate: --out %s is a directory\n", opts.out)
		return exitInvalid
	}
	if probe, err := os.CreateTemp(filepath.Dir(opts.out), ".laya-calibration-probe-*"); err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: --out %s cannot be written: %v\n", opts.out, err)
		return exitInvalid
	} else {
		probe.Close()
		os.Remove(probe.Name())
	}
	if err := os.Remove(opts.out); err == nil {
		fmt.Fprintf(stderr, "laya-calibrate: removed the earlier %s\n", opts.out)
	} else if !errors.Is(err, fs.ErrNotExist) {
		fmt.Fprintf(stderr, "laya-calibrate: cannot remove the earlier %s: %v\n", opts.out, err)
		return exitInvalid
	}
	// The texts stay in memory for the whole run: bound them before reading any.
	if err := checkInputSize(opts); err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: %v\n", err)
		return exitInvalid
	}
	questions, questionsHash, err := readQuestions(opts.questions)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: questions: %v\n", err)
		return exitInvalid
	}
	examples, dataHash, err := readExamples(opts.examples, questions, opts.maxExamples, opts.maxInputBytes)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: examples: %v\n", err)
		return exitInvalid
	}
	fmt.Fprintf(stderr, "laya-calibrate: %d examples for %d questions; asking %s\n",
		len(examples), len(questions), opts.endpoint)
	client := newClient(opts, e.sleep)
	model, err := client.collect(ctx, examples, questions, stderr)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: %v\n", err)
		var fe fatalError
		if errors.As(err, &fe) {
			return exitInvalid
		}
		return exitError
	}
	cal, problems := fit(examples, questions, opts, model, dataHash, questionsHash, e.now().UTC())
	writeReport(stdout, cal, problems)
	if cal == nil || (len(problems) > 0 && !opts.allowPartial) {
		fmt.Fprintf(stderr, "laya-calibrate: refused; no calibration written\n")
		return exitRefused
	}
	// Which kind of run wrote this result, recorded first: a run stopped after writing the
	// result must not leave one without an origin, which nothing would prune.
	if opts.writesOrigin() {
		origin := opts.origin
		if origin == "" {
			origin = "scheduled"
		}
		if err := os.WriteFile(originPath(opts.out), []byte(origin+"\n"), 0o600); err != nil {
			fmt.Fprintf(stderr, "laya-calibrate: recording the origin: %v\n", err)
			return exitInvalid
		}
	}
	if err := writeFileFn(opts.out, cal); err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: writing %s: %v\n", opts.out, err)
		return exitInvalid // a retry would collect everything again to fail the same way
	}
	// Only once this run's result is in place: a run that failed to write removes nothing.
	if opts.keepResults > 0 {
		pruneResults(filepath.Dir(opts.out), opts.keepResults, stderr, opts.examples, opts.questions)
	}
	fmt.Fprintf(stderr, "laya-calibrate: wrote %s (version %s)\n", opts.out, cal.Version)
	return exitOK
}

// checkInputSize refuses examples and questions files larger together than --max-input-bytes.
func checkInputSize(o options) error {
	var total int64
	for _, path := range []string{o.examples, o.questions} {
		info, err := os.Stat(path)
		if err != nil {
			return err
		}
		total += info.Size()
	}
	if total > o.maxInputBytes {
		return fmt.Errorf("the examples and questions files hold %d bytes, more than --max-input-bytes %d", total, o.maxInputBytes)
	}
	return nil
}

// uidDir matches a Job UID, the name of one run's result directory.
var uidDir = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// writeFileFn writes the result; the tests stand in a failing one.
var writeFileFn = writeFile

// pruneResults removes older results beside own (UID-named directories holding a
// calibration.json and an origin file), keeping for each origin, scheduled and manual, the newest
// keep results, own counted in its own origin. Each kind is pruned only among its own, so a
// scheduled run never pushes out a manual result nor the reverse, and neither grows without
// bound. A result's age is its calibration.json's modification time. The job has no API access to
// ask which Jobs still exist, so age stands in. It does nothing unless own is itself UID-named,
// leaves directories without a result or an origin alone, and only warns on an error:
// housekeeping must not stop a calibration.
func pruneResults(own string, keep int, stderr io.Writer, inputs ...string) {
	root, self := filepath.Dir(own), filepath.Base(own)
	if !uidDir.MatchString(self) {
		fmt.Fprintf(stderr, "laya-calibrate: --keep-results: %s is not a run's directory; nothing pruned\n", own)
		return
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: --keep-results: %v\n", err)
		return
	}
	type result struct {
		name string
		at   time.Time
	}
	byOrigin := map[string][]result{}
	for _, e := range entries {
		if !e.IsDir() || !uidDir.MatchString(e.Name()) {
			continue
		}
		info, err := os.Stat(filepath.Join(root, e.Name(), "calibration.json"))
		if err != nil {
			continue
		}
		origin, err := os.ReadFile(filepath.Join(root, e.Name(), "origin"))
		if err != nil || (string(origin) != "scheduled\n" && string(origin) != "manual\n") {
			continue
		}
		byOrigin[string(origin)] = append(byOrigin[string(origin)], result{e.Name(), info.ModTime()})
	}
	for _, results := range byOrigin {
		// Own first, then newest first: own is always among those kept.
		sort.Slice(results, func(i, j int) bool {
			if (results[i].name == self) != (results[j].name == self) {
				return results[i].name == self
			}
			return results[i].at.After(results[j].at)
		})
		for i, r := range results {
			if i < keep || r.name == self || holdsAny(filepath.Join(root, r.name), inputs) {
				continue // kept, or holding one of this run's inputs
			}
			if err := os.RemoveAll(filepath.Join(root, r.name)); err != nil {
				fmt.Fprintf(stderr, "laya-calibrate: --keep-results: %v\n", err)
				continue
			}
			fmt.Fprintf(stderr, "laya-calibrate: removed the older result %s\n", r.name)
		}
	}
}

// holdsAny reports whether any of paths lies inside dir.
func holdsAny(dir string, paths []string) bool {
	dir, err := filepath.Abs(dir)
	if err != nil {
		return true // unsure: keep it
	}
	for _, p := range paths {
		abs, err := filepath.Abs(p)
		if err != nil {
			return true // unsure: keep it
		}
		if rel, err := filepath.Rel(dir, abs); err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			return true
		}
	}
	return false
}
