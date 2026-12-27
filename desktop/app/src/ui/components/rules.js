// "What to sync" as .onegyignore text (grammar: engine/internal/ignore). The
// app adds new choices after MARK but also recognizes existing presets,
// sizes and exact paths. Only promote the path explicitly toggled. Exact paths
// are -pR:/+pR: rules with the path RE2-quoted, the same form the engine's
// "Ignore this path" issue action appends. Later rules win, so the block's
// exact paths override any pattern above them.

export const MARK = '# What to sync, chosen in ONE.GY Desktop. The app rewrites the lines below.';
const HEADER = "# Rules for this sync. Same grammar as MEGA's .megaignore.";

export const PRESETS = {
  // = ignore.DefaultRules() in the engine, so existing syncs show it as on.
  junk: ['-:desktop.ini', '-:Thumbs.db', '-:.DS_Store', '-:~$*', '-:.~lock.*#', '-:*.tmp', '-:*.swp', '-:*.part',
    '-:*.crdownload', '-:.Trash-*', '-:$RECYCLE.BIN', '-:System Volume Information', '-d:.snapshots', '-d:.zfs'],
  dev: ['-d:node_modules', '-d:__pycache__', '-d:.venv', '-d:.pytest_cache', '-d:.mypy_cache', '-d:.next', '-d:.gradle', '-d:.terraform'],
};

const UNITS = { '': 1, k: 1024, m: 1048576, g: 1073741824 };
const SIZE = /^exclude-larger:(\d+)([kmg]?)$/i;

// regexp.QuoteMeta
export const quote = (p) => p.replace(/[\\.+*?()|[\]{}^$]/g, '\\$&');
function unquote(q) {
  const p = q.replace(/\\(.)/g, '$1');
  return p && quote(p) === q ? p : null;
}
function exactRule(line) {
  const m = /^([-+])pR:(.+)$/.exec(line);
  const p = m && unquote(m[2]);
  return p ? { skip: m[1] === '-', path: p } : null;
}

// "*.log" -> -:*.log, "build/" -> -d:build (folders only).
export function patternRule(pattern) {
  const p = String(pattern || '').trim();
  if (!p || /[\r\n]/.test(p)) return null;
  if (p.endsWith('/')) return p.length > 1 ? `-d:${p.replace(/\/+$/, '')}` : null;
  return `-:${p}`;
}
function rulePattern(line) {
  const m = /^-(d?):(.+)$/.exec(line);
  return m ? `${m[2]}${m[1] ? '/' : ''}` : null;
}

function scan(text) {
  const raw = String(text || '').replace(/^\uFEFF/, '').split(/(?<=\n)/).filter(Boolean);
  const lines = raw.map((line) => line.replace(/\r?\n$/, ''));
  const at = lines.indexOf(MARK);
  const presets = {};
  const presetLines = new Set();
  for (const [k, rules] of Object.entries(PRESETS)) {
    presets[k] = rules.every((r) => lines.includes(r));
    if (presets[k]) rules.forEach((r) => presetLines.add(r));
  }
  const inBlock = (i) => at >= 0 && i > at;
  return { raw, lines, at, presets, presetLines, inBlock };
}

// Text -> {presets: {junk, dev}, patterns: [...], maxMB, skip: [paths], keep: [paths]}.
export function parseRules(text) {
  return choices(scan(text));
}

function choices({ lines, presets, presetLines, inBlock }) {
  const st = { presets, patterns: [], maxMB: 0, skip: [], keep: [] };
  lines.forEach((line, i) => {
    const exact = exactRule(line);
    const size = SIZE.exec(line);
    if (exact) (exact.skip ? st.skip : st.keep).push(exact.path);
    else if (size) st.maxMB = (Number(size[1]) * UNITS[size[2].toLowerCase()]) / UNITS.m;
    else if (inBlock(i) && !presetLines.has(line) && rulePattern(line)) st.patterns.push(rulePattern(line));
  });
  return st;
}

function difference(items, other) {
  const existing = new Set(other);
  return items.filter((item) => !existing.has(item));
}

// Patch only the changed choices, not a normalized copy of the whole file.
export function buildRules(text, st, overridePath) {
  const source = scan(text);
  const { raw, lines, at, inBlock, presetLines } = source;
  const before = choices(source);
  const removed = new Set();
  const added = [];
  const removedPreset = new Set();
  for (const [k, rules] of Object.entries(PRESETS)) {
    // A preset the app appended can duplicate individual handwritten lines above it.
    if (before.presets[k] && !st.presets[k]) rules.forEach((line) => removedPreset.add(lines.lastIndexOf(line)));
    if (!before.presets[k] && st.presets[k]) added.push(...rules);
  }
  for (const p of difference(st.patterns, before.patterns)) added.push(patternRule(p));
  const resize = st.maxMB !== before.maxMB;
  if (resize && st.maxMB > 0) {
    const size = Number.isInteger(st.maxMB) ? `${st.maxMB}M` : Math.round(st.maxMB * UNITS.m);
    added.push(`exclude-larger:${size}`);
  }
  const paths = [];
  for (const [key, prefix] of [['skip', '-pR:'], ['keep', '+pR:']]) {
    // A checkbox may reassert a rule that lost to a later handwritten pattern.
    // Re-append just that path rather than moving every existing exception.
    if (overridePath && st[key].includes(overridePath)) {
      const rule = prefix + quote(overridePath);
      removed.add(rule);
      paths.push(rule);
    }
    for (const p of difference(st[key], before[key])) paths.push(prefix + quote(p));
    for (const p of difference(before[key], st[key])) removed.add(prefix + quote(p));
  }

  const patterns = new Set(st.patterns);
  const kept = raw.filter((_, i) => {
    const line = lines[i];
    if (removedPreset.has(i) || removed.has(line) || (resize && SIZE.test(line))) return false;
    const pattern = inBlock(i) && !presetLines.has(line) && rulePattern(line);
    return !pattern || patterns.has(pattern);
  });
  const eol = text.match(/\r?\n/)?.[0] || '\n';
  const body = [...new Set(added.filter(Boolean))];
  if (body.length || paths.length) {
    const append = (entries) => {
      if (!entries.length) return;
      if (kept.length && !kept.at(-1).endsWith('\n')) kept.push(eol);
      kept.push(entries.join(eol) + eol);
    };
    if (at < 0) append(kept.length ? ['', MARK] : [MARK]);
    // Keep the app block's trailing path overrides after new broad filters.
    let insert = kept.length;
    while (at >= 0 && insert && exactRule(kept[insert - 1].replace(/\r?\n$/, ''))) insert--;
    if (body.length && insert < kept.length) kept.splice(insert, 0, body.join(eol) + eol);
    else append(body);
    append([...new Set(paths)]);
  } else if (kept.length < raw.length && kept.at(-1)?.trimEnd() === MARK) {
    // Removing the last choice also removes the app's marker and separator.
    kept.pop();
    if (kept.at(-1) === eol) kept.pop();
  }
  return (text.startsWith('\uFEFF') ? '\uFEFF' : '') + kept.join('');
}

// A new sync: the system-file filter only.
export function newRules() {
  return buildRules(HEADER, { presets: { junk: true }, patterns: [], maxMB: 0, skip: [], keep: [] });
}

// How many choices st holds beyond the system-file filter (for summaries).
export function describeRules(st) {
  const parts = [];
  if (st.skip.length) parts.push(`${st.skip.length} skipped item${st.skip.length === 1 ? '' : 's'}`);
  const filters = (st.presets.dev ? 1 : 0) + (st.maxMB ? 1 : 0) + st.patterns.length;
  if (filters) parts.push(`${filters} filter${filters === 1 ? '' : 's'}`);
  return parts.length ? `Everything except ${parts.join(' and ')}` : 'Everything';
}
