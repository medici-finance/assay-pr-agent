package main

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/NandhaKishorM/laya/laya-go/schema"
)

// countingBody records whether the handler read the request body.
type countingBody struct {
	r     io.Reader
	reads atomic.Int32
}

func (b *countingBody) Read(p []byte) (int, error) { b.reads.Add(1); return b.r.Read(p) }
func (b *countingBody) Close() error               { return nil }

func TestAdmissionIsBoundedBeforeTheBodyIsRead(t *testing.T) {
	st := &stub{block: make(chan struct{}), entered: make(chan struct{}, 4), ignoreCtx: true}
	s := NewServer(DefaultLimits, 2*time.Second, 1, 1, testModel) // one running, one waiting
	s.logf = func(string, ...any) {}
	s.SetClassifier(st)
	h := s.Handler()

	running := make(chan int)
	go func() { running <- post(t, h, severityRequest).Code }()
	<-st.entered
	waiting := make(chan int)
	go func() { waiting <- post(t, h, severityRequest).Code }()
	deadline := time.Now().Add(time.Second)
	for s.queued() < 2 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}

	body := &countingBody{r: strings.NewReader(severityRequest)}
	r := httptest.NewRequest(http.MethodPost, "/v1/classify", body)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 503 || w.Header().Get("Retry-After") == "" {
		t.Errorf("third request with the queue full: got %d (Retry-After %q), want 503 with Retry-After", w.Code, w.Header().Get("Retry-After"))
	}
	if n := body.reads.Load(); n != 0 {
		t.Errorf("the refused request's body was read %d times", n)
	}
	close(st.block)
	if a, b := <-running, <-waiting; a != 200 || b != 200 {
		t.Errorf("admitted requests: got %d and %d, want 200", a, b)
	}
	if s.queued() != 0 {
		t.Errorf("admission not released: %d held", s.queued())
	}
}

// late ignores its context and succeeds after it has expired.
type late struct{ after time.Duration }

func (l late) Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error) {
	time.Sleep(l.after)
	return (&stub{}).Predict(context.Background(), state, qs)
}

func TestSuccessAfterTheDeadlineIs504(t *testing.T) {
	s := newTestServer(late{after: 150 * time.Millisecond}, DefaultLimits)
	s.timeout = 50 * time.Millisecond
	if w := post(t, s.Handler(), severityRequest); w.Code != 504 {
		t.Errorf("success after the inference deadline: got %d, want 504", w.Code)
	}
}

func TestInvalidUTF8BodyIs400(t *testing.T) {
	st := &stub{}
	body := strings.Replace(severityRequest, "cleanup()", "clean\xffup()", 1)
	w := post(t, newTestServer(st, DefaultLimits).Handler(), body)
	if w.Code != 400 || st.calls != 0 {
		t.Errorf("invalid UTF-8 in a string: got %d with %d model calls, want 400 and none", w.Code, st.calls)
	}
}

func TestShutdownCoversTheWholeRequestBudget(t *testing.T) {
	for _, timeout := range []time.Duration{time.Second, 30 * time.Second, 120 * time.Second} {
		request := bodyReadTimeout + 2*timeout // body read, slot wait, inference
		if got := requestBudget(timeout); got != request {
			t.Errorf("requestBudget(%s) = %s, want %s", timeout, got, request)
		}
		if shutdownTimeout(timeout) <= request {
			t.Errorf("shutdownTimeout(%s) = %s does not cover a request of %s", timeout, shutdownTimeout(timeout), request)
		}
		if writeTimeout(timeout) <= request {
			t.Errorf("writeTimeout(%s) = %s leaves no time to write after %s", timeout, writeTimeout(timeout), request)
		}
	}
}
