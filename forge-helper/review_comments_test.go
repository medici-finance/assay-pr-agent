package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

// githubInline answers the reads PublishReviewComments makes on a GitHub pull request,
// with the head the pull request currently has, and records each review it is sent.
func githubInline(t *testing.T, current string, reviews *[]map[string]any, existing ...string) {
	t.Helper()
	defaultTransport := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = defaultTransport })
	http.DefaultTransport = testTransport(func(req *http.Request) (*http.Response, error) {
		reply := func(status int, body string) (*http.Response, error) {
			return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}},
				Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
		}
		switch path := req.URL.Path; {
		case req.Method == http.MethodGet && path == "/repos/org/repo":
			return reply(200, `{"full_name":"org/repo","private":true,"visibility":"private"}`)
		case req.Method == http.MethodGet && path == "/repos/org/repo/pulls/7":
			return reply(200, `{"number":7,"state":"open","changed_files":1,"html_url":"https://github.com/org/repo/pull/7",`+
				`"head":{"sha":"`+current+`"},"base":{"ref":"main","sha":"`+strings.Repeat("b", 40)+`"}}`)
		case req.Method == http.MethodGet && path == "/repos/org/repo/pulls/7/comments":
			return reply(200, "["+strings.Join(existing, ",")+"]")
		case req.Method == http.MethodPost && path == "/repos/org/repo/pulls/7/reviews":
			var sent map[string]any
			if err := json.NewDecoder(req.Body).Decode(&sent); err != nil {
				t.Fatal(err)
			}
			*reviews = append(*reviews, sent)
			return reply(200, `{"id":91,"commit_id":"`+current+`","user":{"id":4242}}`)
		}
		t.Fatalf("unexpected %s request to %s", req.Method, req.URL)
		return nil, nil
	})
}

func reviewRequest(head string, receipts []string, auditFile string) []byte {
	payload, _ := json.Marshal(map[string]any{
		"AuditFile": auditFile,
		"Forge":     "github", "ProjectURL": "https://github.com/org/repo", "Repository": "org/repo", "Token": "fixture",
		"Review": map[string]any{"Number": 7, "Head": head, "MaxVisibility": "private", "AuthorID": 4242,
			"HumanLogins": []string{}, "PrivateRepositories": []string{""}, "WithheldIdentifiers": []string{},
			"Comments": []map[string]any{
				{"Path": "a.go", "Line": 3, "Body": "`first`"},
				{"Path": "b.go", "Line": 5, "Body": "`second`"},
			}},
		"Receipts": receipts,
	})
	return payload
}

func decodeReview(t *testing.T, input []byte) reviewComments {
	t.Helper()
	var output bytes.Buffer
	if err := run([]string{"review-comments"}, bytes.NewReader(input), &output); err != nil {
		t.Fatal(err)
	}
	var out reviewComments
	if err := json.Unmarshal(output.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func TestReviewCommentsPublishesThroughTheLibraryWithReceipts(t *testing.T) {
	head := strings.Repeat("a", 40)
	var reviews []map[string]any
	githubInline(t, head, &reviews)
	auditFile := filepath.Join(t.TempDir(), "audit.jsonl")
	if err := os.WriteFile(auditFile, []byte("{\"earlier\":true}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	held := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "a.go", Line: 3, Body: "`first`"})
	input := reviewRequest(head, []string{held}, auditFile)
	input = bytes.Replace(input, []byte("\"Body\":\"`first`\""), []byte("\"Body\":\"`first`\",\"DisplayPrefix\":\"[High] \""), 1)
	input = bytes.Replace(input, []byte("\"Body\":\"`second`\""), []byte("\"Body\":\"`second`\",\"DisplayPrefix\":\"[Low] \""), 1)
	out := decodeReview(t, input)
	if out.Error != "" || len(out.Outcomes) != 2 {
		t.Fatalf("unexpected answer %+v", out)
	}
	if first := out.Outcomes[0]; first.Result != forgechange.ResultPresent || first.Key != held || first.Path != "a.go" {
		t.Fatalf("the held receipt was not honoured: %+v", first)
	}
	if second := out.Outcomes[1]; second.Result != forgechange.ResultPosted || second.ForgeID != 91 || second.Line != 5 {
		t.Fatalf("the second comment was not posted: %+v", second)
	}
	if len(reviews) != 1 || reviews[0]["commit_id"] != head || reviews[0]["event"] != "COMMENT" {
		t.Fatalf("unexpected reviews %v", reviews)
	}
	comments, _ := reviews[0]["comments"].([]any)
	secondKey := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "b.go", Line: 5, Body: "`second`"})
	body := "[Low] `second`\n\n<!-- assay:inline-comment key=" + secondKey + " head=" + head + " -->"
	if len(comments) != 1 || comments[0].(map[string]any)["body"] != body {
		t.Fatalf("unexpected review comments %v", comments)
	}
	if len(out.Audit) != 2 || out.Audit[0].Result != forgechange.ResultPresent || out.Audit[1].Result != forgechange.ResultPosted ||
		out.Audit[1].Repository != "org/repo" || out.Audit[1].Head != head {
		t.Fatalf("unexpected audit records %+v", out.Audit)
	}
	written, err := os.ReadFile(auditFile)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(written)), "\n")
	var intent auditIntent
	if err := json.Unmarshal([]byte(lines[1]), &intent); err != nil || intent.Operation != "inline-comment-intent" ||
		intent.Head != head || intent.Number != 7 || intent.Repository != "org/repo" || len(intent.Keys) != 2 || intent.Keys[0] != held {
		t.Fatalf("no intent record before the run: %s", written)
	}
	if len(lines) != 4 || lines[0] != `{"earlier":true}` || !strings.Contains(lines[3], `"result":"posted"`) ||
		strings.Contains(string(written), "second") {
		t.Fatalf("the audit file was not appended record by record: %s", written)
	}
}

func TestReviewCommentsReusesAnUnratedForgeMarker(t *testing.T) {
	head := strings.Repeat("a", 40)
	key := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "a.go", Line: 3, Body: "`first`"})
	marker := "<!-- assay:inline-comment key=" + key + " head=" + head + " -->"
	existing, err := json.Marshal(map[string]any{"id": 82, "user": map[string]any{"id": 4242}, "body": "`first`\n\n" + marker})
	if err != nil {
		t.Fatal(err)
	}
	var reviews []map[string]any
	githubInline(t, head, &reviews, string(existing))
	input := reviewRequest(head, nil, filepath.Join(t.TempDir(), "audit.jsonl"))
	input = bytes.Replace(input, []byte("\"Body\":\"`first`\""), []byte("\"Body\":\"`first`\",\"DisplayPrefix\":\"[High] \""), 1)
	out := decodeReview(t, input)
	if out.Error != "" || len(out.Outcomes) != 2 || len(reviews) != 1 {
		t.Fatalf("unexpected answer %+v or %d writes", out, len(reviews))
	}
	if first := out.Outcomes[0]; first.Result != forgechange.ResultPresent || first.Key != key || first.ForgeID != 82 {
		t.Fatalf("the legacy forge marker was not reused: %+v", first)
	}
}

func TestReviewCommentsChecksTheDisplayPrefixWithTheSamePolicy(t *testing.T) {
	head := strings.Repeat("a", 40)
	var reviews []map[string]any
	githubInline(t, head, &reviews)
	input := reviewRequest(head, nil, filepath.Join(t.TempDir(), "audit.jsonl"))
	input = bytes.Replace(input, []byte("\"Body\":\"`first`\""),
		[]byte("\"Body\":\"`first`\",\"DisplayPrefix\":\"Contact owner@fixture.company \""), 1)
	out := decodeReview(t, input)
	if !strings.Contains(out.Error, "pii.email") || len(out.Outcomes) != 0 || len(reviews) != 0 {
		t.Fatalf("the display prefix was not checked before publication: %+v, %d writes", out, len(reviews))
	}
}

func TestReviewCommentsNeedsAnAuditFile(t *testing.T) {
	var reviews []map[string]any
	githubInline(t, strings.Repeat("a", 40), &reviews)
	for _, path := range []string{"", "audit.jsonl", filepath.Join(t.TempDir(), "missing", "audit.jsonl")} {
		err := run([]string{"review-comments"}, bytes.NewReader(reviewRequest(strings.Repeat("a", 40), nil, path)), io.Discard)
		if err == nil || len(reviews) != 0 {
			t.Fatalf("published without an audit file at %q: %v", path, err)
		}
	}
}

func TestReviewCommentsReturnsTheRefusalWithItsAudit(t *testing.T) {
	head := strings.Repeat("a", 40)
	var reviews []map[string]any
	githubInline(t, strings.Repeat("c", 40), &reviews)
	out := decodeReview(t, reviewRequest(head, nil, filepath.Join(t.TempDir(), "audit.jsonl")))
	if !strings.Contains(out.Error, "differs from current head") || len(out.Outcomes) != 0 || len(reviews) != 0 {
		t.Fatalf("a moved head was not refused before any write: %+v, %d reviews", out, len(reviews))
	}
	if len(out.Audit) != 2 || out.Audit[0].Result != forgechange.ResultRefused || out.Audit[1].Path != "b.go" {
		t.Fatalf("the refusal was not audited per comment: %+v", out.Audit)
	}
}

func TestReviewCommentsKeepsUnknownFieldsOut(t *testing.T) {
	input := bytes.Replace(reviewRequest(strings.Repeat("a", 40), nil, filepath.Join(t.TempDir(), "audit.jsonl")), []byte(`"Line":3`), []byte(`"Line":3,"Side":"LEFT"`), 1)
	if err := run([]string{"review-comments"}, bytes.NewReader(input), io.Discard); err == nil || err.Error() != "invalid forge request" {
		t.Fatalf("an unknown comment field was accepted: %v", err)
	}
}

type brokenAudit struct{}

func (brokenAudit) Write([]byte) (int, error) { return 0, errors.New("no space left on device") }
func (brokenAudit) Close() error              { return nil }
func (brokenAudit) Sync() error               { return nil }

// unsyncable takes the intent but cannot flush it to disk.
type unsyncable struct{ brokenAudit }

func (unsyncable) Write(p []byte) (int, error) { return len(p), nil }
func (unsyncable) Sync() error                 { return errors.New("input/output error") }

func TestAnUnwritableAuditFileBlocksEveryForgeRequest(t *testing.T) {
	head := strings.Repeat("a", 40)
	for _, file := range []auditFile{brokenAudit{}, unsyncable{}} {
		requests := 0
		defaultTransport := http.DefaultTransport
		http.DefaultTransport = testTransport(func(req *http.Request) (*http.Response, error) {
			requests++
			return nil, errors.New("no request may be made")
		})
		opened := openAudit
		openAudit = func(string) (auditFile, error) { return file, nil }
		out := decodeReview(t, reviewRequest(head, nil, filepath.Join(t.TempDir(), "audit.jsonl")))
		http.DefaultTransport, openAudit = defaultTransport, opened
		if out.Error != "cannot write the inline comment audit file" || requests != 0 || len(out.Outcomes) != 0 {
			t.Fatalf("%T: %d forge requests with an unwritable audit file: %+v", file, requests, out)
		}
	}
}

func TestReviewCommentsStopsWhenAnAuditRecordCannotBeKept(t *testing.T) {
	head := strings.Repeat("a", 40)
	var reviews []map[string]any
	githubInline(t, head, &reviews)
	opened := openAudit
	t.Cleanup(func() { openAudit = opened })
	openAudit = func(string) (auditFile, error) { return &failingAfter{left: 1}, nil }
	// The intent is kept; the held receipt settles first, without a write; its record cannot
	// be kept, so the comment that needs a write is not written.
	held := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "a.go", Line: 3, Body: "`first`"})
	out := decodeReview(t, reviewRequest(head, []string{held}, filepath.Join(t.TempDir(), "audit.jsonl")))
	if out.Error != "cannot write the inline comment audit file" || len(reviews) != 0 {
		t.Fatalf("a write followed an audit record that could not be kept: %+v, %d reviews", out, len(reviews))
	}
	// What was settled before the stop still comes back as an outcome.
	if len(out.Outcomes) != 1 || out.Outcomes[0].Key != held || out.Outcomes[0].Result != forgechange.ResultPresent ||
		out.Outcomes[0].Path != "a.go" || out.Outcomes[0].Line != 3 {
		t.Fatalf("unexpected outcomes %+v", out.Outcomes)
	}
	// The comment that needed a write was stopped at the read before it.
	if len(out.Audit) != 2 || out.Audit[0].Result != forgechange.ResultPresent || out.Audit[1].Result != forgechange.ResultFailed {
		t.Fatalf("unexpected audit records %+v", out.Audit)
	}
}

func TestAuditFileEndsARecordLeftInPart(t *testing.T) {
	path := filepath.Join(t.TempDir(), "audit.jsonl")
	for _, earlier := range []string{"", "{\"whole\":true}\n", "{\"torn\":"} {
		if err := os.WriteFile(path, []byte(earlier), 0o600); err != nil {
			t.Fatal(err)
		}
		file, err := openAudit(path)
		if err != nil {
			t.Fatal(err)
		}
		var audit []forgechange.AuditRecord
		auditSink(file, &audit, &auditStop{})(forgechange.AuditRecord{Result: forgechange.ResultPosted})
		file.Close()
		written, _ := os.ReadFile(path)
		lines := strings.Split(strings.TrimSuffix(string(written), "\n"), "\n")
		var last forgechange.AuditRecord
		if err := json.Unmarshal([]byte(lines[len(lines)-1]), &last); err != nil || last.Result != forgechange.ResultPosted ||
			!strings.HasPrefix(string(written), earlier) || strings.Contains(string(written), "\n\n") {
			t.Fatalf("after %q the file reads %q", earlier, written)
		}
	}
}

// failingAfter keeps records until a number of them have been written, then refuses one
// and takes the rest again, as a disk that briefly ran out of space would.
type failingAfter struct {
	left   int
	failed bool
	later  int
}

func (f *failingAfter) Write(p []byte) (int, error) {
	if f.left == 0 && !f.failed {
		f.failed = true
		return 0, errors.New("no space left on device")
	}
	if f.failed {
		f.later++
	}
	f.left--
	return len(p), nil
}
func (f *failingAfter) Close() error { return nil }
func (f *failingAfter) Sync() error  { return nil }

func TestReviewCommentsKeepsWhatABatchPostedWhenItsRecordFails(t *testing.T) {
	head := strings.Repeat("a", 40)
	var reviews []map[string]any
	githubInline(t, head, &reviews)
	opened := openAudit
	t.Cleanup(func() { openAudit = opened })
	sink := &failingAfter{left: 1}
	openAudit = func(string) (auditFile, error) { return sink, nil }
	// One review carries both comments, and the record of the first already fails: both landed,
	// so both come back posted.
	out := decodeReview(t, reviewRequest(head, nil, filepath.Join(t.TempDir(), "audit.jsonl")))
	if out.Error != "cannot write the inline comment audit file" || len(reviews) != 1 || len(out.Outcomes) != 2 ||
		out.Outcomes[0].Result != forgechange.ResultPosted || out.Outcomes[1].Result != forgechange.ResultPosted {
		t.Fatalf("a batch that landed was not reported in full: %+v, %d reviews", out, len(reviews))
	}
	if sink.later != 0 || len(out.Audit) != 2 {
		t.Fatalf("%d records were appended after a failed one; answer holds %d", sink.later, len(out.Audit))
	}
}
