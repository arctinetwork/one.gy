package exec

import (
	"context"
	"errors"
	"testing"

	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/reconcile"
)

func TestFolderTrashGuardsReplay(t *testing.T) {
	ctx := context.Background()
	f := setup(t, "standard")
	x := f.exec("standard")
	id := f.srv.AddFolder(&f.rootID, "docs")
	folder := f.srv.Folder(id)
	op := reconcile.Op{Kind: reconcile.TrashRemote, Path: "docs", EntryKind: localfs.KindDir,
		RemoteID: folder.IDString(), RemoteSeq: folder.Seq, RemoteSubtree: "empty"}
	child := f.srv.AddFolder(&id, "nested")
	if err := x.Execute(ctx, op); !errors.Is(err, ErrSuperseded) {
		t.Fatalf("duplicate gained a child: %v", err)
	}
	var subtree api.Subtree
	n := f.srv.Folder(child)
	subtree.Add("folder", n.IDString(), folder.IDString(), n.Seq)
	op.RemoteSubtree = subtree.Guard()
	x.Crash = func(point string, _ reconcile.OpKind) bool { return point == "staged" }
	if err := x.Execute(ctx, op); !errors.Is(err, ErrCrashed) {
		t.Fatal(err)
	}
	f.srv.AddFile(&child, "new", []byte("after crash"))
	f.sync() // even a newer cache cannot authorize a broader delete on replay
	if err := f.exec("standard").Recover(ctx); err != nil {
		t.Fatal(err)
	}
	if f.srv.Folder(id).IsTrashed || string(f.remoteFile("docs/nested/new")) != "after crash" {
		t.Fatal("replay trashed a new child")
	}
	if got := f.srv.Requests["POST /apiv1/sync/folders/"+folder.IDString()+"/trash-checked"]; got != 2 {
		t.Fatalf("checked requests: %d", got)
	}
}

func TestFolderTrashRequiresSupportAndSnapshot(t *testing.T) {
	ctx := context.Background()
	f := setup(t, "standard")
	x := f.exec("standard")
	id := f.srv.AddFolder(&f.rootID, "docs")
	folder := f.srv.Folder(id)
	op := reconcile.Op{Kind: reconcile.TrashRemote, Path: "docs", EntryKind: localfs.KindDir,
		RemoteID: folder.IDString(), RemoteSeq: folder.Seq}
	if err := x.Execute(ctx, op); !errors.Is(err, ErrSuperseded) {
		t.Fatalf("missing legacy snapshot: %v", err)
	}
	child := f.srv.AddFolder(&id, "nested")
	n := f.srv.Folder(child)
	var subtree api.Subtree
	subtree.Add("folder", n.IDString(), folder.IDString(), n.Seq)
	op.RemoteSubtree = subtree.Guard()
	caps := f.env.Caps
	f.env.Caps = func(context.Context) (*api.Capabilities, error) { return &api.Capabilities{}, nil }
	var issue *IssueError
	if err := x.Execute(ctx, op); !errors.As(err, &issue) || f.srv.Folder(id).IsTrashed {
		t.Fatalf("old server: %v", err)
	}
	f.env.Caps = caps
	f.srv.AddFolder(&f.rootID, "unrelated")
	if err := x.Execute(ctx, op); err != nil || !f.srv.Folder(child).IsTrashed {
		t.Fatalf("unchanged subtree: %v", err)
	}
}
