package syncer

import (
	"context"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/internal/exec"
	"github.com/tifuck/one.gy/client/internal/ignore"
	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/reconcile"
	"github.com/tifuck/one.gy/client/internal/scan"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestInitialSourceNeverReappliedAfterBaseEmpties(t *testing.T) {
	ctx := context.Background()
	for _, strategy := range []string{"local_source", "remote_source"} {
		db, row := resilienceDB(t)
		for _, step := range []struct {
			hasBase bool
			want    string
		}{{false, strategy}, {true, ""}, {false, ""}} {
			got, err := initialStrategy(ctx, db, row, strategy, step.hasBase)
			if err != nil || got != step.want {
				t.Fatalf("%s, base=%v: got %q, %v", strategy, step.hasBase, got, err)
			}
		}
		if stored, err := db.GetSync(ctx, row.ID); err != nil || stored.Config != row.Config {
			t.Fatalf("user settings changed: %+v, %v", stored, err)
		}
	}
	db, row := resilienceDB(t)
	row.LastSyncedAt = "2026-01-01T00:00:00Z"
	if got, err := initialStrategy(ctx, db, row, "local_source", false); err != nil || got != "" {
		t.Fatalf("existing empty sync: got %q, %v", got, err)
	}
}

func decisionInput() *reconcile.Input {
	return &reconcile.Input{Config: reconcile.Config{Type: "two_way", ConflictPolicy: "ask", CaseSensitive: true, PropagateDeletes: true},
		Local: &scan.Tree{Rules: ignore.NewSet(), Entries: map[string]*scan.Entry{
			"a": {Kind: localfs.KindFile, ID: "local", SHA256: "here", Size: 4, MtimeNs: 1799999999999999999},
		}}}
}

func answer(t *testing.T, r *Runner, plan *reconcile.Plan, verb string) {
	t.Helper()
	ctx := context.Background()
	r.syncIssues(ctx, plan.Issues)
	open, err := r.env.Exec.DB.OpenIssues(ctx, r.ID)
	if err != nil || len(open) != 1 {
		t.Fatalf("open issues: %+v, %v", open, err)
	}
	if err := r.Resolve(ctx, open[0], verb, ""); err != nil {
		t.Fatal(err)
	}
}

func TestDecisionUsesMappedDuplicateAndRejectsStaleSnapshots(t *testing.T) {
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, row.ID)
	in := decisionInput()
	in.Local.Entries["a (2)"] = in.Local.Entries["a"]
	delete(in.Local.Entries, "a")
	in.Remote.Nodes = []reconcile.RemoteNode{
		{ID: "first", Kind: localfs.KindFile, Name: "a", NameOK: true, Seq: 1, ContentVersion: 1, SHA256: "one"},
		{ID: "second", Kind: localfs.KindFile, Name: "a", NameOK: true, Seq: 2, ContentVersion: 7, SHA256: "two"},
	}
	answer(t, r, reconcile.Reconcile(in), "keep_local")
	ops := decisionOps(in, r.actions)
	if len(ops) != 1 || ops[0].RemoteID != "second" || ops[0].ContentVersion != 7 || ops[0].Path != "a (2)" {
		t.Fatalf("wrong target: %+v", ops)
	}
	stale := func(why string) {
		t.Helper()
		if ops := decisionOps(in, r.actions); len(ops) != 0 {
			t.Fatalf("%s: stale answer planned %+v", why, ops)
		}
	}
	in.Remote.Nodes[1].ContentVersion++
	stale("remote version")
	in.Remote.Nodes[1].ContentVersion--
	in.Remote.Nodes[1].ID = "other"
	stale("replacement node")
	in.Remote.Nodes[1].ID = "second"
	in.Local.Entries["a (2)"].MtimeNs++
	stale("one nanosecond local change")
	in.Local.Entries["a (2)"].MtimeNs--
	in.Local.Entries["a (2)"].SHA256 = "edit"
	stale("local edit")
}

func TestMassAnswerBoundToSubtreeAndVersion(t *testing.T) {
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, row.ID)
	in := decisionInput()
	in.Config.Initial = "local_source"
	in.Remote.Nodes = []reconcile.RemoteNode{
		{ID: "dir", Kind: localfs.KindDir, Name: "d", NameOK: true, Seq: 1},
		{ID: "child", ParentID: "dir", Kind: localfs.KindFile, Name: "b", NameOK: true, ContentVersion: 1},
	}
	answer(t, r, r.approvedPlan(in), "keep_local")
	in.Remote.Nodes[1].ContentVersion++
	p := r.approvedPlan(in)
	if len(p.Issues) != 1 || len(p.Ops) != 1 || p.Ops[0].Kind != reconcile.Upload {
		t.Fatalf("old answer applied to new child: %+v", p)
	}
	answer(t, r, p, "keep_local")
	if p := r.approvedPlan(in); len(p.Issues) != 0 || len(p.Ops) != 2 || p.Ops[1].Kind != reconcile.TrashRemote {
		t.Fatalf("matching answer rejected: %+v", p)
	}
	if p := r.approvedPlan(in); len(p.Issues) != 1 {
		t.Fatal("answer was not single-use")
	}
}

func TestMassQuestionGetsNewIDForSameCountDifferentItems(t *testing.T) {
	ctx := context.Background()
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, row.ID)
	in := decisionInput()
	in.Config.Type = "mirror"
	question := func() *state.IssueRow {
		r.syncIssues(ctx, r.approvedPlan(in).Issues)
		open, err := db.OpenIssues(ctx, r.ID)
		if err != nil || len(open) != 1 {
			t.Fatalf("open: %+v, %v", open, err)
		}
		return open[0]
	}
	old := question()
	in.Local.Entries["b"] = in.Local.Entries["a"]
	delete(in.Local.Entries, "a")
	if question().ID == old.ID {
		t.Fatal("stale client could approve a different set")
	}
	if err := r.Resolve(ctx, old, "keep_remote", ""); err != ErrBadAction {
		t.Fatalf("stale question accepted: %v", err)
	}
}

func TestReplacementTrashWaitsForCommittedUpload(t *testing.T) {
	ctx := context.Background()
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, row.ID)
	in := decisionInput()
	in.Config.Initial = "local_source"
	in.Remote.Nodes = []reconcile.RemoteNode{{ID: "old", Name: "a", NameOK: true, Kind: localfs.KindFile, SHA256: "old"}}
	ops := reconcile.Reconcile(in).Ops
	if len(ops) != 2 || !ops[1].AfterUpload {
		t.Fatalf("replacement plan: %+v", ops)
	}
	r.holdUp = time.Now().Add(time.Hour)
	if run, _ := r.runnable(ops); len(run) != 0 {
		t.Fatalf("quota-deferred upload released trash: %+v", run)
	}
	// A retryable or superseded upload leaves no committed row. Exercise
	// the delete phase alone: it must not call an executor at all.
	if err := r.execute(ctx, nil, ops[1:], row.LocalRoot, true); err != nil {
		t.Fatal(err)
	}
}
