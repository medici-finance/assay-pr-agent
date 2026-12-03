package main

// How each language is indexed inside the sandbox. Every indexer reads the snapshot only; none
// may fetch anything or run code from the repository:
//
//   - python: scip-python (Pyright). --environment names an empty package list and
//     --project-version is given, so it runs neither pip nor git. No Python interpreter is on
//     PATH, so Pyright cannot run one to discover search paths.
//   - typescript: scip-typescript (the TypeScript compiler API). No package manager is run;
//     types from dependencies that are not checked in are missing.
//   - go: scip-go with GOTOOLCHAIN=local, GOPROXY=off, -mod=vendor (or -mod=mod), an empty module cache
//     and CGO_ENABLED=0, so `go list` neither downloads nor runs cgo or pkg-config.
//   - java: javac with -proc:none (no annotation processors) and the pinned scip javac plugin,
//     over the source files alone (no build tool, no dependency jars), then
//     `scip-java aggregate`. Code is compiled but never run.
//   - rust: `rust-analyzer scip` with build scripts and proc macros disabled and Cargo offline.
//     `cargo metadata` still runs; repository .cargo/config files and rust-toolchain files are
//     removed from the snapshot first, since they can name a rustc wrapper or a toolchain.

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"syscall"
	"time"
)

// Unit is one indexer run: a language and the directory (relative to the snapshot) it covers.
type Unit struct {
	Language string
	Dir      string
}

// Paths to the indexers and runtimes in the image. Tests point them at stubs.
type Tools struct {
	Node           string // directory holding the node binary
	ScipPython     string
	ScipTS         string
	ScipGo         string
	GoRoot         string
	Java           string // JAVA_HOME
	ScipJava       string // the scip-java jar
	ScipJavaPlugin string // the scip javac plugin jar
	RustAnalyzer   string
	Cargo          string // directory holding cargo (no rustc: cargo metadata falls back to --no-deps)
	RustSysroot    string // empty: no standard library sources
}

type Limits struct {
	Timeout      time.Duration // per indexer run
	MemoryMB     int           // heap hint passed to Node and the JVM
	MaxOutput    int64         // bytes of one .scip file, and of the units the API loads together
	MaxHead      int64         // bytes of all a head's indexes together, on the index volume; 0: no limit
	MaxJavaFiles int
}

// skipAnywhere names directories that never hold the repository's own source.
var skipAnywhere = map[string]bool{".git": true, "node_modules": true, "__pycache__": true, ".venv": true,
	"venv": true, ".tox": true}

// skipAtRoot names build output and vendored dependencies, skipped only directly under the
// directory walked: deeper down the same names are ordinary packages (com.shop.vendor,
// org.acme.build). Vendored code is indexed only as dependencies (-mod=vendor), never as units.
var skipAtRoot = map[string]bool{"dist": true, "build": true, "target": true, "vendor": true, "third_party": true}

// skipped reports whether the walk from root skips directory p.
func skipped(root, p, name string) bool {
	if p == root {
		return false
	}
	return skipAnywhere[name] || skipAtRoot[name] && filepath.Dir(p) == root
}

// maxModules bounds the Go modules, and separately the Cargo workspaces, one snapshot is
// indexed as.
const maxModules = 64

// Detect lists the units to index in a snapshot: one per language for Python, TypeScript and
// Java, one per Go module (every go.mod: a nested module is not part of its parent), and one per
// outermost Cargo.toml (a workspace covers the crates below it).
func Detect(ctx context.Context, root string, over *[]Unit, available func(string) bool) ([]Unit, error) {
	if over == nil {
		over = new([]Unit)
	}
	found := map[string]bool{}
	var goMods, cargo []string
	walked := 0
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if walked++; walked%1024 == 0 && ctx.Err() != nil {
			return ctx.Err()
		}
		if d.IsDir() {
			if skipped(root, p, d.Name()) || p != root && d.Name() == "testdata" {
				return filepath.SkipDir
			}
			return nil
		}
		rel, _ := filepath.Rel(root, p)
		switch name := d.Name(); {
		case strings.HasSuffix(name, ".py") || strings.HasSuffix(name, ".pyi"):
			found["python"] = true
		case strings.HasSuffix(name, ".ts") || strings.HasSuffix(name, ".tsx") || strings.HasSuffix(name, ".js") ||
			strings.HasSuffix(name, ".jsx") || strings.HasSuffix(name, ".mjs") || strings.HasSuffix(name, ".cjs") ||
			strings.HasSuffix(name, ".mts") || strings.HasSuffix(name, ".cts"):
			found["typescript"] = true
		case strings.HasSuffix(name, ".java"):
			found["java"] = true
		case name == "go.mod":
			goMods = append(goMods, filepath.ToSlash(filepath.Dir(rel)))
		case name == "Cargo.toml":
			cargo = append(cargo, filepath.ToSlash(filepath.Dir(rel)))
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	var units []Unit
	for _, lang := range []string{"python", "typescript", "java"} {
		if found[lang] && available(lang) {
			units = append(units, Unit{lang, "."})
		}
	}
	// Beyond maxModules Go modules and Cargo workspaces, the rest are listed in over (the worker
	// records them as failed) rather than failing every language of the head.
	// Each language has its own cap, so many Go modules cannot crowd out a Cargo workspace.
	modules := map[string]int{}
	accept := func(u Unit) error {
		if modules[u.Language]++; modules[u.Language] > maxModules {
			*over = append(*over, u)
		} else {
			units = append(units, u)
		}
		return ctx.Err()
	}
	if available("go") {
		sort.Strings(goMods)
		for _, d := range goMods {
			if err := accept(Unit{"go", d}); err != nil {
				return nil, err
			}
		}
	}
	if available("rust") {
		// Sorted with "/" lowest, a directory's descendants follow it directly ("a", "a/b",
		// "a/c", then "a-b"): one comparison with the last root kept tells whether a candidate is
		// nested, so many Cargo.toml files cost a sort, not every pair.
		sort.Slice(cargo, func(i, j int) bool {
			return strings.ReplaceAll(cargo[i], "/", "\x00") < strings.ReplaceAll(cargo[j], "/", "\x00")
		})
		// The root workspace covers everything; it is taken first whatever sorts before ".".
		last := ""
		for _, d := range cargo {
			if d == "." {
				last = "."
				if err := accept(Unit{"rust", "."}); err != nil {
					return nil, err
				}
				break
			}
		}
		for _, d := range cargo {
			if last != "" && (last == "." || strings.HasPrefix(d, last+"/")) {
				continue
			}
			last = d
			if err := accept(Unit{"rust", d}); err != nil {
				return nil, err
			}
		}
	}
	return units, nil
}

// OutputName is the unit's file name in the head directory.
// Label names the unit as status and answers do: the language, and ":dir" below the root.
func (u Unit) Label() string {
	if u.Dir == "." {
		return u.Language
	}
	return u.Language + ":" + u.Dir
}

func (u Unit) OutputName() string {
	if u.Dir == "." {
		return u.Language + ".scip"
	}
	// The hash keeps a/b, a_b and a.b apart; the readable part is only for people.
	sum := sha256.Sum256([]byte(u.Dir))
	readable := strings.NewReplacer("/", "_", ".", "_").Replace(u.Dir)
	if len(readable) > 96 { // file names stop at 255 bytes
		readable = readable[len(readable)-96:]
	}
	return u.Language + "-" + readable + "-" + hex.EncodeToString(sum[:4]) + ".scip"
}

// step is one child process.
type step struct {
	argv []string
	env  []string
	dir  string
}

// baseEnv is the whole environment a child gets: nothing is inherited from the worker.
func baseEnv(home, path string) []string {
	return []string{"HOME=" + home, "TMPDIR=" + filepath.Join(home, "tmp"), "PATH=" + path, "LC_ALL=C.UTF-8",
		"NO_COLOR=1", "CI=1"}
}

// removeRustConfig deletes files that let a repository choose what Cargo or rustup runs.
func removeRustConfig(src string) error {
	return filepath.WalkDir(src, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		name := d.Name()
		if d.IsDir() && name == ".cargo" {
			if err := os.RemoveAll(p); err != nil {
				return err
			}
			return filepath.SkipDir
		}
		// rust-analyzer.toml can set build-script and proc-macro commands. rust-analyzer 2026-11-16
		// does not read it in `scip` (checked), but a later version might.
		// rust-project.json replaces Cargo discovery and can name a sysroot whose rustc
		// rust-analyzer would run.
		if !d.IsDir() && (name == "rust-toolchain" || name == "rust-toolchain.toml" || name == "rust-analyzer.toml" ||
			name == ".rust-analyzer.toml" || name == "rust-project.json" || name == ".rust-project.json") {
			return os.Remove(p)
		}
		return nil
	})
}

func javaSources(root string, max int) ([]string, error) {
	var files []string
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() && skipped(root, p, d.Name()) {
			return filepath.SkipDir
		}
		if !d.IsDir() && strings.HasSuffix(d.Name(), ".java") && !strings.ContainsAny(p, "\n\r") {
			if len(files) >= max {
				return fmt.Errorf("%w: more than %d Java files", errSnapshotLimit, max)
			}
			files = append(files, p)
		}
		return nil
	})
	return files, err
}

// plan returns the steps for one unit. src is the snapshot, work a scratch directory for this
// run, out the .scip file to write.
func plan(u Unit, t Tools, lim Limits, repo, sha, src, work, out string) ([]step, error) {
	home := filepath.Join(work, "home")
	if err := os.MkdirAll(filepath.Join(home, "tmp"), 0o750); err != nil {
		return nil, err
	}
	dir := filepath.Join(src, u.Dir)
	heap := fmt.Sprintf("--max-old-space-size=%d", lim.MemoryMB)
	switch u.Language {
	case "python":
		envFile := filepath.Join(work, "environment.json")
		if err := os.WriteFile(envFile, []byte("[]"), 0o640); err != nil {
			return nil, err
		}
		if err := srcLayout(dir); err != nil {
			return nil, err
		}
		env := append(baseEnv(home, t.Node), "NODE_OPTIONS="+heap)
		// --cwd must be absolute: scip-python emits only files under it.
		return []step{{argv: []string{t.ScipPython, "index", "--cwd", dir, "--output", out, "--project-name", repo,
			"--project-version", sha, "--environment", envFile, "--quiet"}, env: env, dir: dir}}, nil
	case "typescript":
		argv := []string{t.ScipTS, "index", "--cwd", dir, "--output", out, "--no-progress-bar"}
		if _, err := os.Stat(filepath.Join(dir, "tsconfig.json")); err != nil {
			argv = append(argv, "--infer-tsconfig")
		}
		env := append(baseEnv(home, t.Node), "NODE_OPTIONS="+heap)
		return []step{{argv: argv, env: env, dir: dir}}, nil
	case "go":
		env := append(baseEnv(home, filepath.Join(t.GoRoot, "bin")),
			"GOROOT="+t.GoRoot, "GOTOOLCHAIN=local", "GOPROXY=off", "GOSUMDB=off", "GOFLAGS="+goModFlag(dir),
			"GOWORK=off", "GOENV=off", "CGO_ENABLED=0", "GOCACHE="+filepath.Join(work, "gocache"),
			"GOMODCACHE="+filepath.Join(work, "gomodcache"), "GOPATH="+filepath.Join(work, "gopath"))
		return []step{{argv: []string{t.ScipGo, "index", "--module-root", dir, "--repository-remote", repo,
			"--module-version", sha, "--output", out, "--quiet"}, env: env, dir: dir}}, nil
	case "java":
		files, err := javaSources(dir, lim.MaxJavaFiles)
		if err != nil {
			return nil, err
		}
		if len(files) == 0 {
			return nil, errors.New("no Java sources")
		}
		argfile := filepath.Join(work, "sources.txt")
		quoted := make([]string, len(files))
		for i, f := range files {
			quoted[i] = `"` + strings.NewReplacer(`\`, `\\`, `"`, `\"`).Replace(f) + `"`
		}
		if err := os.WriteFile(argfile, []byte(strings.Join(quoted, "\n")), 0o640); err != nil {
			return nil, err
		}
		if strings.ContainsAny(src+work, " \t") {
			// javac splits the -Xplugin argument on spaces; no quoting is possible.
			return nil, errors.New("the scratch path holds a space, which the javac plugin options cannot carry")
		}
		target := filepath.Join(work, "targetroot")
		classes := filepath.Join(work, "classes")
		for _, d := range []string{target, classes} {
			if err := os.MkdirAll(d, 0o750); err != nil {
				return nil, err
			}
		}
		env := append(baseEnv(home, filepath.Join(t.Java, "bin")), "JAVA_HOME="+t.Java)
		xmx := fmt.Sprintf("-J-Xmx%dm", lim.MemoryMB)
		// -proc:none: no annotation processor runs. The plugin is found on -processorpath, which
		// holds only the pinned plugin jar. should-stop.ifError=FLOW keeps analysing files whose
		// imports do not resolve (no dependency jars), so their own symbols are still indexed.
		javac := []string{filepath.Join(t.Java, "bin", "javac"), xmx, "-proc:none", "-implicit:none", "-nowarn",
			"-encoding", "UTF-8", "-d", classes, "-processorpath", t.ScipJavaPlugin,
			"-Xplugin:scip -sourceroot:" + src + " -targetroot:" + target,
			"-XDshould-stop.ifError=FLOW", "-Xmaxerrs", "1", "@" + argfile}
		aggregate := []string{filepath.Join(t.Java, "bin", "java"), fmt.Sprintf("-Xmx%dm", lim.MemoryMB), "-jar",
			t.ScipJava, "aggregate", "--targetroot", target, "--output", out, "--allow-empty-index"}
		// javac exits 1 when some files have errors; the aggregate step decides.
		// scip-java records the aggregate step's working directory as the project root.
		return []step{{argv: append([]string{"!"}, javac...), env: env, dir: src}, {argv: aggregate, env: env, dir: src}}, nil
	case "rust":
		if err := removeRustConfig(src); err != nil {
			return nil, err
		}
		cfg := map[string]any{
			"cargo":     map[string]any{"buildScripts": map[string]any{"enable": false}, "sysroot": nilIfEmpty(t.RustSysroot)},
			"procMacro": map[string]any{"enable": false},
		}
		b, _ := json.Marshal(cfg)
		cfgPath := filepath.Join(work, "rust-analyzer.json")
		if err := os.WriteFile(cfgPath, b, 0o640); err != nil {
			return nil, err
		}
		env := append(baseEnv(home, t.Cargo), "CARGO_NET_OFFLINE=true", "CARGO_HOME="+filepath.Join(work, "cargo"),
			"RUSTC_WRAPPER=", "CARGO_BUILD_RUSTC_WRAPPER=", "CARGO_TARGET_DIR="+filepath.Join(work, "target"))
		return []step{{argv: []string{t.RustAnalyzer, "scip", dir, "--output", out, "--config-path", cfgPath, "--num-threads", "2"},
			env: env, dir: dir}}, nil
	}
	return nil, fmt.Errorf("no indexer for %s", u.Language)
}

// srcLayout adds src/ to Pyright's import roots when the repository keeps its packages there and
// configures Pyright nowhere: without it, `import pkg` from tests/ resolves to nothing. A
// repository's own pyrightconfig.json or [tool.pyright] section is left alone.
func srcLayout(dir string) error {
	if info, err := os.Stat(filepath.Join(dir, "src")); err != nil || !info.IsDir() {
		return nil
	}
	if _, err := os.Stat(filepath.Join(dir, "pyrightconfig.json")); err == nil {
		return nil
	}
	if b, err := os.ReadFile(filepath.Join(dir, "pyproject.toml")); err == nil && strings.Contains(string(b), "[tool.pyright]") {
		return nil
	}
	return os.WriteFile(filepath.Join(dir, "pyrightconfig.json"), []byte(`{"extraPaths": ["src"]}`+"\n"), 0o640)
}

// goModFlag uses a module's checked-in vendor tree when it has one (vendor/modules.txt), so its
// dependencies resolve with no module cache; `go list` itself refuses a vendor tree that does
// not match go.mod. Otherwise -mod=mod, with the proxy off: dependencies stay unresolved.
func goModFlag(dir string) string {
	if info, err := os.Stat(filepath.Join(dir, "vendor", "modules.txt")); err == nil && info.Mode().IsRegular() {
		return "-mod=vendor"
	}
	return "-mod=mod"
}

func nilIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}

// run starts one step in its own process group and kills the group at the deadline. A step
// whose argv starts with "!" may exit non-zero.
func run(ctx context.Context, s step, log *limitedWriter) (int64, error) {
	tolerate := len(s.argv) > 0 && s.argv[0] == "!"
	if tolerate {
		s.argv = s.argv[1:]
	}
	cmd := exec.Command(s.argv[0], s.argv[1:]...)
	cmd.Env, cmd.Dir = s.env, s.dir
	cmd.Stdout, cmd.Stderr = log, log
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	// A descendant that left the group could hold the output pipe open past the kill; Wait
	// gives up on the pipe after this long.
	cmd.WaitDelay = 5 * time.Second
	if err := cmd.Start(); err != nil {
		return 0, err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	var err error
	select {
	case err = <-done:
	case <-ctx.Done():
		_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		<-done
		return peakRSS(cmd), ctx.Err()
	}
	// Whatever the indexer left running in its group goes too.
	_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	if errors.Is(err, exec.ErrWaitDelay) {
		err = nil // the indexer exited; only a leftover descendant held the pipe
	}
	if tolerate && err != nil {
		// Only javac's "compile errors" exit (1) is tolerated: a kill, an out-of-memory or an
		// abnormal exit means some sources were never analysed.
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() == 1 {
			err = nil
		}
		tolerate = false
	}
	if err != nil && !tolerate {
		return peakRSS(cmd), err
	}
	return peakRSS(cmd), nil
}

func peakRSS(cmd *exec.Cmd) int64 {
	if cmd.ProcessState == nil {
		return 0
	}
	ru, ok := cmd.ProcessState.SysUsage().(*syscall.Rusage)
	if !ok {
		return 0
	}
	if runtime.GOOS == "darwin" {
		return int64(ru.Maxrss) // bytes
	}
	return int64(ru.Maxrss) * 1024 // kilobytes on Linux (int32 on 32-bit platforms)
}
