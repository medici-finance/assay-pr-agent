package calibration

import (
	"math"
	"math/rand/v2"
	"testing"
)

func round4(x float64) float64 { return math.Round(x*1e4) / 1e4 }

// overconfident returns n examples of k options whose labels follow softmax(z) while the
// reported probabilities are softmax(sharpen * z), rounded to four decimals as laya rounds
// them: a model over-confident by a factor of sharpen.
func overconfident(n, k int, sharpen float64, seed uint64) []Example {
	r := rand.New(rand.NewPCG(seed, 7))
	out := make([]Example, n)
	for i := range out {
		z := make([]float64, k)
		for j := range z {
			z[j] = r.NormFloat64() * 1.2
		}
		truth := Apply(expAll(z), 1)
		u, label := r.Float64(), k-1
		for j, acc := 0, 0.0; j < k; j++ {
			acc += truth[j]
			if u < acc {
				label = j
				break
			}
		}
		for j := range z {
			z[j] *= sharpen
		}
		p := Apply(expAll(z), 1)
		for j := range p {
			p[j] = round4(p[j])
		}
		out[i] = Example{P: p, Label: label}
	}
	return out
}

func expAll(z []float64) []float64 {
	peak := math.Inf(-1)
	for _, v := range z {
		peak = math.Max(peak, v)
	}
	out := make([]float64, len(z))
	for i, v := range z {
		out[i] = math.Exp(v - peak)
	}
	return out
}

func TestFitRecoversTheTemperatureOfAnOverconfidentModel(t *testing.T) {
	for _, k := range []int{2, 4} {
		ex := overconfident(4000, k, 3, 1)
		got, err := Fit(ex)
		if err != nil {
			t.Fatal(err)
		}
		if got < 2.5 || got > 3.5 {
			t.Errorf("k=%d: fitted T=%.3f, want about 3", k, got)
		}
		before, after := Measure(ex, 1), Measure(ex, got)
		if !(after.NLL < before.NLL) || !(after.ECE < before.ECE) || !(after.Brier < before.Brier) {
			t.Errorf("k=%d: no improvement: before %+v after %+v", k, before, after)
		}
		if before.Accuracy != after.Accuracy {
			t.Errorf("k=%d: a temperature changed the accuracy: %v -> %v", k, before.Accuracy, after.Accuracy)
		}
	}
}

func TestFitLeavesACalibratedModelNearOne(t *testing.T) {
	got, err := Fit(overconfident(4000, 3, 1, 2))
	if err != nil {
		t.Fatal(err)
	}
	if got < 0.85 || got > 1.15 {
		t.Errorf("fitted T=%.3f for a calibrated model, want about 1", got)
	}
}

func TestFitFindsAnUnderconfidentModel(t *testing.T) {
	got, err := Fit(overconfident(4000, 2, 0.5, 3))
	if err != nil {
		t.Fatal(err)
	}
	if got > 0.65 || got < 0.4 {
		t.Errorf("fitted T=%.3f, want about 0.5", got)
	}
}

func TestFitStopsAtTheRangeWhenEveryAnswerIsRight(t *testing.T) {
	ex := []Example{{P: []float64{0.9, 0.1}, Label: 0}, {P: []float64{0.2, 0.8}, Label: 1}}
	got, err := Fit(ex)
	if err != nil {
		t.Fatal(err)
	}
	if got != MinTemperature || !AtBound(got) {
		t.Errorf("T=%v, want the lower bound %v", got, MinTemperature)
	}
}

func TestFitRefusesNoExamplesAndABadLabel(t *testing.T) {
	if _, err := Fit(nil); err != ErrNoExamples {
		t.Errorf("err = %v", err)
	}
	if _, err := Fit([]Example{{P: []float64{0.5, 0.5}, Label: 2}}); err == nil {
		t.Error("a label outside the options was accepted")
	}
}

func TestApplyIsTemperatureScalingOfTheLogits(t *testing.T) {
	z := []float64{2, -1, 0.5}
	p := Apply(expAll(z), 1)
	got := Apply(p, 2)
	want := Apply(expAll([]float64{1, -0.5, 0.25}), 1)
	for i := range want {
		if math.Abs(got[i]-want[i]) > 1e-12 {
			t.Fatalf("Apply(softmax(z), 2) = %v, want softmax(z/2) = %v", got, want)
		}
	}
	// T = 1 changes nothing above the floor; a rounded zero is read as the floor.
	same := Apply([]float64{0.25, 0.75}, 1)
	if math.Abs(same[0]-0.25) > 1e-12 {
		t.Errorf("Apply(p, 1) = %v", same)
	}
	zero := Apply([]float64{0, 1}, 2)
	if zero[0] <= 0 || math.IsNaN(zero[0]) {
		t.Errorf("a zero probability gave %v", zero)
	}
}

func TestMeasureFigures(t *testing.T) {
	ex := []Example{{P: []float64{0.8, 0.2}, Label: 0}, {P: []float64{0.6, 0.4}, Label: 1}}
	m := Measure(ex, 1)
	near := func(name string, got, want float64) {
		if math.Abs(got-want) > 1e-9 {
			t.Errorf("%s = %v, want %v", name, got, want)
		}
	}
	near("NLL", m.NLL, -(math.Log(0.8)+math.Log(0.4))/2)
	near("Brier", m.Brier, ((0.04+0.04)+(0.36+0.36))/2)
	near("Accuracy", m.Accuracy, 0.5)
	// Bins: 0.8 -> bin 12 (hit), 0.6 -> bin 9 (miss): |1-0.8|/2 + |0-0.6|/2.
	near("ECE", m.ECE, 0.1+0.3)
	if m.N != 2 {
		t.Errorf("N = %d", m.N)
	}
	if (Measure(nil, 1) != Metrics{}) {
		t.Error("no examples should measure zero")
	}
}

func TestConfidenceMatchesLaya(t *testing.T) {
	if got := Confidence(true, []float64{0.3, 0.7}); got != 0.7 {
		t.Errorf("yesno confidence %v", got)
	}
	if got := Confidence(false, []float64{0.5, 0.5}); math.Abs(got) > 1e-12 {
		t.Errorf("uniform choice confidence %v", got)
	}
	if got := Confidence(false, []float64{1, 0}); math.Abs(got-1) > 1e-9 {
		t.Errorf("certain choice confidence %v", got)
	}
}

func TestMeasureUsesTheGivenAnswerOnATie(t *testing.T) {
	ex := []Example{{P: []float64{0.5, 0.5}, Label: 1, Answer: 1, Answered: true}}
	if m := Measure(ex, 1); m.Accuracy != 1 {
		t.Errorf("accuracy %v; the answer given was the right option", m.Accuracy)
	}
	if m := Measure([]Example{{P: []float64{0.5, 0.5}, Label: 1}}, 1); m.Accuracy != 0 {
		t.Errorf("without an answer the first maximum is the pick, got accuracy %v", m.Accuracy)
	}
}

func TestMeasureScalesEachOrderThenAverages(t *testing.T) {
	// What callers do: calibrate each order's answer, then average the two.
	orders := [][]float64{{0.9, 0.1}, {0.3, 0.7}}
	ex := []Example{{P: []float64{0.6, 0.4}, Orders: orders, Label: 0}}
	a, b := Apply(orders[0], 2), Apply(orders[1], 2)
	want := -math.Log((a[0] + b[0]) / 2)
	if got := Measure(ex, 2).NLL; math.Abs(got-want) > 1e-12 {
		t.Errorf("NLL %v, want %v (scale each order, then average)", got, want)
	}
	if got := -math.Log(Apply(ex[0].P, 2)[0]); math.Abs(got-want) < 1e-3 {
		t.Fatalf("the test does not tell the two calculations apart: %v vs %v", got, want)
	}
}

func TestWithOrdersTheJudgedAnswerIsTheCallersPick(t *testing.T) {
	// One order sharply favours a, the other mildly favours b over c: the raw average picks a,
	// but after a large temperature the calibrated average picks c, which is what a caller reads.
	orders := [][]float64{{0.97, 0.01, 0.02}, {0.0, 0.55, 0.45}}
	ex := Example{P: []float64{0.485, 0.28, 0.235}, Orders: orders, Label: 2, Answer: 0, Answered: true}
	q := ex.Calibrated(10)
	if !(q[2] > q[0] && q[2] > q[1]) {
		t.Fatalf("the test does not reach a changed pick: %v", q)
	}
	if m := Measure([]Example{ex}, 10); m.Accuracy != 1 {
		t.Errorf("accuracy %v; the caller's pick at T=10 is c, the right option", m.Accuracy)
	}
	if m := Measure([]Example{ex}, 1); m.Accuracy != 0 {
		t.Errorf("accuracy %v at T=1, where the pick is the answered a", m.Accuracy)
	}
}

func TestARawTieKeepsTheServicesPickAfterCalibratingEachOrder(t *testing.T) {
	// Each order's rounded probabilities sum to 1.0001 and 0.9999; their raw average ties at
	// 0.5/0.5, and laya answered a. Renormalising each order moves the tie by about 1e-6.
	orders := [][]float64{{0.5064, 0.4937}, {0.4936, 0.5063}}
	ex := Example{P: []float64{0.5, 0.5}, Orders: orders, Label: 0, Answer: 0, Answered: true}
	if m := Measure([]Example{ex}, 1); m.Accuracy != 1 {
		t.Errorf("accuracy %v; a tie of rounded probabilities is the service's pick", m.Accuracy)
	}
}

func TestTheTieToleranceAppliesOnlyToARawTie(t *testing.T) {
	// No raw tie: laya answered a (0.367 against 0.354). At T=2 the calibrated average puts b
	// ahead of a by less than 1e-4; a caller reads b, so b is what is judged.
	orders := [][]float64{{0.196, 0.2803, 0.5237}, {0.5383, 0.4268, 0.0349}}
	ex := Example{P: []float64{0.36715, 0.35355, 0.2793}, Orders: orders, Label: 1, Answer: 0, Answered: true}
	q := ex.Calibrated(2)
	if !(q[1] > q[0] && q[1]-q[0] < tieTolerance) {
		t.Fatalf("the test does not reach a near-tie: %v", q)
	}
	if m := Measure([]Example{ex}, 2); m.Accuracy != 1 {
		t.Errorf("accuracy %v; without a raw tie the caller's pick b is judged", m.Accuracy)
	}
}

func TestTheBaselineJudgesTheRawAverageAndItsPick(t *testing.T) {
	// The reviewer's example: each order's rounded probabilities sum to 1.0001 and 0.9999. The
	// raw average, which a caller without a calibration reads, puts a first (0.46245 vs 0.4624);
	// renormalising each order would put b first. The uncalibrated baseline is the raw average.
	orders := [][]float64{{0.9, 0.05, 0.0501}, {0.0249, 0.8748, 0.1002}}
	ex := Example{P: []float64{0.46245, 0.4624, 0.07515}, Orders: orders, Label: 0, Answer: 0, Answered: true}
	if m := Baseline([]Example{ex}); m.Accuracy != 1 {
		t.Errorf("before accuracy %v; the raw average and the service's answer pick a, the right option", m.Accuracy)
	}
	if got, want := Baseline([]Example{ex}).NLL, -math.Log(Apply(ex.P, 1)[0]); math.Abs(got-want) > 1e-12 {
		t.Errorf("before NLL %v, want the raw average's %v", got, want)
	}
	// A loaded calibration of exactly T = 1 is still applied to each order, as a caller does.
	if m := Measure([]Example{ex}, 1); m.Accuracy != 0 {
		t.Errorf("Measure at T=1 judged %v; with a calibration loaded the per-order average picks b", m.Accuracy)
	}
}
