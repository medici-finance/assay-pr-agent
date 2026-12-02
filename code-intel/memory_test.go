package main

import (
	"context"
	"fmt"
	"runtime"
	"testing"
)

// syntheticIndex has docs documents of occs occurrences each: definitions with enclosing
// ranges, references to symbols shared across documents, document-local symbols and a few
// external declarations, like a real index's mix.
func syntheticIndex(docs, occs int) []byte {
	var ds []fixtureDoc
	for d := 0; d < docs; d++ {
		var os []fixtureOcc
		for o := 0; o < occs; o++ {
			line := int32(o)
			switch o % 4 {
			case 0:
				os = append(os, fixtureOcc{rng: []int32{line, 5, 12}, symbol: fmt.Sprintf("scip-go gomod example.com/m v1 `example.com/m/p%d`/F%d().", d, o),
					roles: RoleDefinition, enclosing: []int32{line, 0, line + 3, 1}, typed: true})
			case 1, 2:
				os = append(os, fixtureOcc{rng: []int32{line, 8, 14}, symbol: fmt.Sprintf("scip-go gomod example.com/m v1 `example.com/m/p%d`/F%d().", (d+o)%docs, o%64), typed: true})
			default:
				os = append(os, fixtureOcc{rng: []int32{line, 2, 3}, symbol: fmt.Sprintf("local %d", o%16), typed: true})
			}
		}
		ds = append(ds, fixtureDoc{fmt.Sprintf("pkg/sub%d/file%d.go", d%17, d), os})
	}
	return encodeIndex("file:///src", ds...)
}

func TestResidentTracksTheLiveHeap(t *testing.T) {
	for _, shape := range []struct{ docs, occs int }{{2000, 200}, {200, 2000}, {20000, 8}} {
		t.Run(fmt.Sprintf("%dx%d", shape.docs, shape.occs), func(t *testing.T) {
			raw := syntheticIndex(shape.docs, shape.occs)
			// The encoded index is live now and garbage after the decode: it is not the head's.
			rawBytes := int64(cap(raw))
			before := liveHeapBytes() - rawBytes
			ix, err := DecodeIndex(context.Background(), raw)
			if err != nil {
				t.Fatal(err)
			}
			raw = nil
			h, err := NewHead(context.Background(), []*Index{ix}, 0)
			if err != nil {
				t.Fatal(err)
			}
			ix = nil
			measured := liveHeapBytes() - before
			runtime.KeepAlive(h)
			est := h.Resident()
			t.Logf("estimated %d, measured %d (%.2f)", est, measured, float64(est)/float64(measured))
			// The cache budgets by the estimate: it must not undercount by much, and an
			// overcount only wastes some of the budget.
			if est < measured*85/100 || est > measured*130/100 {
				t.Fatalf("estimated %d bytes resident; measured %d", est, measured)
			}
		})
	}
}
