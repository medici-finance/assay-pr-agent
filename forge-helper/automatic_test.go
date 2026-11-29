package main

import (
	"strings"
	"testing"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

func TestAutomaticContext(t *testing.T) {
	fixtures := []struct {
		name, forge, payload   string
		author, source, target int64
		draft                  *bool
	}{
		{"github", "github", `{"draft": false,"user":{"id":7,"type":"User"},"head":{"repo":{"id":31}},"base":{"repo":{"id":31}}}`, 7, 31, 31, boolValue(false)},
		{"github fork", "github", `{"draft": false,"user":{"id":7,"type":"User"},"head":{"repo":{"id":32}},"base":{"repo":{"id":31}}}`, 7, 32, 31, boolValue(false)},
		{"github bot", "github", `{"draft": false,"user":{"id":7,"type":"Bot"},"head":{"repo":{"id":31}},"base":{"repo":{"id":31}}}`, 0, 0, 0, boolValue(false)},
		{"gitlab", "gitlab", `{"draft": false,"author":{"id":7},"project_id":31,"source_project_id":31,"target_project_id":31}`, 7, 31, 31, boolValue(false)},
		{"gitlab draft", "gitlab", `{"draft": true,"author":{"id":7},"project_id":31,"source_project_id":31,"target_project_id":31}`, 7, 31, 31, boolValue(true)},
		{"gitlab bot", "gitlab", `{"draft": false,"author":{"id":7,"bot":true},"project_id":31,"source_project_id":31,"target_project_id":31}`, 0, 0, 0, boolValue(false)},
		{"gitlab missing", "gitlab", `{}`, 0, 0, 0, nil},
		{"oversized", "github", strings.Repeat(" ", maxCapturedResponse+1), 0, 0, 0, nil},
	}
	for _, test := range fixtures {
		t.Run(test.name, func(t *testing.T) {
			capture := forgeCapture{}
			_, _ = capture.Write([]byte(test.payload))
			result := capture.automaticContext(forgechange.Change{HeadSHA: "resolved"}, test.forge)
			if result.HeadSHA != "resolved" || result.AuthorID != test.author || result.SourceRepoID != test.source || result.TargetRepoID != test.target {
				t.Fatalf("unexpected automatic review context %#v", result)
			}
			if (result.Draft == nil) != (test.draft == nil) || (result.Draft != nil && *result.Draft != *test.draft) {
				t.Fatalf("unexpected draft visibility %#v", result.Draft)
			}
		})
	}
}

func boolValue(value bool) *bool {
	return &value
}
