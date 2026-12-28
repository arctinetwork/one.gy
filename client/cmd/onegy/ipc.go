package main

// `onegy ipc` calls any method of the engine's JSON-RPC interface:
//
//	onegy ipc [--state-dir d] [--socket p] call <method> [json params]
//	onegy ipc [--state-dir d] [--socket p] watch
//
// The engine proves itself with the key in <state dir>/engine.json first.

import (
	"bufio"
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"net"
	"os"
	"time"

	"github.com/tifuck/one.gy/client/internal/config"
	"github.com/tifuck/one.gy/client/internal/ipc"
)

func runIPC(args []string) int {
	fs := flag.NewFlagSet("onegy ipc", flag.ExitOnError)
	socket := fs.String("socket", "", "engine socket or pipe (default: per-OS location)")
	stateDir := fs.String("state-dir", "", "engine state dir, used to find the default socket")
	fs.Usage = func() {
		fmt.Fprintln(os.Stderr, "usage: onegy ipc [--socket p] call <method> [json] | watch")
		fs.PrintDefaults()
	}
	fs.Parse(args)
	if *stateDir == "" {
		d, err := config.DefaultStateDir()
		if err != nil {
			ipcFail(err)
		}
		*stateDir = d
	}
	if *socket == "" {
		*socket = config.RunningSocket(*stateDir)
	}
	key := config.HelloKey(*stateDir)
	rest := fs.Args()
	switch {
	case len(rest) >= 2 && rest[0] == "call" && len(rest) <= 3:
		params := "null"
		if len(rest) == 3 {
			params = rest[2]
		}
		return ipcCall(*socket, key, rest[1], params)
	case len(rest) == 1 && rest[0] == "watch":
		if err := ipcWatch(*socket, key); err != nil {
			fmt.Fprintln(os.Stderr, "onegy ipc:", sanitizeTerminalText(err.Error()))
			return 1
		}
		return 0
	default:
		fs.Usage()
		return 2
	}
}

func ipcFail(err error) {
	fmt.Fprintln(os.Stderr, "onegy ipc:", err)
	os.Exit(1)
}

func ipcSend(socket, key, method, params string, id int) (*bufio.Reader, net.Conn) {
	if !json.Valid([]byte(params)) {
		ipcFail(fmt.Errorf("params are not valid JSON"))
	}
	c, r, err := ipc.DialEngine(socket, key)
	if err != nil {
		ipcFail(err)
	}
	req, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": json.RawMessage(params)})
	if _, err := c.Write(append(req, '\n')); err != nil {
		ipcFail(err)
	}
	return r, c
}

// ipcCall prints the result (exit 0) or the error (exit 1) as indented JSON.
func ipcCall(socket, key, method, params string) int {
	r, c := ipcSend(socket, key, method, params, 1)
	defer c.Close()
	for {
		line, err := r.ReadBytes('\n')
		if err != nil {
			ipcFail(err)
		}
		var resp struct {
			ID     *int            `json:"id"`
			Result json.RawMessage `json:"result"`
			Error  json.RawMessage `json:"error"`
		}
		if json.Unmarshal(line, &resp) != nil || resp.ID == nil {
			continue // an event
		}
		var out bytes.Buffer
		if resp.Error != nil {
			json.Indent(&out, resp.Error, "", "  ")
			fmt.Fprintln(os.Stderr, out.String())
			return 1
		}
		json.Indent(&out, resp.Result, "", "  ")
		fmt.Println(out.String())
		return 0
	}
}

// ipcWatch subscribes and prints one event per line until the engine goes away.
func ipcWatch(socket, key string) error {
	r, c := ipcSend(socket, key, "engine.subscribe", "null", 1)
	defer c.Close()
	if err := c.SetReadDeadline(time.Now().Add(10 * time.Second)); err != nil {
		return err
	}
	if err := readSubscription(r); err != nil {
		return fmt.Errorf("engine.subscribe: %w", err)
	}
	if err := c.SetReadDeadline(time.Time{}); err != nil {
		return err
	}
	for {
		line, err := r.ReadBytes('\n')
		if err != nil {
			return err
		}
		var msg struct {
			Method string          `json:"method"`
			Params json.RawMessage `json:"params"`
		}
		if json.Unmarshal(line, &msg) == nil && msg.Method == "event" {
			fmt.Println(string(msg.Params))
		}
	}
}

func readSubscription(r *bufio.Reader) error {
	for {
		line, err := r.ReadBytes('\n')
		if err != nil {
			return err
		}
		var resp struct {
			ID     *int       `json:"id"`
			Method string     `json:"method"`
			Result *struct{}  `json:"result"`
			Error  *ipc.Error `json:"error"`
		}
		if err := json.Unmarshal(line, &resp); err != nil {
			return err
		}
		if resp.ID == nil && resp.Method == "event" {
			continue // a broadcast can race the subscription reply
		}
		if resp.ID == nil || *resp.ID != 1 {
			return fmt.Errorf("unexpected subscription response ID")
		}
		if resp.Error != nil {
			return resp.Error
		}
		if resp.Result == nil {
			return fmt.Errorf("missing subscription result")
		}
		return nil
	}
}
