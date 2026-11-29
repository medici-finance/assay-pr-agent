//go:build assay_inline_prefix

package main

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

func prefixedReviewRequest(t *testing.T, head string, receipts []string, prefixes map[int]string) []byte {
	t.Helper()
	var in request
	if err := json.Unmarshal(reviewRequest(head, receipts, filepath.Join(t.TempDir(), "audit.jsonl")), &in); err != nil {
		t.Fatal(err)
	}
	for i, prefix := range prefixes {
		in.Review.Comments[i].DisplayPrefix = prefix
	}
	input, err := json.Marshal(in)
	if err != nil {
		t.Fatal(err)
	}
	return input
}

func TestRatedInlineCommentReusesAnUnratedReceipt(t *testing.T) {
	head := strings.Repeat("a", 40)
	held := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "a.go", Line: 3, Body: "`first`"})
	var reviews []map[string]any
	githubInline(t, head, &reviews)
	out := decodeReview(t, prefixedReviewRequest(t, head, []string{held}, map[int]string{0: "[High] ", 1: "[Low] "}))
	if out.Error != "" || len(out.Outcomes) != 2 || len(reviews) != 1 {
		t.Fatalf("unexpected answer %+v or %d writes", out, len(reviews))
	}
	if first := out.Outcomes[0]; first.Result != forgechange.ResultPresent || first.Key != held {
		t.Fatalf("the legacy receipt was not reused: %+v", first)
	}
	second := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "b.go", Line: 5, Body: "`second`"})
	body := "[Low] `second`\n\n<!-- assay:inline-comment key=" + second + " head=" + head + " -->"
	comments := reviews[0]["comments"].([]any)
	if len(comments) != 1 || comments[0].(map[string]any)["body"] != body {
		t.Fatalf("unexpected review comments %v", comments)
	}
}

func TestRatedInlineCommentReusesAnUnratedForgeMarker(t *testing.T) {
	head := strings.Repeat("a", 40)
	key := forgechange.InlineCommentKey(head, forgechange.InlineComment{Path: "a.go", Line: 3, Body: "`first`"})
	marker := "<!-- assay:inline-comment key=" + key + " head=" + head + " -->"
	existing, err := json.Marshal(map[string]any{"id": 82, "user": map[string]any{"id": 4242}, "body": "`first`\n\n" + marker})
	if err != nil {
		t.Fatal(err)
	}
	var reviews []map[string]any
	githubInline(t, head, &reviews, string(existing))
	out := decodeReview(t, prefixedReviewRequest(t, head, nil, map[int]string{0: "[High] "}))
	if out.Error != "" || len(out.Outcomes) != 2 || len(reviews) != 1 {
		t.Fatalf("unexpected answer %+v or %d writes", out, len(reviews))
	}
	if first := out.Outcomes[0]; first.Result != forgechange.ResultPresent || first.Key != key || first.ForgeID != 82 {
		t.Fatalf("the legacy forge marker was not reused: %+v", first)
	}
}

func TestInlineCommentChecksTheDisplayPrefixWithTheSamePolicy(t *testing.T) {
	head := strings.Repeat("a", 40)
	var reviews []map[string]any
	githubInline(t, head, &reviews)
	out := decodeReview(t, prefixedReviewRequest(t, head, nil, map[int]string{0: "Contact owner@fixture.company "}))
	if !strings.Contains(out.Error, "pii.email") || len(out.Outcomes) != 0 || len(reviews) != 0 {
		t.Fatalf("the display prefix was not checked before publication: %+v, %d writes", out, len(reviews))
	}
}
