package main

import (
	"context"

	"github.com/NandhaKishorM/laya/laya-go/schema"
)

// predictInChunks asks qs in groups of at most perPass questions, one forward pass each, and
// merges the results. laya puts one row per question in a single batch, and ONNX Runtime's CPU
// arena keeps its peak allocation, so the group size bounds the resident memory: measured on the
// English checkpoint, 16 full-length rows in one pass took the process to about 4 GiB.
func predictInChunks(ctx context.Context, qs schema.Questions, perPass int,
	predict func(context.Context, schema.Questions) (schema.Prediction, error)) (schema.Prediction, error) {
	if perPass <= 0 || qs.Len() <= perPass {
		return predict(ctx, qs)
	}
	var out schema.Prediction
	out.Usage.TruncatedQuestions = []string{}
	for start := 0; start < qs.Len(); start += perPass {
		end := min(start+perPass, qs.Len())
		entries := make([]schema.Entry, 0, end-start)
		for i := start; i < end; i++ {
			entries = append(entries, qs.At(i))
		}
		sub, err := schema.NewQuestions(entries...)
		if err != nil {
			return schema.Prediction{}, err
		}
		pred, err := predict(ctx, sub)
		if err != nil {
			return schema.Prediction{}, err
		}
		out.Model = pred.Model
		out.Answers = append(out.Answers, pred.Answers...)
		u := pred.Usage
		out.Usage.InputTokens += u.InputTokens
		out.Usage.StateTokens = u.StateTokens // the same state each time
		out.Usage.StateTokensDropped = max(out.Usage.StateTokensDropped, u.StateTokensDropped)
		out.Usage.Truncated = out.Usage.Truncated || u.Truncated
		out.Usage.TruncatedQuestions = append(out.Usage.TruncatedQuestions, u.TruncatedQuestions...)
	}
	return out, nil
}
