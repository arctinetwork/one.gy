package exec

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"testing"

	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/reconcile"
	"github.com/tifuck/one.gy/client/internal/scan"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestUnsyncedFolderDeleteReplay(t *testing.T) {
	ctx := context.Background()
	f := setup(t, "standard")
	x := f.exec("standard")
	plan := func(typ, initial string) []reconcile.Op {
		t.Helper()
		local, err := scan.Run(ctx, scan.Options{Root: f.root, FSKind: x.s.FSKind, CaseSensitive: true})
		if err != nil {
			t.Fatal(err)
		}
		cfg := reconcile.Config{Type: typ, Initial: initial, FSKind: x.s.FSKind, CaseSensitive: true, MassDeleteRemote: "apply"}
		return reconcile.Reconcile(&reconcile.Input{Config: cfg, Local: local}).Ops
	}

	f.write("d/sub/before", []byte("approved"))
	ops := plan("mirror", "merge")
	if len(ops) == 0 || ops[len(ops)-1].Path != "d" {
		t.Fatalf("expected folder last: %+v", ops)
	}
	for _, op := range ops[:len(ops)-1] {
		if err := x.Execute(ctx, op); err != nil {
			t.Fatal(err)
		}
	}
	folder := ops[len(ops)-1]
	x.Crash = func(point string, _ reconcile.OpKind) bool { return point == state.OpStaged }
	if err := x.Execute(ctx, folder); !errors.Is(err, ErrCrashed) {
		t.Fatalf("interrupt folder delete: %v", err)
	}
	f.write("d/after", []byte("added after crash"))
	x.Crash = nil
	if err := x.Recover(ctx); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(x.abs("d/after")); err != nil || string(data) != "added after crash" {
		t.Fatalf("new child moved during replay: %q %v", data, err)
	}
	if _, err := os.Stat(x.abs("d/sub")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("approved subtree not removed: %v", err)
	}
	if err := x.Execute(ctx, folder); !errors.Is(err, ErrSuperseded) {
		t.Fatalf("stale folder delete: %v", err)
	}

	// A fresh approval must still remove nonempty trees on remote-source imports.
	for _, op := range plan("two_way", "remote_source") {
		if err := x.Execute(ctx, op); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := os.Stat(x.abs("d")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("approved folder not removed: %v", err)
	}
}

func TestStagedReplacementVersionPolicy(t *testing.T) {
	for _, tc := range []struct {
		name      string
		policy    string
		resumable bool
		want      string
	}{
		{"legacy", "absent", false, "remote"},
		{"legacy-session", "absent", true, "remote"},
		{"missing-request-flag", "required", false, "remote"},
		{"current-edit", "current", false, "local"},
		{"current-session", "current", true, "local"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			f := setup(t, "standard")
			id := f.srv.AddFile(&f.rootID, "a.txt", []byte("remote"))
			f.sync()
			x := f.exec("standard")
			op := f.uploadOp("a.txt", []byte("local"))
			op.RemoteID, op.ContentVersion = id, 1
			if tc.resumable {
				f.srv.SmallUploadMax, f.srv.ChunkSize = 2, 2
				f.srv.Fault = func(method, path string) (int, bool) {
					if method == "PUT" {
						return -1, false
					}
					return 0, false
				}
				if err := x.Execute(ctx, op); !errors.Is(err, api.ErrOffline) {
					t.Fatalf("interrupt session: %v", err)
				}
				f.srv.Fault = nil
			} else {
				x.Crash = func(point string, _ reconcile.OpKind) bool { return point == state.OpStaged }
				if err := x.Execute(ctx, op); !errors.Is(err, ErrCrashed) {
					t.Fatalf("interrupt staged upload: %v", err)
				}
				x.Crash = nil
			}
			rows, err := f.db.UnfinishedOps(ctx, x.s.ID)
			if err != nil || len(rows) != 1 || rows[0].State != state.OpStaged {
				t.Fatalf("journal: %v %v", rows, err)
			}
			row := rows[0]
			if sess, err := f.db.GetUploadSession(ctx, row.ID); err != nil || (sess != nil) != tc.resumable {
				t.Fatalf("session: %+v %v", sess, err)
			}
			if tc.policy != "current" {
				var rec map[string]any
				if err := json.Unmarshal([]byte(row.Pre), &rec); err != nil {
					t.Fatal(err)
				}
				planned := rec["op"].(map[string]any)
				if tc.policy == "required" {
					planned["RequireVersion"] = true
				} else {
					delete(planned, "RequireVersion")
				}
				pre, err := json.Marshal(rec)
				if err != nil {
					t.Fatal(err)
				}
				if err := f.db.SetOpState(ctx, row.ID, row.State, string(pre)); err != nil {
					t.Fatal(err)
				}
			}
			if err := x.Recover(ctx); err != nil {
				t.Fatal(err)
			}
			if got := string(f.remoteFile(op.Path)); got != tc.want {
				t.Fatalf("remote content %q, want %q", got, tc.want)
			}
			if _, err := os.Stat(x.spoolDir(row.ID)); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("spool not cleaned: %v", err)
			}
			if sess, err := f.db.GetUploadSession(ctx, row.ID); err != nil || sess != nil {
				t.Fatalf("session not cleaned: %+v %v", sess, err)
			}
		})
	}
}
