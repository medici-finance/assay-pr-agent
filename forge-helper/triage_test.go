package main

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
)

// triageForge answers the read-only requests review-triage makes and fails the test on any other,
// so a write or an unexpected read cannot pass unnoticed.
func triageForge(t *testing.T, routes map[string]string) *int {
	t.Helper()
	calls := 0
	defaultTransport := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = defaultTransport })
	http.DefaultTransport = testTransport(func(req *http.Request) (*http.Response, error) {
		calls++
		status := 200
		body, ok := routes[req.URL.EscapedPath()]
		if req.Method != http.MethodGet {
			t.Errorf("review-triage sent a %s request to %s", req.Method, req.URL)
			status, body = 405, `{}`
		} else if !ok {
			t.Errorf("unexpected request to %s", req.URL)
			status, body = 404, `{}`
		}
		return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}},
			Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})
	return &calls
}

func triageRun(t *testing.T, verb string, in request) map[string]any {
	t.Helper()
	value, err := execute(verb, in)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	var out map[string]any
	if err := json.Unmarshal(encoded, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

const ghStamp = `"created_at":"2026-11-01T00:00:00Z","updated_at":"2026-11-02T00:00:00Z"`

func TestTriageIssuesUpdatedListsIssuesOnlyOnGitHub(t *testing.T) {
	triageForge(t, map[string]string{
		"/repos/org/repo/issues": `[` +
			`{"number":5,"state":"open","title":"Open issue","body":"Fixes nothing","user":{"id":1,"login":"a","type":"User"},` + ghStamp + `},` +
			`{"number":6,"state":"closed","title":"A pull request","body":"","user":{"id":1,"login":"a","type":"User"},` + ghStamp + `,"pull_request":{"url":"x"}}]`,
	})
	out := triageRun(t, "issues-updated", request{Forge: "github", ProjectURL: "https://github.com/org/repo", Repository: "org/repo", Token: "fixture"})
	records, _ := out["records"].([]any)
	if len(records) != 1 || out["incomplete"] != false {
		t.Fatalf("expected one issue and a complete listing, got %v", out)
	}
	row := records[0].(map[string]any)
	if row["number"] != float64(5) || row["title"] != "Open issue" || row["body"] != "Fixes nothing" || row["state"] != "open" {
		t.Fatalf("unexpected issue record %v", row)
	}
}

func TestTriageChangesUpdatedReportsMergedOnGitHub(t *testing.T) {
	sha := strings.Repeat("a", 40)
	triageForge(t, map[string]string{
		"/repos/org/repo/pulls": `[{"number":9,"state":"closed","title":"Deliver it","body":"Closes #5",` +
			`"user":{"id":1,"login":"a","type":"User"},` + ghStamp + `,"merged_at":"2026-11-03T00:00:00Z",` +
			`"head":{"sha":"` + sha + `","ref":"f"},"base":{"sha":"` + sha + `","ref":"main","repo":{"full_name":"org/repo"}}}]`,
	})
	out := triageRun(t, "changes-updated", request{Forge: "github", ProjectURL: "https://github.com/org/repo", Repository: "org/repo", Token: "fixture"})
	records, _ := out["records"].([]any)
	if len(records) != 1 {
		t.Fatalf("expected one change, got %v", out)
	}
	row := records[0].(map[string]any)
	if row["number"] != float64(9) || row["state"] != "merged" || row["mergedAt"] != "2026-11-03T00:00:00Z" || row["body"] != "Closes #5" ||
		row["base"] != "main" {
		t.Fatalf("unexpected change record %v", row)
	}
}

func TestTriageIssuesReadsConfidentialOnGitLabAndRefusesPerNumber(t *testing.T) {
	triageForge(t, map[string]string{
		"/api/v4/projects/org%2Frepo/issues/3": `{"id":103,"iid":3,"state":"opened","title":"Secret","description":"hidden",` +
			`"confidential":true,"author":{"id":1,"username":"a"},"created_at":"2026-11-01T00:00:00Z","updated_at":"2026-11-02T00:00:00Z",` +
			`"web_url":"https://gitlab.example/org/repo/-/issues/3"}`,
		"/api/v4/users/1": `{"id":1,"username":"a","bot":false}`,
	})
	out := triageRun(t, "issues", request{Forge: "gitlab", ProjectURL: "https://gitlab.example/org/repo", Repository: "org/repo",
		Token: "fixture", Numbers: []int{3, 0}})
	items, _ := out["items"].([]any)
	refused, _ := out["refused"].([]any)
	if len(items) != 1 || len(refused) != 1 {
		t.Fatalf("expected one issue and one refused number, got %v", out)
	}
	if row := items[0].(map[string]any); row["number"] != float64(3) || row["confidential"] != true {
		t.Fatalf("unexpected issue %v", row)
	}
	if row := refused[0].(map[string]any); row["number"] != float64(0) {
		t.Fatalf("unexpected refusal %v", row)
	}
}

func TestTriageListingsTakeNoNumbers(t *testing.T) {
	for _, verb := range []string{"issues-updated", "changes-updated"} {
		if _, err := execute(verb, request{Forge: "github", ProjectURL: "https://github.com/org/repo", Repository: "org/repo",
			Token: "fixture", Numbers: []int{1}}); err == nil {
			t.Fatalf("%s accepted change numbers", verb)
		}
	}
	if _, err := execute("issues", request{Forge: "github", ProjectURL: "https://github.com/org/repo", Repository: "org/repo",
		Token: "fixture"}); err == nil {
		t.Fatal("issues accepted no numbers")
	}
}
