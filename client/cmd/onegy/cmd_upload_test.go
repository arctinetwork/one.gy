package main

import (
	"bytes"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"testing/iotest"
	"time"

	"github.com/tifuck/one.gy/client/e2ee"
)

func uploadFixture(t *testing.T) (string, os.FileInfo, *uploadCrypto) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "source")
	if err := os.WriteFile(path, []byte("before"), 0o600); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	return path, info, &uploadCrypto{fileKey: make([]byte, e2ee.KeySize), uploadID: "test-upload"}
}

type uploadWriter func([]byte) (int, error)

func (w uploadWriter) Write(p []byte) (int, error) { return w(p) }

func TestUploadAbortsBeforeFileBoundaryOnSourceChange(t *testing.T) {
	for _, change := range []string{"edit", "replace", "remove"} {
		t.Run(change, func(t *testing.T) {
			if runtime.GOOS == "windows" && change != "edit" {
				t.Skip("Windows locks an open file against rename and removal")
			}
			path, info, crypt := uploadFixture(t)
			var body bytes.Buffer
			changed := false
			writer := multipart.NewWriter(uploadWriter(func(p []byte) (int, error) {
				// Mutate after the file header, while the source is open.
				if !changed && body.Len() > 0 {
					changed = true
					if change != "edit" {
						if err := os.Rename(path, path+".old"); err != nil {
							t.Fatal(err)
						}
					}
					if change != "remove" {
						if err := os.WriteFile(path, []byte("edited"), 0o600); err != nil {
							t.Fatal(err)
						}
						stamp := info.ModTime()
						if change == "edit" {
							stamp = stamp.Add(-time.Minute)
						}
						if err := os.Chtimes(path, stamp, stamp); err != nil {
							t.Fatal(err)
						}
					}
				}
				return body.Write(p)
			}))
			res := writeUploadBody(writer, path, info, 1, crypt)
			if !changed || res.err == nil || !res.local || bytes.Count(body.Bytes(), []byte(writer.Boundary())) != 1 {
				t.Fatalf("source change did not abort the file part: %+v", res)
			}
		})
	}
}

type uploadTransport func(*http.Request) (*http.Response, error)

func (f uploadTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestUploadRetriesOnlyWithGuestIdentity(t *testing.T) {
	for _, tc := range []struct {
		name, cookie, retryCookie string
	}{
		{"lost response", "", ""},
		{"lost body", "", ""},
		{"unrelated", "other=guest", ""},
		{"wrong path", "onegy_manager=guest; Path=/manage", ""},
		{"manager", "onegy_manager=guest; Secure", "onegy_manager"},
		{"session", "session=guest; Secure", "session"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path, info, crypt := uploadFixture(t)
			calls := 0
			client := &http.Client{Transport: uploadTransport(func(r *http.Request) (*http.Response, error) {
				defer r.Body.Close()
				calls++
				if err := r.ParseMultipartForm(1024); err != nil {
					t.Fatal(err)
				}
				defer r.MultipartForm.RemoveAll()
				if r.FormValue("upload_id") != crypt.uploadID || r.FormValue("user_id") != "" {
					t.Fatal("unexpected upload or guest ID")
				}
				if tc.name == "lost response" {
					return nil, io.ErrUnexpectedEOF
				}
				resp := &http.Response{StatusCode: 200, Header: make(http.Header)}
				if calls == 1 {
					if tc.cookie != "" {
						resp.Header.Set("Set-Cookie", tc.cookie)
					}
					resp.Body = io.NopCloser(iotest.ErrReader(io.ErrUnexpectedEOF))
				} else {
					if c, err := r.Cookie(tc.retryCookie); err != nil || c.Value != "guest" {
						t.Fatal("retry missing guest identity")
					}
					resp.Body = io.NopCloser(strings.NewReader(`{"file_id":"original"}`))
				}
				return resp, nil
			})}
			res, err := sendUpload(client, path, info, crypt)
			if tc.retryCookie == "" {
				if calls != 1 || err == nil || !strings.Contains(err.Error(), "may have completed") {
					t.Fatalf("ambiguous upload: calls=%d err=%v", calls, err)
				}
			} else if calls != 2 || err != nil || res.FileID != "original" {
				t.Fatalf("guest retry: calls=%d result=%+v err=%v", calls, res, err)
			}
		})
	}
}
