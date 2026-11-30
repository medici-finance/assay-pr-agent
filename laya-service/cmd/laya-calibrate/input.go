package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

var errHelp = errors.New("help")

type options struct {
	examples, questions, out string
	endpoint                 string
	concurrency, retries     int
	timeout                  time.Duration
	holdout                  float64
	seed                     uint64
	minPerLabel              int
	minNLLGain               float64
	maxExamples              int
	maxInputBytes            int64
	allowPartial             bool
	allowUncovered           bool
	keepResults              int
	origin                   string
}

// Defaults, stated in the README. 25 per option is the least that leaves a few of each in the
// held-out split at 30%; it is a floor against fitting noise, not a guarantee of a good fit.
const (
	defaultEndpoint    = "http://laya.pr-agent.svc:8080"
	defaultConcurrency = 2
	defaultRetries     = 5
	defaultTimeout     = 90 * time.Second
	defaultHoldout     = 0.3
	defaultSeed        = 1
	defaultMinPerLabel = 25
	defaultMaxExamples = 20000
	// defaultMaxInputBytes bounds what the job holds in memory: the texts are kept for the whole
	// run. 64 MiB of examples and questions stays well under the CronJob's 512 MiB limit.
	defaultMaxInputBytes = 64 << 20
	// maxRetryAfter caps a server's Retry-After, so a bad header cannot park the job for hours.
	maxRetryAfter = 60 * time.Second
	// maxEvidenceBytes bounds one example's evidence, which the calibration file counts by value,
	// and maxEvidenceValues the distinct values per question, so the counts stay a small part of
	// the 1 MiB file (the exporter writes a handful).
	maxEvidenceBytes  = 64
	maxEvidenceValues = 100
	// maxStateBytes is the service's default state limit.
	maxStateBytes = 64 << 10
)

func parseFlags(args []string, stderr io.Writer) (options, error) {
	fs := flag.NewFlagSet("laya-calibrate", flag.ContinueOnError)
	fs.SetOutput(stderr)
	var o options
	endpoint := os.Getenv("LAYA_ENDPOINT")
	if endpoint == "" {
		endpoint = defaultEndpoint
	}
	fs.StringVar(&o.examples, "examples", "", "labelled examples, JSONL (required)")
	fs.StringVar(&o.questions, "questions", "", "the questions the examples answer, a JSON array of request questions (required)")
	fs.StringVar(&o.out, "out", "", "where to write the calibration file (required)")
	fs.StringVar(&o.endpoint, "endpoint", endpoint, "laya-service base URL (default $LAYA_ENDPOINT, else "+defaultEndpoint+")")
	fs.IntVar(&o.concurrency, "concurrency", defaultConcurrency, "requests in flight at once")
	fs.IntVar(&o.retries, "retries", defaultRetries, "retries per example after a 503, a 5xx or a connection error")
	fs.DurationVar(&o.timeout, "timeout", defaultTimeout, "timeout of one request")
	fs.Float64Var(&o.holdout, "holdout", defaultHoldout, "share of each option's examples held out to check the fit, in (0, 1)")
	fs.Uint64Var(&o.seed, "seed", defaultSeed, "seed of the held-out split")
	fs.IntVar(&o.minPerLabel, "min-per-label", defaultMinPerLabel, "refuse a question with fewer examples than this of any option")
	fs.Float64Var(&o.minNLLGain, "min-nll-gain", 0, "refuse a question whose held-out NLL falls by less than this (0: refuse only when it rises)")
	fs.IntVar(&o.maxExamples, "max-examples", defaultMaxExamples, "refuse an examples file with more lines than this")
	fs.Int64Var(&o.maxInputBytes, "max-input-bytes", defaultMaxInputBytes, "refuse examples and questions files larger than this together")
	fs.BoolVar(&o.allowPartial, "allow-partial", false, "write the questions that pass even when others are refused")
	fs.StringVar(&o.origin, "origin", "", `"manual" for a run started by hand (calibrate.sh), recorded beside the result so scheduled runs never prune it; empty is "scheduled"`)
	fs.IntVar(&o.keepResults, "keep-results", 0, "keep the newest N result directories (UID-named siblings of --out's directory, this run's counted), removing older ones; 0 keeps all")
	fs.BoolVar(&o.allowUncovered, "allow-uncovered", false, "accept a fit whose split leaves an option without held-out or training examples")
	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return o, errHelp
		}
		return o, err
	}
	switch {
	case fs.NArg() > 0:
		return o, fmt.Errorf("unexpected argument %q", fs.Arg(0))
	case o.examples == "" || o.questions == "" || o.out == "":
		return o, errors.New("--examples, --questions and --out are required")
	case o.concurrency < 1 || o.concurrency > 16:
		return o, errors.New("--concurrency must be 1 to 16")
	case o.retries < 0:
		return o, errors.New("--retries must not be negative")
	case o.timeout <= 0:
		return o, errors.New("--timeout must be positive")
	case math.IsNaN(o.holdout) || !(o.holdout > 0 && o.holdout < 1):
		return o, errors.New("--holdout must be between 0 and 1")
	case o.minPerLabel < 2:
		return o, errors.New("--min-per-label must be at least 2, so each split holds one")
	case math.IsNaN(o.minNLLGain) || math.IsInf(o.minNLLGain, 0) || o.minNLLGain < 0:
		// NaN would make every comparison with it false and so pass any fit.
		return o, errors.New("--min-nll-gain must be a finite number, 0 or more")
	case o.maxExamples < 1:
		return o, errors.New("--max-examples must be positive")
	case o.origin != "" && o.origin != "manual" && o.origin != "scheduled":
		return o, errors.New(`--origin must be "manual", "scheduled" or empty`)
	case o.keepResults < 0:
		return o, errors.New("--keep-results must not be negative")
	case o.maxInputBytes < 1:
		return o, errors.New("--max-input-bytes must be positive")
	}
	u, err := url.Parse(o.endpoint)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return o, fmt.Errorf("--endpoint %q is not an http(s) URL", o.endpoint)
	}
	o.endpoint = strings.TrimRight(o.endpoint, "/")
	for _, in := range []string{o.examples, o.questions} {
		if sameFile(o.out, in) {
			return o, fmt.Errorf("--out %s is the input %s; the run removes and replaces --out", o.out, in)
		}
		// The origin sidecar the run writes beside --out, when it writes one.
		if o.writesOrigin() && sameFile(originPath(o.out), in) {
			return o, fmt.Errorf("the origin file %s beside --out is the input %s; the run would overwrite it", originPath(o.out), in)
		}
	}
	return o, nil
}

// sameFile reports whether out names the file in does, by path or through a symbolic or hard
// link. An out that does not exist yet is no input.
func sameFile(out, in string) bool {
	a, err := os.Stat(out)
	if err != nil {
		return false
	}
	b, err := os.Stat(in)
	return err == nil && os.SameFile(a, b)
}

var questionID = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)

// readQuestions reads the questions file: a JSON array of request questions. It returns them by
// id and the SHA-256 of the file.
func readQuestions(path string) (map[string]calibration.QuestionSpec, string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, "", err
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	var list []calibration.QuestionSpec
	if err := dec.Decode(&list); err != nil {
		return nil, "", fmt.Errorf("invalid JSON: %v", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, "", errors.New("invalid JSON: unexpected data after the array")
	}
	if len(list) == 0 {
		return nil, "", errors.New("no questions")
	}
	out := make(map[string]calibration.QuestionSpec, len(list))
	for i, q := range list {
		if !questionID.MatchString(q.ID) || len(q.ID)+len(calibration.ReversedSuffix) > 64 {
			return nil, "", fmt.Errorf("[%d]: id %q must match %s and leave room for %q", i, q.ID, questionID, calibration.ReversedSuffix)
		}
		if strings.HasSuffix(q.ID, calibration.ReversedSuffix) {
			return nil, "", fmt.Errorf("[%d]: id %q ends in %q, which names the reversed order of another question", i, q.ID, calibration.ReversedSuffix)
		}
		if _, dup := out[q.ID]; dup {
			return nil, "", fmt.Errorf("[%d]: duplicate id %q", i, q.ID)
		}
		switch q.Type {
		case "choice", "score":
			if len(q.Options) < 2 {
				return nil, "", fmt.Errorf("question %q needs at least 2 options", q.ID)
			}
		case "yesno":
			return nil, "", fmt.Errorf("question %q: yesno questions are refused; laya's yes/no head answers inverted or "+
				"constant on review findings. Ask a two-option choice instead (laya-service/README.md, "+
				"\"How to query Laya for review findings\")", q.ID)
		default:
			return nil, "", fmt.Errorf("question %q: type must be choice, yesno or score", q.ID)
		}
		if strings.TrimSpace(q.Instructions) == "" {
			return nil, "", fmt.Errorf("question %q has no instructions", q.ID)
		}
		seen := map[string]bool{}
		for _, l := range q.Labels() {
			if seen[l] {
				return nil, "", fmt.Errorf("question %q: duplicate option %q", q.ID, l)
			}
			seen[l] = true
		}
		out[q.ID] = q
	}
	sum := sha256.Sum256(data)
	return out, hex.EncodeToString(sum[:]), nil
}

// record is one line of the examples file.
type record struct {
	Text     string `json:"text"`
	Question string `json:"question"`
	Label    string `json:"label"`
	Source   string `json:"source"`
	// Evidence is how the exporter arrived at the label; carried for the report, not fitted on.
	Evidence string `json:"evidence,omitempty"`
}

// example is one record with its option index and, once collected, the service's probabilities.
type example struct {
	record
	line   int
	label  int
	probs  []float64
	answer int // the option the service answered
	// orders are each option order's probabilities, by label, for a choice asked in both.
	orders [][]float64
}

// readExamples reads the JSONL examples file. Every line must parse and name a known question
// and one of its options; the first that does not stops the run, since a fit on silently
// dropped data would not be the fit the file describes. Blank lines are skipped.
func readExamples(path string, questions map[string]calibration.QuestionSpec, max int, maxBytes int64) ([]*example, string, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, "", err
	}
	defer f.Close()
	h := sha256.New()
	// The size was checked before reading; the limit also holds when the file grows meanwhile.
	limited := &io.LimitedReader{R: f, N: maxBytes + 1}
	sc := bufio.NewScanner(io.TeeReader(limited, h))
	// A line holds a text of up to maxStateBytes, which JSON escaping can make six times longer.
	sc.Buffer(make([]byte, 0, 64<<10), 6*maxStateBytes+64<<10)
	var out []*example
	n := 0
	for sc.Scan() {
		n++
		line := bytes.TrimSpace(sc.Bytes())
		if len(line) == 0 {
			continue
		}
		if len(out) >= max {
			return nil, "", fmt.Errorf("more than %d examples (raise --max-examples)", max)
		}
		dec := json.NewDecoder(bytes.NewReader(line))
		dec.DisallowUnknownFields()
		var r record
		if limited.N <= 0 {
			// The line may be cut where the limit fell: report the limit, not the cut.
			return nil, "", fmt.Errorf("the examples file is larger than --max-input-bytes %d", maxBytes)
		}
		if err := dec.Decode(&r); err != nil {
			return nil, "", fmt.Errorf("line %d: %v", n, err)
		}
		if _, err := dec.Token(); !errors.Is(err, io.EOF) {
			// A second value would be dropped while the data hash still covers it.
			return nil, "", fmt.Errorf("line %d: unexpected data after the example", n)
		}
		q, ok := questions[r.Question]
		if !ok {
			return nil, "", fmt.Errorf("line %d: question %q is not in the questions file", n, r.Question)
		}
		idx := -1
		for i, l := range q.Labels() {
			if l == r.Label {
				idx = i
			}
		}
		if idx < 0 {
			return nil, "", fmt.Errorf("line %d: label %q is not an option of %q (%s)", n, r.Label, r.Question, strings.Join(q.Labels(), ", "))
		}
		switch {
		case len(r.Evidence) > maxEvidenceBytes:
			// Each distinct evidence is a key in the calibration file: keep them short.
			return nil, "", fmt.Errorf("line %d: evidence is longer than %d bytes", n, maxEvidenceBytes)
		case strings.TrimSpace(r.Text) == "":
			return nil, "", fmt.Errorf("line %d: text is empty", n)
		case len(r.Text) > maxStateBytes:
			return nil, "", fmt.Errorf("line %d: text is longer than %d bytes", n, maxStateBytes)
		case !utf8.ValidString(r.Text):
			return nil, "", fmt.Errorf("line %d: text is not valid UTF-8", n)
		}
		out = append(out, &example{record: r, line: n, label: idx})
	}
	if err := sc.Err(); err != nil {
		return nil, "", fmt.Errorf("line %d: %v", n+1, err)
	}
	if limited.N <= 0 {
		return nil, "", fmt.Errorf("the examples file is larger than --max-input-bytes %d", maxBytes)
	}
	if len(out) == 0 {
		return nil, "", errors.New("no examples")
	}
	evidence := map[string]map[string]bool{}
	for _, ex := range out {
		if evidence[ex.Question] == nil {
			evidence[ex.Question] = map[string]bool{}
		}
		// No evidence is optional, and one "unspecified" count in the file, not a value.
		if ex.Evidence != "" {
			evidence[ex.Question][ex.Evidence] = true
			if len(evidence[ex.Question]) > maxEvidenceValues {
				return nil, "", fmt.Errorf("question %q has more than %d distinct evidence values; evidence names how a label was reached, not an example", ex.Question, maxEvidenceValues)
			}
		}
	}
	return out, hex.EncodeToString(h.Sum(nil)), nil
}

// writesOrigin reports whether the run records its origin beside the result: only when asked
// for, or when retention, which reads it, is on.
func (o options) writesOrigin() bool { return o.origin != "" || o.keepResults > 0 }

// originPath is the origin sidecar beside out.
func originPath(out string) string { return filepath.Join(filepath.Dir(out), "origin") }
