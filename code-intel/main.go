// Command code-intel is a prototype code-intelligence service (spike, issue #235). It indexes
// one commit of a configured repository with pinned SCIP indexers and answers definition,
// references and enclosing queries from the stored indexes.
//
//	code-intel serve    the HTTP API (authenticated through Kubernetes TokenReview and
//	                    SubjectAccessReview); it reads indexes and queues index requests
//	code-intel worker   the indexing worker: snapshots a commit and runs the indexers
//	code-intel fetch    the fetch service, in its own pod: keeps code-intel's own clones and
//	                    streams the worker a snapshot of the commit it asks for
//	code-intel index    one local index run, for the comparison script (no HTTP, no auth)
//	code-intel query    local queries from JSON lines on stdin, for the comparison script
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func env(name, def string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return def
}

func envSeconds(name string, def int) (time.Duration, error) {
	v := os.Getenv(name)
	if v == "" {
		return time.Duration(def) * time.Second, nil
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("%s must be a positive number of seconds, got %q", name, v)
	}
	return time.Duration(n) * time.Second, nil
}

func envInt(name string, def int) (int, error) {
	v := os.Getenv(name)
	if v == "" {
		return def, nil
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("%s must be a positive integer, got %q", name, v)
	}
	return n, nil
}

// envLimit reads a whole number from 0 (off) to max.
func envLimit(name string, def, max int) (int, error) {
	v := os.Getenv(name)
	if v == "" {
		return def, nil
	}
	n, err := strconv.Atoi(v)
	if err != nil || n < 0 || n > max {
		return 0, fmt.Errorf("%s must be a whole number from 0 to %d, got %q", name, max, v)
	}
	return n, nil
}

func openStore(data string) (*Store, error) {
	ts, err := LoadToolset(env("CODE_INTEL_TOOLSET", "/opt/code-intel/toolset.json"))
	if err != nil {
		return nil, err
	}
	return &Store{root: data, toolset: ts}, nil
}

func toolsFromEnv() Tools {
	return Tools{
		Node:           env("CODE_INTEL_NODE_BIN", "/opt/code-intel/node/bin"),
		ScipPython:     env("CODE_INTEL_SCIP_PYTHON", "/opt/code-intel/npm/node_modules/.bin/scip-python"),
		ScipTS:         env("CODE_INTEL_SCIP_TYPESCRIPT", "/opt/code-intel/npm/node_modules/.bin/scip-typescript"),
		ScipGo:         env("CODE_INTEL_SCIP_GO", "/opt/code-intel/bin/scip-go"),
		GoRoot:         env("CODE_INTEL_GOROOT", "/opt/code-intel/go"),
		Java:           env("CODE_INTEL_JAVA_HOME", "/opt/code-intel/jdk"),
		ScipJava:       env("CODE_INTEL_SCIP_JAVA_JAR", "/opt/code-intel/java/scip-java.jar"),
		ScipJavaPlugin: env("CODE_INTEL_SCIP_JAVA_PLUGIN", "/opt/code-intel/java/scip-plugin.jar"),
		RustAnalyzer:   env("CODE_INTEL_RUST_ANALYZER", "/opt/code-intel/bin/rust-analyzer"),
		Cargo:          env("CODE_INTEL_CARGO_BIN", "/opt/code-intel/rust/bin"),
		RustSysroot:    os.Getenv("CODE_INTEL_RUST_SYSROOT"),
	}
}

func newWorker(store *Store, repos Repos) (*Worker, error) {
	var errs []error
	collect := func(e error) {
		if e != nil {
			errs = append(errs, e)
		}
	}
	timeout, err := envSeconds("CODE_INTEL_INDEX_TIMEOUT_SECONDS", 900)
	collect(err)
	total, err := envSeconds("CODE_INTEL_REQUEST_TIMEOUT_SECONDS", 3600)
	collect(err)
	mem, err := envInt("CODE_INTEL_MEMORY_MB", 2048)
	collect(err)
	javaFiles, err := envInt("CODE_INTEL_MAX_JAVA_FILES", 20000)
	collect(err)
	// Heads unused this many days are evicted, and the least recently used while the index tree
	// is over its budget. Either set to 0 turns that rule off.
	days, err := envLimit("CODE_INTEL_EVICT_AFTER_DAYS", 14, 3650)
	collect(err)
	gib, err := envLimit("CODE_INTEL_MAX_INDEX_GIB", 16, 1<<20)
	collect(err)
	if err := errors.Join(errs...); err != nil {
		return nil, err
	}
	return &Worker{
		store: store, repos: repos, tools: toolsFromEnv(),
		limits: Limits{Timeout: timeout, MemoryMB: mem, MaxOutput: MaxIndexBytes, MaxHead: MaxHeadBytes,
			MaxJavaFiles: javaFiles},
		snapshot: DefaultSnapshotLimits,
		scratch:  absolute(env("CODE_INTEL_SCRATCH", "/scratch")),
		total:    total,
		logf:     log.Printf,
		evict: EvictPolicy{MaxAge: time.Duration(days) * 24 * time.Hour, MaxBytes: int64(gib) << 30,
			Recent: time.Hour},
		tips: func(ctx context.Context, checkout string) (map[string]bool, error) {
			return RefTips(ctx, checkout, absolute(env("CODE_INTEL_SCRATCH", "/scratch")))
		},
	}, nil
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: code-intel serve|worker|fetch|index|query")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "serve":
		err = serve()
	case "worker":
		err = worker()
	case "fetch":
		err = fetcher()
	case "index":
		err = indexLocal(os.Args[2:])
	case "query":
		err = queryLocal(os.Args[2:])
	default:
		err = fmt.Errorf("unknown command %q", os.Args[1])
	}
	if err != nil {
		log.Fatal(err)
	}
}

func serve() error {
	data := env("CODE_INTEL_DATA", "/data")
	store, err := openStore(data)
	if err != nil {
		return err
	}
	repos, err := LoadRepos(env("CODE_INTEL_REPOS", "/etc/code-intel/repos.json"))
	if err != nil {
		return err
	}
	audience, namespace := os.Getenv("CODE_INTEL_AUDIENCE"), os.Getenv("CODE_INTEL_NAMESPACE")
	if audience == "" || namespace == "" {
		return errors.New("CODE_INTEL_AUDIENCE and CODE_INTEL_NAMESPACE are required")
	}
	kube, err := NewInCluster()
	if err != nil {
		return err
	}
	cfg := DefaultAPIConfig
	ms, err := envInt("CODE_INTEL_QUERY_TIMEOUT_MS", int(cfg.QueryTimeout/time.Millisecond))
	if err != nil {
		return err
	}
	cfg.QueryTimeout = time.Duration(ms) * time.Millisecond
	if cfg.MaxResults, err = envInt("CODE_INTEL_MAX_RESULTS", cfg.MaxResults); err != nil {
		return err
	}
	if cfg.MaxLoaded, err = envInt("CODE_INTEL_MAX_LOADED", cfg.MaxLoaded); err != nil {
		return err
	}
	resident, err := envInt("CODE_INTEL_MAX_RESIDENT_MB", int(cfg.MaxResident>>20))
	if err != nil {
		return err
	}
	cfg.MaxResident = int64(resident) << 20
	auth := &KubeAuthorizer{API: kube, Audience: audience, Namespace: namespace,
		Allow: 30 * time.Second, Deny: 5 * time.Second, MaxCached: 1024}
	api := NewAPI(cfg, store, repos, auth)
	addr := env("CODE_INTEL_LISTEN", ":8080")
	srv := &http.Server{Addr: addr, Handler: api.Handler(), ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout: 10 * time.Second, WriteTimeout: cfg.QueryTimeout + 30*time.Second, IdleTimeout: 60 * time.Second,
		MaxHeaderBytes: 16 << 10}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	failed := make(chan error, 1)
	go func() {
		log.Printf("listening on %s (toolset %s, %d repositories)", addr, store.toolset.ID(), len(repos))
		if err := srv.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			failed <- err
		}
	}()
	select {
	case err := <-failed:
		return err
	case <-ctx.Done():
	}
	api.draining.Store(true)
	time.Sleep(3 * time.Second)
	shutdown, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	return srv.Shutdown(shutdown)
}

func worker() error {
	store, err := openStore(env("CODE_INTEL_DATA", "/data"))
	if err != nil {
		return err
	}
	repos, err := LoadRepos(env("CODE_INTEL_REPOS", "/etc/code-intel/repos.json"))
	if err != nil {
		return err
	}
	w, err := newWorker(store, repos)
	if err != nil {
		return err
	}
	fetchTimeout, err := envSeconds("CODE_INTEL_FETCH_TIMEOUT_SECONDS", 600)
	if err != nil {
		return err
	}
	fetchURL, err := fetchServiceURL()
	if err != nil {
		return err
	}
	// Waiting covers a fetch of the same repository already running, then this one, then
	// streaming the snapshot (each bounded by the fetch timeout in the fetch service), plus the
	// checks after each fetch and listing the tree.
	client := &SnapshotClient{URL: fetchURL, AuthFile: env("CODE_INTEL_FETCH_AUTH", defaultFetchAuth),
		Wait: 3*fetchTimeout + 2*time.Minute}
	w.remote = client.Snapshot
	if msg := fetchWaitWarning(w.total, client.Wait, w.limits.Timeout); msg != "" {
		log.Print(msg)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	log.Printf("worker started (toolset %s)", store.toolset.ID())
	w.Loop(ctx, 2*time.Second)
	return nil
}

// fetchWaitWarning says when the per-commit deadline does not cover the wait for the fetch
// service and one indexer's timeout after it: a fetch that runs that long leaves the head to end
// at the deadline instead, which spends its attempt where the fetch's own timeout would not.
func fetchWaitWarning(total, wait, index time.Duration) string {
	if total >= wait+index {
		return ""
	}
	return fmt.Sprintf("warning: CODE_INTEL_REQUEST_TIMEOUT_SECONDS (%s) does not cover the wait for the fetch service "+
		"(%s: three CODE_INTEL_FETCH_TIMEOUT_SECONDS plus two minutes) and CODE_INTEL_INDEX_TIMEOUT_SECONDS (%s): "+
		"a slow fetch will spend the head's attempts", total, wait, index)
}

// defaultFetchAuth is the shared secret the worker and the fetch service hold, and the api
// container does not.
const defaultFetchAuth = "/etc/code-intel-fetch-auth/secret"

// fetchServiceURL is CODE_INTEL_FETCH_URL, or else the code-intel-fetch Service's address from
// the variables Kubernetes sets for it: the worker's pod has no DNS, so it cannot look the
// name up.
func fetchServiceURL() (string, error) {
	if u := os.Getenv("CODE_INTEL_FETCH_URL"); u != "" {
		return u, nil
	}
	host, port := os.Getenv("CODE_INTEL_FETCH_SERVICE_HOST"), os.Getenv("CODE_INTEL_FETCH_SERVICE_PORT")
	if host == "" || port == "" {
		return "", errors.New("no address for the fetch service: the code-intel-fetch Service did not exist when this pod " +
			"started, or service links are off. Apply k8s/code-intel, then restart the code-intel Deployment")
	}
	return "http://" + net.JoinHostPort(host, port), nil
}

// fetcher is `code-intel fetch`, the fetch service in its own pod: it alone writes the clones,
// reads the forge credentials and reaches the forge.
func fetcher() error {
	repos, err := LoadRepos(env("CODE_INTEL_REPOS", "/etc/code-intel/repos.json"))
	if err != nil {
		return err
	}
	timeout, err := envSeconds("CODE_INTEL_FETCH_TIMEOUT_SECONDS", 600)
	if err != nil {
		return err
	}
	auth := env("CODE_INTEL_FETCH_AUTH", defaultFetchAuth)
	if _, err := readSecret(auth); err != nil {
		return fmt.Errorf("%s: %w", auth, err)
	}
	// git's HOME: empty and private to this process. Nothing is read from it.
	home, err := os.MkdirTemp("", "git-home-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(home)
	f := NewFetcher(absolute(env("CODE_INTEL_CLONES", "/clones")), os.Getenv("CODE_INTEL_FETCH_CREDENTIALS"), home,
		timeout, repos)
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	// Streaming one snapshot gets as long as one fetch.
	s := NewFetchServer(f, repos, auth, DefaultSnapshotLimits, timeout)
	return serveFetch(ctx, env("CODE_INTEL_FETCH_LISTEN", ":8081"), s)
}

// indexLocal indexes one commit of a local checkout into a data directory and prints the
// status. It is for the comparison script and for trying indexers by hand.
func indexLocal(args []string) error {
	fs := flag.NewFlagSet("index", flag.ExitOnError)
	data := fs.String("data", "", "data directory")
	name := fs.String("repo", "", "repository name")
	checkout := fs.String("checkout", "", "absolute path of a local clone")
	sha := fs.String("sha", "", "full commit id")
	scratch := fs.String("scratch", os.TempDir(), "scratch directory")
	only := fs.String("languages", "", "comma-separated languages to index (default: all)")
	fs.Parse(args)
	store, err := openStore(*data)
	if err != nil {
		return err
	}
	repos := Repos{*name: {Name: *name, Checkout: *checkout}}
	w, err := newWorker(store, repos)
	if err != nil {
		return err
	}
	// Indexers run with the snapshot as their working directory: every path handed to them must
	// be absolute, so a relative --scratch is resolved now.
	if w.scratch, err = filepath.Abs(*scratch); err != nil {
		return err
	}
	if *only != "" {
		// A filtered run is another index: it gets a toolset of just those languages, so it is
		// stored apart and never replaces (or deletes files of) the full index of the commit.
		w.only = map[string]bool{}
		for _, l := range strings.Split(*only, ",") {
			w.only[strings.TrimSpace(l)] = true
		}
		if store.toolset, err = filteredToolset(store.toolset, *only); err != nil {
			return err
		}
	}
	st := w.Index(context.Background(), Request{Repo: *name, SHA: *sha, Requested: time.Now()})
	if err := store.WriteStatus(st); err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(st)
}

// queryLocal answers JSON-line queries ({"kind": ..., "path": ..., "line": ..., "column": ...})
// for one head, with the time each took. The first line reports the load.
func queryLocal(args []string) error {
	fs := flag.NewFlagSet("query", flag.ExitOnError)
	data := fs.String("data", "", "data directory")
	name := fs.String("repo", "", "repository name")
	sha := fs.String("sha", "", "full commit id")
	timeout := fs.Duration("timeout", 2*time.Second, "per-query deadline")
	file := fs.String("index", "", "query this one .scip file instead of a stored head")
	only := fs.String("languages", "", "the --languages of the index run to query")
	fs.Parse(args)
	store := &Store{root: *data, toolset: &Toolset{}}
	if *file == "" {
		var err error
		if store, err = openStore(*data); err != nil {
			return err
		}
		if *only != "" {
			if store.toolset, err = filteredToolset(store.toolset, *only); err != nil {
				return err
			}
		}
	}
	api := NewAPI(DefaultAPIConfig, store, Repos{*name: {Name: *name}}, nil)
	if *file != "" {
		*sha = strings.Repeat("0", 40)
		api.loader = func(ctx context.Context, _ string, _ Status) (*Head, error) {
			b, err := os.ReadFile(*file)
			if err != nil {
				return nil, err
			}
			ix, err := DecodeIndex(ctx, b)
			if err != nil {
				return nil, err
			}
			return NewHead(ctx, []*Index{ix}, int64(len(b)))
		}
		dir := store.HeadDir(*name, *sha)
		if err := os.MkdirAll(dir, 0o750); err != nil {
			return err
		}
		if err := store.WriteStatus(Status{Repo: *name, SHA: *sha, State: StateReady}); err != nil {
			return err
		}
	}
	out := json.NewEncoder(os.Stdout)
	load := map[string]any{}
	if st, err := store.Status(*name, *sha); err == nil && api.byModule(st) {
		// Too large to load whole: each query loads the modules it needs, as the service does.
		load["status"], load["by_module"] = "", true
	} else {
		// The heap the loaded head keeps, measured, beside the estimate the service budgets by.
		before := liveHeapBytes()
		start := time.Now()
		head, _, status, err := api.head(context.Background(), *name, *sha)
		load["load_ms"], load["status"] = float64(time.Since(start).Microseconds())/1000, status
		if head != nil {
			load["documents"], load["declared_external"] = len(head.docs), len(head.external)
			load["resident_bytes"], load["live_heap_bytes"] = head.Resident(), liveHeapBytes()-before
		}
		if err != nil {
			load["error"] = err.Error()
		}
	}
	out.Encode(load)
	in := bufio.NewScanner(os.Stdin)
	in.Buffer(make([]byte, 64<<10), 1<<20)
	for in.Scan() {
		var q struct {
			Kind string `json:"kind"`
			Position
			Limit int `json:"limit"`
		}
		if err := json.Unmarshal(in.Bytes(), &q); err != nil {
			return err
		}
		limit := q.Limit
		if limit <= 0 {
			limit = DefaultAPIConfig.MaxResults
		}
		t := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), *timeout)
		res := api.answer(ctx, q.Kind, queryRequest{Repo: *name, SHA: *sha, Position: q.Position}, limit)
		cancel()
		out.Encode(map[string]any{"ms": float64(time.Since(t).Microseconds()) / 1000, "result": res})
	}
	return in.Err()
}

// filteredToolset is the toolset of a run restricted to some languages: its own id, so its
// indexes live apart from the commit's full index.
func filteredToolset(ts *Toolset, only string) (*Toolset, error) {
	var tools []Tool
	var names []string
	for _, l := range strings.Split(only, ",") {
		t, ok := ts.Tool(strings.TrimSpace(l))
		if !ok {
			return nil, fmt.Errorf("--languages: %q is not a language of the toolset", strings.TrimSpace(l))
		}
		if !slices.Contains(names, t.Language) {
			tools = append(tools, t)
			names = append(names, t.Language)
		}
	}
	if len(tools) == 0 {
		return nil, fmt.Errorf("--languages %q names no language of the toolset", only)
	}
	sort.Strings(names) // "go,python" and "python, go" are one filtered toolset
	return NewToolset(tools, ts.Runtime, "only:"+strings.Join(names, ","))
}

// absolute resolves a path from the environment against the working directory at start.
func absolute(p string) string {
	if a, err := filepath.Abs(p); err == nil {
		return a
	}
	return p
}
