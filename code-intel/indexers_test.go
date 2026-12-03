package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

func write(t *testing.T, root string, files ...string) {
	t.Helper()
	for _, f := range files {
		p := filepath.Join(root, f)
		os.MkdirAll(filepath.Dir(p), 0o750)
		if err := os.WriteFile(p, []byte("x"), 0o640); err != nil {
			t.Fatal(err)
		}
	}
}

func TestDetect(t *testing.T) {
	root := t.TempDir()
	write(t, root, "a.py", "web/app.ts", "node_modules/x/y.java", "svc/go.mod", "tools/desk/go.mod",
		"svc/testdata/mod/go.mod", "crates/Cargo.toml", "crates/inner/Cargo.toml", "other/Cargo.toml")
	units, err := Detect(context.Background(), root, nil, func(string) bool { return true })
	if err != nil {
		t.Fatal(err)
	}
	want := []Unit{{"python", "."}, {"typescript", "."}, {"go", "svc"}, {"go", "tools/desk"},
		{"rust", "crates"}, {"rust", "other"}}
	if !reflect.DeepEqual(units, want) {
		t.Fatalf("got %v", units)
	}
	units, _ = Detect(context.Background(), root, nil, func(l string) bool { return l == "go" })
	if len(units) != 2 {
		t.Fatalf("filter: %v", units)
	}
	if !strings.HasPrefix((Unit{"go", "tools/desk"}).OutputName(), "go-tools_desk-") || (Unit{"python", "."}).OutputName() != "python.scip" {
		t.Fatal("output names")
	}
	names := map[string]bool{}
	for _, d := range []string{"a/b", "a_b", "a.b"} {
		names[(Unit{"go", d}).OutputName()] = true
	}
	if len(names) != 3 {
		t.Fatalf("output names collide: %v", names)
	}
}

func envMap(env []string) map[string]string {
	m := map[string]string{}
	for _, e := range env {
		k, v, _ := strings.Cut(e, "=")
		m[k] = v
	}
	return m
}

var testTools = Tools{Node: "/opt/node/bin", ScipPython: "/opt/scip-python", ScipTS: "/opt/scip-typescript",
	ScipGo: "/opt/scip-go", GoRoot: "/opt/go", Java: "/opt/jdk", ScipJava: "/opt/scip-java.jar",
	ScipJavaPlugin: "/opt/scip-plugin.jar", RustAnalyzer: "/opt/rust-analyzer", Cargo: "/opt/rust/bin"}

func planFor(t *testing.T, lang, dir string, files ...string) ([]step, string) {
	t.Helper()
	steps, src, _ := planIn(t, lang, dir, files...)
	return steps, src
}

// planIn is planFor, and also returns the unit's work directory.
func planIn(t *testing.T, lang, dir string, files ...string) ([]step, string, string) {
	t.Helper()
	src, work := t.TempDir(), t.TempDir()
	write(t, src, files...)
	steps, err := plan(Unit{lang, dir}, testTools, Limits{Timeout: time.Minute, MemoryMB: 512, MaxJavaFiles: 10},
		"github.com/o/r", sha1, src, work, filepath.Join(work, "out.scip"))
	if err != nil {
		t.Fatal(err)
	}
	return steps, src, work
}

func TestPlansInheritNothing(t *testing.T) {
	t.Setenv("CODE_INTEL_SECRET", "leak")
	t.Setenv("GITHUB_TOKEN", "leak")
	allowed := map[string]bool{"HOME": true, "TMPDIR": true, "PATH": true, "LC_ALL": true, "NO_COLOR": true, "CI": true,
		"NODE_OPTIONS": true, "GOROOT": true, "GOTOOLCHAIN": true, "GOPROXY": true, "GOSUMDB": true, "GOFLAGS": true,
		"GOWORK": true, "GOENV": true, "CGO_ENABLED": true, "GOCACHE": true, "GOMODCACHE": true, "GOPATH": true,
		"JAVA_HOME": true, "CARGO_NET_OFFLINE": true, "CARGO_HOME": true, "RUSTC_WRAPPER": true,
		"CARGO_BUILD_RUSTC_WRAPPER": true, "CARGO_TARGET_DIR": true}
	for _, lang := range []string{"python", "typescript", "go", "java", "rust"} {
		steps, _ := planFor(t, lang, ".", "A.java", "Cargo.toml")
		for _, s := range steps {
			for k, v := range envMap(s.env) {
				if !allowed[k] || strings.Contains(v, "leak") {
					t.Errorf("%s: environment variable %s=%s", lang, k, v)
				}
			}
			// No interpreter or package manager is on any PATH but the runtime's own directory.
			if p := envMap(s.env)["PATH"]; strings.Contains(p, ":") {
				t.Errorf("%s: PATH %q", lang, p)
			}
		}
	}
}

func TestPythonPlanRunsNeitherPipNorGit(t *testing.T) {
	steps, src := planFor(t, "python", ".", "a.py")
	argv := steps[0].argv
	envFile := argv[slices.Index(argv, "--environment")+1]
	if b, _ := os.ReadFile(envFile); string(b) != "[]" {
		t.Fatalf("environment file %q", b)
	}
	if argv[slices.Index(argv, "--project-version")+1] != sha1 || argv[slices.Index(argv, "--cwd")+1] != src {
		t.Fatalf("%v", argv)
	}
	if envMap(steps[0].env)["PATH"] != testTools.Node {
		t.Fatal("PATH must hold only node")
	}
}

func TestGoPlanIsOffline(t *testing.T) {
	// GOWORK=off, GOPROXY=off and an empty module cache are relied on beyond isolation: with
	// them a module loads another module of the head only through its own go.mod or its
	// vendor tree, so a definition by name of the head's symbol may be only in a module whose
	// go.mod names its module, or that may be it (answerByModule).
	steps, _, work := planIn(t, "go", "svc", "svc/go.mod")
	env := envMap(steps[0].env)
	// The module cache is in the unit's work directory, which the worker makes fresh for each
	// unit and removes after it.
	if env["GOMODCACHE"] != filepath.Join(work, "gomodcache") {
		t.Errorf("GOMODCACHE=%q, work %q", env["GOMODCACHE"], work)
	}
	for k, v := range map[string]string{"GOPROXY": "off", "GOTOOLCHAIN": "local", "CGO_ENABLED": "0", "GOWORK": "off",
		"GOFLAGS": "-mod=mod"} {
		if env[k] != v {
			t.Errorf("%s=%q", k, env[k])
		}
	}
	if !strings.HasSuffix(steps[0].argv[slices.Index(steps[0].argv, "--module-root")+1], "/svc") {
		t.Fatalf("%v", steps[0].argv)
	}
}

func TestJavaPlanRunsNoProcessorOrBuildTool(t *testing.T) {
	steps, src := planFor(t, "java", ".", "src/A.java", "build.gradle", "pom.xml")
	if len(steps) != 2 {
		t.Fatalf("%v", steps)
	}
	javac := steps[0].argv
	if javac[0] != "!" || javac[1] != "/opt/jdk/bin/javac" || !slices.Contains(javac, "-proc:none") ||
		javac[slices.Index(javac, "-processorpath")+1] != "/opt/scip-plugin.jar" {
		t.Fatalf("javac %v", javac)
	}
	argfile := strings.TrimPrefix(javac[len(javac)-1], "@")
	b, _ := os.ReadFile(argfile)
	if string(b) != `"`+filepath.Join(src, "src", "A.java")+`"` {
		t.Fatalf("sources %s", b)
	}
	if steps[1].argv[0] != "/opt/jdk/bin/java" || !slices.Contains(steps[1].argv, "aggregate") || steps[1].dir != src {
		t.Fatalf("aggregate %v", steps[1])
	}
	for _, s := range steps {
		for _, a := range s.argv {
			if strings.Contains(a, "gradle") || strings.Contains(a, "mvn") {
				t.Fatalf("build tool in %v", s.argv)
			}
		}
	}
}

func TestRustPlanDisablesRepositoryCode(t *testing.T) {
	steps, src := planFor(t, "rust", ".", "Cargo.toml", "build.rs", ".cargo/config.toml", "sub/.cargo/config",
		"rust-toolchain.toml", "sub/rust-toolchain", "src/lib.rs", "rust-analyzer.toml", "sub/.rust-analyzer.toml", "rust-project.json", "sub/.rust-project.json")
	for _, gone := range []string{".cargo", "sub/.cargo", "rust-toolchain.toml", "sub/rust-toolchain", "rust-analyzer.toml",
		"sub/.rust-analyzer.toml", "rust-project.json", "sub/.rust-project.json"} {
		if _, err := os.Stat(filepath.Join(src, gone)); err == nil {
			t.Errorf("%s left in the snapshot", gone)
		}
	}
	if _, err := os.Stat(filepath.Join(src, "build.rs")); err != nil {
		t.Error("build.rs is source: it stays (it is not run)")
	}
	argv := steps[0].argv
	var cfg struct {
		Cargo struct {
			BuildScripts struct{ Enable bool } `json:"buildScripts"`
		} `json:"cargo"`
		ProcMacro struct{ Enable bool } `json:"procMacro"`
	}
	cfg.Cargo.BuildScripts.Enable, cfg.ProcMacro.Enable = true, true
	b, err := os.ReadFile(argv[slices.Index(argv, "--config-path")+1])
	if err != nil || json.Unmarshal(b, &cfg) != nil || cfg.Cargo.BuildScripts.Enable || cfg.ProcMacro.Enable {
		t.Fatalf("config %s", b)
	}
	if envMap(steps[0].env)["CARGO_NET_OFFLINE"] != "true" {
		t.Fatal("cargo not offline")
	}
}

func TestPythonSrcLayout(t *testing.T) {
	_, src := planFor(t, "python", ".", "src/pkg/__init__.py", "tests/test_a.py")
	if b, _ := os.ReadFile(filepath.Join(src, "pyrightconfig.json")); string(b) != `{"extraPaths": ["src"]}`+"\n" {
		t.Fatalf("%q", b)
	}
	for _, own := range [][]string{{"src/a.py", "pyrightconfig.json"}, {"src/a.py", "pyproject.toml"}} {
		src, work := t.TempDir(), t.TempDir()
		write(t, src, own...)
		if own[1] == "pyproject.toml" {
			os.WriteFile(filepath.Join(src, "pyproject.toml"), []byte("[tool.pyright]\nextraPaths = []\n"), 0o640)
		}
		if _, err := plan(Unit{"python", "."}, testTools, Limits{MemoryMB: 1}, "r", sha1, src, work, "o"); err != nil {
			t.Fatal(err)
		}
		if b, _ := os.ReadFile(filepath.Join(src, "pyrightconfig.json")); strings.Contains(string(b), "extraPaths") {
			t.Fatalf("%v: overrode the repository's own configuration", own)
		}
	}
}

func TestGoUsesAVendorTree(t *testing.T) {
	steps, _ := planFor(t, "go", "svc", "svc/go.mod", "svc/vendor/modules.txt")
	if envMap(steps[0].env)["GOFLAGS"] != "-mod=vendor" {
		t.Fatalf("%v", steps[0].env)
	}
}

func TestDetectsStubOnlyPython(t *testing.T) {
	root := t.TempDir()
	write(t, root, "types/api.pyi")
	if units, _ := Detect(context.Background(), root, nil, func(string) bool { return true }); len(units) != 1 || units[0].Language != "python" {
		t.Fatalf("%v", units)
	}
}

func TestVendoredCodeIsNoUnit(t *testing.T) {
	root := t.TempDir()
	write(t, root, "go.mod", "vendor/example.com/dep/go.mod", "third_party/rust/x/Cargo.toml", "crates/app/Cargo.toml")
	units, _ := Detect(context.Background(), root, nil, func(string) bool { return true })
	if !reflect.DeepEqual(units, []Unit{{"go", "."}, {"rust", "crates/app"}}) {
		t.Fatalf("%v", units)
	}
}

func TestWithGoFlag(t *testing.T) {
	s := step{env: []string{"A=1", "GOFLAGS=-mod=vendor"}}
	orig := s.env
	if !withGoFlag(&s, "-mod=vendor", "-mod=mod") || s.env[1] != "GOFLAGS=-mod=mod" || orig[1] != "GOFLAGS=-mod=vendor" {
		t.Fatalf("%v %v", s.env, orig)
	}
	if withGoFlag(&s, "-mod=vendor", "-mod=mod") {
		t.Fatal("replaced twice")
	}
}

func TestOnlyJavacCompileErrorsAreTolerated(t *testing.T) {
	for code, ok := range map[int]bool{0: true, 1: true, 3: false, 137: false} {
		_, err := run(context.Background(), step{argv: []string{"!", "/bin/sh", "-c", "exit " + strconv.Itoa(code)}},
			&limitedWriter{w: io.Discard})
		if (err == nil) != ok {
			t.Errorf("exit %d: %v", code, err)
		}
	}
}

func TestDependencyFolderNamesAreSkippedOnlyAtTheTop(t *testing.T) {
	src, work := t.TempDir(), t.TempDir()
	write(t, src, "src/main/java/com/shop/vendor/Vendor.java", "src/main/java/org/acme/build/B.java",
		"build/generated/G.java", "vendor/lib/L.java")
	steps, err := plan(Unit{"java", "."}, testTools, Limits{MemoryMB: 1, MaxJavaFiles: 10}, "r", sha1, src, work, "o")
	if err != nil {
		t.Fatal(err)
	}
	b, _ := os.ReadFile(strings.TrimPrefix(steps[0].argv[len(steps[0].argv)-1], "@"))
	for _, want := range []string{"com/shop/vendor/Vendor.java", "org/acme/build/B.java"} {
		if !strings.Contains(string(b), want) {
			t.Errorf("%s left out: %s", want, b)
		}
	}
	for _, gone := range []string{"build/generated", "vendor/lib"} {
		if strings.Contains(string(b), filepath.Join(src, gone)) {
			t.Errorf("%s included", gone)
		}
	}
}

func TestManyCargoManifests(t *testing.T) {
	root := t.TempDir()
	var files []string
	for i := 0; i < 2000; i++ {
		files = append(files, fmt.Sprintf("crates/c%04d/Cargo.toml", i))
	}
	write(t, root, files...)
	start := time.Now()
	var over []Unit
	units, err := Detect(context.Background(), root, &over, func(string) bool { return true })
	if err != nil || len(units) != maxModules || len(over) != 2000-maxModules {
		t.Fatalf("%d units, %d over, %v", len(units), len(over), err)
	}
	if time.Since(start) > 10*time.Second {
		t.Fatal("too slow")
	}
	// Under a workspace root they are one unit, however many; and "a-b" sorts after "a/..." without
	// being taken for nested in "a".
	root = t.TempDir()
	write(t, root, append(files, "crates/Cargo.toml", "a/Cargo.toml", "a/x/Cargo.toml", "a-b/Cargo.toml")...)
	units, err = Detect(context.Background(), root, nil, func(l string) bool { return l == "rust" })
	if err != nil || !reflect.DeepEqual(units, []Unit{{"rust", "a"}, {"rust", "a-b"}, {"rust", "crates"}}) {
		t.Fatalf("%v %v", units, err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := Detect(ctx, root, nil, func(string) bool { return true }); err == nil {
		t.Fatal("ignored a cancelled request")
	}
}

func TestRootWorkspaceComesFirst(t *testing.T) {
	root := t.TempDir()
	write(t, root, "Cargo.toml", "-macros/Cargo.toml", "+x/Cargo.toml")
	units, _ := Detect(context.Background(), root, nil, func(l string) bool { return l == "rust" })
	if !reflect.DeepEqual(units, []Unit{{"rust", "."}}) {
		t.Fatalf("%v", units)
	}
}

func TestJavaRefusesASpaceInTheScratchPath(t *testing.T) {
	src, work := filepath.Join(t.TempDir(), "my src"), t.TempDir()
	write(t, src, "A.java")
	if _, err := plan(Unit{"java", "."}, testTools, Limits{MemoryMB: 1, MaxJavaFiles: 10}, "r", sha1, src, work, "o"); err == nil {
		t.Fatal("accepted")
	}
}

func TestEachLanguageHasItsOwnModuleCap(t *testing.T) {
	root := t.TempDir()
	var files []string
	for i := 0; i < maxModules+5; i++ {
		files = append(files, fmt.Sprintf("g%03d/go.mod", i))
	}
	write(t, root, append(files, "Cargo.toml")...)
	var over []Unit
	units, err := Detect(context.Background(), root, &over, func(string) bool { return true })
	if err != nil || len(over) != 5 || units[len(units)-1] != (Unit{"rust", "."}) {
		t.Fatalf("%d units, over %v, %v", len(units), over, err)
	}
	if (Unit{"rust", "."}).Label() != "rust" || (Unit{"go", "a/b"}).Label() != "go:a/b" {
		t.Fatal("labels")
	}
}
