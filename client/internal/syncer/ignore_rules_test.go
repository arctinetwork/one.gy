package syncer

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"github.com/tifuck/one.gy/client/internal/ignore"
)

func TestCreateIgnoreRulesRequiresReviewedFile(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, ignore.FileName)
	empty, draft := "", "-:draft\n"
	if err := CreateIgnoreRules(root, &draft, &empty); !errors.Is(err, ErrIgnoreRulesChanged) {
		t.Fatalf("missing treated as empty: %v", err)
	}
	if err := CreateIgnoreRules(root, &empty, nil); err != nil {
		t.Fatal(err)
	}
	if err := CreateIgnoreRules(root, &draft, nil); !errors.Is(err, ErrIgnoreRulesChanged) {
		t.Fatalf("empty treated as missing: %v", err)
	}
	if err := CreateIgnoreRules(root, nil, &empty); err != nil {
		t.Fatal(err)
	}
	if err := CreateIgnoreRules(root, &draft, &empty); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		if err := os.Rename(file, file+".real"); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(file+".real", file); err != nil {
			t.Fatal(err)
		}
		if err := CreateIgnoreRules(root, &empty, &draft); !errors.Is(err, ErrIgnoreRulesChanged) {
			t.Fatalf("followed symlink to matching rules: %v", err)
		}
		if _, err := os.Readlink(file); err != nil {
			t.Fatal(err)
		}
	}
	if got, err := os.ReadFile(file); err != nil || string(got) != draft {
		t.Fatalf("rules: %q, %v", got, err)
	}
	if left, err := os.ReadDir(filepath.Join(root, ".onegy", "tmp")); err != nil || len(left) != 0 {
		t.Fatalf("leftover drafts: %v, %v", left, err)
	}
}

func TestCreateIgnoreRulesSingleWinner(t *testing.T) {
	original := "-:0\n"
	for _, expected := range []*string{nil, &original} {
		root := t.TempDir()
		file := filepath.Join(root, ignore.FileName)
		if expected != nil {
			if err := os.WriteFile(file, []byte(original), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		start := make(chan struct{})
		results := make(chan string, 2)
		for _, draft := range []string{"-:1\n", "-:2\n"} {
			go func() {
				<-start
				if err := CreateIgnoreRules(root, &draft, expected); err != nil {
					results <- ""
					return
				}
				results <- draft
			}()
		}
		close(start)
		a, b := <-results, <-results
		if (a == "") == (b == "") {
			t.Fatalf("expected one successful save, got %q and %q", a, b)
		}
		if got, err := os.ReadFile(file); err != nil || string(got) != a+b {
			t.Fatalf("winning rules replaced: %q, %v", got, err)
		}
	}
}
