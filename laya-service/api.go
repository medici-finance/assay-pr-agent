package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/NandhaKishorM/laya/laya-go/schema"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

// Question types this service accepts. yesno is laya's "noul".
const (
	typeChoice = "choice"
	typeYesNo  = "yesno"
	typeScore  = "score"
)

// Limits bounds one request. Every field must be positive.
type Limits struct {
	MaxBodyBytes        int64
	MaxStateBytes       int
	MaxQuestions        int
	MaxOptions          int
	MaxInstructionBytes int
	MaxLabelBytes       int
}

// DefaultLimits are the limits used when the environment sets none. The English checkpoint reads
// at most 512 tokens per question, so a longer state is truncated (and reported as such in
// usage); the state cap only stops a client from making the tokenizer chew on megabytes.
var DefaultLimits = Limits{
	MaxBodyBytes:        256 << 10,
	MaxStateBytes:       64 << 10,
	MaxQuestions:        8,
	MaxOptions:          32,
	MaxInstructionBytes: 2048,
	MaxLabelBytes:       256,
}

var questionID = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)

// ClassifyRequest is the body of POST /v1/classify.
type ClassifyRequest struct {
	State     *string           `json:"state"`
	Questions []RequestQuestion `json:"questions"`
	// Calibrate false asks for the model's own probabilities even when a calibration is loaded;
	// the calibration job asks this way, so it never fits on top of an earlier fit.
	Calibrate *bool `json:"calibrate"`
}

// RequestQuestion is one question. Options are the answer labels: for a choice the options to pick
// from, for a score the ordered levels (index 0 first), for a yesno the optional pair of labels
// [yes-label, no-label] the answer is reported under (default ["yes", "no"]). Descriptions map a
// label to the text the model is shown for it (choice and yesno only).
type RequestQuestion struct {
	ID           string            `json:"id"`
	Type         string            `json:"type"`
	Instructions string            `json:"instructions"`
	Options      []string          `json:"options"`
	Descriptions map[string]string `json:"descriptions"`
}

// RequestError is a client error: the request is refused with its status and message.
type RequestError struct {
	Status  int
	Message string
}

func (e *RequestError) Error() string { return e.Message }

func badRequest(format string, args ...any) *RequestError {
	return &RequestError{Status: 400, Message: fmt.Sprintf(format, args...)}
}

// question is one validated question: what to ask the model and how to report its answer.
type question struct {
	id     string
	typ    string
	labels []string // response labels, in option order; yesno: [yes, no]
	spec   calibration.QuestionSpec
}

// parsedRequest is a validated request.
type parsedRequest struct {
	state     string
	questions []question
	schema    schema.Questions
	calibrate bool
}

// decodeRequest reads and validates one request body, which must already be bounded by the caller.
func decodeRequest(body io.Reader, lim Limits) (*parsedRequest, error) {
	data, err := io.ReadAll(io.LimitReader(body, lim.MaxBodyBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > lim.MaxBodyBytes {
		return nil, &RequestError{Status: 413, Message: fmt.Sprintf("request body is larger than %d bytes", lim.MaxBodyBytes)}
	}
	// encoding/json would replace invalid bytes in a string with U+FFFD and classify altered text.
	if !utf8.Valid(data) {
		return nil, badRequest("request body is not valid UTF-8")
	}
	// It does the same with an escaped lone surrogate (\ud800), which is valid UTF-8 on the wire.
	if loneSurrogate(data) {
		return nil, badRequest("request body escapes a lone UTF-16 surrogate")
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	var req ClassifyRequest
	if err := dec.Decode(&req); err != nil {
		return nil, badRequest("invalid JSON body: %v", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, badRequest("invalid JSON body: unexpected data after the request object")
	}
	return validate(&req, lim)
}

// loneSurrogate reports whether a JSON text escapes a UTF-16 surrogate that is not half of a
// high-low pair. It reads escapes only inside strings; anything malformed is left to the decoder.
func loneSurrogate(data []byte) bool {
	hex4 := func(i int) (rune, bool) {
		if i+6 > len(data) || data[i] != '\\' || data[i+1] != 'u' {
			return 0, false
		}
		n, err := strconv.ParseUint(string(data[i+2:i+6]), 16, 16)
		return rune(n), err == nil
	}
	inString := false
	for i := 0; i < len(data); i++ {
		switch c := data[i]; {
		case c == '"':
			inString = !inString
		case inString && c == '\\':
			r, ok := hex4(i)
			if !ok {
				i++ // a short escape such as \" or \\
				continue
			}
			switch {
			case r >= 0xD800 && r <= 0xDBFF:
				low, ok := hex4(i + 6)
				if !ok || low < 0xDC00 || low > 0xDFFF {
					return true
				}
				i += 11
			case r >= 0xDC00 && r <= 0xDFFF:
				return true
			default:
				i += 5
			}
		}
	}
	return false
}

func validate(req *ClassifyRequest, lim Limits) (*parsedRequest, error) {
	if req.State == nil {
		return nil, badRequest("state is required")
	}
	state := *req.State
	if strings.TrimSpace(state) == "" {
		return nil, badRequest("state must not be empty")
	}
	if len(state) > lim.MaxStateBytes {
		return nil, &RequestError{Status: 413, Message: fmt.Sprintf("state is larger than %d bytes", lim.MaxStateBytes)}
	}
	if !utf8.ValidString(state) {
		return nil, badRequest("state is not valid UTF-8")
	}
	if len(req.Questions) == 0 {
		return nil, badRequest("questions must hold at least one question")
	}
	if len(req.Questions) > lim.MaxQuestions {
		return nil, &RequestError{Status: 413, Message: fmt.Sprintf("at most %d questions per request", lim.MaxQuestions)}
	}
	out := &parsedRequest{state: state, calibrate: req.Calibrate == nil || *req.Calibrate}
	entries := make([]schema.Entry, 0, len(req.Questions))
	seen := make(map[string]bool, len(req.Questions))
	for i, rq := range req.Questions {
		if !questionID.MatchString(rq.ID) {
			return nil, badRequest("questions[%d]: id must match %s", i, questionID)
		}
		if seen[rq.ID] {
			return nil, badRequest("questions[%d]: duplicate id %q", i, rq.ID)
		}
		seen[rq.ID] = true
		q, sq, err := buildQuestion(rq, lim)
		if err != nil {
			return nil, badRequest("question %q: %s", rq.ID, err.Error())
		}
		out.questions = append(out.questions, q)
		entries = append(entries, schema.Ask(rq.ID, sq))
	}
	qs, err := schema.NewQuestions(entries...)
	if err != nil {
		return nil, badRequest("%v", err)
	}
	out.schema = qs
	return out, nil
}

func checkText(what, s string, max int) error {
	if strings.TrimSpace(s) == "" {
		return fmt.Errorf("%s must not be empty", what)
	}
	if len(s) > max {
		return fmt.Errorf("%s is longer than %d bytes", what, max)
	}
	if !utf8.ValidString(s) {
		return fmt.Errorf("%s is not valid UTF-8", what)
	}
	return nil
}

func checkLabels(labels []string, lim Limits) error {
	seen := make(map[string]bool, len(labels))
	for i, l := range labels {
		if err := checkText(fmt.Sprintf("options[%d]", i), l, lim.MaxLabelBytes); err != nil {
			return err
		}
		if seen[l] {
			return fmt.Errorf("options[%d]: duplicate option %q", i, l)
		}
		seen[l] = true
	}
	return nil
}

func checkDescriptions(desc map[string]string, labels []string, lim Limits) error {
	known := make(map[string]bool, len(labels))
	for _, l := range labels {
		known[l] = true
	}
	for k, v := range desc {
		if !known[k] {
			return fmt.Errorf("descriptions: %q is not one of the options", k)
		}
		if err := checkText(fmt.Sprintf("descriptions[%q]", k), v, lim.MaxInstructionBytes); err != nil {
			return err
		}
	}
	return nil
}

func buildQuestion(rq RequestQuestion, lim Limits) (question, schema.Question, error) {
	if err := checkText("instructions", rq.Instructions, lim.MaxInstructionBytes); err != nil {
		return question{}, schema.Question{}, err
	}
	q := question{id: rq.ID, typ: rq.Type, spec: calibration.QuestionSpec{
		ID: rq.ID, Type: rq.Type, Instructions: rq.Instructions, Options: rq.Options, Descriptions: rq.Descriptions}}
	var sq schema.Question
	var err error
	switch rq.Type {
	case typeChoice, typeScore:
		// The exported graph needs at least two option markers per row.
		if len(rq.Options) < 2 {
			return q, sq, errors.New("needs at least 2 options")
		}
		if len(rq.Options) > lim.MaxOptions {
			return q, sq, fmt.Errorf("at most %d options", lim.MaxOptions)
		}
		if err := checkLabels(rq.Options, lim); err != nil {
			return q, sq, err
		}
		q.labels = append([]string(nil), rq.Options...)
		if rq.Type == typeChoice {
			if err := checkDescriptions(rq.Descriptions, rq.Options, lim); err != nil {
				return q, sq, err
			}
			opts := make([]schema.Option, len(rq.Options))
			for i, l := range rq.Options {
				opts[i] = schema.Option{Label: l}
				if d, ok := rq.Descriptions[l]; ok {
					opts[i].Criterion = d
				}
			}
			sq, err = schema.Choice(rq.Instructions, opts...)
		} else {
			if len(rq.Descriptions) > 0 {
				return q, sq, errors.New("descriptions are not supported for score; the options are the level texts")
			}
			levels := make([]any, len(rq.Options))
			for i, l := range rq.Options {
				levels[i] = l
			}
			sq, err = schema.Score(rq.Instructions, levels...)
		}
	case typeYesNo:
		labels := rq.Options
		if len(labels) == 0 {
			labels = []string{"yes", "no"}
		} else if len(labels) != 2 {
			return q, sq, errors.New("options must be omitted or be the two labels [yes-label, no-label]")
		}
		if err := checkLabels(labels, lim); err != nil {
			return q, sq, err
		}
		if err := checkDescriptions(rq.Descriptions, labels, lim); err != nil {
			return q, sq, err
		}
		q.labels = append([]string(nil), labels...)
		spec := schema.NoulSpec{}
		if d, ok := rq.Descriptions[labels[0]]; ok {
			spec.True = d
		}
		if d, ok := rq.Descriptions[labels[1]]; ok {
			spec.False = d
		}
		sq, err = schema.NoulWith(rq.Instructions, spec)
	case "":
		return q, sq, errors.New("type is required (choice, yesno or score)")
	default:
		return q, sq, fmt.Errorf("unknown type %q (choice, yesno or score)", rq.Type)
	}
	if err != nil {
		return q, sq, err
	}
	return q, sq, nil
}

// Probabilities is label -> probability, written in option order.
type Probabilities struct {
	Labels []string
	P      []float64
}

// MarshalJSON writes the object with its keys in option order.
func (p Probabilities) MarshalJSON() ([]byte, error) {
	var b bytes.Buffer
	b.WriteByte('{')
	for i, l := range p.Labels {
		if i > 0 {
			b.WriteByte(',')
		}
		k, err := json.Marshal(l)
		if err != nil {
			return nil, err
		}
		b.Write(k)
		b.WriteByte(':')
		b.WriteString(strconv.FormatFloat(p.P[i], 'f', -1, 64))
	}
	b.WriteByte('}')
	return b.Bytes(), nil
}

// ResponseAnswer is the answer to one question.
type ResponseAnswer struct {
	ID            string        `json:"id"`
	Type          string        `json:"type"`
	Answer        string        `json:"answer"`
	Probabilities Probabilities `json:"probabilities"`
	// Score is the expected level index sum(i * p[i]); score questions only.
	Score *float64 `json:"score,omitempty"`
	// AnswerConfidence is the probability of the reported answer; Confidence is laya's per-type
	// confidence (normalised entropy for choice and score, max(p, 1-p) for yesno).
	AnswerConfidence float64 `json:"answer_confidence"`
	Confidence       float64 `json:"confidence"`
	// Calibrated says whether the loaded calibration's temperature was applied to this answer.
	Calibrated bool `json:"calibrated"`
}

// ResponseUsage reports what the model read.
type ResponseUsage struct {
	InputTokens        int      `json:"input_tokens"`
	StateTokens        int      `json:"state_tokens"`
	StateTokensDropped int      `json:"state_tokens_dropped"`
	Truncated          bool     `json:"truncated"`
	TruncatedQuestions []string `json:"truncated_questions"`
}

// ResponseModel names the checkpoint that answered.
type ResponseModel struct {
	Name     string `json:"name"`
	Revision string `json:"revision"`
}

// ClassifyResponse is the body of a successful POST /v1/classify.
type ClassifyResponse struct {
	Answers []ResponseAnswer `json:"answers"`
	Usage   ResponseUsage    `json:"usage"`
	Model   ResponseModel    `json:"model"`
	// Calibrated is true when every answer was calibrated. CalibrationVersion names the
	// calibration applied to any of them, and is empty when none was.
	Calibrated         bool   `json:"calibrated"`
	CalibrationVersion string `json:"calibration_version,omitempty"`
}

func round4(x float64) float64 { return math.Round(x*1e4) / 1e4 }

// buildResponse maps laya's prediction onto the questions of req, in request order, and applies
// cal (which may be nil) to the questions it has a temperature for unless req opted out.
func buildResponse(req *parsedRequest, pred schema.Prediction, model ResponseModel, cal *calibration.File) (*ClassifyResponse, error) {
	resp := &ClassifyResponse{Model: model, Calibrated: true}
	for _, q := range req.questions {
		ans, ok := pred.Answers.Get(q.id)
		if !ok {
			return nil, fmt.Errorf("model returned no answer for question %q", q.id)
		}
		ra := ResponseAnswer{ID: q.id, Type: q.typ}
		base := ans.Base()
		ra.AnswerConfidence, ra.Confidence = base.AnswerConfidence, base.Confidence
		var probs []float64
		switch a := ans.(type) {
		case *schema.ChoiceAnswer:
			if q.typ != typeChoice {
				return nil, fmt.Errorf("question %q: model returned a choice answer", q.id)
			}
			probs = probabilities(a.Probabilities)
		case *schema.ScoreAnswer:
			if q.typ != typeScore {
				return nil, fmt.Errorf("question %q: model returned a score answer", q.id)
			}
			probs = probabilities(a.Probabilities)
			s := a.Score
			ra.Score = &s
		case *schema.NoulAnswer:
			if q.typ != typeYesNo {
				return nil, fmt.Errorf("question %q: model returned a yes/no answer", q.id)
			}
			probs = []float64{a.Noul, round4(1 - a.Noul)}
		default:
			return nil, fmt.Errorf("question %q: unknown answer type %T", q.id, ans)
		}
		if len(probs) != len(q.labels) {
			return nil, fmt.Errorf("question %q: model returned %d probabilities for %d options", q.id, len(probs), len(q.labels))
		}
		if err := checkOrder(q, ans); err != nil {
			return nil, err
		}
		best := 0
		for i, p := range probs {
			if math.IsNaN(p) || math.IsInf(p, 0) {
				return nil, fmt.Errorf("question %q: model returned a non-finite probability", q.id)
			}
			if p > probs[best] {
				best = i
			}
		}
		// A choice reports laya's own pick, which it made before rounding; probabilities
		// that tie after rounding would otherwise name the first of them.
		if a, ok := ans.(*schema.ChoiceAnswer); ok {
			best = -1
			for i, l := range q.labels {
				if l == a.Choice.Key() {
					best = i
				}
			}
			if best < 0 {
				return nil, fmt.Errorf("question %q: model chose %q, which is not one of the options", q.id, a.Choice.Key())
			}
		}
		if t, ok := cal.Lookup(q.spec); ok && req.calibrate {
			probs = calibrate(&ra, probs, best, t)
			resp.CalibrationVersion = cal.Version
		}
		resp.Calibrated = resp.Calibrated && ra.Calibrated
		ra.Answer = q.labels[best]
		ra.Probabilities = Probabilities{Labels: q.labels, P: probs}
		resp.Answers = append(resp.Answers, ra)
	}
	u := pred.Usage
	resp.Usage = ResponseUsage{
		InputTokens:        u.InputTokens,
		StateTokens:        u.StateTokens,
		StateTokensDropped: u.StateTokensDropped,
		Truncated:          u.Truncated,
		TruncatedQuestions: append([]string{}, u.TruncatedQuestions...),
	}
	return resp, nil
}

// calibrate applies temperature t to an answer's probabilities and recomputes what derives from
// them: the score, the answer's probability and laya's per-type confidence. The answer itself
// stays: a temperature does not change which option is most probable.
func calibrate(ra *ResponseAnswer, probs []float64, best int, t float64) []float64 {
	q := calibration.Apply(probs, t)
	out := make([]float64, len(q))
	for i, v := range q {
		out[i] = round4(v)
	}
	if ra.Score != nil {
		s := 0.0
		for i, v := range q {
			s += float64(i) * v
		}
		s = round4(s)
		ra.Score = &s
	}
	ra.AnswerConfidence = round4(q[best])
	ra.Confidence = round4(calibration.Confidence(ra.Type == typeYesNo, q))
	ra.Calibrated = true
	return out
}

// checkOrder confirms that laya's probabilities are keyed in option order: the label itself for a
// choice, the level index "0", "1", ... for a score. The response pairs them with the request's
// labels by position.
func checkOrder(q question, ans schema.Answer) error {
	var ps schema.Probabilities
	switch a := ans.(type) {
	case *schema.ChoiceAnswer:
		ps = a.Probabilities
	case *schema.ScoreAnswer:
		ps = a.Probabilities
	default:
		return nil
	}
	for i, p := range ps {
		want := q.labels[i]
		if q.typ == typeScore {
			want = strconv.Itoa(i)
		}
		if p.Label.Key() != want {
			return fmt.Errorf("question %q: probability %d is keyed %q, not %q", q.id, i, p.Label.Key(), want)
		}
	}
	return nil
}

// probabilities reads laya's probabilities in label (level) order, which is the order the
// options were given in.
func probabilities(ps schema.Probabilities) []float64 {
	out := make([]float64, len(ps))
	for i, p := range ps {
		out[i] = p.P
	}
	return out
}
