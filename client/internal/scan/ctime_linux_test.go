package scan

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestScanRestoredMtime(t *testing.T) {
	ctx := context.Background()
	root := t.TempDir()
	db, err := state.Open(filepath.Join(t.TempDir(), "e.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := db.PutSync(ctx, &state.SyncRow{ID: "s", LocalRoot: root, Type: "two_way"}); err != nil {
		t.Fatal(err)
	}
	old := time.Now().Add(-time.Hour)
	for _, name := range []string{"same", "moved"} {
		write(t, root, name, "new")
		p := filepath.Join(root, name)
		if err := os.Chtimes(p, old, old); err != nil {
			t.Fatal(err)
		}
		in, err := localfs.Lstat(p)
		if err != nil {
			t.Fatal(err)
		}
		// Seed the prior scan explicitly: only ctime distinguishes these versions.
		row := &state.LocalCacheRow{RelPath: name, LocalFID: string(in.ID), Size: in.Size, MtimeNs: in.MtimeNs,
			CtimeNs: in.CtimeNs - 1, PlainSHA256: sum("old"), HashedAt: time.Now().UTC().Format(time.RFC3339)}
		if name == "moved" {
			row.RelPath = "before"
		}
		if err := db.SaveLocalCache(ctx, "s", []*state.LocalCacheRow{row}, nil); err != nil {
			t.Fatal(err)
		}
	}
	tree, err := Run(ctx, Options{Root: root, FSKind: "ext4", DB: db, SyncID: "s"})
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"same", "moved"} {
		if e := tree.Entries[name]; e == nil || e.SHA256 != sum("new") || e.CtimeNs == 0 {
			t.Errorf("stale scan of %s: %+v", name, e)
		}
	}
}
