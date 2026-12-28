//go:build !windows

package service

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/tifuck/one.gy/client/internal/ignore"
)

func TestCreateReviewedIgnoreRules(t *testing.T) {
	rc, srv, _ := start(t)
	rc.ok("account.authorize", map[string]any{"server": srv.URL, "username": "carol", "password": "pw", "device_name": "PC"})
	root := t.TempDir()
	file := filepath.Join(root, ignore.FileName)
	cfg := map[string]any{"local_path": root, "remote_folder_id": srv.AddFolder(nil, "Work"), "schedule": map[string]any{"mode": "manual"}}
	params := map[string]any{"config": cfg}
	const current = "\ufeff-:secret\r\n"
	if err := os.WriteFile(file, []byte(current), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, expected := range []any{nil, "", "\ufeff-:public\r\n"} {
		params["expected_ignore_rules"] = expected
		for _, edited := range []bool{false, true} {
			delete(cfg, "ignore_rules")
			if edited {
				cfg["ignore_rules"] = "-:draft\n"
			}
			if _, e := rc.call("syncs.create", params); errCode(e) != "validation_failed" || !contains(errCodes(e), "ignore_rules_changed") {
				t.Fatalf("expected %q, edited %t: %v", expected, edited, e)
			}
			if got, err := os.ReadFile(file); err != nil || string(got) != current {
				t.Fatalf("rules overwritten: %q, %v", got, err)
			}
			if _, err := os.Lstat(filepath.Join(root, ".onegy", "sync.json")); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("failed create claimed the root: %v", err)
			}
		}
	}
	params["expected_ignore_rules"] = current
	cfg["ignore_rules"] = ""
	rc.ok("syncs.create", params)
	if got, err := os.ReadFile(file); err != nil || len(got) != 0 {
		t.Fatalf("approved replacement failed: %q, %v", got, err)
	}
}

func TestWriteRulesWithoutReview(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, ignore.FileName)
	for _, expected := range []string{ignore.DefaultRules(), "-:mine\r\n"} {
		if expected != ignore.DefaultRules() {
			if err := os.WriteFile(file, []byte(expected), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		if err := writeRules(root, nil); err != nil {
			t.Fatal(err)
		}
		if got, err := os.ReadFile(file); err != nil || string(got) != expected {
			t.Fatalf("CLI defaults: %q, %v", got, err)
		}
	}
	text := "-:override\n"
	if err := writeRules(root, &text); err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(file); err != nil || string(got) != text {
		t.Fatalf("CLI explicit rules: %q, %v", got, err)
	}
}
