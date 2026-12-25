package main

import (
	"fmt"
	"os"
	"sync"
	"time"
)

// progress is the upload progress on stderr: one line redrawn on a terminal,
// a line now and then elsewhere (logs).
type progress struct {
	mu    sync.Mutex
	name  string
	size  int64
	tty   bool
	phase string
	note  string
	done  int64
	drawn time.Time
	// speed: bytes since a point about ten seconds ago
	from   time.Time
	base   int64
	speed  float64
	active bool // a line is on the screen
}

func newProgress(name string, size int64) *progress {
	fi, err := os.Stderr.Stat()
	return &progress{name: sanitizeTerminalText(name), size: size, tty: err == nil && fi.Mode()&os.ModeCharDevice != 0}
}

// set shows done of size bytes in phase ("Uploading", "Checking", ...).
func (p *progress) set(phase string, done int64) {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	fresh := phase != p.phase
	if fresh || done < p.base || p.from.IsZero() {
		p.from, p.base, p.speed = now, done, 0
	}
	if el := now.Sub(p.from).Seconds(); el >= 1 {
		p.speed = float64(done-p.base) / el
		if el >= 10 { // slide the window, keeping half of it
			p.from, p.base = now.Add(-5*time.Second), done-int64(p.speed*5)
		}
	}
	p.phase, p.done = phase, done
	p.draw(fresh)
}

// wait shows why nothing moves ("" = it goes on).
func (p *progress) wait(note string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if note != p.note {
		// In a log the first reason counts, not one that only counts seconds.
		first := p.note == ""
		p.note = note
		if p.tty || note != "" {
			p.draw(p.tty || first)
		}
	}
}

func (p *progress) draw(force bool) {
	every := 200 * time.Millisecond
	if !p.tty {
		every = 30 * time.Second
	}
	if !force && time.Since(p.drawn) < every {
		return
	}
	p.drawn = time.Now()
	line := p.line()
	if p.tty {
		fmt.Fprint(os.Stderr, "\r\x1b[K"+line)
	} else {
		fmt.Fprintln(os.Stderr, line)
	}
	p.active = true
}

func (p *progress) line() string {
	if p.note != "" {
		return fmt.Sprintf("%s: %s", p.name, sanitizeTerminalText(p.note))
	}
	pct := 100.0
	if p.size > 0 {
		pct = min(float64(p.done)*100/float64(p.size), 100)
	}
	s := fmt.Sprintf("%s %s: %.0f%% (%s of %s)", p.phase, p.name, pct, formatSize(p.done), formatSize(p.size))
	if p.speed > 0 && p.done < p.size {
		eta := time.Duration(float64(p.size-p.done)/p.speed*float64(time.Second)) + time.Second/2
		s += fmt.Sprintf(", %s/s, %s left", formatSize(int64(p.speed)), eta.Truncate(time.Second))
	}
	return s
}

// end leaves the terminal line.
func (p *progress) end() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.tty && p.active {
		fmt.Fprint(os.Stderr, "\r\x1b[K")
	}
	p.active = false
}
