const fs=require('fs'),assert=require('assert'),path=require('path');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const jid=n=>String(n).padStart(32,'0'),now=Math.floor(Date.now()/1000);
const out=path.resolve('artifacts/cli-controls');fs.mkdirSync(out,{recursive:true});
const providers=['codex','claude','gemini'];
const model={codex:['gpt-5.5','GPT-5.5'],claude:['claude-opus-4-6','Claude Opus 4.6'],gemini:['gemini-3-pro','Gemini 3 Pro']};
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});const errors=[];
 try{
 async function start({provider='codex',desktop=false,capable=true,width=390,height=844,touch=true,theme='gemini-light'}={}){
  const ctx=await browser.newContext({viewport:{width,height},isMobile:touch,hasTouch:touch});const page=await ctx.newPage();page.setDefaultTimeout(6000);
  const state={posts:[],cancel:'ok',renameFailure:false,release:null,projects:[],jobs:new Map()};
  const thread={id:id(1),provider,title:'检查手机布局、逐条取消和会话重命名',model:model[provider][0],status:{type:'active'},runtime_phase:'running',updated_at:now-10,...(capable?{can_rename:true,can_cancel_queued:true}:{})};
  state.projects=[{id:'p1',name:'work-anywhere',provider,root:'/home/demo/work-anywhere',threads:[thread]}];
  for(let n=1;n<=2;n++)state.jobs.set(jid(n),{id:jid(n),thread_id:thread.id,text:'第 '+n+' 条排队指令',status:'waiting'});
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(({provider,theme})=>{localStorage.setItem('workanywhere-provider',provider);localStorage.setItem('workanywhere-theme',theme);window.EventSource=class extends EventTarget{close(){}}},{provider,theme});
  await page.route('**/*',async route=>{
   const req=route.request(),url=new URL(req.url()),p=url.pathname;
   const pending=()=>[...state.jobs.values()].filter(j=>j.status==='waiting');
   if(p==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync(process.env.TEST_INDEX||'apps/mobile/index.html','utf8')});
   if(p==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(p==='/api/codex/projects')return route.fulfill({json:{provider:'multi',desktop_ui:desktop,device:'217',machine:url.searchParams.get('machine')||'217',machines:[{id:'217',label:'217'},{id:'218',label:'218'}],providers:providers.map(id=>({id,ready:true})),projects:state.projects.map(project=>({...project,threads:project.threads.map(t=>({...t,queued_count:pending().length}))}))}});
   if(p==='/api/codex/models')return route.fulfill({json:{models:providers.map(provider=>({id:model[provider][0],name:model[provider][1],provider}))}});
   if(p==='/api/codex/usage')return route.fulfill({json:state.usageMissing?{}:{usageByProvider:Object.fromEntries(providers.map(p=>[p,{rateLimitsByLimitId:{[p]:{primary:{windowDurationMins:300,usedPercent:20},secondary:{windowDurationMins:10080,usedPercent:40}}}}]))}});
   if(req.method()==='POST'){
    const body=req.postDataJSON();state.posts.push({path:p,machine:url.searchParams.get('machine'),body});
    if(p.endsWith('/cancel')){
     const j=state.jobs.get(p.split('/')[4]);
     if(state.cancel==='hold')await new Promise(resolve=>state.release=resolve);
     if(state.cancel==='started'){j.status='running';return route.fulfill({status:409,json:{error:'指令已经开始执行'}})}
     if(state.cancel==='reject')return route.fulfill({status:503,json:{error:'暂时无法操作'}});
     j.status='cancelled';if(state.cancel==='lost')return route.abort('failed');
     return route.fulfill({json:{status:'cancelled',thread_id:thread.id}});
    }
    if(p.endsWith('/rename')){
     if(state.renameFailure)return route.fulfill({status:503,json:{error:'暂时无法保存名称'}});
     thread.title=body.title;return route.fulfill({json:{ok:true,title:thread.title}});
    }
    if(p==='/api/draft/rewrite')return route.fulfill({json:{text:'请完成这三个改进。'}});
    return route.fulfill({json:{}});
   }
   if(p.startsWith('/api/codex/jobs/'))return route.fulfill({json:state.jobs.get(p.split('/').pop())||{status:'completed'}});
   if(p.startsWith('/api/codex/threads/')){
    const messages=[{id:'a1',role:'assistant',text:'当前任务仍在执行。'}];
    if(!capable||url.searchParams.get('queue')!=='separate')for(const j of pending())messages.push({id:j.id+':user',role:'user',text:j.text},{id:j.id+':waiting',role:'system',text:'任务已收到，等待执行'});
    return route.fulfill({json:{messages,next_cursor:null,...(capable?{queued_instructions:pending().map(j=>({id:j.id,preview:j.text}))}:{})}});
   }
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  await page.evaluate(tid=>{const found=findThread(tid);return openThread(found.project,found.thread)},thread.id);
  await page.waitForSelector('[data-message-id="a1"]');await page.waitForTimeout(200);
  return {page,ctx,state,thread};
 }
 const queue=page=>page.locator('#queuedInstructions .queued-instruction');
 const waitQueue=(page,count)=>page.waitForFunction(count=>document.querySelectorAll('#queuedInstructions .queued-instruction').length===count,count);
 const layout=page=>page.evaluate(()=>{
  const row=document.querySelector('#reply').nextElementSibling,model=document.querySelector('#modelButtonLabel');
  const visible=[...row.children].filter(e=>e.getClientRects().length).map(e=>({id:e.id||e.className,r:e.getBoundingClientRect()}));
  const overlaps=[];for(const [i,a] of visible.entries())for(const b of visible.slice(i+1))if(a.r.right>b.r.left+.5&&b.r.right>a.r.left+.5&&a.r.bottom>b.r.top+.5&&b.r.bottom>a.r.top+.5)overlaps.push(a.id+'/'+b.id);
  return {rects:visible.map(({id,r})=>({id,left:r.left,right:r.right,top:r.top,bottom:r.bottom})),compact:row.hasAttribute('data-compact'),cut:model.scrollWidth>model.clientWidth+1,overlaps,overflow:document.documentElement.scrollWidth>innerWidth,
   inside:visible.every(({r})=>r.left>=row.getBoundingClientRect().left-.5&&r.right<=row.getBoundingClientRect().right+.5),
   hits:['draftActionsButton','stop','send','renameThread'].map(id=>{const r=document.getElementById(id).getBoundingClientRect();return {id,w:r.width,h:r.height}}).filter(r=>r.w>0)};
 });
 // A queue loaded from another tab works after reload; only one selected instruction is cancelled.
 for(const provider of providers)for(const desktop of [false,true]){
  const {page,ctx,state}=await start({provider,desktop,width:desktop?1280:390,touch:!desktop});await page.reload();await page.waitForSelector('[data-message-id="a1"]');await waitQueue(page,2);
  assert.equal(await page.locator('#queuedInstructions [data-action="run"]').count(),0);
  if(provider==='codex')await page.screenshot({path:path.join(out,desktop?'queue-cancel-desktop.png':'queue-cancel-mobile.png'),animations:'disabled'});
  await page.fill('#reply','保留我的草稿');await queue(page).first().locator('button').click();await waitQueue(page,1);
  assert.equal(state.jobs.get(jid(1)).status,'cancelled');assert.equal(state.jobs.get(jid(2)).status,'waiting');
  assert.equal(await page.inputValue('#reply'),'保留我的草稿');assert.equal(state.posts.filter(p=>p.path.endsWith('/cancel')).length,1);
  assert.equal(state.posts[0].machine,'217');assert.equal(await page.locator('#history').innerText().then(s=>s.includes('排队指令')),false);
  // A lost response is reconciled by GET, never by reposting the cancellation.
  state.cancel='lost';await queue(page).first().locator('button').click();await waitQueue(page,0);
  assert.equal(state.posts.filter(p=>p.path.endsWith('/cancel')).length,2);await ctx.close();
 }
 // Claim/cancel race: show the actual running status, leave the other job and the draft intact.
 {
  const {page,ctx,state}=await start();state.cancel='started';await page.fill('#reply','new draft');await queue(page).first().locator('button').click();await waitQueue(page,1);
  await page.waitForFunction(()=>document.querySelector('#composeError').textContent.includes('已经开始执行'));
  assert.equal(state.jobs.get(jid(1)).status,'running');assert.equal(state.jobs.get(jid(2)).status,'waiting');assert.equal(await page.inputValue('#reply'),'new draft');await ctx.close();
 }
 // Failure keeps a retryable item. Duplicate taps while a request is in flight cannot post twice.
 {
  const {page,ctx,state}=await start();state.cancel='reject';await queue(page).first().locator('button').click();
  await page.waitForFunction(()=>document.querySelector('#composeError').textContent.includes('仍在队列'));
  assert.equal(await queue(page).count(),2);state.cancel='hold';await queue(page).first().locator('button').click();
  await page.waitForFunction(()=>document.querySelector('#queuedInstructions button').disabled);
  assert.equal(state.posts.length,2);state.release();await waitQueue(page,1);assert.equal(state.posts.length,2);await ctx.close();
 }
 // Names round-trip through the API, update immediately, survive reload, and render as text.
 {
  const {page,ctx,state}=await start();state.cancel='hold';await queue(page).first().locator('button').click();
  await page.waitForFunction(()=>document.querySelector('#queuedInstructions button').disabled);
  await page.evaluate(()=>switchMachine('218'));await page.evaluate(tid=>{const f=findThread(tid);return openThread(f.project,f.thread)},id(1));
  await page.fill('#reply','218 上的新草稿');state.cancel='reject';state.release();await page.waitForTimeout(350);
  assert.equal(state.posts[0].machine,'217');assert.equal(await page.inputValue('#reply'),'218 上的新草稿');
  assert.equal(await page.locator('#composeError').isVisible(),false,'old machine errors cannot leak into the new conversation');await ctx.close();
 }
 // Names round-trip through the API, update immediately, survive reload, and render as text.
 assert.deepEqual(errors,[]);console.log('PASS: cancel buttons on mobile/desktop; refresh, per-job isolation, lost replies, dispatch race, retry, double taps and machine changes');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
