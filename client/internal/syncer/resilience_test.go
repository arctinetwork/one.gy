package syncer

import (
	"context"
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/exec"
	"github.com/tifuck/one.gy/client/internal/logx"
	"github.com/tifuck/one.gy/client/internal/reconcile"
	"github.com/tifuck/one.gy/client/internal/state"
)

func resilienceDB(t *testing.T) (*state.DB, *state.SyncRow) {
	t.Helper()
	db, err := state.Open(filepath.Join(t.TempDir(), "e.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	row := &state.SyncRow{ID: "s1", Name: "S", LocalRoot: t.TempDir(), Type: "two_way", Encryption: "e2ee", Config: "{}", State: "scanning", CreatedAt: "t"}
	if err := db.PutSync(context.Background(), row); err != nil {
		t.Fatal(err)
	}
	return db, row
}

func waitFor(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(10 * time.Second); !ok(); {
		if time.Now().After(end) {
			t.Fatal("timed out waiting for " + what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// runUntilCancel runs the runner and checks it keeps running until ctx ends.
func runUntilCancel(t *testing.T, r *Runner) (stop func()) {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		r.Run(ctx)
		close(done)
	}()
	return func() {
		select {
		case <-done:
			t.Fatal("the runner stopped on its own")
		default:
		}
		cancel()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Fatal("the runner did not stop")
		}
	}
}

func TestSyncProgressAndEditsStayIndependent(t *testing.T) {
	ctx := context.Background()
	db, edit := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, edit.ID)
	// The service read the config before a successful pass and a pause.
	r.setState(ctx, "up_to_date", true)
	paused, err := db.SetSyncPaused(ctx, r.ID, true)
	if err != nil || paused == nil || paused.LastSyncedAt == "" {
		t.Fatalf("paused row: %+v, %v", paused, err)
	}
	edit.Name, edit.Type, edit.Config = "Edited", "mirror", `{"propagate_deletes":false}`
	row, err := db.UpdateSyncConfig(ctx, edit)
	if err != nil || row == nil || !row.Paused || row.State != "paused" || row.LastSyncedAt != paused.LastSyncedAt {
		t.Fatalf("edit lost pause or progress: %+v, %v", row, err)
	}
	r.setState(ctx, "error", false) // late result from the interrupted pass
	row, err = db.GetSync(ctx, r.ID)
	if err != nil || row == nil || row.State != "paused" || !row.Paused {
		t.Fatalf("late result overrode pause: %+v, %v", row, err)
	}
	if _, err := db.SetSyncPaused(ctx, r.ID, false); err != nil {
		t.Fatal(err)
	}
	// Even writing the same config values would expose a read/write race.
	if _, err := db.Exec(`CREATE TRIGGER no_config_write BEFORE UPDATE OF name, type, config_json, paused ON sync
		BEGIN SELECT RAISE(ABORT, 'runner wrote service fields'); END`); err != nil {
		t.Fatal(err)
	}
	r.setState(ctx, "syncing", false)
	row, err = db.GetSync(ctx, r.ID)
	if err != nil || row == nil || row.Paused || row.State != "syncing" || row.LastSyncedAt != paused.LastSyncedAt ||
		row.Name != edit.Name || row.Type != edit.Type || row.Config != edit.Config {
		t.Fatalf("progress lost edit: %+v, %v", row, err)
	}
	if err := db.DeleteSync(ctx, r.ID); err != nil {
		t.Fatal(err)
	}
	r.setState(ctx, "up_to_date", true)
	if _, err := db.UpdateSyncConfig(ctx, edit); !errors.Is(err, sql.ErrNoRows) {
		t.Fatalf("edit after removal: %v", err)
	}
	if row, err := db.GetSync(ctx, r.ID); err != nil || row != nil {
		t.Fatalf("removed sync recreated: %+v, %v", row, err)
	}
}

func TestPassRetryDeadline(t *testing.T) {
	now := time.Date(2026, 1, 1, 10, 59, 45, 0, time.UTC)
	r := NewRunner(&Env{Settings: func() Settings { return Settings{} }}, "s1")
	cfg, _ := parseConfig(`{"schedule":{"mode":"live","interval_minutes":15,"window":{"from":"10:00","to":"11:00"}}}`)
	for _, mode := range []string{"live", "interval"} {
		cfg.Schedule.Mode = mode
		r.finishPass(now, cfg, api.ErrOffline)
		if run, wait := r.due(now.Add(10*time.Second), cfg, now); run || wait != 20*time.Second {
			t.Fatalf("%s: run %v, wait %v before deadline", mode, run, wait)
		}
		if run, _ := r.due(now.Add(30*time.Second), cfg, now); !run {
			t.Fatalf("%s: deadline did not cause retry", mode)
		}
	}
	cfg.Schedule.Mode = "window"
	if run, _ := r.due(now.Add(30*time.Second), cfg, now); run {
		t.Fatal("retry outside window")
	}
	cfg.Schedule.Mode = "manual"
	if run, _ := r.due(now.Add(30*time.Second), cfg, now); run {
		t.Fatal("automatic retry in manual mode")
	}
	cfg.Schedule.Mode = "live"
	r.nextRun = now.Add(4 * time.Second)
	r.finishPass(now, cfg, errors.New("failed"))
	if run, wait := r.due(now, cfg, now); run || wait != 4*time.Second {
		t.Fatalf("earlier op deadline lost: run %v, wait %v", run, wait)
	}
}

func TestPausedPassConsumesRetry(t *testing.T) {
	ctx := context.Background()
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}, Settings: func() Settings { return Settings{} }}, row.ID)
	cfg, _ := parseConfig(row.Config)
	now := time.Now()
	r.finishPass(now.Add(-time.Minute), cfg, api.ErrOffline)
	if _, err := db.SetSyncPaused(ctx, row.ID, true); err != nil {
		t.Fatal(err)
	}
	if err := r.Pass(ctx); err != nil || r.State() != "paused" {
		t.Fatalf("pass while paused: %v, state %q", err, r.State())
	}
	if run, wait := r.due(now, cfg, now); run || wait < time.Minute {
		t.Fatalf("retry still armed: run %v, wait %v", run, wait)
	}
}

// A sync row that cannot be read (SQLite busy, I/O error) does not end the
// runner silently: it shows the error and tries again.
func TestRunnerSurvivesUnreadableSync(t *testing.T) {
	db, _ := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}, Settings: func() Settings { return Settings{} }}, "s1")
	db.Close()
	stop := runUntilCancel(t, r)
	waitFor(t, "the error state", func() bool { return r.State() == "error" })
	if d, waiting, at := r.Detail(); !waiting || at.IsZero() || !strings.Contains(d, "Cannot read") {
		t.Fatalf("detail %q waiting %v at %v", d, waiting, at)
	}
	stop()
}

// A pass that panics ends only that pass: the sync goes to error with an
// issue and the runner backs off instead of the engine crashing.
func TestRunnerSurvivesPanickingPass(t *testing.T) {
	db, _ := resilienceDB(t)
	// No account: the pass dereferences it and panics.
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}, Settings: func() Settings { return Settings{} }}, "s1")
	stop := runUntilCancel(t, r)
	waitFor(t, "the sync_error issue", func() bool {
		open, _ := db.OpenIssues(context.Background(), "s1")
		return len(open) == 1 && open[0].Kind == "sync_error"
	})
	if r.State() != "error" {
		t.Fatalf("state %q", r.State())
	}
	_, _, at := r.Detail()
	if time.Until(at) < 10*time.Second {
		t.Fatalf("no backoff: retry at %v", at)
	}
	if run, _ := r.due(at, Config{}, time.Now()); !run {
		t.Fatal("panic retry not due at the end of the hold")
	}
	stop()
	if err := r.safePass(context.Background()); !errors.Is(err, logx.ErrPanic) {
		t.Fatalf("safePass: %v", err)
	}
}

func TestDebrisCleanupValidatesComponents(t *testing.T) {
	ctx := context.Background()
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, "s1")
	good := ".onegy/debris/2020-01-01-op-test/a..txt"
	invalid := ".onegy/debris/2020-01-01-op-test/../other"
	file := filepath.Join(row.LocalRoot, good)
	if err := os.MkdirAll(filepath.Dir(file), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := db.Tx(ctx, func(tx *sql.Tx) error {
		if err := state.AddDebris(tx, "s1", "a..txt", good, "deleted"); err != nil {
			return err
		}
		return state.AddDebris(tx, "s1", "other", invalid, "deleted")
	}); err != nil {
		t.Fatal(err)
	}
	r.cleanDebris(ctx, row, Config{DebrisDays: -1})
	if _, err := os.Stat(file); !os.IsNotExist(err) {
		t.Fatalf("expired file remains: %v", err)
	}
	if left, err := db.OldDebris(ctx, "s1", time.Now().Add(time.Hour)); err != nil || len(left) != 1 || left[0] != invalid {
		t.Fatalf("expected only invalid record, got %v, %v", left, err)
	}
}

// Debris whose delete fails keeps its record, so the next pass tries again.
func TestDebrisRetriedAfterFailedDelete(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows reports a path through a file as missing, so RemoveAll succeeds")
	}
	ctx := context.Background()
	db, row := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, "s1")
	day := filepath.Join(row.LocalRoot, ".onegy", "debris", "2020-01-01")
	os.MkdirAll(day, 0o700)
	blocker := filepath.Join(day, "blocker")
	os.WriteFile(blocker, []byte("x"), 0o600) // a file where the debris path expects a folder: RemoveAll fails
	db.Tx(ctx, func(tx *sql.Tx) error {
		return state.AddDebris(tx, "s1", "a/b", ".onegy/debris/2020-01-01/blocker/b", "deleted")
	})
	cfg := Config{DebrisDays: -1}
	r.cleanDebris(ctx, row, cfg)
	if left, _ := db.OldDebris(ctx, "s1", time.Now().Add(time.Hour)); len(left) != 1 {
		t.Fatalf("record of undeleted debris dropped: %v", left)
	}
	os.Remove(blocker)
	r.cleanDebris(ctx, row, cfg)
	if left, _ := db.OldDebris(ctx, "s1", time.Now().Add(time.Hour)); len(left) != 0 {
		t.Fatalf("record kept after the delete: %v", left)
	}
}

// keep_remote skips the E2EE downgrade guard only when it answers the
// downgrade issue, not for an ordinary conflict.
func TestKeepRemoteDowngradeOnlyForDowngradeIssue(t *testing.T) {
	ctx := context.Background()
	db, _ := resilienceDB(t)
	r := NewRunner(&Env{Exec: &exec.Env{DB: db}}, "s1")
	r.syncIssues(ctx, []reconcile.Issue{
		{Kind: "integrity", Path: "enc.txt", Message: reconcile.DowngradeMessage, Actions: []string{"keep_remote", "ignore"}},
		{Kind: "conflict", Path: "doc.txt", Message: "m", Actions: []string{"keep_both", "keep_remote", "keep_local", "ignore"}},
	})
	open, _ := db.OpenIssues(ctx, "s1")
	for _, o := range open {
		if err := r.Resolve(ctx, o, "keep_remote", ""); err != nil {
			t.Fatal(err)
		}
	}
	got := map[string]bool{}
	for _, a := range r.actions {
		got[a.path] = a.downgrade
	}
	if len(got) != 2 || !got["enc.txt"] || got["doc.txt"] {
		t.Fatalf("downgrade per path %v", got)
	}
}
