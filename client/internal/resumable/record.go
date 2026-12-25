package resumable

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/tifuck/one.gy/client/e2ee"
	"github.com/tifuck/one.gy/client/internal/config"
)

// maxAge: records not touched for longer than any server keeps a session go.
const maxAge = 8 * 24 * time.Hour

// ErrBusy: another process or transfer is uploading this file right now.
var ErrBusy = errors.New("this file is already being uploaded")

// recordVersion: records of another version are not continued. Version 1 (no
// version field) stored hashes of the sealed parts, which could only be
// compared after a changed part had been sealed again.
const recordVersion = 2

// Record is what continuing an upload after a restart needs. It is written
// before anything it describes leaves the computer.
type Record struct {
	Version int    `json:"version"`
	Owner   string `json:"owner"` // server (and account) the upload belongs to
	Path    string `json:"path"`
	Size    int64  `json:"size"`
	MtimeNs int64  `json:"mtime_ns"`

	UploadID  string            `json:"upload_id"`
	SessionID string            `json:"session_id,omitempty"`
	Header    []byte            `json:"header"` // container header, with the base nonce
	Fields    map[string]string `json:"fields"` // of the create request; identical on every repeat
	// Secrets of guest uploads (upload token, passphrase): the file is 0600.
	// Account uploads store the file key only as wrapped in Fields.
	Secrets map[string]string `json:"secrets,omitempty"`
	// CipherSHA256, when known before create (servers that want it there).
	CipherSHA256 string `json:"cipher_sha256,omitempty"`
	// Digests[i] is the keyed digest of the plaintext of part i, stored before
	// that part was sealed for the first time (Slot.BindPart).
	Digests   []string  `json:"digests"`
	UpdatedAt time.Time `json:"updated_at"`
}

// NewRecord starts the record of a file with a fresh base nonce. The caller
// adds a fresh file key (Fields).
func NewRecord(owner, path string, size, mtimeNs int64, uploadID string) (*Record, error) {
	h, err := e2ee.NewHeader(size)
	if err != nil {
		return nil, err
	}
	return &Record{Version: recordVersion, Owner: owner, Path: path, Size: size, MtimeNs: mtimeNs, UploadID: uploadID, Header: h, Fields: map[string]string{}}, nil
}

// Fits reports whether the record describes the file as it is now.
func (r *Record) Fits(owner, path string, size, mtimeNs int64) bool {
	_, err := e2ee.NewSealer(make([]byte, e2ee.KeySize), r.Header)
	return err == nil && r.Version == recordVersion && r.Owner == owner && r.Path == path && r.Size == size && r.MtimeNs == mtimeNs && r.UploadID != ""
}

// Slot is the locked place of one upload's record.
type Slot struct {
	Rec  *Record // nil = nothing to continue
	path string  // "" = memory only
	lock *os.File
}

// Memory is a slot that is not stored: the upload works but cannot be
// continued by another process.
func Memory() *Slot { return &Slot{} }

func dir(stateDir string) string { return filepath.Join(stateDir, "uploads") }

// Open locks the slot of an upload, named by kind and the parts of its key
// (server, account, folder, path), and loads its record. ErrBusy when it is in use.
func Open(stateDir, kind string, key ...string) (*Slot, error) {
	if err := os.MkdirAll(dir(stateDir), 0o700); err != nil {
		return nil, err
	}
	prune(stateDir)
	return open(slotPath(stateDir, kind, key))
}

func open(path string) (*Slot, error) {
	for {
		lock, err := config.TryLock(path + ".lock")
		if errors.Is(err, config.ErrLockHeld) {
			return nil, ErrBusy
		}
		if err != nil {
			return nil, err
		}
		// The holder before us may have deleted the file we just locked.
		a, aerr := lock.Stat()
		b, berr := os.Stat(path + ".lock")
		if aerr != nil || berr != nil || !os.SameFile(a, b) {
			lock.Close()
			continue
		}
		s := &Slot{path: path, lock: lock}
		if b, err := os.ReadFile(path); err == nil {
			var r Record
			if json.Unmarshal(b, &r) == nil { // unreadable = start over, with a new key
				s.Rec = &r
			}
		}
		return s, nil
	}
}

// Save stores the record durably.
func (s *Slot) Save() error {
	if s.path == "" {
		return nil
	}
	s.Rec.UpdatedAt = time.Now().UTC()
	b, err := json.Marshal(s.Rec)
	if err != nil {
		return err
	}
	return config.WriteFileAtomic(s.path, b, 0o600)
}

// Drop forgets the record (done, or not worth continuing).
func (s *Slot) Drop() {
	s.Rec = nil
	if s.path != "" {
		os.Remove(s.path)
	}
}

// Close unlocks the slot; the record, if any, stays.
func (s *Slot) Close() {
	if s.lock == nil {
		return
	}
	if s.Rec == nil && runtime.GOOS != "windows" {
		os.Remove(s.path + ".lock") // still held: see open
	}
	s.lock.Close()
	s.lock = nil
	if s.Rec == nil && runtime.GOOS == "windows" {
		os.Remove(s.path + ".lock") // fails while anyone else has it open
	}
}

// Peek returns the record of an upload without locking it (nil = none).
func Peek(stateDir, kind string, key ...string) *Record {
	var r Record
	b, err := os.ReadFile(slotPath(stateDir, kind, key))
	if err != nil || json.Unmarshal(b, &r) != nil {
		return nil
	}
	return &r
}

func slotPath(stateDir, kind string, key []string) string {
	sum := sha256.Sum256([]byte(strings.Join(key, "\x00")))
	return filepath.Join(dir(stateDir), kind+"-"+hex.EncodeToString(sum[:16])+".json")
}

// Find opens the free slots of kind whose record match accepts. busy reports
// that some were in use.
func Find(stateDir, kind string, match func(*Record) bool) (found []*Slot, busy bool) {
	for _, p := range records(stateDir, kind+"-") {
		s, err := open(p)
		if err != nil {
			busy = busy || errors.Is(err, ErrBusy)
			continue
		}
		if s.Rec != nil && match(s.Rec) {
			found = append(found, s)
		} else {
			s.Close()
		}
	}
	return found, busy
}

// records lists the record files whose name starts with prefix.
func records(stateDir, prefix string) []string {
	ents, _ := os.ReadDir(dir(stateDir))
	var out []string
	for _, e := range ents {
		if strings.HasPrefix(e.Name(), prefix) && strings.HasSuffix(e.Name(), ".json") {
			out = append(out, filepath.Join(dir(stateDir), e.Name()))
		}
	}
	return out
}

func prune(stateDir string) {
	for _, p := range records(stateDir, "") {
		if fi, err := os.Stat(p); err != nil || time.Since(fi.ModTime()) < maxAge {
			continue
		}
		if s, err := open(p); err == nil {
			s.Drop()
			s.Close()
		}
	}
}
