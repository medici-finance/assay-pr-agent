package main

// Go modules loaded on demand. A head whose indexes together exceed what the API loads at once
// (MaxIndexBytes, MaxOccurrences) is loaded module by module: each Go module on its own, and the
// head's other units together. A query loads the module that holds its file; a cross-module
// definition loads the defining module; references search the defining module and every module
// whose go.mod requires it. A module whose metadata cannot rule a symbol out (searchSet says
// which) is searched too, within the query's share of the cache, or listed in the answer's
// incomplete: never left out silently. scip-go names in-repository modules with the commit as
// their version, so a symbol reads the same in every module of the head.

import (
	"context"
	"errors"
	"io"
	"os"
	"path"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
)

// MaxHeadBytes bounds all of a head's indexes together on the index volume. Units loaded
// together are bounded by MaxIndexBytes. Old heads are never deleted from the volume (README,
// Known gaps), so this is kept to a few load budgets.
const MaxHeadBytes = 512 << 20

// Bounds on what one go.mod adds to the head's status, which the API reads on every query:
// the file read, the length of a module path, and the module paths recorded. Past the last
// two the module is taken to require anything, so no module that may refer to a symbol is left
// out of a search. A module whose go.mod declares a Go version before 1.17 (a 1.17 pre-release
// included), one that does not parse, or none (which Go reads as 1.16), is taken to require
// what it lists and any dependency: before 1.17 a go.mod need not list a module whose packages
// it imports when another requirement brings it in.
const (
	maxGoModBytes = 256 << 10
	maxModulePath = 512
	maxRequires   = 64
)

// goModFile reads a go.mod's module path and required (or replaced) module paths, and whether
// it may require others too (requiresAny: its go directive is missing, does not parse, or is
// before 1.17). It
// reads only the module, go, require and replace directives, line by line. requires is ["*"],
// and requiresAny false, when the list cannot be recorded whole, and when the file cannot be
// read (module is then empty too); a go.mod that was read and lists nothing records none.
func goModFile(file string) (module string, requires []string, requiresAny bool) {
	unread := []string{"*"}
	fh, err := os.Open(file)
	if err != nil {
		return "", unread, false
	}
	defer fh.Close()
	// Checked on the open file, so what is read is what was checked.
	if info, err := fh.Stat(); err != nil || !info.Mode().IsRegular() || info.Size() > maxGoModBytes {
		return "", unread, false
	}
	b, err := io.ReadAll(io.LimitReader(fh, maxGoModBytes+1))
	if err != nil || len(b) > maxGoModBytes {
		return "", unread, false
	}
	old := true // until a go directive of 1.17 or later is read
	block := ""
	for _, line := range strings.Split(string(b), "\n") {
		if i := strings.Index(line, "//"); i >= 0 {
			line = line[:i]
		}
		// "(" is a token of its own, with or without a space before it ("require(").
		f := strings.Fields(strings.Replace(line, "(", " ( ", 1))
		switch {
		case len(f) == 0:
		case block != "":
			if f[0] == ")" {
				block = ""
			} else if block == "require" || block == "replace" {
				requires = append(requires, unquote(f[0]))
			}
		case len(f) >= 2 && f[1] == "(":
			if !slices.Contains(f[2:], ")") { // "require ()" opens and closes on one line
				block = f[0]
			}
		case f[0] == "module" && len(f) >= 2:
			module = unquote(f[1])
		case f[0] == "go" && len(f) >= 2:
			old = !listsEveryImport(f[1])
		case (f[0] == "require" || f[0] == "replace") && len(f) >= 2:
			// A replaced module counts as required: before Go 1.17 a go.mod need not require a
			// module it reaches only through another, but it must replace an in-repository one.
			requires = append(requires, unquote(f[1]))
		}
	}
	seen := map[string]bool{}
	requires = slices.DeleteFunc(requires, func(r string) bool {
		dup := seen[r]
		seen[r] = true
		return dup
	})
	anything := false
	for _, r := range requires {
		anything = anything || r == "" || len(r) > maxModulePath
	}
	if len(module) > maxModulePath {
		module = ""
	}
	if anything || len(requires) > maxRequires {
		return module, []string{"*"}, false
	}
	// What an old go.mod lists, it requires: those it names stay named, and requiresAny adds the
	// rest beside them, so the list is never cut to make room for it.
	return module, requires, old
}

// goVersion is the grammar of a go directive's version: 1.N, 1.N.P, or a pre-release 1.NrcM,
// 1.NbetaM or 1.NalphaM.
var goVersion = regexp.MustCompile(`^1\.([0-9]+)(?:\.[0-9]+|((?:rc|beta|alpha)[0-9]+))?$`)

// listsEveryImport reports whether a go.mod's go version ("1.17", "1.21.0", "1.22rc1") is 1.17
// or later, from which go.mod lists every module that provides a package the module imports.
// A version that does not parse is taken as earlier, as is a pre-release of 1.17, which Go
// orders before 1.17.
func listsEveryImport(version string) bool {
	m := goVersion.FindStringSubmatch(version)
	if m == nil {
		return false
	}
	v, err := strconv.Atoi(m[1])
	return err == nil && (v > 17 || v == 17 && m[2] == "")
}

// unquote decodes a go.mod token as Go's own parser does: a quoted string is unquoted, and one
// that does not decode gives "", which the caller treats as unknown.
func unquote(s string) string {
	if !strings.HasPrefix(s, `"`) && !strings.HasPrefix(s, "`") {
		return s
	}
	u, err := strconv.Unquote(s)
	if err != nil {
		return ""
	}
	return u
}

// forgetSharedModulePaths clears the path of Go modules that declare the same one: which of
// them defines a symbol of that path cannot be told, so each is treated as a module whose
// path is unknown (it may define anything, and is always searched).
func forgetSharedModulePaths(runs []IndexerRun) {
	count := map[string]int{}
	for _, run := range runs {
		if isGo(run) && run.Module != "" {
			count[run.Module]++
		}
	}
	for i := range runs {
		if isGo(runs[i]) && count[runs[i].Module] > 1 {
			runs[i].Module = ""
		}
	}
}

// byModule reports whether a head is too large to load whole. A status from before units
// recorded their occurrences was written under one budget for the whole head, so it loads whole.
func (a *API) byModule(st Status) bool {
	var bytes int64
	occurrences := 0
	for _, run := range st.Indexers {
		if run.State == "ok" {
			bytes += run.Bytes
			occurrences += run.Occurrences
		}
	}
	return bytes > a.cfg.MaxLoadBytes || occurrences > MaxOccurrences
}

func isGo(run IndexerRun) bool { return run.Language == "go" || strings.HasPrefix(run.Language, "go:") }

// baseGroup holds the units of a head loaded module by module that are not Go modules.
const baseGroup = "other"

// groupStatus is st with only the runs of one load group: every run for "", the units that
// are not Go modules for baseGroup, or the one Go module labelled id.
func groupStatus(st Status, id string) Status {
	if id == "" {
		return st
	}
	runs := []IndexerRun{}
	for _, run := range st.Indexers {
		if id == baseGroup && !isGo(run) || run.Language == id {
			runs = append(runs, run)
		}
	}
	st.Indexers = runs
	return st
}

func groupName(id string) string {
	if id == "" {
		return "(whole head)"
	}
	return id
}

func short(sha string) string { return sha[:min(12, len(sha))] }

// stdlibModule is the module scip-go names the standard library with. Every module may refer
// to it and none defines it, so a query on its symbols is answered from the asking module
// rather than loading them all: references, and any query by symbol, list the other modules as
// not searched (a definition the asking module knows lists none when no module's path is
// unknown); a definition by position lists the modules whose path is unknown. A module of the
// head that declares its path names its own symbols with the commit: those are not the
// standard library's.
const stdlibModule = "github.com/golang/go/src"

// goModuleOf is the module of a scip-go symbol ("scip-go gomod <module> <version> ..."), or "".
func goModuleOf(sym string) string {
	f := strings.SplitN(sym, " ", 5)
	if len(f) < 5 || f[0] != "scip-go" || f[2] == "" {
		return ""
	}
	return f[2]
}

// inRepository reports whether a scip-go symbol is of a module of this head: scip-go names the
// repository's own modules with the commit as their version, and a dependency or the standard
// library with its own.
func inRepository(st Status, sym string) bool {
	f := strings.SplitN(sym, " ", 5)
	return len(f) == 5 && f[0] == "scip-go" && f[3] != "" && f[3] == st.SHA
}

// goUnitFor is the Go module that indexed file: the indexed module whose directory is the
// longest prefix of file, as unindexed decides. "" when none.
func goUnitFor(st Status, file string) string {
	best, bestDir := "", -1
	for _, run := range st.Indexers {
		if !isGo(run) {
			continue
		}
		_, dir, _ := strings.Cut(run.Language, ":")
		if (dir == "" || strings.HasPrefix(file, dir+"/")) && len(dir) > bestDir {
			best, bestDir = run.Language, len(dir)
			if run.State != "ok" {
				best = ""
			}
		}
	}
	return best
}

// moduleUnit is the indexed Go module whose path is module, or "".
func moduleUnit(st Status, module string) string {
	for _, run := range st.Indexers {
		if isGo(run) && run.State == "ok" && run.Module == module {
			return run.Language
		}
	}
	return ""
}

// searchSet lists the indexed Go modules that may refer to a symbol of module: home first, then,
// in the status's order, the module itself, those whose go.mod requires it (named), and those
// whose metadata cannot rule it out. Metadata only decides which modules are listed, never
// their order (search may still take those already loaded early). Those that cannot rule it
// out are:
//   - a go.mod taken to require anything ("*": over the requires limit, or not read);
//   - one before Go 1.17 (RequiresAny), for a dependency's symbol: such a go.mod must still
//     name, by a replace, a module of the head it builds against;
//   - for a symbol of the head's own modules (inRepo) whose path no module has, a module whose
//     path is unknown (another module declares the same path, or it could not be decoded): it
//     may be the symbol's module;
//   - a module whose path is unknown and whose requires are empty: its go.mod could not be read
//     on a status written before such a go.mod recorded "*" (or it lists none);
//   - a module whose path is unknown on a status written before RequiresAny was recorded, which
//     is searched whatever it lists, as it was then.
//
// named is false when no go.mod names the module (the standard library, or a module that only
// modules metadata cannot rule out may require): any module may then refer to it, and for
// references, or a query by symbol, the caller lists those not in ids as not searched.
func searchSet(st Status, module, home string, inRepo bool) (ids []string, named bool) {
	if home != "" {
		ids = append(ids, home)
	}
	// A module whose path is unknown may be the symbol's module only when no module has its path.
	unowned := inRepo && moduleUnit(st, module) == ""
	for _, run := range st.Indexers {
		if !isGo(run) || run.State != "ok" {
			continue
		}
		names := run.Module == module || slices.Contains(run.Requires, module)
		named = named || names
		if run.Language == home {
			continue
		}
		if names || run.RequiresAny != nil && *run.RequiresAny && !inRepo || slices.Contains(run.Requires, "*") ||
			run.Module == "" && (unowned || len(run.Requires) == 0 || run.RequiresAny == nil) {
			ids = append(ids, run.Language)
		}
	}
	return ids, named
}

// homeGroup is the group a query starts from: the Go module holding its file or naming its
// symbol's module, or baseGroup. "" when no indexed module does.
func homeGroup(st Status, p Position) string {
	if p.Path != "" {
		if languageOf[path.Ext(p.Path)] == "go" {
			return goUnitFor(st, p.Path)
		}
		return baseGroup
	}
	module := goModuleOf(p.Symbol)
	if module == "" {
		return baseGroup
	}
	if id := moduleUnit(st, module); id != "" {
		return id
	}
	// When a go.mod names the module, the first module whose go.mod may: one that names it, is
	// taken to require anything, or whose path is unknown. Else (the standard library, or a
	// dependency only an unlisted requirement brings in) any module may refer to it: the first.
	// Metadata only adds modules to search after this one; it never moves where a query starts.
	first, firstMay, named := "", "", false
	for _, run := range st.Indexers {
		if !isGo(run) || run.State != "ok" {
			continue
		}
		names := slices.Contains(run.Requires, module)
		named = named || names
		if first == "" {
			first = run.Language
		}
		if firstMay == "" && (names || slices.Contains(run.Requires, "*") || run.Module == "") {
			firstMay = run.Language
		}
	}
	if named {
		return firstMay
	}
	return first
}

// residentPerIndexByte is how much heap a loaded module keeps per byte of its index, about
// 1.3 (measured; README, Large heads and memory), rounded up.
const residentPerIndexByte = 1.5

// unknownModule reports an indexed Go module whose path the worker could not read.
func unknownModule(run IndexerRun) bool { return isGo(run) && run.State == "ok" && run.Module == "" }

// otherModules lists the indexed Go modules other than those in ids.
func otherModules(st Status, ids ...string) []string {
	var out []string
	for _, run := range st.Indexers {
		if isGo(run) && run.State == "ok" && !slices.Contains(ids, run.Language) {
			out = append(out, run.Language)
		}
	}
	return out
}

func ask(ctx context.Context, h *Head, kind string, p Position, limit int) (Result, error) {
	switch kind {
	case "definition":
		return h.Definition(ctx, p, limit)
	case "references":
		return h.References(ctx, p, limit)
	default:
		return h.Enclosing(ctx, p)
	}
}

// answerByModule answers from a head loaded module by module. It returns the module the
// query started from (nil when none holds it) and the modules it did not search.
func (a *API) answerByModule(ctx context.Context, dir string, st Status, kind string, p Position,
	limit int) (Result, *Head, []string, error) {
	homeID := homeGroup(st, p)
	if homeID == "" {
		return Result{Status: StatusNotIndexed}, nil, nil, nil
	}
	if homeID == baseGroup {
		// Nothing to load for a file no indexer reads (go.mod, a Makefile, a README), or when the
		// head's other units all failed or there are none. As a whole head would answer: a file
		// of a language this service indexes was not indexed; any other has nothing there.
		if p.Path != "" && languageOf[path.Ext(p.Path)] == "" {
			return Result{Status: StatusNotFound}, nil, nil, nil
		}
		if !slices.ContainsFunc(groupStatus(st, baseGroup).Indexers, func(r IndexerRun) bool { return r.State == "ok" }) {
			if p.Path != "" {
				return Result{Status: StatusNotIndexed}, nil, nil, nil
			}
			return Result{Status: StatusNotFound}, nil, nil, nil
		}
	}
	home, err := a.group(ctx, dir, st, homeID)
	if err != nil {
		return Result{}, nil, nil, err
	}
	key, sym, found := home.resolve(p)
	module := ""
	if found && kind != "enclosing" && homeID != baseGroup {
		module = goModuleOf(sym)
	}
	if module == "" {
		res, err := ask(ctx, home, kind, p, limit)
		return res, home, nil, err
	}
	ids, named := searchSet(st, module, homeID, inRepository(st, sym))
	if module == stdlibModule && !inRepository(st, sym) {
		// The standard library's own symbols (a module of the head that declares its path
		// names its symbols with the commit, and is searched as any other).
		ids, named = ids[:min(len(ids), 1)], false
	}
	var unsearched []string
	if !named && (kind == "references" || p.Path == "") {
		// No go.mod names the module: it may be the standard library, which any module may refer
		// to. References, and a query by symbol that started from an arbitrary module, search
		// the modules metadata cannot rule out and list the others as not searched.
		unsearched = otherModules(st, ids...)
	}
	if kind == "definition" {
		return a.definitionByModule(ctx, dir, st, home, homeID, p, key, sym, module, ids, unsearched, limit)
	}
	// The defining module is searched right after the asking one.
	locs, truncated, known, rest, _, err := a.search(ctx, dir, st, home, homeID, ids, key, moduleUnit(st, module), false,
		stopNever, nil, limit)
	if err != nil {
		return Result{}, home, nil, err
	}
	unsearched = append(unsearched, rest...)
	if !known {
		return Result{Status: StatusNotFound}, home, unsearched, nil
	}
	return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, home, unsearched, nil
}

// definitionByModule answers a definition from a head loaded module by module: from the home
// module when it defines the symbol; else from the module whose path is the symbol's module
// when it fits beside the home module; else, when no module has that path and the symbol is
// of the head's own modules, from the modules whose path is unknown, which may define it, as
// many as fit (for a dependency's symbol they are listed, not loaded). When only a module whose
// path is unknown uses the symbol and none searched defines it, the answer is ok with no
// results. Asked by name, when no module searched so far knows the symbol, the modules whose
// go.mod names its module are searched too, until one knows it (for a dependency's symbol) or
// defines it (for one of the head's own modules), and that one answers with its own definition. Every module that may define the symbol and was not
// searched is listed in the answer's incomplete, as are those in unsearched (modules that may
// mention the symbol) unless the module that answers knows the symbol and no module that may
// define it is left.
func (a *API) definitionByModule(ctx context.Context, dir string, st Status, home *Head, homeID string, p Position,
	key, sym, module string, ids, unsearched []string, limit int) (Result, *Head, []string, error) {
	if len(home.defs[key]) > 0 {
		res, err := ask(ctx, home, "definition", p, limit)
		return res, home, nil, err
	}
	target := moduleUnit(st, module)
	if target == homeID {
		res, err := ask(ctx, home, "definition", p, limit)
		return res, home, nil, err
	}
	if target != "" {
		if a.queryEntries() < 2 && !a.isLoaded(dir, st, target) || !a.fits(dir, st, target, home.Resident()) {
			// Loading the target would evict the asking module, so each retry would load both
			// again: the home module answers, and names the target as not searched.
			res, err := ask(ctx, home, "definition", p, limit)
			return res, home, []string{target}, err
		}
		th, err := a.other(ctx, dir, st, target)
		if th == nil {
			res, qerr := ask(ctx, home, "definition", p, limit)
			return res, home, []string{target}, errors.Join(err, qerr)
		}
		locs, truncated, err := th.Locations(ctx, key, true, limit)
		if err != nil || len(locs) == 0 {
			// Not defined there either: the home module's answer (external or not) stands.
			res, qerr := ask(ctx, home, "definition", p, limit)
			return res, home, nil, errors.Join(err, qerr)
		}
		return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, home, nil, nil
	}
	if p.Path == "" {
		// A symbol asked by name: the answer comes from the module the query started from, or,
		// when it does not know the symbol, from a module below whose go.mod names the
		// symbol's module; the others in ids may mention it, and are listed unless the module
		// that answers knows the symbol and every module that could define it was searched.
		for _, id := range ids {
			if id != homeID && !slices.Contains(unsearched, id) {
				unsearched = append(unsearched, id)
			}
		}
	}
	// No module has the symbol's module path. One whose path is unknown may define a symbol of
	// this head: those are searched, as many as fit beside the home module, and the rest
	// listed. A dependency's or the standard library's symbol no module of the head defines;
	// those modules are listed, not loaded, as their path is not known for certain.
	candidates := []string{homeID}
	var rest []string
	for _, run := range st.Indexers {
		if unknownModule(run) && run.Language != homeID {
			candidates = append(candidates, run.Language)
		}
	}
	othersKnow := false
	var searched []string
	b := &budget{used: home.Resident(), loads: 1}
	if !inRepository(st, sym) {
		rest = candidates[1:]
		candidates = candidates[:1]
	} else if len(candidates) > 1 {
		locs, truncated, known, left, _, err := a.search(ctx, dir, st, home, homeID, candidates[1:], key, "", true, stopNever, b, limit)
		if err != nil {
			return Result{}, home, nil, err
		}
		if len(locs) > 0 {
			// Defined there: only another module whose path is unknown could add a definition.
			return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, home, left, nil
		}
		rest = left
		for _, id := range candidates[1:] {
			if !slices.Contains(left, id) {
				searched = append(searched, id)
			}
		}
		othersKnow = known && !home.known(key)
	}
	var knower *Head
	used := home.known(key) || othersKnow
	if p.Path == "" && (!used || inRepository(st, sym)) {
		// Asked by name, and not defined by a module searched above: the modules whose go.mod
		// names its module are searched after them, within what is left of the same budget.
		// For a dependency's symbol, which no module of the head defines, this is only when no
		// module searched knows it, and the search ends at the first that does, which answers
		// as the home module would have had it known the symbol. For a symbol of the head's own
		// modules it ends only at one that defines it, past any that only uses it (the home
		// module included); a module that only uses it answers when none defines it, and those
		// after the one that ends the search are listed. Either way, those that did not fit are
		// listed whichever module answers. The start does not move: the home module is asked
		// first.
		var naming []string
		for _, run := range st.Indexers {
			// Not one of the candidates above: those were searched, or did not fit and are listed.
			if isGo(run) && run.State == "ok" && !slices.Contains(candidates, run.Language) &&
				slices.Contains(run.Requires, module) {
				naming = append(naming, run.Language)
			}
		}
		if len(naming) > 0 {
			stop := stopKnown
			if inRepository(st, sym) {
				stop = stopDefined
			}
			locs, truncated, _, left, k, err := a.search(ctx, dir, st, home, homeID, naming, key, "", true, stop, b, limit)
			if err != nil {
				return Result{}, home, nil, err
			}
			for _, id := range left {
				// Not searched for want of room (or, for a symbol of the head's own modules, after
				// the one that ends the search), so it may define the symbol too: listed whatever
				// answers.
				if (stop == stopDefined || slices.Contains(b.skipped, id)) && !slices.Contains(rest, id) {
					rest = append(rest, id)
				}
			}
			for _, id := range naming {
				if !slices.Contains(left, id) {
					searched = append(searched, id)
				}
			}
			if len(locs) > 0 {
				// Those searched before it, defining nothing, are not listed.
				rest = slices.DeleteFunc(rest, func(id string) bool { return slices.Contains(searched, id) })
				return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, home, rest, nil
			}
			if !used {
				knower = k
			}
		}
	}
	// Searched, and the symbol not defined there: not left out, so not listed.
	unsearched = slices.DeleteFunc(unsearched, func(id string) bool { return slices.Contains(searched, id) })
	rest = slices.DeleteFunc(rest, func(id string) bool { return slices.Contains(searched, id) })
	if (home.known(key) || knower != nil) && !inRepository(st, sym) && len(rest) == 0 {
		// The module that answers knows the dependency's symbol, which no module of the head
		// defines, and every module that could was searched. For a symbol of the head's own
		// modules a module that only uses it (the home module included) does not make it so:
		// another module not searched (taken to require anything) may define it.
		unsearched = nil
	}
	for _, id := range rest {
		if !slices.Contains(unsearched, id) {
			unsearched = append(unsearched, id)
		}
	}
	if knower != nil {
		res, err := ask(ctx, knower, "definition", p, limit)
		return res, home, unsearched, err
	}
	if othersKnow {
		// Another module uses the symbol, and none searched defines it: where it is defined is
		// unknown, as a module that uses a symbol it neither defines nor declares answers.
		return Result{Status: StatusOK, Symbol: sym}, home, unsearched, nil
	}
	res, err := ask(ctx, home, "definition", p, limit)
	return res, home, unsearched, err
}

// budget is what one query's searches have used of its share of the cache: the estimated heap
// of the modules searched, and the modules loaded (the home module counted). skipped are the
// modules its searches left out because they did not fit or could not be loaded.
type budget struct {
	used    int64
	loads   int
	skipped []string
}

// stopAt says when a search ends before it has searched every module.
type stopAt int

const (
	stopNever   stopAt = iota
	stopKnown          // at the first module, other than home, that knows the key
	stopDefined        // at the first module that defines it
)

// search looks a symbol key up in modules ids, the home module (already loaded) among them or
// not: its definitions (defs) or its other occurrences. It returns their locations merged in
// path order, at most limit, whether any module knew the key, the modules it did not search,
// and the module (other than home) that ended the search under stop, else the first that knew
// the key.
//
// The modules searched must fit the cache together, by their estimated heap: otherwise each
// load evicts one this search already used, and every retry times out reloading them. A
// module loaded before counts at its estimated heap, remembered past eviction; one never
// loaded, at its index size times residentPerIndexByte (another module's heap-per-byte says
// little: a small module's is mostly fixed overhead), so a search that loads it may overshoot
// once, and later ones use what it measured.
// A search takes at most half the cache, so it does not evict what the head's other queries
// (its other modules, its other languages) keep loaded. It loads at most half the cache's
// entries too (queryEntries): the default (128) leaves 64, the Go modules a head may have,
// so that binds only when it is set lower.
//
// A module not loaded when its turn comes is loaded only if it still fits; one that does not
// is skipped and named as not searched, and the search goes on with the next, so a module
// too large to load never keeps a later one that fits from being searched. The budget is
// still spent in turn: a module that fits can leave too little for a later one.
//
// Without a stop, the turns are: the home module, then first (the defining module, so that
// it is weighed beside the home module alone), then every module already loaded (they cost
// no load, and their heap counts toward what a later load must fit beside), then the others
// in ids' order. With a stop, ids' order alone, so which module ends the search does not
// depend on what the cache holds. Either way, the modules of ids already loaded are made the
// most recently used before the first load, so a load evicts other entries first. A load is
// weighed only against the heap counted so far, so when the loaded modules still to come are
// large it can evict one of them; that one is loaded again at its turn only if it fits, so a
// query never loads more than the budget allows.
func (a *API) search(ctx context.Context, dir string, st Status, home *Head, homeID string, ids []string, key string,
	first string, defs bool, stop stopAt, b *budget, limit int) (locs []Location, truncated, known bool, unsearched []string, found *Head, err error) {
	if b == nil {
		b = &budget{loads: 1} // the home module
	}
	// Every module of ids already loaded becomes the most recently used before any load, so
	// a load this search makes evicts other entries before them.
	a.touchLoaded(dir, st, ids)
	order := ids
	if stop == stopNever {
		var lead, warm, cold []string
		for _, id := range ids {
			switch {
			case id == homeID:
				lead = append([]string{id}, lead...)
			case id == first:
				lead = append(lead, id)
			case a.isLoaded(dir, st, id):
				warm = append(warm, id)
			default:
				cold = append(cold, id)
			}
		}
		order = slices.Concat(lead, warm, cold)
	}
	var knower *Head
	for i, id := range order {
		h := home
		if id != homeID {
			if !a.isLoaded(dir, st, id) {
				if b.loads >= a.queryEntries() || !a.fits(dir, st, id, b.used) {
					unsearched, b.skipped = append(unsearched, id), append(b.skipped, id)
					continue
				}
				b.loads++
			}
			if h, err = a.other(ctx, dir, st, id); h == nil {
				if err != nil {
					return nil, false, false, nil, nil, err
				}
				unsearched, b.skipped = append(unsearched, id), append(b.skipped, id)
				continue
			}
		}
		b.used += h.Resident()
		known = known || h.known(key)
		more, cut, err := h.Locations(ctx, key, defs, limit)
		if err != nil {
			return nil, false, false, nil, nil, err
		}
		locs, truncated = append(locs, more...), truncated || cut
		if id == homeID {
			continue
		}
		if stop == stopKnown && h.known(key) || stop == stopDefined && len(h.defs[key]) > 0 {
			// This one ends the search: those after it are not searched.
			unsearched = append(unsearched, order[i+1:]...)
			found = h
			break
		}
		if knower == nil && h.known(key) {
			knower = h
		}
	}
	if found == nil {
		found = knower
	}
	// Each module's locations are in path order; together they are sorted again, so a
	// truncated answer is still the first `limit` in path order.
	sort.SliceStable(locs, func(i, j int) bool {
		x, y := locs[i], locs[j]
		if x.Path != y.Path {
			return x.Path < y.Path
		}
		if x.Line != y.Line {
			return x.Line < y.Line
		}
		return x.Column < y.Column
	})
	if len(locs) > limit {
		locs, truncated = locs[:limit], true
	}
	return locs, truncated, known, unsearched, found, nil
}

// queryEntries is how many cache entries one query may load: half of MaxLoaded, so that the
// head's other queries, loading into the rest, do not evict the modules it is using. At least
// the one module it asks from.
func (a *API) queryEntries() int { return max(a.cfg.MaxLoaded/2, 1) }

// isLoaded reports whether module id is in the cache now: using it adds no heap and evicts
// nothing.
func (a *API) isLoaded(dir string, st Status, id string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	l, ok := a.loaded[groupKey(dir, st, id)]
	return ok && done(l) && l.head != nil
}

// touchLoaded makes each of ids that is loaded the most recently used, in ids' order.
func (a *API) touchLoaded(dir string, st Status, ids []string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	for _, id := range ids {
		key := groupKey(dir, st, id)
		if l, ok := a.loaded[key]; ok && done(l) && l.head != nil {
			a.touch(key)
		}
	}
}

// fits reports whether module id, already loaded or loaded beside modules of one query holding used bytes of
// heap, keeps them within half the cache: a query takes at most half, so it does not evict
// what the head's other queries keep loaded, nor, by its own loads, the modules it uses. A
// module loaded before counts at its estimated heap, remembered past eviction; one never
// loaded, at its index size times residentPerIndexByte.
func (a *API) fits(dir string, st Status, id string, used int64) bool {
	if a.cfg.MaxResident <= 0 || a.isLoaded(dir, st, id) {
		return true
	}
	n, measured := a.knownResident(dir, st, id)
	next := float64(n)
	if !measured {
		if j := slices.IndexFunc(st.Indexers, func(r IndexerRun) bool { return r.Language == id }); j >= 0 {
			next = float64(st.Indexers[j].Bytes) * residentPerIndexByte
		}
	}
	return float64(used)+next <= float64(a.cfg.MaxResident)/2
}

// other loads another module of the head for a cross-module answer. A module that cannot be
// loaded (over the load limit) is left out of the answer and named in incomplete, rather than
// failing it. The deadline, or every waiting place for a load taken, is returned: the answer
// is then timeout, and a retry finds the loads done.
func (a *API) other(ctx context.Context, dir string, st Status, id string) (*Head, error) {
	h, err := a.group(ctx, dir, st, id)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			return nil, err
		}
		a.logf("loading %s@%s %s: %v", st.Repo, short(st.SHA), id, err)
		return nil, nil
	}
	return h, nil
}
