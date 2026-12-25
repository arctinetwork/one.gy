// Package resumable sends one local file through a resumable upload session
// (sync-api.md "Upload sessions", guest /upload/sessions) without a temp
// copy: each 64 MiB chunk is read, encrypted and sent from one buffer.
//
// Nonce rule: a chunk may be read and sealed again (another attempt, a
// resumed upload), and a source that changed meanwhile would then seal other
// plaintext under a used nonce. So a keyed digest of the plaintext of every
// part is stored before the part is first sealed (Record.Digests) and compared
// before it is sealed again: other plaintext is never encrypted under a used
// key and index, the upload starts over with a new file key.
package resumable

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"time"

	"github.com/tifuck/one.gy/client/e2ee"
	"github.com/tifuck/one.gy/client/internal/api"
	"golang.org/x/crypto/hkdf"
)

var (
	// ErrChanged: the source changed while it was being uploaded.
	ErrChanged = errors.New("the file changed while it was uploading; upload it again once it is no longer written to")
	// ErrRestart: this session or key cannot be continued. Drop the record
	// and upload again under a new one.
	ErrRestart = errors.New("the interrupted upload cannot be continued")
)

// PollEvery is the pause between looks at a session the server is finishing.
var PollEvery = 2 * time.Second

// Server is one kind of upload session.
type Server interface {
	// Open creates the session of rec, or returns the one it already has.
	Open(ctx context.Context, rec *Record) (*api.Session, error)
	Put(ctx context.Context, sessionID string, i int, part []byte, sum string) error
	Complete(ctx context.Context, sessionID, cipherSHA256 string) (*api.Session, error)
	Status(ctx context.Context, sessionID string) (*api.Session, error)
}

// Progress hears how the upload goes; positions are plaintext bytes.
type Progress interface {
	Checked(n int64)                                        // n more bytes that need no sending were read and verified
	Sending(ctx context.Context, pos int64, part int) error // about to send the part at pos (may wait: limits, pause)
	Sent(pos int64)
	Finishing() // everything is sent: the server puts the file together
	Alive()     // the server answered that it is still at it
}

// The server says why finishing failed. These pass by themselves: complete is
// asked for again after a growing pause, retryComplete times.
var passing = map[string]int{"busy": 503, "server_error": 500, "storage_full": 507}

const retryComplete = 8

// Shorter in tests.
var (
	CompletePause    = 5 * time.Second
	maxCompletePause = 2 * time.Minute
)

// Sums are the digests of a complete pass over the file.
type Sums struct{ Plain, Cipher string }

// Upload sends f (encrypted under key) through the session of s.Rec, opening
// or resuming it, and waits until the server has the file. An upload the
// server already had is checked against f all the same. On any error but
// ErrChanged and ErrRestart the record is worth keeping.
func (s *Slot) Upload(ctx context.Context, f *os.File, key []byte, srv Server, p Progress) (sess *api.Session, sums *Sums, err error) {
	for pass := 0; pass < 3; pass++ {
		sums = nil
		if err := s.Save(); err != nil {
			return nil, nil, fmt.Errorf("the upload state could not be saved: %w", err)
		}
		err = api.Patient(ctx, func() (err error) { sess, err = srv.Open(ctx, s.Rec); return err })
		if api.IsCode(err, "session_mismatch") || api.IsCode(err, "file_gone") || api.IsCode(err, "conflict") {
			return nil, nil, ErrRestart
		}
		if err != nil {
			return nil, nil, err
		}
		if s.Rec.SessionID != sess.SessionID {
			s.Rec.SessionID = sess.SessionID
			if err := s.Save(); err != nil {
				return nil, nil, fmt.Errorf("the upload state could not be saved: %w", err)
			}
		}
		if sess.State == "" || sess.State == api.SessionOpen {
			have := map[int]bool{}
			for _, i := range sess.PartsReceived {
				have[i] = true
			}
			sums, err = s.pass(ctx, f, key, p, have, func(i int, part []byte, sum string) error {
				return api.Patient(ctx, func() error { return srv.Put(ctx, sess.SessionID, i, part, sum) })
			})
			sess = &api.Session{SessionID: sess.SessionID, State: api.SessionOpen}
		}
		if err == nil {
			p.Finishing()
			cipher := ""
			if sums != nil {
				cipher = sums.Cipher
			}
			sess, err = Finish(ctx, sess, api.Patient, srv, cipher, p.Alive)
		}
		if err == nil && sums == nil {
			sums, err = s.Verify(ctx, f, key, p)
		}
		var e *api.Error
		switch {
		case err == nil:
			return sess, sums, nil
		case !errors.As(err, &e):
			return nil, nil, err
		case e.Code == "not_found": // expired: open it again and resend
			s.Rec.SessionID = ""
		case len(e.Missing) > 0:
		case e.Code == "conflict", e.Code == "bad_request", e.Code == "session_mismatch", e.Code == "file_gone", e.State == api.SessionFailed:
			return nil, nil, ErrRestart
		default:
			return nil, nil, err
		}
	}
	return nil, nil, err
}

// Finish completes a session and waits for the server to put the file
// together, for as long as that takes. retry wraps every request.
func Finish(ctx context.Context, sess *api.Session, retry func(context.Context, func() error) error, srv Server, cipherSHA256 string, alive func()) (*api.Session, error) {
	id := sess.SessionID
	failed := 0
	for try := 0; ; try++ {
		switch {
		case sess.State == api.SessionFailed:
			return nil, ErrRestart
		case sess.State == api.SessionCommitted && (sess.Node != nil || sess.Result != nil):
			return sess, nil
		}
		if sess.State == api.SessionOpen && sess.Error != nil {
			err := finishError(sess.Error)
			if failed++; passing[sess.Error.Code] == 0 || failed > retryComplete {
				return nil, err
			}
			if err := pause(ctx, "one.gy is busy", min(CompletePause<<(failed-1), maxCompletePause)); err != nil {
				return nil, err
			}
			sess = &api.Session{SessionID: id, State: api.SessionOpen}
		} else if try > 0 {
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(PollEvery):
			}
		}
		var next *api.Session
		// Not finalizing: all parts are there, also after a server restart cut
		// the finishing short.
		err := retry(ctx, func() (err error) {
			if sess.State == api.SessionFinalizing {
				next, err = srv.Status(ctx, id)
			} else {
				next, err = srv.Complete(ctx, id, cipherSHA256)
			}
			return err
		})
		var e *api.Error
		if errors.As(err, &e) && e.Code == "storage_full" { // the same answer, given at once
			next, err = &api.Session{SessionID: id, State: api.SessionOpen, Error: &api.SessionError{Code: e.Code, Message: e.Message}}, nil
		}
		if err != nil {
			return nil, err
		}
		alive()
		sess = next
	}
}

// finishError is why the server could not finish, as the answer it would have
// given to a waiting complete.
func finishError(e *api.SessionError) *api.Error {
	status := passing[e.Code]
	switch {
	case e.Code == "quota_exceeded":
		status = 413
	case status == 0:
		status = 400
	}
	return &api.Error{Status: status, Code: e.Code, Message: e.Message, Missing: e.Missing}
}

func pause(ctx context.Context, why string, d time.Duration) error {
	obs := api.ObserverOf(ctx)
	if obs != nil && obs.Retry != nil {
		obs.Retry(why, d)
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(d):
	}
	if obs != nil && obs.Retry != nil {
		obs.Retry("", 0)
	}
	return nil
}

// Verify reads the whole file without sending anything and returns its sums.
func (s *Slot) Verify(ctx context.Context, f *os.File, key []byte, p Progress) (*Sums, error) {
	return s.pass(ctx, f, key, p, nil, nil)
}

// pass reads the file once, in order, and puts the parts the server does not
// have (put nil = none).
func (s *Slot) pass(ctx context.Context, f *os.File, key []byte, p Progress, have map[int]bool, put func(i int, part []byte, sum string) error) (*Sums, error) {
	rec := s.Rec
	sealer, err := e2ee.NewSealer(key, rec.Header)
	if err != nil {
		return nil, err
	}
	digests, err := newDigester(key)
	if err != nil {
		return nil, err
	}
	plain, cipher := sha256.New(), sha256.New()
	cipher.Write(rec.Header)
	buf := make([]byte, min(e2ee.ChunkSize, rec.Size)+e2ee.FrameOverhead)
	var pos int64
	for i := 0; i < e2ee.ChunkCount(rec.Size); i++ {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		n := int(min(e2ee.ChunkSize, rec.Size-pos))
		if k, err := f.ReadAt(buf[4:4+n], pos); k < n {
			if err == io.EOF {
				return nil, ErrChanged
			}
			return nil, fmt.Errorf("the file could not be read: %w", err)
		}
		if !unchanged(f, rec) {
			return nil, ErrChanged
		}
		if have[i] && i >= len(rec.Digests) { // a part this record knows nothing about
			return nil, ErrRestart
		}
		if err := s.bind(digests, i, buf[4:4+n]); err != nil {
			return nil, err
		}
		plain.Write(buf[4 : 4+n])
		part := sealer.Seal(i, buf, n)
		h := sha256.Sum256(part)
		sum := hex.EncodeToString(h[:])
		cipher.Write(part)
		switch {
		case put == nil, have[i]:
			p.Checked(int64(n))
		default:
			if err := p.Sending(ctx, pos, n); err != nil {
				return nil, err
			}
			if err := put(i, part, sum); err != nil {
				return nil, err
			}
			p.Sent(pos + int64(n))
		}
		pos += int64(n)
	}
	// The path must still be this file: a replaced one was not what the user
	// sees under the name now.
	at, err := os.Stat(rec.Path)
	st, serr := f.Stat()
	if err != nil || serr != nil || !os.SameFile(at, st) || !unchanged(f, rec) {
		return nil, ErrChanged
	}
	return &Sums{Plain: hex.EncodeToString(plain.Sum(nil)), Cipher: hex.EncodeToString(cipher.Sum(nil))}, nil
}

// BindPart ties the plaintext of part i to the record's file key, before it is
// encrypted: stored when it is the first time, else compared (ErrRestart when
// it is other plaintext). Files sent in one request have one part.
func (s *Slot) BindPart(key []byte, i int, plain []byte) error {
	d, err := newDigester(key)
	if err != nil {
		return err
	}
	return s.bind(d, i, plain)
}

func (s *Slot) bind(d digester, i int, plain []byte) error {
	sum := d.part(i, plain)
	if i < len(s.Rec.Digests) {
		if !hmac.Equal([]byte(s.Rec.Digests[i]), []byte(sum)) {
			return ErrRestart
		}
		return nil
	}
	if i > len(s.Rec.Digests) {
		return ErrRestart
	}
	s.Rec.Digests = append(s.Rec.Digests, sum)
	if err := s.Save(); err != nil {
		return fmt.Errorf("the upload state could not be saved: %w", err)
	}
	return nil
}

// digester makes the part digests: HMAC-SHA256 under a key derived from the
// file key, so the record on disk says nothing about the content to anyone
// without that key (a plain hash would confirm a guess).
type digester []byte

func newDigester(fileKey []byte) (digester, error) {
	k := make([]byte, 32)
	_, err := io.ReadFull(hkdf.New(sha256.New, fileKey, nil, []byte("onegy-upload-part-digest-v1")), k)
	return k, err
}

func (d digester) part(i int, plain []byte) string {
	h := hmac.New(sha256.New, d)
	var idx [4]byte
	binary.BigEndian.PutUint32(idx[:], uint32(i))
	h.Write(idx[:])
	h.Write(plain)
	return hex.EncodeToString(h.Sum(nil))
}

func unchanged(f *os.File, rec *Record) bool {
	st, err := f.Stat()
	return err == nil && st.Size() == rec.Size && st.ModTime().UnixNano() == rec.MtimeNs
}
