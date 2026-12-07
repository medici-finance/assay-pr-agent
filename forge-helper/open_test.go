package main

import (
	"encoding/json"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

func TestGitHubOpenChangesDoesNotQueryChecks(t *testing.T) {
	previous := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = previous })
	calls := 0
	http.DefaultTransport = testTransport(func(req *http.Request) (*http.Response, error) {
		calls++
		if req.Method != http.MethodPost || req.URL.String() != "https://api.github.com/graphql" {
			t.Fatalf("unexpected request: %s %s", req.Method, req.URL)
		}
		var request struct{ Query string }
		if err := json.NewDecoder(req.Body).Decode(&request); err != nil {
			t.Fatal(err)
		}
		response := `{"data":{"repository":{"pullRequests":{"pageInfo":{"hasNextPage":false},"nodes":[{"number":3,"headRefOid":"` +
			strings.Repeat("a", 40) + `"}]}}}}`
		if strings.Contains(request.Query, "statusCheckRollup") {
			response = `{"errors":[{"message":"Resource not accessible by integration"}]}`
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"application/json"}},
			Body: io.NopCloser(strings.NewReader(response)), Request: req}, nil
	})
	out := triageRun(t, "open", request{
		Forge: "github", ProjectURL: "https://github.com/org/repo", Repository: "org/repo", Token: "fixture",
	})
	if calls != 1 || !reflect.DeepEqual(out["numbers"], []any{float64(3)}) || out["capped"] != false {
		t.Fatalf("expected one complete listing, got %d requests and %v", calls, out)
	}
}
