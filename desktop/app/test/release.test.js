'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { checkRelease } = require('../scripts/check-release');

function fixture(t, platform) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'onegy-release-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const names = platform === 'linux'
    ? ['ONE.GY-Desktop-x86_64.AppImage', 'onegy-desktop_amd64.deb', 'onegy-desktop.x86_64.rpm']
    : ['ONE.GY-Desktop-Setup.exe'];
  const files = names.map((url) => {
    fs.writeFileSync(path.join(dir, url), url);
    return { url, size: url.length, sha512: createHash('sha512').update(url).digest('base64') };
  });
  const version = '1.2.3';
  const feed = { version, files, path: files[0].url, sha512: files[0].sha512 };
  const suffix = platform === 'linux' ? '-linux.yml' : '.yml';
  const feeds = { ['latest' + suffix]: feed, ['beta' + suffix]: structuredClone(feed) };
  const check = () => checkRelease(dir, platform, version, (file) => feeds[path.basename(file)]);
  return { check, feeds, dir };
}

test('Windows release checks both channels against the installer and version', async (t) => {
  const { check, feeds, dir } = fixture(t, 'win32');
  await check();
  feeds['beta.yml'].version = '1.2.4-beta.1';
  await assert.rejects(check(), /beta.yml: expected version/);
  feeds['beta.yml'].version = '1.2.3';
  fs.writeFileSync(path.join(dir, 'ONE.GY-Desktop-Setup.exe'), 'XNE.GY-Desktop-Setup.exe');
  await assert.rejects(check(), /latest.yml: mismatch/);
});

test('Linux feeds require each exact installer URL once on each channel', async (t) => {
  const { check, feeds } = fixture(t, 'linux');
  await check();
  const { files } = feeds['latest-linux.yml'];
  const rpm = files.pop();
  await assert.rejects(check(), /missing onegy-desktop.x86_64.rpm/);
  files.push({ ...rpm, url: rpm.url + '.old' });
  await assert.rejects(check(), /unexpected or duplicate URL/);
  files[2] = rpm;
  feeds['beta-linux.yml'].files.push(rpm);
  await assert.rejects(check(), /beta-linux.yml: unexpected or duplicate URL/);
  delete feeds['beta-linux.yml'];
  await assert.rejects(check(), /beta-linux.yml: expected version/);
});

test('Linux feed cannot contradict the artifact size or legacy digest', async (t) => {
  const { check, feeds } = fixture(t, 'linux');
  feeds['beta-linux.yml'].files[1].size++;
  await assert.rejects(check(), /beta-linux.yml: mismatch for onegy-desktop_amd64.deb/);
  feeds['beta-linux.yml'].files[1].size--;
  feeds['latest-linux.yml'].sha512 = 'stale';
  await assert.rejects(check(), /inconsistent legacy/);
});
