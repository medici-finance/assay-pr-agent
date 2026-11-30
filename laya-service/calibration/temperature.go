// Package calibration is temperature scaling for laya-service: the transform the service applies
// to an answer's probabilities, the fit that finds one temperature per question, the metrics that
// judge it, and the file that carries the result from the fitting job to the service.
//
// The service sees laya's probabilities, not its logits: laya-go decodes the logits inside the
// agent and returns softmax(z / T0) rounded to four decimals, T0 being the checkpoint's own
// temperature. log p is z / T0 plus a constant per row, and softmax ignores a constant, so
// softmax(log p / T) is softmax(z / (T0 * T)): temperature scaling on the logits, composed with
// the shipped temperature. The one difference is the rounding: a probability laya rounded to 0 is
// read as Floor, half the rounding unit, the largest value that rounds to 0. The fitting job
// works on the same rounded probabilities through the same function, so the temperature it fits
// is the one the service's transform needs.
package calibration

import (
	"errors"
	"math"
	"sort"
)

// Floor is the smallest probability Apply reads: half of laya's rounding unit of 1e-4.
const Floor = 5e-5

// The temperatures Fit searches and a file may hold. A fitted value at either end is reported.
const (
	MinTemperature = 0.1
	MaxTemperature = 10.0
)

// Apply returns softmax(log(max(p, Floor)) / t). t must be positive and finite; p is not changed.
func Apply(p []float64, t float64) []float64 {
	z := make([]float64, len(p))
	peak := math.Inf(-1)
	for i, v := range p {
		z[i] = math.Log(math.Max(v, Floor)) / t
		peak = math.Max(peak, z[i])
	}
	sum := 0.0
	for i := range z {
		z[i] = math.Exp(z[i] - peak)
		sum += z[i]
	}
	for i := range z {
		z[i] /= sum
	}
	return z
}

// Example is one labelled answer: the probabilities the service returned, in option order, and
// the index of the option that is right. Answer, when Answered, is the option the service
// answered; accuracy and ECE judge that pick, which on a tie of rounded probabilities can be
// another than the first maximum. A temperature keeps the order of the options, so the pick
// stays the same after it.
type Example struct {
	P        []float64
	Label    int
	Answer   int
	Answered bool
	// Orders, when set, are the answers to the same question in each option order, read by
	// label. A caller calibrates each order's answer and averages them, so the metrics and the
	// fit do the same: the average of Apply over the orders, not Apply of the average P.
	Orders [][]float64
}

// Calibrated is e's probabilities at temperature t, as a caller with a loaded calibration
// computes them: each order calibrated, then averaged. Baseline is what a caller reads without
// one.
func (e Example) Calibrated(t float64) []float64 {
	if len(e.Orders) == 0 {
		return Apply(e.P, t)
	}
	out := make([]float64, len(e.P))
	for _, o := range e.Orders {
		for i, v := range Apply(o, t) {
			out[i] += v / float64(len(e.Orders))
		}
	}
	return out
}

// Metrics are the four figures the job reports, each over a set of examples.
type Metrics struct {
	// NLL is the mean negative log-likelihood of the right option.
	NLL float64 `json:"nll"`
	// ECE is the expected calibration error of the top answer over ECEBins equal-width bins.
	ECE float64 `json:"ece"`
	// Brier is the mean over examples of sum_k (p_k - [k is right])^2.
	Brier float64 `json:"brier"`
	// Accuracy is the share of examples whose most probable option is the right one.
	Accuracy float64 `json:"accuracy"`
	// N is the number of examples.
	N int `json:"n"`
}

// tieTolerance is how far apart two options of a calibrated average may be and still count as
// the tie laya broke: the rounding unit of its probabilities.
const tieTolerance = 1e-4

// rawTie reports whether e's answer ties another option for the most probable of its raw average.
func rawTie(e Example) bool {
	top := 0.0
	for _, v := range e.P {
		top = math.Max(top, v)
	}
	tied := 0
	for _, v := range e.P {
		if v >= top-1e-12 {
			tied++
		}
	}
	return tied > 1 && e.P[e.Answer] >= top-1e-12
}

// ECEBins is the number of confidence bins ECE uses.
const ECEBins = 15

// Measure computes the metrics of examples at temperature t, as a caller with that calibration
// loaded reads them (each order calibrated, then averaged). For the figures without a
// calibration use Baseline: with orders, Measure at t = 1 is not the raw average. It returns
// zero metrics for no examples.
func Measure(examples []Example, t float64) Metrics {
	return measure(examples, func(e Example) []float64 { return e.Calibrated(t) }, false)
}

// Baseline is the metrics with no calibration loaded: the raw average P that a caller reads (not
// each order renormalised, which rounding can reorder), judged on the service's recorded answer.
func Baseline(examples []Example) Metrics {
	return measure(examples, func(e Example) []float64 { return Apply(e.P, 1) }, true)
}

func measure(examples []Example, probs func(Example) []float64, raw bool) Metrics {
	m := Metrics{N: len(examples)}
	if len(examples) == 0 {
		return m
	}
	var binConf, binAcc [ECEBins]float64
	var binN [ECEBins]int
	for _, e := range examples {
		q := probs(e)
		m.NLL -= math.Log(math.Max(q[e.Label], math.SmallestNonzeroFloat64))
		best := 0
		for i, v := range q {
			if v > q[best] {
				best = i
			}
		}
		if e.Answered && e.Answer >= 0 && e.Answer < len(q) {
			// The service's own pick: on a tie of rounded probabilities it is laya's choice.
			// With Orders, a temperature can change which option the averaged answer favours
			// (with three or more options), so the pick is the caller's, the most probable
			// option of the calibrated average, and the answer given only breaks a tie.
			// A raw tie moves by up to the rounding of each order once each is renormalised,
			// so on a tie of the raw average the answer given wins within that.
			// On the raw average the pick is the service's recorded answer.
			if len(e.Orders) == 0 || raw || q[e.Answer] >= q[best] || (rawTie(e) && q[e.Answer] >= q[best]-tieTolerance) {
				best = e.Answer
			}
		}
		for i, v := range q {
			d := v
			if i == e.Label {
				d = v - 1
			}
			m.Brier += d * d
		}
		hit := 0.0
		if best == e.Label {
			hit = 1
			m.Accuracy++
		}
		b := min(int(q[best]*ECEBins), ECEBins-1)
		binConf[b] += q[best]
		binAcc[b] += hit
		binN[b]++
	}
	n := float64(len(examples))
	for b := range binN {
		if binN[b] > 0 {
			m.ECE += math.Abs(binAcc[b]-binConf[b]) / n
		}
	}
	m.NLL /= n
	m.Brier /= n
	m.Accuracy /= n
	return m
}

// meanNLL is Measure's NLL alone, the quantity Fit minimises.
func meanNLL(examples []Example, t float64) float64 {
	s := 0.0
	for _, e := range examples {
		s -= math.Log(math.Max(e.Calibrated(t)[e.Label], math.SmallestNonzeroFloat64))
	}
	return s / float64(len(examples))
}

// ErrNoExamples is Fit's error for an empty set.
var ErrNoExamples = errors.New("calibration: no examples to fit")

// Fit returns the temperature in [MinTemperature, MaxTemperature] that minimises the mean NLL
// of examples, by golden-section search on log t. The NLL is convex in 1/t (it is -b*z_y +
// logsumexp(b*z) with b = 1/t), so it has one minimum along log t, which the search finds. With
// Orders the NLL is of an average of such softmaxes, which need not be convex; for two orders of
// one question, which answer alike up to the order bias, it has one minimum in practice. Should it
// have two, the search returns the minimum of the bracket it narrowed to, or an end of the range
// when that is lower, not necessarily the lower of the two.
func Fit(examples []Example) (float64, error) {
	if len(examples) == 0 {
		return 0, ErrNoExamples
	}
	for _, e := range examples {
		for _, o := range e.Orders {
			if len(o) != len(e.P) {
				return 0, errors.New("calibration: an example's orders do not have its options")
			}
		}
		if e.Label < 0 || e.Label >= len(e.P) {
			return 0, errors.New("calibration: an example's label is not one of its options")
		}
	}
	f := func(u float64) float64 { return meanNLL(examples, math.Exp(u)) }
	lo, hi := math.Log(MinTemperature), math.Log(MaxTemperature)
	phi := (math.Sqrt(5) - 1) / 2
	a, b := hi-phi*(hi-lo), lo+phi*(hi-lo)
	fa, fb := f(a), f(b)
	for hi-lo > 1e-7 {
		if fa <= fb {
			hi, b, fb = b, a, fa
			a = hi - phi*(hi-lo)
			fa = f(a)
		} else {
			lo, a, fa = a, b, fb
			b = lo + phi*(hi-lo)
			fb = f(b)
		}
	}
	u := (lo + hi) / 2
	// The search interval is closed: an end can beat every interior point it visited.
	best, fbest := math.Min(MaxTemperature, math.Max(MinTemperature, math.Exp(u))), f(u)
	for _, end := range []float64{MinTemperature, MaxTemperature} {
		if fe := f(math.Log(end)); fe < fbest {
			best, fbest = end, fe
		}
	}
	return best, nil
}

// AtBound reports whether a fitted temperature sits at an end of the search range, which means
// the true optimum may lie outside it.
func AtBound(t float64) bool {
	return t <= MinTemperature*1.0001 || t >= MaxTemperature*0.9999
}

// Confidence is laya's per-type confidence of probabilities p: 1 - H(p)/log(k) for a choice or a
// score, max(p_yes, 1 - p_yes) for a yes/no, each clipped to [0, 1].
func Confidence(yesno bool, p []float64) float64 {
	if yesno {
		return math.Max(p[0], 1-p[0])
	}
	if len(p) < 2 {
		return 1
	}
	h := 0.0
	for _, v := range p {
		h -= v * math.Log(math.Min(1, math.Max(1e-12, v)))
	}
	return math.Min(1, math.Max(0, 1-h/math.Log(float64(len(p)))))
}

// sortedKeys returns the keys of m in order.
func sortedKeys[V any](m map[string]V) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}
