package exec

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/reconcile"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestDebrisJournalCrashGaps(t *testing.T) {
	for _, tc := range []struct {
		kind      reconcile.OpKind
		interrupt string
	}{
		{reconcile.DeleteLocal, ""}, {reconcile.DeleteLocal, "recreate"},
		{reconcile.Download, ""}, {reconcile.Download, "recreate"},
		{reconcile.Download, "lose-temp"}, {reconcile.Download, "edit-after-place"},
	} {
		t.Run(string(tc.kind)+"/"+tc.interrupt, func(t *testing.T) {
			ctx := context.Background()
			f := setup(t, "standard")
			x := f.exec("standard")
			o := reconcile.Op{Kind: tc.kind, EntryKind: localfs.KindFile, Path: "doc", Local: f.write("doc", []byte("old"))}
			if tc.kind == reconcile.Download {
				o.RemoteID = f.srv.AddFile(&f.rootID, o.Path, []byte("remote"))
				f.sync()
				n, err := f.db.GetNode(ctx, "file", o.RemoteID)
				if err != nil || n == nil {
					t.Fatalf("remote node %v: %v", n, err)
				}
				o.ContentVersion, o.PayloadChecksum = n.ContentVersion, n.PayloadChecksum
			}
			x.Crash = func(p string, _ reconcile.OpKind) bool { return p == state.OpStaged }
			if err := x.Execute(ctx, o); !errors.Is(err, ErrCrashed) {
				t.Fatalf("before move: %v", err)
			}
			ops, err := f.db.UnfinishedOps(ctx, x.s.ID)
			if err != nil || len(ops) != 1 {
				t.Fatalf("journal %v: %v", ops, err)
			}
			var rec record
			if err := json.Unmarshal([]byte(ops[0].Pre), &rec); err != nil || rec.Debris == "" || !rec.DebrisPending {
				t.Fatalf("missing intent: %+v: %v", rec, err)
			}
			if b, err := os.ReadFile(x.abs(o.Path)); err != nil || string(b) != "old" {
				t.Fatalf("source before move: %q %v", b, err)
			}
			x.Crash = func(p string, _ reconcile.OpKind) bool { return p == "debris-moved" }
			if err := x.Recover(ctx); !errors.Is(err, ErrCrashed) {
				t.Fatalf("after move: %v", err)
			}
			if b, err := os.ReadFile(x.abs(rec.Debris)); err != nil || string(b) != "old" {
				t.Fatalf("journaled destination: %q %v", b, err)
			}
			want, count := "remote", 1
			switch tc.interrupt {
			case "recreate":
				f.write(o.Path, []byte("new local"))
				want = "new local"
			case "lose-temp":
				if err := os.Remove(x.tmpPath(ops[0].ID, ".plain")); err != nil {
					t.Fatal(err)
				}
				want, count = "old", 0
			case "edit-after-place":
				x.Crash = func(p string, _ reconcile.OpKind) bool { return p == state.OpLocalDone }
				if err := x.Recover(ctx); !errors.Is(err, ErrCrashed) {
					t.Fatalf("after placement: %v", err)
				}
				f.write(o.Path, []byte("edit"))
				want = "edit"
			}
			x.Crash = nil
			for range 2 {
				if err := x.Recover(ctx); err != nil {
					t.Fatal(err)
				}
			}
			paths, err := f.db.OldDebris(ctx, x.s.ID, time.Now().Add(time.Hour))
			if err != nil || len(paths) != count || count == 1 && paths[0] != rec.Debris {
				t.Fatalf("retention records %v: %v", paths, err)
			}
			b, err := os.ReadFile(x.abs(o.Path))
			if tc.kind == reconcile.DeleteLocal && tc.interrupt == "" {
				if !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("deleted source: %q %v", b, err)
				}
			} else if err != nil || string(b) != want {
				t.Fatalf("source: %q %v, want %q", b, err, want)
			}
			if count == 1 {
				if b, err := os.ReadFile(x.abs(rec.Debris)); err != nil || string(b) != "old" {
					t.Fatalf("old file lost: %q %v", b, err)
				}
			}
		})
	}
}

func TestLegacyDeleteDebrisJournal(t *testing.T) {
	for _, moved := range []bool{false, true} {
		ctx := context.Background()
		f := setup(t, "standard")
		x := f.exec("standard")
		rec := record{Op: reconcile.Op{Kind: reconcile.DeleteLocal, Path: "doc", EntryKind: localfs.KindFile, Local: f.write("doc", []byte("old"))}}
		row := state.OpRow{SyncID: x.s.ID, RelPath: "doc", Kind: string(rec.Op.Kind)}
		if err := f.db.InsertOp(ctx, &row); err != nil {
			t.Fatal(err)
		}
		st := state.OpStaged
		if moved {
			st = state.OpLocalDone
			rec.Debris = ".onegy/debris/2025-01-01/doc"
			if err := os.MkdirAll(filepath.Dir(x.abs(rec.Debris)), 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.Rename(x.abs("doc"), x.abs(rec.Debris)); err != nil {
				t.Fatal(err)
			}
		}
		pre, err := json.Marshal(rec)
		if err != nil {
			t.Fatal(err)
		}
		if err := f.db.SetOpState(ctx, row.ID, st, string(pre)); err != nil {
			t.Fatal(err)
		}
		if err := x.Recover(ctx); err != nil {
			t.Fatal(err)
		}
		paths, err := f.db.OldDebris(ctx, x.s.ID, time.Now().Add(time.Hour))
		if err != nil || len(paths) != 1 || moved && paths[0] != rec.Debris {
			t.Fatalf("legacy record %v: %v", paths, err)
		}
		if b, err := os.ReadFile(x.abs(paths[0])); err != nil || string(b) != "old" {
			t.Fatalf("legacy data %q: %v", b, err)
		}
	}
}
