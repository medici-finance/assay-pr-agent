package main

import (
	"bufio"
	"fmt"
	"net"
	"net/http"
	"testing"
	"time"
)

// startServer serves s through a real listener configured as main configures it.
func startServer(t *testing.T, s *Server) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	hs := newHTTPServer("", s.Handler(), s.timeout)
	go hs.Serve(ln)
	t.Cleanup(func() { hs.Close() })
	return ln.Addr().String()
}

// slowRejection sends headers announcing a body, then trickles the body, and returns the
// response the server sends before the body is complete, or fails after budget.
func slowRejection(t *testing.T, addr, contentType string, budget time.Duration) *http.Response {
	t.Helper()
	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	body := severityRequest
	fmt.Fprintf(conn, "POST /v1/classify HTTP/1.1\r\nHost: laya\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n", contentType, len(body))
	stop := make(chan struct{})
	t.Cleanup(func() { close(stop) })
	go func() { // one byte every 200 ms: the whole body would take minutes
		for i := 0; i < len(body); i++ {
			select {
			case <-stop:
				return
			case <-time.After(200 * time.Millisecond):
			}
			if _, err := conn.Write([]byte{body[i]}); err != nil {
				return
			}
		}
	}()
	conn.SetReadDeadline(time.Now().Add(budget))
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatalf("no response within %s while the body was still arriving: %v", budget, err)
	}
	return resp
}

func TestRejectionDoesNotWaitForASlowBody(t *testing.T) {
	small := DefaultLimits
	small.MaxBodyBytes = 64 // below the request's Content-Length
	if len(severityRequest) <= int(small.MaxBodyBytes) {
		t.Fatalf("the 413 case needs a request longer than %d bytes", small.MaxBodyBytes)
	}
	cases := []struct {
		name        string
		classifier  Classifier
		limits      Limits
		contentType string
		setup       func(s *Server)
		status      int
		retry       bool
	}{
		{"draining", &stub{}, DefaultLimits, "application/json", func(s *Server) { s.Drain() }, 503, true},
		{"queue full", &stub{}, DefaultLimits, "application/json", func(s *Server) {
			for i := 0; i < cap(s.admitted); i++ {
				s.admitted <- struct{}{}
			}
		}, 503, true},
		{"loading", nil, DefaultLimits, "application/json", func(*Server) {}, 503, true},
		{"wrong content type", &stub{}, DefaultLimits, "text/plain", func(*Server) {}, 415, false},
		{"declared body too large", &stub{}, small, "application/json", func(*Server) {}, 413, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := newTestServer(tc.classifier, tc.limits)
			tc.setup(s)
			resp := slowRejection(t, startServer(t, s), tc.contentType, 2*time.Second)
			if resp.StatusCode != tc.status || (tc.retry && resp.Header.Get("Retry-After") == "") {
				t.Errorf("got %d (Retry-After %q), want %d", resp.StatusCode, resp.Header.Get("Retry-After"), tc.status)
			}
			if !resp.Close { // set from the response's "Connection: close"
				t.Errorf("no Connection: close: without it net/http reads the whole body before it answers")
			}
		})
	}
}
