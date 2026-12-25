package service

import (
	"context"
	"encoding/json"
	"fmt"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/tifuck/one.gy/client/e2ee"
	"github.com/tifuck/one.gy/client/internal/api"
	"github.com/tifuck/one.gy/client/internal/exec"
	"github.com/tifuck/one.gy/client/internal/ipc"
	"github.com/tifuck/one.gy/client/internal/localfs"
	"github.com/tifuck/one.gy/client/internal/remote"
	"github.com/tifuck/one.gy/client/internal/state"
)

// Manual uploads over IPC (manual.check, manual.upload, manual.discard): the
// limits are checked for all files before the first one starts.

// cliFolder is where `onegy upload` puts files by default. Unlike a folder
// the user names, a second one of the same name is not a question to ask.
const cliFolder = "/CLI uploads"

type manualFile struct {
	Path      string `json:"path"`
	Name      string `json:"name"`
	Size      int64  `json:"size"`
	LocalOnly bool   `json:"local_only"` // too large for the server's remote backup copy
}

type manualParams struct {
	Paths          []string `json:"paths"`
	Names          []string `json:"names"` // one.gy names, one per path (default: the file names)
	RemoteFolderID *int64   `json:"remote_folder_id"`
	RemotePath     string   `json:"remote_path"` // instead of the id
}

// target is the folder the files go to; known is false when it does not exist yet.
func (s *Service) target(ctx context.Context, in manualParams) (folder *int64, known bool, err error) {
	if _, err := s.tree.Sync(ctx); err != nil {
		return nil, false, err
	}
	if in.RemotePath != "" {
		return s.resolvePath(ctx, in.RemotePath, false)
	}
	folder = zeroIsRoot(in.RemoteFolderID)
	_, err = s.tree.FolderFresh(ctx, folder)
	return folder, err == nil, err
}

// checkFiles validates the files against the server's limits as they are now.
func (s *Service) checkFiles(ctx context.Context, in manualParams) ([]manualFile, *api.Capabilities, error) {
	bad := func(code, field, msg string) error {
		return validationFailed([]problem{{Code: code, Field: field, Message: msg}})
	}
	if len(in.Paths) == 0 {
		return nil, nil, bad("invalid", "paths", "choose at least one file")
	}
	if in.Names != nil && len(in.Names) != len(in.Paths) {
		return nil, nil, bad("invalid", "names", "names must match paths one to one")
	}
	var errs []problem
	files := make([]manualFile, len(in.Paths))
	for i, p := range in.Paths {
		f := manualFile{Path: filepath.Clean(p), Name: filepath.Base(p)}
		if in.Names != nil {
			f.Name = in.Names[i]
		}
		if !filepath.IsAbs(p) {
			errs = append(errs, problem{Code: "invalid", Field: "paths", Message: "paths must be absolute"})
			continue
		}
		if err := remote.ValidateName(f.Name); err != nil {
			errs = append(errs, problem{Code: "invalid_name", Field: "names", Message: strings.Replace(err.Error(), "folder name", "file name", 1)})
			continue
		}
		st, err := localfs.Lstat(p)
		switch {
		case err != nil:
			errs = append(errs, problem{Code: "invalid", Field: "paths", Message: err.Error()})
		case st.Kind != localfs.KindFile:
			errs = append(errs, problem{Code: "invalid", Field: "paths", Message: f.Name + " is not a file"})
		}
		f.Size = st.Size
		files[i] = f
	}
	if len(errs) > 0 {
		return nil, nil, validationFailed(errs)
	}
	folder, known, err := s.target(ctx, in)
	if err != nil {
		return nil, nil, err
	}
	s.mu.Lock()
	s.caps = nil // the admin may have changed the limits since they were read
	s.mu.Unlock()
	caps, err := s.serverCaps(ctx)
	if err != nil {
		return nil, nil, err
	}
	c, err := s.acct.Client()
	if err != nil {
		return nil, nil, err
	}
	me, err := c.Me(ctx)
	if err != nil {
		return nil, nil, err
	}
	var total int64
	for i := range files {
		f := &files[i]
		container := e2ee.ContainerSize(f.Size)
		// An upload that is continued has its place already, or is there already.
		if !known || !s.manual.Continues(ctx, exec.UploadSource{Path: f.Path, Name: f.Name}, folder) {
			total += container
		}
		f.LocalOnly = caps.RemoteBackupMaxBytes != nil && (*caps.RemoteBackupMaxBytes == 0 || f.Size > *caps.RemoteBackupMaxBytes)
		if caps.MaxUpload > 0 && container > caps.MaxUpload {
			errs = append(errs, problem{Code: "too_large", Field: "paths", Message: f.Name + " is larger than one.gy accepts (" + gib(plainLimit(caps.MaxUpload)) + ")"})
		}
	}
	if free := max(me.StorageLimit-me.StorageUsed, 0); me.StorageLimit > 0 && total > free {
		errs = append(errs, problem{Code: "quota_exceeded", Field: "paths", Message: fmt.Sprintf("not enough storage left in your account: %s needed, %s free", gib(total), gib(free))})
	}
	if len(errs) > 0 {
		return nil, nil, validationFailed(errs)
	}
	return files, caps, nil
}

// plainLimit is the largest file whose container has at most max bytes.
func plainLimit(max int64) int64 { return remote.PlainSize(max) }

func gib(n int64) string { return fmt.Sprintf("%.2f GB", float64(n)/(1<<30)) }

// manualCheck answers manual.check: would these files be accepted now, and
// which of them get no remote backup copy.
func (s *Service) manualCheck(ctx context.Context, params json.RawMessage) (any, error) {
	var in manualParams
	if err := ipc.Params(params, &in); err != nil {
		return nil, err
	}
	files, caps, err := s.checkFiles(ctx, in)
	if err != nil {
		return nil, err
	}
	return map[string]any{"files": files, "remote_backup_max_bytes": caps.RemoteBackupMaxBytes}, nil
}

func (s *Service) manualUpload(ctx context.Context, params json.RawMessage) (any, error) {
	var in struct {
		manualParams
		Hold bool `json:"hold"`
	}
	if err := ipc.Params(params, &in); err != nil {
		return nil, err
	}
	files, _, err := s.checkFiles(ctx, in.manualParams)
	if err != nil {
		return nil, err
	}
	folder := zeroIsRoot(in.RemoteFolderID)
	if in.RemotePath != "" {
		if folder, _, err = s.resolvePath(ctx, in.RemotePath, true); err != nil {
			return nil, err
		}
	}
	if s.readOnly(ctx, folder) {
		return nil, validationFailed([]problem{{Code: "remote_read_only", Message: "this one.gy folder is a read-only backup of another device"}})
	}
	shown, err := s.tree.Path(ctx, folder)
	if err != nil {
		return nil, err
	}
	srcs := make([]exec.UploadSource, len(files))
	for i, f := range files {
		srcs[i] = exec.UploadSource{Path: f.Path, Name: f.Name}
	}
	ids, err := s.manual.Upload(s.root(), srcs, folder, shown, in.Hold)
	if err != nil {
		return nil, validationFailed([]problem{{Code: "invalid", Field: "paths", Message: err.Error()}})
	}
	return map[string]any{"transfer_ids": ids, "folder_id": folder, "path": shown}, nil
}

func (s *Service) manualAck(_ context.Context, params json.RawMessage) (any, error) {
	var in struct {
		TransferIDs []string `json:"transfer_ids"`
	}
	if err := ipc.Params(params, &in); err != nil {
		return nil, err
	}
	s.manual.Ack(in.TransferIDs)
	return struct{}{}, nil
}

func (s *Service) manualDiscard(ctx context.Context, params json.RawMessage) (any, error) {
	var in struct {
		Paths []string `json:"paths"`
	}
	if err := ipc.Params(params, &in); err != nil {
		return nil, err
	}
	for i := range in.Paths {
		in.Paths[i] = filepath.Clean(in.Paths[i])
	}
	return s.manual.Discard(ctx, in.Paths)
}

// resolvePath resolves "/A/B" ("/" = the drive root, nil). Missing folders are
// made end-to-end encrypted with create, else ok is false. The tree was just
// brought up to date.
func (s *Service) resolvePath(ctx context.Context, p string, create bool) (folder *int64, ok bool, err error) {
	bad := func(code, msg string) error {
		return validationFailed([]problem{{Code: code, Field: "remote_path", Message: msg}})
	}
	if !strings.HasPrefix(p, "/") {
		return nil, false, bad("invalid", "the one.gy folder must start with /, for example /Documents")
	}
	names := strings.FieldsFunc(p, func(r rune) bool { return r == '/' })
	for _, name := range names { // all of them before the first folder is made
		if err := remote.ValidateName(name); err != nil {
			return nil, false, bad("invalid_name", err.Error())
		}
	}
	s.pathMu.Lock()
	defer s.pathMu.Unlock()
	var parent *int64
	for i, name := range names {
		at := "/" + strings.Join(names[:i+1], "/")
		kids, err := s.db.Children(ctx, parent)
		if err != nil {
			return nil, false, err
		}
		var match []*state.RemoteNode
		for _, n := range kids {
			got, err := s.tree.Name(n)
			if err != nil || got != name {
				continue
			}
			if n.Kind == "file" {
				return nil, false, bad("not_a_folder", at+" is a file on one.gy")
			}
			match = append(match, n)
		}
		if len(match) > 1 && "/"+strings.Join(names, "/") != cliFolder {
			return nil, false, bad("ambiguous_folder", fmt.Sprintf("there are %d folders named %s on one.gy; rename one of them first", len(match), at))
		}
		if len(match) > 0 {
			id := int64(0)
			for _, n := range match { // the oldest, so repeats agree
				if k, err := strconv.ParseInt(n.ID, 10, 64); err == nil && (id == 0 || k < id) {
					id = k
				}
			}
			parent = &id
			continue
		}
		if !create {
			return nil, false, nil
		}
		if s.readOnly(ctx, parent) {
			return nil, false, bad("remote_read_only", "this one.gy folder is a read-only backup of another device")
		}
		made, err := s.tree.CreateFolder(ctx, parent, name, true)
		if err != nil {
			return nil, false, err
		}
		id, _ := made["id"].(int64)
		parent = &id
	}
	return parent, true, nil
}

// readOnly: folder is (in) another device's backup.
func (s *Service) readOnly(ctx context.Context, folder *int64) bool {
	device, _ := s.device()
	for depth := 0; folder != nil && depth < 1000; depth++ {
		n, err := s.tree.Folder(ctx, folder)
		if err != nil {
			return false
		}
		if n.IsBackup && n.BackupDeviceID != device {
			return true
		}
		folder = n.ParentID
	}
	return false
}
