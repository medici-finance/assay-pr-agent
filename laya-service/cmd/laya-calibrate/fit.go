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
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

// split divides one question's examples into training and held-out sets. A distinct text is
// one unit, whatever labels it carries, so a finding posted in the same words on several changes,
// under either label, falls wholly in one part: the held-out check never measures what was
// trained on. Texts are taken in the order of a hash of the seed and the text, so the split
// depends on the seed and the examples, not on the file's line order.
//
// A text is held out while that keeps every label it carries within ceil(fraction * n) held-out
// examples. Then each label is given both sides where its texts allow: a label with no held-out
// text gets one moved from training, and one with no training text gets one moved back, as long
// as the move leaves no other label without that side. An option left without a side is
// named in the job's report, never in the calibration file (whose field set a rolled-back service
// must still read); fit refuses only a split with no held-out or no training examples.
func split(examples []*example, nOptions int, fraction float64, seed uint64) (train, holdout []*example) {
	groups := map[string][]*example{}
	counts := make([]int, nOptions)
	for _, ex := range examples {
		groups[ex.Text] = append(groups[ex.Text], ex)
		counts[ex.label]++
	}
	key := func(text string) string { return splitKey(seed, text) }
	order := make([]string, 0, len(groups))
	for text := range groups {
		order = append(order, text)
	}
	sort.Slice(order, func(i, j int) bool { return key(order[i]) < key(order[j]) })
	// Each text's examples per label, counted once.
	labelCounts := make(map[string][]int, len(groups))
	for text, group := range groups {
		n := make([]int, nOptions)
		for _, ex := range group {
			n[ex.label]++
		}
		labelCounts[text] = n
	}
	perLabel := func(text string) []int { return labelCounts[text] }
	want := make([]int, nOptions)
	for l := range want {
		want[l] = max(1, int(math.Ceil(fraction*float64(counts[l]))))
	}
	held := make([]int, nOptions)    // held-out examples per label
	trained := make([]int, nOptions) // training texts per label
	heldTexts := make([]int, nOptions)
	remaining := make([]int, nOptions) // texts of each label not yet placed
	for _, text := range order {
		for l, c := range perLabel(text) {
			if c > 0 {
				remaining[l]++
			}
		}
	}
	out := map[string]bool{}
	for _, text := range order {
		n := perLabel(text)
		fits := true
		for l, c := range n {
			// Within the share, and never a label's last text while it has none in training.
			if c > 0 && (held[l]+c > want[l] || (trained[l] == 0 && remaining[l] == 1)) {
				fits = false
			}
		}
		for l, c := range n {
			if c > 0 {
				remaining[l]--
			}
		}
		out[text] = fits
		for l, c := range n {
			if c == 0 {
				continue
			}
			if fits {
				held[l] += c
				heldTexts[l]++
			} else {
				trained[l]++
			}
		}
	}
	// move flips text to the other side for label target, if no label it carries is left without
	// its current side and no other label is taken past twice its share of held-out examples.
	move := func(text string, target int) bool {
		n := perLabel(text)
		for l, c := range n {
			if c > 0 && ((out[text] && heldTexts[l] == 1) || (!out[text] && trained[l] == 1)) {
				return false
			}
			// Into the holdout, a text may take its own label past its share (that is the
			// point of the move), and another label it carries to at most twice its share.
			if c > 0 && !out[text] && l != target && held[l]+c > 2*want[l] {
				return false
			}
		}
		for l, c := range n {
			if c == 0 {
				continue
			}
			if out[text] {
				heldTexts[l]--
				trained[l]++
				held[l] -= c
			} else {
				heldTexts[l]++
				trained[l]--
				held[l] += c
			}
		}
		out[text] = !out[text]
		return true
	}
	for l := 0; l < nOptions; l++ {
		for _, wantOut := range []bool{false, true} { // training first: a single text trains
			has := func() bool {
				if wantOut {
					return heldTexts[l] > 0
				}
				return trained[l] > 0
			}
			if has() || counts[l] == 0 {
				continue // nothing to repair: no sort
			}
			// The candidates with the fewest of the label's examples first, so a repair moves as
			// little as it can; ties in hash order.
			repairSorts++
			candidates := slices.Clone(order)
			slices.SortStableFunc(candidates, func(a, b string) int { return perLabel(a)[l] - perLabel(b)[l] })
			for _, text := range candidates {
				if has() {
					break
				}
				if out[text] != wantOut && perLabel(text)[l] > 0 {
					move(text, l)
				}
			}
		}
	}
	for _, text := range order {
		if out[text] {
			holdout = append(holdout, groups[text]...)
		} else {
			train = append(train, groups[text]...)
		}
	}
	return train, holdout
}

// coverageProblem is why a question's split is refused for leaving an option without a side,
// or "" when it covers every option or allow (--allow-uncovered) accepts it.
func coverageProblem(id string, s calibration.Split, allow bool) string {
	switch {
	case allow:
		return ""
	case len(s.HoldoutMissing) > 0:
		return fmt.Sprintf("%s: no held-out examples of %s, so the held-out check does not judge them; "+
			"pass --allow-uncovered to accept the fit anyway", id, strings.Join(s.HoldoutMissing, ", "))
	case len(s.TrainMissing) > 0:
		return fmt.Sprintf("%s: no training examples of %s; pass --allow-uncovered to accept the fit anyway",
			id, strings.Join(s.TrainMissing, ", "))
	}
	return ""
}

// repairSorts counts the candidate sorts split makes, for the test that a split needing no
// repair makes none.
var repairSorts int

func toExamples(xs []*example) []calibration.Example {
	out := make([]calibration.Example, len(xs))
	for i, x := range xs {
		out[i] = calibration.Example{P: x.probs, Label: x.label, Answer: x.answer, Answered: true, Orders: x.orders}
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
		// An option the split could not give both sides is reported, not refused: the fit is
		// one temperature for the question, and the other options still check it. With no
		// held-out examples at all there is nothing to check it on.
		switch {
		case len(holdout) == 0:
			problems = append(problems, fmt.Sprintf("%s: the split leaves no held-out examples; "+
				"the examples repeat too few distinct texts to check the fit", id))
			continue
		case len(train) == 0:
			problems = append(problems, fmt.Sprintf("%s: the split leaves no training examples", id))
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
			AtBound: calibration.AtBound(t),
			Examples: calibration.Split{Train: len(train), Holdout: len(holdout), PerLabel: perLabel,
				HoldoutMissing: missingFrom(holdout, labels), TrainMissing: missingFrom(train, labels)},
			Evidence: evidence,
			Train:    calibration.Comparison{Before: calibration.Baseline(tr), After: calibration.Measure(tr, t)},
			Holdout:  calibration.Comparison{Before: calibration.Baseline(ho), After: calibration.Measure(ho, t)},
		}
		// Full coverage is the default gate: an option the split left without a side is one the
		// held-out check does not judge, accepted only on request.
		if p := coverageProblem(id, qc.Examples, o.allowUncovered); p != "" {
			problems = append(problems, p)
			continue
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

// missingFrom names the options with no example in set, in option order; nil for none.
func missingFrom(set []*example, labels []string) []string {
	seen := make([]bool, len(labels))
	for _, x := range set {
		seen[x.label] = true
	}
	var out []string
	for i, l := range labels {
		if !seen[i] {
			out = append(out, l)
		}
	}
	return out
}

// splitKey orders texts for the split: a hash of the seed and the text.
func splitKey(seed uint64, text string) string {
	h := sha256.New()
	var s [8]byte
	binary.BigEndian.PutUint64(s[:], seed)
	h.Write(s[:])
	h.Write([]byte(text))
	return string(h.Sum(nil))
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
			if m := q.Examples.HoldoutMissing; len(m) > 0 {
				fmt.Fprintf(w, "  no held-out examples of %s: the held-out figures do not cover them (accepted with --allow-uncovered)\n", strings.Join(m, ", "))
			}
			if m := q.Examples.TrainMissing; len(m) > 0 {
				fmt.Fprintf(w, "  no training examples of %s (accepted with --allow-uncovered)\n", strings.Join(m, ", "))
			}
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
	if len(data)+1 > calibration.MaxFileBytes {
		return fmt.Errorf("the calibration is %d bytes, more than the 1 MiB the service reads", len(data)+1)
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
