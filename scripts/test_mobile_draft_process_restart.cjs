// Real loopback page and IndexedDB. Account/catalog are synthetic; no messages sent.
const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http'),crypto=require('node:crypto');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const A='11111111-1111-4111-a111-111111111111',B='22222222-2222-4222-a222-222222222222';
(async()=>{
 let active,server,account='alice';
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
  const path=require('node:path');
  for(const width of [390,1280]){
   fs.mkdirSync('artifacts',{recursive:true});const root=path.resolve('artifacts'),profile=fs.mkdtempSync(path.join(root,'draft-restart-'));
   const bytes=Buffer.alloc(2*1024*1024,91),hash=crypto.createHash('sha256').update(bytes).digest('hex'),posts=[],errors=[];
   const launch=async()=>{
    active=await chromium.launchPersistentContext(profile,{executablePath:process.env.CHROME_PATH||undefined,viewport:{width,height:900}});
    const page=active.pages()[0]||await active.newPage();page.setDefaultTimeout(10000);page.on('pageerror',error=>errors.push(error.message));page.on('request',request=>{if(request.method()==='POST')posts.push(request.url())});
    await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
    await page.goto('http://127.0.0.1:'+server.address().port);await page.waitForFunction(()=>accountPreferencesUser==='alice');
    if(!await page.locator('#attachmentAdd').isVisible())await page.locator('.thread:visible').filter({hasText:'Draft A'}).first().click();
    return page;
   };
   try{
    const first=await launch();await first.locator('#attachmentAdd').click();const [picker]=await Promise.all([first.waitForEvent('filechooser'),first.locator('#attachmentFile').click()]);await picker.setFiles({name:'跨进程持久原件.bin',mimeType:'application/octet-stream',buffer:bytes});
    await first.waitForFunction(()=>composerFiles()[0]?.stored&&!composerFiles()[0]?.staging&&composerFiles()[0]?.data);
    const identity=await first.evaluate(()=>composerFiles()[0].id);await active.close();active=null;
    // This launches a new Chrome process with the same isolated disk profile.
    const second=await launch();await second.waitForFunction(()=>composerFiles()[0]?.stored&&composerFiles()[0]?.data);
    assert.equal(await second.evaluate(()=>composerFiles()[0].id),identity);const encoded=await second.evaluate(()=>composerFiles()[0].data.split(',')[1]);assert.equal(crypto.createHash('sha256').update(Buffer.from(encoded,'base64')).digest('hex'),hash);
    await second.locator('[aria-label="移除文件"]').click();await second.evaluate(()=>draftAssetStore.writes);await active.close();active=null;
    const third=await launch();await third.waitForFunction(()=>draftDiskLoads.get(imageDraftKey())==='ready');assert.equal(await third.evaluate(()=>composerFiles().length),0,'explicit removal remains absent after another process restart');
    assert.deepEqual(posts,[]);assert.deepEqual(errors,[]);console.log('PASS disk-profile Chrome process restart: original ID/SHA restored, explicit removal durable, zero POST',width);
   }finally{
    await active?.close();active=null;
    if(path.dirname(profile)!==root||!path.basename(profile).startsWith('draft-restart-'))throw Error('unexpected temporary profile path');
    fs.rmSync(profile,{recursive:true,force:true});
   }
  }
 }finally{await active?.close();await new Promise(resolve=>server?server.close(resolve):resolve())}
})().catch(error=>{console.error(error);process.exitCode=1});
