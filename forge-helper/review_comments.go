package main

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"slices"
	"time"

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

// auditFile is where the records go: appended, and flushed to disk for the intent record.
type auditFile interface {
	io.WriteCloser
	Sync() error
}

// auditIntent is appended and flushed before the run makes any forge request, so an audit
// file that cannot be written blocks every write instead of failing after one has landed.
type auditIntent struct {
	Time       string   `json:"ts"`
	Operation  string   `json:"operation"`
	Repository string   `json:"repository"`
	Number     int      `json:"number"`
	Head       string   `json:"head"`
	Keys       []string `json:"keys"`
}

// openAudit opens the file each audit record is appended to; tests replace it. A record
// an earlier run could only write in part, on a full disk, is ended first, so that the
// records after it still read as lines of their own.
var openAudit = func(path string) (auditFile, error) {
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

// auditStop holds the forge requests of a run once one of its audit records could not be
// kept. The library's sink has no way to refuse a record, but every further forge write is
// preceded by a read of the change, which then fails; the library settles what it has and
// returns, so nothing more is written without a record and nothing written is lost.
type auditStop struct {
	next    http.RoundTripper
	stopped bool
}

func (s *auditStop) RoundTrip(req *http.Request) (*http.Response, error) {
	if s.stopped {
		return nil, errors.New("the inline comment audit file cannot be written")
	}
	return s.next.RoundTrip(req)
}

// auditSink appends each record to w as the library makes it, so a helper stopped partway
// still leaves the records of what it wrote.
func auditSink(w io.Writer, audit *[]forgechange.AuditRecord, stop *auditStop) func(forgechange.AuditRecord) {
	return func(record forgechange.AuditRecord) {
		*audit = append(*audit, record)
		// After a failed append the file may end inside a record, so nothing more goes to it
		// in this run; the next run ends that record before it appends.
		if stop.stopped {
			return
		}
		line, err := json.Marshal(record)
		if err == nil {
			_, err = w.Write(append(line, '\n'))
		}
		if err != nil {
			stop.stopped = true
		}
	}
}

// publishReviewComments places the review's comments through the library's guarded,
// audited write. A comment whose key the caller lists in receipts is one it recorded
// as posted at this head; the library reports it already present without a write.
func publishReviewComments(client *forgechange.Client, repository string, review forgechange.InlineReview,
	receipts []string, file auditFile, audit *[]forgechange.AuditRecord, stop *auditStop) reviewComments {
	review.Comments = slices.Clone(review.Comments)
	intent := auditIntent{Time: time.Now().UTC().Format(time.RFC3339), Operation: "inline-comment-intent",
		Repository: repository, Number: review.Number, Head: review.Head, Keys: []string{}}
	for i, comment := range review.Comments {
		key := forgechange.InlineCommentKey(review.Head, comment)
		review.Comments[i].AlreadyPosted = slices.Contains(receipts, key)
		intent.Keys = append(intent.Keys, key)
	}
	line, err := json.Marshal(intent)
	if err == nil {
		if _, err = file.Write(append(line, '\n')); err == nil {
			err = file.Sync()
		}
	}
	if err != nil {
		return reviewComments{Outcomes: []forgechange.InlineOutcome{}, Audit: []forgechange.AuditRecord{},
			Error: "cannot write the inline comment audit file"}
	}
	outcomes, err := client.PublishReviewComments(review)
	out := reviewComments{Outcomes: outcomes, Audit: *audit}
	if out.Outcomes == nil {
		out.Outcomes = []forgechange.InlineOutcome{}
	}
	if out.Audit == nil {
		out.Audit = []forgechange.AuditRecord{}
	}
	if err != nil {
		out.Error = err.Error()
	}
	if stop.stopped {
		out.Error = "cannot write the inline comment audit file"
	}
	return out
}
