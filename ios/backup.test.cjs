const assert = require('node:assert/strict');
const c = require('../static/crypto.js');
const script = require('node:fs').readFileSync(__dirname+'/Backup.js','utf8');
const AsyncFunction = (async()=>{}).constructor;
const run = new AsyncFunction('job','window','location','document','fetch',script);
async function test(){
  const master = await c.generateMasterKey();
  const page = {OneGyCrypto:{...c,getMasterKeyFromSession:async()=>master}};
  const origin = {origin:'https://one.gy',pathname:'/files'};
  const folders = new Map();
  let uploads=0;
  async function fetch(path,{body}){
    const ok = value=>({ok:true,json:async()=>value});
    if(path==='/api/keys') return ok({public_key:'test',username:'test',auth_token_salt:'salt',encrypted_master_key:'wrapped',master_key_nonce:'nonce'});
    if(path.startsWith('/files/list')) return ok({folders:folders.get(path) || []});
    if(path==='/folder/create'){
      const id=folders.size+1, parent=body.get('parent_id');
      folders.set('/files/list'+(parent==='null'?'':'/'+parent),[{...Object.fromEntries(body),id}]);
      return ok({folder_id:id});
    }
    assert.equal(path,'/upload');
    assert.equal(body.get('folder_id'),'2');
    const key=await c.unwrapFileKeyWithMasterKey(body.get('encrypted_file_key'),body.get('file_key_nonce'),master);
    assert.equal(await c.decryptFileName(body.get('encrypted_name'),body.get('name_nonce'),key),'notes.txt');
    const plain=await c.decryptFileData(await body.get('files').arrayBuffer(),key,()=>{});
    assert.equal(Buffer.from(plain).toString(),'example');
    uploads++;
    return ok({file_id:'confirmed'});
  }
  const invoke=job=>run(job,page,origin,{querySelector:()=>({content:'test'})},fetch);
  const account=await invoke({check:true});
  await assert.rejects(invoke({account:'other'}),/Account changed/);
  for(let i=0;i<2;i++){
    const uid=crypto.randomUUID();
    page.oneBackupParts={uid,data:[Buffer.from('example')]};
    assert.equal(await invoke({uid,account,name:'notes.txt',path:'Docs/notes.txt',size:7}),'confirmed');
  }
  await assert.rejects(invoke({account:'other',enroll:true}),/Account changed/);
  assert.deepEqual(await invoke({account,enroll:true}),{account,username:'test',folderID:1,salt:'salt',wrapped:'wrapped',nonce:'nonce'});
  assert.equal(folders.size,2); assert.equal(uploads,2);
  console.log('PASS account guard, folder reuse, encrypted name and contents round trip');
}
test().catch(error=>{console.error(error);process.exitCode=1});
