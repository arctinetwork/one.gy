'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('node:vm');

// src/ui is plain ES modules without a package "type"; rules.js has no imports.
const load = () => import(`data:text/javascript,${encodeURIComponent(fs.readFileSync(path.join(__dirname, '../src/ui/components/rules.js'), 'utf8'))}`);

test('new rules: header plus the system-file filter in the app block', async () => {
  const { newRules, parseRules, MARK, PRESETS } = await load();
  const text = newRules();
  assert.ok(text.startsWith('# Rules for this sync.'));
  assert.ok(text.includes(`${MARK}\n${PRESETS.junk.join('\n')}\n`));
  assert.deepStrictEqual(parseRules(text), { presets: { junk: true, dev: false }, patterns: [], maxMB: 0, skip: [], keep: [] });
});

test('choices round-trip, user lines stay, exact paths are quoted and last', async () => {
  const { parseRules, buildRules, MARK } = await load();
  const user = '# mine\n-:*.bak\n+:keep.bak\n';
  const st = { presets: { junk: false, dev: true }, patterns: ['*.log', 'build/'], maxMB: 500, skip: ['docs/old (1).txt', 'a+b'], keep: ['src/node_modules'] };
  const text = buildRules(user, st);
  assert.ok(text.startsWith(user));
  const lines = text.trim().split('\n');
  assert.strictEqual(lines[lines.indexOf(MARK) - 1], '');
  assert.deepStrictEqual(lines.slice(-3), ['-pR:docs/old \\(1\\)\\.txt', '-pR:a\\+b', '+pR:src/node_modules']);
  assert.ok(lines.includes('-d:build') && lines.includes('-:*.log') && lines.includes('exclude-larger:500M'));
  assert.deepStrictEqual(parseRules(text), st);
  // Rebuilding is stable and turning everything off leaves only the user's lines.
  assert.strictEqual(buildRules(text, parseRules(text)), text);
  assert.strictEqual(buildRules(text, { presets: {}, patterns: [], maxMB: 0, skip: [], keep: [] }), user);
});

test('engine-written files: default rules read as the filter, ignored paths as skipped', async () => {
  const { parseRules, buildRules, PRESETS } = await load();
  const engine = `# Rules for this sync. Same grammar as MEGA's .megaignore.\n${PRESETS.junk.join('\n')}\n-pR:Old/x\\.iso\nexclude-larger:2G\n`;
  const st = parseRules(engine);
  assert.strictEqual(st.presets.junk, true);
  assert.deepStrictEqual(st.skip, ['Old/x.iso']);
  assert.strictEqual(st.maxMB, 2048);
  st.skip = [];
  const out = buildRules(engine, st);
  assert.strictEqual(out, engine.replace('-pR:Old/x\\.iso\n', ''));
  // A hand-written regex that is not an exact path stays the user's.
  assert.deepStrictEqual(parseRules('-pR:.*\\.iso\n').skip, []);
  // A partial preset is not "on" and its lines are not taken over.
  assert.strictEqual(buildRules('-:*.tmp\n', parseRules('-:*.tmp\n')), '-:*.tmp\n');
});

test('quick filters preserve exact sizes, handmade precedence, duplicates and line endings', async () => {
  const { parseRules, buildRules, MARK, PRESETS } = await load();
  const original = '\uFEFF# header\r\n-pR:file\\.log\r\n+pR:.*\\.log\nexclude-larger:512K\r\n\r\n'
    + `${MARK}\r\n-:*.bak\r\n+pR:keep\\.bak\r\n-r:.*\\.bak\r\n-:*.bak\r\n# tail  `;
  const st = parseRules(original);
  assert.strictEqual(st.maxMB, 0.5);
  assert.strictEqual(buildRules(original, st), original);
  st.presets.dev = true;
  const withDev = buildRules(original, st);
  assert.strictEqual(withDev, `${original}\r\n${PRESETS.dev.join('\r\n')}\r\n`);
  const updated = parseRules(withDev);
  updated.patterns = [];
  assert.strictEqual(buildRules(withDev, updated), withDev.replaceAll('-:*.bak\r\n', ''));
});

test('adding a skipped path does not promote earlier exact rules above later handwritten rules', async () => {
  const { parseRules, buildRules, MARK } = await load();
  const original = '+pR:report\\.txt\n-r:.*\\.txt\nexclude-larger:00123\n\n';
  const st = parseRules(original);
  st.skip.push('private');
  assert.strictEqual(buildRules(original, st), `${original}\n${MARK}\n-pR:private\n`);
});

test('new filters leave app path exceptions last', async () => {
  const { parseRules, buildRules, MARK } = await load();
  const original = MARK + '\n+pR:keep\\.log';
  const st = parseRules(original);
  st.patterns.push('*.log');
  assert.equal(buildRules(original, st), MARK + '\n-:*.log\n+pR:keep\\.log');
});

test('toggling a preset on and off keeps a matching handwritten line', async () => {
  const { parseRules, buildRules } = await load();
  const original = '-:*.tmp\n+:keep.tmp\n';
  const st = parseRules(original);
  st.presets.junk = true;
  const enabled = buildRules(original, st);
  assert.equal(buildRules(enabled, parseRules(original)), original);
});

test('checkboxes override later handwritten rules without promoting unrelated paths', async () => {
  const source = fs.readFileSync(path.join(__dirname, '../src/ui/components/sync-filter.js'), 'utf8');
  const { MARK, ...rules } = await load();
  const unrelated = '+pR:other\r\n-:other\r\n';
  for (const checked of [false, true]) {
    const sign = checked ? '+' : '-';
    const pattern = checked ? '-:private' : '+:private';
    const text = unrelated + `${sign}pR:private\r\n${pattern}\r\n`;
    let tick;
    let reload;
    let changed;
    const noop = () => {};
    const context = {
      ...rules, icon: noop, append: noop, fill: noop, clear: noop, row: noop, switchInput: noop, count: String,
      h: (tag, attrs) => {
        if (attrs?.['aria-label'] === 'Sync private') tick = attrs;
        return {};
      },
      clearTimeout: noop, setTimeout: (fn) => { reload = fn; },
      rpc: async () => ({ items: [{ path: 'private', name: 'private', kind: 'folder', excluded: checked }] }),
    };
    vm.runInNewContext(source.replace(/^import [^;]+;/gm, '').replace(/^export /gm, ''), context);
    const filter = context.syncFilter({ text, onChange: (updated) => { changed = updated; } });
    await reload();
    assert.strictEqual(tick.checked, !checked);
    tick.onchange({ target: { checked } });
    assert.strictEqual(changed, unrelated + `${pattern}\r\n\r\n${MARK}\r\n${sign}pR:private\r\n`);
    assert.strictEqual(filter.text(), changed);
  }
});

test('patterns', async () => {
  const { patternRule } = await load();
  assert.strictEqual(patternRule(' *.mp4 '), '-:*.mp4');
  assert.strictEqual(patternRule('Old drafts/'), '-d:Old drafts');
  assert.strictEqual(patternRule('/'), null);
  assert.strictEqual(patternRule('a\nb'), null);
});
