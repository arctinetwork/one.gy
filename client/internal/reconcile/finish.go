package reconcile

import (
	"fmt"
	"sort"
	"strings"

	"github.com/tifuck/one.gy/client/internal/localfs"
)

// Passes over the whole plan: read-only folders, folders deleted on one side
// with new content inside, subtree deletes, the mass-delete guard (plan 7.8).

func isDelete(k OpKind) bool { return k == DeleteLocal || k == TrashRemote || k == Forget }

func (r *run) finish() {
	r.readOnly()
	r.survivors()
	r.suppressSubtreeDeletes()
	r.massDelete()
	ops := r.ops[:0]
	for _, o := range r.ops {
		if o.Kind != "" {
			ops = append(ops, o)
		}
	}
	r.ops = ops
}

// readOnly drops remote writes inside another device's backup folder.
func (r *run) readOnly() {
	for i := range r.ops {
		o := &r.ops[i]
		ro := false
		switch o.Kind {
		case Upload, CreateRemoteDir, SetModeRemote:
			ro = r.isRO(o.Path)
		case MoveRemote:
			ro = r.isRO(o.Path) || (r.remote[o.RemoteID] != nil && r.remote[o.RemoteID].readOnly)
		case TrashRemote:
			ro = r.remote[o.RemoteID] != nil && r.remote[o.RemoteID].readOnly
		}
		if ro {
			r.issue("read_only", o.Path, "This one.gy folder is a backup of another device and cannot be changed from here.", "ignore")
			r.stallPath(o.Path)
			o.Kind = ""
		}
	}
}

// survivors: a folder deleted on one side is kept (re-created where it is
// gone, or restored from the one.gy trash) when anything inside it is not
// deleted: new or edited items, or paths this pass cannot judge (plan 7.7).
// Deepest folders first, so a kept child keeps its parent.
func (r *run) survivors() {
	var keep []string // sorted paths that survive
	for _, o := range r.ops {
		if o.Kind != "" && !isDelete(o.Kind) {
			keep = append(keep, o.Path)
		}
	}
	for p := range r.local.Stalled {
		keep = append(keep, p)
	}
	keep = append(keep, r.stalledList...)
	sort.Strings(keep)
	hasBelow := func(dir string) bool {
		i := sort.SearchStrings(keep, dir+"/")
		return i < len(keep) && strings.HasPrefix(keep[i], dir+"/")
	}
	var dirs []int
	var restored []string
	for i, o := range r.ops {
		// Unsynced one.gy folders trashed on purpose (merged duplicates,
		// local_source extras) are not judged by their local path.
		if o.EntryKind == localfs.KindDir && (o.Kind == DeleteLocal || (o.Kind == TrashRemote && o.Base != nil)) {
			dirs = append(dirs, i)
		}
	}
	sort.SliceStable(dirs, func(a, b int) bool {
		return strings.Count(r.ops[dirs[a]].Path, "/") > strings.Count(r.ops[dirs[b]].Path, "/")
	})
	for _, i := range dirs {
		o := &r.ops[i]
		if !hasBelow(o.Path) {
			continue
		}
		switch {
		case o.Base == nil || !r.k.up:
			o.Kind = ""
			continue
		case o.Kind == TrashRemote: // deleted here: keep the one.gy folder, re-create it here
			name := o.Base.RemoteName
			if rn := r.remote[o.RemoteID]; rn != nil {
				name = rn.Name
			}
			*o = Op{Kind: CreateLocalDir, Path: o.Path, EntryKind: localfs.KindDir, RemoteID: o.RemoteID, RemoteName: name, Target: absent,
				Base: o.Base, Reason: "deleted here, but one.gy has new content inside"}
		case r.restorable(o.Base): // deleted on one.gy: restore it there
			*o = Op{Kind: RestoreRemote, Path: o.Path, EntryKind: localfs.KindDir, RemoteID: o.Base.RemoteID, Local: o.Local, Base: o.Base,
				Reason: "deleted on one.gy, but this computer has new content inside: restored from the one.gy trash"}
			restored = append(restored, o.Path)
		default: // deleted on one.gy: re-create it there
			name, ok := r.remoteName(o.Path, o.Base)
			if !ok {
				o.Kind = ""
				continue
			}
			*o = Op{Kind: CreateRemoteDir, Path: o.Path, EntryKind: localfs.KindDir, ParentPath: parentOf(o.Path), RemoteName: name,
				Local: o.Local, Base: o.Base, Reason: "deleted on one.gy, but this computer has new content inside"}
		}
		j := sort.SearchStrings(keep, o.Path)
		keep = append(keep, "")
		copy(keep[j+1:], keep[j:])
		keep[j] = o.Path
	}
	// Synced items below a restored folder come back with it.
	for i := range r.ops {
		o := &r.ops[i]
		for _, d := range restored {
			if o.Kind == DeleteLocal && o.Base != nil && strings.HasPrefix(o.Path, d+"/") {
				o.Kind = ""
			}
		}
	}
}

// suppressSubtreeDeletes drops deletes under a folder that is deleted as a
// whole on the same side (the folder op covers them, rows included).
func (r *run) suppressSubtreeDeletes() {
	local, remote := map[string]bool{}, map[string]bool{}
	for i, o := range r.ops {
		if o.EntryKind == localfs.KindDir && o.Kind == DeleteLocal {
			// Mirror deletes must handle changed children separately. With
			// no base (including remote_source), the folder must be empty.
			if r.k.up && o.Base != nil {
				local[o.Path] = true
			}
		} else if o.EntryKind == localfs.KindDir && o.Kind == TrashRemote && (o.Base != nil || r.newDeletes[i]) {
			remote[o.Path] = true
		}
	}
	covered := func(set map[string]bool, p string) bool {
		for q := parentOf(p); q != ""; q = parentOf(q) {
			if set[q] {
				return true
			}
		}
		return false
	}
	for i := range r.ops {
		o := &r.ops[i]
		switch o.Kind {
		case DeleteLocal:
			if covered(local, o.Path) {
				o.Kind = ""
			}
		case TrashRemote:
			if o.Base != nil && covered(remote, o.Path) {
				o.Kind = ""
			}
		case Forget:
			if covered(local, o.Path) || covered(remote, o.Path) {
				o.Kind = ""
			}
		}
	}
}

// massDelete holds back deletes when one pass would delete more than
// MassDeleteCount items and MassDeletePercent of the sync on either side,
// unless the user already answered. AUDIT FIX (F1): deletes of items no base
// row covers (mirror reverts, initial source) count too; on a first run the
// percentage is of the items on the side being deleted.
func (r *run) massDelete() {
	counted := func(o *Op, i int, kind OpKind) bool {
		// Every local deletion counts, including a directory replaced by a
		// remote file. Remote duplicate cleanup is not a propagated delete.
		return o.Kind == kind && (kind == DeleteLocal || o.Base != nil || r.newDeletes[i])
	}
	for _, side := range []struct {
		kind      OpKind
		name, ans string
		msg, new  string
		actions   []string
		total     int // the items on the side the deletes happen
	}{
		{TrashRemote, "local", r.cfg.MassDeleteLocal, "%d items were deleted on this computer. Delete them on one.gy too?",
			"%d items on one.gy are not on this computer. Move them to the one.gy trash?", []string{"keep_local", "keep_remote", "open"}, len(r.remote)},
		{DeleteLocal, "remote", r.cfg.MassDeleteRemote, "%d items were deleted on one.gy. Delete them on this computer too?",
			"%d items on this computer are not on one.gy. Delete them here?", []string{"keep_remote", "keep_local", "open"}, len(r.local.Entries)},
	} {
		// Count the actual items, not old base rows. A mirror may have
		// separate ops for a folder and its edited children: count each once.
		targets := map[string]any{}
		dirs := map[string]bool{}
		allNew := true
		for i := range r.ops {
			o := &r.ops[i]
			if !counted(o, i, side.kind) {
				continue
			}
			allNew = allNew && o.Base == nil
			if side.kind == TrashRemote {
				if n := r.remote[o.RemoteID]; n != nil {
					r.remoteTargets(targets, n.RemoteNode, o.Path)
				}
			} else {
				targets[o.Path] = o.Local
				if o.EntryKind == localfs.KindDir {
					dirs[o.Path] = true
				}
			}
		}
		if side.kind == DeleteLocal && len(targets) != 0 {
			for p, e := range r.local.Entries {
				to := r.lp(p)
				if _, ok := targets[to]; ok {
					targets[to] = e
					continue
				}
				for q := parentOf(to); q != ""; q = parentOf(q) {
					if dirs[q] {
						targets[to] = e
						break
					}
				}
			}
		}
		n, total := len(targets), len(r.base)
		if total == 0 {
			total = side.total
		}
		if side.ans == "restore" { // decide restored what it could; nothing counted is deleted (a mirror cannot write to one.gy)
			for i := range r.ops {
				if o := &r.ops[i]; counted(o, i, side.kind) {
					o.Kind = ""
				}
			}
			continue
		}
		if side.ans == "apply" || n <= r.cfg.MassDeleteCount || n*100 <= r.cfg.MassDeletePercent*total {
			continue
		}
		for i := range r.ops {
			if o := &r.ops[i]; counted(o, i, side.kind) {
				o.Kind = ""
			}
		}
		msg := side.msg
		if allNew {
			msg = side.new
		}
		r.issues = append(r.issues, Issue{Kind: "mass_delete", Message: fmt.Sprintf(msg, n), Actions: side.actions,
			Detail: map[string]any{"side": side.name, "count": n, "snapshot": snapshot(targets)}})
	}
}

// Include actual descendants, even those not placed because their names are
// unreadable. A folder's sequence alone need not change when a child changes.
func (r *run) remoteTargets(targets map[string]any, n *RemoteNode, p string) {
	if _, seen := targets[n.ID]; seen {
		return
	}
	targets[n.ID] = []any{p, n}
	for _, c := range r.kids[n.ID] {
		r.remoteTargets(targets, c, join(p, c.Name))
	}
}
