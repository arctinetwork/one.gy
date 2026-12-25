//go:build windows

package config

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"golang.org/x/sys/windows"
)

// Lock takes the single-instance lock <state>/engine.lock. The OS drops it
// when the process dies, so a crash never leaves a stale lock.
func Lock(stateDir string) (release func(), err error) {
	f, err := TryLock(filepath.Join(stateDir, "engine.lock"))
	if errors.Is(err, ErrLockHeld) {
		return nil, fmt.Errorf("another engine is already running for %s", stateDir)
	}
	if err != nil {
		return nil, err
	}
	return func() { f.Close() }, nil
}

// TryLock opens (creating it) and locks a lock file until the returned file is
// closed, or fails at once with ErrLockHeld.
func TryLock(path string) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	ol := new(windows.Overlapped)
	flags := uint32(windows.LOCKFILE_EXCLUSIVE_LOCK | windows.LOCKFILE_FAIL_IMMEDIATELY)
	if err := windows.LockFileEx(windows.Handle(f.Fd()), flags, 0, 1, 0, ol); err != nil {
		f.Close()
		if errors.Is(err, windows.ERROR_LOCK_VIOLATION) || errors.Is(err, windows.ERROR_IO_PENDING) {
			err = ErrLockHeld
		}
		return nil, err
	}
	return f, nil
}
