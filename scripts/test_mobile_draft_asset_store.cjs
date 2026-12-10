// Real Chrome IndexedDB/Blob transactions; store foundation, not composer integration.
const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 let browser,server;
 try{
  server=http.createServer((req,res)=>{
   if(req.url==='/'){res.setHeader('Content-Type','text/html');return res.end(fs.readFileSync('apps/mobile/index.html'))}
   if(req.url==='/assets/markdown-it.min.js'){res.setHeader('Content-Type','application/javascript');return res.end(fs.readFileSync('apps/mobile/vendor/markdown-it.min.js'))}
   res.setHeader('Content-Type','application/json');res.end('{}');
  });await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [390,1280]){
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   try{
    await page.goto('http://127.0.0.1:'+server.address().port);
    const result=await page.evaluate(async()=>{
     const store=new AttachmentDraftStore('synthetic-draft-store'),scope=['alice','machine:a','codex','thread:a'],bob=['bob',...scope.slice(1)],other=['alice','machine:b','claude','thread:a'],id='a'.repeat(32);
     const check=(condition,message)=>{if(!condition)throw new Error(message)},reject=async(promise,label)=>{try{await promise}catch{return}throw new Error('expected rejection: '+label)};
     const bytes=new Uint8Array(2*1024*1024).fill(91),file=new File([bytes],'原件.bin',{type:'application/octet-stream',lastModified:1234});
     const metadata=await store.put(scope,id,'file',file);check(metadata.size===bytes.length,'committed size');
     const rows=await store.list(scope);check(rows.length===1&&!('file' in rows[0])&&!('body' in rows[0]),'metadata list has no original blob');
     check((await store.list(bob)).length===0,'account isolation');await reject(store.read(bob,id),'other owner');
     const restored=await store.read(scope,id);check(restored.file.name===file.name&&restored.file.lastModified===1234,'file metadata');check(await store.digest(restored.file)===metadata.sha256,'cold bytes');
     const stalePeer=new AttachmentDraftStore('synthetic-draft-store'),staleCopy=await stalePeer.read(scope,id);
     await store.remove(scope,id);await reject(stalePeer.put(scope,id,'file',staleCopy.file,{existing:true}),'a retired draft cannot be recreated by another window');check((await store.list(scope)).length===0,'retired identity stays absent');await stalePeer.close();await store.put(scope,id,'file',file);
     const delayedPeer=new AttachmentDraftStore('synthetic-draft-store');let releasePeer,enterPeer;const enteredPeer=new Promise(resolve=>enterPeer=resolve),peerGate=new Promise(resolve=>releasePeer=resolve),peerDigest=delayedPeer.digest.bind(delayedPeer);
     delayedPeer.digest=async blob=>{enterPeer();await peerGate;return peerDigest(blob)};const priorClear=delayedPeer.put(scope,'e'.repeat(32),'file',file);await enteredPeer;await store.clear(scope);releasePeer();await reject(priorClear,'a write started before another window clear cannot reappear');check((await store.list(scope)).length===0,'cross-window clear generation wins');await delayedPeer.close();await store.put(scope,id,'file',file);
     let legacyClosed=false;const legacy=await new Promise((resolve,reject)=>{const request=indexedDB.open('synthetic-legacy-drafts',1);request.onupgradeneeded=()=>{request.result.createObjectStore('metadata',{keyPath:'key'}).createIndex('scope','scope');request.result.createObjectStore('bodies')};request.onsuccess=()=>resolve(request.result);request.onerror=reject});
     await new Promise((resolve,reject)=>{const tx=legacy.transaction(['metadata','bodies'],'readwrite');tx.objectStore('metadata').put(metadata);tx.objectStore('bodies').put(file,metadata.key);tx.oncomplete=resolve;tx.onerror=reject});legacy.onversionchange=()=>{legacyClosed=true;legacy.close()};const upgraded=new AttachmentDraftStore('synthetic-legacy-drafts');check((await upgraded.read(scope,id)).metadata.sha256===metadata.sha256&&legacyClosed,'v1 upgrade preserves originals and closes the old connection');await upgraded.close();
     await store.close();const reopened=new AttachmentDraftStore('synthetic-draft-store');check((await reopened.read(scope,id)).metadata.sha256===metadata.sha256,'fresh instance recovery');
     await reopened.put(bob,id,'file',new File(['bob'],'same.bin'));await reopened.put(other,id,'file',new File(['other'],'same.bin'));
     await reject(reopened.put(scope,id,'file',new File(['different'],'原件.bin')),'identity overwrite');check((await reopened.read(scope,id)).metadata.sha256===metadata.sha256,'failed replacement preserves original');
     let activeReads=0,maxReads=0;const originalDigest=reopened.digest.bind(reopened);
     reopened.digest=async blob=>{activeReads++;maxReads=Math.max(maxReads,activeReads);try{await new Promise(resolve=>setTimeout(resolve,20));return await originalDigest(blob)}finally{activeReads--}};
     await Promise.all([reopened.read(scope,id),reopened.read(scope,id)]);check(maxReads===1,'one original recovery buffer at a time');reopened.digest=originalDigest;
     const parallel=new AttachmentDraftStore('synthetic-draft-store'),large=new File([new Uint8Array(17*1024*1024)],'large.bin');
     const raced=await Promise.allSettled([reopened.put(scope,'c'.repeat(32),'file',large),parallel.put(scope,'d'.repeat(32),'file',large)]);
     check(raced.filter(row=>row.status==='fulfilled').length===1&&raced.filter(row=>row.status==='rejected').length===1,'scope byte budget is atomic across independent store instances');
     await reopened.remove(scope,'c'.repeat(32));await parallel.remove(scope,'d'.repeat(32));await parallel.close();
     const prototype=IDBObjectStore.prototype,original=prototype.put;
     prototype.put=function(...args){if(this.name==='bodies')throw new DOMException('synthetic full disk','QuotaExceededError');return original.apply(this,args)};
     try{await reject(reopened.put(scope,'b'.repeat(32),'file',file),'quota rollback')}finally{prototype.put=original}
     check((await reopened.list(scope)).length===1,'quota transaction leaves no phantom metadata');check(file.size===bytes.length,'caller still owns original');
     await reopened.transaction('readwrite',tx=>tx.objectStore('bodies').put(new Blob([new Uint8Array(bytes.length)],{type:file.type}),reopened.key(scope,id)));
     await reject(reopened.read(scope,id),'same length byte corruption');
     await reopened.remove(scope,id);check((await reopened.list(scope)).length===0,'explicit removal');
     let release,entered;const started=new Promise(resolve=>entered=resolve),gate=new Promise(resolve=>release=resolve),digest=reopened.digest.bind(reopened);
     reopened.digest=async blob=>{entered();await gate;return digest(blob)};
     const putting=reopened.put(scope,id,'file',file);await started;const removing=reopened.remove(scope,id);release();await putting;await removing;
     check((await reopened.list(scope)).length===0,'late put cannot resurrect an explicit remove');
     reopened.digest=digest;await reopened.put(scope,id,'file',file);await reopened.clear(scope);
     check((await reopened.list(scope)).length===0&&(await reopened.list(bob)).length===1&&(await reopened.list(other)).length===1,'scope clear preserves other owners and machines');
     await reopened.close();return {bytes:bytes.length,checks:'commit/cold/reopen/owner/machine/identity/quota/hash/remove race/scoped clear'};
    });
    assert.deepEqual(errors,[]);console.log('PASS draft asset transactions',width,JSON.stringify(result));
   }finally{await context.close()}
  }
 }finally{if(browser)await browser.close();if(server)await new Promise(resolve=>server.close(resolve))}
})().catch(e=>{console.error(e);process.exitCode=1});
