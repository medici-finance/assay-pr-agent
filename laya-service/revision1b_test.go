package main

import (
	"context"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/NandhaKishorM/laya/laya-go/schema"
)

// sleeper takes d per call and honours ctx, as laya's ONNX session does.
type sleeper struct{ d time.Duration }

func (s sleeper) Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error) {
	select {
	case <-time.After(s.d):
	case <-ctx.Done():
		return schema.Prediction{}, ctx.Err()
	}
	return (&stub{}).Predict(ctx, state, qs)
}

// A request still in the handler after the body-read limit must keep its slot-wait and inference
// budgets: through a real http.Server, whose read deadline can cancel the request context.
func TestLongRequestOutlivesTheBodyReadLimit(t *testing.T) {
	s := newTestServer(sleeper{d: bodyReadTimeout + 2*time.Second}, DefaultLimits)
	s.timeout = bodyReadTimeout + 10*time.Second
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	hs := newHTTPServer("", s.Handler(), s.timeout)
	go hs.Serve(ln)
	defer hs.Close()
	resp, err := http.Post("http://"+ln.Addr().String()+"/v1/classify", "application/json", strings.NewReader(severityRequest))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Errorf("request running past the body-read limit: got %d, want 200", resp.StatusCode)
	}
}

func TestLoneSurrogateEscapesAre400(t *testing.T) {
	for _, state := range []string{`a\ud800b`, `a\udc00b`, `\ud800`, `a\ud800A`} {
		st := &stub{}
		body := strings.Replace(severityRequest, "Unchecked error from os.Remove in cleanup()", state, 1)
		if w := post(t, newTestServer(st, DefaultLimits).Handler(), body); w.Code != 400 || st.calls != 0 {
			t.Errorf("%s: got %d with %d model calls, want 400", state, w.Code, st.calls)
		}
	}
	for _, state := range []string{`a😀b`, `a\\ud800b`, `é`} {
		body := strings.Replace(severityRequest, "Unchecked error from os.Remove in cleanup()", state, 1)
		if w := post(t, newTestServer(&stub{}, DefaultLimits).Handler(), body); w.Code != 200 {
			t.Errorf("%s: got %d, want 200", state, w.Code)
		}
	}
}

func TestChoiceOutsideTheOptionsIsAnError(t *testing.T) {
	req, err := validate(&ClassifyRequest{State: ptr("s"), Questions: []RequestQuestion{
		{ID: "a", Type: typeChoice, Instructions: "i", Options: []string{"x", "y"}},
	}}, DefaultLimits)
	if err != nil {
		t.Fatal(err)
	}
	ps := schema.Probabilities{{Label: schema.Text("x"), P: 0.4}, {Label: schema.Text("y"), P: 0.6}}
	pred := schema.Prediction{Answers: schema.Answers{{ID: "a", Answer: &schema.ChoiceAnswer{Choice: schema.Text("z"), Probabilities: ps}}}}
	if _, err := buildResponse(req, pred, testModel, nil); err == nil {
		t.Error("a choice that is none of the options was accepted")
	}
}

func TestDrainingRefusesNewClassifications(t *testing.T) {
	st := &stub{}
	s := newTestServer(st, DefaultLimits)
	s.Drain()
	w := post(t, s.Handler(), severityRequest)
	if w.Code != 503 || w.Header().Get("Retry-After") == "" || st.calls != 0 {
		t.Errorf("classify while draining: got %d (Retry-After %q, %d model calls), want 503 with Retry-After and no call",
			w.Code, w.Header().Get("Retry-After"), st.calls)
	}
}
