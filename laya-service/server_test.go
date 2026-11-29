package main

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/NandhaKishorM/laya/laya-go/schema"
)

// stub answers every question with fixed probabilities; it never loads a model.
type stub struct {
	calls     int
	got       schema.Questions
	state     string
	err       error
	block     chan struct{}
	ignoreCtx bool
	entered   chan struct{}
	choice    []float64
	usage     schema.Usage
}

func (s *stub) Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error) {
	s.calls++
	s.got, s.state = qs, state
	if s.entered != nil {
		s.entered <- struct{}{}
	}
	if s.block != nil {
		if s.ignoreCtx {
			<-s.block
		} else {
			select {
			case <-s.block:
			case <-ctx.Done():
				return schema.Prediction{}, ctx.Err()
			}
		}
	}
	if s.err != nil {
		return schema.Prediction{}, s.err
	}
	var answers schema.Answers
	for i := 0; i < qs.Len(); i++ {
		e := qs.At(i)
		var a schema.Answer
		switch e.Question.Type() {
		case schema.TypeChoice:
			ps := s.choice
			if ps == nil {
				ps = uniform(e.Question.NumOptions())
			}
			pick := 0
			for i, p := range ps {
				if p > ps[pick] {
					pick = i
				}
			}
			a = &schema.ChoiceAnswer{Choice: e.Question.AnswerLabels()[pick], Probabilities: probs(e.Question, ps),
				Common: schema.Common{AnswerConfidence: 0.7, Confidence: 0.4}}
		case schema.TypeScore:
			n := e.Question.NumOptions()
			ps := make([]float64, n)
			ps[n-1] = 1
			a = &schema.ScoreAnswer{Score: float64(n - 1), Probabilities: probs(e.Question, ps)}
		case schema.TypeNoul:
			a = &schema.NoulAnswer{Noul: 0.8123, Common: schema.Common{AnswerConfidence: 0.8123, Confidence: 0.8123}}
		}
		answers = append(answers, schema.Answered{ID: e.ID, Answer: a})
	}
	return schema.Prediction{Model: "stub", Answers: answers, Usage: s.usage}, nil
}

func uniform(n int) []float64 {
	ps := make([]float64, n)
	for i := range ps {
		ps[i] = 1 / float64(n)
	}
	return ps
}

func probs(q schema.Question, ps []float64) schema.Probabilities {
	labels := q.AnswerLabels()
	out := make(schema.Probabilities, len(ps))
	for i := range ps {
		var l schema.Label
		if i < len(labels) {
			l = labels[i]
		} else {
			l = schema.Text(string(rune('0' + i)))
		}
		out[i] = schema.Probability{Label: l, P: ps[i]}
	}
	return out
}

var testModel = ResponseModel{Name: "convaiinnovations/laya", Revision: "test"}

func newTestServer(c Classifier, lim Limits) *Server {
	s := NewServer(lim, 2*time.Second, 1, 4, testModel)
	s.logf = func(string, ...any) {}
	if c != nil {
		s.SetClassifier(c)
	}
	return s
}

func post(t *testing.T, h http.Handler, body string) *httptest.ResponseRecorder {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/classify", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

const severityRequest = `{"state": "Unchecked error from os.Remove in cleanup()",
 "questions": [{"id": "severity", "type": "choice", "instructions": "How severe is this review finding?",
   "options": ["nit", "low", "medium", "high"], "descriptions": {"nit": "style only"}}]}`

func TestHealthAndReadiness(t *testing.T) {
	s := newTestServer(nil, DefaultLimits)
	h := s.Handler()
	for _, tc := range []struct {
		path string
		want int
	}{{"/healthz", 200}, {"/readyz", 503}} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, tc.path, nil))
		if w.Code != tc.want {
			t.Errorf("%s before load: got %d, want %d", tc.path, w.Code, tc.want)
		}
	}
	if w := post(t, h, severityRequest); w.Code != 503 || w.Header().Get("Retry-After") == "" {
		t.Errorf("classify before load: got %d (Retry-After %q), want 503 with Retry-After", w.Code, w.Header().Get("Retry-After"))
	}
	s.SetClassifier(&stub{})
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != 200 {
		t.Errorf("/readyz after load: got %d, want 200", w.Code)
	}
}

func TestMethodsAndRoutes(t *testing.T) {
	h := newTestServer(&stub{}, DefaultLimits).Handler()
	for _, tc := range []struct {
		method, path string
		want         int
	}{
		{http.MethodGet, "/v1/classify", 405},
		{http.MethodPost, "/healthz", 405},
		{http.MethodGet, "/v1/systemone", 404},
	} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(tc.method, tc.path, nil))
		if w.Code != tc.want {
			t.Errorf("%s %s: got %d, want %d", tc.method, tc.path, w.Code, tc.want)
		}
	}
}

func TestClassifyChoice(t *testing.T) {
	st := &stub{choice: []float64{0.05, 0.15, 0.6, 0.2}, usage: schema.Usage{InputTokens: 40, StateTokens: 12}}
	h := newTestServer(st, DefaultLimits).Handler()
	w := post(t, h, severityRequest)
	if w.Code != 200 {
		t.Fatalf("got %d: %s", w.Code, w.Body)
	}
	if !strings.Contains(w.Body.String(), `"probabilities":{"nit":0.05,"low":0.15,"medium":0.6,"high":0.2}`) {
		t.Errorf("probabilities are not in option order: %s", w.Body)
	}
	var resp ClassifyResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if len(resp.Answers) != 1 || resp.Answers[0].Answer != "medium" || resp.Answers[0].ID != "severity" {
		t.Fatalf("unexpected answers: %+v", resp.Answers)
	}
	if resp.Answers[0].AnswerConfidence != 0.7 || resp.Usage.InputTokens != 40 || resp.Model != testModel {
		t.Errorf("unexpected response: %+v", resp)
	}
	if resp.Usage.TruncatedQuestions == nil {
		t.Errorf("truncated_questions must be a list, not null")
	}
	if st.state != "Unchecked error from os.Remove in cleanup()" {
		t.Errorf("state not passed through: %q", st.state)
	}
	q, ok := st.got.Get("severity")
	if !ok || q.Type() != schema.TypeChoice || q.NumOptions() != 4 {
		t.Fatalf("question not passed through: %+v", st.got)
	}
	if got := q.RenderedOptions(); got[0] != "nit: style only" || got[1] != "low" {
		t.Errorf("descriptions not rendered as laya criteria: %q", got)
	}
}

func TestClassifyYesNoAndScore(t *testing.T) {
	st := &stub{}
	h := newTestServer(st, DefaultLimits).Handler()
	w := post(t, h, `{"state": "x := y", "questions": [
	  {"id": "real", "type": "yesno", "instructions": "Is this a real defect?"},
	  {"id": "named", "type": "yesno", "instructions": "Is it a bug?", "options": ["bug", "fine"], "descriptions": {"bug": "it fails at runtime"}},
	  {"id": "risk", "type": "score", "instructions": "How risky?", "options": ["none", "some", "much"]}]}`)
	if w.Code != 200 {
		t.Fatalf("got %d: %s", w.Code, w.Body)
	}
	var resp ClassifyResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if len(resp.Answers) != 3 {
		t.Fatalf("got %d answers", len(resp.Answers))
	}
	if !strings.Contains(w.Body.String(), `"probabilities":{"yes":0.8123,"no":0.1877}`) {
		t.Errorf("yesno probabilities: %s", w.Body)
	}
	if a := resp.Answers[1]; a.Answer != "bug" || !strings.Contains(w.Body.String(), `{"bug":0.8123,"fine":0.1877}`) {
		t.Errorf("custom yesno labels: %+v %s", a, w.Body)
	}
	if q, _ := st.got.Get("named"); q.RenderedOptions()[1] != "true: it fails at runtime" {
		t.Errorf("yes-description not on the true side: %q", q.RenderedOptions())
	}
	a := resp.Answers[2]
	if a.Answer != "much" || a.Score == nil || *a.Score != 2 {
		t.Errorf("score answer: %+v", a)
	}
	var raw struct{ Answers []map[string]any }
	if err := json.Unmarshal(w.Body.Bytes(), &raw); err != nil {
		t.Fatal(err)
	}
	if _, ok := raw.Answers[0]["score"]; ok {
		t.Errorf("score key written on a yesno answer: %s", w.Body)
	}
}

func TestClassifyRejectsBadRequests(t *testing.T) {
	lim := DefaultLimits
	lim.MaxQuestions = 2
	lim.MaxOptions = 3
	lim.MaxStateBytes = 32
	lim.MaxBodyBytes = 1024
	q := func(body string) string {
		return `{"state": "s", "questions": [` + body + `]}`
	}
	choice := `{"id": "a", "type": "choice", "instructions": "i", "options": ["x", "y"]}`
	cases := []struct {
		name string
		body string
		want int
	}{
		{"not json", `{`, 400},
		{"trailing data", q(choice) + `{}`, 400},
		{"unknown field", `{"state": "s", "questions": [], "model": "x"}`, 400},
		{"missing state", `{"questions": [` + choice + `]}`, 400},
		{"blank state", `{"state": "  ", "questions": [` + choice + `]}`, 400},
		{"state not a string", `{"state": {"a": 1}, "questions": [` + choice + `]}`, 400},
		{"oversize state", `{"state": "` + strings.Repeat("a", 33) + `", "questions": [` + choice + `]}`, 413},
		{"oversize body", `{"state": "s", "questions": [` + choice + `], "pad": "` + strings.Repeat("a", 1100) + `"}`, 413},
		{"no questions", `{"state": "s", "questions": []}`, 400},
		{"too many questions", q(choice + "," + strings.Replace(choice, `"a"`, `"b"`, 1) + "," + strings.Replace(choice, `"a"`, `"c"`, 1)), 413},
		{"duplicate id", q(choice + "," + choice), 400},
		{"bad id", q(strings.Replace(choice, `"a"`, `"a b"`, 1)), 400},
		{"missing type", q(`{"id": "a", "instructions": "i", "options": ["x", "y"]}`), 400},
		{"unknown type", q(`{"id": "a", "type": "noul", "instructions": "i"}`), 400},
		{"missing instructions", q(`{"id": "a", "type": "choice", "options": ["x", "y"]}`), 400},
		{"one option", q(`{"id": "a", "type": "choice", "instructions": "i", "options": ["x"]}`), 400},
		{"too many options", q(`{"id": "a", "type": "choice", "instructions": "i", "options": ["w", "x", "y", "z"]}`), 400},
		{"duplicate option", q(`{"id": "a", "type": "score", "instructions": "i", "options": ["x", "x"]}`), 400},
		{"blank option", q(`{"id": "a", "type": "choice", "instructions": "i", "options": ["x", " "]}`), 400},
		{"description of unknown option", q(`{"id": "a", "type": "choice", "instructions": "i", "options": ["x", "y"], "descriptions": {"z": "d"}}`), 400},
		{"score descriptions", q(`{"id": "a", "type": "score", "instructions": "i", "options": ["x", "y"], "descriptions": {"x": "d"}}`), 400},
		{"yesno with one label", q(`{"id": "a", "type": "yesno", "instructions": "i", "options": ["y"]}`), 400},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			st := &stub{}
			w := post(t, newTestServer(st, lim).Handler(), tc.body)
			if w.Code != tc.want {
				t.Fatalf("got %d, want %d: %s", w.Code, tc.want, w.Body)
			}
			var e map[string]string
			if err := json.Unmarshal(w.Body.Bytes(), &e); err != nil || e["error"] == "" {
				t.Errorf("no error message: %s", w.Body)
			}
			if st.calls != 0 {
				t.Errorf("model called for a refused request")
			}
		})
	}
}

func TestClassifyRequiresJSONContentType(t *testing.T) {
	h := newTestServer(&stub{}, DefaultLimits).Handler()
	r := httptest.NewRequest(http.MethodPost, "/v1/classify", strings.NewReader(severityRequest))
	r.Header.Set("Content-Type", "text/plain")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 415 {
		t.Errorf("got %d, want 415", w.Code)
	}
}

func TestClassifyRejectsDeclaredOversizeBody(t *testing.T) {
	lim := DefaultLimits
	lim.MaxBodyBytes = 100
	st := &stub{}
	h := newTestServer(st, lim).Handler()
	r := httptest.NewRequest(http.MethodPost, "/v1/classify", strings.NewReader(severityRequest))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 413 || st.calls != 0 {
		t.Errorf("got %d (calls %d), want 413 without a model call", w.Code, st.calls)
	}
}

func TestClassifyBusy(t *testing.T) {
	st := &stub{block: make(chan struct{}), entered: make(chan struct{}, 2), ignoreCtx: true}
	s := newTestServer(st, DefaultLimits)
	s.timeout = 100 * time.Millisecond
	h := s.Handler()
	first := make(chan *httptest.ResponseRecorder)
	go func() { first <- post(t, h, severityRequest) }()
	<-st.entered // the first request holds the only slot until block closes
	if w := post(t, h, severityRequest); w.Code != 503 || w.Header().Get("Retry-After") == "" {
		t.Errorf("second request while busy: got %d, want 503 with Retry-After", w.Code)
	}
	close(st.block)
	<-first
	if w := post(t, h, severityRequest); w.Code != 200 {
		t.Errorf("request after the slot was freed: got %d", w.Code)
	}
}

func TestClassifyTimeout(t *testing.T) {
	st := &stub{block: make(chan struct{})}
	s := newTestServer(st, DefaultLimits)
	s.timeout = 50 * time.Millisecond
	h := s.Handler()
	if w := post(t, h, severityRequest); w.Code != 504 {
		t.Errorf("inference past the timeout: got %d, want 504", w.Code)
	}
	close(st.block)
	if w := post(t, h, severityRequest); w.Code != 200 {
		t.Errorf("the slot was not released after a timeout: got %d", w.Code)
	}
}

func TestClassifyModelErrors(t *testing.T) {
	st := &stub{err: errors.New("onnx: boom /secret/path")}
	w := post(t, newTestServer(st, DefaultLimits).Handler(), severityRequest)
	if w.Code != 500 || strings.Contains(w.Body.String(), "secret") {
		t.Errorf("got %d %s, want 500 without internal detail", w.Code, w.Body)
	}
	st = &stub{err: &schema.QuestionError{ID: "severity", Reason: "too long"}}
	if w := post(t, newTestServer(st, DefaultLimits).Handler(), severityRequest); w.Code != 400 {
		t.Errorf("question refused by laya: got %d, want 400", w.Code)
	}
}

func TestBuildResponseRejectsMismatchedAnswers(t *testing.T) {
	req, err := validate(&ClassifyRequest{State: ptr("s"), Questions: []RequestQuestion{
		{ID: "a", Type: typeChoice, Instructions: "i", Options: []string{"x", "y"}},
	}}, DefaultLimits)
	if err != nil {
		t.Fatal(err)
	}
	for name, pred := range map[string]schema.Prediction{
		"missing":   {},
		"wrong n":   {Answers: schema.Answers{{ID: "a", Answer: &schema.ChoiceAnswer{Probabilities: schema.Probabilities{{P: 1}}}}}},
		"wrong typ": {Answers: schema.Answers{{ID: "a", Answer: &schema.NoulAnswer{Noul: 0.5}}}},
	} {
		if _, err := buildResponse(req, pred, testModel, nil); err == nil {
			t.Errorf("%s: no error", name)
		}
	}
}

func TestLoadConfig(t *testing.T) {
	t.Setenv("LAYA_MAX_QUESTIONS", "4")
	t.Setenv("LAYA_REQUEST_TIMEOUT_SECONDS", "7")
	c, err := loadConfig()
	if err != nil {
		t.Fatal(err)
	}
	if c.limits.MaxQuestions != 4 || c.timeout != 7*time.Second || c.addr != ":8080" || c.concurrent != 1 {
		t.Errorf("unexpected config: %+v", c)
	}
	for _, bad := range []struct{ k, v string }{
		{"LAYA_MAX_QUESTIONS", "0"}, {"LAYA_THREADS", "-1"}, {"LAYA_MAX_OPTIONS", "1"},
		{"LAYA_MAX_CONCURRENT", "x"}, {"LAYA_MAX_STATE_BYTES", "999999999"},
	} {
		t.Run(bad.k+"="+bad.v, func(t *testing.T) {
			t.Setenv(bad.k, bad.v)
			if _, err := loadConfig(); err == nil {
				t.Errorf("accepted")
			}
		})
	}
}

func ptr(s string) *string { return &s }

type panicking struct{ calls int }

func (p *panicking) Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error) {
	p.calls++
	if p.calls == 1 {
		panic("boom")
	}
	return (&stub{}).Predict(ctx, state, qs)
}

func TestPanicReleasesTheSlot(t *testing.T) {
	s := newTestServer(&panicking{}, DefaultLimits)
	s.timeout = 200 * time.Millisecond
	h := s.Handler()
	func() {
		defer func() { _ = recover() }() // net/http recovers a handler panic the same way
		post(t, h, severityRequest)
	}()
	if w := post(t, h, severityRequest); w.Code != 200 {
		t.Errorf("request after a panic: got %d, want 200 (slot not released)", w.Code)
	}
}

func TestDrainFailsReadiness(t *testing.T) {
	s := newTestServer(&stub{}, DefaultLimits)
	s.Drain()
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != 503 {
		t.Errorf("/readyz while draining: got %d, want 503", w.Code)
	}
}

func TestQueuedRequestGetsAWholeInferenceBudget(t *testing.T) {
	// The first request holds the slot for 3 s of a 5 s timeout; the second waits that long and
	// must then still get its own 5 s, which a 2.5 s pass fits in. Wait + pass exceeds one
	// budget, and each phase keeps 2 s or more of margin for a slow builder.
	gate := make(chan struct{})
	st := &slow{first: gate, pass: 2500 * time.Millisecond, in: make(chan struct{}, 1)}
	s := newTestServer(st, DefaultLimits)
	s.timeout = 5 * time.Second
	h := s.Handler()
	first := make(chan int)
	go func() { first <- post(t, h, severityRequest).Code }()
	<-st.entered()
	second := make(chan int)
	go func() { second <- post(t, h, severityRequest).Code }()
	time.Sleep(3 * time.Second) // most of the second request's slot wait
	close(gate)
	if code := <-first; code != 200 {
		t.Errorf("first: got %d", code)
	}
	if code := <-second; code != 200 {
		t.Errorf("queued request: got %d, want 200 (inference budget consumed by the wait)", code)
	}
}

// slow blocks its first call on first, then takes pass per call, honouring ctx.
type slow struct {
	first chan struct{}
	pass  time.Duration
	in    chan struct{}
	calls int
}

func (s *slow) entered() chan struct{} { return s.in }

func (s *slow) Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error) {
	s.calls++
	if s.calls == 1 {
		s.entered() <- struct{}{}
		<-s.first
	} else {
		select {
		case <-time.After(s.pass):
		case <-ctx.Done():
			return schema.Prediction{}, ctx.Err()
		}
	}
	return (&stub{}).Predict(ctx, state, qs)
}

func TestBuildResponseRejectsReorderedProbabilities(t *testing.T) {
	req, err := validate(&ClassifyRequest{State: ptr("s"), Questions: []RequestQuestion{
		{ID: "a", Type: typeChoice, Instructions: "i", Options: []string{"x", "y"}},
	}}, DefaultLimits)
	if err != nil {
		t.Fatal(err)
	}
	swapped := schema.Probabilities{{Label: schema.Text("y"), P: 0.9}, {Label: schema.Text("x"), P: 0.1}}
	pred := schema.Prediction{Answers: schema.Answers{{ID: "a", Answer: &schema.ChoiceAnswer{Probabilities: swapped}}}}
	if _, err := buildResponse(req, pred, testModel, nil); err == nil {
		t.Error("probabilities in another order than the options were accepted")
	}
}

func TestChoiceAnswerIsLayasPick(t *testing.T) {
	req, err := validate(&ClassifyRequest{State: ptr("s"), Questions: []RequestQuestion{
		{ID: "a", Type: typeChoice, Instructions: "i", Options: []string{"x", "y"}},
	}}, DefaultLimits)
	if err != nil {
		t.Fatal(err)
	}
	tied := schema.Probabilities{{Label: schema.Text("x"), P: 0.5}, {Label: schema.Text("y"), P: 0.5}}
	pred := schema.Prediction{Answers: schema.Answers{{ID: "a", Answer: &schema.ChoiceAnswer{Choice: schema.Text("y"), Probabilities: tied}}}}
	resp, err := buildResponse(req, pred, testModel, nil)
	if err != nil || resp.Answers[0].Answer != "y" {
		t.Errorf("tie after rounding: got %+v, %v; want laya's pick y", resp, err)
	}
}

func TestUnencodableResponseIsA500(t *testing.T) {
	w := httptest.NewRecorder()
	writeJSON(w, http.StatusOK, map[string]float64{"x": math.NaN()})
	if w.Code != 500 || !strings.Contains(w.Body.String(), "error") {
		t.Errorf("got %d %q, want 500 with an error body", w.Code, w.Body)
	}
}
