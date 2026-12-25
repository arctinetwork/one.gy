package resumable

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/tifuck/one.gy/client/e2ee"
	"github.com/tifuck/one.gy/client/internal/api"
)

type silent struct{}

func (silent) Checked(int64)                             {}
func (silent) Sending(context.Context, int64, int) error { return nil }
func (silent) Sent(int64)                                {}
func (silent) Finishing()                                {}
func (silent) Alive()                                    {}

// memServer keeps the sealed parts; before runs ahead of each stored part.
type memServer struct {
	parts  map[int][]byte
	before func(i int) error
}

func (m *memServer) Open(context.Context, *Record) (*api.Session, error) {
	got := []int{}
	for i := range m.parts {
		got = append(got, i)
	}
	return &api.Session{SessionID: "s", State: api.SessionOpen, PartsReceived: got}, nil
}

func (m *memServer) Put(_ context.Context, _ string, i int, part []byte, _ string) error {
	if m.before != nil {
		if err := m.before(i); err != nil {
			return err
		}
	}
	m.parts[i] = bytes.Clone(part)
	return nil
}

func (m *memServer) Complete(context.Context, string, string) (*api.Session, error) {
	return &api.Session{SessionID: "s", State: api.SessionCommitted, Result: &api.GuestResult{}}, nil
}

func (m *memServer) Status(ctx context.Context, _ string) (*api.Session, error) {
	return m.Complete(ctx, "", "")
}

func source(t *testing.T, seed string) (path string, f *os.File) {
	t.Helper()
	path = filepath.Join(t.TempDir(), "f")
	if err := os.WriteFile(path, bytes.Repeat([]byte(seed), e2ee.ChunkSize/len(seed)+100), 0o600); err != nil {
		t.Fatal(err)
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	return path, f
}

func record(t *testing.T, path string) *Record {
	t.Helper()
	fi, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	r, err := NewRecord("o", path, fi.Size(), fi.ModTime().UnixNano(), "u")
	if err != nil {
		t.Fatal(err)
	}
	return r
}

// The digest of a part is on disk before the part is sealed, says nothing
// without the file key, and other plaintext is refused before it is sealed.
func TestDigestBeforeSealing(t *testing.T) {
	key, _ := e2ee.RandomBytes(e2ee.KeySize)
	dir := t.TempDir()
	path, f := source(t, "abcd")
	s, err := Open(dir, "k", "x")
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	s.Rec = record(t, path)
	cut := errors.New("cut")
	srv := &memServer{parts: map[int][]byte{}, before: func(i int) error {
		var onDisk Record
		b, _ := os.ReadFile(s.path)
		json.Unmarshal(b, &onDisk)
		if len(onDisk.Digests) != i+1 {
			t.Errorf("part %d is out with %d digests stored", i, len(onDisk.Digests))
		}
		if i == 1 {
			return cut
		}
		return nil
	}}
	if _, _, err := s.Upload(context.Background(), f, key, srv, silent{}); !errors.Is(err, cut) {
		t.Fatal(err)
	}
	b, _ := os.ReadFile(s.path)
	if strings.Contains(string(b), hex.EncodeToString(key)) || strings.Contains(string(b), e2ee.EncodeBase64(key)) {
		t.Fatal("file key at rest")
	}
	otherKey, _ := e2ee.RandomBytes(e2ee.KeySize)
	d1, _ := newDigester(key)
	d2, _ := newDigester(otherKey)
	if d1.part(0, []byte("x")) == d2.part(0, []byte("x")) || d1.part(0, []byte("x")) == d1.part(1, []byte("x")) {
		t.Fatal("digest not bound to key and part")
	}

	// A record that cannot be stored: nothing is sealed.
	good := s.path
	s.path = filepath.Join(dir, "gone", "r.json")
	if err := s.BindPart(key, len(s.Rec.Digests), []byte("next")); err == nil {
		t.Fatal("bound without a stored digest")
	}
	s.path, s.Rec.Digests = good, s.Rec.Digests[:2]

	// Same size and time, other bytes: refused, nothing sent.
	fi, _ := os.Stat(path)
	os.WriteFile(path, bytes.Repeat([]byte("ABCD"), e2ee.ChunkSize/4+100), 0o600)
	os.Chtimes(path, fi.ModTime(), fi.ModTime())
	srv.before = func(i int) error { t.Errorf("part %d sealed and sent from changed content", i); return nil }
	if _, _, err := s.Upload(context.Background(), f, key, srv, silent{}); !errors.Is(err, ErrRestart) {
		t.Fatalf("changed source: %v", err)
	}
	if err := s.BindPart(key, 0, []byte("other")); !errors.Is(err, ErrRestart) {
		t.Fatalf("BindPart: %v", err)
	}

	// The server holds a part this record has no digest for.
	s.Rec.Digests = nil
	if _, _, err := s.Upload(context.Background(), f, key, srv, silent{}); !errors.Is(err, ErrRestart) || len(s.Rec.Digests) != 0 {
		t.Fatalf("unknown part: %v", err)
	}
}

// Records written before the digests existed are not continued.
func TestOldRecordStartsOver(t *testing.T) {
	dir := t.TempDir()
	path, _ := source(t, "abcd")
	s, _ := Open(dir, "k", "x")
	s.Rec = record(t, path)
	s.Rec.SessionID = "still-to-abort"
	if !s.Rec.Fits("o", path, s.Rec.Size, s.Rec.MtimeNs) {
		t.Fatal("a new record must fit")
	}
	s.Save()
	b, _ := os.ReadFile(s.path)
	var raw map[string]any
	json.Unmarshal(b, &raw)
	delete(raw, "version")
	delete(raw, "digests")
	raw["sums"] = []string{"aa"}
	b, _ = json.Marshal(raw)
	os.WriteFile(s.path, b, 0o600)
	s.Close()
	s, err := Open(dir, "k", "x")
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if s.Rec == nil || s.Rec.SessionID != "still-to-abort" || s.Rec.Fits("o", path, s.Rec.Size, s.Rec.MtimeNs) {
		t.Fatalf("old record: %+v", s.Rec)
	}
}
