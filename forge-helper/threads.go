package main

import (
	"errors"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

// threadWrite is the answer to thread-reply and thread-resolve. A write the library stopped
// comes back with its outcome and reason instead of a failed exit: a refusal left the thread
// as it was, and the other outcomes each say whether it may have changed. The exit stays 0
// because the answer is complete, as for review-comments.
type threadWrite struct {
	Outcome string `json:"outcome"`
	Error   string `json:"error,omitempty"`
}

// threadReply outcomes. ReplyToThread answers with an error alone, so the helper names what
// became of the write from the kind of error: a refusal the library decided from a successful
// read leaves the thread as it was, and the caller goes on; a stop means a forge operation did
// not complete, and the caller stops the run. The reply was then not sent, or its answer was
// lost: the library's marker in a later read of the thread tells which.
const (
	replyPosted  = "posted"
	replyRefused = "refused"
	replyStopped = "stopped"
)

type (
	coded   interface{ ExitCode() int }
	wrapped interface{ Unwrap() error }
)

// stoppedByRead is whether the library stopped on a forge operation that did not complete
// rather than on a decision of its own. The library keeps that distinction to itself, so this
// reads the shape of its errors: a refusal is a plain error, a DeskError or an ownership
// error, none of which wraps another; its one error kind for an incomplete operation wraps
// the cause where there is one. The tests of each outcome hold this to that.
func stoppedByRead(err error) bool {
	var code coded
	if errors.As(err, &code) {
		return false
	}
	var cause wrapped
	return errors.As(err, &cause)
}

// reviewThreads lists the review threads of the one change at the request's head.
func reviewThreads(client *forgechange.Client, in request) (forgechange.ReviewThreads, error) {
	if len(in.Numbers) != 1 || in.Head == "" {
		return forgechange.ReviewThreads{}, errors.New("review threads need one change and its head")
	}
	return client.ReviewThreads(in.Numbers[0], in.Head)
}

// replyToThread posts one reply in a thread the publishing account opened.
func replyToThread(client *forgechange.Client, in request) (threadWrite, error) {
	err := client.ReplyToThread(in.ThreadReply)
	switch {
	case err == nil:
		return threadWrite{Outcome: replyPosted}, nil
	case stoppedByRead(err):
		return threadWrite{Outcome: replyStopped, Error: err.Error()}, nil
	}
	return threadWrite{Outcome: replyRefused, Error: err.Error()}, nil
}

// resolveThread resolves one such thread; the library names what became of it.
func resolveThread(client *forgechange.Client, in request) (threadWrite, error) {
	outcome, err := client.ResolveThread(in.ThreadResolve)
	return threadWrite{Outcome: outcome, Error: reason(err)}, nil
}

func reason(err error) string {
	if err == nil {
		return ""
	}
	return err.Error()
}
