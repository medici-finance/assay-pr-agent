package main

import (
	"context"
	"testing"
)

func demoHead(t *testing.T) *Head {
	t.Helper()
	ix, err := DecodeIndex(context.Background(), demoIndex(true))
	if err != nil {
		t.Fatal(err)
	}
	h, err := NewHead(context.Background(), []*Index{ix}, 0)
	if err != nil {
		t.Fatal(err)
	}
	return h
}

func TestDefinitionFromImportAndCall(t *testing.T) {
	h := demoHead(t)
	for _, p := range []Position{
		{Path: "pkg/app.py", Line: 1, Column: 23}, // the imported name
		{Path: "pkg/app.py", Line: 5, Column: 9},  // the call, first character
		{Path: "pkg/app.py", Line: 5, Column: 15}, // just after the name
		{Symbol: symHelper},
	} {
		res, err := h.Definition(context.Background(), p, 10)
		if err != nil {
			t.Fatal(err)
		}
		if res.Status != StatusOK || res.Symbol != symHelper || res.External || len(res.Results) != 1 ||
			res.Results[0] != (Location{Path: "pkg/util.py", Line: 1, Column: 5, EndLine: 1, EndColumn: 11}) {
			t.Fatalf("%+v: %+v", p, res)
		}
	}
}

func TestDefinitionNotFoundAndExternal(t *testing.T) {
	h := demoHead(t)
	for _, p := range []Position{{Path: "pkg/app.py", Line: 3, Column: 1}, {Path: "nope.py", Line: 1, Column: 1},
		{Symbol: "local 0"}} {
		res, _ := h.Definition(context.Background(), p, 10)
		if res.Status != StatusNotFound {
			t.Errorf("%+v: %+v", p, res)
		}
	}
	// A symbol the index declares external (encodeIndex adds "ext sym").
	res, _ := h.Definition(context.Background(), Position{Symbol: "ext sym"}, 10)
	if res.Status != StatusOK || !res.External || len(res.Results) != 0 {
		t.Fatalf("external: %+v", res)
	}
	// A symbol this head has no trace of (a typo, another commit's) is not found, not external.
	for _, sym := range []string{"scip-python python os 3 `os`/getenv().", symHelper + "x"} {
		if res, _ := h.Definition(context.Background(), Position{Symbol: sym}, 10); res.Status != StatusNotFound {
			t.Fatalf("%s: %+v", sym, res)
		}
		if res, _ := h.References(context.Background(), Position{Symbol: sym}, 10); res.Status != StatusNotFound {
			t.Fatalf("references %s: %+v", sym, res)
		}
	}
	// Used here, defined nowhere in the index and not declared external: ok, but not external.
	ix, _ := DecodeIndex(context.Background(), encodeIndex("file:///src",
		fixtureDoc{"u.py", []fixtureOcc{{rng: []int32{0, 0, 3}, symbol: "npm lib 1 `lib`/f()."}}}))
	h2, _ := NewHead(context.Background(), []*Index{ix}, 0)
	if res, _ := h2.Definition(context.Background(), Position{Path: "u.py", Line: 1, Column: 1}, 10); res.Status != StatusOK || res.External {
		t.Fatalf("undeclared: %+v", res)
	}
}

func TestReferencesCarryTheirCaller(t *testing.T) {
	h := demoHead(t)
	res, err := h.References(context.Background(), Position{Path: "pkg/util.py", Line: 1, Column: 6}, 10)
	if err != nil {
		t.Fatal(err)
	}
	if res.Status != StatusOK || len(res.Results) != 3 {
		t.Fatalf("%+v", res)
	}
	if res.Results[0].Line != 1 || res.Results[0].Enclosing != nil {
		t.Errorf("the import is at module level: %+v", res.Results[0])
	}
	for _, r := range res.Results[1:] {
		if r.Enclosing == nil || r.Enclosing.Symbol != symMain || r.Enclosing.Range.Line != 4 {
			t.Errorf("call not attributed to main: %+v", r)
		}
	}
	res, _ = h.References(context.Background(), Position{Symbol: symHelper}, 2)
	if len(res.Results) != 2 || !res.Truncated {
		t.Fatalf("limit: %+v", res)
	}
}

func TestLocalSymbolsStayInTheirDocument(t *testing.T) {
	a := encodeIndex("file:///src",
		fixtureDoc{"a.py", []fixtureOcc{{rng: []int32{0, 0, 1}, symbol: "local 0", roles: RoleDefinition}}},
		fixtureDoc{"b.py", []fixtureOcc{{rng: []int32{0, 0, 1}, symbol: "local 0", roles: RoleDefinition},
			{rng: []int32{1, 0, 1}, symbol: "local 0"}}})
	ix, err := DecodeIndex(context.Background(), a)
	if err != nil {
		t.Fatal(err)
	}
	h, _ := NewHead(context.Background(), []*Index{ix}, 0)
	res, _ := h.Definition(context.Background(), Position{Path: "b.py", Line: 2, Column: 1}, 10)
	if len(res.Results) != 1 || res.Results[0].Path != "b.py" {
		t.Fatalf("%+v", res)
	}
}

func TestEnclosing(t *testing.T) {
	h := demoHead(t)
	res, _ := h.Enclosing(context.Background(), Position{Path: "pkg/app.py", Line: 6})
	if res.Status != StatusOK || res.Symbol != symMain || res.Enclosing.Range.EndLine != 6 {
		t.Fatalf("%+v", res)
	}
	res, _ = h.Enclosing(context.Background(), Position{Path: "pkg/app.py", Line: 1})
	if res.Status != StatusNotFound {
		t.Fatalf("module level: %+v", res)
	}
	// An index with no enclosing ranges cannot say a line is at module level.
	bare := encodeIndex("file:///src", fixtureDoc{"c.py", []fixtureOcc{{rng: []int32{0, 4, 8}, symbol: "s", roles: RoleDefinition}}})
	ix, _ := DecodeIndex(context.Background(), bare)
	h2, _ := NewHead(context.Background(), []*Index{ix}, 0)
	if res, _ := h2.Enclosing(context.Background(), Position{Path: "c.py", Line: 1}); res.Status != StatusNoEnclosingRanges {
		t.Fatalf("%+v", res)
	}
}

func TestInnermostEnclosingWins(t *testing.T) {
	ix, _ := DecodeIndex(context.Background(), encodeIndex("file:///src", fixtureDoc{"k.py", []fixtureOcc{
		{rng: []int32{0, 6, 7}, symbol: "K#", roles: RoleDefinition, enclosing: []int32{0, 0, 9, 0}},
		{rng: []int32{2, 8, 9}, symbol: "K#m().", roles: RoleDefinition, enclosing: []int32{2, 4, 5, 0}},
	}}))
	h, _ := NewHead(context.Background(), []*Index{ix}, 0)
	if res, _ := h.Enclosing(context.Background(), Position{Path: "k.py", Line: 4}); res.Symbol != "K#m()." {
		t.Fatalf("%+v", res)
	}
	// Line only: the method's own first line belongs to the method even though it starts at column 4.
	if res, _ := h.Enclosing(context.Background(), Position{Path: "k.py", Line: 3}); res.Symbol != "K#m()." {
		t.Fatalf("%+v", res)
	}
	if res, _ := h.Enclosing(context.Background(), Position{Path: "k.py", Line: 8}); res.Symbol != "K#" {
		t.Fatalf("%+v", res)
	}
}

func TestQueriesStopAtDeadline(t *testing.T) {
	h := demoHead(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := h.References(ctx, Position{Symbol: symHelper}, 10); err == nil {
		t.Fatal("references ignored a cancelled context")
	}
	if _, err := h.Enclosing(ctx, Position{Path: "pkg/app.py", Line: 5}); err == nil {
		t.Fatal("enclosing ignored a cancelled context")
	}
}

// expiring reports the deadline after a number of checks, to stop a query part way.
type expiring struct {
	context.Context
	left int
}

func (e *expiring) Err() error {
	if e.left--; e.left < 0 {
		return context.DeadlineExceeded
	}
	return nil
}

func TestReferencesPastTheDeadlineAreATimeout(t *testing.T) {
	h := demoHead(t)
	for checks := 0; checks < 6; checks++ {
		ctx := &expiring{Context: context.Background(), left: checks}
		res, err := h.References(ctx, Position{Symbol: symHelper}, 10)
		if err == nil && checks < 4 {
			t.Fatalf("after %d checks: ok %+v instead of a timeout", checks, res)
		}
	}
}

func TestLineOnlyEnclosingExcludesARangeEndingAtColumnZero(t *testing.T) {
	ix, _ := DecodeIndex(context.Background(), encodeIndex("file:///src", fixtureDoc{"k.py", []fixtureOcc{
		{rng: []int32{0, 4, 5}, symbol: "f().", roles: RoleDefinition, enclosing: []int32{0, 0, 3, 0}},
	}}))
	h, _ := NewHead(context.Background(), []*Index{ix}, 0)
	if res, _ := h.Enclosing(context.Background(), Position{Path: "k.py", Line: 3}); res.Symbol != "f()." {
		t.Fatalf("line 3: %+v", res)
	}
	if res, _ := h.Enclosing(context.Background(), Position{Path: "k.py", Line: 4}); res.Status != StatusNotFound {
		t.Fatalf("line 4 is past the range: %+v", res)
	}
}

func TestReferenceAtARangesEndIsOutsideIt(t *testing.T) {
	ix, _ := DecodeIndex(context.Background(), encodeIndex("file:///src", fixtureDoc{"k.py", []fixtureOcc{
		{rng: []int32{0, 4, 5}, symbol: "f().", roles: RoleDefinition, enclosing: []int32{0, 0, 2, 0}},
		{rng: []int32{1, 4, 5}, symbol: "g()."},
		{rng: []int32{2, 0, 1}, symbol: "g()."}, // module level, right after f
	}}))
	h, _ := NewHead(context.Background(), []*Index{ix}, 0)
	res, err := h.References(context.Background(), Position{Symbol: "g()."}, 10)
	if err != nil || len(res.Results) != 2 || res.Results[0].Enclosing == nil || res.Results[1].Enclosing != nil {
		t.Fatalf("%+v %v", res, err)
	}
}
