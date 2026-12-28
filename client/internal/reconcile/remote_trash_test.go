package reconcile

import (
	"crypto/sha256"
	"fmt"
	"testing"
)

func TestFolderTrashUsesPlannedDescendants(t *testing.T) {
	duplicate := newWorld().rd("1", "root", "docs", 1).rd("2", "root", "docs", 2)
	if o := opOf(t, duplicate.plan(t), TrashRemote); o.RemoteID != "2" || o.RemoteSubtree != "empty" {
		t.Fatalf("duplicate cleanup not restricted to empty folder: %+v", o)
	}
	w := newWorld().rd("1", "root", "docs", 0).rd("2", "1", "nested", 3).
		rf("old", "2", "old", "hash", 1, 4)
	w.cfg.Initial = "local_source"
	want := fmt.Sprintf("%x", sha256.Sum256([]byte("file:old:2:4\nfolder:2:1:3\n")))
	check := func() {
		t.Helper()
		o := opOf(t, w.plan(t), TrashRemote)
		if o.RemoteID != "1" || o.RemoteSeq != 0 || o.RemoteSubtree != want {
			t.Fatalf("recursive trash did not bind the planned subtree: %+v", o)
		}
	}
	check()
	w.bd("docs", "1", "d").bd("docs/nested", "2", "n").bf("docs/nested/old", "old", "f", "hash", 1)
	check()
}
