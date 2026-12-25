package main

import (
	"fmt"
	"slices"
	"strings"

	"github.com/tifuck/one.gy/client/internal/config"
)

// stateDir is --state-dir or this user's engine state directory.
func stateDir(a cliArgs) (string, error) {
	if d := a.flags["state-dir"]; d != "" {
		return d, nil
	}
	return config.DefaultStateDir()
}

type cliArgs struct {
	pos   []string
	flags map[string]string
}

// parseArgs takes --name value / --name=value (valued) and --name (bools)
// anywhere among the positional arguments; after -- everything is positional.
func parseArgs(args []string, valued, bools []string) (cliArgs, error) {
	a := cliArgs{flags: map[string]string{}}
	valued = append(valued, "state-dir", "socket")
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if arg == "--" {
			a.pos = append(a.pos, args[i+1:]...)
			break
		}
		if !strings.HasPrefix(arg, "--") {
			a.pos = append(a.pos, arg)
			continue
		}
		name, val, has := strings.Cut(arg[2:], "=")
		switch {
		case slices.Contains(bools, name) && !has:
			a.flags[name] = "1"
		case slices.Contains(valued, name):
			if !has {
				if i+1 >= len(args) {
					return a, fmt.Errorf("--%s needs a value", name)
				}
				i++
				val = args[i]
			}
			a.flags[name] = val
		default:
			return a, fmt.Errorf("unknown flag --%s", name)
		}
	}
	return a, nil
}
