package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
)

const reviewHead = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

// oneThread is a review thread on demo.py, opened by the account "opener" stands in for, with
// one reply by 77.
const oneThread = `{"__typename":"PullRequestReviewThread","id":"PRRT_1","isResolved":false,"isOutdated":false,
 "path":"demo.py","line":2,"originalLine":2,"pullRequest":{"number":7,"repository":{"nameWithOwner":"org/repo"}},
 "comments":{"pageInfo":{"hasNextPage":false},"nodes":[
  {"databaseId":101,"body":"Check the bound.","createdAt":"2026-11-30T10:00:00Z","state":"SUBMITTED",
   "author":{"__typename":"Bot","databaseId":"opener"}},
  {"databaseId":102,"body":"Fixed.","createdAt":"2026-11-30T10:01:00Z","state":"SUBMITTED",
   "author":{"__typename":"User","databaseId":77}}]}}`

func threadFor(opener string) string { return strings.Replace(oneThread, `"opener"`, opener, 1) }

func jsonReply(req *http.Request, status int, body string) (*http.Response, error) {
	return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}},
		Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
}

// githubThreads answers what the library reads and writes for the review threads of GitHub
// pull request 7 at reviewHead, with every thread opened by `opener`. Each write is recorded.
func githubThreads(t *testing.T, opener string, writes *[]string) {
	t.Helper()
	setTransport(t, func(req *http.Request) (*http.Response, error) {
		path := req.URL.Path
		switch {
		case req.Method == http.MethodGet && path == "/repos/org/repo":
			return jsonReply(req, 200, `{"visibility":"private"}`)
		case req.Method == http.MethodGet && path == "/repos/org/repo/pulls/7":
			return jsonReply(req, 200, `{"number":7,"state":"open","head":{"sha":"`+reviewHead+`"},`+
				`"html_url":"https://github.com/org/repo/pull/7"}`)
		case req.Method == http.MethodPost && path == "/graphql":
			return githubThreadGraphQL(t, req, threadFor(opener), writes)
		case req.Method == http.MethodPost && path == "/repos/org/repo/pulls/7/comments/101/replies":
			var sent map[string]any
			if err := json.NewDecoder(req.Body).Decode(&sent); err != nil {
				t.Fatal(err)
			}
			*writes = append(*writes, "reply "+sent["body"].(string))
			return jsonReply(req, 201, `{"id":900,"in_reply_to_id":101,"user":{"id":4242}}`)
		}
		t.Errorf("unexpected %s request to %s", req.Method, req.URL)
		return jsonReply(req, 500, `{}`)
	})
}

func setTransport(t *testing.T, roundTrip func(*http.Request) (*http.Response, error)) {
	t.Helper()
	previous := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = previous })
	http.DefaultTransport = testTransport(roundTrip)
}

func githubThreadGraphQL(t *testing.T, req *http.Request, thread string, writes *[]string) (*http.Response, error) {
	t.Helper()
	var in struct {
		Query     string         `json:"query"`
		Variables map[string]any `json:"variables"`
	}
	if err := json.NewDecoder(req.Body).Decode(&in); err != nil {
		t.Fatal(err)
	}
	switch {
	case strings.Contains(in.Query, "resolveReviewThread"):
		id, _ := in.Variables["id"].(string)
		*writes = append(*writes, "resolve "+id)
		return jsonReply(req, 200, `{"data":{"resolveReviewThread":{"thread":{"id":"`+id+`","isResolved":true}}}}`)
	case strings.Contains(in.Query, "node(id:"):
		if in.Variables["id"] != "PRRT_1" {
			return jsonReply(req, 200, `{"data":{"node":null}}`)
		}
		return jsonReply(req, 200, `{"data":{"node":`+thread+`}}`)
	case strings.Contains(in.Query, "reviewThreads("):
		if in.Variables["number"] != float64(7) {
			t.Errorf("listed change %v, not 7", in.Variables["number"])
		}
		return jsonReply(req, 200, `{"data":{"repository":{"pullRequest":{"number":7,"reviewThreads":`+
			`{"pageInfo":{"hasNextPage":false},"nodes":[`+thread+`]}}}}}`)
	}
	t.Errorf("unexpected GraphQL query %s", in.Query)
	return jsonReply(req, 500, `{}`)
}

// threadRequest is a request for change 7 at reviewHead, with `write` under the verb's key.
func threadRequest(t *testing.T, key string, write map[string]any) []byte {
	t.Helper()
	request := map[string]any{"Forge": "github", "ProjectURL": "https://github.com/org/repo", "Repository": "org/repo",
		"Token": "fixture", "Numbers": []int{7}, "Head": reviewHead}
	if write != nil {
		write["Number"], write["Head"] = 7, reviewHead
		request[key] = write
	}
	data, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func answer(t *testing.T, input []byte, verbs ...string) (string, string, string) {
	t.Helper()
	var out bytes.Buffer
	if err := run(verbs, bytes.NewReader(input), &out); err != nil {
		t.Fatal(err)
	}
	var got struct {
		threadWrite
		Threads []struct {
			ID      string               `json:"id"`
			First   struct{ ID int64 }   `json:"first"`
			Replies []struct{ ID int64 } `json:"replies"`
		} `json:"threads"`
		Complete bool `json:"complete"`
	}
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	return got.Outcome, got.Error, out.String()
}

func ownReply() map[string]any {
	return map[string]any{"ThreadID": "PRRT_1", "AuthorID": 4242, "Body": "Fixed in the head.", "MaxVisibility": "private",
		"HumanLogins": []string{}, "PrivateRepositories": []string{""}, "WithheldIdentifiers": []string{}}
}

var listed struct {
	Complete bool `json:"complete"`
	Threads  []struct {
		ID      string               `json:"id"`
		First   struct{ ID int64 }   `json:"first"`
		Replies []struct{ ID int64 } `json:"replies"`
	} `json:"threads"`
}

func TestReviewThreadsListsThroughTheLibraryAtTheHead(t *testing.T) {
	var writes []string
	githubThreads(t, "4242", &writes)
	var out bytes.Buffer
	if err := run([]string{"review-threads"}, bytes.NewReader(threadRequest(t, "", nil)), &out); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(out.Bytes(), &listed); err != nil {
		t.Fatal(err)
	}
	if !listed.Complete || len(listed.Threads) != 1 || listed.Threads[0].ID != "PRRT_1" ||
		listed.Threads[0].First.ID != 101 || len(listed.Threads[0].Replies) != 1 || listed.Threads[0].Replies[0].ID != 102 {
		t.Fatalf("the listing did not come back as the library shaped it: %s", out.String())
	}
	if strings.Contains(out.String(), "databaseId") {
		t.Errorf("the forge's own note shape was passed on instead of the library's: %s", out.String())
	}
	if len(writes) != 0 {
		t.Fatalf("a listing wrote: %v", writes)
	}
}

func TestReviewThreadsNeedsOneChangeAndItsHead(t *testing.T) {
	for name, drop := range map[string]func(map[string]any){
		"no head":   func(r map[string]any) { delete(r, "Head") },
		"no change": func(r map[string]any) { r["Numbers"] = []int{} },
	} {
		var request map[string]any
		if err := json.Unmarshal(threadRequest(t, "", nil), &request); err != nil {
			t.Fatal(err)
		}
		drop(request)
		data, _ := json.Marshal(request)
		var out bytes.Buffer
		if err := run([]string{"review-threads"}, bytes.NewReader(data), &out); err == nil || out.Len() != 0 {
			t.Errorf("%s: listed anyway (%v, %q)", name, err, out.String())
		}
	}
}

func TestThreadReplyPostsAndSaysSo(t *testing.T) {
	var writes []string
	githubThreads(t, "4242", &writes)
	outcome, reason, _ := answer(t, threadRequest(t, "ThreadReply", ownReply()), "thread-reply")
	if outcome != replyPosted || reason != "" {
		t.Fatalf("outcome %q, reason %q", outcome, reason)
	}
	if len(writes) != 1 || !strings.HasPrefix(writes[0], "reply Fixed in the head.") || !strings.Contains(writes[0], "assay:thread-reply") {
		t.Fatalf("the reply was not posted through the library with its marker: %v", writes)
	}
}

func TestThreadReplyOnAnotherOpenerIsRefusedAndNamesIt(t *testing.T) {
	var writes []string
	githubThreads(t, "77", &writes) // a human opened the thread
	outcome, reason, _ := answer(t, threadRequest(t, "ThreadReply", ownReply()), "thread-reply")
	if outcome != replyRefused || !strings.Contains(reason, "opened by another account") {
		t.Fatalf("outcome %q, reason %q", outcome, reason)
	}
	if len(writes) != 0 {
		t.Fatalf("a refused reply was sent: %v", writes)
	}
}

func TestThreadReplyRefusedByThePolicySaysSo(t *testing.T) {
	var writes []string
	githubThreads(t, "4242", &writes)
	reply := ownReply()
	// Text that may go public names an identifier the operator withheld: the library refuses.
	reply["MaxVisibility"] = "public"
	reply["WithheldIdentifiers"] = []string{"acme-internal"}
	reply["Body"] = "Fixed in the head of acme-internal."
	outcome, reason, _ := answer(t, threadRequest(t, "ThreadReply", reply), "thread-reply")
	if outcome != replyRefused || reason == "" || len(writes) != 0 {
		t.Fatalf("outcome %q, reason %q, writes %v", outcome, reason, writes)
	}
}

func TestThreadReplyStoppedByAFailureIsNotCalledARefusal(t *testing.T) {
	setTransport(t, func(req *http.Request) (*http.Response, error) {
		return jsonReply(req, 503, `{"message":"unavailable"}`)
	})
	outcome, reason, _ := answer(t, threadRequest(t, "ThreadReply", ownReply()), "thread-reply")
	if outcome != replyStopped || reason == "" {
		t.Fatalf("outcome %q, reason %q", outcome, reason)
	}
}

func TestThreadResolveReportsWhatBecameOfIt(t *testing.T) {
	cases := []struct {
		name, thread, outcome string
		seen                  []int64
		sent                  bool
	}{
		{"resolved", oneThread, "resolved", []int64{102}, true},
		{"already resolved", strings.Replace(oneThread, `"isResolved":false`, `"isResolved":true`, 1), "already-resolved", nil, false},
		{"a reply nobody saw", oneThread, "refused", nil, false},
	}
	for _, c := range cases {
		var writes []string
		thread := strings.Replace(c.thread, `"opener"`, `4242`, 1)
		setTransport(t, func(req *http.Request) (*http.Response, error) {
			switch {
			case req.Method == http.MethodGet && req.URL.Path == "/repos/org/repo":
				return jsonReply(req, 200, `{"visibility":"private"}`)
			case req.Method == http.MethodGet && req.URL.Path == "/repos/org/repo/pulls/7":
				return jsonReply(req, 200, `{"number":7,"state":"open","head":{"sha":"`+reviewHead+`"},"html_url":"https://github.com/org/repo/pull/7"}`)
			case req.Method == http.MethodPost && req.URL.Path == "/graphql":
				return githubThreadGraphQL(t, req, thread, &writes)
			}
			t.Errorf("%s: unexpected %s request to %s", c.name, req.Method, req.URL)
			return jsonReply(req, 500, `{}`)
		})
		resolve := map[string]any{"ThreadID": "PRRT_1", "AuthorID": 4242, "MaxVisibility": "private", "SeenReplies": c.seen}
		outcome, reason, _ := answer(t, threadRequest(t, "ThreadResolve", resolve), "thread-resolve")
		sent := len(writes) == 1 && writes[0] == "resolve PRRT_1"
		if outcome != c.outcome || sent != c.sent {
			t.Errorf("%s: outcome %q, writes %v", c.name, outcome, writes)
		}
		if refused := outcome == forgechangeRefused; refused != (reason != "") {
			t.Errorf("%s: reason %q does not go with outcome %q", c.name, reason, outcome)
		}
	}
}

// The library's outcome names, as the helper passes them on.
const (
	forgechangeResolved = "resolved"
	forgechangeRefused  = "refused"
)

func TestThreadResolveStoppedBeforeItWasSentSaysSo(t *testing.T) {
	setTransport(t, func(req *http.Request) (*http.Response, error) {
		return jsonReply(req, 503, `{"message":"unavailable"}`)
	})
	outcome, reason, _ := answer(t, threadRequest(t, "ThreadResolve", map[string]any{
		"ThreadID": "PRRT_1", "AuthorID": 4242, "MaxVisibility": "private"}), "thread-resolve")
	if outcome != "failed-before-send" || reason == "" {
		t.Fatalf("outcome %q, reason %q", outcome, reason)
	}
}
