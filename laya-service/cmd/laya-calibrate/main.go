// Command laya-calibrate fits one temperature per question for laya-service from labelled
// examples. It asks the running service for each example's probabilities, uncalibrated, fits a
// temperature on a training split by minimising the negative log-likelihood, checks the fit on a
// held-out split, and writes a calibration file the service loads with LAYA_CALIBRATION.
//
// It refuses (exit 2, nothing written) when a question has too few examples of an option or
// when the temperature makes the held-out NLL worse. Exit 1 is any other error.
package main

import (
	"context"
	"fmt"
	"io"
	"os"
	"os/signal"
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
	exitError   = 1
	exitRefused = 2
)

func run(ctx context.Context, args []string, stdout, stderr io.Writer, e env) int {
	opts, err := parseFlags(args, stderr)
	if err != nil {
		if err == errHelp {
			return exitOK
		}
		fmt.Fprintf(stderr, "laya-calibrate: %v\n", err)
		return exitError
	}
	questions, questionsHash, err := readQuestions(opts.questions)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: questions: %v\n", err)
		return exitError
	}
	examples, dataHash, err := readExamples(opts.examples, questions, opts.maxExamples)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: examples: %v\n", err)
		return exitError
	}
	// An earlier run's file at --out was never installed (the service reads a ConfigMap). Remove it
	// now, so that whatever this run ends in, a file there is this run's result.
	if err := os.Remove(opts.out); err == nil {
		fmt.Fprintf(stderr, "laya-calibrate: removed the earlier %s\n", opts.out)
	}
	fmt.Fprintf(stderr, "laya-calibrate: %d examples for %d questions; asking %s\n",
		len(examples), len(questions), opts.endpoint)
	client := newClient(opts, e.sleep)
	model, err := client.collect(ctx, examples, questions, stderr)
	if err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: %v\n", err)
		return exitError
	}
	cal, problems := fit(examples, questions, opts, model, dataHash, questionsHash, e.now().UTC())
	writeReport(stdout, cal, problems)
	if cal == nil || (len(problems) > 0 && !opts.allowPartial) {
		fmt.Fprintf(stderr, "laya-calibrate: refused; no calibration written\n")
		return exitRefused
	}
	if err := writeFile(opts.out, cal); err != nil {
		fmt.Fprintf(stderr, "laya-calibrate: writing %s: %v\n", opts.out, err)
		return exitError
	}
	fmt.Fprintf(stderr, "laya-calibrate: wrote %s (version %s)\n", opts.out, cal.Version)
	return exitOK
}
