package main

import (
	"context"
	"errors"
	"time"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

// The read-only operations behind review-triage. None of them writes to the forge.

// maxTriageBody bounds each listed title and body passed back to the agent. The listing walk
// itself is bounded by the library (pages and bytes) and reports when it stopped early.
const maxTriageBody = 64 << 10

type triageRecord struct {
	Number   int    `json:"number"`
	Title    string `json:"title"`
	Body     string `json:"body"`
	State    string `json:"state"`
	MergedAt string `json:"mergedAt,omitempty"`
	// Base is a change's target branch: a change closes an issue only when it merges into the default branch.
	Base string `json:"base,omitempty"`
}

type triageListing struct {
	Records     []triageRecord `json:"records"`
	Incomplete  bool           `json:"incomplete"`
	LimitReason string         `json:"limitReason,omitempty"`
}

type triageIssues struct {
	Items   []forgechange.Issue `json:"items"`
	Refused []triageRefusal     `json:"refused"`
}

type triageRefusal struct {
	Number int    `json:"number"`
	Reason string `json:"reason"`
}

func stamp(t time.Time) string {
	if t.IsZero() {
		return ""
	}
	return t.UTC().Format(time.RFC3339)
}

func triage(verb string, client *forgechange.Client, numbers []int) (any, error) {
	if verb == "issues" {
		if len(numbers) == 0 {
			return nil, errors.New("expected issue numbers")
		}
		out := triageIssues{Items: []forgechange.Issue{}, Refused: []triageRefusal{}}
		for _, n := range numbers {
			issue, err := client.Issue(n)
			if err != nil {
				out.Refused = append(out.Refused, triageRefusal{n, err.Error()})
				continue
			}
			issue.Title, issue.Body = boundedText(issue.Title, maxTriageBody), boundedText(issue.Body, maxTriageBody)
			out.Items = append(out.Items, issue)
		}
		return out, nil
	}
	if len(numbers) != 0 {
		return nil, errors.New("a listing takes no numbers")
	}
	ctx := context.Background()
	out := triageListing{Records: []triageRecord{}}
	if verb == "issues-updated" {
		read, err := client.IssuesUpdatedSince(ctx, forgechange.UpdateQuery{})
		if err != nil {
			return nil, err
		}
		for _, r := range read.Records {
			out.Records = append(out.Records, triageRecord{Number: r.Number, Title: boundedText(r.Title, maxTriageBody),
				Body: boundedText(r.Body, maxTriageBody), State: r.State})
		}
		out.Incomplete, out.LimitReason = read.Incomplete, read.LimitReason
		return out, nil
	}
	read, err := client.ChangesUpdatedSince(ctx, forgechange.UpdateQuery{})
	if err != nil {
		return nil, err
	}
	for _, r := range read.Records {
		out.Records = append(out.Records, triageRecord{Number: r.Number, Title: boundedText(r.Title, maxTriageBody),
			Body: boundedText(r.Body, maxTriageBody), State: r.State, MergedAt: stamp(r.MergedAt),
			Base: r.BaseBranch})
	}
	out.Incomplete, out.LimitReason = read.Incomplete, read.LimitReason
	return out, nil
}
