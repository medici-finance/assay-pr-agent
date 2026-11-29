// Command laya-service serves the Laya decision model over HTTP: POST /v1/classify answers typed
// choice, yes/no and score questions about one text with a probability per option. The model runs
// in process on ONNX Runtime's CPU provider; nothing is sent anywhere else.
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"runtime"
	"strconv"
	"syscall"
	"time"

	"github.com/NandhaKishorM/laya/laya-go/agent"
	"github.com/NandhaKishorM/laya/laya-go/onnx"
	"github.com/NandhaKishorM/laya/laya-go/schema"
)

// drainDelay is how long the server keeps accepting after SIGTERM, with /readyz failing.
const drainDelay = 5 * time.Second

// bodyReadTimeout bounds reading one request, headers and body (http.Server.ReadTimeout).
const bodyReadTimeout = 10 * time.Second

// requestBudget is the longest one admitted request can take before its answer is written: the
// body read, the wait for an inference slot and the inference, the last two each bounded by the
// request timeout. With the default 30 s timeout: 10 + 30 + 30 = 70 s.
func requestBudget(timeout time.Duration) time.Duration { return bodyReadTimeout + 2*timeout }

// shutdownTimeout lets a request accepted just before the drain ended finish: 75 s by default.
// The pod's terminationGracePeriodSeconds must exceed drainDelay + shutdownTimeout (80 s).
func shutdownTimeout(timeout time.Duration) time.Duration {
	return requestBudget(timeout) + 5*time.Second
}

// writeTimeout leaves time to write the answer after the longest request: 80 s by default.
func writeTimeout(timeout time.Duration) time.Duration {
	return requestBudget(timeout) + 10*time.Second
}

type config struct {
	addr       string
	checkpoint string
	graph      string
	threads    int
	concurrent int
	queue      int
	perPass    int
	timeout    time.Duration
	limits     Limits
	model      ResponseModel
}

func envString(name, def string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return def
}

func envInt(name string, def int) (int, error) {
	v := os.Getenv(name)
	if v == "" {
		return def, nil
	}
	n, err := strconv.Atoi(v)
	if err != nil || n < 0 {
		return 0, fmt.Errorf("%s must be a non-negative integer, got %q", name, v)
	}
	return n, nil
}

func envPositive(name string, def int) (int, error) {
	n, err := envInt(name, def)
	if err == nil && n == 0 {
		err = fmt.Errorf("%s must be positive", name)
	}
	return n, err
}

func loadConfig() (config, error) {
	c := config{
		addr:       envString("LAYA_LISTEN", ":8080"),
		checkpoint: envString("LAYA_CHECKPOINT_DIR", "/opt/laya/checkpoint"),
		graph:      envString("LAYA_ONNX_PATH", "/opt/laya/onnx/laya.onnx"),
		limits:     DefaultLimits,
		model: ResponseModel{
			Name:     envString("LAYA_MODEL_NAME", "convaiinnovations/laya"),
			Revision: envString("LAYA_MODEL_REVISION", "unknown"),
		},
	}
	var errs []error
	var err error
	collect := func(e error) {
		if e != nil {
			errs = append(errs, e)
		}
	}
	c.threads, err = envInt("LAYA_THREADS", 0)
	collect(err)
	c.concurrent, err = envPositive("LAYA_MAX_CONCURRENT", 1)
	collect(err)
	c.queue, err = envInt("LAYA_MAX_QUEUE", 4)
	collect(err)
	c.perPass, err = envPositive("LAYA_QUESTIONS_PER_PASS", 4)
	collect(err)
	secs, err := envPositive("LAYA_REQUEST_TIMEOUT_SECONDS", 30)
	collect(err)
	c.timeout = time.Duration(secs) * time.Second
	body, err := envPositive("LAYA_MAX_BODY_BYTES", int(c.limits.MaxBodyBytes))
	collect(err)
	c.limits.MaxBodyBytes = int64(body)
	c.limits.MaxStateBytes, err = envPositive("LAYA_MAX_STATE_BYTES", c.limits.MaxStateBytes)
	collect(err)
	c.limits.MaxQuestions, err = envPositive("LAYA_MAX_QUESTIONS", c.limits.MaxQuestions)
	collect(err)
	c.limits.MaxOptions, err = envPositive("LAYA_MAX_OPTIONS", c.limits.MaxOptions)
	collect(err)
	if c.limits.MaxOptions < 2 {
		collect(errors.New("LAYA_MAX_OPTIONS must be at least 2"))
	}
	if c.limits.MaxStateBytes > int(c.limits.MaxBodyBytes) {
		collect(errors.New("LAYA_MAX_STATE_BYTES must not exceed LAYA_MAX_BODY_BYTES"))
	}
	return c, errors.Join(errs...)
}

// laya adapts *agent.Agent to Classifier.
type laya struct {
	a       *agent.Agent
	perPass int
}

func (l laya) Predict(ctx context.Context, state string, qs schema.Questions) (schema.Prediction, error) {
	return predictInChunks(ctx, qs, l.perPass, func(ctx context.Context, sub schema.Questions) (schema.Prediction, error) {
		return l.a.Predict(ctx, state, sub)
	})
}

func openModel(c config) (*agent.Agent, error) {
	threads := c.threads
	if threads == 0 {
		// ONNX Runtime would size its pool from the host's cores; GOMAXPROCS follows the
		// container's CPU limit.
		threads = runtime.GOMAXPROCS(0)
	}
	sess, err := onnx.Open(c.graph, onnx.WithIntraOpThreads(threads))
	if err != nil {
		return nil, err
	}
	// agent.Open closes the session when it fails.
	return agent.Open(os.DirFS(c.checkpoint), sess)
}

// newHTTPServer is the listener configuration main uses.
func newHTTPServer(addr string, h http.Handler, timeout time.Duration) *http.Server {
	return &http.Server{
		Addr:              addr,
		Handler:           h,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       bodyReadTimeout,
		WriteTimeout:      writeTimeout(timeout),
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    16 << 10,
	}
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	c, err := loadConfig()
	if err != nil {
		log.Fatalf("configuration: %v", err)
	}
	srv := NewServer(c.limits, c.timeout, c.concurrent, c.queue, c.model)
	httpServer := newHTTPServer(c.addr, srv.Handler(), c.timeout)
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()

	failed := make(chan error, 2)
	go func() {
		start := time.Now()
		a, err := openModel(c)
		if err != nil {
			failed <- fmt.Errorf("loading the model: %w", err)
			return
		}
		srv.SetClassifier(laya{a: a, perPass: c.perPass})
		log.Printf("model %s@%s loaded in %s", c.model.Name, c.model.Revision, time.Since(start).Round(time.Millisecond))
	}()
	go func() {
		log.Printf("listening on %s", c.addr)
		if err := httpServer.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			failed <- err
		}
	}()
	select {
	case err := <-failed:
		log.Fatal(err)
	case <-ctx.Done():
	}
	stop() // a second signal now ends the process at once
	// Endpoints are removed asynchronously after SIGTERM: fail readiness and keep serving for a
	// few seconds so requests already routed here still find a listener.
	srv.Drain()
	time.Sleep(drainDelay)
	shutdown, cancel := context.WithTimeout(context.Background(), shutdownTimeout(c.timeout))
	defer cancel()
	if err := httpServer.Shutdown(shutdown); err != nil {
		log.Printf("shutdown: %v", err)
	}
}
