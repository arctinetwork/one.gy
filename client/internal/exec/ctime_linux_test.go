package exec

import (
	"context"
	"database/sql"
	"errors"
	"testing"

	"github.com/tifuck/one.gy/client/internal/reconcile"
	"github.com/tifuck/one.gy/client/internal/scan"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestDeleteRechecksCtime(t *testing.T) {
	f := setup(t, "standard")
	ctx := context.Background()
	f.write("a", []byte("new"))
	f.write("d/b", []byte("new"))
	tree, err := scan.Run(ctx, scan.Options{Root: f.root, FSKind: "ext4"})
	if err != nil {
		t.Fatal(err)
	}
	// Model a rewrite since the scan that changed neither size nor mtime.
	var base []*state.SyncedRow
	var cache []*state.LocalCacheRow
	for p, e := range tree.Entries {
		if e.SHA256 != "" {
			e.CtimeNs--
			e.SHA256 = sum([]byte("old"))
			cache = append(cache, &state.LocalCacheRow{RelPath: p, CtimeNs: e.CtimeNs, PlainSHA256: e.SHA256})
		}
		base = append(base, &state.SyncedRow{SyncID: "s1", RelPath: p, Kind: e.Kind.String(), RemoteID: p,
			Size: e.Size, MtimeNs: e.MtimeNs, PlainSHA256: e.SHA256})
	}
	if err := f.db.SaveLocalCache(ctx, "s1", cache, nil); err != nil {
		t.Fatal(err)
	}
	if err := f.db.Tx(ctx, func(tx *sql.Tx) error {
		for _, row := range base {
			if err := state.PutSynced(tx, row); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	plan := reconcile.Reconcile(&reconcile.Input{Config: reconcile.Config{Type: "two_way", PropagateDeletes: true,
		MassDeleteCount: 50, FSKind: "ext4"}, Local: tree, Base: base})
	if len(plan.Ops) != 2 {
		t.Fatalf("expected file and folder deletes: %+v", plan)
	}
	x := f.exec("standard")
	for _, op := range plan.Ops {
		if err := x.Execute(ctx, op); op.Kind != reconcile.DeleteLocal || !errors.Is(err, ErrSuperseded) {
			t.Errorf("stale delete %+v: %v", op, err)
		}
	}
}
