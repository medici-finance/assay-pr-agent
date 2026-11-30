package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

type client struct {
	http     *http.Client
	endpoint string
	workers  int
	retries  int
	sleep    func(context.Context, time.Duration) error
}

func newClient(o options, sleep func(context.Context, time.Duration) error) *client {
	return &client{
		http:     &http.Client{Timeout: o.timeout},
		endpoint: o.endpoint + "/v1/classify",
		workers:  o.concurrency,
		retries:  o.retries,
		sleep:    sleep,
	}
}

type classifyRequest struct {
	State     string                     `json:"state"`
	Questions []calibration.QuestionSpec `json:"questions"`
	Calibrate bool                       `json:"calibrate"`
}

type classifyAnswer struct {
	ID            string             `json:"id"`
	Answer        string             `json:"answer"`
	Probabilities map[string]float64 `json:"probabilities"`
	Calibrated    bool               `json:"calibrated"`
}

type classifyResponse struct {
	Answers    []classifyAnswer  `json:"answers"`
	Model      calibration.Model `json:"model"`
	Calibrated bool              `json:"calibrated"`
}

// answered is one answer: its probabilities in option order and the option the service chose.
type answered struct {
	probs  []float64
	answer int
	orders [][]float64 // each order's probabilities by label, when more than one was asked
}

// fatalError is an answer no retry will change: a 4xx, or a response that is not what was asked.
type fatalError struct{ error }

// retryable is a failure worth another attempt, after wait when the server named one.
type retryable struct {
	error
	wait time.Duration
}

// collect fills each example's probabilities with the service's uncalibrated answer, with at most
// c.workers requests in flight. Every answer must come from the same model; the first error
// that retries do not clear stops the run.
func (c *client) collect(ctx context.Context, examples []*example, questions map[string]calibration.QuestionSpec, progress io.Writer) (calibration.Model, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	jobs := make(chan *example)
	var (
		mu       sync.Mutex
		model    *calibration.Model
		firstErr error
		done     atomic.Int64
	)
	fail := func(err error) {
		mu.Lock()
		if firstErr == nil {
			firstErr = err
		}
		mu.Unlock()
		cancel()
	}
	var wg sync.WaitGroup
	for range c.workers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for ex := range jobs {
				m, got, err := c.ask(ctx, ex, questions[ex.Question])
				if err != nil {
					fail(fmt.Errorf("line %d (%s): %w", ex.line, ex.Source, err))
					continue
				}
				mu.Lock()
				if model == nil {
					model = &m
				} else if *model != m {
					mu.Unlock()
					// Not fatalError: after a rollout, a fresh run gets every answer from one revision.
					fail(fmt.Errorf("line %d: answered by %s@%s, earlier answers by %s@%s; the service changed during the run",
						ex.line, m.Name, m.Revision, model.Name, model.Revision))
					continue
				}
				mu.Unlock()
				ex.probs, ex.answer, ex.orders = got.probs, got.answer, got.orders
				if n := done.Add(1); n%200 == 0 {
					fmt.Fprintf(progress, "laya-calibrate: %d/%d answered\n", n, len(examples))
				}
			}
		}()
	}
feed:
	for _, ex := range examples {
		select {
		case jobs <- ex:
		case <-ctx.Done():
			break feed
		}
	}
	close(jobs)
	wg.Wait()
	if firstErr != nil {
		return calibration.Model{}, firstErr
	}
	if err := ctx.Err(); err != nil {
		return calibration.Model{}, err
	}
	return *model, nil
}

// ask classifies one example, retrying a 503 after its Retry-After and a 5xx or a connection
// error after an exponential backoff (1 s, 2 s, 4 s, ... capped at maxRetryAfter).
func (c *client) ask(ctx context.Context, ex *example, q calibration.QuestionSpec) (calibration.Model, answered, error) {
	asked := []calibration.QuestionSpec{q}
	if q.Type == "choice" {
		asked = append(asked, reversedQuestion(q))
	}
	body, err := json.Marshal(classifyRequest{State: ex.Text, Questions: asked, Calibrate: false})
	if err != nil {
		return calibration.Model{}, answered{}, err
	}
	backoff := time.Second
	for attempt := 0; ; attempt++ {
		m, got, err := c.once(ctx, body, asked)
		if err == nil {
			return m, got, nil
		}
		var r *retryable
		if !errors.As(err, &r) || attempt >= c.retries || ctx.Err() != nil {
			return calibration.Model{}, answered{}, err
		}
		wait := backoff
		if r.wait > 0 {
			wait = r.wait
		}
		backoff = min(2*backoff, maxRetryAfter)
		if err := c.sleep(ctx, wait); err != nil {
			return calibration.Model{}, answered{}, err
		}
	}
}

func (c *client) once(ctx context.Context, body []byte, asked []calibration.QuestionSpec) (calibration.Model, answered, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.endpoint, bytes.NewReader(body))
	if err != nil {
		return calibration.Model{}, answered{}, fatalError{err}
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return calibration.Model{}, answered{}, ctx.Err()
		}
		return calibration.Model{}, answered{}, &retryable{error: err}
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return calibration.Model{}, answered{}, &retryable{error: err}
	}
	switch {
	case resp.StatusCode == http.StatusServiceUnavailable || resp.StatusCode == http.StatusTooManyRequests:
		return calibration.Model{}, answered{}, &retryable{error: fmt.Errorf("%d: %s", resp.StatusCode, errorText(data)), wait: retryAfter(resp.Header.Get("Retry-After"))}
	case resp.StatusCode >= 500:
		return calibration.Model{}, answered{}, &retryable{error: fmt.Errorf("%d: %s", resp.StatusCode, errorText(data))}
	case resp.StatusCode != http.StatusOK:
		return calibration.Model{}, answered{}, fatalError{fmt.Errorf("%d: %s", resp.StatusCode, errorText(data))}
	}
	var out classifyResponse
	if err := json.Unmarshal(data, &out); err != nil {
		return calibration.Model{}, answered{}, fatalError{fmt.Errorf("unreadable response: %v", err)}
	}
	if len(out.Answers) != len(asked) {
		return calibration.Model{}, answered{}, fatalError{errors.New("the response does not answer the questions asked")}
	}
	if out.Calibrated {
		return calibration.Model{}, answered{}, fatalError{errors.New("the service calibrated an answer it was asked not to; it predates calibrate:false")}
	}
	if out.Model.Name == "" || out.Model.Revision == "" || out.Model.Revision == "unknown" {
		// The service loads no calibration for an unknown revision, so a fit for one is wasted.
		return calibration.Model{}, answered{}, fatalError{fmt.Errorf("the response names no model revision (%q); set LAYA_MODEL_REVISION on the service", out.Model.Revision)}
	}
	// Every order's probabilities are read by label, in the first question's option order, and
	// averaged. The answer is the most probable option of the average; on a tie, the first
	// order's own answer.
	labels := asked[0].Labels()
	sum := make([]float64, len(labels))
	var orders [][]float64
	first := -1
	for k, a := range out.Answers {
		if a.ID != asked[k].ID {
			return calibration.Model{}, answered{}, fatalError{errors.New("the response does not answer the questions asked")}
		}
		if a.Calibrated {
			return calibration.Model{}, answered{}, fatalError{errors.New("the service calibrated an answer it was asked not to; it predates calibrate:false")}
		}
		if len(a.Probabilities) != len(labels) {
			return calibration.Model{}, answered{}, fatalError{fmt.Errorf("%d probabilities for %d options", len(a.Probabilities), len(labels))}
		}
		order := make([]float64, len(labels))
		for i, l := range labels {
			p, ok := a.Probabilities[l]
			if !ok || math.IsNaN(p) || p < 0 || p > 1 {
				return calibration.Model{}, answered{}, fatalError{fmt.Errorf("no usable probability for option %q", l)}
			}
			sum[i] += p
			order[i] = p
		}
		orders = append(orders, order)
		pick := slices.Index(labels, a.Answer)
		if pick < 0 {
			return calibration.Model{}, answered{}, fatalError{fmt.Errorf("the answer %q is not one of the options", a.Answer)}
		}
		if k == 0 {
			first = pick
		}
	}
	probs := make([]float64, len(labels))
	best := first
	for i := range sum {
		probs[i] = sum[i] / float64(len(out.Answers))
	}
	for i := range probs {
		if probs[i] > probs[best] {
			best = i
		}
	}
	if len(out.Answers) < 2 {
		orders = nil
	}
	return out.Model, answered{probs: probs, answer: best, orders: orders}, nil
}

// reversedQuestion is q with its options in the opposite order. laya favours the first option,
// more so on longer states; asking both orders and averaging cancels that.
func reversedQuestion(q calibration.QuestionSpec) calibration.QuestionSpec {
	r := q
	r.ID = q.ID + calibration.ReversedSuffix
	r.Options = slices.Clone(q.Options)
	slices.Reverse(r.Options)
	return r
}

// retryAfter reads a Retry-After of delay seconds, capped at maxRetryAfter; 0 for none or for an
// HTTP date, which laya-service does not send.
func retryAfter(v string) time.Duration {
	n, err := strconv.Atoi(v)
	if err != nil || n < 0 {
		return 0
	}
	return min(time.Duration(n)*time.Second, maxRetryAfter)
}

func errorText(data []byte) string {
	var e struct {
		Error string `json:"error"`
	}
	if json.Unmarshal(data, &e) == nil && e.Error != "" {
		return e.Error
	}
	if len(data) > 200 {
		data = data[:200]
	}
	return string(bytes.TrimSpace(data))
}
