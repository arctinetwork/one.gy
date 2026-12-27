package state

import (
	"context"
	"database/sql"
	"errors"
	"path/filepath"
	"testing"
	"time"
)

func TestOldDebrisProtectsSharedBuckets(t *testing.T) {
	ctx := context.Background()
	db, err := Open(filepath.Join(t.TempDir(), "engine.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := db.PutSync(ctx, &SyncRow{ID: "s", Name: "S", LocalRoot: "/x", Type: "two_way", Encryption: "e2ee", Config: "{}", CreatedAt: "t"}); err != nil {
		t.Fatal(err)
	}
	if err := db.SetOpState(ctx, 123, OpStaged, "{}"); !errors.Is(err, sql.ErrNoRows) {
		t.Fatalf("missing journal row: %v", err)
	}
	cutoff := time.Date(2026, 11, 9, 10, 0, 0, 1, time.UTC)
	const base = ".onegy/debris/2026-11-09"
	for p, off := range map[string]time.Duration{
		base + "/dir":            -time.Hour,
		base + "/dir/child":      time.Hour,
		base + "-op-a/dir":       -time.Nanosecond,
		base + "-op-b/dir/child": 0,
	} {
		if _, err := db.ExecContext(ctx, `INSERT INTO debris(sync_id, rel_path, debris_path, at) VALUES ('s', 'dir', ?, ?)`, p, cutoff.Add(off).Format(time.RFC3339Nano)); err != nil {
			t.Fatal(err)
		}
	}
	old, err := db.OldDebris(ctx, "s", cutoff)
	if err != nil || len(old) != 1 || old[0] != base+"-op-a/dir" {
		t.Fatalf("unsafe to delete: %v %v", old, err)
	}
	old, err = db.OldDebris(ctx, "s", cutoff.Add(2*time.Hour))
	if err != nil || len(old) != 4 {
		t.Fatalf("expired debris: %v %v", old, err)
	}
}
