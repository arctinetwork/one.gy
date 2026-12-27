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

func TestScanPreservedMtime(t *testing.T) {
	ctx := context.Background()
	root := t.TempDir()
	db, err := state.Open(filepath.Join(t.TempDir(), "engine.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := db.PutSync(ctx, &state.SyncRow{ID: "s", LocalRoot: root, Type: "two_way", Config: "{}"}); err != nil {
		t.Fatal(err)
	}
	write(t, root, "a", "new")
	p := filepath.Join(root, "a")
	old := time.Now().Add(-time.Hour)
	if err := os.Chtimes(p, old, old); err != nil {
		t.Fatal(err)
	}
	in, err := localfs.Lstat(p)
	if err != nil {
		t.Fatal(err)
	}
	// Seed an older change time explicitly: a fast test can fit in one filesystem tick.
	for _, prior := range []string{"a", "before-rename"} {
		row := &state.LocalCacheRow{RelPath: prior, LocalFID: string(in.ID), Size: in.Size, MtimeNs: in.MtimeNs,
			CtimeNs: old.UnixNano(), PlainSHA256: sum("old"), HashedAt: time.Now().UTC().Format(time.RFC3339)}
		if err := db.SaveLocalCache(ctx, "s", []*state.LocalCacheRow{row}, nil); err != nil {
			t.Fatal(err)
		}
		tr, err := Run(ctx, Options{Root: root, FSKind: "ext4", DB: db, SyncID: "s", VerifyMoves: true})
		if err != nil || tr.Entries["a"] == nil || tr.Entries["a"].SHA256 != sum("new") {
			t.Fatalf("stale digest from %q: tree=%v err=%v", prior, tr, err)
		}
		if err := db.SaveLocalCache(ctx, "s", nil, []string{"a"}); err != nil {
			t.Fatal(err)
		}
	}
}
