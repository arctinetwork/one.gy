package exec

import (
	"context"
	"testing"
	"time"
)

// one.gy may take many minutes to put a large file together: as long as it
// answers that it is still at it, the upload is not reported as stalled.
func TestFinishingStaysAlive(t *testing.T) {
	p := NewPool()
	tr, ctx := p.Begin(context.Background(), "", Up, "f", 1, true, nil)
	if err := tr.Start(ctx); err != nil {
		t.Fatal(err)
	}
	tr.Phase(PFinishing)
	silent := func(d time.Duration) TransferView {
		p.mu.Lock()
		tr.alive = time.Now().Add(-d)
		p.mu.Unlock()
		p.Tick()
		return p.List("")[0]
	}
	if v := silent(time.Minute); !v.Stalled || v.Note == nil {
		t.Fatalf("a silent server must show: %+v", v)
	}
	tr.Alive()
	p.Tick()
	if v := p.List("")[0]; v.Stalled || v.Note != nil || v.Phase != PFinishing {
		t.Fatalf("still stalled after an answer: %+v", v)
	}
	tr.Finish(nil)
}
