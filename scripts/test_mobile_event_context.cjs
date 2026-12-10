// Current page, visible session opening; controlled EventSource/account/epoch boundaries.
const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const tid='11111111-1111-4111-a111-111111111111';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
 try{for(const width of [390,1280]){
  const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage(),errors=[];let account='alice',holdHistory=false,releaseHistory,historyStarted;page.setDefaultTimeout(6000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.syntheticStreams=[];window.EventSource=class extends EventTarget{constructor(url){super();this.url=url;this.readyState=1;window.syntheticStreams.push(this)}close(){this.readyState=2}}});
  await page.route('**/*',async route=>{const path=new URL(route.request().url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
   if(path==='/api/preferences')return route.fulfill({json:{user:account,revision:1,settings:{theme:'gemini-light',sendMode:'confirm',runningSend:'queued',fastDelivery:'queue'}}});
   if(path==='/api/codex/projects')return route.fulfill({json:{provider:'codex',desktop_ui:true,providers:[{id:'codex',ready:true}],projects:[{id:'p',name:'Synthetic events',provider:'codex',threads:[{id:tid,title:'Event context',provider:'codex',model:'default',status:{type:'idle'}}]}]}});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',provider:'codex'}]}});
   if(path.includes('/attachments/'))return route.fulfill({contentType:'image/png',body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=','base64')});
   if(path.includes('/threads/')){if(holdHistory){holdHistory=false;historyStarted=true;await new Promise(resolve=>releaseHistory=resolve);return route.fulfill({json:{messages:[{id:'old-owner-history',role:'assistant',text:'STALE OWNER HISTORY'}],next_cursor:null}})}return route.fulfill({json:{messages:[{id:account+'-history',role:'assistant',text:account+' PRIVATE HISTORY',attachments:[{id:(account==='alice'?'a':'b').repeat(32),kind:'image',name:account+' synthetic.png',mime_type:'image/png',size:68}]}],next_cursor:null}})}
   return route.fulfill({json:{}});
  });
  try{
   await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>accountPreferencesUser==='alice');await page.locator('.thread:visible').filter({hasText:'Event context'}).first().click();
   await page.getByText('alice PRIVATE HISTORY',{exact:true}).waitFor();await page.waitForFunction(()=>document.querySelector('#messages img')?.naturalWidth===1);await page.locator('.forward-message').first().click();assert.equal(await page.locator('#forwardSelectionBar').isVisible(),true);await page.locator('#reply').fill('keep unsent text');await page.evaluate(()=>window.priorEventStream=eventStream);
   await page.waitForFunction(()=>!historyBusy);holdHistory=true;await page.evaluate(()=>{prefetchCache.clear();void loadHistory(false)});for(let n=0;!historyStarted&&n<100;n++)await page.waitForTimeout(20);assert(historyStarted,'old-owner history request is in flight');
   account='bob';await page.evaluate(()=>syncAccountPreferences());
   assert(!await page.locator('#messages').innerText().then(t=>t.includes('alice PRIVATE HISTORY')),'confirmed account switch removes the previous history immediately');
   assert.equal(await page.locator('#reply').inputValue(),'','new account does not inherit old text draft');assert.equal(await page.locator('[data-attachment-id="'+ 'a'.repeat(32)+'"]').count(),0,'old account image is removed');assert.equal(await page.locator('#forwardSelectionBar').isVisible(),false,'previous account selection is retired');
   const staleResponse=page.waitForResponse(r=>r.url().includes('/threads/')&&r.status()===200);releaseHistory();await staleResponse;await page.waitForTimeout(150);
   assert(!await page.locator('#messages').innerText().then(t=>t.includes('STALE OWNER HISTORY')),'old-owner history cannot be rendered or cached as the new owner');
   await page.evaluate(id=>window.priorEventStream.dispatchEvent(new MessageEvent('stream',{data:JSON.stringify({thread_id:id,id:'foreign-stream',op:'delta',role:'assistant',delta:'STALE ACCOUNT EVENT'})})),tid);
   assert(!await page.locator('#messages').innerText().then(t=>t.includes('STALE ACCOUNT EVENT')),'old account transport cannot append into the current view');
   await page.getByText('bob PRIVATE HISTORY',{exact:true}).waitFor();await page.waitForFunction(()=>document.querySelector('#messages img')?.naturalWidth===1);
   fs.mkdirSync('artifacts/history-owner',{recursive:true});await page.screenshot({path:'artifacts/history-owner/bob-'+width+'.png'});
   await page.locator('#reply').fill('bob private draft');
   // A hover/background prefetch must not relabel an old owner's rows as the new owner.
   historyStarted=false;holdHistory=true;await page.evaluate(id=>{threadCache.delete(id);prefetchCache.clear();void prefetchThread(id)},tid);for(let n=0;!historyStarted&&n<100;n++)await page.waitForTimeout(20);assert(historyStarted,'old-owner prefetch is in flight');
   account='alice';await page.evaluate(()=>syncAccountPreferences());const prefetchResponse=page.waitForResponse(r=>r.url().includes('/threads/')&&r.status()===200);releaseHistory();await prefetchResponse;await page.waitForTimeout(150);
   assert(!await page.evaluate(id=>cachedThreadEntry(id)?.messages.some(item=>item.text==='STALE OWNER HISTORY'),tid),'old-owner prefetch cannot populate current-owner cache');
   await page.waitForFunction(()=>document.getElementById('messages').textContent.includes('alice PRIVATE HISTORY'));
   assert(!await page.locator('#messages').innerText().then(t=>t.includes('bob PRIVATE HISTORY')),'returning owner receives its own history');
   const switched=await page.evaluate(()=>{const old=eventStream;machineEpoch++;old.dispatchEvent(new MessageEvent('stream',{data:JSON.stringify({thread_id:selectedThread.id,id:'old-epoch',op:'delta',role:'assistant',delta:'STALE EPOCH EVENT'})}));startEvents();return old!==eventStream});assert(switched,'same UUID after epoch change requires a fresh event transport');
   assert(!await page.locator('#messages').innerText().then(text=>text.includes('STALE EPOCH EVENT')),'old epoch must be rejected even before its transport is replaced');
   await page.evaluate(id=>{const current=eventStream;current.dispatchEvent(new MessageEvent('stream',{data:JSON.stringify({thread_id:id,id:'current-stream',op:'delta',role:'assistant',delta:'CURRENT EVENT'})}))},tid);
   await page.waitForFunction(()=>document.getElementById('messages').textContent.includes('CURRENT EVENT'));
   assert.equal(await page.locator('#reply').inputValue(),'keep unsent text');assert.deepEqual(errors,[]);console.log('PASS delayed history/prefetch and event account/epoch isolation with current stream delivery',width);
  }finally{await context.close()}
 }}finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
