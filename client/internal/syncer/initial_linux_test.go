package syncer

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/tifuck/one.gy/client/internal/fakeserver"
)

func TestInitialSourceRunsOnce(t *testing.T) {
	for _, initial := range []string{"remote_source", "local_source"} {
		t.Run(initial, func(t *testing.T) {
			srv := fakeserver.New(t, "u", "pw")
			root := srv.AddFolder(nil, "Root")
			d := newDevice(t, srv, "D1", root, map[string]any{"initial": initial})
			pass := func() {
				t.Helper()
				if err := d.pass(); err != nil || d.run.State() != "up_to_date" {
					t.Fatalf("pass: %s, %v", d.run.State(), err)
				}
			}
			ctx := context.Background()
			stale, err := d.db.GetSync(ctx, d.syncID)
			if err != nil {
				t.Fatal(err)
			}
			pass() // both sides empty
			// A concurrent settings update must not undo completion.
			stale.Name = "renamed"
			if err := d.db.PutSync(ctx, stale); err != nil {
				t.Fatal(err)
			}
			for _, name := range []string{"first", "after-delete"} {
				d.restart()
				p := filepath.Join(d.root, name)
				if initial == "local_source" {
					srv.AddFile(&root, name, []byte("new"))
				} else if err := os.WriteFile(p, []byte("new"), 0o644); err != nil {
					t.Fatal(err)
				}
				pass()
				if readTree(d.root)[name] != "new" {
					t.Fatalf("missing local %s", name)
				}
				row, err := d.db.SyncedByPath(ctx, d.syncID, name)
				if err != nil || row == nil || row.RemoteID == "" {
					t.Fatalf("not synced: %+v %v", row, err)
				}
				if err := os.Remove(p); err != nil {
					t.Fatal(err)
				}
				pass()
				if rows, err := d.db.ListSynced(ctx, d.syncID); err != nil || len(rows) != 0 {
					t.Fatalf("not empty: %+v %v", rows, err)
				}
			}
		})
	}
}

func TestBlockedPassDoesNotInitialize(t *testing.T) {
	srv := fakeserver.New(t, "u", "pw")
	d := newDevice(t, srv, "D1", srv.AddFolder(nil, "Root"), map[string]any{"initial": "remote_source"})
	if err := os.WriteFile(filepath.Join(d.root, ".onegyignore"), []byte("invalid\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := d.pass(); err != nil {
		t.Fatal(err)
	}
	if row, err := d.db.GetSync(context.Background(), d.syncID); err != nil || row.LastSyncedAt != "" {
		t.Fatalf("blocked scan marked complete: %+v %v", row, err)
	}
}
