// Before syncs.create there is no sync id for syncs.ignoreRules. Read only
// the selected root's rules, never a symlink or special file. null = absent.
'use strict';

const fs = require('fs/promises');
const path = require('path');

async function readIgnoreRules(root) {
  if (typeof root !== 'string' || !path.isAbsolute(root)) throw new Error('Choose an absolute folder path.');
  const file = path.join(root, '.onegyignore');
  const st = await fs.lstat(file).catch((err) => {
    if (err.code === 'ENOENT') return null;
    throw err;
  });
  if (!st) return null;
  if (!st.isFile()) throw new Error('.onegyignore must be a regular file, not a link or folder.');
  if (st.size > 1024 * 1024) throw new Error('.onegyignore is too large to edit (maximum 1 MB).');
  const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK } = fs.constants;
  const handle = await fs.open(file, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
  try {
    const opened = await handle.stat();
    if (!opened.isFile() || opened.dev !== st.dev || opened.ino !== st.ino || opened.size !== st.size) {
      throw new Error('.onegyignore changed while opening it. Try again.');
    }
    const bytes = await handle.readFile();
    if (bytes.length !== st.size) throw new Error('.onegyignore changed while reading it. Try again.');
    return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
  } finally {
    await handle.close();
  }
}

module.exports = { readIgnoreRules };
