package reconcile

import "testing"

func TestDuplicatePlainSubfolders(t *testing.T) {
	w := newWorld().rd("main", "root", "docs", 1).rd("dup", "root", "docs", 2).
		rd("dest", "main", "photos", 3).rd("src", "dup", "photos", 4).
		rf("a", "dest", "a.jpg", "a", 1, 5).rf("b", "src", "b.jpg", "b", 1, 6)
	// A failed move leaves the same snapshot. Neither pass may trash an ancestor.
	for i := 0; i < 2; i++ {
		p := w.plan(t)
		eq(t, "merge children", summary(p), "move_remote docs/photos/b.jpg", "create_local_dir docs", "create_local_dir docs/photos", "download docs/photos/a.jpg")
		if o := opOf(t, p, MoveRemote); o.ParentRemoteID != "dest" || o.RemoteID != "b" {
			t.Fatalf("wrong merge target %+v", o)
		}
	}
	w.remote[5].ParentID = "dest"
	p := w.plan(t)
	eq(t, "empty child only", summary(p), "create_local_dir docs", "create_local_dir docs/photos", "download docs/photos/a.jpg", "download docs/photos/b.jpg", "trash_remote docs/photos")
	if o := opOf(t, p, TrashRemote); o.RemoteID != "src" || !o.RequireEmpty {
		t.Fatalf("wrong cleanup %+v", o)
	}
}
