package calibration

import (
	"encoding/json"
	"strings"
	"testing"
)

var realQuestion = QuestionSpec{ID: "real", Type: "yesno",
	Instructions: "Is this a real defect?", Options: []string{"real", "nit"}}

func validFile() *File {
	return &File{
		Format: Format, Version: "20261129T120000Z-0123456789ab", Created: "2026-11-29T12:00:00Z",
		Model:      Model{Name: "convaiinnovations/laya", Revision: "abc"},
		DataSHA256: strings.Repeat("0", 64), ExampleCount: 60, Seed: 1, HoldoutFraction: 0.3,
		Questions: map[string]QuestionCalibration{"real": {
			Type: "yesno", Options: []string{"real", "nit"}, SpecSHA256: realQuestion.Digest(), Temperature: 2.5,
		}},
	}
}

func encode(t *testing.T, f *File) string {
	t.Helper()
	b, err := json.Marshal(f)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestReadRoundTrip(t *testing.T) {
	f, err := Read(strings.NewReader(encode(t, validFile())))
	if err != nil {
		t.Fatal(err)
	}
	if got, ok := f.Lookup(realQuestion); !ok || got != 2.5 {
		t.Errorf("Lookup = %v, %v", got, ok)
	}
}

func TestReadRefusesWhatTheServiceCannotUse(t *testing.T) {
	cases := map[string]func(*File){
		"format":           func(f *File) { f.Format = "other/v1" },
		"version":          func(f *File) { f.Version = "has space" },
		"created":          func(f *File) { f.Created = "yesterday" },
		"model":            func(f *File) { f.Model.Revision = "" },
		"no questions":     func(f *File) { f.Questions = nil },
		"temperature high": func(f *File) { q := f.Questions["real"]; q.Temperature = 50; f.Questions["real"] = q },
		"temperature zero": func(f *File) { q := f.Questions["real"]; q.Temperature = 0; f.Questions["real"] = q },
		"digest":           func(f *File) { q := f.Questions["real"]; q.SpecSHA256 = "x"; f.Questions["real"] = q },
		"type":             func(f *File) { q := f.Questions["real"]; q.Type = "free"; f.Questions["real"] = q },
		"yesno options":    func(f *File) { q := f.Questions["real"]; q.Options = []string{"a", "b", "c"}; f.Questions["real"] = q },
		"id": func(f *File) {
			f.Questions["bad id"] = f.Questions["real"]
		},
	}
	for name, mutate := range cases {
		f := validFile()
		mutate(f)
		if _, err := Read(strings.NewReader(encode(t, f))); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if _, err := Read(strings.NewReader(`{"format":"` + Format + `","temprature":1}`)); err == nil {
		t.Error("an unknown field was accepted")
	}
	if _, err := Read(strings.NewReader(encode(t, validFile()) + "{}")); err == nil {
		t.Error("trailing data was accepted")
	}
}

func TestLookupNeedsTheSameQuestion(t *testing.T) {
	f := validFile()
	reworded := realQuestion
	reworded.Instructions = "Is this a real bug?"
	relabelled := realQuestion
	relabelled.Options = []string{"nit", "real"}
	other := realQuestion
	other.ID = "severity"
	for name, q := range map[string]QuestionSpec{"reworded": reworded, "relabelled": relabelled, "other id": other} {
		if _, ok := f.Lookup(q); ok {
			t.Errorf("%s: calibrated", name)
		}
	}
	var none *File
	if _, ok := none.Lookup(realQuestion); ok {
		t.Error("a nil file calibrated")
	}
}

func TestDigestTreatsDefaultsAsTheirValues(t *testing.T) {
	a := QuestionSpec{ID: "x", Type: "yesno", Instructions: "Q?"}
	b := QuestionSpec{ID: "y", Type: "yesno", Instructions: "Q?", Options: []string{"yes", "no"}, Descriptions: map[string]string{}}
	if a.Digest() != b.Digest() {
		t.Error("default labels or empty descriptions changed the digest")
	}
	c := b
	c.Descriptions = map[string]string{"yes": "it holds"}
	if c.Digest() == b.Digest() {
		t.Error("a description did not change the digest")
	}
}

func TestLookupFindsTheReversedOrderOfAChoice(t *testing.T) {
	q := QuestionSpec{ID: "kind", Type: "choice", Instructions: "What kind?", Options: []string{"defect", "style"}}
	f := validFile()
	f.Questions["kind"] = QuestionCalibration{Type: "choice", Options: q.Options, SpecSHA256: q.Digest(), Temperature: 1.5}
	r := q
	r.ID, r.Options = "kind"+ReversedSuffix, []string{"style", "defect"}
	if got, ok := f.Lookup(r); !ok || got != 1.5 {
		t.Errorf("the reversed order was not calibrated: %v %v", got, ok)
	}
	other := r
	other.Instructions = "What sort?"
	if _, ok := f.Lookup(other); ok {
		t.Error("a reworded reversed question was calibrated")
	}
}
