package main

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

// severitySpec is the question of severityRequest, as a calibration file identifies it.
var severitySpec = calibration.QuestionSpec{ID: "severity", Type: "choice",
	Instructions: "How severe is this review finding?", Options: []string{"nit", "low", "medium", "high"},
	Descriptions: map[string]string{"nit": "style only"}}

func severityCalibration(t float64) *calibration.File {
	return &calibration.File{
		Format: calibration.Format, Version: "v-test", Created: "2026-11-29T12:00:00Z",
		Model: calibration.Model{Name: testModel.Name, Revision: testModel.Revision},
		Questions: map[string]calibration.QuestionCalibration{"severity": {
			Type: "choice", Options: severitySpec.Options, SpecSHA256: severitySpec.Digest(), Temperature: t}},
	}
}

func classifyWith(t *testing.T, cal *calibration.File, body string) ClassifyResponse {
	t.Helper()
	s := newTestServer(&stub{choice: []float64{0.05, 0.15, 0.6, 0.2}}, DefaultLimits)
	s.SetCalibration(cal)
	w := post(t, s.Handler(), body)
	if w.Code != 200 {
		t.Fatalf("got %d: %s", w.Code, w.Body)
	}
	if !strings.Contains(w.Body.String(), `"calibrated":`) {
		t.Errorf("the response does not say whether it is calibrated: %s", w.Body)
	}
	var resp ClassifyResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	// Probabilities has no decoder of its own: read them back by label, in option order.
	var raw struct {
		Answers []struct {
			Probabilities map[string]float64 `json:"probabilities"`
		} `json:"answers"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &raw); err != nil {
		t.Fatal(err)
	}
	labels := map[string][]string{"severity": severitySpec.Options, "sev": severitySpec.Options,
		"real": {"yes", "no"}, "effort": {"a", "b", "c"}}
	for i := range resp.Answers {
		ls := labels[resp.Answers[i].ID]
		if strings.Contains(body, `"critical"]`) {
			ls = []string{"nit", "low", "medium", "critical"}
		}
		ps := make([]float64, len(ls))
		for j, l := range ls {
			p, ok := raw.Answers[i].Probabilities[l]
			if !ok {
				t.Fatalf("answer %d has no probability for %q: %s", i, l, w.Body)
			}
			ps[j] = p
		}
		resp.Answers[i].Probabilities = Probabilities{Labels: ls, P: ps}
	}
	return resp
}

func TestCalibrationSoftensTheProbabilities(t *testing.T) {
	resp := classifyWith(t, severityCalibration(2), severityRequest)
	a := resp.Answers[0]
	if !resp.Calibrated || !a.Calibrated || resp.CalibrationVersion != "v-test" {
		t.Fatalf("not reported as calibrated: %+v", resp)
	}
	want := calibration.Apply([]float64{0.05, 0.15, 0.6, 0.2}, 2)
	for i, p := range a.Probabilities.P {
		if math.Abs(p-want[i]) > 1e-4 {
			t.Errorf("p[%d] = %v, want %v", i, p, want[i])
		}
	}
	if a.Answer != "medium" {
		t.Errorf("a temperature changed the answer to %q", a.Answer)
	}
	if math.Abs(a.AnswerConfidence-want[2]) > 1e-4 || a.AnswerConfidence >= 0.6 {
		t.Errorf("answer_confidence %v, want %v", a.AnswerConfidence, want[2])
	}
	if math.Abs(a.Confidence-calibration.Confidence(false, want)) > 1e-4 {
		t.Errorf("confidence %v not recomputed", a.Confidence)
	}
}

func TestCalibrationIsSkippedWhenItCannotApply(t *testing.T) {
	cases := map[string]struct {
		cal  *calibration.File
		body string
	}{
		"no file":    {nil, severityRequest},
		"opted out":  {severityCalibration(2), strings.Replace(severityRequest, `{"state"`, `{"calibrate": false, "state"`, 1)},
		"reworded":   {severityCalibration(2), strings.Replace(severityRequest, "How severe", "How bad", 1)},
		"relabelled": {severityCalibration(2), strings.Replace(severityRequest, `"high"]`, `"critical"]`, 1)},
		"other id":   {severityCalibration(2), strings.Replace(severityRequest, `"id": "severity"`, `"id": "sev"`, 1)},
	}
	for name, tc := range cases {
		resp := classifyWith(t, tc.cal, tc.body)
		if resp.Calibrated || resp.Answers[0].Calibrated || resp.CalibrationVersion != "" {
			t.Errorf("%s: reported as calibrated: %+v", name, resp)
		}
		if p := resp.Answers[0].Probabilities.P; p[2] != 0.6 {
			t.Errorf("%s: probabilities changed: %v", name, p)
		}
	}
}

func TestCalibrationOfSomeQuestionsOnly(t *testing.T) {
	body := `{"state": "x", "questions": [
	  {"id": "severity", "type": "choice", "instructions": "How severe is this review finding?",
	   "options": ["nit", "low", "medium", "high"], "descriptions": {"nit": "style only"}},
	  {"id": "real", "type": "yesno", "instructions": "Is it real?"}]}`
	resp := classifyWith(t, severityCalibration(2), body)
	if resp.Calibrated || !resp.Answers[0].Calibrated || resp.Answers[1].Calibrated || resp.CalibrationVersion != "v-test" {
		t.Errorf("mixed calibration misreported: %+v", resp)
	}
}

func TestCalibrationOfYesNoAndScore(t *testing.T) {
	yes := calibration.QuestionSpec{ID: "real", Type: "yesno", Instructions: "Is it real?"}
	score := calibration.QuestionSpec{ID: "effort", Type: "score", Instructions: "Effort?", Options: []string{"a", "b", "c"}}
	cal := severityCalibration(2)
	cal.Questions["real"] = calibration.QuestionCalibration{Type: "yesno", Options: []string{"yes", "no"}, SpecSHA256: yes.Digest(), Temperature: 2}
	cal.Questions["effort"] = calibration.QuestionCalibration{Type: "score", Options: score.Options, SpecSHA256: score.Digest(), Temperature: 0.5}
	body := `{"state": "x", "questions": [{"id": "real", "type": "yesno", "instructions": "Is it real?"},
	  {"id": "effort", "type": "score", "instructions": "Effort?", "options": ["a", "b", "c"]}]}`
	resp := classifyWith(t, cal, body)
	if !resp.Calibrated {
		t.Fatalf("not calibrated: %+v", resp)
	}
	real := resp.Answers[0]
	// The stub says yes at 0.8123; sigmoid(logit/2) = sqrt(p) / (sqrt(p) + sqrt(1-p)).
	want := math.Sqrt(0.8123) / (math.Sqrt(0.8123) + math.Sqrt(1-0.8123))
	if math.Abs(real.Probabilities.P[0]-want) > 1e-4 || real.Answer != "yes" {
		t.Errorf("yesno: %+v, want p(yes) %v", real, want)
	}
	if math.Abs(real.Confidence-math.Max(want, 1-want)) > 1e-4 {
		t.Errorf("yesno confidence %v", real.Confidence)
	}
	effort := resp.Answers[1]
	// The stub puts all the mass on the top level; a temperature below 1 keeps it there.
	if effort.Score == nil || math.Abs(*effort.Score-2) > 1e-3 || effort.Answer != "c" {
		t.Errorf("score: %+v", effort)
	}
}

func writeCalibration(t *testing.T, f *calibration.File) string {
	t.Helper()
	b, err := json.Marshal(f)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "calibration.json")
	if err := os.WriteFile(path, b, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadCalibration(t *testing.T) {
	if cal, note := loadCalibration("", testModel); cal != nil || note != "" {
		t.Errorf("no path: %v %q", cal, note)
	}
	good := writeCalibration(t, severityCalibration(2))
	if cal, note := loadCalibration(good, testModel); cal == nil || !strings.Contains(note, "loaded") {
		t.Errorf("a matching file was not loaded: %q", note)
	}
	refused := map[string]struct {
		path  string
		model ResponseModel
		says  string
	}{
		"missing":         {filepath.Join(t.TempDir(), "absent.json"), testModel, "no such file"},
		"other revision":  {good, ResponseModel{Name: testModel.Name, Revision: "other"}, "fitted for"},
		"other model":     {good, ResponseModel{Name: "someone/else", Revision: testModel.Revision}, "fitted for"},
		"unknown":         {good, ResponseModel{Name: testModel.Name, Revision: "unknown"}, "revision is unknown"},
		"invalid":         {writeCalibration(t, &calibration.File{Format: "x"}), testModel, "format"},
		"bad temperature": {writeCalibration(t, severityCalibration(0.01)), testModel, "not loaded"},
	}
	for name, tc := range refused {
		cal, note := loadCalibration(tc.path, tc.model)
		if cal != nil || !strings.Contains(note, "not loaded") || !strings.Contains(note, tc.says) {
			t.Errorf("%s: loaded=%v note=%q", name, cal != nil, note)
		}
	}
}
