package main

import (
	"bufio"
	"io"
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
func slowRejection(t *testing.T, addr string, budget time.Duration) (*http.Response, *bufio.Reader, net.Conn) {
	t.Helper()
	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	body := severityRequest
	fmt.Fprintf(conn, "POST /v1/classify HTTP/1.1\r\nHost: laya\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n", len(body))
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
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, nil)
	if err != nil {
		t.Fatalf("no response within %s while the body was still arriving: %v", budget, err)
	}
	return resp, br, conn
}

func TestRejectionDoesNotWaitForASlowBody(t *testing.T) {
	cases := map[string]func(s *Server){
		"draining": func(s *Server) { s.Drain() },
		"queue full": func(s *Server) {
			for i := 0; i < cap(s.admitted); i++ {
				s.admitted <- struct{}{}
			}
		},
	}
	for name, setup := range cases {
		t.Run(name, func(t *testing.T) {
			s := newTestServer(&stub{}, DefaultLimits)
			setup(s)
			resp, br, conn := slowRejection(t, startServer(t, s), 2*time.Second)
			if resp.StatusCode != 503 || resp.Header.Get("Retry-After") == "" {
				t.Errorf("got %d (Retry-After %q), want 503 with Retry-After", resp.StatusCode, resp.Header.Get("Retry-After"))
			}
			if !resp.Close { // set from the response's "Connection: close"
				t.Errorf("the connection is kept open for a body nobody will read")
			}
			// The server must also let go of the socket rather than keep reading the trickle.
			io.Copy(io.Discard, resp.Body)
			conn.SetReadDeadline(time.Now().Add(2 * time.Second))
			if _, err := br.ReadByte(); err != io.EOF {
				t.Errorf("server still holds the connection after the refusal: %v", err)
			}
		})
	}
}
