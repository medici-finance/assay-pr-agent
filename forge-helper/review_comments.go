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

// openAudit opens the file each audit record is appended to; tests replace it. A record
// an earlier run could only write in part, on a full disk, is ended first, so that the
// records after it still read as lines of their own.
var openAudit = func(path string) (io.WriteCloser, error) {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_APPEND|os.O_CREATE, 0o600)
	if err != nil {
		return nil, err
	}
	info, err := file.Stat()
	if err == nil && info.Size() > 0 {
		last := make([]byte, 1)
		if _, err = file.ReadAt(last, info.Size()-1); err == nil && last[0] != '\n' {
			_, err = file.Write([]byte("\n"))
		}
	}
	if err != nil {
		file.Close()
		return nil, err
	}
	return file, nil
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
			// The library's outcomes are lost with its run, but what it settled before the
			// stop is in the records it made, the one that could not be kept included.
			out = reviewComments{Outcomes: []forgechange.InlineOutcome{}, Audit: *audit,
				Error: "cannot write the inline comment audit file"}
			for _, record := range *audit {
				switch record.Result {
				case forgechange.ResultPosted, forgechange.ResultPresent, forgechange.ResultUnplaceable:
					out.Outcomes = append(out.Outcomes, forgechange.InlineOutcome{Key: record.Key, Path: record.Path,
						Line: record.Line, Result: record.Result, ForgeID: record.ForgeID})
				}
			}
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
