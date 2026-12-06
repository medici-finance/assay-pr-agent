package main

// A decoder for the parts of a SCIP index (https://github.com/sourcegraph/scip, scip.proto at
// v0.10.0) the queries use: each document's path and language, and each occurrence's range,
// symbol, roles and enclosing range. It reads the protobuf wire format directly, so the service
// has no dependency outside the Go standard library. Fields it does not use are skipped.

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
)

// SymbolRole bits (scip.proto SymbolRole).
const (
	RoleDefinition = 0x1
	RoleImport     = 0x2
)

// Range is zero-based and end-exclusive: start line, start character, end line, end character.
type Range [4]int32

// Contains reports whether the zero-based position lies in r. A position at the end character
// counts, so a cursor just after an identifier still finds it.
func (r Range) Contains(line, char int32) bool {
	if line < r[0] || line > r[2] {
		return false
	}
	if line == r[0] && char < r[1] {
		return false
	}
	if line == r[2] && char > r[3] {
		return false
	}
	return true
}

// Within reports whether r lies inside outer.
func (r Range) Within(outer Range) bool {
	return outer.Contains(r[0], r[1]) && outer.Contains(r[2], r[3])
}

// Lines is how many lines r spans, for picking the innermost of nested ranges.
func (r Range) Lines() int32 { return r[2] - r[0] }

type Occurrence struct {
	Range        Range
	Symbol       string
	Roles        int32
	Enclosing    Range
	HasEnclosing bool
}

type Document struct {
	Path        string
	Language    string
	Occurrences []Occurrence
}

// MaxOccurrences bounds one head's occurrences. Memory follows occurrences more than bytes
// (about 100 bytes each decoded, against 15-30 on disk), so this, not only the file size,
// keeps a dense index (generated code, millions of locals) from exhausting the API: at 4M a
// head stays near the ~550 MB per head the API's memory limit is sized for (estimated, with
// the lookup tables; not measured on a head at the cap).
const MaxOccurrences = 4_000_000

// MaxExternal bounds the external symbols one index may declare.
const MaxExternal = 500_000

var errTooManyOccurrences = errors.New("too many occurrences")

type Index struct {
	// Occurrences is the total over all documents.
	Occurrences int
	// External lists the symbols the index declares as defined outside it (external_symbols).
	External []string
	// ProjectRoot is the metadata's project_root URI: document paths are relative to it.
	ProjectRoot string
	Tool        string
	Version     string
	Documents   []Document
}

var errMalformed = errors.New("malformed SCIP index")

// Decoding limits. An index is produced by a pinned indexer from repository content, so its
// shape follows the repository: a path or symbol longer than these is refused, not truncated.
const (
	maxStringBytes = 64 << 10
	maxRangeInts   = 8
)

type reader struct {
	b   []byte
	off int
}

func (r *reader) done() bool { return r.off >= len(r.b) }

func (r *reader) varint() (uint64, error) {
	v, n := binary.Uvarint(r.b[r.off:])
	if n <= 0 {
		return 0, errMalformed
	}
	r.off += n
	return v, nil
}

func (r *reader) bytes() ([]byte, error) {
	n, err := r.varint()
	if err != nil {
		return nil, err
	}
	if n > uint64(len(r.b)-r.off) {
		return nil, errMalformed
	}
	v := r.b[r.off : r.off+int(n)]
	r.off += int(n)
	return v, nil
}

// field reads one tag; for length-delimited fields it returns the payload.
func (r *reader) field() (num int, wire int, val uint64, payload []byte, err error) {
	tag, err := r.varint()
	if err != nil {
		return 0, 0, 0, nil, err
	}
	num, wire = int(tag>>3), int(tag&7)
	if num <= 0 {
		return 0, 0, 0, nil, errMalformed
	}
	switch wire {
	case 0:
		val, err = r.varint()
	case 1:
		if len(r.b)-r.off < 8 {
			return 0, 0, 0, nil, errMalformed
		}
		r.off += 8
	case 2:
		payload, err = r.bytes()
	case 5:
		if len(r.b)-r.off < 4 {
			return 0, 0, 0, nil, errMalformed
		}
		r.off += 4
	default:
		err = errMalformed
	}
	return
}

func str(b []byte) (string, error) {
	if len(b) > maxStringBytes {
		return "", fmt.Errorf("%w: string of %d bytes", errMalformed, len(b))
	}
	return string(b), nil
}

// ints appends one repeated int32 field, packed (wire 2) or not (wire 0).
func ints(dst []int32, wire int, val uint64, payload []byte) ([]int32, error) {
	if wire == 0 {
		dst = append(dst, int32(val))
	} else {
		p := reader{b: payload}
		for !p.done() {
			v, err := p.varint()
			if err != nil {
				return nil, err
			}
			dst = append(dst, int32(v))
		}
	}
	if len(dst) > maxRangeInts {
		return nil, errMalformed
	}
	return dst, nil
}

// legacyRange converts scip's repeated int32 form: [line, start, end] or [sl, sc, el, ec].
func legacyRange(v []int32) (Range, bool) {
	switch len(v) {
	case 3:
		return Range{v[0], v[1], v[0], v[2]}, true
	case 4:
		return Range{v[0], v[1], v[2], v[3]}, true
	}
	return Range{}, false
}

// typedRange decodes SingleLineRange (single) or MultiLineRange.
func typedRange(b []byte, single bool) (Range, error) {
	var v [4]int32
	r := reader{b: b}
	for !r.done() {
		num, wire, val, _, err := r.field()
		if err != nil {
			return Range{}, err
		}
		if wire == 0 && num >= 1 && num <= 4 {
			v[num-1] = int32(val)
		}
	}
	if single {
		return Range{v[0], v[1], v[0], v[2]}, nil
	}
	return Range(v), nil
}

// interner keeps one copy of each symbol string of an index: occurrences repeat a few symbols
// many times, and a copy per occurrence would multiply a head's memory.
type interner map[string]string

func (in interner) str(b []byte) (string, error) {
	if len(b) > maxStringBytes {
		return "", fmt.Errorf("%w: string of %d bytes", errMalformed, len(b))
	}
	if s, ok := in[string(b)]; ok { // no allocation for the lookup
		return s, nil
	}
	s := string(b)
	in[s] = s
	return s, nil
}

func decodeOccurrence(b []byte, in interner) (Occurrence, error) {
	var o Occurrence
	var legacy, legacyEnclosing []int32
	var typed, typedEnclosing bool
	r := reader{b: b}
	for !r.done() {
		num, wire, val, payload, err := r.field()
		if err != nil {
			return o, err
		}
		switch num {
		case 1:
			if legacy, err = ints(legacy, wire, val, payload); err != nil {
				return o, err
			}
		case 2:
			if o.Symbol, err = in.str(payload); err != nil {
				return o, err
			}
		case 3:
			o.Roles = int32(val)
		case 7:
			if legacyEnclosing, err = ints(legacyEnclosing, wire, val, payload); err != nil {
				return o, err
			}
		case 8, 9:
			if o.Range, err = typedRange(payload, num == 8); err != nil {
				return o, err
			}
			typed = true
		case 10, 11:
			if o.Enclosing, err = typedRange(payload, num == 10); err != nil {
				return o, err
			}
			typedEnclosing, o.HasEnclosing = true, true
		}
	}
	if !typed {
		rg, ok := legacyRange(legacy)
		if !ok {
			return o, fmt.Errorf("%w: occurrence range", errMalformed)
		}
		o.Range = rg
	}
	if !typedEnclosing && len(legacyEnclosing) > 0 {
		o.Enclosing, o.HasEnclosing = legacyRange(legacyEnclosing)
	}
	return o, nil
}

// decodeDocument stops with an error once the document holds more than budget occurrences,
// and with ctx's error, so one dense document cannot overshoot the head's budget.
func decodeDocument(ctx context.Context, b []byte, budget int, in interner) (Document, error) {
	var d Document
	r := reader{b: b}
	for !r.done() {
		num, _, _, payload, err := r.field()
		if err != nil {
			return d, err
		}
		switch num {
		case 1:
			if d.Path, err = str(payload); err != nil {
				return d, err
			}
		case 2:
			if len(d.Occurrences) >= budget {
				return d, fmt.Errorf("%w: over the budget", errTooManyOccurrences)
			}
			if len(d.Occurrences)%4096 == 4095 {
				if err := ctx.Err(); err != nil {
					return d, err
				}
			}
			o, err := decodeOccurrence(payload, in)
			if err != nil {
				return d, err
			}
			d.Occurrences = append(d.Occurrences, o)
		case 4:
			if d.Language, err = str(payload); err != nil {
				return d, err
			}
		}
	}
	return d, nil
}

func decodeToolInfo(b []byte, ix *Index) error {
	r := reader{b: b}
	for !r.done() {
		num, _, _, payload, err := r.field()
		if err != nil {
			return err
		}
		if num == 3 {
			if ix.ProjectRoot, err = str(payload); err != nil {
				return err
			}
		}
		if num == 2 {
			r := reader{b: payload}
			for !r.done() {
				n, _, _, p, err := r.field()
				if err != nil {
					return err
				}
				switch n {
				case 1:
					ix.Tool, err = str(p)
				case 2:
					ix.Version, err = str(p)
				}
				if err != nil {
					return err
				}
			}
		}
	}
	return nil
}

// DecodeIndex parses a whole index. It checks ctx between documents, so a deadline stops a
// large index part way rather than after it.
func DecodeIndex(ctx context.Context, b []byte) (*Index, error) {
	return DecodeIndexLimit(ctx, b, MaxOccurrences)
}

// DecodeIndexLimit stops with an error once the index holds more than limit occurrences.
func DecodeIndexLimit(ctx context.Context, b []byte, limit int) (*Index, error) {
	return decodeIndex(ctx, b, limit, interner{})
}

// decodeIndex decodes with the interner given: the indexes of one load share one, so a symbol
// that several of them use is held once, as residentBytes counts it.
func decodeIndex(ctx context.Context, b []byte, limit int, in interner) (*Index, error) {
	ix := &Index{}
	r := reader{b: b}
	for !r.done() {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		num, _, _, payload, err := r.field()
		if err != nil {
			return nil, err
		}
		switch num {
		case 1:
			if err := decodeToolInfo(payload, ix); err != nil {
				return nil, err
			}
		case 2:
			d, err := decodeDocument(ctx, payload, limit-ix.Occurrences, in)
			if err != nil {
				if errors.Is(err, errTooManyOccurrences) {
					return nil, fmt.Errorf("%w: over %d", errTooManyOccurrences, limit)
				}
				return nil, err
			}
			ix.Occurrences += len(d.Occurrences)
			ix.Documents = append(ix.Documents, d)
		case 3: // SymbolInformation of an external symbol: only its symbol string is kept
			// Their own bound, apart from the occurrence budget: a declaration list is not
			// occurrences, and a unit late in a full head must not fail for it.
			if len(ix.External) >= MaxExternal {
				return nil, fmt.Errorf("%w: over %d external symbols", errTooManyOccurrences, MaxExternal)
			}
			sr := reader{b: payload}
			for !sr.done() {
				n, _, _, p, err := sr.field()
				if err != nil {
					return nil, err
				}
				if n == 1 {
					sym, err := str(p)
					if err != nil {
						return nil, err
					}
					ix.External = append(ix.External, sym)
				}
			}
		}
	}
	return ix, nil
}
