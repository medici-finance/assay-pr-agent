package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"mime"
	"net/http"
	"sync/atomic"
	"time"

	"github.com/NandhaKishorM/laya/laya-go/schema"

	"github.com/medici-finance/assay-pr-agent/laya-service/calibration"
)

// Classifier answers questions about one state. *agent.Agent satisfies it through laya().
type Classifier interface {
	Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error)
}

// Server is the HTTP surface. It answers 503 on /readyz and /v1/classify until SetClassifier
// has been called.
type Server struct {
	limits     Limits
	timeout    time.Duration
	model      ResponseModel
	slots      chan struct{}
	admitted   chan struct{}
	classifier atomic.Pointer[Classifier]
	draining   atomic.Bool
	logf       func(format string, args ...any)
	// calibration is set once, before the server starts serving; nil applies none.
	calibration *calibration.File
}

// NewServer returns a server that runs at most concurrent predictions at once; a request waits
// for a slot for at most its timeout.
func NewServer(lim Limits, timeout time.Duration, concurrent, queue int, model ResponseModel) *Server {
	return &Server{
		limits:  lim,
		timeout: timeout,
		model:   model,
		slots:   make(chan struct{}, concurrent),
		// admitted holds every request past the cheap header checks: those running and
		// those waiting for a slot.
		admitted: make(chan struct{}, concurrent+queue),
		logf:     log.Printf,
	}
}

// SetCalibration installs the temperatures answers are calibrated with. Call it before Handler
// serves its first request; nil (the default) leaves every answer as laya returned it.
func (s *Server) SetCalibration(f *calibration.File) { s.calibration = f }

// Drain makes /readyz answer 503 so the Service stops sending new requests before shutdown.
func (s *Server) Drain() { s.draining.Store(true) }

// queued is how many requests hold an admission: running or waiting for a slot.
func (s *Server) queued() int { return len(s.admitted) }

// SetClassifier marks the model loaded.
func (s *Server) SetClassifier(c Classifier) { s.classifier.Store(&c) }

func (s *Server) loaded() Classifier {
	if p := s.classifier.Load(); p != nil {
		return *p
	}
	return nil
}

// Handler routes the three endpoints.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		if s.draining.Load() {
			writeError(w, http.StatusServiceUnavailable, "shutting down")
			return
		}
		if s.loaded() == nil {
			writeError(w, http.StatusServiceUnavailable, "model is loading")
			return
		}
		writeJSON(w, http.StatusOK, map[string]string{"status": "ready"})
	})
	mux.HandleFunc("POST /v1/classify", s.classify)
	return mux
}

func (s *Server) classify(w http.ResponseWriter, r *http.Request) {
	// Every refusal before the body is read closes the connection: otherwise net/http reads the
	// unread body before it sends the answer, and a slow upload holds the refusal back until the
	// read deadline.
	if mt, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || mt != "application/json" {
		refuseUnread(w, http.StatusUnsupportedMediaType, "", "Content-Type must be application/json")
		return
	}
	if r.ContentLength > s.limits.MaxBodyBytes {
		refuseUnread(w, http.StatusRequestEntityTooLarge, "", "request body is too large")
		return
	}
	c := s.loaded()
	if c == nil {
		refuseUnread(w, http.StatusServiceUnavailable, "10", "model is loading")
		return
	}
	// After SIGTERM only requests already admitted finish; a new one on a kept-alive connection
	// goes to another replica.
	if s.draining.Load() {
		refuseUnread(w, http.StatusServiceUnavailable, "5", "shutting down")
		return
	}
	// Admission is bounded before the body is read, so a burst cannot pile up decoded requests
	// in memory behind the single inference slot.
	select {
	case s.admitted <- struct{}{}:
		defer func() { <-s.admitted }()
	default:
		refuseUnread(w, http.StatusServiceUnavailable, "5", "busy: too many requests waiting")
		return
	}
	req, err := decodeRequest(http.MaxBytesReader(w, r.Body, s.limits.MaxBodyBytes+1), s.limits)
	if err != nil {
		var re *RequestError
		var mbe *http.MaxBytesError
		switch {
		case errors.As(err, &re):
			writeError(w, re.Status, re.Message)
		case errors.As(err, &mbe):
			writeError(w, http.StatusRequestEntityTooLarge, "request body is too large")
		default:
			writeError(w, http.StatusBadRequest, "cannot read request body")
		}
		return
	}
	// Two budgets of s.timeout each: one for the wait for a slot, one for the request's forward
	// passes, so a request that queued for a long time still gets its whole budget instead of a
	// remainder that would end in a 504 and waste the slot. The body read is bounded by the
	// server's ReadTimeout.
	wait, cancelWait := context.WithTimeout(r.Context(), s.timeout)
	defer cancelWait()
	select {
	case s.slots <- struct{}{}:
	case <-wait.Done():
		w.Header().Set("Retry-After", "5")
		writeError(w, http.StatusServiceUnavailable, "busy: no inference slot became free in time")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), s.timeout)
	defer cancel()
	start := time.Now()
	pred, err := s.predict(ctx, c, req)
	// Checked whatever Predict returned: an answer that arrives after the deadline is still late.
	if ctx.Err() != nil {
		writeError(w, http.StatusGatewayTimeout, "inference did not finish in time")
		return
	}
	if err != nil {
		var qe *schema.QuestionError
		if errors.As(err, &qe) {
			writeError(w, http.StatusBadRequest, qe.Error())
			return
		}
		s.logf("classify: inference failed: %v", err)
		writeError(w, http.StatusInternalServerError, "inference failed")
		return
	}
	resp, err := buildResponse(req, pred, s.model, s.calibration)
	if err != nil {
		s.logf("classify: %v", err)
		writeError(w, http.StatusInternalServerError, "inference returned an unusable answer")
		return
	}
	// Only sizes and timing: the state and the questions may hold private repository text.
	s.logf("classify: questions=%d state_bytes=%d input_tokens=%d truncated=%t calibrated=%t took=%s",
		len(req.questions), len(req.state), resp.Usage.InputTokens, resp.Usage.Truncated, resp.Calibrated,
		time.Since(start).Round(time.Millisecond))
	writeJSON(w, http.StatusOK, resp)
}

// predict runs one prediction in the slot the caller holds, and releases it however Predict
// returns, a panic included: net/http recovers a handler panic, and a slot that stayed taken
// would turn every later request into a 503 while the probes still pass.
func (s *Server) predict(ctx context.Context, c Classifier, req *parsedRequest) (schema.Prediction, error) {
	defer func() { <-s.slots }()
	return c.Predict(ctx, req.state, req.schema)
}

// writeJSON encodes before it writes the status, so a value that cannot be encoded (a NaN from
// the model) is a 500 rather than a 200 with an empty body.
func writeJSON(w http.ResponseWriter, status int, v any) {
	body, err := json.Marshal(v)
	if err != nil {
		log.Printf("encoding the response: %v", err)
		status = http.StatusInternalServerError
		body = []byte(`{"error":"cannot encode the response"}`)
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write(append(body, '\n'))
}

// refuseUnread answers a request whose body was not read and closes the connection afterwards.
// The answer is sent at once. When the unread rest of the body is at most 256 KiB (net/http's
// fixed post-handler limit, independent of MaxBodyBytes) net/http then reads it, within the
// server's read timeout, before it closes, so a client that writes its whole body before reading
// still gets the answer. A larger remainder is not read and the connection closes on unread
// data, as net/http does for any oversized body.
func refuseUnread(w http.ResponseWriter, status int, retryAfter, msg string) {
	if retryAfter != "" {
		w.Header().Set("Retry-After", retryAfter)
	}
	w.Header().Set("Connection", "close")
	writeError(w, status, msg)
}

func writeError(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]string{"error": msg})
}
