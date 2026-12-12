const fs=require('fs'),assert=require('assert'),path=require('path');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const jid=n=>String(n).padStart(32,'0'),now=Math.floor(Date.now()/1000);
const out=path.resolve(process.env.CONTROLS_ARTIFACT_DIR||'artifacts/cli-controls');fs.mkdirSync(out,{recursive:true});
const providers=['codex','claude','gemini'];
const model={codex:['gpt-5.5','GPT-5.5'],claude:['claude-opus-4-6','Claude Opus 4.6'],gemini:['gemini-3-pro','Gemini 3 Pro']};
(async()=>{
 const browser=process.env.PREVIEW_CDP_URL?await chromium.connectOverCDP(process.env.PREVIEW_CDP_URL):await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});const errors=[];
 try{
 async function start({provider='codex',desktop=false,capable=true,width=390,height=844,touch=true,theme='gemini-light'}={}){
  const ctx=await browser.newContext({viewport:{width,height},isMobile:touch,hasTouch:touch});const page=await ctx.newPage();page.setDefaultTimeout(6000);
  const state={posts:[],cancel:'ok',renameFailure:false,release:null,projects:[],jobs:new Map()};
  const thread={id:id(1),provider,title:'检查手机布局、逐条取消和会话重命名',model:model[provider][0],status:{type:'active'},runtime_phase:'running',can_stop_current:true,interrupt_control:{job_id:'a'.repeat(32),turn_id:'turn-1'},updated_at:now-10,...(capable?{can_rename:true,can_cancel_queued:true}:{})};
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
  return {rects:visible.map(({id,r})=>({id,left:r.left,right:r.right,top:r.top,bottom:r.bottom})),compact:row.hasAttribute('data-compact'),titleWidth:document.querySelector('#threadTitle').clientWidth,cut:model.scrollWidth>model.clientWidth+1,overlaps,overflow:document.documentElement.scrollWidth>innerWidth,
   inside:visible.every(({r})=>r.left>=row.getBoundingClientRect().left-.5&&r.right<=row.getBoundingClientRect().right+.5),
   hits:['draftActionsButton','stop','send','renameThread'].map(id=>{const r=document.getElementById(id).getBoundingClientRect();return {id,w:r.width,h:r.height}}).filter(r=>r.w>0)};
 });
 // All three tools, both workspace styles and small phones keep model identity readable.
 for(const provider of providers)for(const desktop of (process.env.CONTROLS_LAYOUT==='cli'?[false]:[false,true])){
  const {page,ctx}=await start({provider,desktop});
  for(const width of [320,390]){
   await page.setViewportSize({width,height:844});await page.fill('#reply','这是我还没有发送的草稿');
   await page.waitForFunction(()=>document.querySelector('#reply').nextElementSibling.hasAttribute('data-compact'));
   await page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
   const r=await layout(page);assert.equal(r.compact,true,JSON.stringify({provider,desktop,width,r}));assert.equal(r.cut,false,provider+' model at '+width);assert(r.titleWidth>=60,JSON.stringify({provider,desktop,width,r}));assert.deepEqual(r.overlaps,[],JSON.stringify({provider,desktop,width,r}));assert.equal(r.inside,true,JSON.stringify({provider,desktop,width,r}));assert.equal(r.overflow,false);
   if(!desktop){
    const header=await page.evaluate(()=>{
     const title=document.getElementById('threadTitle'),rename=document.getElementById('renameThread');
     const a=title.getBoundingClientRect(),b=rename.getBoundingClientRect();
     return {offset:Math.abs(a.y+a.height/2-b.y-b.height/2),gap:b.left-a.right,whiteSpace:getComputedStyle(title).whiteSpace,overflow:getComputedStyle(title).textOverflow};
    });
    assert(header.offset<1&&header.gap>=0,JSON.stringify({provider,width,header}));
    assert.equal(header.whiteSpace,'nowrap');assert.equal(header.overflow,'ellipsis');
   }
   assert(r.hits.every(h=>h.w>=43.5&&h.h>=43.5),JSON.stringify(r.hits));
   assert.equal(await page.locator('#clear').isVisible(),false);
   assert.equal(await page.locator('#rewriteDraft').isVisible(),false);
   await page.click('#draftActionsButton');assert.equal(await page.locator('#draftActionsDialog').evaluate(e=>e.open),true);
   await page.keyboard.press('Escape');assert.equal(await page.locator('#draftActionsButton').evaluate(e=>e===document.activeElement),true);
   assert.equal(await page.inputValue('#reply'),'这是我还没有发送的草稿');
   await page.screenshot({path:path.join(out,provider+'-'+(desktop?'desktop':'cli')+'-'+width+'.png'),animations:'disabled'});
  }
  await ctx.close();
 }
 if(process.env.CONTROLS_LAYOUT==='cli'){assert.deepEqual(errors,[]);console.log('PASS: CLI compact layouts at 320/390 for Codex, Claude and Gemini; no overlap or overflow, readable model, reachable controls');return}
 // Draft actions reuse rewrite/undo, never send, and clear restores the correct stop button.
 {
  const {page,ctx,state}=await start({provider:'claude',width:320});await page.fill('#reply','三个改一下');
  state.usageMissing=true;await page.evaluate(()=>loadUsage(true));await page.waitForTimeout(150);
  assert.deepEqual((await layout(page)).overlaps,[],'the quota placeholder must also fit beside stop and send');
  await page.click('#draftActionsButton');await page.click('#draftActionsRewrite');await page.waitForFunction(()=>document.querySelector('#reply').value==='请完成这三个改进。');
  assert.deepEqual(state.posts.map(p=>p.path),['/api/draft/rewrite']);
  await page.click('#draftActionsButton');assert.equal(await page.locator('#draftActionsRewrite').innerText(),'撤销整理');await page.click('#draftActionsRewrite');
  assert.equal(await page.inputValue('#reply'),'三个改一下');
  await page.click('#draftActionsButton');await page.click('#draftActionsClear');assert.equal(await page.inputValue('#reply'),'');
  assert.equal(await page.locator('#send').innerText(),'■ 停止');assert.equal(await page.locator('#stop').isVisible(),false);
  assert.equal(state.posts.length,1);await ctx.close();
 }
 // A queue loaded from another tab works after reload; only one selected instruction is cancelled.
 for(const provider of providers){
  const {page,ctx,state}=await start({provider});await page.reload();await page.waitForSelector('[data-message-id="a1"]');await waitQueue(page,2);
  assert.equal(await page.locator('#queuedInstructions [data-action="run"]').count(),0);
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
 for(const provider of providers){
  const {page,ctx,state}=await start({provider});await page.click('#renameThread');
  const title='复核 <b>方案</b> · '+provider;await page.fill('#renameInput',title);await page.click('#renameSave');
  await page.waitForFunction(title=>document.querySelector('#threadTitle').textContent===title,title);
  assert.equal(await page.locator('#threadTitle b').count(),0);assert.equal(state.posts.at(-1).machine,'217');
  await page.reload();await page.waitForFunction(title=>document.querySelector('#threadTitle').textContent===title,title);
  state.renameFailure=true;await page.click('#renameThread');await page.fill('#renameInput','保存失败不能覆盖');await page.click('#renameSave');
  await page.waitForFunction(()=>document.querySelector('#renameError').textContent.includes('无法保存'));assert.equal(await page.locator('#threadTitle').innerText(),title);await ctx.close();
 }
 // Legacy CLI bridges get no unsupported controls; the desktop bridge keeps its rename button.
 for(const desktop of [false,true]){
  const {page,ctx}=await start({capable:false,desktop});assert.equal(await page.locator('#renameThread').isVisible(),desktop);
  assert.equal(await page.locator('#queuedInstructions button').count(),0);await ctx.close();
 }
 // Wide layouts keep inline tools, and every theme uses the same compact geometry.
 {
  const {page,ctx}=await start({provider:'claude',width:320});await page.click('#back');
  await page.waitForFunction(()=>document.querySelector('.quick-compose-actions').hasAttribute('data-compact'));
  assert.equal(await page.locator('#quickModelLabel').evaluate(e=>e.scrollWidth<=e.clientWidth+1),true,'homepage model stays readable too');
  await page.fill('#quickReply','未发送的普通会话');await page.click('#quickClear');assert.equal(await page.inputValue('#quickReply'),'');await ctx.close();
 }
 for(const theme of ['gemini-light','gemini-dark','classic','orange']){
  const {page,ctx}=await start({theme,width:1280,height:900,touch:false});await page.fill('#reply','宽屏草稿');await page.waitForTimeout(150);
  assert.equal((await layout(page)).compact,false);assert.equal(await page.locator('#clear').isVisible(),true);assert.equal(await page.locator('#rewriteDraft').isVisible(),true);
  await page.screenshot({path:path.join(out,theme+'-desktop.png'),animations:'disabled'});await page.setViewportSize({width:390,height:844});await page.waitForTimeout(150);
  assert.equal((await layout(page)).cut,false);await page.click('#draftActionsButton');await page.screenshot({path:path.join(out,theme+'-actions.png'),animations:'disabled'});await ctx.close();
 }
 assert.deepEqual(errors,[]);console.log('PASS: readable compact composers, draft actions, per-job cancellation/recovery, rename persistence, capabilities and four themes');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
