//go:build linux

package main

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/e2ee"
	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/fakeserver"
	"github.com/tifuck/one.gy/client/internal/resumable"
	"github.com/zalando/go-keyring"
)

// capture runs fn and returns what it printed.
func capture(t *testing.T, fn func() error) (stdout, stderr string, err error) {
	t.Helper()
	oldOut, oldErr := os.Stdout, os.Stderr
	defer func() { os.Stdout, os.Stderr = oldOut, oldErr }()
	read := func(dst **os.File, into *string) func() {
		r, w, perr := os.Pipe()
		if perr != nil {
			t.Fatal(perr)
		}
		*dst = w
		done := make(chan struct{})
		go func() { b, _ := io.ReadAll(r); *into = string(b); close(done) }()
		return func() { w.Close(); <-done }
	}
	endOut, endErr := read(&os.Stdout, &stdout), read(&os.Stderr, &stderr)
	err = fn()
	endOut()
	endErr()
	return stdout, stderr, err
}

type uploadRig struct {
	t         *testing.T
	srv       *fakeserver.Server
	state     string
	sock      string
	stop      func()
	filesHome string
}

// newUploadRig is a headless engine signed in to a fake server.
func newUploadRig(t *testing.T) *uploadRig {
	keyring.MockInitWithError(errors.New("no secret service"))
	resumable.PollEvery = 20 * time.Millisecond
	run, err := os.MkdirTemp("", "s") // short: socket paths are limited
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(run) })
	r := &uploadRig{t: t, srv: fakeserver.New(t, "carol", "pw"), state: t.TempDir(), sock: filepath.Join(run, "engine.sock"), filesHome: t.TempDir()}
	r.srv.StorageLimit = 1 << 50
	r.start()
	r.sync("pw\n", "login", "--user", "carol", "--server", r.srv.URL, "--device", "srv1")
	return r
}

func (r *uploadRig) fault(fn func(method, path string) (int, bool)) {
	r.srv.Configure(func(s *fakeserver.Server) { s.Fault = fn })
}

func (r *uploadRig) start() { r.stop = startEngine(r.t, r.srv, r.state, r.sock, true) }

func (r *uploadRig) sync(input, cmd string, args ...string) {
	r.t.Helper()
	stdin = bufio.NewReader(strings.NewReader(input))
	if err := syncCommand(cmd, append(args, "--state-dir", r.state)); err != nil {
		r.t.Fatalf("%s: %v", cmd, err)
	}
}

func (r *uploadRig) upload(args ...string) (stdout, stderr string, err error) {
	r.t.Helper()
	return capture(r.t, func() error { return cmdUpload(append(args, "--state-dir", r.state), false) })
}

func (r *uploadRig) must(args ...string) (stdout, stderr string) {
	r.t.Helper()
	out, errOut, err := r.upload(args...)
	if err != nil {
		r.t.Fatalf("upload %v: %v\n%s", args, err, errOut)
	}
	return out, errOut
}

func (r *uploadRig) file(name string, data []byte) string {
	r.t.Helper()
	p := filepath.Join(r.filesHome, name)
	os.MkdirAll(filepath.Dir(p), 0o755)
	if err := os.WriteFile(p, data, 0o644); err != nil {
		r.t.Fatal(err)
	}
	return p
}

func (r *uploadRig) has(path string, plain []byte) {
	r.t.Helper()
	n := 0
	for _, e := range r.srv.Snapshot(nil) {
		if e.Path == path && e.Kind == "file" && !e.Trashed && bytes.Equal(e.Plain, plain) {
			n++
		}
	}
	if n != 1 {
		var names []string
		for _, e := range r.srv.Snapshot(nil) {
			names = append(names, fmt.Sprintf("%s %s (%d bytes)", e.Kind, e.Path, len(e.Plain)))
		}
		r.t.Fatalf("%d files %s with the right content; have:\n%s", n, path, strings.Join(names, "\n"))
	}
}

func (r *uploadRig) clean() {
	r.t.Helper()
	if v := r.srv.NonceViolations(); len(v) > 0 {
		r.t.Fatal(v)
	}
	if s := r.srv.OpenSessions(); len(s) > 0 {
		r.t.Fatalf("open sessions left: %v", s)
	}
	if left := r.records(); len(left) > 0 {
		r.t.Fatalf("upload records left: %v", left)
	}
}

func (r *uploadRig) records() []string {
	left, _ := filepath.Glob(filepath.Join(r.state, "uploads", "*"))
	return left
}

// twoParts is content that needs two parts.
func twoParts(seed string) []byte {
	b := bytes.Repeat([]byte(seed), (e2ee.ChunkSize+5000)/len(seed)+1)
	return b[:e2ee.ChunkSize+5000]
}

func TestUploadToAccount(t *testing.T) {
	r := newUploadRig(t)
	a := r.file("a.txt", []byte("one"))
	out, _ := r.must(a)
	if !strings.Contains(out, "Uploaded: /CLI uploads/a.txt") || !strings.Contains(out, "Backup:   pending") {
		t.Fatalf("output %q", out)
	}
	r.has("CLI uploads/a.txt", []byte("one"))

	// The same name again, and twice in one command: nothing is overwritten.
	b := r.file("sub/a.txt", []byte("two"))
	c := r.file("sub2/a.txt", []byte("three"))
	r.must(b, c)
	names := map[string]string{}
	for _, e := range r.srv.Snapshot(nil) {
		if e.Kind == "file" {
			names[e.Path] = string(e.Plain)
		}
	}
	if len(names) != 3 || names["CLI uploads/a.txt"] != "one" || names["CLI uploads/a (2).txt"] == "" || names["CLI uploads/a (3).txt"] == "" {
		t.Fatalf("names %v", names)
	}

	// --to: the top level, new nested folders, a symlink under its own name, an empty file.
	r.must("--to", "/", a)
	r.has("a.txt", []byte("one"))
	link := filepath.Join(r.filesHome, "link.txt")
	os.Symlink(a, link)
	r.must("--to=/Work/2026", "--account", link, r.file("empty", nil))
	r.has("Work/2026/link.txt", []byte("one"))
	r.has("Work/2026/empty", nil)
	folders := 0
	for _, e := range r.srv.Snapshot(nil) {
		if e.Kind == "folder" {
			folders++
		}
	}
	if folders != 3 { // CLI uploads, Work, Work/2026: reused, never doubled
		t.Fatalf("%d folders", folders)
	}

	// Two folders of one name: ask, do not guess.
	r.srv.AddFolder(nil, "Twice")
	r.srv.AddFolder(nil, "Twice")
	if _, _, err := r.upload("--to", "/Twice", a); err == nil || !strings.Contains(err.Error(), "2 folders named /Twice") {
		t.Fatalf("ambiguous folder: %v", err)
	}
	if _, _, err := r.upload("--to", "/a.txt", a); err == nil || !strings.Contains(err.Error(), "is a file") {
		t.Fatalf("file as folder: %v", err)
	}
	for _, args := range [][]string{{}, {"--guest", "--to", "/x", a}, {"--guest", "--account", a}, {"--to", "x", a}, {r.filesHome}, {filepath.Join(r.filesHome, "nope")}, {"--nope", a}} {
		if _, _, err := r.upload(args...); err == nil {
			t.Fatalf("%v accepted", args)
		}
	}
	r.clean()
}

func TestUploadLimits(t *testing.T) {
	r := newUploadRig(t)
	const gib100 = 100 << 30
	r.srv.Configure(func(s *fakeserver.Server) { s.MaxUpload = e2ee.ContainerSize(gib100) })
	sparse := func(name string, size int64) string {
		p := r.file(name, nil)
		if err := os.Truncate(p, size); err != nil {
			t.Skip("no sparse files here:", err)
		}
		return p
	}
	a, _ := parseArgs([]string{"--state-dir", r.state}, nil, nil)
	e, _ := openEngine(a)
	var check struct {
		Files []struct {
			LocalOnly bool `json:"local_only"`
		} `json:"files"`
	}
	paths := []string{sparse("max", gib100), sparse("five", 5<<30), sparse("five1", 5<<30+1)}
	if err := e.call("manual.check", map[string]any{"paths": paths}, &check); err != nil {
		t.Fatalf("exactly 100 GiB refused: %v", err)
	}
	if !check.Files[0].LocalOnly || check.Files[1].LocalOnly || !check.Files[2].LocalOnly {
		t.Fatalf("local_only %+v (5 GiB itself still gets a backup)", check.Files)
	}
	// Refused before anything is created or sent.
	if _, _, err := r.upload(sparse("over", gib100+1)); err == nil || !strings.Contains(err.Error(), "larger than one.gy accepts") {
		t.Fatalf("100 GiB + 1 byte: %v", err)
	}
	r.srv.Configure(func(s *fakeserver.Server) { s.StorageLimit = 1000 })
	if _, _, err := r.upload(r.file("q", make([]byte, 2000))); err == nil || !strings.Contains(err.Error(), "not enough storage") {
		t.Fatalf("over quota: %v", err)
	}
	if n := len(r.srv.Snapshot(nil)); n != 0 {
		t.Fatalf("%d items made by refused uploads", n)
	}
	// The local-only warning comes with the upload, the status from the server.
	r.srv.Configure(func(s *fakeserver.Server) { s.StorageLimit, s.RemoteBackupMax = 1<<50, 10 })
	out, errOut := r.must(r.file("exact", make([]byte, 10)), r.file("more", make([]byte, 11)))
	if !strings.Contains(errOut, "Warning: more") || strings.Contains(errOut, "Warning: exact") ||
		strings.Count(out, "pending") != 1 || strings.Count(out, "stored on the server only") != 1 {
		t.Fatalf("out %q\nerr %q", out, errOut)
	}
}

// A two-part file: sent without a temp copy, stopped after the first part,
// continued by the same command after an engine restart.
func TestUploadAccountResume(t *testing.T) {
	r := newUploadRig(t)
	data := twoParts("resume me ")
	p := r.file("big.bin", data)
	block := make(chan struct{})
	firstIn := make(chan struct{}, 1)
	r.fault(func(method, path string) (int, bool) {
		if method == "PUT" && strings.HasSuffix(path, "/parts/1") {
			select {
			case firstIn <- struct{}{}:
			default:
			}
			select {
			case <-block:
			default:
				return 503, false
			}
		}
		return 0, false
	})
	ctx, cancel := context.WithCancel(context.Background())
	a, _ := parseArgs([]string{"--state-dir", r.state}, nil, nil)
	go func() { <-firstIn; cancel() }()
	_, _, err := capture(t, func() error { return uploadToAccount(ctx, a, []string{p}) })
	if !errors.Is(err, errStopped) {
		t.Fatalf("interrupted: %v", err)
	}
	waitUntil(t, "the transfer to stop", func() bool {
		s, busy := resumable.Find(r.state, "account", func(*resumable.Record) bool { return true })
		for _, x := range s {
			if len(x.Rec.Digests) != 2 || len(x.Rec.Secrets) != 0 {
				t.Errorf("record %+v", x.Rec)
			}
			x.Close()
		}
		return !busy && len(s) == 1
	})
	var stored int64
	filepath.WalkDir(r.state, func(_ string, d fs.DirEntry, _ error) error {
		if fi, err := d.Info(); err == nil && !d.IsDir() {
			stored += fi.Size()
		}
		return nil
	})
	if stored > 20<<20 {
		t.Fatalf("%d bytes in the state dir: the file was spooled", stored)
	}
	if s := r.srv.OpenSessions(); len(s) != 1 || len(s[0]) != 1 {
		t.Fatalf("sessions %v", s)
	}

	r.stop()
	r.start()
	close(block)
	if _, _, err := r.upload(p); err == nil || !strings.Contains(err.Error(), "onegy unlock") {
		t.Fatalf("locked engine: %v", err)
	}
	r.sync("pw\n", "unlock")
	r.srv.Configure(func(s *fakeserver.Server) { s.FinalizePolls = 3 })
	before := countParts(r.srv)
	r.must(p)
	if n := countParts(r.srv) - before; n != 1 {
		t.Fatalf("%d parts sent on resume, want 1", n)
	}
	r.has("CLI uploads/big.bin", data)
	// The details of a streamed file follow the commit.
	for _, e := range r.srv.Snapshot(nil) {
		if e.Kind == "file" && !r.srv.HasMeta(e.ID) {
			t.Fatal("no encrypted meta")
		}
	}
	r.clean()
}

func countParts(srv *fakeserver.Server) int {
	n := 0
	for k, v := range srv.RequestCounts() {
		if strings.HasPrefix(k, "PUT ") && strings.Contains(k, "/parts/") {
			n += v
		}
	}
	return n
}

// interrupted leaves a stopped upload of p with one stored part.
func (r *uploadRig) interrupted(p string) {
	r.t.Helper()
	oldWait, oldFor := api.PatientWait, api.PatientFor
	api.PatientWait, api.PatientFor = time.Millisecond, 0
	defer func() { api.PatientWait, api.PatientFor = oldWait, oldFor }()
	r.fault(func(method, path string) (int, bool) {
		if method == "PUT" && strings.HasSuffix(path, "/parts/1") {
			return 500, false
		}
		return 0, false
	})
	if _, _, err := r.upload(p); err == nil {
		r.t.Fatal("upload with a failing server succeeded")
	}
	r.fault(nil)
	if s := r.srv.OpenSessions(); len(s) != 1 || len(s[0]) != 1 {
		r.t.Fatalf("sessions %v", s)
	}
}

func TestUploadAccountChangedSource(t *testing.T) {
	r := newUploadRig(t)
	p := r.file("big.bin", twoParts("before "))
	fi, _ := os.Stat(p)

	// Other bytes behind the same size and time: caught by the part hashes,
	// started over under a new key.
	r.interrupted(p)
	changed := twoParts("AFTER! ")
	r.file("big.bin", changed)
	os.Chtimes(p, fi.ModTime(), fi.ModTime())
	r.must(p)
	r.has("CLI uploads/big.bin", changed)
	r.clean()

	// A new time: the old upload is dropped at once.
	r.interrupted(p)
	again := twoParts("third ")
	r.file("big.bin", again)
	r.must(p)
	r.has("CLI uploads/big (2).bin", again)
	r.clean()

	// An expired session: opened again, same key, same bytes.
	r.interrupted(p)
	r.srv.DropSessions()
	r.must(p)
	r.has("CLI uploads/big (3).bin", again)
	r.clean()

	// --discard frees it everywhere.
	r.interrupted(p)
	out, _ := r.must("--discard", p)
	if !strings.Contains(out, "1 interrupted") {
		t.Fatalf("discard %q", out)
	}
	r.clean()
}

func TestUploadAccountOldServer(t *testing.T) {
	r := newUploadRig(t)
	r.srv.Configure(func(s *fakeserver.Server) { s.OldUploads = true })
	data := twoParts("old server ")
	r.must(r.file("big.bin", data))
	r.has("CLI uploads/big.bin", data)
	r.clean()
}

// Without --guest a file never becomes a public link unless this user is
// really signed out.
func TestUploadModeDecision(t *testing.T) {
	r := newUploadRig(t)
	decide := func(args ...string) (bool, error) {
		a, err := parseArgs(append(args, "--state-dir", r.state), []string{"to"}, []string{"account"})
		if err != nil {
			t.Fatal(err)
		}
		return signedInUpload(a)
	}
	refused := func(what, hint string, args ...string) {
		t.Helper()
		if in, err := decide(args...); err == nil || in || !strings.Contains(err.Error(), hint) {
			t.Fatalf("%s: %v %v", what, in, err)
		}
	}
	if in, err := decide(); err != nil || !in {
		t.Fatalf("signed in: %v %v", in, err)
	}
	r.sync("", "lock")
	refused("locked", "onegy unlock")
	r.stop()
	refused("engine down", "not running")
	r.start()
	r.sync("pw\n", "unlock")

	r.srv.RevokeAll()
	r.upload(r.file("x", []byte("x"))) // the server says so on the next request
	waitUntil(t, "revocation", func() bool { _, err := decide(); return err != nil && strings.Contains(err.Error(), "was removed") })
	r.stop()
	refused("revoked, engine down", "was removed")
	r.start()
	refused("revoked", "was removed")

	r.sync("", "logout") // the user knows: signed out for real
	if in, err := decide(); err != nil || in {
		t.Fatalf("signed out: %v %v", in, err)
	}
	refused("--account signed out", "onegy login", "--account")
	refused("--to signed out", "onegy login", "--to", "/x")
	r.stop()
	if in, err := decide(); err != nil || in {
		t.Fatalf("signed out, engine down: %v %v", in, err)
	}
	os.WriteFile(filepath.Join(r.state, "engine.db"), []byte("not a database, not a database"), 0o600)
	refused("unreadable state", "could not tell")
	r.state = t.TempDir() // never used
	if in, err := decide(); err != nil || in {
		t.Fatalf("fresh computer: %v %v", in, err)
	}
}

// drive starts an upload like the command does, on its own connection, and
// goes away without a word (kill -9) when wait returns.
func (r *uploadRig) killed(p string, wait func(id string)) {
	r.t.Helper()
	a, _ := parseArgs([]string{"--state-dir", r.state}, nil, nil)
	e, _ := openEngine(a)
	c, err := e.open()
	if err != nil {
		r.t.Fatal(err)
	}
	defer c.close()
	var res struct {
		TransferIDs []string `json:"transfer_ids"`
	}
	if err := c.call("manual.upload", map[string]any{"paths": []string{p}, "remote_path": defaultUploadFolder, "hold": true}, &res); err != nil {
		r.t.Fatal(err)
	}
	wait(res.TransferIDs[0])
}

func (r *uploadRig) transfer(id string) (t transferView) {
	r.t.Helper()
	a, _ := parseArgs([]string{"--state-dir", r.state}, nil, nil)
	e, _ := openEngine(a)
	var list []transferView
	if err := e.call("transfers.list", map[string]any{"ids": []string{id}}, &list); err != nil || len(list) != 1 {
		r.t.Fatalf("transfer %s: %v %v", id, list, err)
	}
	return list[0]
}

func (r *uploadRig) oneFile(want string) {
	r.t.Helper()
	var files []string
	for _, e := range r.srv.Snapshot(nil) {
		if e.Kind == "file" && !e.Trashed {
			files = append(files, e.Path)
		}
	}
	if len(files) != 1 || files[0] != want {
		r.t.Fatalf("files %v, want one %s", files, want)
	}
}

// A command that was cancelled or killed at any point, repeated at once, ends
// with one file.
func TestUploadRepeatNeverDuplicates(t *testing.T) {
	small, big := []byte("small"), twoParts("twice ")
	for _, tc := range []struct {
		name string
		data []byte
		stop func(r *uploadRig, p string)
	}{
		{"killed after it was done", small, func(r *uploadRig, p string) {
			r.killed(p, func(id string) {
				waitUntil(r.t, "done", func() bool { return r.transfer(id).State == "done" })
			})
		}},
		{"killed while the engine goes on", big, func(r *uploadRig, p string) { r.killed(p, func(string) {}) }},
		{"killed with the engine after the answer was lost", small, func(r *uploadRig, p string) {
			lost := make(chan struct{}, 10)
			r.fault(func(method, path string) (int, bool) {
				if method == "POST" && path == "/apiv1/sync/files" {
					lost <- struct{}{}
					return 0, true
				}
				return 0, false
			})
			r.killed(p, func(string) { <-lost })
			r.stop()
			r.fault(nil)
			r.start()
			r.sync("pw\n", "unlock")
		}},
		{"cancelled while one.gy finishes the file", big, func(r *uploadRig, p string) {
			r.srv.Configure(func(s *fakeserver.Server) { s.FinalizePolls = 2 })
			r.killed(p, func(id string) {
				waitUntil(r.t, "finishing", func() bool { return r.transfer(id).Phase == "finishing" })
				a, _ := parseArgs([]string{"--state-dir", r.state}, nil, nil)
				e, _ := openEngine(a)
				e.call("transfers.cancel", map[string]any{"id": id}, nil) // the app's cancel, not to be continued
			})
		}},
		{"stopped with Ctrl-C", small, func(r *uploadRig, p string) {
			ctx, cancel := context.WithCancel(context.Background())
			in := make(chan struct{}, 10)
			r.fault(func(method, path string) (int, bool) {
				if method == "POST" && path == "/apiv1/sync/files" {
					in <- struct{}{}
					return 0, true // one.gy has the file, the engine does not know
				}
				return 0, false
			})
			go func() { <-in; cancel() }()
			a, _ := parseArgs([]string{"--state-dir", r.state}, nil, nil)
			_, errOut, err := capture(r.t, func() error { return uploadToAccount(ctx, a, []string{p}) })
			if !errors.Is(err, errStopped) {
				r.t.Fatalf("%v\n%s", err, errOut)
			}
			r.fault(nil)
			r.oneFile("CLI uploads/f.bin")
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newUploadRig(t)
			p := r.file("f.bin", tc.data)
			tc.stop(r, p)
			out, _ := r.must(p) // at once
			if !strings.Contains(out, "Uploaded: /CLI uploads/f.bin") {
				t.Fatalf("output %q", out)
			}
			r.oneFile("CLI uploads/f.bin")
			r.has("CLI uploads/f.bin", tc.data)
			r.clean()
			// Seen and acknowledged: once more is a second copy, as asked.
			r.must(p)
			r.has("CLI uploads/f (2).bin", tc.data)
		})
	}

	// Remembered, but not the same any more: other content, or deleted since.
	t.Run("changed or deleted since", func(t *testing.T) {
		r := newUploadRig(t)
		p := r.file("f.bin", small)
		done := func(id string) { waitUntil(t, "done", func() bool { return r.transfer(id).State == "done" }) }
		r.killed(p, done)
		fi, _ := os.Stat(p)
		r.file("f.bin", []byte("SMALL"))
		os.Chtimes(p, fi.ModTime(), fi.ModTime())
		r.must(p)
		r.has("CLI uploads/f.bin", small)
		r.has("CLI uploads/f (2).bin", []byte("SMALL"))

		q := r.file("g.bin", big)
		r.killed(q, done)
		for _, e := range r.srv.Snapshot(nil) {
			if e.Path == "CLI uploads/g.bin" {
				r.srv.Trash("file", e.ID)
			}
		}
		r.must(q)
		r.has("CLI uploads/g.bin", big)
		r.clean()
	})
}

// A repeat after the commit needs no second share of the quota; a new file,
// another folder and changed content do.
func TestQuotaOnRepeat(t *testing.T) {
	r := newUploadRig(t)
	p := r.file("f.bin", make([]byte, 5000))
	r.killed(p, func(id string) {
		waitUntil(t, "done", func() bool { return r.transfer(id).State == "done" })
	})
	r.srv.Configure(func(s *fakeserver.Server) { s.StorageLimit = 1000 }) // full now
	for _, args := range [][]string{{"--to", "/Other", p}, {"--to", "/", p}, {r.file("sub/f.bin", make([]byte, 5000))}, {p, r.file("new", make([]byte, 5000))}} {
		if _, _, err := r.upload(args...); err == nil || !strings.Contains(err.Error(), "not enough storage") {
			t.Fatalf("%v over quota: %v", args, err)
		}
	}
	r.must(p)
	r.oneFile("CLI uploads/f.bin")
	r.clean()
	if _, _, err := r.upload(p); err == nil || !strings.Contains(err.Error(), "not enough storage") {
		t.Fatalf("a second copy over quota: %v", err)
	}
	for _, e := range r.srv.Snapshot(nil) {
		if e.Path == "Other" {
			t.Fatal("a refused upload made its folder")
		}
	}
	r.srv.Configure(func(s *fakeserver.Server) { s.StorageLimit, s.RemoteBackupMax = 1<<50, 0 })
	if _, errOut := r.must(p); !strings.Contains(errOut, "turned off") || strings.Contains(errOut, "0 B backup") {
		t.Fatalf("backups off: %q", errOut)
	}
}

func TestDiscardAccountFailure(t *testing.T) {
	r := newUploadRig(t)
	p := r.file("big.bin", twoParts("keep "))
	r.interrupted(p)
	r.fault(func(method, path string) (int, bool) {
		if method == "DELETE" {
			return 409, false
		}
		return 0, false
	})
	out, errOut, err := r.upload("--discard", p)
	if err == nil || !strings.Contains(out, "0 interrupted") || !strings.Contains(errOut, "not discarded") {
		t.Fatalf("refused discard: %v %q %q", err, out, errOut)
	}
	r.fault(nil)
	before := countParts(r.srv)
	r.killed(p, func(id string) { waitUntil(t, "done", func() bool { return r.transfer(id).State == "done" }) })
	if n := countParts(r.srv) - before; n != 1 {
		t.Fatalf("%d parts sent after a failed discard, want 1", n)
	}
	out, errOut, err = r.upload("--discard", p)
	if err != nil || !strings.Contains(out, "0 interrupted") || !strings.Contains(errOut, "already uploaded") {
		t.Fatalf("discard of a finished upload: %v %q %q", err, out, errOut)
	}
	r.must(p)
	r.oneFile("CLI uploads/big.bin")
	r.clean()
}
