package service

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/tifuck/one.gy/client/internal/config"
	"github.com/tifuck/one.gy/client/internal/state"
)

func TestTimedPauseOnlyReleasesItsOwnRows(t *testing.T) {
	ctx := context.Background()
	opts := Options{StateDir: t.TempDir()}
	s, err := New(ctx, opts)
	if err != nil {
		t.Fatal(err)
	}
	defer s.db.Close()
	a := &state.Account{ServerURL: "https://example.org", DeviceID: "device1", SignedIn: true}
	if err := s.db.PutAccount(ctx, a); err != nil {
		t.Fatal(err)
	}
	add := func(id string, paused bool) {
		t.Helper()
		if err := s.db.PutSync(ctx, &state.SyncRow{ID: id, Paused: paused, Config: "{}", State: "up_to_date"}); err != nil {
			t.Fatal(err)
		}
	}
	run := func(prev, until int64, expected int) {
		t.Helper()
		p, err := json.Marshal(map[string]any{"server": "https://example.org", "device_id": "device1", "previous": prev, "until": until})
		if err != nil {
			t.Fatal(err)
		}
		result, err := s.timedPause(ctx, p)
		if err != nil || result.(map[string]int)["changed"] != expected {
			t.Fatalf("timed pause %d -> %d: got %v, %v; want %d changes", prev, until, result, err, expected)
		}
	}
	add("manual", true)
	add("running", false)
	add("changed", false)
	add("removed", false)
	add("claimed", false)
	run(0, 100, 4)
	if err := s.setPaused(ctx, "claimed", true); err != nil {
		t.Fatal(err)
	}
	run(100, 200, 3)
	run(100, 0, 0)
	if err := s.db.DeleteSync(ctx, "removed"); err != nil {
		t.Fatal(err)
	}
	for _, pause := range []bool{false, true} {
		if err := s.setPaused(ctx, "changed", pause); err != nil {
			t.Fatal(err)
		}
	}
	add("new", true)
	// Simulate a restart without loading a real account or probing a key store.
	if err := s.db.Close(); err != nil {
		t.Fatal(err)
	}
	s.db, err = state.Open(config.DBPath(opts.StateDir))
	if err != nil {
		t.Fatal(err)
	}
	defer s.db.Close()
	a.DeviceID = "device2"
	if err := s.db.PutAccount(ctx, a); err != nil {
		t.Fatal(err)
	}
	run(200, 0, 0)
	a.DeviceID = "device1"
	if err := s.db.PutAccount(ctx, a); err != nil {
		t.Fatal(err)
	}
	run(200, 0, 1)
	run(200, 0, 0)
	rows, err := s.db.ListSyncs(ctx)
	if err != nil || len(rows) != 5 {
		t.Fatalf("remaining rows: %v, %v", rows, err)
	}
	for _, row := range rows {
		if row.Paused != (row.ID != "running") {
			t.Fatalf("unexpected pause: %+v", row)
		}
	}
}
