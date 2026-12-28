'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { FEED_URL, feedVersion, isNewer } = require('../src/main/updater');

test('desktop, system packages and site use the same personal fork', () => {
  const repo = 'https://github.com/arctinetwork/one.gy';
  const feed = repo + '/releases/latest/download';
  const read = (name) => fs.readFileSync(path.join(__dirname, '..', name), 'utf8').replace(/\r\n/g, '\n');
  assert.equal(FEED_URL, feed);
  assert.ok(read('electron-builder.yml').includes('url: ' + feed + '\n'));
  assert.ok(read('build/linux/update-system.sh').includes('FEED=' + feed + '\n'));
  assert.ok(read('../../src/app/225_desktop_pages.py').includes("DESKTOP_REPO_URL = '" + repo + "'"));
});

test('feedVersion reads latest-linux.yml', () => {
  assert.equal(feedVersion("version: 0.5.1\nfiles:\n  - url: onegy-desktop_amd64.deb\n"), '0.5.1');
  assert.equal(feedVersion("version: '1.2.3'\n"), '1.2.3');
  assert.equal(feedVersion('files: []\n'), null);
});

test('isNewer compares major.minor.patch numerically', () => {
  assert.ok(isNewer('0.5.1', '0.5.0'));
  assert.ok(isNewer('0.10.0', '0.9.9'));
  assert.ok(!isNewer('0.5.0', '0.5.0'));
  assert.ok(!isNewer('0.4.9', '0.5.0'));
  assert.ok(!isNewer('garbage', '0.5.0'));
});
