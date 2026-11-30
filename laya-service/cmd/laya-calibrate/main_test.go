package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

const questionsJSON = `[{"id": "real", "type": "choice",
  "instructions": "What kind of code review finding is this?",
  "options": ["real", "nit"], "descriptions": {"real": "changes behaviour", "nit": "style only"}}]`

// fakeLaya answers /v1/classify for the "real" question from a table of text -> p(real), as
// laya-service shapes its response. hook, when set, may answer a request itself.
type fakeLaya struct {
	mu       sync.Mutex
	pReal    map[string]float64
	calls    atomic.Int64
	inFlight atomic.Int64
	maxIn    atomic.Int64
	revision func(n int64) string
	hook     func(w http.ResponseWriter, n int64) bool
	ignore   bool // report calibrated: true, as a service without calibrate:false would
	// tiesToNit answers "nit" at p = 0.5, as laya can when the rounded probabilities tie.
	tiesToNit bool
	// firstBias is added to the probability of whichever option is listed first: laya's
	// first-option bias, which asking both orders and averaging cancels.
	firstBias float64
	asked     atomic.Int64 // questions asked, over all requests
}

func (f *fakeLaya) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	n := f.calls.Add(1)
	in := f.inFlight.Add(1)
	defer f.inFlight.Add(-1)
	for {
		m := f.maxIn.Load()
		if in <= m || f.maxIn.CompareAndSwap(m, in) {
			break
		}
	}
	time.Sleep(time.Millisecond)
	if f.hook != nil && f.hook(w, n) {
		return
	}
	var req struct {
		State     string                     `json:"state"`
		Questions []calibration.QuestionSpec `json:"questions"`
		Calibrate *bool                      `json:"calibrate"`
	}
	if r.URL.Path != "/v1/classify" || r.Header.Get("Content-Type") != "application/json" {
		http.Error(w, "bad route", 404)
		return
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Calibrate == nil || *req.Calibrate {
		w.WriteHeader(400)
		fmt.Fprint(w, `{"error":"calibrate must be false"}`)
		return
	}
	f.mu.Lock()
	p, ok := f.pReal[req.State]
	f.mu.Unlock()
	if !ok || len(req.Questions) == 0 {
		w.WriteHeader(400)
		fmt.Fprint(w, `{"error":"unknown state"}`)
		return
	}
	f.asked.Add(int64(len(req.Questions)))
	rev := "rev-1"
	if f.revision != nil {
		rev = f.revision(n)
	}
	var answers []string
	for _, q := range req.Questions {
		// p is for "real" when the question has it, else for the alphabetically first label.
		target := "real"
		if !slices.Contains(q.Options, target) {
			target = slices.Min(q.Options)
		}
		other := q.Options[0]
		if other == target {
			other = q.Options[1]
		}
		pt := p
		if q.Options[0] == target {
			pt += f.firstBias
		} else {
			pt -= f.firstBias
		}
		pt = math.Round(math.Min(1, math.Max(0, pt))*1e4) / 1e4
		probs := map[string]float64{target: pt, other: math.Round((1-pt)*1e4) / 1e4}
		answer := target
		if pt < 0.5 || (pt == 0.5 && f.tiesToNit) {
			answer = other
		}
		var ps []string
		for _, l := range q.Options {
			ps = append(ps, fmt.Sprintf("%q:%v", l, probs[l]))
		}
		answers = append(answers, fmt.Sprintf(`{"id":%q,"type":"choice","answer":%q,"probabilities":{%s},"calibrated":%t}`,
			q.ID, answer, strings.Join(ps, ","), f.ignore))
	}
	fmt.Fprintf(w, `{"answers":[%s],"usage":{},"model":{"name":"convaiinnovations/laya","revision":%q},"calibrated":%t}`,
		strings.Join(answers, ","), rev, f.ignore)
}

// synthetic writes n examples whose labels follow sigmoid(z) while the fake service reports
// sigmoid(3z), rounded to four decimals: a model over-confident by a factor of three.
func synthetic(t *testing.T, dir string, n int, seed uint64) (examples string, fake *fakeLaya) {
	t.Helper()
	r := rand.New(rand.NewPCG(seed, 11))
	fake = &fakeLaya{pReal: map[string]float64{}}
	var b bytes.Buffer
	for i := range n {
		z := r.NormFloat64() * 1.3
		label := "nit"
		if r.Float64() < 1/(1+math.Exp(-z)) {
			label = "real"
		}
		text := fmt.Sprintf("Finding %d: cleanup() ignores the error from os.Remove.", i)
		fake.pReal[text] = math.Round(1e4/(1+math.Exp(-3*z))) / 1e4
		line, _ := json.Marshal(record{Text: text, Question: "real", Label: label, Source: fmt.Sprintf("acme/app#%d/t%d", i%40, i)})
		b.Write(append(line, '\n'))
	}
	examples = filepath.Join(dir, "examples.jsonl")
	if err := os.WriteFile(examples, b.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	return examples, fake
}

type harness struct {
	dir, examples, questions, out string
	fake                          *fakeLaya
	srv                           *httptest.Server
	slept                         []time.Duration
	mu                            sync.Mutex
}

func newHarness(t *testing.T, n int) *harness {
	t.Helper()
	h := &harness{dir: t.TempDir()}
	h.examples, h.fake = synthetic(t, h.dir, n, 1)
	h.questions = filepath.Join(h.dir, "questions.json")
	if err := os.WriteFile(h.questions, []byte(questionsJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	h.out = filepath.Join(h.dir, "calibration.json")
	h.srv = httptest.NewServer(h.fake)
	t.Cleanup(h.srv.Close)
	return h
}

func (h *harness) run(t *testing.T, extra ...string) (int, string, string) {
	t.Helper()
	args := append([]string{"--examples", h.examples, "--questions", h.questions, "--out", h.out,
		"--endpoint", h.srv.URL, "--concurrency", "3"}, extra...)
	var stdout, stderr bytes.Buffer
	now := func() time.Time { return time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC) }
	sleep := func(ctx context.Context, d time.Duration) error {
		h.mu.Lock()
		h.slept = append(h.slept, d)
		h.mu.Unlock()
		return nil
	}
	code := run(context.Background(), args, &stdout, &stderr, env{now: now, sleep: sleep})
	return code, stdout.String(), stderr.String()
}

func readOut(t *testing.T, path string) *calibration.File {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	cal, err := calibration.Read(f)
	if err != nil {
		t.Fatal(err)
	}
	return cal
}

func TestFitsAnOverconfidentServiceAndWritesAValidFile(t *testing.T) {
	h := newHarness(t, 1500)
	code, stdout, stderr := h.run(t)
	if code != exitOK {
		t.Fatalf("exit %d\n%s\n%s", code, stdout, stderr)
	}
	cal := readOut(t, h.out)
	q := cal.Questions["real"]
	if q.Temperature < 2.2 || q.Temperature > 4 {
		t.Errorf("T = %v, want about 3 (> 1: the service is over-confident)", q.Temperature)
	}
	if !(q.Holdout.After.NLL < q.Holdout.Before.NLL) || !(q.Holdout.After.ECE < q.Holdout.Before.ECE) {
		t.Errorf("held-out metrics did not improve: %+v", q.Holdout)
	}
	if q.Examples.Train+q.Examples.Holdout != 1500 || q.Examples.PerLabel["real"]+q.Examples.PerLabel["nit"] != 1500 {
		t.Errorf("examples: %+v", q.Examples)
	}
	if ratio := float64(q.Examples.Holdout) / 1500; ratio < 0.29 || ratio > 0.31 {
		t.Errorf("held out %v of the examples, want 0.3", ratio)
	}
	if cal.Model.Revision != "rev-1" || cal.ExampleCount != 1500 || cal.Created != "2026-11-29T12:00:00Z" ||
		!strings.HasPrefix(cal.Version, "20261129T120000Z-") || len(cal.DataSHA256) != 64 || len(cal.QuestionsSHA256) != 64 {
		t.Errorf("file header: %+v", cal)
	}
	var specs []calibration.QuestionSpec
	_ = json.Unmarshal([]byte(questionsJSON), &specs)
	if got, ok := cal.Lookup(specs[0]); !ok || got != q.Temperature {
		t.Errorf("the service would not find the temperature for the question it was fitted on")
	}
	if !strings.Contains(stdout, "real: T=") || !strings.Contains(stdout, "held out, after") {
		t.Errorf("report: %s", stdout)
	}
	if m := h.fake.maxIn.Load(); m > 3 {
		t.Errorf("%d requests in flight, more than --concurrency 3", m)
	}
}

func TestTheFitDoesNotDependOnLineOrder(t *testing.T) {
	h := newHarness(t, 400)
	if code, _, stderr := h.run(t, "--min-per-label", "10"); code != exitOK {
		t.Fatal(stderr)
	}
	first := readOut(t, h.out).Questions["real"]
	data, _ := os.ReadFile(h.examples)
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	for i, j := 0, len(lines)-1; i < j; i, j = i+1, j-1 {
		lines[i], lines[j] = lines[j], lines[i]
	}
	reversed := filepath.Join(h.dir, "reversed.jsonl")
	_ = os.WriteFile(reversed, []byte(strings.Join(lines, "\n")+"\n"), 0o600)
	h.examples = reversed
	if code, _, stderr := h.run(t, "--min-per-label", "10"); code != exitOK {
		t.Fatal(stderr)
	}
	second := readOut(t, h.out).Questions["real"]
	if first.Temperature != second.Temperature || first.Holdout != second.Holdout {
		t.Errorf("reordering the lines changed the fit: T %v vs %v, held out %+v vs %+v",
			first.Temperature, second.Temperature, first.Holdout, second.Holdout)
	}
	if code, _, _ := h.run(t, "--min-per-label", "10", "--seed", "2"); code != exitOK {
		t.Fatal("seed 2 failed")
	}
}

func TestRefusesTooFewExamplesOfAnOption(t *testing.T) {
	h := newHarness(t, 60)
	code, stdout, _ := h.run(t, "--min-per-label", "40")
	if code != exitRefused {
		t.Fatalf("exit %d, want %d", code, exitRefused)
	}
	if !strings.Contains(stdout, "too few examples") {
		t.Errorf("report does not say why: %s", stdout)
	}
	if _, err := os.Stat(h.out); !os.IsNotExist(err) {
		t.Errorf("a refused run wrote %s", h.out)
	}
}

func TestRefusesAFitThatDoesNotImproveTheHeldOutNLL(t *testing.T) {
	h := newHarness(t, 300)
	code, stdout, _ := h.run(t, "--min-per-label", "10", "--min-nll-gain", "5")
	if code != exitRefused || !strings.Contains(stdout, "held-out NLL") {
		t.Fatalf("exit %d: %s", code, stdout)
	}
	if _, err := os.Stat(h.out); !os.IsNotExist(err) {
		t.Errorf("a refused run wrote %s", h.out)
	}
}

func TestPartialFitsNeedAllowPartial(t *testing.T) {
	h := newHarness(t, 300)
	// A second question with no examples of one option.
	qs := `[` + strings.TrimSuffix(strings.TrimPrefix(questionsJSON, "["), "]") +
		`, {"id": "severity", "type": "choice", "instructions": "How severe?", "options": ["low", "high"]}]`
	_ = os.WriteFile(h.questions, []byte(qs), 0o600)
	f, _ := os.OpenFile(h.examples, os.O_APPEND|os.O_WRONLY, 0)
	for i := range 30 {
		text := fmt.Sprintf("severity %d", i)
		h.fake.pReal[text] = 0.9
		fmt.Fprintf(f, `{"text":%q,"question":"severity","label":"low","source":"s"}`+"\n", text)
	}
	f.Close()
	if code, stdout, _ := h.run(t, "--min-per-label", "10"); code != exitRefused || !strings.Contains(stdout, `severity: too few examples`) {
		t.Fatalf("exit %d: %s", code, stdout)
	}
	if code, _, stderr := h.run(t, "--min-per-label", "10", "--allow-partial"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	if cal := readOut(t, h.out); len(cal.Questions) != 1 || cal.Questions["real"].Temperature == 0 {
		t.Errorf("questions: %+v", cal.Questions)
	}
}

func TestRetriesA503AfterItsRetryAfter(t *testing.T) {
	h := newHarness(t, 400)
	h.fake.hook = func(w http.ResponseWriter, n int64) bool {
		if n <= 2 {
			w.Header().Set("Retry-After", "7")
			w.WriteHeader(503)
			fmt.Fprint(w, `{"error":"busy"}`)
			return true
		}
		if n == 3 {
			w.WriteHeader(500)
			return true
		}
		return false
	}
	code, stdout, stderr := h.run(t, "--min-per-label", "10", "--concurrency", "1")
	if code != exitOK {
		t.Fatalf("exit %d: %s%s", code, stdout, stderr)
	}
	want := []time.Duration{7 * time.Second, 7 * time.Second, 4 * time.Second}
	if fmt.Sprint(h.slept) != fmt.Sprint(want) {
		t.Errorf("slept %v, want %v (Retry-After twice, then the third backoff step)", h.slept, want)
	}
}

func TestGivesUpAfterTheRetries(t *testing.T) {
	h := newHarness(t, 50)
	h.fake.hook = func(w http.ResponseWriter, n int64) bool {
		w.Header().Set("Retry-After", "100000")
		w.WriteHeader(503)
		return true
	}
	code, _, stderr := h.run(t, "--retries", "2", "--concurrency", "1")
	if code != exitError || !strings.Contains(stderr, "503") {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	if fmt.Sprint(h.slept) != fmt.Sprint([]time.Duration{maxRetryAfter, maxRetryAfter}) {
		t.Errorf("slept %v; Retry-After must be capped at %v", h.slept, maxRetryAfter)
	}
}

func TestA4xxStopsTheRunWithoutRetrying(t *testing.T) {
	h := newHarness(t, 50)
	h.fake.hook = func(w http.ResponseWriter, n int64) bool {
		w.WriteHeader(413)
		fmt.Fprint(w, `{"error":"state is larger than 65536 bytes"}`)
		return true
	}
	code, _, stderr := h.run(t, "--concurrency", "1")
	if code != exitInvalid || !strings.Contains(stderr, "413: state is larger") || len(h.slept) != 0 {
		t.Fatalf("exit %d slept %v: %s", code, h.slept, stderr)
	}
	if n := h.fake.calls.Load(); n > 2 {
		t.Errorf("%d requests after a 4xx", n)
	}
}

func TestRefusesAServiceThatChangesModelOrCalibrates(t *testing.T) {
	h := newHarness(t, 100)
	h.fake.revision = func(n int64) string { return "rev-" + strconv.FormatInt(1+n/50, 10) }
	if code, _, stderr := h.run(t, "--concurrency", "1"); code != exitError || !strings.Contains(stderr, "the service changed") {
		t.Errorf("model change: exit %d: %s", code, stderr)
	}
	h.fake.revision = nil
	h.fake.ignore = true
	if code, _, stderr := h.run(t, "--concurrency", "1"); code != exitInvalid || !strings.Contains(stderr, "calibrated an answer") {
		t.Errorf("calibrated answer: exit %d: %s", code, stderr)
	}
}

func TestRejectsBadInput(t *testing.T) {
	h := newHarness(t, 10)
	cases := map[string]string{
		"unknown question": `{"text":"t","question":"severity","label":"real","source":"s"}`,
		"unknown label":    `{"text":"t","question":"real","label":"maybe","source":"s"}`,
		"empty text":       `{"text":" ","question":"real","label":"real","source":"s"}`,
		"unknown field":    `{"text":"t","question":"real","label":"real","source":"s","code":"x"}`,
		"not json":         `text`,
	}
	for name, line := range cases {
		_ = os.WriteFile(h.examples, []byte(line+"\n"), 0o600)
		if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "line 1") {
			t.Errorf("%s: exit %d: %s", name, code, stderr)
		}
	}
	for name, args := range map[string][]string{
		"holdout":  {"--holdout", "1"},
		"endpoint": {"--endpoint", "laya:8080"},
		"min":      {"--min-per-label", "1"},
	} {
		if code, _, _ := h.run(t, args...); code != exitInvalid {
			t.Errorf("%s: exit %d", name, code)
		}
	}
	if code := run(context.Background(), nil, &bytes.Buffer{}, &bytes.Buffer{}, env{now: time.Now, sleep: sleepCtx}); code != exitInvalid {
		t.Errorf("no flags: exit %d", code)
	}
}

func TestSplitHoldsOutEachOption(t *testing.T) {
	var xs []*example
	for i := range 10 {
		xs = append(xs, &example{record: record{Text: fmt.Sprint(i)}, line: i, label: i % 2})
	}
	xs = append(xs, &example{record: record{Text: "lonely"}, label: 2})
	train, holdout := split(xs, 3, 0.3, 1)
	count := func(set []*example, label int) (n int) {
		for _, x := range set {
			if x.label == label {
				n++
			}
		}
		return
	}
	for label := range 2 {
		if count(holdout, label) != 2 || count(train, label) != 3 {
			t.Errorf("label %d: %d held out, %d trained", label, count(holdout, label), count(train, label))
		}
	}
	if count(train, 2) != 1 || count(holdout, 2) != 0 {
		t.Error("a single example of an option must train, not be held out")
	}
}

func readAll(r *http.Request) ([]byte, error) {
	var b bytes.Buffer
	_, err := b.ReadFrom(r.Body)
	return b.Bytes(), err
}

type nopCloser struct{ *bytes.Reader }

func (nopCloser) Close() error { return nil }

func readCloser(b []byte) nopCloser { return nopCloser{bytes.NewReader(b)} }

func TestARefusalRemovesAnEarlierFile(t *testing.T) {
	h := newHarness(t, 60)
	if err := os.WriteFile(h.out, []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	if code, _, _ := h.run(t, "--min-per-label", "40"); code != exitRefused {
		t.Fatalf("exit %d", code)
	}
	if _, err := os.Stat(h.out); !os.IsNotExist(err) {
		t.Error("the earlier file is still there after a refusal")
	}
}

func TestAnUnknownRevisionStopsTheRun(t *testing.T) {
	h := newHarness(t, 50)
	h.fake.revision = func(int64) string { return "unknown" }
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "LAYA_MODEL_REVISION") {
		t.Errorf("exit %d: %s", code, stderr)
	}
}

func TestTheSameTextIsOnOneSideOfTheSplit(t *testing.T) {
	var xs []*example
	for i := range 40 {
		xs = append(xs, &example{record: record{Text: fmt.Sprint("text ", i%8), Source: fmt.Sprint("change ", i)}, line: i})
	}
	train, holdout := split(xs, 1, 0.3, 1)
	side := map[string]bool{}
	for _, x := range train {
		side[x.Text] = true
	}
	for _, x := range holdout {
		if side[x.Text] {
			t.Fatalf("%q is in both parts", x.Text)
		}
	}
}

func TestATextWithTwoLabelsIsOnOneSide(t *testing.T) {
	var xs []*example
	for i := range 30 {
		xs = append(xs, &example{record: record{Text: fmt.Sprint("t", i%10)}, label: i % 2})
	}
	train, holdout := split(xs, 2, 0.3, 1)
	in := map[string]bool{}
	for _, x := range train {
		in[x.Text] = true
	}
	for _, x := range holdout {
		if in[x.Text] {
			t.Fatalf("%q is on both sides", x.Text)
		}
	}
}

func TestARepeatedTextDoesNotSwallowTheHoldout(t *testing.T) {
	var xs []*example
	for range 90 {
		xs = append(xs, &example{record: record{Text: "same"}})
	}
	for i := range 10 {
		xs = append(xs, &example{record: record{Text: fmt.Sprint("other ", i)}})
	}
	train, holdout := split(xs, 1, 0.3, 1)
	if len(holdout) > 30 || len(train) < 70 {
		t.Errorf("held out %d, trained %d; want at most 30 held out", len(holdout), len(train))
	}
}

func TestAnOptionWithoutAHoldoutIsRefusedUnlessAllowed(t *testing.T) {
	h := newHarness(t, 300)
	// Every nit example has the same text, so it cannot be split.
	data, _ := os.ReadFile(h.examples)
	var b strings.Builder
	for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var r record
		_ = json.Unmarshal([]byte(line), &r)
		if r.Label == "nit" {
			r.Text = "the one nit"
		}
		out, _ := json.Marshal(r)
		b.Write(append(out, '\n'))
	}
	h.fake.pReal["the one nit"] = 0.3
	_ = os.WriteFile(h.examples, []byte(b.String()), 0o600)
	// Full coverage is the default gate: refused, and the report says why and how to accept it.
	code, stdout, _ := h.run(t, "--min-per-label", "10")
	if code != exitRefused || !strings.Contains(stdout, "no held-out examples of nit") || !strings.Contains(stdout, "--allow-uncovered") {
		t.Fatalf("exit %d: %s", code, stdout)
	}
	code, stdout, stderr := h.run(t, "--min-per-label", "10", "--allow-uncovered")
	if code != exitOK {
		t.Fatalf("exit %d: %s%s", code, stdout, stderr)
	}
	if !strings.Contains(stdout, "accepted with --allow-uncovered") {
		t.Errorf("the report does not say the fit was accepted uncovered: %s", stdout)
	}
	if !strings.Contains(stdout, "no held-out examples of nit") {
		t.Errorf("the report does not say so: %s", stdout)
	}
}

func TestAFailedRunLeavesNoEarlierFile(t *testing.T) {
	h := newHarness(t, 50)
	_ = os.WriteFile(h.out, []byte("{}"), 0o600)
	h.fake.hook = func(w http.ResponseWriter, n int64) bool { w.WriteHeader(400); return true }
	if code, _, _ := h.run(t); code != exitInvalid {
		t.Fatalf("exit %d", code)
	}
	if _, err := os.Stat(h.out); !os.IsNotExist(err) {
		t.Error("the earlier file survived a failed run")
	}
}

func TestRefusesAnOutputThatIsAnInput(t *testing.T) {
	h := newHarness(t, 50)
	link := filepath.Join(h.dir, "link.jsonl")
	if err := os.Symlink(h.examples, link); err != nil {
		t.Fatal(err)
	}
	hard := filepath.Join(h.dir, "hard.json")
	if err := os.Link(h.questions, hard); err != nil {
		t.Fatal(err)
	}
	for name, out := range map[string]string{
		"examples": h.examples, "questions": h.questions, "symlink": link, "hard link": hard,
		"unclean": filepath.Join(h.dir, ".", "examples.jsonl"),
	} {
		h.out = out
		code, _, stderr := h.run(t)
		if code != exitInvalid || !strings.Contains(stderr, "--out") {
			t.Errorf("%s: exit %d: %s", name, code, stderr)
		}
		for _, in := range []string{h.examples, h.questions} {
			if _, err := os.Stat(in); err != nil {
				t.Fatalf("%s: input %s is gone: %v", name, in, err)
			}
		}
	}
	if n := h.fake.calls.Load(); n != 0 {
		t.Errorf("%d requests before the refusal", n)
	}
}

func TestAQuestionWithNoExamplesIsRefused(t *testing.T) {
	h := newHarness(t, 300)
	qs := `[` + strings.TrimSuffix(strings.TrimPrefix(questionsJSON, "["), "]") +
		`, {"id": "severity", "type": "choice", "instructions": "How severe?", "options": ["low", "high"]}]`
	_ = os.WriteFile(h.questions, []byte(qs), 0o600)
	if code, stdout, _ := h.run(t, "--min-per-label", "10"); code != exitRefused || !strings.Contains(stdout, `severity: too few examples`) {
		t.Fatalf("exit %d: %s", code, stdout)
	}
	if code, _, stderr := h.run(t, "--min-per-label", "10", "--allow-partial"); code != exitOK {
		t.Fatalf("--allow-partial: exit %d: %s", code, stderr)
	}
}

func TestRejectsNonFiniteThresholds(t *testing.T) {
	h := newHarness(t, 10)
	for _, args := range [][]string{
		{"--min-nll-gain", "NaN"}, {"--min-nll-gain", "+Inf"}, {"--min-nll-gain", "-0.1"},
		{"--holdout", "NaN"}, {"--holdout", "Inf"},
	} {
		if code, _, _ := h.run(t, args...); code != exitInvalid {
			t.Errorf("%v: exit %d", args, code)
		}
	}
}

func TestTheFileCountsEachLabelSource(t *testing.T) {
	h := newHarness(t, 400)
	data, _ := os.ReadFile(h.examples)
	var b strings.Builder
	for i, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var r record
		_ = json.Unmarshal([]byte(line), &r)
		if i%4 == 0 {
			r.Evidence = "disposition:fixed"
		} else if i%4 == 1 {
			r.Evidence = "ledger:repeated-then-gone"
		}
		out, _ := json.Marshal(r)
		b.Write(append(out, '\n'))
	}
	_ = os.WriteFile(h.examples, []byte(b.String()), 0o600)
	if code, _, stderr := h.run(t, "--min-per-label", "10"); code != exitOK {
		t.Fatal(stderr)
	}
	got := readOut(t, h.out).Questions["real"].Evidence
	want := map[string]int{"disposition:fixed": 100, "ledger:repeated-then-gone": 100, "unspecified": 200}
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Errorf("evidence %v, want %v", got, want)
	}
}

func TestAnUnwritableOutStopsBeforeAnyRequest(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permission bits do not stop root")
	}
	h := newHarness(t, 50)
	locked := filepath.Join(h.dir, "locked")
	if err := os.Mkdir(locked, 0o500); err != nil {
		t.Fatal(err)
	}
	h.out = filepath.Join(locked, "run", "calibration.json")
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "--out") {
		t.Errorf("exit %d: %s", code, stderr)
	}
	if n := h.fake.calls.Load(); n != 0 {
		t.Errorf("%d requests before the refusal", n)
	}
}

func TestOutsDirectoryIsCreated(t *testing.T) {
	// The job writes under a directory named by its own Job UID, which does not exist yet.
	h := newHarness(t, 400)
	h.out = filepath.Join(h.dir, "0f3c-uid", "calibration.json")
	if code, _, stderr := h.run(t, "--min-per-label", "10"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	info, err := os.Stat(filepath.Dir(h.out))
	if err != nil || info.Mode().Perm() != 0o700 {
		t.Errorf("directory %v, %v; want mode 0700", info, err)
	}
	readOut(t, h.out)
}

func TestAnOutThatIsADirectoryStopsBeforeAnyRequest(t *testing.T) {
	h := newHarness(t, 50)
	h.out = h.dir
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "directory") {
		t.Errorf("exit %d: %s", code, stderr)
	}
	if n := h.fake.calls.Load(); n != 0 {
		t.Errorf("%d requests", n)
	}
}

func TestA429IsRetried(t *testing.T) {
	h := newHarness(t, 400)
	h.fake.hook = func(w http.ResponseWriter, n int64) bool {
		if n == 1 {
			w.Header().Set("Retry-After", "3")
			w.WriteHeader(429)
			return true
		}
		return false
	}
	if code, _, stderr := h.run(t, "--min-per-label", "10", "--concurrency", "1"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	if fmt.Sprint(h.slept) != fmt.Sprint([]time.Duration{3 * time.Second}) {
		t.Errorf("slept %v", h.slept)
	}
}

func TestRefusesInputsOverTheByteLimit(t *testing.T) {
	h := newHarness(t, 50)
	if code, _, stderr := h.run(t, "--max-input-bytes", "100"); code != exitInvalid || !strings.Contains(stderr, "--max-input-bytes") {
		t.Errorf("exit %d: %s", code, stderr)
	}
	if n := h.fake.calls.Load(); n != 0 {
		t.Errorf("%d requests", n)
	}
}

func TestAnEarlierResultIsRemovedEvenWhenTheInputsAreBad(t *testing.T) {
	h := newHarness(t, 50)
	_ = os.WriteFile(h.out, []byte("{}"), 0o600)
	_ = os.WriteFile(h.examples, nil, 0o600)
	if code, _, _ := h.run(t); code != exitInvalid {
		t.Fatalf("exit %d", code)
	}
	if _, err := os.Stat(h.out); !os.IsNotExist(err) {
		t.Error("the earlier result survived a run that failed on its inputs")
	}
}

func TestAccuracyUsesTheServicesAnswer(t *testing.T) {
	h := newHarness(t, 400)
	// Every probability is a tie; laya picked "nit", the second option, and every label is nit
	// except a few, so its answer is right far more often than the first option would be.
	for text := range h.fake.pReal {
		h.fake.pReal[text] = 0.5
	}
	h.fake.tiesToNit = true
	data, _ := os.ReadFile(h.examples)
	var b strings.Builder
	for i, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var r record
		_ = json.Unmarshal([]byte(line), &r)
		r.Label = "nit"
		if i%10 == 0 {
			r.Label = "real"
		}
		out, _ := json.Marshal(r)
		b.Write(append(out, '\n'))
	}
	_ = os.WriteFile(h.examples, []byte(b.String()), 0o600)
	if code, _, stderr := h.run(t, "--min-per-label", "10"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	if acc := readOut(t, h.out).Questions["real"].Holdout.Before.Accuracy; acc < 0.85 {
		t.Errorf("held-out accuracy %v did not follow laya's answer (nit); the first option would give 0.1", acc)
	}
}

func TestRejectsTrailingDataInALineOrTheQuestions(t *testing.T) {
	h := newHarness(t, 10)
	_ = os.WriteFile(h.examples, []byte(`{"text":"a","question":"real","label":"real","source":"s"}{"text":"b","question":"real","label":"nit","source":"s"}`+"\n"), 0o600)
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "line 1") {
		t.Errorf("two objects on a line: exit %d: %s", code, stderr)
	}
	h2 := newHarness(t, 10)
	_ = os.WriteFile(h2.questions, []byte(questionsJSON+"[]"), 0o600)
	if code, _, stderr := h2.run(t); code != exitInvalid || !strings.Contains(stderr, "questions") {
		t.Errorf("trailing questions data: exit %d: %s", code, stderr)
	}
}

func TestAHeavilyEscapedTextAtTheLimitIsRead(t *testing.T) {
	dir := t.TempDir()
	text := strings.Repeat("\x01", maxStateBytes) // each byte is six in JSON: \u0001
	line, _ := json.Marshal(record{Text: text, Question: "real", Label: "real", Source: "s"})
	path := filepath.Join(dir, "examples.jsonl")
	_ = os.WriteFile(path, append(line, '\n'), 0o600)
	qs := map[string]calibration.QuestionSpec{"real": {ID: "real", Type: "yesno", Instructions: "Q?", Options: []string{"real", "nit"}}}
	if _, _, err := readExamples(path, qs, 10, 1<<30); err != nil {
		t.Fatal(err)
	}
}

func TestTheReaderStopsAtTheByteLimitWhateverTheFileGrewTo(t *testing.T) {
	h := newHarness(t, 50)
	qs, _, _ := readQuestions(h.questions)
	if _, _, err := readExamples(h.examples, qs, 100, 200); err == nil || !strings.Contains(err.Error(), "--max-input-bytes") {
		t.Errorf("err = %v", err)
	}
}

func TestRefusesAYesNoQuestion(t *testing.T) {
	h := newHarness(t, 10)
	_ = os.WriteFile(h.questions, []byte(`[{"id": "real", "type": "yesno", "instructions": "Is it real?"}]`), 0o600)
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "yesno") || !strings.Contains(stderr, "README") {
		t.Errorf("exit %d: %s", code, stderr)
	}
}

func TestAChoiceIsAskedInBothOrdersAndAveraged(t *testing.T) {
	h := newHarness(t, 200)
	h.fake.firstBias = 0.15 // a strong first-option bias
	for text := range h.fake.pReal {
		h.fake.pReal[text] = 0.4 // so the bias never clips at 0 or 1
	}
	qs, _, _ := readQuestions(h.questions)
	examples, _, err := readExamples(h.examples, qs, 1000, 1<<30)
	if err != nil {
		t.Fatal(err)
	}
	opts, _ := parseFlags([]string{"--examples", h.examples, "--questions", h.questions, "--out", h.out,
		"--endpoint", h.srv.URL}, io.Discard)
	if _, err := newClient(opts, sleepCtx).collect(context.Background(), examples, qs, io.Discard); err != nil {
		t.Fatal(err)
	}
	if asked, calls := h.fake.asked.Load(), h.fake.calls.Load(); asked != 2*calls {
		t.Errorf("%d questions in %d requests; every request should ask both orders", asked, calls)
	}
	for _, ex := range examples {
		// Forward 0.55, reversed 0.25: the average is the unbiased 0.4, and the answer is "nit".
		if math.Abs(ex.probs[0]-0.4) > 1e-9 || math.Abs(ex.probs[1]-0.6) > 1e-9 || ex.answer != 1 {
			t.Fatalf("probabilities %v answer %d; want [0.4 0.6] and nit", ex.probs, ex.answer)
		}
	}
}

func TestAveragingKeysByLabel(t *testing.T) {
	q := calibration.QuestionSpec{ID: "k", Type: "choice", Instructions: "?", Options: []string{"a", "b", "c"}}
	r := reversedQuestion(q)
	if r.ID != "k.reversed" || fmt.Sprint(r.Options) != "[c b a]" || q.Digest() != r.Digest() {
		t.Errorf("reversed %+v", r)
	}
}

func TestRefusesAQuestionIDEndingInTheReversedSuffix(t *testing.T) {
	h := newHarness(t, 10)
	_ = os.WriteFile(h.questions, []byte(`[{"id": "kind.reversed", "type": "choice", "instructions": "?", "options": ["a", "b"]}]`), 0o600)
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, ".reversed") {
		t.Errorf("exit %d: %s", code, stderr)
	}
}

func TestASharedTextCannotStarveASecondLabelOfAHoldout(t *testing.T) {
	// Label 0 has ten texts. Find the ones a label-0-only split trains on, and give label 1 three
	// of them: deciding shared texts by the first label alone would put label 1 wholly in training.
	var zero []*example
	for i := range 10 {
		zero = append(zero, &example{record: record{Text: fmt.Sprint("text ", i)}, label: 0})
	}
	train0, _ := split(zero, 2, 0.3, 1)
	var xs []*example
	xs = append(xs, zero...)
	for _, x := range train0[:3] {
		xs = append(xs, &example{record: record{Text: x.Text}, label: 1})
	}
	train, holdout := split(xs, 2, 0.3, 1)
	if missing := append(missingFrom(holdout, []string{"a", "b"}), missingFrom(train, []string{"a", "b"})...); len(missing) > 0 {
		t.Errorf("no examples of %v on one side", missing)
	}
	side := map[string]bool{}
	for _, x := range holdout {
		side[x.Text] = true
	}
	for _, x := range train {
		if side[x.Text] {
			t.Fatalf("%q is on both sides", x.Text)
		}
	}
}

func TestTheCollectedExampleKeepsBothOrders(t *testing.T) {
	h := newHarness(t, 20)
	h.fake.firstBias = 0.15
	for text := range h.fake.pReal {
		h.fake.pReal[text] = 0.4
	}
	qs, _, _ := readQuestions(h.questions)
	examples, _, _ := readExamples(h.examples, qs, 1000, 1<<30)
	opts, _ := parseFlags([]string{"--examples", h.examples, "--questions", h.questions, "--out", h.out,
		"--endpoint", h.srv.URL}, io.Discard)
	if _, err := newClient(opts, sleepCtx).collect(context.Background(), examples, qs, io.Discard); err != nil {
		t.Fatal(err)
	}
	got := examples[0].orders
	if len(got) != 2 || math.Abs(got[0][0]-0.55) > 1e-9 || math.Abs(got[1][0]-0.25) > 1e-9 {
		t.Errorf("orders %v; want each order's probabilities in label order", got)
	}
}

func TestACalibrationOverTheReadersLimitIsNotWritten(t *testing.T) {
	cal := &calibration.File{Format: calibration.Format, Version: "v", Created: "2026-11-29T12:00:00Z",
		Model: calibration.Model{Name: "m", Revision: "r"}, Questions: map[string]calibration.QuestionCalibration{}}
	q := calibration.QuestionSpec{ID: "kind", Type: "choice", Instructions: "?", Options: []string{"a", "b"}}
	big := map[string]int{}
	for i := range 40000 {
		big[fmt.Sprintf("evidence-%040d", i)] = 1
	}
	cal.Questions["kind"] = calibration.QuestionCalibration{Type: "choice", Options: q.Options, SpecSHA256: q.Digest(),
		Temperature: 1, Evidence: big}
	out := filepath.Join(t.TempDir(), "calibration.json")
	if err := writeFile(out, cal); err == nil || !strings.Contains(err.Error(), "1 MiB") {
		t.Errorf("err = %v", err)
	}
	if _, err := os.Stat(out); !os.IsNotExist(err) {
		t.Error("an oversized calibration was written")
	}
}

func TestALongEvidenceIsRefused(t *testing.T) {
	h := newHarness(t, 10)
	line, _ := json.Marshal(record{Text: "t", Question: "real", Label: "real", Source: "s", Evidence: strings.Repeat("e", 65)})
	_ = os.WriteFile(h.examples, append(line, '\n'), 0o600)
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "evidence is longer than 64 bytes") {
		t.Errorf("exit %d: %s", code, stderr)
	}
}

func TestTooManyDistinctEvidenceValuesAreRefusedBeforeAnyRequest(t *testing.T) {
	h := newHarness(t, 10)
	var b strings.Builder
	for i := range maxEvidenceValues + 1 {
		text := fmt.Sprint("text ", i)
		h.fake.pReal[text] = 0.5
		line, _ := json.Marshal(record{Text: text, Question: "real", Label: "real", Source: "s", Evidence: fmt.Sprint("e", i)})
		b.Write(append(line, '\n'))
	}
	_ = os.WriteFile(h.examples, []byte(b.String()), 0o600)
	if code, _, stderr := h.run(t); code != exitInvalid || !strings.Contains(stderr, "distinct evidence") {
		t.Errorf("exit %d: %s", code, stderr)
	}
	if n := h.fake.calls.Load(); n != 0 {
		t.Errorf("%d requests before the refusal", n)
	}
}

func TestALabelWithoutOneSideDoesNotRefuseTheFit(t *testing.T) {
	// The reviewer's case: texts in hash order y, x, w, z; A has y and x, B has 25 of y and 25
	// of z, C has w and z; 30% held out. Each label can be given both sides only by swapping
	// two texts at once. Whatever the split gives B, the fit must not be refused for it: a label
	// without one side is reported, and the others still check the fit.
	var names []string
	for i := range 200 {
		names = append(names, fmt.Sprint("finding text ", i))
	}
	slices.SortFunc(names, func(a, b string) int { return strings.Compare(splitKey(1, a), splitKey(1, b)) })
	y, x, w, z := names[0], names[1], names[2], names[3]
	labels := []string{"A", "B", "C"}
	var xs []*example
	add := func(text string, label, n int) {
		for range n {
			p := []float64{0.2, 0.2, 0.2}
			p[label] = 0.6
			xs = append(xs, &example{record: record{Text: text, Question: "q"}, label: label, probs: p, answer: label})
		}
	}
	add(y, 0, 1)
	add(x, 0, 1)
	add(y, 1, 25)
	add(z, 1, 25)
	add(w, 2, 1)
	add(z, 2, 1)
	q := calibration.QuestionSpec{ID: "q", Type: "choice", Instructions: "?", Options: labels}
	o := options{holdout: 0.3, seed: 1, minPerLabel: 2, minNLLGain: math.Inf(-1), allowUncovered: true}
	cal, problems := fit(xs, map[string]calibration.QuestionSpec{"q": q}, o, calibration.Model{Name: "m", Revision: "r"},
		strings.Repeat("0", 64), strings.Repeat("0", 64), time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC))
	if len(problems) != 0 || cal == nil {
		t.Fatalf("refused: %v", problems)
	}
	train, holdout := split(xs, 3, 0.3, 1)
	got := cal.Questions["q"].Examples
	if want := missingFrom(holdout, labels); fmt.Sprint(got.HoldoutMissing) != fmt.Sprint(want) {
		t.Errorf("holdout_missing %v, want %v", got.HoldoutMissing, want)
	}
	if want := missingFrom(train, labels); fmt.Sprint(got.TrainMissing) != fmt.Sprint(want) {
		t.Errorf("train_missing %v, want %v", got.TrainMissing, want)
	}
}

func TestAnEmptyHoldoutStillRefuses(t *testing.T) {
	var xs []*example
	for range 30 {
		xs = append(xs, &example{record: record{Text: "the one text", Question: "q"}, label: 0, probs: []float64{0.6, 0.4}})
		xs = append(xs, &example{record: record{Text: "the one text", Question: "q"}, label: 1, probs: []float64{0.6, 0.4}, answer: 0})
	}
	q := calibration.QuestionSpec{ID: "q", Type: "choice", Instructions: "?", Options: []string{"a", "b"}}
	o := options{holdout: 0.3, seed: 1, minPerLabel: 2, minNLLGain: math.Inf(-1)}
	_, problems := fit(xs, map[string]calibration.QuestionSpec{"q": q}, o, calibration.Model{Name: "m", Revision: "r"},
		strings.Repeat("0", 64), strings.Repeat("0", 64), time.Now())
	if len(problems) != 1 || !strings.Contains(problems[0], "no held-out examples") {
		t.Errorf("problems %v", problems)
	}
}

func TestARepairMoveDoesNotDragAnotherLabelFarPastItsShare(t *testing.T) {
	// B's two texts are shared with C, carrying 200 and 95 of C's 300 examples (C's share is 90).
	// Holding the first out for B's sake would take two thirds of C out of training; the second
	// keeps C within twice its share, so that one is moved.
	var names []string
	for i := range 200 {
		names = append(names, fmt.Sprint("shared text ", i))
	}
	slices.SortFunc(names, func(a, b string) int { return strings.Compare(splitKey(1, a), splitKey(1, b)) })
	var xs []*example
	add := func(text string, label, n int) {
		for range n {
			xs = append(xs, &example{record: record{Text: text}, label: label})
		}
	}
	add(names[0], 1, 1)
	add(names[0], 2, 200)
	add(names[1], 1, 1)
	add(names[1], 2, 95)
	add(names[2], 2, 5)
	train, holdout := split(xs, 3, 0.3, 1)
	held := 0
	for _, x := range holdout {
		if x.label == 2 {
			held++
		}
	}
	if held > 2*90 {
		t.Errorf("%d of C's 300 examples held out (train %d); a repair move took C far past its share", held, len(train))
	}
	if missing := missingFrom(holdout, []string{"A", "B", "C"}); fmt.Sprint(missing) != "[A]" {
		t.Errorf("missing from the holdout %v; B gets its held-out text from the smaller one", missing)
	}
}

func TestARepairMovesTheSmallestText(t *testing.T) {
	// B has a 100-example text and a 1-example text shared with C; neither is held out at first
	// (the first is past B's share, the second would take C past its). Repairing B must hold out
	// the small text, not 100 of B's 101 examples.
	var names []string
	for i := range 200 {
		names = append(names, fmt.Sprint("repair text ", i))
	}
	slices.SortFunc(names, func(a, b string) int { return strings.Compare(splitKey(1, a), splitKey(1, b)) })
	ca, t1, t2, cb := names[0], names[1], names[2], names[3]
	var xs []*example
	add := func(text string, label, n int) {
		for range n {
			xs = append(xs, &example{record: record{Text: text}, label: label})
		}
	}
	add(ca, 2, 3)
	add(t1, 1, 100)
	add(t2, 1, 1)
	add(t2, 2, 1)
	add(cb, 2, 6)
	_, holdout := split(xs, 3, 0.3, 1)
	held := 0
	for _, x := range holdout {
		if x.label == 1 {
			held++
		}
	}
	if held != 1 {
		t.Errorf("%d of B's 101 examples held out; want the 1-example text", held)
	}
}

// The calibration file as the first release of the service reads it (calibration/file.go at
// #125's merge): a strict decoder with these fields only. A file the job writes must decode under
// it, or rolling the service back would refuse the calibration.
type v1Metrics struct {
	NLL      float64 `json:"nll"`
	ECE      float64 `json:"ece"`
	Brier    float64 `json:"brier"`
	Accuracy float64 `json:"accuracy"`
	N        int     `json:"n"`
}
type v1Comparison struct {
	Before v1Metrics `json:"before"`
	After  v1Metrics `json:"after"`
}
type v1Question struct {
	Type        string   `json:"type"`
	Options     []string `json:"options"`
	SpecSHA256  string   `json:"spec_sha256"`
	Temperature float64  `json:"temperature"`
	AtBound     bool     `json:"at_bound,omitempty"`
	Examples    struct {
		Train    int            `json:"train"`
		Holdout  int            `json:"holdout"`
		PerLabel map[string]int `json:"per_label"`
	} `json:"examples"`
	Evidence map[string]int `json:"evidence,omitempty"`
	Train    v1Comparison   `json:"train"`
	Holdout  v1Comparison   `json:"holdout"`
}
type v1File struct {
	Format  string `json:"format"`
	Version string `json:"version"`
	Created string `json:"created"`
	Model   struct {
		Name     string `json:"name"`
		Revision string `json:"revision"`
	} `json:"model"`
	DataSHA256      string                `json:"data_sha256"`
	QuestionsSHA256 string                `json:"questions_sha256"`
	ExampleCount    int                   `json:"example_count"`
	Seed            uint64                `json:"seed"`
	HoldoutFraction float64               `json:"holdout_fraction"`
	Questions       map[string]v1Question `json:"questions"`
}

func TestTheWrittenFileDecodesUnderTheFirstReleasesFields(t *testing.T) {
	h := newHarness(t, 300)
	// An option without a held-out side, the case that once added keys to the file.
	data, _ := os.ReadFile(h.examples)
	var b strings.Builder
	for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var r record
		_ = json.Unmarshal([]byte(line), &r)
		if r.Label == "nit" {
			r.Text = "the one nit"
		}
		out, _ := json.Marshal(r)
		b.Write(append(out, '\n'))
	}
	h.fake.pReal["the one nit"] = 0.3
	_ = os.WriteFile(h.examples, []byte(b.String()), 0o600)
	if code, stdout, stderr := h.run(t, "--min-per-label", "10", "--allow-uncovered"); code != exitOK {
		t.Fatalf("exit %d: %s%s", code, stdout, stderr)
	}
	raw, err := os.ReadFile(h.out)
	if err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var f v1File
	if err := dec.Decode(&f); err != nil {
		t.Errorf("the first release's reader refuses the file: %v", err)
	}
}

func TestTheSplitSortsOnlyWhenARepairIsNeeded(t *testing.T) {
	var xs []*example
	for i := range 40 {
		xs = append(xs, &example{record: record{Text: fmt.Sprint("plain ", i)}, label: i % 2})
	}
	repairSorts = 0
	split(xs, 2, 0.3, 1)
	if repairSorts != 0 {
		t.Errorf("%d sorts for a split that needed no repair", repairSorts)
	}
	// One label with a single text needs a repair attempt for its held-out side.
	xs = append(xs, &example{record: record{Text: "lonely"}, label: 2})
	split(xs, 3, 0.3, 1)
	if repairSorts == 0 {
		t.Error("the repair path did not run")
	}
}

func TestEmptyEvidenceIsNotADistinctValue(t *testing.T) {
	h := newHarness(t, 10)
	var b strings.Builder
	for i := range maxEvidenceValues + 5 {
		text := fmt.Sprint("text ", i)
		h.fake.pReal[text] = 0.5
		ev := ""
		if i < maxEvidenceValues {
			ev = fmt.Sprint("e", i)
		}
		line, _ := json.Marshal(record{Text: text, Question: "real", Label: "real", Source: "s", Evidence: ev})
		b.Write(append(line, '\n'))
	}
	_ = os.WriteFile(h.examples, []byte(b.String()), 0o600)
	qs, _, _ := readQuestions(h.questions)
	if _, _, err := readExamples(h.examples, qs, 1000, 1<<30); err != nil {
		t.Errorf("%d named values and some lines without evidence were refused: %v", maxEvidenceValues, err)
	}
}

func TestTheCoverageGateCoversBothSides(t *testing.T) {
	for name, split := range map[string]calibration.Split{
		"held-out": {HoldoutMissing: []string{"b"}},
		"training": {TrainMissing: []string{"b"}},
	} {
		if p := coverageProblem("q", split, false); !strings.Contains(p, "--allow-uncovered") || !strings.Contains(p, "b") {
			t.Errorf("%s: problem %q", name, p)
		}
		if p := coverageProblem("q", split, true); p != "" {
			t.Errorf("%s with the flag: problem %q", name, p)
		}
	}
	if p := coverageProblem("q", calibration.Split{}, false); p != "" {
		t.Errorf("a covered split: problem %q", p)
	}
}

func TestOlderResultDirectoriesArePrunedToTheNewestN(t *testing.T) {
	// /data/<uid>/calibration.json per Job: with --keep-results 3, the run's own directory and
	// the two newest others stay; older UID directories go, and nothing that is not one is touched.
	h := newHarness(t, 400)
	root := filepath.Join(h.dir, "data")
	uid := func(i int) string { return fmt.Sprintf("00000000-0000-0000-0000-%012d", i) }
	now := time.Now()
	for i := 1; i <= 5; i++ {
		dir := filepath.Join(root, uid(i))
		_ = os.MkdirAll(dir, 0o700)
		_ = os.WriteFile(filepath.Join(dir, "calibration.json"), []byte("{}"), 0o600)
		_ = os.WriteFile(filepath.Join(dir, "origin"), []byte("scheduled\n"), 0o600)
		at := now.Add(time.Duration(i-10) * time.Hour)
		_ = os.Chtimes(filepath.Join(dir, "calibration.json"), at, at)
	}
	_ = os.WriteFile(filepath.Join(root, "examples.jsonl"), []byte("x"), 0o600)
	_ = os.MkdirAll(filepath.Join(root, "not-a-uid"), 0o700)
	h.out = filepath.Join(root, uid(99), "calibration.json")
	if code, _, stderr := h.run(t, "--min-per-label", "10", "--keep-results", "3"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	var left []string
	entries, _ := os.ReadDir(root)
	for _, e := range entries {
		left = append(left, e.Name())
	}
	want := []string{uid(4), uid(5), uid(99), "examples.jsonl", "not-a-uid"}
	if fmt.Sprint(left) != fmt.Sprint(want) {
		t.Errorf("left %v, want %v", left, want)
	}
}

func TestAFailedRunPrunesNothing(t *testing.T) {
	h := newHarness(t, 60)
	root := filepath.Join(h.dir, "data")
	old := filepath.Join(root, "00000000-0000-0000-0000-000000000001")
	_ = os.MkdirAll(old, 0o700)
	_ = os.WriteFile(filepath.Join(old, "calibration.json"), []byte("{}"), 0o600)
	_ = os.WriteFile(filepath.Join(old, "origin"), []byte("scheduled\n"), 0o600)
	h.out = filepath.Join(root, "00000000-0000-0000-0000-000000000099", "calibration.json")
	if code, _, _ := h.run(t, "--min-per-label", "40", "--keep-results", "1"); code != exitRefused {
		t.Fatalf("exit %d", code)
	}
	if _, err := os.Stat(old); err != nil {
		t.Errorf("a refused run removed an earlier result: %v", err)
	}
}

func TestPruningOnlyCountsResultsAndOnlyBesideAUIDDirectory(t *testing.T) {
	root := t.TempDir()
	mk := func(name string, result bool, age time.Duration) {
		dir := filepath.Join(root, name)
		_ = os.MkdirAll(dir, 0o700)
		if result {
			_ = os.WriteFile(filepath.Join(dir, "calibration.json"), []byte("{}"), 0o600)
			_ = os.WriteFile(filepath.Join(dir, "origin"), []byte("scheduled\n"), 0o600)
		}
		at := time.Now().Add(-age)
		_ = os.Chtimes(dir, at, at)
	}
	uid := func(i int) string { return fmt.Sprintf("00000000-0000-0000-0000-%012d", i) }
	mk(uid(1), true, 3*time.Hour)
	mk(uid(2), false, time.Hour) // a failed run: no result, not counted, left alone
	mk(uid(9), false, 0)
	pruneResults(filepath.Join(root, uid(9)), 2, io.Discard)
	if _, err := os.Stat(filepath.Join(root, uid(1))); err != nil {
		t.Errorf("the newest other result went: %v", err)
	}
	// Not a UID-named --out directory: nothing beside it is touched.
	pruneResults(filepath.Join(root, "flat"), 1, io.Discard)
	if _, err := os.Stat(filepath.Join(root, uid(1))); err != nil {
		t.Errorf("pruned beside a directory that is not a run's: %v", err)
	}
}

func TestAFailedWritePrunesNothing(t *testing.T) {
	h := newHarness(t, 400)
	root := filepath.Join(h.dir, "data")
	old := filepath.Join(root, "00000000-0000-0000-0000-000000000001")
	_ = os.MkdirAll(old, 0o700)
	_ = os.WriteFile(filepath.Join(old, "calibration.json"), []byte("{}"), 0o600)
	_ = os.WriteFile(filepath.Join(old, "origin"), []byte("scheduled\n"), 0o600)
	h.out = filepath.Join(root, "00000000-0000-0000-0000-000000000099", "calibration.json")
	write := writeFileFn
	writeFileFn = func(string, *calibration.File) error { return errors.New("disk full") }
	defer func() { writeFileFn = write }()
	if code, _, _ := h.run(t, "--min-per-label", "10", "--keep-results", "1"); code != exitInvalid {
		t.Fatalf("exit %d", code)
	}
	if _, err := os.Stat(old); err != nil {
		t.Errorf("a run whose write failed removed an earlier result: %v", err)
	}
}

func TestEachOriginIsPrunedOnlyAmongItsOwn(t *testing.T) {
	// Scheduled and manual results are counted apart, the run's own in its own kind: a scheduled
	// run never pushes out a manual result, nor a manual run a scheduled one, and neither kind
	// grows without bound. A result's age is its calibration.json's.
	root := t.TempDir()
	uid := func(i int) string { return fmt.Sprintf("00000000-0000-0000-0000-%012d", i) }
	mk := func(i int, origin string, age time.Duration) {
		dir := filepath.Join(root, uid(i))
		_ = os.MkdirAll(dir, 0o700)
		_ = os.WriteFile(filepath.Join(dir, "calibration.json"), []byte("{}"), 0o600)
		if origin != "" {
			_ = os.WriteFile(filepath.Join(dir, "origin"), []byte(origin+"\n"), 0o600)
		}
		at := time.Now().Add(-age)
		_ = os.Chtimes(filepath.Join(dir, "calibration.json"), at, at)
		_ = os.Chtimes(dir, time.Now(), time.Now()) // a touched directory does not make a result newer
	}
	mk(1, "manual", 9*time.Hour)    // oldest manual: goes
	mk(2, "manual", 8*time.Hour)    // stays (the two newest manual)
	mk(3, "manual", 7*time.Hour)    // stays
	mk(4, "", 6*time.Hour)          // from before origins were recorded: left alone
	mk(5, "scheduled", 3*time.Hour) // older scheduled: goes
	mk(6, "scheduled", 2*time.Hour) // newest other scheduled: stays
	mk(9, "scheduled", 0)
	pruneResults(filepath.Join(root, uid(9)), 2, io.Discard)
	for i, want := range map[int]bool{1: false, 2: true, 3: true, 4: true, 5: false, 6: true, 9: true} {
		_, err := os.Stat(filepath.Join(root, uid(i)))
		if (err == nil) != want {
			t.Errorf("%s: present %v, want %v", uid(i), err == nil, want)
		}
	}
}

func TestTheOriginIsWrittenBeforeTheResult(t *testing.T) {
	// A run stopped between the two leaves no result without an origin, which nothing would prune.
	h := newHarness(t, 400)
	h.out = filepath.Join(h.dir, "00000000-0000-0000-0000-000000000099", "calibration.json")
	write := writeFileFn
	writeFileFn = func(path string, cal *calibration.File) error {
		if _, err := os.Stat(filepath.Join(filepath.Dir(path), "origin")); err != nil {
			t.Errorf("the result was written before its origin: %v", err)
		}
		return write(path, cal)
	}
	defer func() { writeFileFn = write }()
	if code, _, stderr := h.run(t, "--min-per-label", "10", "--origin", "scheduled"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
}

func TestARunRecordsItsOrigin(t *testing.T) {
	for origin, want := range map[string]string{"manual": "manual\n", "": "scheduled\n"} {
		h := newHarness(t, 400)
		h.out = filepath.Join(h.dir, "00000000-0000-0000-0000-000000000099", "calibration.json")
		// The CronJob passes --keep-results too, which records an empty origin as scheduled.
		if code, _, stderr := h.run(t, "--min-per-label", "10", "--origin", origin, "--keep-results", "3"); code != exitOK {
			t.Fatalf("%q: exit %d: %s", origin, code, stderr)
		}
		got, _ := os.ReadFile(filepath.Join(filepath.Dir(h.out), "origin"))
		if string(got) != want {
			t.Errorf("--origin %q recorded %q, want %q", origin, got, want)
		}
	}
}

func TestTheOriginSidecarMayNotBeAnInput(t *testing.T) {
	h := newHarness(t, 50)
	for _, input := range []*string{&h.examples, &h.questions} {
		// An input named "origin" beside --out would be the sidecar the run writes.
		sidecar := filepath.Join(filepath.Dir(h.out), "origin")
		data, _ := os.ReadFile(*input)
		_ = os.WriteFile(sidecar, data, 0o600)
		was := *input
		*input = sidecar
		code, _, stderr := h.run(t, "--origin", "manual")
		if code != exitInvalid || !strings.Contains(stderr, "origin") {
			t.Errorf("exit %d: %s", code, stderr)
		}
		if got, _ := os.ReadFile(sidecar); string(got) != string(data) {
			t.Error("the input was overwritten")
		}
		*input = was
		_ = os.Remove(sidecar)
	}
	if n := h.fake.calls.Load(); n != 0 {
		t.Errorf("%d requests before the refusal", n)
	}
}

func TestNoOriginIsWrittenUnlessAskedFor(t *testing.T) {
	h := newHarness(t, 400)
	if code, _, stderr := h.run(t, "--min-per-label", "10"); code != exitOK {
		t.Fatalf("exit %d: %s", code, stderr)
	}
	if _, err := os.Stat(filepath.Join(filepath.Dir(h.out), "origin")); !os.IsNotExist(err) {
		t.Errorf("an origin was written without --origin or --keep-results: %v", err)
	}
}

func TestPruningSparesADirectoryHoldingAnInput(t *testing.T) {
	root := t.TempDir()
	uid := func(i int) string { return fmt.Sprintf("00000000-0000-0000-0000-%012d", i) }
	for i := 1; i <= 3; i++ {
		dir := filepath.Join(root, uid(i))
		_ = os.MkdirAll(dir, 0o700)
		_ = os.WriteFile(filepath.Join(dir, "calibration.json"), []byte("{}"), 0o600)
		_ = os.WriteFile(filepath.Join(dir, "origin"), []byte("scheduled\n"), 0o600)
		at := time.Now().Add(time.Duration(i-10) * time.Hour)
		_ = os.Chtimes(filepath.Join(dir, "calibration.json"), at, at)
	}
	input := filepath.Join(root, uid(1), "examples.jsonl")
	_ = os.WriteFile(input, []byte("x"), 0o600)
	pruneResults(filepath.Join(root, uid(3)), 1, io.Discard, input)
	if _, err := os.Stat(input); err != nil {
		t.Errorf("pruning removed an input: %v", err)
	}
	if _, err := os.Stat(filepath.Join(root, uid(2))); !os.IsNotExist(err) {
		t.Errorf("an older result holding no input was kept: %v", err)
	}
}
