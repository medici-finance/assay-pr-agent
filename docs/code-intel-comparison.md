# Code-intel spike: SCIP answers against the current evidence

Issue #235 asked whether a sandboxed SCIP service could replace or back the reviewer's
hand-written resolution (`repo_index`, `edit_evidence`) and add Go and Java. This is what the
spike measured, on one laptop (Apple M-series, macOS, arm64), with the indexers the image pins,
run locally through `code-intel index` / `code-intel query` (no HTTP, no cluster). The machine
was busy with other work during most runs, so times are upper bounds. Sample sizes are small;
precision figures are from hand-checked samples, and say so.

These runs predate revisions 1 and 2 of the pull request. Where this report says `external`,
it means "SCIP found the symbol but no definition in the repository's index"; since revision 2
the service sets `external: true` only for symbols an index declares external (scip-python
does, the other indexers do not). The caller counts below include every reference inside a
function; since revision 2 `compare.py` also reports which of them read as calls.

## What was compared

`code-intel/compare.py` takes merged pull requests (base = first parent, head = second parent)
and asks both sides the same questions at the head:

| Question | Current answer | SCIP answer |
|---|---|---|
| **Import target** (the reviewer's `import` signal) | `edit_evidence.select` with only that signal | `definition` at the imported name |
| **Callers of the function around a removed guard** (the reviewer's `guard` signal) | `edit_evidence.select` with only that signal | `enclosing` at the guard, then `references` of that symbol |
| **Route to configuration** (`route` signal) | `edit_evidence.select` | not applicable: SCIP does not index string literals or config files |
| **Definition of a name called on an added line** (not asked by the reviewer today) | `repo_index.lookup(name, kinds=("definition",))` | `definition` at the call |
| **Callers of the function around a changed line** | `repo_index.lookup(name, kinds=("caller",))` | `references` of the `enclosing` symbol, keeping those inside a function |

For Java and Rust, which have no merged pull requests of their own here, `--sample-calls 40`
asks the definition question at one call site in each of 40 randomly chosen source files of a
public repository at its default-branch head.

Repositories: this repository (18 merged pull requests, #186 to #233; Python and JavaScript),
medici-finance/assay (a Go monorepo of 30 modules: 4 merged pull requests for cost, 40 sampled
call sites for precision), google/gson (Java),
BurntSushi/memchr and serde-rs/json (Rust).

## Results

### This repository (Python), 18 merged pull requests

**Reviewer signals.** 83 import signals, 37 guard signals, 2 route signals, 20 nearby-guard signals.

- *Import target.* SCIP resolved 18 imports to a definition in the repository, 63 to the
  standard library or a dependency (`external`, no location), and left 2 unresolved. The current
  evidence showed a target for 15. They disagreed on 11, all checked by hand:
  - 7: SCIP right, the current evidence showed nothing on purpose: the target lines were
    added by the same pull request, so the prompt already showed them.
  - 4: the current evidence right, SCIP wrong. `from . import submodule` resolves in
    scip-python 0.6.8 to an unresolvable `submodule/__init__:` symbol, not to the module file.
- *Guard callers.* The current evidence showed a caller for 23 of 37; 22 of them are among
  SCIP's references of the same function. The other one (`lookup(...)` in `config.py`) calls a
  different function of the same name: a wrong caller. SCIP found at least one reference for
  35 of 37.
- *Routes and nearby guards* are text, not symbols: SCIP has nothing to say about them.

**Definition of a called name** (362 questions).

| | count |
|---|---|
| SCIP: defined in the repository | 117 (1 of them the declaration itself) |
| SCIP: standard library or dependency (`external`) | 124 |
| SCIP: a local variable or parameter | 67 |
| SCIP: no occurrence there (`not_found`: a call inside a string or docstring, or on an untyped value) | 60 |

Where SCIP found an in-repository definition (117), the name lookup returned exactly that
definition for 81 (69%), that definition plus other same-named ones for 24, only other
definitions for 7, and nothing for 6. A hand-checked random sample of 16 SCIP answers was
16/16 correct, including a nested function (`git` inside `partial_clone`), a method called
through `self` (where the lookup returned 24 candidates), a loop variable and an aliased import.

Where SCIP found no in-repository definition (251), the name lookup still returned candidates
for 47. A hand-checked sample of 14: 13 were wrong (for example `str.split` matched to
`bench.py`'s `split`, `subprocess.run` to a Go `run`, `threading.Thread.start` to
`shepherd_forge.start`), and one was a docstring mention of a real function.

**Callers of the function around a changed line** (49 functions). SCIP listed 168 call sites
inside functions, the caller lookup 88; 47 in common. Hand-checked samples: of the 41 the
lookup alone returned, 12 of 12 sampled were calls of other functions with the same name
(`main`, `positive`, `validate`, `check`); of the 121 only SCIP returned, 10 of 10 sampled were
real calls, mostly through a module (`scanners.local(...)`). The reviewer's own guard evidence
does better than the raw lookup because it filters candidates with a qualifier pattern (above:
22 of 23 right).

### medici-finance/assay (Go), 4 merged pull requests

The current repository index refuses assay outright ("Repository exceeds index postings
limit", over 1,000,000 postings), so today the reviewer has no index evidence for it at all.
The 4 merged pull requests chosen (merges #7598-#7962 that touched Go files) changed no
source file between their merge base and head (the Go changes were on the base side), so they
asked no questions; they are kept for the cost figures below. A sample of 40 call sites at the
default-branch head instead:

| | count |
|---|---|
| SCIP: defined in the repository | 13 (plus 1 local closure) |
| SCIP: standard library or dependency | 21 |
| SCIP: no occurrence (`not_found`) | 5: three in string literals, `t.Fatal`, the builtin `delete` |

All 14 in-repository answers were checked by hand and are right, including a method through a
receiver (`r.handle`), a closure (`add := func...`) and a function with build-tagged variants
(the `_unix` file, the host's). Dependencies are not vendored and the module proxy is off, so
calls into them resolve to the dependency's symbol without a location; the repository's own
30 modules index fine.

A full head is 242 MB of indexes (the `tools/desk` module alone is 147 MB), over the 160 MiB
per-head budget the API's memory limit allows. With the final code the worker would index the
modules in order until the budget is spent and mark the rest failed: queries on them answer
`not_indexed`. A repository of this size needs the API to load modules on demand, or more
memory.

### Java: google/gson (40 sampled call sites)

16 of the 40 sampled sites were method declarations (the sampler's noise); of the other 24,
SCIP resolved 8 into the repository, 15 to the JDK or a dependency, and 1 to a local. For the 8,
the name lookup returned exactly the definition twice and a superset 6 times: overloads and
constructors (`new Gson(this)` has 3 candidate constructors; SCIP picks `Gson(GsonBuilder)`).
Hand-checked: 8 of 8 SCIP answers correct. Static imports from JUnit and Truth, which are not on
the classpath (no build tool runs), resolve to a placeholder symbol with no location rather than
a guess.

### Rust: memchr and serde_json (40 sampled call sites each)

The current index has no Rust grammar, so it answers nothing for Rust. SCIP resolved 17 of 40
(memchr) and 32 of 40 (serde_json) into the repository. The misses, all checked:

- methods of the standard library (`is_empty`, `iter`): no sysroot is shipped, so no occurrence;
- dependency items (`serde::Deserializer::deserialize_any`): Cargo runs offline with no
  registry, and `cargo metadata` falls back to `--no-deps`;
- code for another target (`src/arch/x86_64/...` on an arm64 host, `wasm32`): rust-analyzer
  indexes the host's `cfg`;
- crates below the root that are not workspace members (`benchmarks/`, `fuzz/`): the worker
  indexes only the outermost Cargo.toml.

Items generated by proc macros (derives) and build scripts are absent by construction.

## Cost

| | this repository (Python) | assay (Go, 30 modules) | gson (Java) | memchr / serde_json (Rust) |
|---|---|---|---|---|
| SCIP indexing, one head, wall time | median 76 s, max 157 s | 226-388 s (4 heads) | 21 s | 3 s / 6 s |
| Index size per head | 19.5 MB | 242 MB | 8.4 MB | 0.9 / 1.8 MB |
| Peak memory of one indexer | 1.6 GiB (scip-python) | 1.6 GiB (scip-go, `tools/desk`) | 0.5 GiB (javac) | < 0.1 GiB |
| Current index, build per head | median 0.7 s (incremental) | refuses the repository (over 1,000,000 postings) | 6.7 s | 1.5 / 0.6 s |
| Query latency, warm, in process | p50 0.08 ms, p95 0.20 ms | p50 0.24 ms, p95 0.80 ms | p50 0.12 ms | p50 0.15-0.18 ms |
| Name lookup latency (current) | p50 2.4 ms, p95 7.0 ms | n/a | p50 3.8 ms | p50 1.2-1.5 ms |
| Loading a head into the API | median 79 ms | 2.9 s (242 MB) | 80 ms | 6-11 ms |

The largest single index seen, assay's `tools/desk` module (3,082 Go files, 147 MB), takes
0.9 s and 496 MB to load. SCIP indexing is not incremental: every head is indexed from
scratch, where the current index reuses unchanged blobs. In the image (linux/arm64, no network,
read-only root), the smoke repository's five languages index in under 3 s together.

## Findings

1. **Precision.** Where SCIP answers, it was right in every hand-checked case (16 Python, 14
   Go, 8 Java, plus the disagreement reviews above), and it abstains (`external`, `not_found`) where the name
   lookup guesses. Most of the current lookup's errors are same-name collisions, which no
   further rule tuning removes in general.
2. **Coverage.** SCIP adds Go, Java and Rust, where the reviewer has no evidence today, and
   it covers repositories the current index refuses (assay). It has gaps of its own: `from .
   import submodule` in scip-python, no standard library or dependencies for Rust and
   unvendored Go, host-only `cfg` in Rust, no strings or configuration (routes).
3. **Cost.** Indexing a head takes one to six minutes and up to 1.6 GiB per indexer, against
   under a second for the current incremental index. Queries are two orders of magnitude
   faster once a head is loaded. That makes asynchronous warming on push (the sync service)
   a requirement, not an optimisation: `/review` cannot wait for an index.
4. **Sandbox.** All five indexers run with no network, no credentials and no repository code
   executed (`ci/smoke-code-intel.sh`), but indexers remain the trust boundary while they share
   a container with every checkout. See the README's known gaps.

## Recommendation

**Adopt for some languages, as a backing for definitions and callers, not as a replacement.**

- Use SCIP for **Go and Java** (new coverage, compiler-grade) and for the **definition and
  caller questions in Python and TypeScript**, where it is more precise than the name lookup.
  Keep `edit_evidence`'s import-target rules for Python (better on `from . import submodule`)
  and its text rules for routes and nearby guards.
- **Rust: do not adopt yet.** Offline, without a sysroot or dependencies, it resolves only
  in-crate items of the host target (43-80% of sampled call sites).
- For Go monorepos the API must load modules on demand (or be given more memory): assay's
  242 MB head does not fit the spike's 160 MiB per-head budget.
- Before production: run each index job in its own pod with only its checkout; warm heads
  from the sync service on push; add eviction of old heads; treat `not_indexed` and `timeout`
  as "no evidence" in the reviewer behind a flag, and measure on live reviews before making it
  the default.
