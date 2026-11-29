package main

import (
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

// publishReviewComments places the review's comments through the library's guarded,
// audited write. A comment whose key the caller lists in receipts is one it recorded
// as posted at this head; the library reports it already present without a write.
func publishReviewComments(client *forgechange.Client, review forgechange.InlineReview, receipts []string,
	audit *[]forgechange.AuditRecord) reviewComments {
	review.Comments = slices.Clone(review.Comments)
	for i, comment := range review.Comments {
		review.Comments[i].AlreadyPosted = slices.Contains(receipts, forgechange.InlineCommentKey(review.Head, comment))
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
	return out
}
