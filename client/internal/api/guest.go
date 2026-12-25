package api

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
)

// Guest uploads (POST /upload/sessions): temporary share links without an
// account. A session belongs to whoever holds its upload token, a random
// secret the client makes; no device token is ever sent here.

func guestHeader(token string) http.Header {
	return http.Header{"X-Upload-Token": {token}, "X-Requested-With": {"XMLHttpRequest"}}
}

// UploadLimits returns the guest limits and asks whether an E2EE file of size
// plaintext bytes would be accepted now (advisory: create decides).
func (c *Client) UploadLimits(ctx context.Context, size int64) (*UploadLimits, error) {
	q := url.Values{"size": {strconv.FormatInt(size, 10)}, "mode": {"e2ee"}}
	var out UploadLimits
	_, err := c.jsonCall(ctx, request{method: "GET", path: "/upload/limits", query: q, noAuth: true, idempotent: true}, nil, &out)
	return &out, err
}

func (c *Client) guestCall(ctx context.Context, r request, token string, in any) (*Session, error) {
	r.noAuth, r.idempotent, r.header = true, true, guestHeader(token)
	var out Session
	if _, err := c.jsonCall(ctx, r, in, &out); err != nil {
		return nil, err
	}
	if out.SessionID == "" || out.State == "" {
		return nil, fmt.Errorf("bad upload session response")
	}
	return &out, nil
}

func guestPath(sessionID string) string { return "/upload/sessions/" + url.PathEscape(sessionID) }

// GuestCreate opens a guest session, or resumes the one with the same upload_id.
func (c *Client) GuestCreate(ctx context.Context, token string, fields map[string]any) (*Session, error) {
	return c.guestCall(ctx, request{method: "POST", path: "/upload/sessions"}, token, fields)
}

func (c *Client) GuestStatus(ctx context.Context, token, sessionID string) (*Session, error) {
	return c.guestCall(ctx, request{method: "GET", path: guestPath(sessionID)}, token, nil)
}

// GuestPutPart uploads part i, whose SHA-256 (hex) is sum.
func (c *Client) GuestPutPart(ctx context.Context, token, sessionID string, i int, data []byte, sum string) error {
	h := guestHeader(token)
	h.Set("X-Content-Sha256", sum)
	_, err := c.jsonCall(ctx, request{method: "PUT", path: guestPath(sessionID) + "/parts/" + strconv.Itoa(i), body: data,
		contentType: "application/octet-stream", header: h, noAuth: true, idempotent: true, content: true}, nil, nil)
	return err
}

func (c *Client) GuestComplete(ctx context.Context, token, sessionID, cipherSHA256 string) (*Session, error) {
	body := map[string]string{}
	if cipherSHA256 != "" { // unknown when a session is taken up again while it is finished
		body["cipher_sha256"] = cipherSHA256
	}
	return c.guestCall(ctx, request{method: "POST", path: guestPath(sessionID) + "/complete", slow: true}, token, body)
}

func (c *Client) GuestDelete(ctx context.Context, token, sessionID string) error {
	_, err := c.jsonCall(ctx, request{method: "DELETE", path: guestPath(sessionID), header: guestHeader(token), noAuth: true, idempotent: true}, nil, nil)
	return err
}
