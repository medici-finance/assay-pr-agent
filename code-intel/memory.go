package main

// Resident memory of a loaded head. The API's cache budgets by it, so a head of many small
// documents and one of a few dense ones cost what they really hold, not what their files weigh
// on disk.

import (
	"runtime"
	"strings"
	"unsafe"
)

const (
	sizeDocument   = int64(unsafe.Sizeof(Document{}))
	sizeOccurrence = int64(unsafe.Sizeof(Occurrence{}))
	sizeOccRef     = int64(unsafe.Sizeof(occRef{}))
	sizeString     = int64(unsafe.Sizeof(""))
	sizeSlice      = int64(unsafe.Sizeof([]int{}))
)

// alloc rounds a heap allocation up roughly as the Go allocator's size classes do.
func alloc(n int64) int64 {
	switch {
	case n <= 0:
		return 0
	case n <= 8:
		return 8
	case n <= 128:
		return (n + 15) &^ 15
	case n <= 1024:
		return (n + 63) &^ 63
	case n <= 8192:
		return (n + 511) &^ 511
	default:
		return (n + 8191) &^ 8191
	}
}

// mapBytes estimates a Go map of n entries whose slots take slot bytes: groups of eight slots
// and a control word, at the average fill of a table that doubles when it reaches 7/8.
func mapBytes(n int, slot int64) int64 {
	if n == 0 {
		return 0
	}
	return int64(n) * (slot + 1) * 3 / 2
}

// residentBytes estimates the heap a head keeps once loaded: its documents and occurrences,
// their strings (symbols once per head, as one load interns them across its indexes), and the
// lookup tables. It is
// computed once, when the head is built, and checked against the measured live heap by
// TestResidentTracksTheLiveHeap.
func (h *Head) residentBytes() int64 {
	n := alloc(int64(cap(h.docs)) * sizeDocument)
	for d := range h.docs {
		doc := &h.docs[d]
		n += alloc(int64(len(doc.Path))) + alloc(int64(len(doc.Language)))
		n += alloc(int64(cap(doc.Occurrences)) * sizeOccurrence)
	}
	slot := 2*sizeString + sizeSlice
	for _, m := range []map[string][]occRef{h.defs, h.refs} {
		n += mapBytes(len(m), slot)
		for _, refs := range m {
			n += alloc(int64(cap(refs)) * sizeOccRef)
		}
	}
	// Key strings. A document-local key is built for each map, so each holds its own; any
	// other key is the symbol, interned once per load, so a symbol in both maps counts once.
	for key := range h.defs {
		n += alloc(int64(len(key)))
	}
	for key := range h.refs {
		if _, defined := h.defs[key]; !defined || strings.IndexByte(key, 0) >= 0 {
			n += alloc(int64(len(key)))
		}
	}
	n += mapBytes(len(h.byPath), slot)
	for _, ds := range h.byPath {
		n += alloc(int64(cap(ds)) * 8)
	}
	n += alloc(int64(cap(h.spans)) * sizeSlice)
	for _, s := range h.spans {
		n += alloc(int64(cap(s)) * 8)
	}
	n += mapBytes(len(h.external), sizeString+1)
	for sym := range h.external {
		n += alloc(int64(len(sym)))
	}
	return n
}

// liveHeapBytes is the heap in use after a full collection. It stops the world twice: for the
// local query command and the tests only, never on the service's query path.
func liveHeapBytes() int64 {
	runtime.GC()
	runtime.GC()
	var m runtime.MemStats
	runtime.ReadMemStats(&m)
	return int64(m.HeapAlloc)
}

// Resident is the estimated heap the head holds, in bytes.
func (h *Head) Resident() int64 { return h.resident }
