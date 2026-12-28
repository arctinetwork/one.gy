if (location.origin !== 'https://one.gy' || !/^\/files(?:\/folder\/\d+)?\/?$/.test(location.pathname)) throw Error('Open Files first');
const c = window.OneGyCrypto;
if (!c) throw Error('Waiting for Files');
async function request(path, options = {}) {
  const r = await fetch(path, {cache:'no-store',redirect:'error',headers:{'X-Requested-With':'XMLHttpRequest'},...options});
  const data = await r.json();
  if (!r.ok || data.error) throw Error(data.error || `HTTP ${r.status}`);
  return data;
}
const k = await request('/api/keys');
const master = await c.getMasterKeyFromSession();
if (!master || !k.public_key) throw Error('Unlock encryption in Files');
const id = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(k.public_key))), x=>x.toString(16).padStart(2,'0')).join('');
if (job.check) return id;
if (id !== job.account) throw Error('Account changed');
if (job.enroll && (!k.username || !k.auth_token_salt || !k.encrypted_master_key || !k.master_key_nonce)) throw Error('Split-key sign-in required');
const csrf = document.querySelector('meta[name="csrf-token"]').content;
function form(fields){const f=new FormData(); for(const [key,value] of Object.entries({...fields,csrf_token:csrf})) f.append(key,value); return f;}
async function folder(parent,name){
  const list = await request('/files/list'+(parent ? '/'+parent : ''));
  for(const d of list.folders){
    if(!d.encrypted_name_key) continue;
    const key = await c.unwrapFolderNameKey(d.encrypted_name_key,d.name_key_nonce,master);
    if(await c.decryptFolderName(d.encrypted_name,d.name_nonce,key) === name) return d.id;
  }
  const key = await c.generateFolderNameKey();
  const enc = await c.encryptFolderName(name,key), wrap = await c.wrapFolderNameKey(key,master);
  const result = await request('/folder/create',{method:'POST',body:form({parent_id:parent??'null',name:'encrypted',encrypted_name:enc.encryptedName,name_nonce:enc.nameNonce,encrypted_name_key:wrap.encryptedNameKey,name_key_nonce:wrap.nonce})});
  return result.folder_id;
}
if (job.enroll) {
  const folderID = await folder(null,'iPhone Backup');
  if (!Number.isSafeInteger(folderID) || folderID <= 0) throw Error('Invalid destination');
  return {account:id, username:k.username, folderID, salt:k.auth_token_salt,
          wrapped:k.encrypted_master_key, nonce:k.master_key_nonce};
}
const parts = window.oneBackupParts;
delete window.oneBackupParts;
if (!parts || parts.uid !== job.uid) throw Error('Transfer interrupted');
const file = new File(parts.data,job.name);
if (file.size !== job.size) throw Error('Size mismatch');
let parent=null;
for(const name of ['iPhone Backup',...job.path.split('/').slice(0,-1)]){
  parent=await folder(parent,name);
  if(!Number.isSafeInteger(parent)||parent<=0) throw Error('Invalid destination');
}
const key = await c.generateFileKey();
const data = await c.encryptFileData(file,key,()=>{});
const wrap = await c.wrapFileKeyWithMasterKey(key,master), enc = await c.encryptFileName(file.name,key);
const body = form({folder_id:parent,e2e:'true',encrypted_file_key:wrap.encryptedFileKey,file_key_nonce:wrap.nonce,encrypted_name:enc.encryptedName,name_nonce:enc.nameNonce,stored_extension:c.extractExtension(file.name),files:new File([data],'encrypted.bin',{type:'application/octet-stream'}),file_id:job.uid,upload_id:job.uid,is_temp:'false'});
const receipt=await request('/upload',{method:'POST',headers:{'X-Upload-Id':job.uid},body});
if(!receipt.file_id) throw Error('Missing confirmation');
return String(receipt.file_id);
