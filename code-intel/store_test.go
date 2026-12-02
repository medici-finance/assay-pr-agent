package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestToolsetIDFollowsVersions(t *testing.T) {
	a, _ := NewToolset([]Tool{{"python", "scip-python", "0.6.8"}, {"go", "scip-go", "0.2.9"}})
	b, _ := NewToolset([]Tool{{"go", "scip-go", "0.2.9"}, {"python", "scip-python", "0.6.8"}})
	c, _ := NewToolset([]Tool{{"go", "scip-go", "0.2.10"}, {"python", "scip-python", "0.6.8"}})
	d, _ := NewToolset([]Tool{{"go", "scip-go", "0.2.9"}, {"python", "scip-python", "0.6.8"}}, "go1.28.0 worker2")
	if a.ID() != b.ID() || a.ID() == c.ID() || a.ID() == d.ID() {
		t.Fatalf("%s %s %s", a.ID(), b.ID(), c.ID())
	}
	for _, bad := range [][]Tool{{{"Py", "x", "1"}}, {{"go", "", "1"}}, {{"go", "x", "1"}, {"go", "y", "2"}}} {
		if _, err := NewToolset(bad); err == nil {
			t.Errorf("%v accepted", bad)
		}
	}
	// A head indexed by other indexer versions is another directory.
	s1, s2 := &Store{root: "/d", toolset: a}, &Store{root: "/d", toolset: c}
	if s1.HeadDir("r", sha1) == s2.HeadDir("r", sha1) {
		t.Fatal("toolset not in the head directory")
	}
}

func TestLoadRepos(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "repos.json")
	os.WriteFile(p, []byte(`{"repos":[{"name":"github.com/o/r","remote":"https://github.com/o/r.git"}]}`), 0o640)
	repos, err := LoadRepos(p)
	if err != nil || repos["github.com/o/r"].Remote != "https://github.com/o/r.git" {
		t.Fatalf("%v %v", repos, err)
	}
	for _, bad := range []string{`{"repos":[{"name":"a","checkout":"relative"}]}`, `{"repos":[{"name":"a","checkout":"/repos/r/current"}]}`,
		`{"repos":[{"name":"a","remote":"https://h/o/r"},{"name":"a","remote":"https://h/o/s"}]}`, `{"repos":[{"name":"","checkout":"/x"}]}`,
		`{"repos":[{"name":"a","checkout":"/x"},{"name":"a","checkout":"/y"}]}`, `{"repos":[{"name":"` + strings.Repeat("a", 300) + `","checkout":"/x"}]}`} {
		os.WriteFile(p, []byte(bad), 0o640)
		if _, err := LoadRepos(p); err == nil {
			t.Errorf("%s accepted", bad)
		}
	}
}

func TestQueueOrderAndJunk(t *testing.T) {
	store := testStore(t)
	other := strings.Repeat("a", 40)
	now := time.Now()
	store.Enqueue(repoName, other, 16, 1, now.Add(time.Second))
	store.Enqueue(repoName, sha1, 16, 1, now)
	os.WriteFile(filepath.Join(store.root, "queue", "junk.json"), []byte(`{"sha":"../../x"}`), 0o640)
	req, path, ok := store.Next()
	if !ok || req.SHA != sha1 {
		t.Fatalf("%+v", req)
	}
	os.Remove(path)
	if req, _, _ := store.Next(); req.SHA != other {
		t.Fatalf("%+v", req)
	}
	if _, err := os.Stat(filepath.Join(store.root, "queue", "junk.json")); err == nil {
		t.Fatal("junk left in the queue")
	}
	if st, _ := store.Status(repoName, strings.Repeat("d", 40)); st.State != StatusNotIndexed {
		t.Fatalf("%+v", st)
	}
}

func TestQueueFromAnotherToolset(t *testing.T) {
	old := testStore(t)
	ts, _ := NewToolset([]Tool{{"python", "scip-python", "0.7.0"}})
	cur := &Store{root: old.root, toolset: ts}
	other, ready := strings.Repeat("a", 40), strings.Repeat("b", 40)
	old.Enqueue(repoName, other, 8, 1, time.Now())
	old.Enqueue(repoName, ready, 8, 1, time.Now())
	// The current toolset already indexed one of them: that head must not be rebuilt.
	cur.WriteStatus(Status{Repo: repoName, SHA: ready, State: StateReady})
	req, _, ok := cur.Next()
	if !ok || req.SHA != other {
		t.Fatalf("%+v %v", req, ok)
	}
	if _, err := os.Stat(cur.queuePath(repoName, ready)); err == nil {
		t.Fatal("a head this toolset already indexed was queued again")
	}
	for _, sha := range []string{other, ready} {
		if _, err := os.Stat(old.queuePath(repoName, sha)); err == nil {
			t.Fatalf("stale entry %s left", sha[:4])
		}
	}
	if st, _ := cur.Status(repoName, ready); st.State != StateReady {
		t.Fatalf("%+v", st)
	}
}

func TestQueuedStatusWithoutEntryIsNotQueued(t *testing.T) {
	store := testStore(t)
	store.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateQueued, Attempts: 1})
	if st, _ := store.Status(repoName, sha1); st.State != StatusNotIndexed || st.Attempts != 1 {
		t.Fatalf("%+v", st)
	}
	store.Enqueue(repoName, sha1, 4, 1, time.Now())
	if st, _ := store.Status(repoName, sha1); st.State != StateQueued {
		t.Fatalf("%+v", st)
	}
}

func TestFilteredRunsAreStoredApart(t *testing.T) {
	full, _ := NewToolset([]Tool{{"python", "scip-python", "0.6.8"}, {"go", "scip-go", "0.2.9"}}, "rt")
	only, err := filteredToolset(full, "python")
	if both1, _ := filteredToolset(full, "go,python"); true {
		both2, _ := filteredToolset(full, " python, go,go")
		if both1.ID() != both2.ID() {
			t.Fatal("the language order changed the id")
		}
	}
	if _, err := filteredToolset(full, "cobol"); err == nil {
		t.Fatal("an unknown language was accepted")
	}
	if err != nil || only.ID() == full.ID() || len(only.Tools) != 1 {
		t.Fatalf("%+v %v", only, err)
	}
	a, b := &Store{root: "/d", toolset: full}, &Store{root: "/d", toolset: only}
	if a.HeadDir(repoName, sha1) == b.HeadDir(repoName, sha1) {
		t.Fatal("a python-only run would overwrite the full index")
	}
}

func TestRollbackKeepsAMovedRequest(t *testing.T) {
	a := testStore(t)
	tsB, _ := NewToolset([]Tool{{"python", "scip-python", "0.7.0"}})
	b := &Store{root: a.root, toolset: tsB}
	// A accepted the request and shut down mid-run: its status says queued, its entry remains.
	a.Enqueue(repoName, sha1, 8, 1, time.Now())
	a.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateQueued, Attempts: 0})
	// B starts, moves the entry to its own queue, and is rolled back before it runs it.
	if req, _, ok := b.Next(); !ok || req.SHA != sha1 {
		t.Fatalf("B: %+v %v", req, ok)
	}
	// A again: its stale "queued" status must not make it drop B's entry.
	req, _, ok := a.Next()
	if !ok || req.SHA != sha1 {
		t.Fatalf("A lost the request: %+v %v", req, ok)
	}
	if st, _ := a.Status(repoName, sha1); st.State != StateQueued {
		t.Fatalf("%+v", st)
	}
	// A head A already indexed is not moved back.
	a.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateReady})
	os.Remove(a.queuePath(repoName, sha1))
	b.Enqueue(repoName, sha1, 8, 1, time.Now())
	if _, _, ok := a.Next(); ok {
		t.Fatal("a ready head was queued again")
	}
}

func TestRequeueLeavesAFailedHeadToItsGates(t *testing.T) {
	a := testStore(t)
	tsB, _ := NewToolset([]Tool{{"python", "scip-python", "0.7.0"}})
	b := &Store{root: a.root, toolset: tsB}
	a.WriteStatus(Status{Repo: repoName, SHA: sha1, State: StateFailed, Attempts: maxAttempts, Error: "real reason"})
	b.Enqueue(repoName, sha1, 8, 1, time.Now())
	if _, _, ok := a.Next(); ok {
		t.Fatal("a failed head was queued past its retry gates")
	}
	if st, _ := a.Status(repoName, sha1); st.Error != "real reason" {
		t.Fatalf("%+v", st)
	}
}

func TestOneRepositoryCannotFillTheQueue(t *testing.T) {
	store := testStore(t)
	// Four repositories configured, a 16-entry queue: each may hold 4.
	for i := 0; i < 4; i++ {
		if err := store.Enqueue(repoName, strings.Repeat(string(rune('a'+i)), 40), 16, 4, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.Enqueue(repoName, strings.Repeat("f", 40), 16, 4, time.Now()); !errors.Is(err, errRepoQueueFull) {
		t.Fatalf("fifth entry for one repository: %v", err)
	}
	if err := store.Enqueue("github.com/o/other", sha1, 16, 4, time.Now()); err != nil {
		t.Fatalf("another repository: %v", err)
	}
	// With one repository configured, its share is the whole queue.
	one := testStore(t)
	for i := 0; i < 8; i++ {
		if err := one.Enqueue(repoName, strings.Repeat(string(rune('a'+i)), 40), 8, 1, time.Now()); err != nil {
			t.Fatalf("entry %d: %v", i, err)
		}
	}
}

func TestNextAlternatesRepositories(t *testing.T) {
	store := testStore(t)
	now := time.Now()
	store.Enqueue(repoName, strings.Repeat("a", 40), 16, 2, now)
	store.Enqueue(repoName, strings.Repeat("b", 40), 16, 2, now.Add(time.Second))
	store.Enqueue("github.com/o/other", strings.Repeat("c", 40), 16, 2, now.Add(2*time.Second))
	var order []string
	for {
		req, path, ok := store.Next()
		if !ok {
			break
		}
		order = append(order, req.SHA[:1])
		os.Remove(path)
	}
	if strings.Join(order, "") != "acb" {
		t.Fatalf("order %v: the other repository waited behind both", order)
	}
}

func TestUnknownFilteredLanguageIsRefused(t *testing.T) {
	full, _ := NewToolset([]Tool{{"python", "scip-python", "0.6.8"}, {"go", "scip-go", "0.2.9"}}, "rt")
	if _, err := filteredToolset(full, "python,rsut"); err == nil {
		t.Fatal("a misspelled language was accepted")
	}
}
