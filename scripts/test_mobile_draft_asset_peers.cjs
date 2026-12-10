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
   const context=await browser.newContext({viewport:{width,height:900}});await context.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   const one=await context.newPage(),two=await context.newPage(),errors=[],posts=[];
   for(const page of [one,two]){page.setDefaultTimeout(10000);page.on('pageerror',error=>errors.push(error.message));page.on('request',request=>{if(request.method()==='POST')posts.push(request.url())})}
   const open=async(page,letter)=>{if(await page.locator('#back').isVisible())await page.locator('#back').click();await page.locator('.thread:visible').filter({hasText:'Draft '+letter}).first().click()};
   const start=async page=>{await page.goto('http://127.0.0.1:'+server.address().port);await page.waitForFunction(()=>accountPreferencesUser==='alice');await open(page,'A')};
   const ready=page=>page.waitForFunction(()=>composerFiles()[0]?.data&&composerFiles()[0]?.stored&&!composerFiles()[0]?.staging&&!composerFiles()[0]?.storageError);
   const bytes=Buffer.alloc(2*1024*1024,91),hash=crypto.createHash('sha256').update(bytes).digest('hex');
   const add=async page=>{await page.locator('#attachmentAdd').click();const [chooser]=await Promise.all([page.waitForEvent('filechooser'),page.locator('#attachmentFile').click()]);await chooser.setFiles({name:'合成跨窗口原件.bin',mimeType:'application/octet-stream',buffer:bytes})};
   try{
    await start(one);await add(one);await ready(one);const oldId=await one.evaluate(()=>composerFiles()[0].id);
    await start(two);await ready(two);assert.equal(await two.evaluate(()=>composerFiles()[0].id),oldId);
    await one.locator('[aria-label="移除文件"]').click();await one.evaluate(()=>draftAssetStore.writes);
    await open(two,'B');await open(two,'A');await two.waitForFunction(()=>composerFiles()[0]?.storageRetired&&!composerFiles()[0]?.staging);
    assert.equal(await two.evaluate(()=>composerFiles()[0].file.size),bytes.length);
    assert.equal(await two.evaluate(async()=> (await draftAssetStore.list(draftDiskScope(imageDraftKey()))).length),0);
    await two.getByText('作为新附件暂存',{exact:true}).waitFor();
    fs.mkdirSync('artifacts/draft-persistence',{recursive:true});await two.screenshot({path:'artifacts/draft-persistence/peer-retired-'+width+'.png'});
    await two.getByText('作为新附件暂存',{exact:true}).click();await ready(two);const newId=await two.evaluate(()=>composerFiles()[0].id);assert.notEqual(newId,oldId);
    assert.equal(await two.evaluate(async()=> (await draftAssetStore.list(draftDiskScope(imageDraftKey())))[0].id),newId);
    await one.reload();await one.waitForFunction(()=>accountPreferencesUser==='alice');await open(one,'A');await ready(one);assert.equal(await one.evaluate(()=>composerFiles()[0].id),newId);
    const encoded=await one.evaluate(()=>composerFiles()[0].data.split(',')[1]);assert.equal(crypto.createHash('sha256').update(Buffer.from(encoded,'base64')).digest('hex'),hash);
    await two.locator('#clear').click();await two.evaluate(()=>draftAssetStore.writes);
    // A new original whose digest began before a peer clear is retained, never silently persisted.
    await two.evaluate(()=>{window.originalDigest=draftAssetStore.digest.bind(draftAssetStore);draftAssetStore.digest=async blob=>{window.peerDigestEntered=true;await new Promise(resolve=>window.releasePeerDigest=resolve);return window.originalDigest(blob)}});
    await add(two);await two.waitForFunction(()=>window.peerDigestEntered);
    await one.locator('#clear').click();await one.evaluate(()=>draftAssetStore.writes);await two.evaluate(()=>window.releasePeerDigest());
    await two.waitForFunction(()=>composerFiles()[0]?.storageError&&!composerFiles()[0]?.staging);
    assert.match(await two.locator('.attachment-storage-warning').innerText(),/上下文在其他窗口已变化/);
    assert.equal(await two.evaluate(()=>composerFiles()[0].file.size),bytes.length);
    assert.equal(await two.evaluate(async()=> (await draftAssetStore.list(draftDiskScope(imageDraftKey()))).length),0);
    assert.deepEqual(errors,[]);assert.deepEqual(posts,[]);console.log('PASS cross-window draft retirement',width,{sameBytes:true,newIdentityOnExplicitRetry:true,clearRacePreservesOriginal:true,posts:0});
   }finally{await context.close()}
  }
 }finally{await browser?.close();await new Promise(resolve=>server?server.close(resolve):resolve())}
})().catch(error=>{console.error(error);process.exitCode=1});
