package exec

import (
	"context"
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/reconcile"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestRequiredVersionOnOlderServer(t *testing.T) {
	f := setup(t, "standard")
	id := f.srv.AddFile(&f.rootID, "a.txt", []byte("remote"))
	f.sync()
	op := f.uploadOp("a.txt", []byte("local"))
	op.RemoteID, op.ContentVersion, op.RequireVersion = id, 1, true
	err := f.exec("standard").Execute(context.Background(), op)
	var issue *IssueError
	if !errors.As(err, &issue) || issue.Kind != "version_unavailable" {
		t.Fatalf("expected version protection, got %v", err)
	}
	if got := string(f.remoteFile("a.txt")); got != "remote" {
		t.Fatalf("conflicting file was replaced: %q", got)
	}
}

func TestMirrorRevertsOnlyEmptyReplacementDirectory(t *testing.T) {
	f := setup(t, "standard")
	ctx := context.Background()
	base := &state.SyncedRow{SyncID: "s1", RelPath: "d", Kind: "file", RemoteID: "old"}
	if err := f.db.Tx(ctx, func(tx *sql.Tx) error { return state.PutSynced(tx, base) }); err != nil {
		t.Fatal(err)
	}
	f.write("d/new", []byte("new"))
	dir := filepath.Join(f.root, "d")
	in, err := localfs.Lstat(dir)
	if err != nil {
		t.Fatal(err)
	}
	op := reconcile.Op{Kind: reconcile.DeleteLocal, Path: "d", EntryKind: localfs.KindDir,
		Local: &reconcile.Expect{Kind: localfs.KindDir, ID: in.ID}, Base: base}
	x := f.exec("standard")
	if err := x.Execute(ctx, op); !errors.Is(err, ErrSuperseded) {
		t.Fatalf("new child not protected: %v", err)
	}
	if err := os.Remove(filepath.Join(dir, "new")); err != nil {
		t.Fatal(err)
	}
	if err := x.Execute(ctx, op); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("empty directory was not removed: %v", err)
	}
}
