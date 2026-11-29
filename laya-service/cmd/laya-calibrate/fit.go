package main

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

// split divides one question's examples into training and held-out sets, per option, so each
// option is represented in both. Within an option the distinct texts are ordered by a hash of the
// seed and the text, so the split depends on the seed and the examples, not on the file's line
// order, and a finding posted in the same words on several changes falls wholly in one part:
// the held-out check never measures what was trained on. A text that carries two labels goes to
// the side its first label put it on. Each option holds out whole texts, in that order, while they
// fit within ceil(fraction * n) examples, and always keeps one text for training; fit refuses a
// question whose held-out part lacks an option.
func split(examples []*example, nOptions int, fraction float64, seed uint64) (train, holdout []*example) {
	byLabel := make([]map[string][]*example, nOptions)
	counts := make([]int, nOptions)
	for _, ex := range examples {
		if byLabel[ex.label] == nil {
			byLabel[ex.label] = map[string][]*example{}
		}
		byLabel[ex.label][ex.Text] = append(byLabel[ex.label][ex.Text], ex)
		counts[ex.label]++
	}
	key := func(text string) string {
		h := sha256.New()
		var s [8]byte
		binary.BigEndian.PutUint64(s[:], seed)
		h.Write(s[:])
		h.Write([]byte(text))
		return string(h.Sum(nil))
	}
	side := map[string]bool{} // text -> held out, once decided
	for label, texts := range byLabel {
		if len(texts) == 0 {
			continue
		}
		order := make([]string, 0, len(texts))
		for text := range texts {
			order = append(order, text)
		}
		sort.Slice(order, func(i, j int) bool { return key(order[i]) < key(order[j]) })
		want := max(1, int(math.Ceil(fraction*float64(counts[label]))))
		held, trained := 0, 0
		for i, text := range order {
			group := texts[text]
			out, decided := side[text]
			if !decided {
				last := i == len(order)-1 && trained == 0
				out = !last && held+len(group) <= want
				side[text] = out
			}
			if out {
				holdout = append(holdout, group...)
				held += len(group)
			} else {
				train = append(train, group...)
				trained += len(group)
			}
		}
	}
	return train, holdout
}

func toExamples(xs []*example) []calibration.Example {
	out := make([]calibration.Example, len(xs))
	for i, x := range xs {
		out[i] = calibration.Example{P: x.probs, Label: x.label, Answer: x.answer, Answered: true}
	}
	return out
}

// fit fits each question that has examples, and returns the calibration of those that pass with
// the reasons the others were refused. It returns a nil calibration when none passes.
func fit(examples []*example, questions map[string]calibration.QuestionSpec, o options, model calibration.Model,
	dataHash, questionsHash string, now time.Time) (*calibration.File, []string) {
	// Every configured question, examples or not: one with none is refused like one with too few.
	byQuestion := map[string][]*example{}
	for id := range questions {
		byQuestion[id] = nil
	}
	for _, ex := range examples {
		byQuestion[ex.Question] = append(byQuestion[ex.Question], ex)
	}
	cal := &calibration.File{
		Format:          calibration.Format,
		Version:         now.Format("20060102T150405Z") + "-" + dataHash[:12],
		Created:         now.Format(time.RFC3339),
		Model:           model,
		DataSHA256:      dataHash,
		QuestionsSHA256: questionsHash,
		ExampleCount:    len(examples),
		Seed:            o.seed,
		HoldoutFraction: o.holdout,
		Questions:       map[string]calibration.QuestionCalibration{},
	}
	var problems []string
	ids := make([]string, 0, len(byQuestion))
	for id := range byQuestion {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	for _, id := range ids {
		q, xs := questions[id], byQuestion[id]
		labels := q.Labels()
		perLabel, evidence := map[string]int{}, map[string]int{}
		for _, l := range labels {
			perLabel[l] = 0
		}
		for _, ex := range xs {
			perLabel[labels[ex.label]]++
			source := ex.Evidence
			if source == "" {
				source = "unspecified"
			}
			evidence[source]++
		}
		var short []string
		for _, l := range labels {
			if perLabel[l] < o.minPerLabel {
				short = append(short, fmt.Sprintf("%q has %d", l, perLabel[l]))
			}
		}
		if len(short) > 0 {
			problems = append(problems, fmt.Sprintf("%s: too few examples (at least %d of each option needed): %s",
				id, o.minPerLabel, strings.Join(short, ", ")))
			continue
		}
		train, holdout := split(xs, len(labels), o.holdout, o.seed)
		if missing := missingLabels(holdout, train, labels); missing != "" {
			problems = append(problems, fmt.Sprintf("%s: the split leaves no examples of %s on one side; "+
				"its examples repeat too few distinct texts to check the fit", id, missing))
			continue
		}
		tr, ho := toExamples(train), toExamples(holdout)
		t, err := calibration.Fit(tr)
		if err != nil {
			problems = append(problems, fmt.Sprintf("%s: %v", id, err))
			continue
		}
		t = round6(t) // the value written is the value measured
		qc := calibration.QuestionCalibration{
			Type: q.Type, Options: labels, SpecSHA256: q.Digest(), Temperature: t,
			AtBound:  calibration.AtBound(t),
			Examples: calibration.Split{Train: len(train), Holdout: len(holdout), PerLabel: perLabel},
			Evidence: evidence,
			Train:    calibration.Comparison{Before: calibration.Measure(tr, 1), After: calibration.Measure(tr, t)},
			Holdout:  calibration.Comparison{Before: calibration.Measure(ho, 1), After: calibration.Measure(ho, t)},
		}
		before, after := qc.Holdout.Before.NLL, qc.Holdout.After.NLL
		if after > before-o.minNLLGain {
			problems = append(problems, fmt.Sprintf("%s: held-out NLL %.4f -> %.4f at T=%.3f does not improve by at least %g",
				id, before, after, t, o.minNLLGain))
			continue
		}
		cal.Questions[id] = qc
	}
	if len(cal.Questions) == 0 {
		return nil, problems
	}
	return cal, problems
}

// missingLabels names the options with no example in holdout or none in train.
func missingLabels(holdout, train []*example, labels []string) string {
	in := func(set []*example, label int) bool {
		for _, x := range set {
			if x.label == label {
				return true
			}
		}
		return false
	}
	var out []string
	for i, l := range labels {
		if !in(holdout, i) || !in(train, i) {
			out = append(out, fmt.Sprintf("%q", l))
		}
	}
	return strings.Join(out, ", ")
}

func round6(x float64) float64 { return math.Round(x*1e6) / 1e6 }

func writeReport(w io.Writer, cal *calibration.File, problems []string) {
	if cal != nil {
		fmt.Fprintf(w, "calibration %s for %s@%s from %d examples\n", cal.Version, cal.Model.Name, cal.Model.Revision, cal.ExampleCount)
		ids := make([]string, 0, len(cal.Questions))
		for id := range cal.Questions {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			q := cal.Questions[id]
			bound := ""
			if q.AtBound {
				bound = " (at the end of the search range)"
			}
			fmt.Fprintf(w, "%s: T=%.3f%s, train %d, held out %d\n", id, q.Temperature, bound, q.Examples.Train, q.Examples.Holdout)
			var sources []string
			for _, s := range sortedKeys(q.Evidence) {
				sources = append(sources, fmt.Sprintf("%s %d", s, q.Evidence[s]))
			}
			fmt.Fprintf(w, "  labels from: %s\n", strings.Join(sources, ", "))
			for _, row := range []struct {
				name string
				m    calibration.Metrics
			}{{"held out, before", q.Holdout.Before}, {"held out, after ", q.Holdout.After}} {
				fmt.Fprintf(w, "  %s  NLL %.4f  ECE %.4f  Brier %.4f  accuracy %.4f\n", row.name, row.m.NLL, row.m.ECE, row.m.Brier, row.m.Accuracy)
			}
		}
	}
	for _, p := range problems {
		fmt.Fprintf(w, "refused %s\n", p)
	}
}

// writeFile writes the calibration next to path and renames it into place, so a reader never
// sees half a file.
func writeFile(path string, cal *calibration.File) error {
	if err := cal.Validate(); err != nil {
		return fmt.Errorf("the calibration does not validate: %v", err)
	}
	data, err := json.MarshalIndent(cal, "", "  ")
	if err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), ".laya-calibration-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(append(data, '\n')); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Chmod(0o644); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

func sortedKeys(m map[string]int) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}
