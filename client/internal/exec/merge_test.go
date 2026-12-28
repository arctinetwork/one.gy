package exec

import (
	"context"
	"errors"
	"strconv"
	"testing"

	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/reconcile"
)

func TestDuplicateGainedChildAfterScan(t *testing.T) {
	f := setup(t, "standard")
	dup := f.srv.AddFolder(&f.rootID, "docs")
	f.sync()
	f.srv.AddFile(&dup, "new.txt", []byte("new")) // absent from the device's cache
	op := reconcile.Op{Kind: reconcile.TrashRemote, Path: "docs", EntryKind: localfs.KindDir, RequireEmpty: true,
		RemoteID: strconv.FormatInt(dup, 10), RemoteSeq: f.srv.Folder(dup).Seq, RemoteSubtree: "empty"}
	if err := f.exec("standard").Execute(context.Background(), op); !errors.Is(err, ErrSuperseded) {
		t.Fatalf("non-empty duplicate: %v", err)
	}
}

func TestRecoverRechecksEmptyDuplicate(t *testing.T) {
	f := setup(t, "standard")
	ctx := context.Background()
	dup := f.srv.AddFolder(&f.rootID, "docs")
	f.sync()
	x := f.exec("standard")
	x.Crash = func(point string, _ reconcile.OpKind) bool { return point == "staged" }
	op := reconcile.Op{Kind: reconcile.TrashRemote, Path: "docs", EntryKind: localfs.KindDir, RequireEmpty: true,
		RemoteID: strconv.FormatInt(dup, 10), RemoteSeq: f.srv.Folder(dup).Seq, RemoteSubtree: "empty"}
	if err := x.Execute(ctx, op); !errors.Is(err, ErrCrashed) {
		t.Fatalf("expected crash: %v", err)
	}
	f.srv.AddFile(&dup, "new.txt", []byte("new"))
	f.sync()
	x.Crash = nil
	if err := x.Recover(ctx); err != nil {
		t.Fatal(err)
	}
	if b := f.remoteFile("docs/new.txt"); string(b) != "new" {
		t.Fatalf("new child lost: %q", b)
	}
}
