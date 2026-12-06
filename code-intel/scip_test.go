package main

import (
	"context"
	"encoding/binary"
	"errors"
	"testing"
	"unsafe"
)

// A minimal protobuf writer for building SCIP fixtures.
type pb []byte

func (b pb) tag(num, wire int) pb { return binary.AppendUvarint(b, uint64(num<<3|wire)) }
func (b pb) varint(num int, v int64) pb {
	return binary.AppendUvarint(b.tag(num, 0), uint64(v))
}
func (b pb) bytes(num int, v []byte) pb {
	b = binary.AppendUvarint(b.tag(num, 2), uint64(len(v)))
	return append(b, v...)
}
func (b pb) str(num int, v string) pb { return b.bytes(num, []byte(v)) }
func (b pb) packed(num int, vs ...int32) pb {
	var p []byte
	for _, v := range vs {
		p = binary.AppendUvarint(p, uint64(v))
	}
	return b.bytes(num, p)
}

// fixtureOcc is one occurrence: legacy packed ranges, or typed ones when typed is set.
type fixtureOcc struct {
	rng       []int32
	symbol    string
	roles     int32
	enclosing []int32
	typed     bool
}

func encodeOcc(o fixtureOcc) pb {
	var b pb
	if o.typed {
		if len(o.rng) == 3 {
			b = b.bytes(8, pb(nil).varint(1, int64(o.rng[0])).varint(2, int64(o.rng[1])).varint(3, int64(o.rng[2])))
		} else {
			b = b.bytes(9, pb(nil).varint(1, int64(o.rng[0])).varint(2, int64(o.rng[1])).varint(3, int64(o.rng[2])).varint(4, int64(o.rng[3])))
		}
		if len(o.enclosing) == 4 {
			e := o.enclosing
			b = b.bytes(11, pb(nil).varint(1, int64(e[0])).varint(2, int64(e[1])).varint(3, int64(e[2])).varint(4, int64(e[3])))
		}
	} else {
		b = b.packed(1, o.rng...)
		if len(o.enclosing) > 0 {
			b = b.packed(7, o.enclosing...)
		}
	}
	b = b.str(2, o.symbol)
	if o.roles != 0 {
		b = b.varint(3, int64(o.roles))
	}
	return b
}

type fixtureDoc struct {
	path string
	occs []fixtureOcc
}

func encodeIndex(projectRoot string, docs ...fixtureDoc) []byte {
	tool := pb(nil).str(1, "stub-indexer").str(2, "1.0")
	meta := pb(nil).varint(1, 0).bytes(2, tool).str(3, projectRoot)
	b := pb(nil).bytes(1, meta)
	for _, d := range docs {
		db := pb(nil).str(1, d.path).str(4, "python")
		for _, o := range d.occs {
			db = db.bytes(2, encodeOcc(o))
		}
		b = b.bytes(2, db)
	}
	// An external symbol (field 3) the decoder must skip.
	b = b.bytes(3, pb(nil).str(1, "ext sym"))
	return b
}

const (
	symHelper = "scip-python python demo 1 `pkg.util`/helper()."
	symMain   = "scip-python python demo 1 `pkg.app`/main()."
)

// demoIndex: pkg/util.py defines helper (lines 0-1); pkg/app.py imports it and calls it twice
// inside main (lines 3-5), and uses a local variable.
func demoIndex(typed bool) []byte {
	return encodeIndex("file:///src",
		fixtureDoc{"pkg/util.py", []fixtureOcc{
			{rng: []int32{0, 4, 10}, symbol: symHelper, roles: RoleDefinition, enclosing: []int32{0, 0, 1, 16}, typed: typed},
		}},
		fixtureDoc{"pkg/app.py", []fixtureOcc{
			{rng: []int32{0, 21, 27}, symbol: symHelper, roles: RoleImport, typed: typed},
			{rng: []int32{3, 4, 8}, symbol: symMain, roles: RoleDefinition, enclosing: []int32{3, 0, 5, 24}, typed: typed},
			{rng: []int32{4, 4, 5}, symbol: "local 0", roles: RoleDefinition, typed: typed},
			{rng: []int32{4, 8, 14}, symbol: symHelper, typed: typed},
			{rng: []int32{5, 15, 21}, symbol: symHelper, typed: typed},
			{rng: []int32{5, 11, 12}, symbol: "local 0", typed: typed},
		}},
	)
}

func TestDecodeLegacyAndTypedRanges(t *testing.T) {
	for _, typed := range []bool{false, true} {
		ix, err := DecodeIndex(context.Background(), demoIndex(typed))
		if err != nil {
			t.Fatalf("typed=%v: %v", typed, err)
		}
		if ix.Tool != "stub-indexer" || ix.Version != "1.0" || ix.ProjectRoot != "file:///src" {
			t.Fatalf("metadata %+v", ix)
		}
		if len(ix.Documents) != 2 || ix.Documents[1].Path != "pkg/app.py" || ix.Documents[1].Language != "python" {
			t.Fatalf("documents %+v", ix.Documents)
		}
		main := ix.Documents[1].Occurrences[1]
		if main.Range != (Range{3, 4, 3, 8}) || !main.HasEnclosing || main.Enclosing != (Range{3, 0, 5, 24}) ||
			main.Roles != RoleDefinition || main.Symbol != symMain {
			t.Fatalf("typed=%v: occurrence %+v", typed, main)
		}
		if ix.Documents[1].Occurrences[0].HasEnclosing {
			t.Fatal("an occurrence without an enclosing range has none")
		}
	}
}

func TestDecodeRefusesMalformed(t *testing.T) {
	good := demoIndex(false)
	for name, b := range map[string][]byte{
		"truncated":       good[:len(good)-3],
		"bad wire type":   {0x0f},
		"length overflow": pb(nil).tag(2, 2).varint(0, 0)[:1],
		"field zero":      {0x00, 0x01},
		"huge length":     append(pb(nil).tag(2, 2), 0xff, 0xff, 0xff, 0xff, 0x0f),
		"range of two":    encodeIndex("file:///", fixtureDoc{"a.py", []fixtureOcc{{rng: []int32{1, 2}, symbol: "x"}}}),
	} {
		if _, err := DecodeIndex(context.Background(), b); !errors.Is(err, errMalformed) {
			t.Errorf("%s: got %v, want errMalformed", name, err)
		}
	}
}

func TestDecodeStopsAtDeadline(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := DecodeIndex(ctx, demoIndex(false)); !errors.Is(err, context.Canceled) {
		t.Fatalf("got %v", err)
	}
}

func TestRangeContains(t *testing.T) {
	r := Range{3, 4, 5, 2}
	for _, c := range []struct {
		line, char int32
		want       bool
	}{{3, 4, true}, {3, 3, false}, {4, 0, true}, {5, 2, true}, {5, 3, false}, {2, 9, false}, {6, 0, false}} {
		if got := r.Contains(c.line, c.char); got != c.want {
			t.Errorf("Contains(%d,%d)=%v", c.line, c.char, got)
		}
	}
}

func TestDecodeRefusesTooManyOccurrences(t *testing.T) {
	occs := make([]fixtureOcc, 0, 10)
	for i := 0; i < 10; i++ {
		occs = append(occs, fixtureOcc{rng: []int32{0, 0, 1}, symbol: "local 0"})
	}
	b := encodeIndex("file:///", fixtureDoc{"a.py", occs})
	ix, err := DecodeIndex(context.Background(), b)
	if err != nil || ix.Occurrences != 10 {
		t.Fatalf("%v %v", ix, err)
	}
}

func TestOccurrenceBudgetStopsInsideADocument(t *testing.T) {
	occs := make([]fixtureOcc, 10)
	for i := range occs {
		occs[i] = fixtureOcc{rng: []int32{0, 0, 1}, symbol: "local 0"}
	}
	b := encodeIndex("file:///", fixtureDoc{"a.py", occs})
	if _, err := DecodeIndexLimit(context.Background(), b, 5); !errors.Is(err, errTooManyOccurrences) {
		t.Fatalf("got %v", err)
	}
	if _, err := decodeDocument(context.Background(), pb(nil).str(1, "a.py").bytes(2, encodeOcc(occs[0])).bytes(2, encodeOcc(occs[1])), 1, interner{}); !errors.Is(err, errTooManyOccurrences) {
		t.Fatalf("document: %v", err)
	}
	if ix, err := DecodeIndexLimit(context.Background(), b, 10); err != nil || ix.Occurrences != 10 {
		t.Fatalf("%v %v", ix, err)
	}
}

func TestSymbolsAreShared(t *testing.T) {
	ix, err := DecodeIndex(context.Background(), demoIndex(true))
	if err != nil {
		t.Fatal(err)
	}
	a, b := ix.Documents[0].Occurrences[0].Symbol, ix.Documents[1].Occurrences[0].Symbol
	if a != b || unsafe.StringData(a) != unsafe.StringData(b) {
		t.Fatal("the same symbol was copied per occurrence")
	}
}
