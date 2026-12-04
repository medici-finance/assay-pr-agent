package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
	"unsafe"
)

const (
	symA   = "scip-go gomod example.com/a " + sha1 + " `example.com/a`/F()."
	symB   = "scip-go gomod example.com/b " + sha1 + " `example.com/b`/main()."
	symStd = "scip-go gomod github.com/golang/go/src go1.22 `fmt`/Println()."
)

// modularHead writes a ready head of two Go modules, a and b (b requires a and calls a.F), and
// a Python unit, whose sizes together are over the API's load limit and each under it. It
// returns the load groups the loader was asked for, in order.
func modularHead(t *testing.T, api *API, store *Store) func() []string {
	t.Helper()
	dir := store.HeadDir(repoName, sha1)
	os.MkdirAll(dir, 0o750)
	files := map[string][]byte{
		// a/f.go defines F (lines 0-2) and calls fmt.Println in it; a/g.go calls F.
		"go-a.scip": encodeIndex("file:///src/a",
			fixtureDoc{"f.go", []fixtureOcc{
				{rng: []int32{0, 5, 6}, symbol: symA, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true},
				{rng: []int32{1, 5, 12}, symbol: symStd, typed: true}}},
			fixtureDoc{"g.go", []fixtureOcc{{rng: []int32{3, 1, 2}, symbol: symA, typed: true}}}),
		// b/main.go defines main (lines 0-4), calls a.F on line 2 and fmt.Println on line 3.
		"go-b.scip": encodeIndex("file:///src/b",
			fixtureDoc{"main.go", []fixtureOcc{
				{rng: []int32{0, 5, 9}, symbol: symB, roles: RoleDefinition, enclosing: []int32{0, 0, 4, 1}, typed: true},
				{rng: []int32{2, 3, 4}, symbol: symA, typed: true},
				{rng: []int32{3, 5, 12}, symbol: symStd, typed: true}}}),
		"python.scip": demoIndex(true),
	}
	size := map[string]int64{}
	for name, b := range files {
		if err := os.WriteFile(filepath.Join(dir, name), b, 0o640); err != nil {
			t.Fatal(err)
		}
		size[name] = int64(len(b))
		// Each unit fits the load limit; together they do not.
		api.cfg.MaxLoadBytes = max(api.cfg.MaxLoadBytes, int64(len(b)))
	}
	err := store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady, Updated: time.Now(),
		Indexers: []IndexerRun{
			{Language: "python", State: "ok", File: "python.scip", Bytes: size["python.scip"], Occurrences: 7},
			{Language: "go:a", State: "ok", File: "go-a.scip", Prefix: "a", Bytes: size["go-a.scip"], Occurrences: 3,
				Module: "example.com/a"},
			{Language: "go:b", State: "ok", File: "go-b.scip", Prefix: "b", Bytes: size["go-b.scip"], Occurrences: 3,
				Module: "example.com/b", Requires: []string{"example.com/a", "gopkg.in/yaml.v3"}},
		}})
	if err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	var groups []string
	api.loader = func(ctx context.Context, dir string, st Status) (*Head, error) {
		var names []string
		for _, run := range st.Indexers {
			names = append(names, run.Language)
		}
		mu.Lock()
		groups = append(groups, strings.Join(names, "+"))
		mu.Unlock()
		return api.load(ctx, dir, st)
	}
	return func() []string {
		mu.Lock()
		defer mu.Unlock()
		return slices.Clone(groups)
	}
}

func query(t *testing.T, api *API, kind, body string) map[string]any {
	t.Helper()
	w, out := call(t, api.Handler(), "POST", "/v1/"+kind, "good", `{"repo":"`+repoName+`","sha":"`+sha1+`",`+body+`}`)
	if w.Code != 200 {
		t.Fatalf("%d %v", w.Code, out)
	}
	return out
}

// paths lists an answer's results as path:line.
func paths(out map[string]any) []string {
	var got []string
	results, _ := out["results"].([]any)
	for _, r := range results {
		loc := r.(map[string]any)
		got = append(got, fmt.Sprintf("%s:%d", loc["path"], int(loc["line"].(float64))))
	}
	return got
}

func jsonString(v any) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func TestAHeadOverTheLoadLimitLoadsItsModulesOnDemand(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)

	// A position in b: only b is loaded, then a for the definition b calls.
	out := query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || out["symbol"] != symA || strings.Join(paths(out), ",") != "a/f.go:1" {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:a" {
		t.Fatalf("loads %v", got)
	}

	// F's callers in both modules, in path order: a requires nothing, b requires a.
	out = query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if enc := out["results"].([]any)[1].(map[string]any)["enclosing"].(map[string]any); enc["symbol"] != symB {
		t.Fatalf("caller %v", enc)
	}

	// The standard library: no go.mod names it, so only the asking module is searched, and the
	// others are named as not searched.
	out = query(t, api, "references", `"path":"b/main.go","line":4,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "b/main.go:4" ||
		jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("%v", out)
	}

	// By symbol: the defining module answers.
	out = query(t, api, "definition", `"symbol":"`+symA+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/f.go:1" {
		t.Fatalf("%v", out)
	}

	// Another language: the head's other units, together.
	out = query(t, api, "definition", `"path":"pkg/app.py","line":5,"column":9`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "pkg/util.py:1" {
		t.Fatalf("%v", out)
	}
	// A Go file no module holds.
	if out = query(t, api, "enclosing", `"path":"c/x.go","line":1`); out["status"] != StatusNotIndexed {
		t.Fatalf("%v", out)
	}
	// Each group was loaded once, and the whole head never.
	if got := groups(); strings.Join(got, " ") != "go:b go:a python" {
		t.Fatalf("loads %v", got)
	}
}

func TestAHeadThatFitsIsStillLoadedWhole(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	api.cfg.MaxLoadBytes = 1 << 20
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "python+go:a+go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestLoadedHeadsAreBoundedByTheirResidentBytes(t *testing.T) {
	api, store := testAPI(t, Allowed)
	loads := 0
	api.loader = func(ctx context.Context, dir string, st Status) (*Head, error) {
		loads++
		return demoHead(t), nil
	}
	// Room for one demo head's estimate and a half: the count bound is far away.
	api.cfg.MaxLoaded = 32
	api.cfg.MaxResident = demoHead(t).Resident() * 3 / 2
	ready(t, store)
	other := strings.Repeat("c", 40)
	os.MkdirAll(store.HeadDir(repoName, other), 0o750)
	store.WriteStatus(Status{Repo: repoName, SHA: other, State: StateReady})
	for _, s := range []string{sha1, sha1, other, other, sha1} {
		if _, _, status, err := api.head(context.Background(), repoName, s); status != "" || err != nil {
			t.Fatal(status, err)
		}
	}
	if loads != 3 {
		t.Fatalf("loads %d, want 3", loads)
	}
	// A head over the budget on its own is kept while it is the one in use. (Under mu: the last
	// load's eviction may still be running.)
	api.mu.Lock()
	api.cfg.MaxResident = 1
	api.mu.Unlock()
	for i := 0; i < 3; i++ {
		api.head(context.Background(), repoName, other)
	}
	if loads != 4 {
		t.Fatalf("loads %d, want 4", loads)
	}
}

func TestASearchOverTheResidentBudgetIsCutToTheAskingAndDefiningModules(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	// Room for one module's estimated heap, not for the two the search would load.
	api.cfg.MaxResident = 300
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4" || jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
}

func TestAStandardLibraryDefinitionAskedByPositionIsComplete(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	out := query(t, api, "definition", `"path":"b/main.go","line":4,"column":6`)
	if out["status"] != StatusOK || out["symbol"] != symStd || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
}

func TestASymbolOfAModuleNoGoModNamesIsAnsweredFromTheModulesThatMayUseIt(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	out := query(t, api, "references", `"symbol":"`+symStd+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/f.go:2" || jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
	// The first module knows the symbol, and no module of the head defines it: complete.
	out = query(t, api, "definition", `"symbol":"`+symStd+`"`)
	if out["status"] != StatusOK || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	// A dependency both modules require: the first is asked, and as it does not know the
	// symbol, the other, which may mention it, is searched too. Neither does: complete.
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"gopkg.in/yaml.v3"}
	store.WriteStatus(st)
	before := len(groups())
	out = query(t, api, "definition", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups()[before:]; strings.Join(got, " ") != "go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestGoModFileIsBounded(t *testing.T) {
	dir := t.TempDir()
	write := func(body string) string {
		f := filepath.Join(dir, "go.mod")
		// A go directive of 1.17 or later, so the requires listed are all there are.
		os.WriteFile(f, []byte("go 1.22\n"+body), 0o640)
		return f
	}
	long := "example.com/" + strings.Repeat("x", 600)
	if m, r, _ := goModFile(write("module " + long + "\nrequire example.com/a v1\n")); m != "" || strings.Join(r, ",") != "example.com/a" {
		t.Fatalf("long module: %q %v", m, r)
	}
	// A require too long to record could hide a module that refers to anything: it may.
	if _, r, _ := goModFile(write("module m\nrequire (\n\texample.com/a v1\n\t" + long + " v1\n)\n")); strings.Join(r, ",") != "*" {
		t.Fatalf("long require: %v", r)
	}
	var many strings.Builder
	many.WriteString("module m\nrequire (\n")
	for i := 0; i <= maxRequires; i++ {
		fmt.Fprintf(&many, "\texample.com/r%d v1\n", i)
	}
	many.WriteString(")\n")
	if _, r, _ := goModFile(write(many.String())); strings.Join(r, ",") != "*" {
		t.Fatalf("many requires: %d", len(r))
	}
	// A replaced module is a dependency too: before Go 1.17 a go.mod need not require a module
	// it reaches only through another.
	if _, r, _ := goModFile(write("module m\nrequire example.com/b v1\nreplace example.com/a => ../a\nreplace (\n\texample.com/b => ../b\n\texample.com/c v1 => ../c\n)\n")); strings.Join(r, ",") != "example.com/b,example.com/a,example.com/c" {
		t.Fatalf("replace: %v", r)
	}
	// An empty block on one line closes there.
	if _, r, _ := goModFile(write("module m\nrequire ()\nrequire example.com/a v1\n")); strings.Join(r, ",") != "example.com/a" {
		t.Fatalf("require (): %v", r)
	}
	// "require(" with no space opens a block too, as Go's own go.mod lexer has it.
	if m, r, _ := goModFile(write("module m\nrequire(\n\texample.com/a v1\n)\nreplace(\n\texample.com/a => ../a\n)\n")); m != "m" ||
		strings.Join(r, ",") != "example.com/a" {
		t.Fatalf("require(: %q %v", m, r)
	}
	// A go.mod that cannot be read may require anything: recorded as such, so that a read one
	// that lists no requires is not taken for it.
	if m, r, a := goModFile(write("module m\n" + strings.Repeat("// padding\n", 30000))); m != "" || strings.Join(r, ",") != "*" || a {
		t.Fatalf("oversized go.mod read: %q %v %v", m, r, a)
	}
	if m, r, a := goModFile(filepath.Join(dir, "missing", "go.mod")); m != "" || strings.Join(r, ",") != "*" || a {
		t.Fatalf("missing go.mod: %q %v %v", m, r, a)
	}
	// Written here, not by write: a go 1.17 go.mod lists every module it requires, so one that
	// lists none requires none.
	plain := filepath.Join(dir, "plain.mod")
	os.WriteFile(plain, []byte("module m\n\ngo 1.17\n"), 0o640)
	if m, r, a := goModFile(plain); m != "m" || r != nil || a {
		t.Fatalf("no requires: %q %v %v", m, r, a)
	}
}

func TestAGoModBefore117MayImportWhatItDoesNotRequire(t *testing.T) {
	f := filepath.Join(t.TempDir(), "go.mod")
	// Every one keeps what it lists; an old one may require others beside (requiresAny).
	for version, anyOther := range map[string]bool{
		"":                    true, // no go directive: Go reads it as 1.16
		"go 1.16\n":           true,
		"go 1.9\n":            true,
		"go 1.17\n":           false,
		"go 1.21.0\n":         false,
		"go 1.22rc1\n":        false,
		"go 1.100\n":          false,
		"go one\n":            true,
		"go 2.0\n":            true,
		"go \"1.22\"\n":       true,
		"go 1.22 // padded\n": false,
		"go 1.17x\n":          true,
		"go 1.20.1.1\n":       true,
		"go 1.21-foo\n":       true,
		"go 1.21beta1\n":      false,
		"go 1.22alpha1\n":     false,
		"go 1.17alpha1\n":     true,
		"go 1.17rc1\n":        true,
		"go 1.17beta1\n":      true,
		"go 1.17.1\n":         false,
	} {
		os.WriteFile(f, []byte("module m\n"+version+"require example.com/a v1\n"), 0o640)
		if m, r, a := goModFile(f); m != "m" || strings.Join(r, ",") != "example.com/a" || a != anyOther {
			t.Errorf("%q: %q %v %v, want any=%v", version, m, r, a, anyOther)
		}
	}
	// An old go.mod at the limit keeps every module it names: that it may require others too
	// is recorded beside them, not in place of them.
	var full strings.Builder
	full.WriteString("module m\nrequire (\n")
	for i := 0; i < maxRequires; i++ {
		fmt.Fprintf(&full, "\texample.com/r%d v1\n", i)
	}
	full.WriteString(")\n")
	os.WriteFile(f, []byte(full.String()), 0o640)
	if _, r, a := goModFile(f); len(r) != maxRequires || !slices.Contains(r, "example.com/r63") || !a {
		t.Errorf("%d requires and no go directive: %v recorded", maxRequires, r)
	}
	// Over the limit, the list is not kept: "*" alone, and requiresAny says nothing more.
	full.Reset()
	full.WriteString("module m\nrequire (\n")
	for i := 0; i <= maxRequires; i++ {
		fmt.Fprintf(&full, "\texample.com/r%d v1\n", i)
	}
	full.WriteString(")\n")
	os.WriteFile(f, []byte(full.String()), 0o640)
	if _, r, a := goModFile(f); strings.Join(r, ",") != "*" || a {
		t.Errorf("%d requires and no go directive: %v %v", maxRequires+1, r, a)
	}
	// A go directive after a require that does not decode does not make the requires complete.
	os.WriteFile(f, []byte("module m\nrequire \"example.com/\\q\" v0\ngo 1.22\n"), 0o640)
	if _, r, _ := goModFile(f); strings.Join(r, ",") != "*" {
		t.Errorf("go after a bad require: %v", r)
	}
}

func TestAStandardLibraryQueryLoadsNoOtherModule(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a's go.mod requires anything and its path is unknown: it may refer to, or define, any
	// symbol. The standard library's any module may use: a is listed, not loaded, for both.
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Module, st.Indexers[1].Requires = "", []string{"*"}
	store.WriteStatus(st)
	out := query(t, api, "references", `"path":"b/main.go","line":4,"column":6`)
	if strings.Join(paths(out), ",") != "b/main.go:4" || jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("references %v", out)
	}
	out = query(t, api, "definition", `"path":"b/main.go","line":4,"column":6`)
	if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("definition %v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestASearchOverTheLoadedCountIsCutToo(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	api.cfg.MaxLoaded = 1
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4" || jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
}

func TestADefinitionListsAModuleWhosePathIsUnknownItDidNotSearch(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	// a's go.mod could not be read: the symbol's module may be a.
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Module = ""
	store.WriteStatus(st)
	out := query(t, api, "definition", `"path":"b/main.go","line":4,"column":6`)
	if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("%v", out)
	}
	// b requires a, whose path is unknown: a.F's definition may be there. A query may load
	// only its home module, so a cannot be searched. (Under mu: b's load may still be evicting.)
	api.mu.Lock()
	api.cfg.MaxLoaded = 1
	api.mu.Unlock()
	out = query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("%v", out)
	}
}

func TestQuotedGoModPathsAreDecodedOrDistrusted(t *testing.T) {
	f := filepath.Join(t.TempDir(), "go.mod")
	os.WriteFile(f, []byte("go 1.22\nmodule \"example.com/\\u0062\"\nrequire \"example.com/\\x61\" v0\nrequire `example.com/c` v0\n"), 0o640)
	if m, r, _ := goModFile(f); m != "example.com/b" || strings.Join(r, ",") != "example.com/a,example.com/c" {
		t.Fatalf("%q %v", m, r)
	}
	// A quoted path that does not decode is not trusted: no module path, and any require.
	os.WriteFile(f, []byte("go 1.22\nmodule \"example.com/\\q\"\nrequire \"example.com/\\q\" v0\n"), 0o640)
	if m, r, _ := goModFile(f); m != "" || strings.Join(r, ",") != "*" {
		t.Fatalf("%q %v", m, r)
	}
}

func TestModulesSharingAPathHaveNone(t *testing.T) {
	runs := []IndexerRun{{Language: "go:a", Module: "m"}, {Language: "go:b", Module: "m"}, {Language: "go:c", Module: "c"},
		{Language: "python", Module: ""}}
	forgetSharedModulePaths(runs)
	if runs[0].Module != "" || runs[1].Module != "" || runs[2].Module != "c" {
		t.Fatalf("%+v", runs)
	}
}

func TestASearchWhoseHeapWouldNotFitIsCutByItsMeasuredHeap(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	// The modules' real heap, as the cache counts it: far more than 1.5 times their tiny files.
	st, _ := store.Status(repoName, sha1)
	dir := store.HeadDir(repoName, sha1)
	ha, err := api.load(context.Background(), dir, groupStatus(st, "go:a"))
	if err != nil {
		t.Fatal(err)
	}
	hb, err := api.load(context.Background(), dir, groupStatus(st, "go:b"))
	if err != nil {
		t.Fatal(err)
	}
	// Room for either module, not both; the file sizes would say both fit.
	api.cfg.MaxResident = ha.Resident() + hb.Resident() - 1
	if float64(st.Indexers[1].Bytes+st.Indexers[2].Bytes)*residentPerIndexByte >= float64(api.cfg.MaxResident) {
		t.Fatal("fixture: the index sizes must fit the budget")
	}
	// The first search may load both, as their sizes allow; once their heap is known, every
	// later one searches what fits and names the rest, rather than reloading both each time.
	query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	for i := 0; i < 2; i++ {
		out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
		if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4" || jsonString(out["incomplete"]) != `["go:b"]` {
			t.Fatalf("%v", out)
		}
	}
}

func TestAnUnknownFileOnAGoOnlyHeadIsNotFound(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	st, _ := store.Status(repoName, sha1)
	st.Indexers = st.Indexers[1:] // Go modules only
	store.WriteStatus(st)
	for file, want := range map[string]string{"README.md": StatusNotFound, "x.py": StatusNotIndexed} {
		out := query(t, api, "definition", `"path":"`+file+`","line":1,"column":1`)
		if out["status"] != want {
			t.Errorf("%s: %v", file, out)
		}
	}
	if got := groups(); len(got) != 0 {
		t.Fatalf("loads %v", got)
	}
}

func TestASearchLeavesHalfTheCacheToOtherQueries(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	st, _ := store.Status(repoName, sha1)
	dir := store.HeadDir(repoName, sha1)
	ha, _ := api.load(context.Background(), dir, groupStatus(st, "go:a"))
	hb, _ := api.load(context.Background(), dir, groupStatus(st, "go:b"))
	// Both fit the whole budget, not half of it.
	api.cfg.MaxResident = ha.Resident() + hb.Resident() + 1
	query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
}

func TestResettingTheRememberedHeapKeepsWhatIsLoaded(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	query(t, api, "definition", `"path":"a/f.go","line":1,"column":6`)
	api.mu.Lock()
	for i := len(api.resident); i < 4096; i++ {
		api.resident[fmt.Sprint(i)] = 1
	}
	api.mu.Unlock()
	query(t, api, "definition", `"path":"b/main.go","line":1,"column":6`) // loads b: the map is reset
	st, _ := store.Status(repoName, sha1)
	for _, id := range []string{"go:a", "go:b"} {
		if _, ok := api.knownResident(store.HeadDir(repoName, sha1), st, id); !ok {
			t.Fatalf("%s forgotten", id)
		}
	}
	api.mu.Lock()
	n := len(api.resident)
	api.mu.Unlock()
	if n != 2 {
		t.Fatalf("%d remembered", n)
	}
}

func TestAFileNoIndexerReadsLoadsNothing(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// With other units in the head, and with only failed ones.
	for _, failed := range []bool{false, true} {
		if failed {
			st, _ := store.Status(repoName, sha1)
			st.Indexers[0].State = "failed"
			store.WriteStatus(st)
		}
		for file, want := range map[string]string{"go.mod": StatusNotFound, "a/README.md": StatusNotFound} {
			if out := query(t, api, "definition", `"path":"`+file+`","line":1,"column":1`); out["status"] != want {
				t.Errorf("failed=%v %s: %v", failed, file, out)
			}
		}
	}
	if out := query(t, api, "definition", `"path":"pkg/app.py","line":1,"column":1`); out["status"] != StatusNotIndexed {
		t.Errorf("python unit failed: %v", out)
	}
	if got := groups(); len(got) != 0 {
		t.Fatalf("loads %q", got)
	}
}

func TestADefinitionNamesOnlyTheModulesThatCouldDefineIt(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	st, _ := store.Status(repoName, sha1)
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:c", State: "ok", File: "go-c.scip", Prefix: "c", Bytes: 1,
		Occurrences: 1, Module: "example.com/c"})
	st.Indexers[1].Module = "" // a's path unknown; c's known
	store.WriteStatus(st)
	api.cfg.MaxLoaded = 1 // a query may load only its home module, so a cannot be searched
	out := query(t, api, "definition", `"path":"b/main.go","line":4,"column":6`)
	if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("%v", out)
	}
}

func TestAModuleNeverLoadedIsCostedByItsOwnSizeNotTheAskingModules(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	st, _ := store.Status(repoName, sha1)
	dir := store.HeadDir(repoName, sha1)
	ha, _ := api.load(context.Background(), dir, groupStatus(st, "go:a"))
	// b's index is large as status records it; a, the asking module, is small and dense.
	st.Indexers[2].Bytes = 10 * ha.Resident()
	store.WriteStatus(st)
	b := float64(st.Indexers[2].Bytes)
	ratioA := float64(ha.Resident()) / float64(st.Indexers[1].Bytes)
	// Half the cache holds a and b at 1.5 bytes per index byte, not at a's own ratio.
	api.cfg.MaxResident = 2 * int64(float64(ha.Resident())+b*residentPerIndexByte+1)
	if float64(ha.Resident())+b*ratioA <= float64(api.cfg.MaxResident)/2 {
		t.Fatal("fixture: a's ratio must put b over half the cache")
	}
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
}

func TestACrossModuleDefinitionNeverLoadsWhatWouldEvictTheAskingModule(t *testing.T) {
	for _, bound := range []string{"count", "heap"} {
		t.Run(bound, func(t *testing.T) {
			api, store := testAPI(t, Allowed)
			api.cfg.MaxLoadBytes = 0
			groups := modularHead(t, api, store)
			if bound == "count" {
				api.cfg.MaxLoaded = 1
			} else {
				st, _ := store.Status(repoName, sha1)
				dir := store.HeadDir(repoName, sha1)
				ha, _ := api.load(context.Background(), dir, groupStatus(st, "go:a"))
				hb, _ := api.load(context.Background(), dir, groupStatus(st, "go:b"))
				// Both fit the whole cache, not the half a search may take.
				api.cfg.MaxResident = ha.Resident() + hb.Resident() + 1
				api.mu.Lock()
				api.resident[groupKey(dir, st, "go:a")] = ha.Resident()
				api.mu.Unlock()
			}
			// b calls a.F: loading a beside b would evict b, so every retry would load both again.
			for i := 0; i < 2; i++ {
				out := query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
				if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:a"]` {
					t.Fatalf("%v", out)
				}
			}
			if got := groups(); strings.Join(got, " ") != "go:b" {
				t.Fatalf("loads %v", got)
			}
		})
	}
}

func TestAnExpiredQueryOnAModuleLessFileIsTimeout(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	res := api.answer(ctx, "enclosing", queryRequest{Repo: repoName, SHA: sha1, Position: Position{Path: "c/x.go", Line: 1}}, 10)
	if res.Status != StatusTimeout {
		t.Fatalf("%+v", res)
	}
}

func TestALoadInternsSymbolsAcrossItsIndexes(t *testing.T) {
	api, store := testAPI(t, Allowed)
	dir := store.HeadDir(repoName, sha1)
	os.MkdirAll(dir, 0o750)
	for _, name := range []string{"one.scip", "two.scip"} {
		b := encodeIndex("file:///src", fixtureDoc{name + ".go", []fixtureOcc{{rng: []int32{0, 5, 6}, symbol: symA, typed: true}}})
		os.WriteFile(filepath.Join(dir, name), b, 0o640)
	}
	h, err := api.load(context.Background(), dir, Status{Indexers: []IndexerRun{
		{Language: "go:one", State: "ok", File: "one.scip"}, {Language: "go:two", State: "ok", File: "two.scip"}}})
	if err != nil || len(h.docs) != 2 {
		t.Fatal(h, err)
	}
	// The estimate counts a symbol once per head: both indexes must hold the one copy.
	if unsafe.StringData(h.docs[0].Occurrences[0].Symbol) != unsafe.StringData(h.docs[1].Occurrences[0].Symbol) {
		t.Fatal("each index keeps its own copy of a shared symbol")
	}
}

func TestAQueryTakesAtMostHalfTheLoadedEntries(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// Three entries: a query of two would leave one to every other query, which evicts its home.
	api.cfg.MaxLoaded = 3
	out := query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("%v", out)
	}
	// b is loaded now; a is not: a search from a may not load b beside it, but may use it.
	query(t, api, "enclosing", `"path":"a/f.go","line":1`)
	st, _ := store.Status(repoName, sha1)
	api.mu.Lock()
	api.drop(groupKey(store.HeadDir(repoName, sha1), st, "go:b"))
	api.mu.Unlock()
	out = query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if strings.Join(paths(out), ",") != "a/g.go:4" || jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
	query(t, api, "enclosing", `"path":"b/main.go","line":1`)
	out = query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("loaded b not searched: %v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestAModuleAlreadyLoadedIsSearchedWithoutRoomForALoad(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	st, _ := store.Status(repoName, sha1)
	dir := store.HeadDir(repoName, sha1)
	ha, _ := api.load(context.Background(), dir, groupStatus(st, "go:a"))
	hb, _ := api.load(context.Background(), dir, groupStatus(st, "go:b"))
	// Both fit the whole cache, not the half one query may load.
	api.cfg.MaxResident = ha.Resident() + hb.Resident() + 1
	query(t, api, "enclosing", `"path":"a/f.go","line":1`)
	query(t, api, "enclosing", `"path":"b/main.go","line":1`)
	// Both are loaded: searching them loads nothing and evicts nothing.
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	out = query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if strings.Join(paths(out), ",") != "a/f.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestADefinitionUsesALoadedTargetUnderTheEntryCap(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	api.cfg.MaxLoaded = 3 // one query may load one entry
	query(t, api, "enclosing", `"path":"a/f.go","line":1`)
	query(t, api, "enclosing", `"path":"b/main.go","line":1`)
	out := query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if strings.Join(paths(out), ",") != "a/f.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

// addModuleC adds a third Go module, c, to modularHead's head: c/c.go calls a.F on line 2.
func addModuleC(t *testing.T, store *Store, module string, requires ...string) {
	t.Helper()
	dir := store.HeadDir(repoName, sha1)
	b := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{{rng: []int32{1, 3, 4}, symbol: symA, typed: true}}})
	if err := os.WriteFile(filepath.Join(dir, "go-c.scip"), b, 0o640); err != nil {
		t.Fatal(err)
	}
	st, _ := store.Status(repoName, sha1)
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:c", State: "ok", File: "go-c.scip", Prefix: "c",
		Bytes: int64(len(b)), Occurrences: 1, Module: module, Requires: requires})
	if err := store.WriteStatus(st); err != nil {
		t.Fatal(err)
	}
}

func TestModulesTakenToRequireAnythingAreSearched(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// No module has example.com/a as its path (a's own is example.com/a2), and both go.mods
	// were over the requires limit, so neither names example.com/a, and either may require it.
	// A whole head answers from both, and so does a head loaded by module.
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Module, st.Indexers[1].Requires = "example.com/a2", []string{"*"}
	st.Indexers[2].Requires = []string{"*"}
	store.WriteStatus(st)
	out := query(t, api, "references", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	// A module whose go.mod rules the module out is not searched, but listed: no go.mod
	// names the module, so which modules use it is not known.
	addModuleC(t, store, "example.com/c")
	out = query(t, api, "references", `"symbol":"`+symA+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" ||
		jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:a" {
		t.Fatalf("loads %v", got)
	}
}

func TestADefinitionInAModuleWhosePathIsSharedIsSearched(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a and c both declare example.com/a, so the worker recorded neither path: either may
	// define a.F, which b calls.
	addModuleC(t, store, "example.com/a")
	st, _ := store.Status(repoName, sha1)
	forgetSharedModulePaths(st.Indexers)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/f.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:a go:c" {
		t.Fatalf("loads %v", got)
	}
	// With room to load only one of them beside b, the other is listed as not searched.
	// (Under mu: the last load's eviction may still be running.)
	api.mu.Lock()
	api.cfg.MaxLoaded = 4
	api.drop(groupKey(store.HeadDir(repoName, sha1), st, "go:a"))
	api.drop(groupKey(store.HeadDir(repoName, sha1), st, "go:c"))
	api.mu.Unlock()
	out = query(t, api, "definition", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/f.go:1" || jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("%v", out)
	}
}

func TestASearchGoesOnPastAModuleThatDoesNotFit(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	addModuleC(t, store, "example.com/c", "example.com/a")
	// b, never loaded, is costed far over the cache; c is loaded already.
	st, _ := store.Status(repoName, sha1)
	st.Indexers[2].Bytes = 1 << 40
	store.WriteStatus(st)
	query(t, api, "enclosing", `"path":"c/c.go","line":2`)
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,c/c.go:2" ||
		jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
	// c not loaded: b, which does not fit, is skipped, and c, which does, is loaded after it.
	api.mu.Lock()
	api.drop(groupKey(store.HeadDir(repoName, sha1), st, "go:c"))
	api.mu.Unlock()
	out = query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if strings.Join(paths(out), ",") != "a/g.go:4,c/c.go:2" || jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
}

func TestASymbolAskedByNameStartsFromTheFirstModuleThatMayRequireItsModule(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// symB's module, example.com/b, is no module's path here: b requires it, and a's go.mod is
	// taken to require anything. a comes first, and the query starts there, as it always has;
	// a does not know symB, so b, which may, is searched after it, and defines it.
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Module, st.Indexers[2].Requires = "example.com/b2", []string{"example.com/b"}
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+symB+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "b/main.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestADependencyAskedByNameIsAnsweredByALaterModuleThatKnowsIt(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not use yaml; b requires yaml and uses
	// it. The query starts from a, and b answers.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Bytes = int64(len(ib))
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || out["symbol"] != yaml || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

// measured loads each module (asking about one of its files), returns the heap the cache
// measured for it, and drops it again unless keep: the next load is cold, and costed at that.
func measured(t *testing.T, api *API, store *Store, keep bool, files map[string]string) map[string]int64 {
	t.Helper()
	dir := store.HeadDir(repoName, sha1)
	st, _ := store.Status(repoName, sha1)
	out := map[string]int64{}
	for id, file := range files {
		query(t, api, "enclosing", `"path":"`+file+`","line":1`)
		n, ok := api.knownResident(dir, st, id)
		if !ok || n <= 0 {
			t.Fatalf("%s: no measured heap", id)
		}
		out[id] = n
		if !keep {
			api.mu.Lock()
			api.drop(groupKey(dir, st, id))
			api.mu.Unlock()
		}
	}
	return out
}

func TestAddedModulesAreSearchedInIndexOrder(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// c asks about yaml; a, first, is taken to require anything, and b names yaml; both use it.
	// Each fits beside c, but not both: a, first in the status, is searched, and b is listed.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	ia := encodeIndex("file:///src/a", fixtureDoc{"f.go", []fixtureOcc{{rng: []int32{0, 1, 2}, symbol: yaml, typed: true}}})
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: yaml, typed: true}}})
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{{rng: []int32{1, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-a.scip"), ia, 0o640)
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires, st.Indexers[1].Bytes = []string{"*"}, int64(len(ia))
	st.Indexers[2].Bytes = int64(len(ib))
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:c", State: "ok", File: "go-c.scip", Prefix: "c",
		Bytes: int64(len(ic)), Occurrences: 1, Module: "example.com/c", Requires: []string{"gopkg.in/yaml.v3"},
		RequiresAny: boolPtr(false)})
	store.WriteStatus(st)
	n := measured(t, api, store, false, map[string]string{"go:a": "a/f.go", "go:b": "b/main.go", "go:c": "c/c.go"})
	api.mu.Lock()
	api.cfg.MaxResident = 2*n["go:c"] + 2*max(n["go:a"], n["go:b"]) + min(n["go:a"], n["go:b"]) - 1
	api.mu.Unlock()
	before := len(groups())
	out := query(t, api, "references", `"path":"c/c.go","line":2,"column":4`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/f.go:1,c/c.go:2" ||
		jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
	if got := groups()[before:]; strings.Join(got, " ") != "go:c go:a" {
		t.Fatalf("loads %v", got)
	}
}

func TestTheDefiningModuleIsWeighedBesideTheAskingOneAlone(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// b asks about a.F, which a defines; c, loaded already, uses it too. a fits beside b, but
	// not beside b and c: a is loaded and searched first, and c, loaded, is searched as well.
	addModuleC(t, store, "example.com/c", "example.com/a")
	n := measured(t, api, store, false, map[string]string{"go:a": "a/f.go"})
	m := measured(t, api, store, true, map[string]string{"go:b": "b/main.go", "go:c": "c/c.go"})
	api.mu.Lock()
	api.cfg.MaxResident = 2*(m["go:b"]+n["go:a"]) + m["go:c"]
	api.mu.Unlock()
	before := len(groups())
	out := query(t, api, "references", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3,c/c.go:2" ||
		out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups()[before:]; strings.Join(got, " ") != "go:a" {
		t.Fatalf("loads %v", got)
	}
}

func TestALoadDoesNotEvictALoadedModuleTheSearchHasStillToUse(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// b asks about a.F; c, loaded first and so the least recently used, uses it too. Another
	// entry fills the cache, so loading a evicts one: not c, which the search has still to use.
	addModuleC(t, store, "example.com/c", "example.com/a")
	n := measured(t, api, store, false, map[string]string{"go:a": "a/f.go"})
	c := measured(t, api, store, true, map[string]string{"go:c": "c/c.go"})
	m := measured(t, api, store, true, map[string]string{"go:b": "b/main.go"})
	limit := 2*(m["go:b"]+n["go:a"]) + c["go:c"]
	done := make(chan struct{})
	close(done)
	api.mu.Lock()
	api.cfg.MaxResident = limit
	api.loaded["other"] = &loading{done: done, head: &Head{resident: limit}}
	api.order = append(api.order, "other")
	api.mu.Unlock()
	before := len(groups())
	out := query(t, api, "references", `"path":"b/main.go","line":3,"column":4`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3,c/c.go:2" ||
		out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups()[before:]; strings.Join(got, " ") != "go:a" {
		t.Fatalf("loads %v", got)
	}
}

func TestWhichModuleEndsADefinitionByNameDoesNotDependOnTheCache(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not use yaml; b and c both require and
	// use it, and c is loaded already. b, first in the status, answers, and c, after it and
	// not searched, is listed.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: yaml, typed: true}}})
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{{rng: []int32{1, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Bytes = int64(len(ib))
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:c", State: "ok", File: "go-c.scip", Prefix: "c",
		Bytes: int64(len(ic)), Occurrences: 1, Module: "example.com/c", Requires: []string{"gopkg.in/yaml.v3"},
		RequiresAny: boolPtr(false)})
	store.WriteStatus(st)
	query(t, api, "enclosing", `"path":"c/c.go","line":2`)
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || out["symbol"] != yaml || jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:c go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestAModuleOfUnknownPathWithNoRequiresIsSearchedForADependency(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// c's path is unknown and it records no requires, with requires_any false: a status written
	// before an unreadable go.mod recorded "*" reads that way. It may require anything.
	addModuleC(t, store, "")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[3].RequiresAny = boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "references", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:c" {
		t.Fatalf("loads %v", got)
	}
}

func TestADefinitionByNameStopsAtTheFirstModuleThatKnowsIt(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not use yaml; b and c both require it,
	// and b uses it. b answers, and c is not loaded. d's path is unknown (its go.mod rules yaml
	// out): it is listed, not loaded, as for any dependency's definition, so the answer is not
	// complete, and c, not searched, is listed too. (Without d, b knowing the symbol would make
	// it complete, as when the starting module knows it.)
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	addModuleC(t, store, "example.com/c", "gopkg.in/yaml.v3")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Bytes = int64(len(ib))
	d := st.Indexers[3]
	d.Language, d.Prefix, d.Module, d.Requires, d.RequiresAny = "go:d", "d", "", []string{"example.com/q"}, boolPtr(false)
	st.Indexers = append(st.Indexers, d)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || out["symbol"] != yaml || jsonString(out["incomplete"]) != `["go:c","go:d"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestADependencyDefinitionLoadsNoModuleWhosePathIsUnknown(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// c's path is unknown, so c may define any symbol of the head; a dependency's symbol (its
	// own version, not the commit) no module of the head defines. b, which requires yaml,
	// answers; c, whose go.mod rules yaml out, is listed, not loaded.
	addModuleC(t, store, "", "example.com/q")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[3].RequiresAny = boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b" {
		t.Fatalf("loads %v", got)
	}
	// Recorded with no requires (as a status written before an unreadable go.mod recorded "*"
	// has it), c may require anything, but names nothing: still listed, not loaded.
	st.Indexers[3].Requires = nil
	store.WriteStatus(st)
	out = query(t, api, "definition", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("no requires: %v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b" {
		t.Fatalf("no requires: loads %v", got)
	} // The same on a status written before requires_any existed.
	st.Indexers[3].RequiresAny = nil
	store.WriteStatus(st)
	out = query(t, api, "definition", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("legacy: %v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b" {
		t.Fatalf("legacy: loads %v", got)
	}
}

func TestAModuleSearchedForADefinitionIsNotListed(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// example.com/z is a module of the head (its symbols carry the commit) whose go.mod could not
	// be read: c, whose path is unknown, may be it. b requires it, so b answers; neither knows X.
	addModuleC(t, store, "")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[2].Requires = []string{"example.com/z"}
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"scip-go gomod example.com/z `+sha1+" `example.com/z`"+`/X()."`)
	if out["status"] != StatusNotFound || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:c" {
		t.Fatalf("loads %v", got)
	}
}

func TestAModuleWhosePathIsUnknownIsSearchedForWhatItMayRequire(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// c's path is unknown, but its go.mod (1.17 or later) was read: it does not require yaml,
	// so it cannot refer to it. b, which requires it, is searched alone.
	addModuleC(t, store, "", "example.com/q")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[3].RequiresAny = boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "references", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestADefinitionOnlyAnotherModuleUsesIsOKWithNoResults(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	// a, which defines F, failed; c (path unknown) calls F; d requires a and does not mention F.
	addModuleC(t, store, "")
	dir := store.HeadDir(repoName, sha1)
	idx := encodeIndex("file:///src/d", fixtureDoc{"d.go", []fixtureOcc{{rng: []int32{0, 1, 2}, symbol: symB, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-d.scip"), idx, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].State = "failed"
	st.Indexers[2].Requires = nil
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:d", State: "ok", File: "go-d.scip", Prefix: "d",
		Bytes: int64(len(idx)), Occurrences: 1, Module: "example.com/d", Requires: []string{"example.com/a"}})
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+symA+`"`)
	// Only a, which failed, is listed (as every answer lists a failed unit); c was searched.
	if out["status"] != StatusOK || out["results"] != nil || jsonString(out["incomplete"]) != `["go:a"]` {
		t.Fatalf("%v", out)
	}
}

func TestAnOldGoModIsSearchedForADependencyOnly(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// c's go.mod is before Go 1.17 and names neither a nor yaml. It may use a dependency it does
	// not name, but not a module of the head: it would have to replace that module by name.
	addModuleC(t, store, "example.com/c")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[3].RequiresAny = boolPtr(true)
	store.WriteStatus(st)
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
	out = query(t, api, "references", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	// A dependency: b names yaml and starts the search, and c may require it, so c is loaded
	// and searched too; a's go.mod rules yaml out. No module knows the symbol.
	if out["status"] != StatusNotFound || out["incomplete"] != nil {
		t.Fatalf("dependency: %v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b go:c" {
		t.Fatalf("dependency: loads %v", got)
	}
}

func TestAModuleWhosePathIsUnknownIsNotSearchedForAModuleWithAnOwner(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// c's path is unknown (another module declares it too, say) and its go.mod names only
	// example.com/q. a owns example.com/a, so c is not a.F's module, and does not require it.
	addModuleC(t, store, "", "example.com/q")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[3].RequiresAny = boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "references", `"path":"a/f.go","line":1,"column":6`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/g.go:4,b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestAModuleIndexedBeforeRequiresAnyIsSearchedAsBefore(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// A status written before requires_any existed: c's path is unknown and its go.mod listed
	// example.com/q, but whether that go.mod was before Go 1.17 (and so may use a dependency it
	// does not list) was not recorded. It is searched, as it was before.
	addModuleC(t, store, "", "example.com/q")
	b, err := os.ReadFile(filepath.Join(store.HeadDir(repoName, sha1), "status.json"))
	if err != nil || strings.Contains(string(b), "requires_any") {
		t.Fatalf("legacy status: %v %s", err, b)
	}
	out := query(t, api, "references", `"symbol":"scip-go gomod gopkg.in/yaml.v3 v3.0.1 `+"`gopkg.in/yaml.v3`"+`/Unmarshal()."`)
	if out["status"] != StatusNotFound || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:b go:c" {
		t.Fatalf("loads %v", got)
	}
}

func boolPtr(b bool) *bool { return &b }

// depHead is modularHead with a, the first module, using example.com/dep (which no go.mod names)
// and c, whose go.mod is over the requires limit and which does not use it.
func depHead(t *testing.T, api *API, store *Store) (func() []string, string) {
	t.Helper()
	groups := modularHead(t, api, store)
	dep := "scip-go gomod example.com/dep v1.0.0 `example.com/dep`/G()."
	dir := store.HeadDir(repoName, sha1)
	ia := encodeIndex("file:///src/a", fixtureDoc{"f.go", []fixtureOcc{{rng: []int32{0, 1, 2}, symbol: dep, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-a.scip"), ia, 0o640)
	addModuleC(t, store, "example.com/c", "*")
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Bytes = int64(len(ia))
	store.WriteStatus(st)
	return groups, dep
}

func TestReferencesByNameStartFromTheFirstModule(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups, dep := depHead(t, api, store)
	// No go.mod names dep: the query starts from a, the first module, and c, which may require
	// anything, is searched after it; b, whose go.mod rules dep out, is listed.
	out := query(t, api, "references", `"symbol":"`+dep+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "a/f.go:1" || jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:c" {
		t.Fatalf("loads %v", got)
	}
}

func TestAQueryByNameStartsFromTheFirstModuleWhenNoGoModNamesItsModule(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes, api.cfg.MaxLoaded = 0, 2 // a query loads one module
	groups, dep := depHead(t, api, store)
	// a, first and not loaded, uses dep; c, later, is taken to require anything. Metadata adds
	// c after a, never in its place.
	out := query(t, api, "definition", `"symbol":"`+dep+`"`)
	if out["status"] != StatusOK || out["symbol"] != dep || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a" {
		t.Fatalf("loads %v", got)
	}
}

func TestAModuleDeclaringTheStandardLibraryPathIsSearchedForItsOwnSymbols(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a declares the standard library's path; its own symbols carry the commit, and b, which
	// requires it, uses one. They are a symbol of this head, not the standard library's.
	own := "scip-go gomod " + stdlibModule + " " + sha1 + " `fmt`/X()."
	dir := store.HeadDir(repoName, sha1)
	ia := encodeIndex("file:///src/a", fixtureDoc{"f.go", []fixtureOcc{
		{rng: []int32{0, 5, 6}, symbol: own, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true}}})
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: own, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-a.scip"), ia, 0o640)
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Module, st.Indexers[1].Bytes = stdlibModule, int64(len(ia))
	st.Indexers[2].Requires, st.Indexers[2].Bytes = []string{stdlibModule}, int64(len(ib))
	store.WriteStatus(st)
	out := query(t, api, "references", `"symbol":"`+own+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "b/main.go:3" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestAModuleOfUnknownPathThatNamesADependencyAnswersItsDefinitionByName(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not use yaml; b requires it and does not
	// use it; c, whose path is unknown, requires and uses it. c answers, searched, not listed.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	addModuleC(t, store, "", "gopkg.in/yaml.v3")
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{{rng: []int32{1, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[3].Bytes, st.Indexers[3].RequiresAny = int64(len(ic)), boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || out["symbol"] != yaml || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b go:c" {
		t.Fatalf("loads %v", got)
	}
}

// budgetHead is modularHead with c asking about yaml, plus a and b: one taken to require
// anything, the other naming yaml, the one at first far over the cache and the other small
// and using yaml.
func budgetHead(t *testing.T, api *API, store *Store, bigFirst bool) (func() []string, string) {
	t.Helper()
	groups := modularHead(t, api, store)
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	small := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: yaml, typed: true}}})
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{{rng: []int32{1, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-b.scip"), small, 0o640)
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	// a comes first in the status, b second; which is big and which names yaml varies.
	st.Indexers[1].Bytes = 1 << 40
	st.Indexers[2].Bytes = int64(len(small))
	if bigFirst {
		st.Indexers[1].Requires = []string{"*"}
		st.Indexers[2].Requires = []string{"gopkg.in/yaml.v3"}
	} else {
		st.Indexers[1].Requires = []string{"gopkg.in/yaml.v3"}
		st.Indexers[2].Requires = []string{"*"}
	}
	st.Indexers = append(st.Indexers, IndexerRun{Language: "go:c", State: "ok", File: "go-c.scip", Prefix: "c",
		Bytes: int64(len(ic)), Occurrences: 1, Module: "example.com/c", Requires: []string{"gopkg.in/yaml.v3"},
		RequiresAny: boolPtr(false)})
	store.WriteStatus(st)
	return groups, yaml
}

func TestAModuleThatDoesNotFitDoesNotStopTheSearch(t *testing.T) {
	for _, bigFirst := range []bool{true, false} {
		t.Run(fmt.Sprint("big * first: ", bigFirst), func(t *testing.T) {
			api, store := testAPI(t, Allowed)
			api.cfg.MaxLoadBytes = 0
			groups, _ := budgetHead(t, api, store, bigFirst)
			// a is far over the cache: listed. b, after it, fits: searched.
			out := query(t, api, "references", `"path":"c/c.go","line":2,"column":4`)
			if out["status"] != StatusOK || strings.Join(paths(out), ",") != "b/main.go:3,c/c.go:2" ||
				jsonString(out["incomplete"]) != `["go:a"]` {
				t.Fatalf("%v", out)
			}
			if got := groups(); strings.Join(got, " ") != "go:c go:b" {
				t.Fatalf("loads %v", got)
			}
		})
	}
}

func TestADefinitionByNameGoesPastAModuleThatOnlyUsesTheSymbol(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// X is of example.com/z, a module of the head (its symbols carry the commit) that no module
	// has as its path. a, first, is taken to require anything and does not know X; b requires
	// z and calls X; c requires z and defines X. The definition is c's, not b's mere use.
	x := "scip-go gomod example.com/z " + sha1 + " `example.com/z`/X()."
	dir := store.HeadDir(repoName, sha1)
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: x, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	addModuleC(t, store, "example.com/c", "example.com/z")
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{
		{rng: []int32{0, 5, 6}, symbol: x, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Requires, st.Indexers[2].Bytes = []string{"example.com/z"}, int64(len(ib))
	st.Indexers[3].Bytes, st.Indexers[3].RequiresAny = int64(len(ic)), boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+x+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "c/c.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b go:c" {
		t.Fatalf("loads %v", got)
	}
}

func TestADefinitionByNameGoesPastAnyModuleThatOnlyUsesTheSymbol(t *testing.T) {
	for _, user := range []string{"home", "unknown path"} {
		t.Run(user, func(t *testing.T) {
			api, store := testAPI(t, Allowed)
			api.cfg.MaxLoadBytes = 0
			groups := modularHead(t, api, store)
			// X is of example.com/z, a module of the head that no module has as its path. a,
			// first, is taken to require anything; c requires z and defines X. The one that calls
			// X is a itself, or b, whose path is unknown: either way the definition is c's.
			x := "scip-go gomod example.com/z " + sha1 + " `example.com/z`/X()."
			dir := store.HeadDir(repoName, sha1)
			use := fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: x, typed: true}}}
			st, _ := store.Status(repoName, sha1)
			if user == "home" {
				ia := encodeIndex("file:///src/a", fixtureDoc{"f.go", use.occs})
				os.WriteFile(filepath.Join(dir, "go-a.scip"), ia, 0o640)
				st.Indexers[1].Bytes = int64(len(ia))
			} else {
				ib := encodeIndex("file:///src/b", use)
				os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
				st.Indexers[2].Module, st.Indexers[2].Bytes = "", int64(len(ib))
			}
			st.Indexers[1].Requires = []string{"*"}
			store.WriteStatus(st)
			addModuleC(t, store, "example.com/c", "example.com/z")
			ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{
				{rng: []int32{0, 5, 6}, symbol: x, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true}}})
			os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
			st, _ = store.Status(repoName, sha1)
			st.Indexers[3].Bytes, st.Indexers[3].RequiresAny = int64(len(ic)), boolPtr(false)
			store.WriteStatus(st)
			out := query(t, api, "definition", `"symbol":"`+x+`"`)
			if out["status"] != StatusOK || strings.Join(paths(out), ",") != "c/c.go:1" || out["incomplete"] != nil {
				t.Fatalf("%v", out)
			}
			want := "go:a go:c"
			if user != "home" {
				want = "go:a go:b go:c"
			}
			if got := groups(); strings.Join(got, " ") != want {
				t.Fatalf("loads %v", got)
			}
		})
	}
}

func TestADefinitionByNameDoesNotListANamingModuleItSearched(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not know yaml; b, whose path is unknown,
	// requires yaml and does not use it; c requires yaml and defines it (a local replace). c
	// answers, and b, searched before it, is not listed.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	addModuleC(t, store, "example.com/c", "gopkg.in/yaml.v3")
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{
		{rng: []int32{0, 5, 6}, symbol: yaml, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Module, st.Indexers[2].Requires = "", []string{"gopkg.in/yaml.v3"}
	st.Indexers[2].RequiresAny = boolPtr(false)
	st.Indexers[3].Bytes, st.Indexers[3].RequiresAny = int64(len(ic)), boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "c/c.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b go:c" {
		t.Fatalf("loads %v", got)
	}
}

func TestADefinitionByNameAnsweredByAModuleThatOnlyUsesAHeadSymbolListsThoseNotSearched(t *testing.T) {
	for _, user := range []string{"home", "naming"} {
		t.Run(user, func(t *testing.T) {
			api, store := testAPI(t, Allowed)
			api.cfg.MaxLoadBytes = 0
			groups := modularHead(t, api, store)
			// X is of example.com/z, a module of the head that no module has as its path. a,
			// first, is taken to require anything; b requires z. a or b calls X, and the other
			// does not know it; c, taken to require anything too, is not searched, and may
			// define X: it is listed.
			x := "scip-go gomod example.com/z " + sha1 + " `example.com/z`/X()."
			dir := store.HeadDir(repoName, sha1)
			use := []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: x, typed: true}}
			st, _ := store.Status(repoName, sha1)
			if user == "home" {
				ia := encodeIndex("file:///src/a", fixtureDoc{"f.go", use})
				os.WriteFile(filepath.Join(dir, "go-a.scip"), ia, 0o640)
				st.Indexers[1].Bytes = int64(len(ia))
			} else {
				ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", use})
				os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
				st.Indexers[2].Bytes = int64(len(ib))
			}
			st.Indexers[1].Requires = []string{"*"}
			st.Indexers[2].Requires = []string{"example.com/z"}
			store.WriteStatus(st)
			addModuleC(t, store, "example.com/c", "*")
			st, _ = store.Status(repoName, sha1)
			st.Indexers[3].RequiresAny = boolPtr(false)
			store.WriteStatus(st)
			out := query(t, api, "definition", `"symbol":"`+x+`"`)
			if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:c"]` {
				t.Fatalf("%v", out)
			}
			if got := groups(); strings.Join(got, " ") != "go:a go:b" {
				t.Fatalf("loads %v", got)
			}
		})
	}
}

func TestADependencyDefinitionByNameListsANamingModuleThatDidNotFit(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not know yaml; b requires yaml and is far
	// over the cache; c requires yaml and defines it (a local replace). c answers, and b, not
	// searched, is listed whichever module answers.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	addModuleC(t, store, "example.com/c", "gopkg.in/yaml.v3")
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{
		{rng: []int32{0, 5, 6}, symbol: yaml, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Requires, st.Indexers[2].Bytes = []string{"gopkg.in/yaml.v3"}, 1<<40
	st.Indexers[3].Bytes, st.Indexers[3].RequiresAny = int64(len(ic)), boolPtr(false)
	store.WriteStatus(st)
	api.mu.Lock()
	api.cfg.MaxResident = 1 << 30
	api.mu.Unlock()
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "c/c.go:1" ||
		jsonString(out["incomplete"]) != `["go:b"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:c" {
		t.Fatalf("loads %v", got)
	}
}

func TestADependencyDefinitionByNameListsTheNamingModulesAfterTheOneThatAnswers(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not know yaml; b requires yaml and only
	// calls it; c requires yaml and defines it (a local replace). b knows it and answers; c,
	// after it and not searched, may define it: listed.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	dir := store.HeadDir(repoName, sha1)
	ib := encodeIndex("file:///src/b", fixtureDoc{"main.go", []fixtureOcc{{rng: []int32{2, 3, 4}, symbol: yaml, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-b.scip"), ib, 0o640)
	addModuleC(t, store, "example.com/c", "gopkg.in/yaml.v3")
	ic := encodeIndex("file:///src/c", fixtureDoc{"c.go", []fixtureOcc{
		{rng: []int32{0, 5, 6}, symbol: yaml, roles: RoleDefinition, enclosing: []int32{0, 0, 2, 1}, typed: true}}})
	os.WriteFile(filepath.Join(dir, "go-c.scip"), ic, 0o640)
	st, _ := store.Status(repoName, sha1)
	st.Indexers[1].Requires = []string{"*"}
	st.Indexers[2].Requires, st.Indexers[2].Bytes = []string{"gopkg.in/yaml.v3"}, int64(len(ib))
	st.Indexers[3].Bytes, st.Indexers[3].RequiresAny = int64(len(ic)), boolPtr(false)
	store.WriteStatus(st)
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || out["symbol"] != yaml || out["results"] != nil ||
		jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

// useIn writes module id's index (file in its prefix) as one occurrence of each symbol, used,
// or defined when def is set, and records its size.
func useIn(t *testing.T, store *Store, id, prefix, file string, def bool, syms ...string) {
	t.Helper()
	var occs []fixtureOcc
	for i, s := range syms {
		o := fixtureOcc{rng: []int32{int32(i), 3, 4}, symbol: s, typed: true}
		if def {
			o = fixtureOcc{rng: []int32{int32(i), 5, 6}, symbol: s, roles: RoleDefinition, enclosing: []int32{int32(i), 0, int32(i), 9}, typed: true}
		}
		occs = append(occs, o)
	}
	b := encodeIndex("file:///src/"+prefix, fixtureDoc{file, occs})
	dir := store.HeadDir(repoName, sha1)
	st, _ := store.Status(repoName, sha1)
	j := slices.IndexFunc(st.Indexers, func(r IndexerRun) bool { return r.Language == id })
	if err := os.WriteFile(filepath.Join(dir, st.Indexers[j].File), b, 0o640); err != nil {
		t.Fatal(err)
	}
	st.Indexers[j].Bytes = int64(len(b))
	store.WriteStatus(st)
}

// setModule sets module id's path and requires.
func setModule(t *testing.T, store *Store, id, module string, requires ...string) {
	t.Helper()
	st, _ := store.Status(repoName, sha1)
	j := slices.IndexFunc(st.Indexers, func(r IndexerRun) bool { return r.Language == id })
	st.Indexers[j].Module, st.Indexers[j].Requires, st.Indexers[j].RequiresAny = module, requires, boolPtr(false)
	store.WriteStatus(st)
}

func TestADependencyDefinitionByNameListsAModuleTakenToRequireAnythingWhenALaterOneAnswers(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// a, first, is taken to require anything and does not know yaml; b requires yaml and calls
	// it, and answers; c, taken to require anything too, is not searched: listed.
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	addModuleC(t, store, "example.com/c", "*")
	setModule(t, store, "go:a", "example.com/a", "*")
	useIn(t, store, "go:b", "b", "main.go", false, yaml)
	setModule(t, store, "go:b", "example.com/b", "gopkg.in/yaml.v3")
	out := query(t, api, "definition", `"symbol":"`+yaml+`"`)
	if out["status"] != StatusOK || jsonString(out["incomplete"]) != `["go:c"]` {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}

func TestIncompleteIsWhatMayHoldTheAnswerLessWhatWasSearched(t *testing.T) {
	yaml := "scip-go gomod gopkg.in/yaml.v3 v3.0.1 `gopkg.in/yaml.v3`/Unmarshal()."
	x := "scip-go gomod example.com/z " + sha1 + " `example.com/z`/X()."
	for _, c := range []struct {
		name  string
		setup func(t *testing.T, api *API, store *Store)
		kind  string
		body  string
		may   []string // every module metadata cannot rule out for the query, in status order
		loads string   // the modules the query loads
	}{
		{"references, all fit", func(t *testing.T, api *API, store *Store) {}, "references",
			`"path":"b/main.go","line":3,"column":4`, []string{"go:a", "go:b"}, "go:b go:a"},
		{"the symbol's module does not fit", func(t *testing.T, api *API, store *Store) {
			api.mu.Lock()
			api.cfg.MaxResident = 1
			api.mu.Unlock()
		}, "definition", `"path":"b/main.go","line":3,"column":4`, []string{"go:a"}, "go:b"},
		{"a dependency, answered by a later module", func(t *testing.T, api *API, store *Store) {
			addModuleC(t, store, "example.com/c", "*")
			setModule(t, store, "go:a", "example.com/a", "*")
			useIn(t, store, "go:b", "b", "main.go", false, yaml)
			setModule(t, store, "go:b", "example.com/b", "gopkg.in/yaml.v3")
		}, "definition", `"symbol":"` + yaml + `"`, []string{"go:a", "go:b", "go:c"}, "go:a go:b"},
		{"a dependency the asking module knows: only a module of unknown path", func(t *testing.T, api *API, store *Store) {
			addModuleC(t, store, "", "gopkg.in/yaml.v3")
			setModule(t, store, "go:a", "example.com/a", "gopkg.in/yaml.v3")
			useIn(t, store, "go:a", "a", "f.go", false, yaml)
		}, "definition", `"symbol":"` + yaml + `"`, []string{"go:c"}, "go:a"},
		{"a head symbol, defined by a naming module", func(t *testing.T, api *API, store *Store) {
			addModuleC(t, store, "example.com/c", "*")
			setModule(t, store, "go:a", "example.com/a", "*")
			useIn(t, store, "go:b", "b", "main.go", true, x)
			setModule(t, store, "go:b", "example.com/b", "example.com/z")
		}, "definition", `"symbol":"` + x + `"`, []string{"go:a", "go:b", "go:c"}, "go:a go:b"},
	} {
		t.Run(c.name, func(t *testing.T) {
			api, store := testAPI(t, Allowed)
			api.cfg.MaxLoadBytes = 0
			groups := modularHead(t, api, store)
			c.setup(t, api, store)
			out := query(t, api, c.kind, c.body)
			loads := groups()
			if strings.Join(loads, " ") != c.loads {
				t.Fatalf("loads %v, want %s", loads, c.loads)
			}
			want := slices.DeleteFunc(slices.Clone(c.may), func(id string) bool { return slices.Contains(loads, id) })
			if got := jsonString(out["incomplete"]); len(want) == 0 && out["incomplete"] != nil ||
				len(want) > 0 && got != jsonString(want) {
				t.Fatalf("incomplete %v, want %v (loads %v): %v", got, want, loads, out)
			}
		})
	}
}

func TestASearchKeepsTheAskingModuleTheMostRecentlyUsed(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	// b asks about a.F; c, loaded, uses it too. Refreshing c before loading a must not leave
	// b older than it: b, the asking module, stays the most recently used of the two.
	addModuleC(t, store, "example.com/c", "example.com/a")
	measured(t, api, store, true, map[string]string{"go:c": "c/c.go"})
	measured(t, api, store, true, map[string]string{"go:b": "b/main.go"})
	dir := store.HeadDir(repoName, sha1)
	st, _ := store.Status(repoName, sha1)
	api.mu.Lock()
	api.cfg.MaxResident = 0
	api.mu.Unlock()
	var order []string
	api.loader = func(ctx context.Context, d string, s Status) (*Head, error) {
		api.mu.Lock()
		order = slices.Clone(api.order)
		api.mu.Unlock()
		return api.load(ctx, d, s)
	}
	query(t, api, "references", `"path":"b/main.go","line":3,"column":4`)
	// When a loads, b comes after c.
	ib, ic := slices.Index(order, groupKey(dir, st, "go:b")), slices.Index(order, groupKey(dir, st, "go:c"))
	if ib < 0 || ic < 0 || ib < ic {
		t.Fatalf("order when a loads: b at %d, c at %d", ib, ic)
	}
}

func TestALoadAfterLoadedModulesKeepsTheAskingModuleTheMostRecentlyUsed(t *testing.T) {
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	modularHead(t, api, store)
	// b asks about a.F; a, loaded, is searched before c, which loads: b, the asking module, is
	// still the most recently used when c loads, though a was used after it.
	addModuleC(t, store, "example.com/c", "example.com/a")
	measured(t, api, store, true, map[string]string{"go:a": "a/f.go"})
	measured(t, api, store, true, map[string]string{"go:b": "b/main.go"})
	dir := store.HeadDir(repoName, sha1)
	st, _ := store.Status(repoName, sha1)
	var order []string
	api.loader = func(ctx context.Context, d string, s Status) (*Head, error) {
		api.mu.Lock()
		order = slices.Clone(api.order)
		api.mu.Unlock()
		return api.load(ctx, d, s)
	}
	query(t, api, "references", `"path":"b/main.go","line":3,"column":4`)
	ia, ib := slices.Index(order, groupKey(dir, st, "go:a")), slices.Index(order, groupKey(dir, st, "go:b"))
	if ia < 0 || ib < 0 || ib < ia {
		t.Fatalf("order when c loads: a at %d, b at %d", ia, ib)
	}
}

func TestAHeadSymbolNoGoModNamesDoesNotListModulesThatCannotReferToIt(t *testing.T) {
	x := "scip-go gomod example.com/z " + sha1 + " `example.com/z`/X()."
	api, store := testAPI(t, Allowed)
	api.cfg.MaxLoadBytes = 0
	groups := modularHead(t, api, store)
	// X is of example.com/z, a module of the head no go.mod names. a, first, is taken to
	// require anything; b's path is unknown and it defines X; c has a known path and does not
	// name z, so it can neither refer to X nor define it: not listed.
	addModuleC(t, store, "example.com/c", "example.com/a")
	setModule(t, store, "go:a", "example.com/a", "*")
	useIn(t, store, "go:b", "b", "main.go", true, x)
	setModule(t, store, "go:b", "")
	out := query(t, api, "definition", `"symbol":"`+x+`"`)
	if out["status"] != StatusOK || strings.Join(paths(out), ",") != "b/main.go:1" || out["incomplete"] != nil {
		t.Fatalf("%v", out)
	}
	if got := groups(); strings.Join(got, " ") != "go:a go:b" {
		t.Fatalf("loads %v", got)
	}
}
