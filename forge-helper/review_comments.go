package main

import (
	"encoding/json"
	"io"
	"os"
	"slices"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

// reviewComments is the answer to review-comments. The library settles each comment it
// reached before an error, and audits every outcome and refusal, so both come back
// with the error instead of being lost behind a failed exit.
type reviewComments struct {
	Outcomes []forgechange.InlineOutcome `json:"outcomes"`
	Audit    []forgechange.AuditRecord   `json:"audit"`
	Error    string                      `json:"error,omitempty"`
}

// openAudit opens the file each audit record is appended to; tests replace it.
var openAudit = func(path string) (io.WriteCloser, error) {
	return os.OpenFile(path, os.O_WRONLY|os.O_APPEND|os.O_CREATE, 0o600)
}

// auditStop unwinds the library's run when a record cannot be kept, so that it makes no
// further forge write without one. The library's sink has no way to refuse a record.
type auditStop struct{}

// auditSink appends each record to w as the library makes it, so a helper stopped partway
// still leaves the records of what it wrote.
func auditSink(w io.Writer, audit *[]forgechange.AuditRecord) func(forgechange.AuditRecord) {
	return func(record forgechange.AuditRecord) {
		*audit = append(*audit, record)
		line, err := json.Marshal(record)
		if err == nil {
			_, err = w.Write(append(line, '\n'))
		}
		if err != nil {
			panic(auditStop{})
		}
	}
}

// publishReviewComments places the review's comments through the library's guarded,
// audited write. A comment whose key the caller lists in receipts is one it recorded
// as posted at this head; the library reports it already present without a write.
func publishReviewComments(client *forgechange.Client, review forgechange.InlineReview, receipts []string,
	audit *[]forgechange.AuditRecord) (out reviewComments) {
	defer func() {
		if recovered := recover(); recovered != nil {
			if _, stopped := recovered.(auditStop); !stopped {
				panic(recovered)
			}
			// What the library settled before the stop is in the audit records it made.
			out = reviewComments{Outcomes: []forgechange.InlineOutcome{}, Audit: *audit,
				Error: "cannot write the inline comment audit file"}
		}
	}()
	review.Comments = slices.Clone(review.Comments)
	for i, comment := range review.Comments {
		review.Comments[i].AlreadyPosted = slices.Contains(receipts, forgechange.InlineCommentKey(review.Head, comment))
	}
	outcomes, err := client.PublishReviewComments(review)
	out = reviewComments{Outcomes: outcomes, Audit: *audit}
	if out.Outcomes == nil {
		out.Outcomes = []forgechange.InlineOutcome{}
	}
	if out.Audit == nil {
		out.Audit = []forgechange.AuditRecord{}
	}
	if err != nil {
		out.Error = err.Error()
	}
	return out
}
