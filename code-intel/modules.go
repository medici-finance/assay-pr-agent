package main

// Go modules loaded on demand. A head whose indexes together exceed what the API loads at once
// (MaxIndexBytes, MaxOccurrences) is loaded module by module: each Go module on its own, and the
// head's other units together. A query loads the module that holds its file; a cross-module
// definition loads the defining module; references search the defining module and every module
// whose go.mod requires it. scip-go names in-repository modules with the commit as their
// version, so a symbol reads the same in every module of the head.

import (
	"context"
	"errors"
	"io"
	"os"
	"path"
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
// out of a search.
const (
	maxGoModBytes = 256 << 10
	maxModulePath = 512
	maxRequires   = 64
)

// goModFile reads a go.mod's module path and required module paths. It reads only the
// module and require directives, line by line: no other part of go.mod matters here.
func goModFile(file string) (module string, requires []string) {
	fh, err := os.Open(file)
	if err != nil {
		return "", nil
	}
	defer fh.Close()
	// Checked on the open file, so what is read is what was checked.
	if info, err := fh.Stat(); err != nil || !info.Mode().IsRegular() || info.Size() > maxGoModBytes {
		return "", nil
	}
	b, err := io.ReadAll(io.LimitReader(fh, maxGoModBytes+1))
	if err != nil || len(b) > maxGoModBytes {
		return "", nil
	}
	anything := false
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
	for _, r := range requires {
		anything = anything || r == "" || len(r) > maxModulePath
	}
	if len(module) > maxModulePath {
		module = ""
	}
	if anything || len(requires) > maxRequires {
		requires = []string{"*"}
	}
	return module, requires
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

// goModuleOf is the module of a scip-go symbol ("scip-go gomod <module> <version> ..."), or "".
func goModuleOf(sym string) string {
	f := strings.SplitN(sym, " ", 5)
	if len(f) < 5 || f[0] != "scip-go" || f[2] == "" {
		return ""
	}
	return f[2]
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

// searchSet lists the indexed Go modules that may refer to a symbol of module: the module
// itself and those whose go.mod requires it, home first. all is false when no go.mod names the
// module (the standard library): then only home is listed.
func searchSet(st Status, module, home string) (ids []string, all bool) {
	if home != "" {
		ids = append(ids, home)
	}
	named := false
	for _, run := range st.Indexers {
		if !isGo(run) || run.State != "ok" {
			continue
		}
		if run.Module == module || slices.Contains(run.Requires, module) || slices.Contains(run.Requires, "*") ||
			run.Module == "" {
			named = named || run.Module == module || slices.Contains(run.Requires, module)
			if run.Language != home {
				ids = append(ids, run.Language)
			}
		}
	}
	if !named {
		return ids[:min(len(ids), 1)], false
	}
	return ids, true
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
	if ids, all := searchSet(st, module, ""); all && len(ids) > 0 {
		return ids[0]
	}
	// No go.mod names the module (the standard library): any module may refer to it. The
	// answer comes from the first, and names the others as not searched.
	for _, run := range st.Indexers {
		if isGo(run) && run.State == "ok" {
			return run.Language
		}
	}
	return ""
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
	ids, all := searchSet(st, module, homeID)
	var unsearched []string
	switch {
	case !all && (kind == "references" || p.Path == ""):
		// No go.mod names the module: any module may refer to it. References, and a query by
		// symbol that started from an arbitrary module, are not complete from one module.
		unsearched = otherModules(st, homeID)
	case !all:
		// A definition asked by position: no module of the head with a known path defines a
		// symbol of a module no go.mod names; one whose path is unknown might.
		for _, run := range st.Indexers {
			if unknownModule(run) && run.Language != homeID {
				unsearched = append(unsearched, run.Language)
			}
		}
	case kind == "definition" && p.Path == "" && moduleUnit(st, module) == "":
		// A dependency's symbol, asked by name: the answer comes from the first module that
		// requires it, which may not mention it; the others that require it may.
		for _, id := range ids {
			if id != homeID {
				unsearched = append(unsearched, id)
			}
		}
	}
	if kind == "definition" && home.known(key) &&
		(len(home.defs[key]) > 0 || !slices.ContainsFunc(st.Indexers, unknownModule)) {
		// The home module defines the symbol, or knows it and no other module could: complete.
		unsearched = nil
	} else if kind == "definition" && len(home.defs[key]) == 0 && moduleUnit(st, module) == "" {
		// No module with a known path defines it, but a module whose go.mod could not be read
		// may: those are named as not searched.
		for _, run := range st.Indexers {
			if unknownModule(run) && run.Language != homeID && !slices.Contains(unsearched, run.Language) {
				unsearched = append(unsearched, run.Language)
			}
		}
	}
	if kind == "definition" {
		target := moduleUnit(st, module)
		if target == "" || target == homeID {
			res, err := ask(ctx, home, kind, p, limit)
			return res, home, unsearched, err
		}
		if a.queryEntries() < 2 && !a.isLoaded(dir, st, target) || !a.fits(dir, st, target, home.Resident()) {
			// Loading the target would evict the asking module, so each retry would load both
			// again: the home module answers, and names the target as not searched.
			res, err := ask(ctx, home, kind, p, limit)
			return res, home, []string{target}, err
		}
		th, err := a.other(ctx, dir, st, target)
		if th == nil {
			res, qerr := ask(ctx, home, kind, p, limit)
			return res, home, []string{target}, errors.Join(err, qerr)
		}
		locs, truncated, err := th.Locations(ctx, key, true, limit)
		if err != nil || len(locs) == 0 {
			// Not defined there either: the home module's answer (external or not) stands.
			res, qerr := ask(ctx, home, kind, p, limit)
			return res, home, nil, errors.Join(err, qerr)
		}
		return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, home, nil, nil
	}
	// The defining module is searched right after the asking one.
	if target := moduleUnit(st, module); target != "" && target != homeID {
		if i := slices.Index(ids, target); i > 1 {
			ids = slices.Insert(slices.Delete(ids, i, i+1), 1, target)
		}
	}
	var locs []Location
	truncated, known := false, false
	// The modules searched must fit the cache together, by their estimated heap: otherwise each
	// load evicts one this search already used, and every retry times out reloading them. A
	// module loaded before counts at its estimated heap, remembered past eviction; one never
	// loaded, at its index size times residentPerIndexByte (another module's heap-per-byte says
	// little: a small module's is mostly fixed overhead), so a search that loads it may overshoot
	// once, and later ones use what it measured. The first module that would not fit ends the
	// search: the answer has what fitted, and names the rest as not searched.
	// A search takes at most half the cache, so it does not evict what the head's other queries
	// (its other modules, its other languages) keep loaded. It loads at most half the cache's
	// entries too (queryEntries): the default (128) leaves 64, the Go modules a head may have,
	// so that binds only when it is set lower. A module already loaded is always searched; its
	// heap still counts toward what a later load must fit beside.
	var used int64
	loads := 1 // the home module
	for i, id := range ids {
		h := home
		if id != homeID && !a.isLoaded(dir, st, id) {
			if loads >= a.queryEntries() || !a.fits(dir, st, id, used) {
				unsearched = append(unsearched, ids[i:]...)
				break
			}
			loads++
		}
		if id != homeID {
			if h, err = a.other(ctx, dir, st, id); h == nil {
				if err != nil {
					return Result{}, home, nil, err
				}
				unsearched = append(unsearched, id)
				continue
			}
		}
		used += h.Resident()
		known = known || h.known(key)
		found, more, err := h.Locations(ctx, key, false, limit)
		if err != nil {
			return Result{}, home, nil, err
		}
		locs, truncated = append(locs, found...), truncated || more
	}
	if !known {
		return Result{Status: StatusNotFound}, home, unsearched, nil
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
	return Result{Status: StatusOK, Symbol: sym, Results: locs, Truncated: truncated}, home, unsearched, nil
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
