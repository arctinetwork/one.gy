package reconcile

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"

	"github.com/tifuck/one.gy/client/internal/scan"
	"github.com/tifuck/one.gy/client/internal/state"
)

// JSON sorts map keys. Hash the original typed values before the issue's
// JSON round trip can lose precision in timestamps or version numbers.
func snapshot(v any) string {
	h := sha256.New()
	if err := json.NewEncoder(h).Encode(v); err != nil {
		return ""
	}
	return fmt.Sprintf("%x", h.Sum(nil))
}

// DecisionDetail binds an issue to the local scan, remote node and base it
// describes. A path alone is not an identity: one.gy allows duplicate names.
func DecisionDetail(e *scan.Entry, n *RemoteNode, b *state.SyncedRow) map[string]any {
	d := map[string]any{"remote_id": n.ID, "snapshot": snapshot([]any{e, n, b}),
		"remote": map[string]any{"size": n.Size, "sha256": n.SHA256}}
	if e != nil {
		d["local"] = map[string]any{"size": e.Size, "sha256": e.SHA256}
	}
	return d
}

func (r *run) decision(it *item, kind, p, message string, actions ...string) {
	r.issues = append(r.issues, Issue{Kind: kind, Path: p, Message: message, Actions: actions,
		Detail: DecisionDetail(it.l, it.rn.RemoteNode, it.b)})
	r.stallPath(p)
}
