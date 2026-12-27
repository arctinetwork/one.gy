//go:build linux

package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/config"
	"github.com/tifuck/one.gy/client/internal/fakeserver"
	"github.com/tifuck/one.gy/client/internal/ipc"
	"github.com/tifuck/one.gy/client/internal/service"
	"github.com/zalando/go-keyring"
)

// startEngine runs an engine on stateDir like `onegy daemon` does; the
// returned func stops it.
func startEngine(t *testing.T, srv *fakeserver.Server, stateDir, sock string, secretsFile bool) func() {
	t.Helper()
	opts := service.Options{StateDir: stateDir, API: api.Options{Version: "0.1.0", Transport: srv.Client().Transport}}
	if secretsFile {
		opts.SecretsFile = filepath.Join(stateDir, "secrets.json")
	}
	svc, err := service.New(context.Background(), opts)
	if err != nil {
		t.Fatal(err)
	}
	svc.SetIPCHelloKey("key-" + stateDir)
	ln, err := ipc.Listen(sock)
	if err != nil {
		t.Fatal(err)
	}
	if err := config.WriteEngineInfo(stateDir, sock, "key-"+stateDir); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { svc.Serve(ctx, ln); close(done) }()
	stopped := false
	stop := func() {
		if !stopped {
			stopped = true
			cancel()
			<-done
		}
	}
	t.Cleanup(stop)
	return stop
}

func waitUntil(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(30 * time.Second); time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		if ok() {
			return
		}
	}
	t.Fatalf("timed out waiting for %s", what)
}

func uploaded(srv *fakeserver.Server, path, plain string) bool {
	for _, e := range srv.Snapshot(nil) {
		if e.Path == path && string(e.Plain) == plain && !e.Trashed {
			return true
		}
	}
	return false
}

func oldFile(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
	old := time.Now().Add(-time.Minute) // past the quiet period
	os.Chtimes(path, old, old)
}

// TestHeadlessSync is a server without a key store: sign in, add a sync and
// keep syncing across an engine restart, all through the CLI commands.
func TestHeadlessSync(t *testing.T) {
	keyring.MockInitWithError(errors.New("no secret service")) // no D-Bus / keyring
	srv := fakeserver.New(t, "carol", "pw")
	stateDir := t.TempDir()
	sock := filepath.Join(t.TempDir(), "engine.sock")
	stop := startEngine(t, srv, stateDir, sock, true)
	run := func(input, cmd string, args ...string) error {
		stdin = bufio.NewReader(strings.NewReader(input))
		return syncCommand(cmd, append(args, "--state-dir", stateDir))
	}

	if err := run("bad\n", "login", "--user", "carol", "--server", srv.URL); errCode(err) != "invalid_credentials" {
		t.Fatalf("bad password: %v", err)
	}
	if err := run("pw\n", "login", "--user", "carol", "--server", srv.URL, "--device", "srv1"); err != nil {
		t.Fatal(err)
	}
	local := t.TempDir()
	oldFile(t, filepath.Join(local, "a.txt"), "one")
	if err := run("", "sync", "add", local, "/Work/Inbox", "--yes"); err != nil {
		t.Fatal(err)
	}
	waitUntil(t, "first upload", func() bool { return uploaded(srv, "Work/Inbox/a.txt", "one") })
	if err := run("", "sync", "add", t.TempDir(), "/Work/Inbox", "--yes"); err == nil {
		t.Fatal("overlapping sync accepted")
	}
	if err := run("", "lock"); err != nil {
		t.Fatal(err)
	}

	// Restart (reboot, service restart): the secrets file brings the device
	// back and the server share opens the sync keys without a password.
	stop()
	startEngine(t, srv, stateDir, sock, true)
	oldFile(t, filepath.Join(local, "b.txt"), "two")
	waitUntil(t, "upload after restart", func() bool { return uploaded(srv, "Work/Inbox/b.txt", "two") })
	var st accountStatus
	if err := (engine{sock, config.HelloKey(stateDir)}).call("account.status", nil, &st); err != nil || !st.SignedIn || st.Locked {
		t.Fatalf("status after restart: %+v %v", st, err)
	}
	for _, cmd := range [][]string{{"status"}, {"sync", "list"}, {"issues"}, {"sync", "pause"}, {"sync", "resume"}} {
		if err := run("", cmd[0], cmd[1:]...); err != nil {
			t.Fatalf("%v: %v", cmd, err)
		}
	}
	if err := run("", "sync", "bogus"); err == nil {
		t.Fatal("unknown subcommand accepted")
	}
	if fi, err := os.Stat(filepath.Join(stateDir, "secrets.json")); err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("secrets file: %v %v", fi, err)
	}
}

// Without --secrets-file and without a key store the device comes back
// closed after a restart and needs the password (the reason for the flag).
func TestHeadlessRestartWithoutSecretsFile(t *testing.T) {
	keyring.MockInitWithError(errors.New("no secret service"))
	srv := fakeserver.New(t, "carol", "pw")
	stateDir := t.TempDir()
	sock := filepath.Join(t.TempDir(), "engine.sock")
	stop := startEngine(t, srv, stateDir, sock, false)
	stdin = bufio.NewReader(strings.NewReader("pw\n"))
	if err := syncCommand("login", []string{"--user", "carol", "--server", srv.URL, "--state-dir", stateDir}); err != nil {
		t.Fatal(err)
	}
	stop()
	startEngine(t, srv, stateDir, sock, false)
	var st accountStatus
	if err := (engine{sock, config.HelloKey(stateDir)}).call("account.status", nil, &st); err != nil || !st.Locked {
		t.Fatalf("expected closed keys: %+v %v", st, err)
	}
	stdin = bufio.NewReader(strings.NewReader("pw\n"))
	if err := syncCommand("unlock", []string{"--state-dir", stateDir}); err != nil {
		t.Fatal(err)
	}
	if err := (engine{sock, config.HelloKey(stateDir)}).call("account.status", nil, &st); err != nil || st.Locked {
		t.Fatalf("unlock: %+v %v", st, err)
	}
}

func serveCLIStub(t *testing.T, fake *ipc.Server) string {
	t.Helper()
	dir := t.TempDir()
	sock := filepath.Join(dir, "engine.sock")
	fake.HelloKey = "fixture-key"
	if err := config.WriteEngineInfo(dir, sock, fake.HelloKey); err != nil {
		t.Fatal(err)
	}
	ln, err := ipc.Listen(sock)
	if err != nil {
		t.Fatal(err)
	}
	go fake.Serve(t.Context(), ln)
	t.Cleanup(fake.Close)
	return dir
}

func TestSyncAddRemoteID(t *testing.T) {
	fake := ipc.NewServer()
	calls := make(chan string, 16)
	fake.Handle("remote.list", func(_ context.Context, p json.RawMessage) (any, error) {
		calls <- "list"
		if string(p) == `{"folder_id":null,"folders_only":true,"limit":10000,"offset":0}` {
			return json.RawMessage(`{"folders":[{"name":"Work","id":1}]}`), nil
		}
		return json.RawMessage(`{"folders":[{"name":"Inbox","id":2},{"name":"Inbox","id":3}]}`), nil
	})
	for _, method := range []string{"syncs.validate", "syncs.preview", "syncs.create"} {
		fake.Handle(method, func(_ context.Context, p json.RawMessage) (any, error) {
			calls <- method
			var params struct {
				ID     int64 `json:"remote_folder_id"`
				Config struct {
					ID int64 `json:"remote_folder_id"`
				} `json:"config"`
			}
			if err := json.Unmarshal(p, &params); err != nil {
				return nil, err
			}
			if (method == "syncs.validate" && params.ID != 3) || (method != "syncs.validate" && params.Config.ID != 3) {
				t.Errorf("%s did not select folder 3: %s", method, p)
			}
			return map[string]any{"ok": true}, nil
		})
	}
	dir := serveCLIStub(t, fake)
	local := t.TempDir()
	add := func(args ...string) error {
		return syncCommand("sync", append([]string{"add", local, "--state-dir", dir, "--yes"}, args...))
	}
	for _, path := range []string{"/Work/Inbox", "/Work/Inbox/Child"} {
		if err := add(path); err == nil || !strings.Contains(err.Error(), "ambiguous") || !strings.Contains(err.Error(), "--remote-id") {
			t.Fatalf("%s: %v", path, err)
		}
	}
	for _, flags := range [][]string{{"--remote-id=0"}, {"--remote-id="}, {"--remote-id=3abc"}, {"--remote-id=3", "/Work"}, {"--remote-id=3", "--type=full"}} {
		if err := add(flags...); err == nil {
			t.Fatalf("accepted %v", flags)
		}
	}
	if err := syncCommand("sync", []string{"pause", "--state-dir", dir, "--remote-id", "3"}); err == nil || !strings.Contains(err.Error(), "only valid for sync add") {
		t.Fatalf("remote ID must not pause all syncs: %v", err)
	}
	if err := add("--remote-id", "3"); err != nil {
		t.Fatal(err)
	}
	var got []string
	for len(calls) > 0 {
		got = append(got, <-calls)
	}
	if strings.Join(got, ",") != "list,list,list,list,syncs.validate,syncs.preview,syncs.create" {
		t.Fatalf("unexpected calls: %v", got)
	}
}

func TestRemoteFolderAcrossPages(t *testing.T) {
	fake := ipc.NewServer()
	fake.Handle("remote.list", func(_ context.Context, p json.RawMessage) (any, error) {
		var in struct {
			Offset int `json:"offset"`
		}
		if err := json.Unmarshal(p, &in); err != nil {
			return nil, err
		}
		switch in.Offset {
		case 0:
			return json.RawMessage(`{"folders":[{"name":"A","id":1}],"next_offset":1}`), nil
		case 1:
			return json.RawMessage(`{"folders":[{"name":"A","id":2},{"name":"B","id":3}]}`), nil
		default:
			return nil, errors.New("unexpected offset")
		}
	})
	dir := serveCLIStub(t, fake)
	e := engine{config.RunningSocket(dir), config.HelloKey(dir)}
	if _, err := e.remoteFolder("/A"); err == nil || !strings.Contains(err.Error(), "ambiguous") || !strings.Contains(err.Error(), "[1 2]") {
		t.Fatalf("missed duplicate on later page: %v", err)
	}
	if id, err := e.remoteFolder("/B"); err != nil || id == nil || *id != 3 {
		t.Fatalf("missed folder on later page: %v %v", id, err)
	}
}

func TestIPCWatchRejectsDeniedSubscription(t *testing.T) {
	fake := ipc.NewServer()
	fake.Secret = "required-by-engine"
	dir := serveCLIStub(t, fake)
	done := make(chan int, 1)
	go func() { done <- runIPC([]string{"--state-dir", dir, "watch"}) }()
	select {
	case exit := <-done:
		if exit != 1 {
			t.Fatalf("watch exited %d on subscription denial", exit)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("watch waited for events after subscription failed")
	}
}

func TestIPCSubscriptionReply(t *testing.T) {
	for _, reply := range []string{`{"id":2,"result":{}}`, `{"id":1}`, `{"id":1,"result":null}`, `{"id":1,"error":{"message":"denied"}}`, `invalid`} {
		if err := readSubscription(bufio.NewReader(strings.NewReader(reply + "\n"))); err == nil {
			t.Fatalf("accepted %s", reply)
		}
	}
	const event = `{"method":"event","params":{"type":"status"}}` + "\n"
	r := bufio.NewReader(strings.NewReader(event + `{"id":1,"result":{}}` + "\n" + event))
	if err := readSubscription(r); err != nil {
		t.Fatal(err)
	}
	if line, err := r.ReadString('\n'); err != nil || line != event {
		t.Fatalf("lost initial status event: %q %v", line, err)
	}
}

func TestParseArgs(t *testing.T) {
	a, err := parseArgs([]string{"add", "/x", "--type", "backup", "/Y", "--yes", "--name=Z"}, []string{"type", "name"}, []string{"yes"})
	if err != nil || strings.Join(a.pos, ",") != "add,/x,/Y" || a.flags["type"] != "backup" || a.flags["yes"] != "1" || a.flags["name"] != "Z" {
		t.Fatalf("%+v %v", a, err)
	}
	if _, err := parseArgs([]string{"--nope"}, nil, nil); err == nil {
		t.Fatal("unknown flag accepted")
	}
	if _, err := parseArgs([]string{"--type"}, []string{"type"}, nil); err == nil {
		t.Fatal("missing value accepted")
	}
}

// AUDIT FIX (F4): a program at the engine's socket that cannot prove the key
// of engine.json never receives the password.
func TestCLIRefusesUnprovenEngine(t *testing.T) {
	stateDir := t.TempDir()
	sock := filepath.Join(t.TempDir(), "engine.sock")
	got := make(chan string, 1)
	fake := ipc.NewServer() // no HelloKey: answers ipc.hello without key_proof
	fake.Handle("account.unlock", func(_ context.Context, p json.RawMessage) (any, error) {
		got <- string(p)
		return map[string]any{}, nil
	})
	ln, err := ipc.Listen(sock)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go fake.Serve(ctx, ln)
	defer fake.Close()
	if err := config.WriteEngineInfo(stateDir, sock, "the-real-key"); err != nil {
		t.Fatal(err)
	}
	stdin = bufio.NewReader(strings.NewReader("pw\n"))
	if err := syncCommand("unlock", []string{"--state-dir", stateDir}); err == nil || !strings.Contains(err.Error(), "did not prove") {
		t.Fatalf("unproven engine accepted: %v", err)
	}
	fake.HelloKey = "another-key"
	stdin = bufio.NewReader(strings.NewReader("pw\n"))
	if err := syncCommand("unlock", []string{"--state-dir", stateDir}); err == nil {
		t.Fatal("engine with the wrong key accepted")
	}
	select {
	case p := <-got:
		t.Fatalf("password sent to an unproven engine: %s", p)
	default:
	}
	fake.HelloKey = "the-real-key"
	stdin = bufio.NewReader(strings.NewReader("pw\n"))
	if err := syncCommand("unlock", []string{"--state-dir", stateDir}); err != nil {
		t.Fatalf("proven engine refused: %v", err)
	}
}
