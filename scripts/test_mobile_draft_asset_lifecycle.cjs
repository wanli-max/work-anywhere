// Real loopback page and IndexedDB. Account/catalog are synthetic; no messages sent.
const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http'),crypto=require('node:crypto');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const A='11111111-1111-4111-a111-111111111111',B='22222222-2222-4222-a222-222222222222';
(async()=>{
 let browser,server,account='alice';
 try{
  server=http.createServer((req,res)=>{
   res.setHeader('Cache-Control','no-store');const path=new URL(req.url,'http://localhost').pathname;
   if(path==='/'){res.setHeader('Content-Type','text/html');return res.end(fs.readFileSync('apps/mobile/index.html'))}
   if(path==='/assets/markdown-it.min.js'){res.setHeader('Content-Type','application/javascript');return res.end(fs.readFileSync('apps/mobile/vendor/markdown-it.min.js'))}
   res.setHeader('Content-Type','application/json');
   if(path==='/api/preferences')return res.end(JSON.stringify({user:account,revision:1,settings:{theme:'gemini-light',sendMode:'confirm',runningSend:'queued',fastDelivery:'queue'}}));
   if(path==='/api/codex/projects')return res.end(JSON.stringify({provider:'codex',desktop_ui:true,providers:[{id:'codex',ready:true}],projects:[{id:'p',name:'Synthetic draft project',root:'C:/synthetic',provider:'codex',threads:[A,B].map((id,i)=>({id,title:'Draft '+(i?'B':'A'),provider:'codex',model:'default',status:{type:'idle'}}))}]}));
   if(path==='/api/codex/models')return res.end(JSON.stringify({models:[{id:'default',provider:'codex',name:'Synthetic'}]}));
   if(path.includes('/threads/'))return res.end(JSON.stringify({messages:[],next_cursor:null}));
   res.end('{}');
  });await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [390,1280]){
   account='alice';const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage(),errors=[],posts=[];page.setDefaultTimeout(7000);
   page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.method()==='POST')posts.push(r.url())});
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   const open=async letter=>{if(await page.locator('#back').isVisible())await page.locator('#back').click();await page.locator('.thread:visible').filter({hasText:'Draft '+letter}).first().click()};
   const bytes=Buffer.alloc(2*1024*1024,91),hash=crypto.createHash('sha256').update(bytes).digest('hex');
   const add=async()=>{await page.locator('#attachmentAdd').click();const [chooser]=await Promise.all([page.waitForEvent('filechooser'),page.locator('#attachmentFile').click()]);await chooser.setFiles({name:'合成原件.bin',mimeType:'application/octet-stream',buffer:bytes})};
   const ready=()=>page.waitForFunction(()=>composerFiles()[0]?.data&&composerFiles()[0]?.stored&&!composerFiles()[0]?.staging);
   const checkBytes=async()=>{const encoded=await page.evaluate(()=>composerFiles()[0].data.split(',')[1]);assert.equal(crypto.createHash('sha256').update(Buffer.from(encoded,'base64')).digest('hex'),hash)};
   try{
    await page.goto('http://127.0.0.1:'+server.address().port);await page.waitForFunction(()=>accountPreferencesUser==='alice');await open('A');
    // Select via the native input event; no internal add method replaces the UI path.
    await add();await ready();await checkBytes();
    const original=await page.evaluate(()=>({key:imageDraftKey(),id:composerFiles()[0].id}));
    await open('B');await page.waitForFunction(key=>fileDrafts.get(key)[0].file===null,original.key);
    assert.equal(await page.evaluate(key=>fileDrafts.get(key)[0].data,original.key),null);
    await open('A');await ready();await checkBytes();assert.equal(await page.evaluate(()=>composerFiles()[0].id),original.id);
    await page.reload();await page.waitForFunction(()=>accountPreferencesUser==='alice');await open('A');await ready();await checkBytes();assert.equal(await page.evaluate(()=>composerFiles()[0].id),original.id);
    account='bob';await page.evaluate(()=>syncAccountPreferences());assert.equal(await page.evaluate(()=>composerAttachments().length),0);
    account='alice';await page.evaluate(()=>syncAccountPreferences());await ready();await checkBytes();
    await page.locator('[aria-label="移除文件"]').click();await page.evaluate(()=>draftAssetStore.writes);
    await page.reload();await page.waitForFunction(()=>accountPreferencesUser==='alice');await open('A');await page.waitForFunction(()=>draftDiskLoads.get(imageDraftKey())==='ready');assert.equal(await page.evaluate(()=>composerFiles().length),0);
    // A quota failure retains the only File, offers retry, and never starts a send.
    await page.evaluate(()=>{window.originalPut=IDBObjectStore.prototype.put;IDBObjectStore.prototype.put=function(...args){if(this.name==='bodies')throw new DOMException('synthetic quota','QuotaExceededError');return window.originalPut.apply(this,args)}});
    await add();await page.waitForFunction(()=>composerFiles()[0]?.storageError);
    await page.getByText('本地暂存失败，原文件仍保留在此页，请勿关闭页面。').waitFor();
    assert.equal(await page.evaluate(()=>composerFiles()[0].file.size),bytes.length);await checkBytes();
    await page.evaluate(()=>{IDBObjectStore.prototype.put=window.originalPut});await page.getByText('重试暂存',{exact:true}).click();await ready();
    // Slow persistence followed by explicit clear must not resurrect the original.
    await page.locator('#clear').click();await page.evaluate(()=>draftAssetStore.writes);
    await page.evaluate(()=>{window.originalDigest=draftAssetStore.digest.bind(draftAssetStore);draftAssetStore.digest=async blob=>{await new Promise(resolve=>window.releaseDraftWrite=resolve);return window.originalDigest(blob)}});
    await add();await page.waitForFunction(()=>typeof window.releaseDraftWrite==='function');await page.locator('#clear').click();
    await page.evaluate(async()=>{window.releaseDraftWrite();await draftAssetStore.writes;draftAssetStore.digest=window.originalDigest});
    await page.reload();await page.waitForFunction(()=>accountPreferencesUser==='alice');await open('A');await page.waitForFunction(()=>draftDiskLoads.get(imageDraftKey())==='ready');assert.equal(await page.evaluate(()=>composerFiles().length),0);
    const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=','base64');
    await page.locator('#attachmentAdd').click();const [photoChooser]=await Promise.all([page.waitForEvent('filechooser'),page.locator('#attachmentPhoto').click()]);await photoChooser.setFiles({name:'合成图片.png',mimeType:'image/png',buffer:png});
    const imageReady=()=>page.waitForFunction(()=>composerImages()[0]?.data&&composerImages()[0]?.stored&&!composerImages()[0]?.staging&&document.querySelector('#imageAttachments img')?.naturalWidth===1);
    await imageReady();const savedImage=await page.evaluate(()=>({key:imageDraftKey(),id:composerImages()[0].id,scope:composerImages()[0].diskScope,data:composerImages()[0].data}));
    await open('B');await page.waitForFunction(key=>imageDrafts.get(key)[0].file===null,savedImage.key);
    await page.evaluate(async row=>{await draftAssetStore.transaction('readwrite',tx=>tx.objectStore('bodies').put(new Blob([new Uint8Array(row.size)],{type:'image/png'}),draftAssetStore.key(row.scope,row.id)))},{...savedImage,size:png.length});
    await open('A');await page.getByText('本地附件草稿不可用或校验失败，可重试或重新选择原文件',{exact:true}).waitFor();
    assert.equal(await page.evaluate(()=>composerImages()[0].data),null,'corrupt disk bytes are never shown as an image');
    const retryBox=await page.getByText('重试读取',{exact:true}).boundingBox(),removeBox=await page.locator('[aria-label="删除图片"]').boundingBox();assert(retryBox.x+retryBox.width<=removeBox.x||removeBox.x+removeBox.width<=retryBox.x||retryBox.y+retryBox.height<=removeBox.y||removeBox.y+removeBox.height<=retryBox.y,'retry and remove hit targets must not overlap');
    fs.mkdirSync('artifacts/draft-persistence',{recursive:true});await page.screenshot({path:'artifacts/draft-persistence/corrupt-'+width+'.png'});
    await page.evaluate(async ({row,encoded})=>{await draftAssetStore.transaction('readwrite',tx=>tx.objectStore('bodies').put(new Blob([Uint8Array.from(atob(encoded),c=>c.charCodeAt(0))],{type:'image/png'}),draftAssetStore.key(row.scope,row.id)))},{row:savedImage,encoded:png.toString('base64')});
    await page.getByText('重试读取',{exact:true}).click();await imageReady();assert.equal(await page.evaluate(()=>composerImages()[0].data),savedImage.data);assert(!await page.locator('#composeError').innerText().then(text=>text.includes('本地附件草稿不可用')),'successful recovery clears only its own stale error');
    await page.screenshot({path:'artifacts/draft-persistence/recovered-'+width+'.png'});
    await page.locator('[aria-label="删除图片"]').click();await page.evaluate(()=>draftAssetStore.writes);
    // An old metadata batch cannot reinsert an explicitly cleared attachment.
    await page.evaluate(async ({scope,encoded})=>{await draftAssetStore.put(scope,'f'.repeat(32),'image',new File([Uint8Array.from(atob(encoded),c=>c.charCodeAt(0))],'late.png',{type:'image/png'}));window.originalList=draftAssetStore.list.bind(draftAssetStore);draftAssetStore.list=async value=>{const rows=await window.originalList(value);if(JSON.stringify(value)===JSON.stringify(scope))await new Promise(resolve=>window.releaseDraftMetadata=resolve);return rows};draftDiskLoads.delete(imageDraftKey())},{scope:savedImage.scope,encoded:png.toString('base64')});
    await open('B');await open('A');await page.waitForFunction(()=>typeof window.releaseDraftMetadata==='function');await page.locator('#reply').fill('do not omit pending originals');assert.equal(await page.locator('#send').isDisabled(),true,'restoring metadata must finish before capturing a send snapshot');await page.locator('#clear').click();
    await page.evaluate(async()=>{window.releaseDraftMetadata();await draftAssetStore.writes;draftAssetStore.list=window.originalList});await page.waitForTimeout(100);
    assert.equal(await page.evaluate(()=>composerAttachments().length),0,'clear invalidates the pending metadata snapshot');
    assert.equal(await page.evaluate(scope=>draftAssetStore.list(scope).then(rows=>rows.length),savedImage.scope),0);
    await page.evaluate(()=>{window.retryList=draftAssetStore.list.bind(draftAssetStore);draftAssetStore.list=async()=>{throw new Error('synthetic metadata read failure')};draftDiskLoads.delete(imageDraftKey())});await open('B');await open('A');await page.getByText('重试本地草稿',{exact:true}).waitFor();await page.evaluate(()=>{draftAssetStore.list=window.retryList});await page.getByText('重试本地草稿',{exact:true}).click();await page.waitForFunction(()=>draftDiskLoads.get(imageDraftKey())==='ready');
    assert.deepEqual(errors,[]);assert.equal(posts.length,0);console.log('PASS draft persistence lifecycle',width,'commit -> release -> restore/reload/owner -> remove/quota/retry/clear race; zero POST');
   }finally{await context.close()}
  }
 }finally{if(browser)await browser.close();if(server)await new Promise(resolve=>server.close(resolve))}
})().catch(e=>{console.error(e);process.exitCode=1});
