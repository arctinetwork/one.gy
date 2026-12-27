// Check each platform before uploading. Both channels on the latest GitHub
// release must describe the same installers, including all three Linux formats.
'use strict';

const { createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const installers = {
  win32: ['ONE.GY-Desktop-Setup.exe'],
  linux: ['ONE.GY-Desktop-x86_64.AppImage', 'onegy-desktop_amd64.deb', 'onegy-desktop.x86_64.rpm'],
};

async function checkRelease(dir, platform, version, readFeed) {
  const expected = new Map();
  for (const name of installers[platform]) {
    const file = path.join(dir, name);
    const size = fs.statSync(file).size;
    if (!size) throw new Error(`empty installer: ${name}`);
    const hash = createHash('sha512');
    for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
    expected.set(name, { size, sha512: hash.digest('base64') });
  }

  for (const channel of ['latest', 'beta']) {
    const name = `${channel}${platform === 'linux' ? '-linux' : ''}.yml`;
    const feed = readFeed(path.join(dir, name));
    if (feed?.version !== version) throw new Error(`${name}: expected version ${version}`);
    if (!Array.isArray(feed.files)) throw new Error(`${name}: missing files`);
    const missing = new Set(expected.keys());
    for (const file of feed.files) {
      if (!missing.delete(file.url)) throw new Error(`${name}: unexpected or duplicate URL ${file.url}`);
      const { size, sha512 } = expected.get(file.url);
      if (file.sha512 !== sha512 || ('size' in file && file.size !== size)) {
        throw new Error(`${name}: mismatch for ${file.url}`);
      }
    }
    if (missing.size) throw new Error(`${name}: missing ${[...missing].join(', ')}`);
    if ('path' in feed || 'sha512' in feed) {
      const legacy = expected.get(feed.path);
      if (!legacy || legacy.sha512 !== feed.sha512) throw new Error(`${name}: inconsistent legacy path or sha512`);
    }
  }
}

if (require.main === module) {
  const yaml = require('js-yaml');
  checkRelease(path.join(__dirname, '..', 'dist'), process.platform, process.argv[2],
    (file) => yaml.load(fs.readFileSync(file, 'utf8'))).catch((err) => {
    console.error(err.message);
    process.exitCode = 1;
  });
}

module.exports = { checkRelease };
