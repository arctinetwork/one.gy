package reconcile

import "testing"

func TestMirrorTypeReplacementCountsWholeLocalTree(t *testing.T) {
	w := newWorld().ld("d", "D1").lf("d/a", "L1", "one").lf("d/b", "L2", "two").rf("u1", "root", "d", "file", 1, 1)
	w.cfg.Type, w.cfg.MassDeleteCount = "mirror", 2
	p := w.plan(t)
	eq(t, "held", summary(p))
	eq(t, "question", issueKinds(p), "mass_delete ")
	if len(p.Issues) != 1 || p.Issues[0].Detail["count"] != 3 {
		t.Fatalf("replacement must count folder and both children: %+v", p.Issues)
	}
	w.cfg.MassDeleteRemote = "apply"
	eq(t, "confirmed", summary(w.plan(t)), "delete_local d/a", "delete_local d/b", "delete_local d")
}

func TestMirrorDeletesChangedChildrenBeforeSyncedFolder(t *testing.T) {
	w := folderWorld().ld("d", "D1").lf("d/x.txt", "L1", "edited").lf("d/y.txt", "L2", "hy").lf("d/new", "L3", "new")
	w.cfg.Type = "mirror"
	eq(t, "children first", summary(w.plan(t)), "delete_local d/new", "delete_local d/x.txt", "delete_local d/y.txt", "delete_local d")
	w.cfg.MassDeleteCount = 3
	p := w.plan(t)
	if len(p.Ops) != 0 || len(p.Issues) != 1 || p.Issues[0].Detail["count"] != 4 {
		t.Fatalf("guard must cover the full set exactly once: %+v", p)
	}
	w.cfg.MassDeleteCount = 50
	w.stall = map[string]string{"d/new": "permission"}
	eq(t, "stalled child never recreates a mirror folder remotely", summary(w.plan(t)), "delete_local d/x.txt", "delete_local d/y.txt")
}

func TestAutomaticReplacementsRequireVersion(t *testing.T) {
	for _, typ := range []string{"two_way", "backup", "archive"} {
		w := newWorld().lf("a", "L", "local").rf("u", "root", "a", "remote", 2, 2)
		w.cfg.Type, w.cfg.Versioning, w.cfg.ConflictPolicy = typ, true, "prefer_local"
		check := func(label string, want bool) {
			t.Helper()
			o := opOf(t, w.plan(t), Upload)
			if o.RequireVersion != want || o.ContentVersion != 2 {
				t.Fatalf("%s %s: %+v", typ, label, o)
			}
		}
		check("new pair", true)
		w.cfg.Initial = "local_source"
		check("local source", true)
		w.bf("a", "u", "L", "base", 1)
		check("remote changed", true)
		w.base[0].RemoteContentVersion = 2
		check("only local changed", false)
	}
}

func TestReplacementCleanupDependsOnUpload(t *testing.T) {
	w := newWorld().lf("a", "L", "local").rf("u", "root", "a", "remote", 1, 1)
	w.cfg.Initial = "local_source"
	p := w.plan(t)
	u, d := opOf(t, p, Upload), opOf(t, p, TrashRemote)
	if u.RemoteID != "" || !d.AfterUpload || d.RemoteID != "u" || d.SHA256 != u.SHA256 || d.Path != u.Path {
		t.Fatalf("missing cleanup dependency: %+v", p.Ops)
	}
}
