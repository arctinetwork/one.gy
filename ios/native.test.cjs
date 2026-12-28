// Run on macOS with Node 20+ and Swift.
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const c = require('../static/crypto.js');

async function run(root) {
  const bin = join(root,'BackupTests');
  execFileSync('swiftc',['Enrollment.swift','BackupQueue.swift','Transfer.swift','Seal.swift','BackupTests.swift','-o',bin],{cwd:__dirname});
  const master = await c.importRecoveryKey(Buffer.from(Array.from({length:32},(_,i)=>i)).toString('base64'));
  const keys = await c.deriveAuthAndWrappingKeys('interop sample 🗝');
  const wrap = await c.wrapMasterKey(master,keys.wrappingKey,keys.salt);
  const example = {username:'sample',account:'test',folderID:1,salt:keys.salt,proof:keys.authToken,
                   wrapped:wrap.encryptedMasterKey,nonce:wrap.nonce};
  process.stdout.write(execFileSync(bin,[],{input:JSON.stringify(example)}));
}
const root = fs.mkdtempSync(join(tmpdir(),'native-'));
run(root).finally(()=>fs.rmSync(root,{recursive:true,force:true}));
