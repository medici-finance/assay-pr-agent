package main

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"testing"

	"github.com/NandhaKishorM/laya/laya-go/schema"
)

func questions(t *testing.T, n int) schema.Questions {
	t.Helper()
	entries := make([]schema.Entry, n)
	for i := range entries {
		entries[i] = schema.Ask(fmt.Sprintf("q%d", i), schema.MustQuestion(schema.Noul("holds?")))
	}
	qs, err := schema.NewQuestions(entries...)
	if err != nil {
		t.Fatal(err)
	}
	return qs
}

func TestPredictInChunksMergesInOrder(t *testing.T) {
	var passes [][]string
	predict := func(_ context.Context, qs schema.Questions) (schema.Prediction, error) {
		passes = append(passes, qs.IDs())
		var p schema.Prediction
		for _, id := range qs.IDs() {
			p.Answers = append(p.Answers, schema.Answered{ID: id, Answer: &schema.NoulAnswer{Noul: 0.5}})
		}
		p.Usage = schema.Usage{InputTokens: 10 * qs.Len(), StateTokens: 600, StateTokensDropped: 100 * len(passes),
			Truncated: true, TruncatedQuestions: qs.IDs()}
		return p, nil
	}
	pred, err := predictInChunks(context.Background(), questions(t, 5), 2, predict)
	if err != nil {
		t.Fatal(err)
	}
	if want := [][]string{{"q0", "q1"}, {"q2", "q3"}, {"q4"}}; !reflect.DeepEqual(passes, want) {
		t.Errorf("passes %v, want %v", passes, want)
	}
	var ids []string
	for _, a := range pred.Answers {
		ids = append(ids, a.ID)
	}
	u := pred.Usage
	if !reflect.DeepEqual(ids, []string{"q0", "q1", "q2", "q3", "q4"}) ||
		u.InputTokens != 50 || u.StateTokens != 600 || u.StateTokensDropped != 300 || !u.Truncated ||
		len(u.TruncatedQuestions) != 5 {
		t.Errorf("merged prediction: %v %+v", ids, u)
	}
}

func TestPredictInChunksSinglePassAndErrors(t *testing.T) {
	calls := 0
	ok := func(_ context.Context, qs schema.Questions) (schema.Prediction, error) {
		calls++
		return schema.Prediction{}, nil
	}
	if _, err := predictInChunks(context.Background(), questions(t, 4), 4, ok); err != nil || calls != 1 {
		t.Errorf("4 questions at 4 per pass: %d passes, err %v", calls, err)
	}
	boom := errors.New("boom")
	calls = 0
	fail := func(_ context.Context, qs schema.Questions) (schema.Prediction, error) {
		calls++
		return schema.Prediction{}, boom
	}
	if _, err := predictInChunks(context.Background(), questions(t, 6), 2, fail); !errors.Is(err, boom) || calls != 1 {
		t.Errorf("a failed pass must stop the request: %d passes, err %v", calls, err)
	}
}
