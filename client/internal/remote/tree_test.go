package remote

import (
	"context"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/e2ee"
	"github.com/tifuck/one.gy/client/internal/account"
	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/fakeserver"
	"github.com/tifuck/one.gy/client/internal/keystore"
	"github.com/tifuck/one.gy/client/internal/state"
	"github.com/zalando/go-keyring"
)

func setup(t *testing.T) (*Tree, *fakeserver.Server, *state.DB) {
	t.Helper()
	keyring.MockInit()
	dir := t.TempDir()
	db, err := state.Open(filepath.Join(dir, "engine.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	srv := fakeserver.New(t, "bob", "pw")
	m := account.New(db, keystore.New(dir, false), api.Options{Version: "0.1.0", Transport: srv.Client().Transport})
	if err := m.Authorize(context.Background(), account.AuthorizeParams{Server: srv.URL, Username: "bob", Password: "pw", DeviceName: "T"}); err != nil {
		t.Fatal(err)
	}
	return New(db, m), srv, db
}

func names(l []map[string]any) []string {
	var out []string
	for _, v := range l {
		out = append(out, v["name"].(string))
	}
	return out
}

func TestListingPageByteBudget(t *testing.T) {
	// JSON escapes each '<' as six bytes. Both files together exceed 16 MiB.
	name := strings.Repeat("<", 1500000)
	files := []map[string]any{{"id": "a", "name": name}, {"id": "b", "name": name}}
	first := Listing{Files: files}
	first.page(0, 2)
	if len(first.Files) != 1 || first.Files[0]["id"] != "a" || first.NextOffset != 1 {
		t.Fatalf("first: %d files, offset %d", len(first.Files), first.NextOffset)
	}
	last := Listing{Files: files}
	last.page(first.NextOffset, 2)
	if len(last.Files) != 1 || last.Files[0]["id"] != "b" || last.NextOffset != 0 {
		t.Fatalf("last: %d files, offset %d", len(last.Files), last.NextOffset)
	}
}

func TestSnapshotChangesAndList(t *testing.T) {
	ctx := context.Background()
	tree, srv, db := setup(t)
	work := srv.AddFolder(nil, "Work")
	srv.AddFolder(nil, "archive")
	sub := srv.AddFolder(&work, "Sub")
	plain := make([]byte, 1000)
	fid := srv.AddFile(&work, "report.pdf", plain)
	gone := srv.AddFile(&work, "old.txt", []byte("x"))

	root, err := tree.List(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := names(root.Folders); len(got) != 2 || got[0] != "archive" || got[1] != "Work" {
		t.Fatalf("root folders %v", got)
	}
	l, err := tree.List(ctx, &work)
	if err != nil || l.Folder["name"] != "Work" || len(l.Folders) != 1 || len(l.Files) != 2 {
		t.Fatalf("work listing %+v %v", l, err)
	}
	if l.Files[1]["name"] != "report.pdf" || l.Files[1]["size_plain"] != int64(1000) {
		t.Fatalf("file view %+v", l.Files[1])
	}
	if p, _ := tree.Path(ctx, &sub); p != "/Work/Sub" {
		t.Fatalf("path %q", p)
	}

	// Incremental: trash one file, hard-delete another, add a folder.
	srv.Trash("file", fid)
	srv.Delete("file", gone)
	srv.AddFolder(&work, "New")
	if changed, err := tree.Sync(ctx); err != nil || !changed {
		t.Fatal(changed, err)
	}
	l, _ = tree.List(ctx, &work)
	if len(l.Files) != 0 || len(names(l.Folders)) != 2 {
		t.Fatalf("after changes %v %v", names(l.Folders), names(l.Files))
	}
	if n, _ := db.GetNode(ctx, "file", fid); n == nil || !n.IsTrashed {
		t.Fatal("trashed file should stay cached as trashed")
	}
	if n, _ := db.GetNode(ctx, "file", gone); n != nil {
		t.Fatal("tombstoned file still cached")
	}

	// Expired cursor: resnapshot (trashed nodes leave the cache).
	srv.AddFolder(nil, "Late")
	srv.ExpireCursors()
	srv.AddFolder(nil, "Later")
	if _, err := tree.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	root, _ = tree.List(ctx, nil)
	if len(root.Folders) != 4 {
		t.Fatalf("after resnapshot %v", names(root.Folders))
	}
	if n, _ := db.GetNode(ctx, "file", fid); n != nil {
		t.Fatal("snapshot should not contain trashed nodes")
	}
	fresh := srv.AddFolder(nil, "Fresh") // not polled yet: a miss pulls the feed
	if l, err := tree.List(ctx, &fresh); err != nil || l.Folder["name"] != "Fresh" {
		t.Fatalf("fresh folder %v %v", l, err)
	}
	if _, err := tree.List(ctx, ptr(9999)); !errors.Is(err, ErrNotFound) {
		t.Fatal(err)
	}
}

type feedKeys struct {
	Keys
	client *api.Client
}

func (k feedKeys) Client() (*api.Client, error) { return k.client, nil }

type feedStep struct {
	request string
	body    string // empty announces an oversized response without allocating it
}

type feedTransport struct {
	t     *testing.T
	steps []feedStep
}

func (f *feedTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if len(f.steps) == 0 {
		f.t.Fatalf("unexpected request %s", r.URL)
	}
	step := f.steps[0]
	f.steps = f.steps[1:]
	if r.URL.RequestURI() != "/apiv1/sync/"+step.request {
		f.t.Fatalf("request %s, want %s", r.URL, step.request)
	}
	length := int64(len(step.body))
	if length == 0 {
		length = (64 << 20) + 1
	}
	return &http.Response{StatusCode: 200, ContentLength: length, Body: io.NopCloser(strings.NewReader(step.body))}, nil
}

func feedTree(t *testing.T, steps []feedStep) *Tree {
	t.Helper()
	transport := &feedTransport{t, steps}
	t.Cleanup(func() {
		if len(transport.steps) != 0 {
			t.Errorf("missing request %s", transport.steps[0].request)
		}
	})
	c, err := api.New("https://example.invalid", api.Options{Transport: transport})
	if err != nil {
		t.Fatal(err)
	}
	c.SetToken("dev_test")
	db, err := state.Open(filepath.Join(t.TempDir(), "engine.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	if err := db.PutAccount(context.Background(), &state.Account{SignedIn: true, RemoteCursor: ptr(3)}); err != nil {
		t.Fatal(err)
	}
	return New(db, feedKeys{client: c})
}

func TestOversizedChangesResnapshot(t *testing.T) {
	ctx := context.Background()
	tree := feedTree(t, []feedStep{
		{"changes?cursor=3&limit=1000", ""},
		{"tree?limit=2000&root=0", `{"as_of_seq":9,"folders":[{"type":"folder","id":1}],"next_page_token":"p2"}`},
		{"tree?limit=2000&page_token=p2&root=0", ""},
		{"tree?limit=1000&page_token=p2&root=0", `{"as_of_seq":9,"folders":[{"type":"folder","id":2}]}`},
		{"changes?cursor=9&limit=1000", `{"changes":[{"type":"folder","id":3,"seq":10}],"next_cursor":10}`},
	})
	if changed, err := tree.Sync(ctx); err != nil || !changed {
		t.Fatalf("changed=%v err=%v", changed, err)
	}
	if cur, err := tree.Cursor(ctx); err != nil || cur == nil || *cur != 10 {
		t.Fatalf("cursor=%v err=%v", cur, err)
	}
	for _, id := range []string{"1", "2", "3"} {
		if n, err := tree.db.GetNode(ctx, "folder", id); err != nil || n == nil {
			t.Fatalf("missing folder %s: %v", id, err)
		}
	}
}

func TestChangeRecoveryBounds(t *testing.T) {
	ctx := context.Background()
	const changes = "changes?cursor=3&limit=1000"
	largeTree := []feedStep{{changes, ""}}
	for limit := 2000; limit > 0; limit /= 2 {
		largeTree = append(largeTree, feedStep{"tree?limit=" + strconv.Itoa(limit) + "&root=0", ""})
	}
	for _, tc := range []struct {
		name      string
		steps     []feedStep
		cursor    int64
		oversized bool
	}{
		{"malformed feed", []feedStep{{changes, `{"changes":[`}}, 3, false},
		{"oversized single node", largeTree, 3, true},
		{"oversized after snapshot", []feedStep{
			{changes, ""},
			{"tree?limit=2000&root=0", `{"as_of_seq":9}`},
			{"changes?cursor=9&limit=1000", ""},
		}, 9, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tree := feedTree(t, tc.steps)
			_, err := tree.Sync(ctx)
			if err == nil || errors.Is(err, api.ErrResponseTooLarge) != tc.oversized {
				t.Fatalf("unexpected error %v", err)
			}
			if cur, err := tree.Cursor(ctx); err != nil || cur == nil || *cur != tc.cursor {
				t.Fatalf("cursor=%v err=%v", cur, err)
			}
		})
	}
}

func TestCreateFolder(t *testing.T) {
	ctx := context.Background()
	tree, srv, _ := setup(t)
	parent := srv.AddFolder(nil, "Photos")
	v, err := tree.CreateFolder(ctx, &parent, "2026 – summer", true)
	if err != nil {
		t.Fatal(err)
	}
	if v["name"] != "2026 – summer" || v["is_e2e"] != true || *(v["parent_id"].(*int64)) != parent {
		t.Fatalf("view %+v", v)
	}
	// The server only ever saw ciphertext, decryptable with the master key.
	tree.ResetKeys()
	l, _ := tree.List(ctx, &parent)
	if len(l.Folders) != 1 || l.Folders[0]["name"] != "2026 – summer" {
		t.Fatalf("listing %+v", l.Folders)
	}
	for _, bad := range []string{"", "  ", "a/b", "..", string(make([]byte, 300))} {
		if _, err := tree.CreateFolder(ctx, nil, bad, true); err == nil {
			t.Errorf("accepted name %q", bad)
		}
	}
	if _, err := tree.CreateFolder(ctx, ptr(9999), "x", true); !errors.Is(err, ErrNotFound) {
		t.Fatal(err)
	}
	std, err := tree.CreateFolder(ctx, nil, "Plain", false)
	if err != nil || std["is_e2e"] != false || std["name"] != "Plain" {
		t.Fatal(std, err)
	}
}

func TestPlainSize(t *testing.T) {
	for _, n := range []int{0, 1, e2ee.ChunkSize, e2ee.ChunkSize + 1, 3*e2ee.ChunkSize + 5} {
		chunks := (n + e2ee.ChunkSize - 1) / e2ee.ChunkSize
		if chunks == 0 {
			chunks = 1
		}
		cipher := int64(e2ee.HeaderSize + n + 20*chunks)
		if got := PlainSize(cipher); got != int64(n) {
			t.Errorf("PlainSize(%d) = %d, want %d", cipher, got, n)
		}
	}
}

func TestPollerAppliesAndNudges(t *testing.T) {
	tree, srv, _ := setup(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	applied := make(chan struct{}, 10)
	p := NewPoller(tree)
	p.OnApplied = func() { applied <- struct{}{} }
	go p.Run(ctx)
	wait := func() {
		select {
		case <-applied:
		case <-time.After(5 * time.Second):
			t.Fatal("poller did not apply changes")
		}
	}
	wait() // first snapshot
	srv.AddFolder(nil, "Fresh")
	p.Nudge()
	wait()
	if got := interval(0); got != 5*time.Second || interval(10*time.Minute) != 30*time.Second || interval(time.Hour) != 120*time.Second {
		t.Fatal("cadence")
	}
	for i := 0; i < 100; i++ {
		if d := jitter(10 * time.Second); d < 8*time.Second || d > 12*time.Second {
			t.Fatal("jitter out of range", d)
		}
	}
}

func ptr(v int64) *int64 { return &v }

// A server whose page tokens go round in a cycle fails the snapshot instead
// of paging forever.
func TestSnapshotPageTokenCycle(t *testing.T) {
	tree, srv, _ := setup(t)
	srv.TreePageToken = func(requested string) string {
		if requested == "a" {
			return "b"
		}
		return "a" // "" -> a -> b -> a ...
	}
	done := make(chan error, 1)
	go func() {
		_, err := tree.Sync(context.Background())
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("snapshot with cycling page tokens succeeded")
		}
	case <-time.After(10 * time.Second):
		t.Fatal("snapshot pages forever")
	}
}

// Only changes the key tree does not cover yet call for a Backfill; the
// echo of the Backfill's own writes does not.
func TestWrapsDue(t *testing.T) {
	ctx := context.Background()
	tree, srv, _ := setup(t)
	work := srv.AddFolder(nil, "Work")
	srv.AddFile(&work, "a.txt", []byte("a"))
	if _, err := tree.Sync(ctx); err != nil || !tree.WrapsDue() {
		t.Fatalf("snapshot: due %v %v", tree.WrapsDue(), err)
	}
	if n, err := tree.Backfill(ctx, []*int64{nil}); err != nil || n == 0 || tree.WrapsDue() {
		t.Fatalf("backfill %d %v due %v", n, err, tree.WrapsDue())
	}
	if _, err := tree.Sync(ctx); err != nil || tree.WrapsDue() {
		t.Fatalf("the backfill's own writes made it due again: %v", err)
	}
	srv.AddFile(&work, "b.txt", []byte("b")) // website upload: no tree wrap
	if _, err := tree.Sync(ctx); err != nil || !tree.WrapsDue() {
		t.Fatalf("website file: due %v %v", tree.WrapsDue(), err)
	}
	if n, err := tree.Backfill(ctx, []*int64{nil}); err != nil || n != 1 {
		t.Fatalf("second backfill %d %v", n, err)
	}
	if _, err := tree.FolderKey(ctx, work); err != nil {
		t.Fatal(err)
	}
}
