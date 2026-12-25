package main

import (
	"context"
	"errors"
)

// signedInUpload: macOS builds have no engine, so uploads are always guest links.
func signedInUpload(a cliArgs) (bool, error) {
	if a.flags["account"] != "" || a.flags["to"] != "" {
		return false, errors.New("uploads into an account need the sync engine, which is not available on macOS yet")
	}
	return false, nil
}

func uploadToAccount(context.Context, cliArgs, []string) error {
	return errors.New("not available on macOS yet")
}

func discardAccountUploads(cliArgs, []string) (discardResult, error) { return discardResult{}, nil }
