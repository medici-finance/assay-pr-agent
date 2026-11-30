package calibration

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"regexp"
	"sort"
	"strings"
	"time"
)

// MaxFileBytes is the largest calibration file Read accepts; the job writes none larger.
const MaxFileBytes = 1 << 20

// Format names the calibration file layout this package writes and reads.
const Format = "laya-service-calibration/v1"

// QuestionSpec is one question as a client sends it to POST /v1/classify, with the same JSON
// field names, so a spec in a questions file is also a request question.
type QuestionSpec struct {
	ID           string            `json:"id"`
	Type         string            `json:"type"`
	Instructions string            `json:"instructions"`
	Options      []string          `json:"options,omitempty"`
	Descriptions map[string]string `json:"descriptions,omitempty"`
}

// Labels are the option labels answers are reported under, in option order: Options, or
// ["yes", "no"] for a yes/no question that gives none.
func (q QuestionSpec) Labels() []string {
	if q.Type == "yesno" && len(q.Options) == 0 {
		return []string{"yes", "no"}
	}
	return q.Options
}

// Digest identifies what the model is asked: the type, the instructions, the labels and their
// descriptions, but not the id. A temperature fitted for one wording is applied only to a
// request that asks exactly that, since it is a property of the question as well as the model.
// A choice's labels are taken in sorted order, so a question asked in either option order (as
// the calibration job asks it, to cancel laya's first-option bias) has one digest; a score's
// levels keep their order, which is their meaning.
func (q QuestionSpec) Digest() string {
	desc := q.Descriptions
	if len(desc) == 0 {
		desc = nil
	}
	labels := q.Labels()
	if q.Type == "choice" {
		labels = append([]string(nil), labels...)
		sort.Strings(labels)
	}
	// encoding/json writes map keys sorted, so the encoding is canonical.
	b, _ := json.Marshal(struct {
		Type         string            `json:"type"`
		Instructions string            `json:"instructions"`
		Options      []string          `json:"options"`
		Descriptions map[string]string `json:"descriptions"`
	}{q.Type, q.Instructions, labels, desc})
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// Model names the checkpoint a calibration was fitted for, as the service reports it.
type Model struct {
	Name     string `json:"name"`
	Revision string `json:"revision"`
}

// Split is how many examples each part held, overall and per label.
type Split struct {
	Train    int            `json:"train"`
	Holdout  int            `json:"holdout"`
	PerLabel map[string]int `json:"per_label"`
	// HoldoutMissing and TrainMissing name the options with no example on that side: when an
	// option's examples share texts with others, the split cannot always give it both. Its
	// held-out figures are then not part of the check, which the others still make. They are
	// for the job's report only, never written: the service's reader refuses unknown fields, so
	// a new key in the file would make a rolled-back service refuse the whole calibration.
	HoldoutMissing []string `json:"-"`
	TrainMissing   []string `json:"-"`
}

// Comparison is one set of examples measured before and after the temperature.
type Comparison struct {
	Before Metrics `json:"before"`
	After  Metrics `json:"after"`
}

// QuestionCalibration is the fitted temperature of one question and what it was judged on.
type QuestionCalibration struct {
	Type        string   `json:"type"`
	Options     []string `json:"options"`
	SpecSHA256  string   `json:"spec_sha256"`
	Temperature float64  `json:"temperature"`
	// AtBound is set when the fit stopped at an end of [MinTemperature, MaxTemperature].
	AtBound  bool  `json:"at_bound,omitempty"`
	Examples Split `json:"examples"`
	// Evidence counts the examples by how their label was reached (the examples' "evidence",
	// "unspecified" when they give none), so a fit on derived labels reads as one.
	Evidence map[string]int `json:"evidence,omitempty"`
	Train    Comparison     `json:"train"`
	Holdout  Comparison     `json:"holdout"`
}

// File is a calibration: one temperature per question id, for one model revision.
type File struct {
	Format  string `json:"format"`
	Version string `json:"version"`
	Created string `json:"created"`
	Model   Model  `json:"model"`
	// DataSHA256 is the SHA-256 of the examples file as read; QuestionsSHA256 of the questions file.
	DataSHA256      string `json:"data_sha256"`
	QuestionsSHA256 string `json:"questions_sha256"`
	ExampleCount    int    `json:"example_count"`
	// Seed and HoldoutFraction reproduce the split.
	Seed            uint64                         `json:"seed"`
	HoldoutFraction float64                        `json:"holdout_fraction"`
	Questions       map[string]QuestionCalibration `json:"questions"`
}

var (
	hex64      = regexp.MustCompile(`^[0-9a-f]{64}$`)
	questionID = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)
	versionRE  = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
)

// Validate checks everything the service relies on: the format, a model, and for each question
// an id the service accepts, a known type, at least two distinct labels, a digest and a finite
// temperature within range.
func (f *File) Validate() error {
	if f.Format != Format {
		return fmt.Errorf("format is %q, not %q", f.Format, Format)
	}
	if !versionRE.MatchString(f.Version) {
		return fmt.Errorf("version %q must be 1 to 64 characters from A-Z a-z 0-9 _ . : -", f.Version)
	}
	if _, err := time.Parse(time.RFC3339, f.Created); err != nil {
		return fmt.Errorf("created: %v", err)
	}
	if f.Model.Name == "" || f.Model.Revision == "" {
		return errors.New("model name and revision are required")
	}
	if len(f.Questions) == 0 {
		return errors.New("no questions")
	}
	for _, id := range sortedKeys(f.Questions) {
		q := f.Questions[id]
		if !questionID.MatchString(id) {
			return fmt.Errorf("question id %q is not one the service accepts", id)
		}
		switch q.Type {
		case "choice", "yesno", "score":
		default:
			return fmt.Errorf("question %q: unknown type %q", id, q.Type)
		}
		if len(q.Options) < 2 || (q.Type == "yesno" && len(q.Options) != 2) {
			return fmt.Errorf("question %q: %d options", id, len(q.Options))
		}
		seen := map[string]bool{}
		for _, o := range q.Options {
			if seen[o] {
				return fmt.Errorf("question %q: duplicate option %q", id, o)
			}
			seen[o] = true
		}
		if !hex64.MatchString(q.SpecSHA256) {
			return fmt.Errorf("question %q: spec_sha256 must be 64 lower-case hex digits", id)
		}
		t := q.Temperature
		if math.IsNaN(t) || t < MinTemperature || t > MaxTemperature {
			return fmt.Errorf("question %q: temperature %v is outside [%g, %g]", id, t, MinTemperature, MaxTemperature)
		}
	}
	return nil
}

// Read decodes and validates a calibration file. Unknown fields are refused, as the service
// refuses them in a request: a misspelt key is an error, not a silently missing temperature.
func Read(r io.Reader) (*File, error) {
	data, err := io.ReadAll(io.LimitReader(r, MaxFileBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > MaxFileBytes {
		return nil, errors.New("calibration file is larger than 1 MiB")
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	var f File
	if err := dec.Decode(&f); err != nil {
		return nil, fmt.Errorf("invalid JSON: %v", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("invalid JSON: unexpected data after the object")
	}
	if err := f.Validate(); err != nil {
		return nil, err
	}
	return &f, nil
}

// ReversedSuffix names a choice question asked in the reverse option order next to the original
// in one request ("kind" and "kind.reversed"), as the calibration job asks and callers are told
// to, so that laya's first-option bias cancels in the average.
const ReversedSuffix = ".reversed"

// Lookup returns the temperature for a question, or false when the file has none for its id, or
// has one fitted for a different wording, type or labels. A choice question "<id>.reversed" uses
// the temperature of "<id>" when the file has no entry of its own: its digest, which ignores the
// option order, must still match.
func (f *File) Lookup(q QuestionSpec) (float64, bool) {
	if f == nil {
		return 0, false
	}
	c, ok := f.Questions[q.ID]
	if !ok && q.Type == "choice" && strings.HasSuffix(q.ID, ReversedSuffix) {
		c, ok = f.Questions[strings.TrimSuffix(q.ID, ReversedSuffix)]
	}
	if !ok || c.Type != q.Type || c.SpecSHA256 != q.Digest() {
		return 0, false
	}
	return c.Temperature, true
}
