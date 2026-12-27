package service

import (
	"context"
	"testing"

	"github.com/tifuck/one.gy/client/internal/account"
	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/exec"
	"github.com/tifuck/one.gy/client/internal/fakeserver"
	"github.com/tifuck/one.gy/client/internal/state"
	"github.com/zalando/go-keyring"
)

func TestActiveWorkIndependentOfDisplayState(t *testing.T) {
	ctx := context.Background()
	keyring.MockInit()
	srv := fakeserver.New(t, "alice", "pw")
	s, err := New(ctx, Options{StateDir: t.TempDir(), API: api.Options{Version: "0.1.0", Transport: srv.Client().Transport}})
	if err != nil {
		t.Fatal(err)
	}
	defer s.db.Close()
	check := func(display string, active bool) {
		t.Helper()
		if st := s.status(ctx); st["state"] != display || st["active_work"] != active {
			t.Fatalf("expected active_work=%t even behind a higher priority state, got %v", active, st)
		}
	}
	check("signed_out", false)
	s.acct.OnChange = nil
	if err := s.acct.Authorize(ctx, account.AuthorizeParams{Server: srv.URL, Username: "alice", Password: "pw", DeviceName: "PC"}); err != nil {
		t.Fatal(err)
	}
	if err := s.db.PutSync(ctx, &state.SyncRow{ID: "s1", Config: "{}", Paused: true, State: "paused"}); err != nil {
		t.Fatal(err)
	}
	check("paused", false)
	tr, run := s.pool.Begin(ctx, "", exec.Up, "example", 10, true, nil)
	check("paused", true)
	if err := tr.Start(run); err != nil {
		t.Fatal(err)
	}
	check("paused", true)
	if err := s.db.AddIssue(ctx, &state.IssueRow{SyncID: "s1", Kind: "conflict", Detail: "{}"}); err != nil {
		t.Fatal(err)
	}
	check("issues", true)
	s.pool.SetPaused("", exec.Up, true)
	check("issues", true)
	tr.Finish(nil)
	check("issues", false)
}
