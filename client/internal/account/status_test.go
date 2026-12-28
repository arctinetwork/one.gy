package account

import (
	"context"
	"testing"
	"time"
)

func TestStatusReflectsRevocationDuringRefresh(t *testing.T) {
	ctx := context.Background()
	m, srv, _, _ := setup(t, false)
	if err := m.Authorize(ctx, AuthorizeParams{Server: srv.URL, Username: "alice", Password: password, DeviceName: "PC"}); err != nil {
		t.Fatal(err)
	}
	if st := m.Status(ctx); !st.SignedIn || st.Revoked || st.StorageLimit == 0 {
		t.Fatalf("before revocation: %+v", st)
	}
	srv.RevokeAll()
	m.mu.Lock()
	m.meAt = time.Time{}
	m.mu.Unlock()
	if st := m.Status(ctx); st != (Status{AppLocked: true, Revoked: true, Server: srv.URL, Username: "alice"}) {
		t.Fatalf("revoking /me returned stale status: %+v", st)
	}
}
