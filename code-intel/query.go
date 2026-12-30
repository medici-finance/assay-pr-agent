package main

// Queries over the indexes of one commit: definition, references and enclosing. Every answer
// comes from the index alone. When the index has no answer the result says so (not_found,
// no_enclosing_ranges); it never falls back to a name search.

import (
	"context"
	"sort"
	"strconv"
	"strings"
)

// Location is one-based: line and column of the first character, end line and end column of
// the character after the last one. Columns are in the index's own position encoding (UTF-8
// bytes for scip-go and rust-analyzer, UTF-16 code units for scip-typescript, scip-python and
// scip-java);
// for ASCII lines they agree.
type Location struct {
	Path      string `json:"path"`
	Line      int32  `json:"line"`
	Column    int32  `json:"column"`
	EndLine   int32  `json:"end_line"`
	EndColumn int32  `json:"end_column"`
	// Enclosing is the definition whose body holds this location, when the index records one.
	Enclosing *Definition `json:"enclosing,omitempty"`
}

type Definition struct {
	Symbol string    `json:"symbol"`
	Range  *Location `json:"range,omitempty"`
}

func location(path string, r Range) Location {
	return Location{Path: path, Line: r[0] + 1, Column: r[1] + 1, EndLine: r[2] + 1, EndColumn: r[3] + 1}
}

type occRef struct {
	doc int
	occ int
}

// Head holds the decoded indexes of one (repo, sha, toolset) with lookup tables. It is
// immutable once built and shared by concurrent queries.
type Head struct {
	docs   []Document
	byPath map[string][]int
	defs   map[string][]occRef
	refs   map[string][]occRef
	// external holds the symbols an index declares as defined outside it.
	external map[string]bool
	// spans lists, per document, the definitions that carry an enclosing range.
	spans [][]int
	bytes int64
	// resident is the estimated heap the head holds (residentBytes).
	resident int64
}

// symbolKey scopes a document-local symbol ("local 12") to its document.
func symbolKey(doc int, symbol string) string {
	if strings.HasPrefix(symbol, "local ") {
		return strconv.Itoa(doc) + "\x00" + symbol
	}
	return symbol
}

// NewHead indexes the documents of every index given. A path indexed by two indexers (a .js
// file seen by scip-typescript and, say, a future indexer) keeps both documents.
func NewHead(ctx context.Context, indexes []*Index, size int64) (*Head, error) {
	h := &Head{byPath: map[string][]int{}, defs: map[string][]occRef{}, refs: map[string][]occRef{}, bytes: size}
	h.external = map[string]bool{}
	for _, ix := range indexes {
		h.docs = append(h.docs, ix.Documents...)
		for _, sym := range ix.External {
			h.external[sym] = true
		}
	}
	h.spans = make([][]int, len(h.docs))
	for d := range h.docs {
		if d%256 == 0 {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
		}
		doc := &h.docs[d]
		h.byPath[doc.Path] = append(h.byPath[doc.Path], d)
		for o := range doc.Occurrences {
			occ := &doc.Occurrences[o]
			if occ.Symbol == "" {
				continue
			}
			key := symbolKey(d, occ.Symbol)
			if occ.Roles&RoleDefinition != 0 {
				h.defs[key] = append(h.defs[key], occRef{d, o})
				if occ.HasEnclosing {
					h.spans[d] = append(h.spans[d], o)
				}
			} else {
				h.refs[key] = append(h.refs[key], occRef{d, o})
			}
		}
	}
	// Sorted once here, so a truncated answer is the first `limit` locations in path order.
	for _, m := range []map[string][]occRef{h.defs, h.refs} {
		for _, refs := range m {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			sort.Slice(refs, func(i, j int) bool { return h.before(refs[i], refs[j]) })
		}
	}
	h.resident = h.residentBytes()
	return h, nil
}

func (h *Head) before(a, b occRef) bool {
	pa, pb := h.docs[a.doc].Path, h.docs[b.doc].Path
	if pa != pb {
		return pa < pb
	}
	ra, rb := h.docs[a.doc].Occurrences[a.occ].Range, h.docs[b.doc].Occurrences[b.occ].Range
	if ra[0] != rb[0] {
		return ra[0] < rb[0]
	}
	return ra[1] < rb[1]
}

// HasPath reports whether any index of the head has a document for path.
func (h *Head) HasPath(p string) bool { return len(h.byPath[p]) > 0 }

// Status values a query answers with besides ok.
const (
	StatusOK                = "ok"
	StatusNotIndexed        = "not_indexed"
	StatusTimeout           = "timeout"
	StatusNotFound          = "not_found"
	StatusNoEnclosingRanges = "no_enclosing_ranges"
)

type Result struct {
	Status    string     `json:"status"`
	Symbol    string     `json:"symbol,omitempty"`
	External  bool       `json:"external,omitempty"`
	Results   []Location `json:"results,omitempty"`
	Truncated bool       `json:"truncated,omitempty"`
	// Incomplete lists the units (language, or language:module) that failed to index: an
	// answer drawn from the others may lack locations there.
	Incomplete []string `json:"incomplete,omitempty"`
	// Enclosing is set by the enclosing query.
	Enclosing *Definition `json:"enclosing,omitempty"`
}

// Position names what a query is about: a path and a one-based line and column, or a symbol.
type Position struct {
	Path   string `json:"path"`
	Line   int32  `json:"line"`
	Column int32  `json:"column"`
	Symbol string `json:"symbol"`
}

// at finds the innermost occurrence at a one-based position. Several symbols can share a range
// (an import that both references and defines a name): a definition wins, then the first.
func (h *Head) at(p Position) (int, int, bool) {
	line, char := p.Line-1, p.Column-1
	bestDoc, bestOcc, found := 0, 0, false
	var best Range
	for _, d := range h.byPath[p.Path] {
		for o, occ := range h.docs[d].Occurrences {
			if occ.Symbol == "" || !occ.Range.Contains(line, char) {
				continue
			}
			better := !found || occ.Range.Within(best) && occ.Range != best ||
				occ.Range == best && occ.Roles&RoleDefinition != 0 && h.docs[bestDoc].Occurrences[bestOcc].Roles&RoleDefinition == 0
			if better {
				bestDoc, bestOcc, best, found = d, o, occ.Range, true
			}
		}
	}
	return bestDoc, bestOcc, found
}

// resolve returns the symbol key a position or symbol names, and the symbol to report.
func (h *Head) resolve(p Position) (string, string, bool) {
	if p.Symbol != "" {
		if strings.HasPrefix(p.Symbol, "local ") {
			return "", "", false // only meaningful with its document; ask by position
		}
		return p.Symbol, p.Symbol, true
	}
	d, o, ok := h.at(p)
	if !ok {
		return "", "", false
	}
	sym := h.docs[d].Occurrences[o].Symbol
	return symbolKey(d, sym), sym, true
}

// enclosingIn is the innermost definition in document d whose enclosing range holds the
// zero-based position. A negative char compares lines only. It stops with ctx's error.
func (h *Head) enclosingIn(ctx context.Context, d int, line, char int32) (*Definition, bool, error) {
	var best *Occurrence
	for i, o := range h.spans[d] {
		if i%256 == 0 {
			if err := ctx.Err(); err != nil {
				return nil, false, err
			}
		}
		occ := &h.docs[d].Occurrences[o]
		e := occ.Enclosing
		// End-exclusive: a reference at the very end position (column 0 of the line after a
		// Python function, say) is not inside it.
		inside := e.Contains(line, char) && !(line == e[2] && char >= e[3])
		if char < 0 {
			// Line only. A range that ends at column 0 of a line holds nothing on that line.
			inside = line >= e[0] && (line < e[2] || line == e[2] && e[3] > 0)
		}
		if !inside {
			continue
		}
		if best == nil || occ.Enclosing.Within(best.Enclosing) {
			best = occ
		}
	}
	if best == nil {
		return nil, false, nil
	}
	loc := location(h.docs[d].Path, best.Enclosing)
	return &Definition{Symbol: best.Symbol, Range: &loc}, true, nil
}

func (h *Head) collect(ctx context.Context, refs []occRef, limit int, enclose bool) ([]Location, bool, error) {
	out := make([]Location, 0, min(len(refs), limit))
	for _, r := range refs {
		// Every result: past the deadline the answer is timeout, never a partial ok.
		if err := ctx.Err(); err != nil {
			return nil, false, err
		}
		if len(out) >= limit {
			return out, true, nil
		}
		occ := h.docs[r.doc].Occurrences[r.occ]
		loc := location(h.docs[r.doc].Path, occ.Range)
		if enclose {
			def, ok, err := h.enclosingIn(ctx, r.doc, occ.Range[0], occ.Range[1])
			if err != nil {
				return nil, false, err
			}
			if ok {
				loc.Enclosing = def
			}
		}
		out = append(out, loc)
	}
	if err := ctx.Err(); err != nil {
		return nil, false, err
	}
	return out, false, nil
}

func (h *Head) Definition(ctx context.Context, p Position, limit int) (Result, error) {
	key, sym, ok := h.resolve(p)
	if !ok || !h.known(key) {
		return Result{Status: StatusNotFound}, nil
	}
	defs := h.defs[key]
	locs, truncated, err := h.collect(ctx, defs, limit, false)
	if err != nil {
		return Result{}, err
	}
	// external only when the index itself declares the symbol external (a dependency or the
	// standard library). A symbol used here but neither defined nor declared answers ok with
	// no results: where it is defined is unknown.
	return Result{Status: StatusOK, Symbol: sym, External: len(defs) == 0 && h.external[key], Results: locs,
		Truncated: truncated}, nil
}

// Locations lists a symbol key's definitions (defs) or its other occurrences, each of those with
// its enclosing definition, in path order, at most limit; truncated when there are more.
func (h *Head) Locations(ctx context.Context, key string, defs bool, limit int) ([]Location, bool, error) {
	if defs {
		return h.collect(ctx, h.defs[key], limit, false)
	}
	return h.collect(ctx, h.refs[key], limit, true)
}

// known reports whether the head has any trace of a symbol: a definition, an occurrence, or an
// external declaration. A symbol from another commit, or a typo, is not_found.
func (h *Head) known(key string) bool {
	return len(h.defs[key]) > 0 || len(h.refs[key]) > 0 || h.external[key]
}

// References lists the symbol's other occurrences (imports included), each with the definition
// that encloses it where the index records enclosing ranges: the callers of a function.
func (h *Head) References(ctx context.Context, p Position, limit int) (Result, error) {
	key, sym, ok := h.resolve(p)
	if !ok || !h.known(key) {
		return Result{Status: StatusNotFound}, nil
	}
	locs, truncated, err := h.collect(ctx, h.refs[key], limit, true)
	if err != nil {
		return Result{}, err
	}
	return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, nil
}

// Enclosing is the innermost function, method or class around a line (and column, if given).
func (h *Head) Enclosing(ctx context.Context, p Position) (Result, error) {
	docs := h.byPath[p.Path]
	if len(docs) == 0 {
		return Result{Status: StatusNotFound}, nil
	}
	char := p.Column - 1 // -1 without a column: the whole line counts
	anySpans := false
	for _, d := range docs {
		if err := ctx.Err(); err != nil {
			return Result{}, err
		}
		anySpans = anySpans || len(h.spans[d]) > 0
		def, ok, err := h.enclosingIn(ctx, d, p.Line-1, char)
		if err != nil {
			return Result{}, err
		}
		if ok {
			return Result{Status: StatusOK, Symbol: def.Symbol, Enclosing: def}, nil
		}
	}
	if !anySpans {
		// This indexer records no enclosing ranges for the file: unknown, not "top level".
		return Result{Status: StatusNoEnclosingRanges}, nil
	}
	return Result{Status: StatusNotFound}, nil
}
