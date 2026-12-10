// Controlled late image completion during a real older-button pointer press; no model/backend writes.
const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH});
 try{for(const width of [390,1280]){
  const page=await browser.newPage({viewport:{width,height:900}});page.setDefaultTimeout(7000);const tid='11111111-1111-4111-a111-111111111111';let releaseImage,imageRequested=false,olderReads=0;
  const gate=new Promise(resolve=>releaseImage=resolve);await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url()),p=url.pathname;
   if(p==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
   if(p==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
   if(p==='/api/preferences')return route.fulfill({json:{user:'alice',revision:1,settings:{theme:'gemini-light',sendMode:'confirm',runningSend:'queued',fastDelivery:'queue'}}});
   if(p==='/api/codex/projects')return route.fulfill({json:{provider:'codex',desktop_ui:true,providers:[{id:'codex',ready:true}],projects:[{id:'p',provider:'codex',name:'Synthetic history',threads:[{id:tid,provider:'codex',title:'Older race',status:{type:'idle'}}]}]}});
   if(p.endsWith('/image')){imageRequested=true;await gate;return route.fulfill({contentType:'image/png',body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=','base64')})}
   if(p==='/api/codex/threads/'+tid){if(url.searchParams.has('cursor')){olderReads++;return route.fulfill({json:{messages:[{id:'older-record',role:'assistant',text:'OLDER RECOVERED'}],next_cursor:null}})}return route.fulfill({json:{messages:[...Array.from({length:20},(_,i)=>({id:'row-'+i,role:'assistant',text:'Synthetic row '+i+'\n'+('filler\n'.repeat(5))})),{id:'image',role:'assistant',text:'![late](late.png)'}],next_cursor:'older'}})}
   return route.fulfill({json:{}});
  });
  try{
   await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>accountPreferencesUser==='alice');await page.locator('.thread:visible').filter({hasText:'Older race'}).click();await page.waitForFunction(()=>!historyBusy);
   for(let n=0;!imageRequested&&n<100;n++)await page.waitForTimeout(20);assert(imageRequested);
   await page.locator('#older').scrollIntoViewIfNeeded();const bounds=await page.locator('#older').boundingBox();
   // Model a queued autoscroll intent from initial hydration before the scroll listener catches up.
   await page.evaluate(()=>stickToBottom=true);await page.mouse.move(bounds.x+bounds.width/2,bounds.y+bounds.height/2);await page.mouse.down();releaseImage();
   await page.waitForFunction(()=>document.querySelector('img[data-local-image-path]')?.naturalWidth===1);await page.mouse.up();
   await page.waitForFunction(()=>document.getElementById('messages').textContent.includes('OLDER RECOVERED'));assert.equal(olderReads,1);console.log('PASS late image cannot displace an older-history pointer activation',width);
  }finally{releaseImage();await page.unrouteAll({behavior:'wait'});await page.close()}
 }}finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
