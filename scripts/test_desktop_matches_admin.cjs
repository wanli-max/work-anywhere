const fs=require('fs'),assert=require('assert'),{execFileSync}=require('child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// The desktop workspace (the admin's Windows bridge) must stay the admin's page: his commit ada3b8b on main
// (2026-12-09, his last page commit: multi-select of tools and machines 190ee17, Team sharing, the always-shown device bar
// e042f1d, per-machine models 5c8ad10). The CLI workspace keeps one tool and one machine (Jonty's decision), so his
// multi-select is checked here, in the desktop workspace only. His bridge comes in two shapes: desktop_bridge.py lists no provider, and
// his newer bridge lists several tools ('multi') but asks for his page (desktop_ui). Either way: his two rings (周, 5H) with the
// quota detailed in the model menu, no 整理 button in the composer, sends through his confirmation dialog with 整理表达, his
// 近期会话 section in the list (4e23f77: the five latest that are neither running nor unread), no 运行中发送 setting, his
// 重命名/分叉 in the header, his queue strip (取消排队/立即执行), 待回答 for a form to answer, and none of the CLI's #quota.
// The page is also compared with his, side by side, in both shapes: that comparison is the guard; re-pin ADMIN_LIVE when he
// changes his page.
const ADMIN_LIVE='ada3b8b';
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[];let usage,page,posts=[],backend;
 const now=Math.floor(Date.now()/1000);
 const idle='11111111-1111-1111-1111-111111111111',busy='22222222-2222-2222-2222-222222222222',waiting='33333333-3333-3333-3333-333333333333';
 const asking='55555555-5555-5555-5555-555555555555',gemini='66666666-6666-6666-6666-666666666666',forked='77777777-7777-4777-8777-777777777777';
 const thread=(id,title,extra={})=>({id,title,model:'gpt-5.5',status:{type:'idle'},updated_at:now-600,...extra});
 // As desktop_bridge.py lists it: no provider at all. Every session here is from the last 24 hours; one asks a question.
 const plain=()=>({device:'Windows',projects:[{id:'p1',name:'work-anywhere',threads:[thread(idle,'整理首页布局'),thread(busy,'修复同步问题',{status:{type:'active'},updated_at:now-60}),
  thread(waiting,'需要确认的会话',{updated_at:now-1200}),thread(asking,'请选择方案',{updated_at:now-1800})]},{id:'p2',name:'MiniTrading',threads:[thread('44444444-4444-4444-4444-444444444444','回测脚本',{updated_at:now-7200})]}]});
 // His newer bridge: several tools, his page. A running Codex session cannot be stopped there (no can_stop); a Gemini one can.
 // His multi-select (190ee17) starts with every ready tool picked: Codex and Gemini.
 const multi=()=>({provider:'multi',desktop_ui:true,device:'Windows',
  providers:[{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true},{id:'claude',name:'Claude Code',ready:false}],
  projects:[{id:'p1',name:'work-anywhere',provider:'codex',threads:[thread(idle,'整理首页布局',{provider:'codex'}),thread(busy,'修复同步问题',{provider:'codex',status:{type:'active'},updated_at:now-60}),
   thread(waiting,'需要确认的会话',{provider:'codex',updated_at:now-1200}),thread(asking,'请选择方案',{provider:'codex',updated_at:now-1800})]},
   {id:'g1',name:'work-anywhere',provider:'gemini',threads:[thread(gemini,'Gemini 长任务',{provider:'gemini',model:'gemini-3',status:{type:'active'},updated_at:now-90,can_stop:true,can_stop_current:true,interrupt_control:{job_id:'a'.repeat(32),turn_id:'turn-1'}})]}]});
 const windows=(session,weekly)=>({rateLimitsByLimitId:{codex:{limitName:'Codex',primary:{windowDurationMins:300,usedPercent:session,resetsAt:now+3600},secondary:{windowDurationMins:10080,usedPercent:weekly,resetsAt:now+86400*2}}}});
 const hex=n=>n.toString(16).padStart(32,'0');
 // The bridge as far as the page can tell: it renames, forks, queues (mode 'queue' waits), cancels and runs queued jobs.
 const start=async(html,listing,viewport={width:1280,height:900})=>{
  backend={listing,jobs:{},next:0};posts=[];
  page=await browser.newPage({viewport});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>void d.dismiss());
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname,find=id=>backend.listing.projects.flatMap(p=>p.threads.map(t=>({p,t}))).find(e=>e.t.id===id);
   if(path==='/')return route.fulfill({contentType:'text/html',body:html});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:backend.listing});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'gpt-5.5',name:'GPT-5.5'},{id:'gpt-5.5-max',name:'GPT-5.5 Max'}]}});
   if(path==='/api/codex/usage')return route.fulfill({json:usage});
   if(request.method()==='POST'){
    const body=JSON.parse(request.postData());posts.push({path,body});
    if(path==='/api/draft/rewrite')return route.fulfill({json:{text:'请把首页布局再整理一下。'}});
    let match=path.match(/^\/api\/codex\/threads\/([0-9a-f-]{36})\/(rename|fork)$/);
    if(match&&match[2]==='rename'){find(match[1]).t.title=body.title;return route.fulfill({json:{ok:true,title:body.title}})}
    if(match){const {p,t}=find(match[1]);p.threads.unshift({...t,id:forked,title:body.title,status:{type:'idle'},updated_at:now});return route.fulfill({json:{thread_id:forked,title:body.title}})}
    match=path.match(/^\/api\/codex\/jobs\/([0-9a-f]{32})\/(cancel|run)$/);
    if(match){backend.jobs[match[1]].status=match[2]==='cancel'?'cancelled':'queued';return route.fulfill({json:{status:backend.jobs[match[1]].status}})}
    const id=hex(++backend.next),threadId=path.split('/')[4];backend.jobs[id]={status:body.mode==='queue'?'waiting':'queued',thread_id:threadId};
    return route.fulfill({status:202,json:{job_id:id,thread_id:threadId,status:backend.jobs[id].status}});
   }
   if(path===`/api/codex/threads/${asking}`)return route.fulfill({json:{messages:[{id:'q1',role:'assistant',text:'先选一个方案',questions:[{question:'用哪个方案？',options:['方案 A','方案 B']}]}],next_cursor:null}});
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a1',role:'assistant',text:'上一轮的回复'}],next_cursor:null}});
   const job=path.match(/^\/api\/codex\/jobs\/([0-9a-f]{32})$/);
   if(job)return route.fulfill({json:{...(backend.jobs[job[1]]||{status:'waiting'}),events:[],next:0}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 };
 const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 // Slides and fades done (the running label's pulse never is), so both pages are measured at rest.
 const settled=async()=>{await frames();await page.evaluate(()=>Promise.all(document.getAnimations().filter(a=>a.effect?.getComputedTiming().iterations!==Infinity).map(a=>a.finished.catch(()=>{}))));await frames()};
 const open=async(id,message='a1')=>{await page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);await page.waitForSelector(`[data-message-id="${message}"]`);await frames()};
 const setUsage=async payload=>{usage=payload;await page.waitForFunction(()=>!usageBusy);await page.evaluate(()=>loadUsage(true));await frames()};
 const shown=selector=>page.evaluate(selector=>{const e=document.querySelector(selector);return !!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden'&&!e.hidden},selector);
 // His form notice: once the list's prefetch has read the session's question, it sits under 未读消息 as 待回答.
 const formNoticed=()=>page.waitForSelector(`#projects > section .thread[data-thread-id="${asking}"] .task-label`);
 const ours=fs.readFileSync('apps/mobile/index.html','utf8');

 usage=windows(35,62);
 await start(ours,plain());
 assert.equal(await page.evaluate(()=>cliMode()),false,'a listing without the multi provider is the desktop workspace');
 assert.equal(await page.evaluate(()=>document.documentElement.classList.contains('cli-mode')),false);

 // His 近期会话 section in the list (4e23f77): the latest sessions that are neither running nor unread, by message time;
 // they stay in their projects too.
 await page.waitForSelector('#runningTasks');
 const recentRows=()=>page.locator('#recentTasks .thread').evaluateAll(list=>list.map(b=>b.getAttribute('aria-label')));
 await page.waitForSelector('#recentTasks');
 assert.equal(await page.locator('#recentTasks .activity-heading').innerText(),'近期会话 · 3');
 assert.deepEqual(await recentRows(),['整理首页布局','需要确认的会话','回测脚本'],'his 近期会话 section');
 await page.locator('.project summary').first().click();
 assert.equal(await page.locator('#projects .project .thread[data-thread-id="'+waiting+'"]').getAttribute('aria-label'),'需要确认的会话','listed in its project');
 // A question to answer: 待回答 under 未读消息, counted on the notifications, and labelled in 近期会话.
 await formNoticed();
 assert.equal(await page.locator('#runningTasks .activity-heading').innerText(),'运行与未读 · 2');
 assert.equal(await page.locator(`#runningTasks .thread[data-thread-id="${asking}"]`).getAttribute('aria-label'),'请选择方案，有新消息');
 assert.equal(await page.locator('#notificationCount').innerText(),'1');
 await page.click('#runningSummary');
 assert.equal(await page.locator('#activityTitle').innerText(),'近期会话');
 assert.deepEqual(await page.locator('#activityItems .thread').evaluateAll(list=>list.map(b=>b.querySelector('.thread-title').textContent+':'+(b.querySelector('.completion-unread')?.textContent||''))),
  ['修复同步问题:运行中','整理首页布局:','需要确认的会话:','请选择方案:待回答','回测脚本:'],'by time with status badges');
 await page.click('#activityClose');

 // His two rings (0bcf9ce, f60d4e1): 周 and 5H, what is left of each; 20% or less left warns. None of the CLI rings.
 await open(idle);await setUsage(windows(35,62));
 const quota=()=>page.evaluate(()=>({
  rings:[...document.querySelectorAll('#usage .weekly-ring')].map(r=>[r.getAttribute('aria-label'),r.getAttribute('aria-valuenow'),r.innerText.trim()]),
  warning:[...document.querySelectorAll('#usage .usage-week')].map(r=>r.classList.contains('warning')),
  cliRings:document.querySelector('#quota').childElementCount,menuRows:document.querySelector('#usageDetail').childElementCount}));
 assert.deepEqual(await quota(),{rings:[['本周剩余额度','38','周'],['5 小时剩余额度','65','5H']],warning:[false,false],cliRings:0,menuRows:2},'his two rings, and the CLI rings stay empty');
 await setUsage(windows(10,85));
 assert.deepEqual((await quota()).warning,[true,false],'15% left of the week warns');
 await setUsage(windows(35,62));

 // His model menu (1c726df) details the quota under the models; tapping a ring opens it too.
 await page.click('#usage');await frames();
 assert.equal(await page.locator('#modelMenu').isVisible(),true,'a ring opens the menu');
 assert.match(await page.evaluate(()=>document.querySelector('#modelMenu').innerText.replace(/\s+/g,' ').trim()),/5 小时额度 已用 35%.*周额度 已用 62%.*GPT-5.5 GPT-5.5 Max/);
 await page.keyboard.press('Escape');await frames();

 // No 整理 in the composer, with or without text, idle or running; the row is the admin's (no fitting).
 const composer=()=>page.evaluate(()=>{const row=document.querySelector('#composerWrap .compose-actions'),tool=document.querySelector('#rewriteDraft');
  return {tool:!tool.classList.contains('hidden')||tool.getClientRects().length>0,fit:row.hasAttribute('data-fit'),send:document.querySelector('#send').textContent,stop:!document.querySelector('#stop').classList.contains('hidden')}});
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:false});
 await page.fill('#reply','嗯那个首页再整理下');await frames();
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:false},'text in the box brings no 整理 button');
 for(const width of [390,320]){await page.setViewportSize({width,height:844});await frames();assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:false},'nor at '+width+'px')}
 await page.setViewportSize({width:1280,height:900});

 // Sending goes through his confirmation dialog, whose 整理表达 rewrites the text there; nothing is sent before 确认.
 await page.click('#send');
 assert.equal(await page.evaluate(()=>document.querySelector('#confirmDialog').open),true,'send opens the confirmation dialog');
 assert.deepEqual(posts,[],'nothing sent yet');
 assert.equal(await page.locator('#confirmTarget').textContent(),'当前会话 · 整理首页布局');
 assert.equal(await page.inputValue('#confirmText'),'嗯那个首页再整理下');
 assert.equal(await page.locator('#rewrite').innerText(),'整理表达');
 await page.click('#rewrite');await page.waitForFunction(()=>!document.querySelector('#undoRewrite').classList.contains('hidden'));
 assert.equal(await page.inputValue('#confirmText'),'请把首页布局再整理一下。','the dialog\'s text is rewritten');
 assert.equal(await page.locator('#rewriteMessage').textContent(),'已整理，可修改后发送。');
 assert.deepEqual(posts,[{path:'/api/draft/rewrite',body:{text:'嗯那个首页再整理下'}}],'only the rewrite was asked for');
 await page.click('#undoRewrite');
 assert.equal(await page.inputValue('#confirmText'),'嗯那个首页再整理下','撤销 puts the original back');
 await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);
 assert.deepEqual(posts[1],{path:'/api/codex/threads/'+idle+'/turns',body:{text:'嗯那个首页再整理下',confirmed:true,model:'gpt-5.5',mode:'immediate'}},'confirmed, it is sent');
 assert.equal(await shown('#queuedInstructions'),false,'sent at once, nothing waits in the queue');

 // 排队执行: the message waits in his queue strip above the box (not in the conversation) with 立即执行 and 取消排队.
 const queue=()=>page.evaluate(()=>[...document.querySelectorAll('#queuedInstructions:not(.hidden) .queued-instruction')].map(card=>[...card.children].map(e=>e.classList.contains('queue-actions')?[...e.querySelectorAll('button')].map(b=>b.title).join('/'):e.textContent).join(' | ')));
 const enqueue=async text=>{await page.fill('#reply',text);await page.click('#send');await page.check('input[name=deliveryMode][value="queue"]');await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);await frames()};
 await enqueue('第一条排队');await enqueue('第二条排队');
 assert.deepEqual(await queue(),['排队 1 | 第一条排队 | 立即执行/取消排队','排队 2 | 第二条排队 | 立即执行/取消排队']);
 assert.equal(await page.locator('#messages').innerText().then(t=>t.includes('第一条排队')),false,'a queued message is not in the conversation');
 const [first,second]=[hex(2),hex(3)];
 await page.locator('.queued-instruction').first().getByRole('button',{name:'取消排队'}).click();
 await page.waitForFunction(()=>document.querySelectorAll('.queued-instruction').length===1);
 assert.deepEqual(posts.at(-1),{path:`/api/codex/jobs/${first}/cancel`,body:{}},'取消排队 cancels that job on the computer');
 assert.deepEqual(await queue(),['排队 1 | 第二条排队 | 立即执行/取消排队']);
 await page.getByRole('button',{name:'立即执行'}).click();
 await page.waitForFunction(()=>document.querySelector('#queuedInstructions').classList.contains('hidden'));
 assert.deepEqual(posts.at(-1),{path:`/api/codex/jobs/${second}/run`,body:{}},'立即执行 runs it now');
 assert.equal(await page.locator('#composeError').isVisible(),false);

 // 重命名 and 分叉 in the conversation header.
 assert.deepEqual([await shown('#renameThread'),await shown('#forkThread')],[true,true],'his header buttons');
 await page.click('#renameThread');
 assert.equal(await page.inputValue('#renameInput'),'整理首页布局');
 await page.fill('#renameInput','  首页布局 v2 ');await page.click('#renameSave');
 await page.waitForFunction(()=>!document.querySelector('#renameDialog').open);
 assert.deepEqual(posts.at(-1),{path:`/api/codex/threads/${idle}/rename`,body:{title:'首页布局 v2'}});
 assert.equal(await page.locator('#threadTitle').innerText(),'首页布局 v2');
 await page.click('#forkThread');
 assert.equal(await page.locator('#forkConfirmDescription').innerText(),'保留「首页布局 v2」的历史，创建一条独立的新会话。原会话会保留，不会自动发送指令。');
 await page.fill('#forkTitleInput','首页布局 · 实验');await page.click('#forkConfirm');
 await page.waitForFunction(()=>document.querySelector('#threadTitle').textContent==='首页布局 · 实验');
 assert.deepEqual(posts.at(-1),{path:`/api/codex/threads/${idle}/fork`,body:{title:'首页布局 · 实验'}},'分叉 asks for a new session with that name, and opens it');
 assert.equal(await page.evaluate(()=>selectedThread.id),forked);

 // A running conversation: still 发送 and the dialog, never ■ 停止 or 排队发送.
 await open(busy);
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:true},'a running conversation keeps 发送');
 await page.fill('#reply','继续');await frames();
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:true});
 await page.click('#send');assert.equal(await page.evaluate(()=>document.querySelector('#confirmDialog').open),true);
 await page.click('#confirmBack');await page.fill('#reply','');
 // Settings: the themes, no 运行中发送.
 await page.click('#settingsButton');
 assert.equal(await shown('#runningSendOptions'),false,'no 运行中发送 setting');
 await page.click('#settingsClose');
 await page.close();

 // His newer bridge: 'multi' with desktop_ui is still his page, with his rules for several tools.
 usage=windows(35,62);
 await start(ours,multi());
 assert.deepEqual(await page.evaluate(()=>[cliMode(),cliBridge(),document.documentElement.className.split(' ').sort().join(' ')]),[true,false,'cli-mode desktop-multi']);
 await page.waitForSelector('#runningTasks');await formNoticed();
 assert.deepEqual(await page.locator('#providerSwitch button[aria-pressed="true"]').evaluateAll(list=>list.map(b=>b.dataset.provider)),['codex','gemini'],'his multi-select: every ready tool');
 assert.deepEqual(await recentRows(),['整理首页布局','需要确认的会话'],'his 近期会话 section, the tools\' sessions (the Gemini one runs)');
 assert.deepEqual([await shown('#refresh'),await shown('#runningSummary')],[true,true],'his refresh and notifications stay');
 assert.equal(await page.locator('#runningLabel').innerText(),'最近 · 运行 2','his notifications button reads 最近 now, as on every page; Codex and Gemini each run one');
 await open(idle);await setUsage(windows(10,85));
 assert.deepEqual(await quota().then(q=>[q.rings.map(r=>r[1]),q.warning,q.cliRings]),[['15','90'],[true,false],0],'his two rings');
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:false});
 assert.equal(await shown('#clear'),true,'his 清空 stays');
 assert.deepEqual([await shown('#renameThread'),await shown('#forkThread')],[true,true]);
 // A running Codex Desktop session cannot be stopped from the web; a Gemini one can.
 await open(busy);await page.fill('#reply','继续');await frames();
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:true},'Codex Desktop: explicit unsupported control');
 await page.fill('#reply','');await frames();
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:true});
 // Pressing Gemini drops it from his picked tools (Codex stays); its session still opens.
 await page.locator('#providerSwitch button[data-provider="gemini"]').click();
 assert.deepEqual(await page.locator('#providerSwitch button[aria-pressed="true"]').evaluateAll(list=>list.map(b=>b.dataset.provider)),['codex'],'his multi-select drops a picked tool');
 await open(gemini);await frames();
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'■ 停止',stop:false},'a stoppable session: an empty box\'s button stops it');
 await page.fill('#reply','继续');await frames();
 assert.deepEqual(await composer(),{tool:false,fit:false,send:'发送',stop:true},'with text: send and current-turn stop remain separate and reachable');
 await page.click('#send');
 assert.equal(await page.locator('input[name=deliveryMode][value="queue"]').isChecked(),true,'a running session defaults to 排队执行');
 await page.click('#confirmBack');
 await page.click('#settingsButton');
 assert.equal(await shown('#runningSendOptions'),false,'no 运行中发送 setting');
 await page.click('#settingsClose');
 await page.close();

 // Side by side with the admin's live page: what is on screen must be the same, in both shapes of his bridge.
 let admin=null;try{admin=execFileSync('git',['show',ADMIN_LIVE+':apps/mobile/index.html'],{encoding:'utf8',stdio:['ignore','pipe','ignore']})}catch{}
 if(admin){
  const capture=async(html,listing,width)=>{
   usage=windows(35,62);await start(html,listing,{width,height:width<500?844:900});await page.waitForSelector('#runningTasks');await formNoticed();
   await page.evaluate(()=>loadUsage(true));await page.waitForFunction(()=>!usageBusy);await frames();
   const shot=async()=>{await settled();return page.evaluate(()=>{
    const shown=e=>e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden',box=e=>{const r=e.getBoundingClientRect();return [r.left,r.top,r.width,r.height].map(Math.round).join(',')};
    const text=e=>(e.innerText??e.textContent).replace(/\s+/g,' ').trim();
    return {recentRows:[...document.querySelectorAll('#recentTasks .thread')].filter(shown).map(e=>(e.getAttribute('aria-label')||e.textContent).replace(/\s+/g,' ').trim()),sidebar:[...document.querySelectorAll('#providerSwitch button,#projects .activity-heading,#projects .project-name,#projects .thread')].filter(shown).map(e=>(e.classList.contains('project-name')?'project: ':'')+(e.getAttribute('aria-label')||e.textContent).replace(/\s+/g,' ').trim()),
     header:[...document.querySelectorAll('.chat-head button,.chat-head .chat-title,.chat-head .chat-subtitle,.chat-head #threadActivity')].filter(shown).map(e=>(e.id||e.className)+' '+box(e)+' '+text(e)),
     composer:[...document.querySelectorAll('.compose-actions > *, .compose-actions .model-button, .compose-actions .usage-week > *')].filter(shown).map(e=>(e.className||e.id)+' '+box(e)+' '+e.textContent.replace(/\s+/g,' ').trim()),
     queue:[...document.querySelectorAll('#queuedInstructions .queued-instruction, #queuedInstructions button')].filter(shown).map(e=>box(e)+' '+(e.title||text(e))),
     notes:[...document.querySelectorAll('#composeError,.handoff-note,#modelStatus')].filter(shown).map(e=>e.id+' '+text(e)),
     reply:box(document.querySelector('#reply')),menu:shown(document.querySelector('#modelMenu'))?document.querySelector('#modelMenu').innerText.replace(/\s+/g,' ').trim():null,
     messages:[...document.querySelectorAll('#messages > *, #live > *')].filter(shown).map(e=>text(e).slice(0,60)),
     dialog:[...document.querySelectorAll('dialog')].filter(d=>d.open).map(d=>d.id+' '+box(d)+' '+d.innerText.replace(/\s+/g,' ').trim()),hint:document.querySelector('#jobStatus').textContent};
   })};
   // Settings and 新建 sit on the list (a phone hides it once a conversation is open); 近期会话 in the conversation's header.
   const states={list:await shot()};
   await page.click('#settingsButton');states.settings=await shot();await page.click('#settingsClose');
   await page.click('#newButton');states['new task']=await shot();await page.click('#newCancel');
   await open(asking,'q1');states.form=await shot();
   await page.click('#runningSummary');states.popup=await shot();await page.click('#activityClose');
   await open(idle);states.open=await shot();
   await page.fill('#reply','嗯那个首页再整理下');await frames();states['with text']=await shot();
   await page.click('#modelButton');await frames();states['model menu']=await shot();await page.keyboard.press('Escape');
   await page.click('#send');await frames();states.confirm=await shot();
   await page.click('#rewrite');await page.waitForFunction(()=>!document.querySelector('#undoRewrite').classList.contains('hidden'));states.rewritten=await shot();
   await page.check('input[name=deliveryMode][value="queue"]');await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);
   await page.waitForSelector('.queued-instruction');states.queued=await shot();
   await page.getByRole('button',{name:'取消排队'}).click();await page.waitForFunction(()=>document.querySelector('#queuedInstructions').classList.contains('hidden'));states['queue cancelled']=await shot();
   await page.click('#renameThread');states.rename=await shot();
   await page.fill('#renameInput','首页布局 v2');await page.click('#renameSave');await page.waitForFunction(()=>!document.querySelector('#renameDialog').open);states.renamed=await shot();
   await page.click('#forkThread');states.fork=await shot();
   await page.click('#forkConfirm');await page.waitForFunction(id=>selectedThread?.id===id,forked);await page.waitForSelector('[data-message-id="a1"]');states.forked=await shot();
   await open(busy);await page.fill('#reply','继续');await frames();states['running with text']=await shot();await page.fill('#reply','');
   if(listing.provider==='multi'){
    if(width<500)await page.click('#back');
    await page.locator('#providerSwitch button[data-provider="gemini"]').click();states.gemini=await shot();
    await open(gemini);states['stoppable running']=await shot();
    await page.fill('#reply','继续');await frames();states['stoppable with text']=await shot();
   }
   await page.close();return states;
  };
  // Known, intended differences from his page: 最近 at the top right (the header button and its list of ten, Jonty's
  // request of 2026-12-08; his page has it too since he took it over). The header is compared by its texts without that
  // button and the 近期会话 list by its id only. His 近期会话 section in the list (4e23f77) is his own now, so it is compared
  // as it is, rows and project names included (until 2026-12-08 it was left out: Jonty had dropped it from ours).
  const known=state=>({...state,header:state.header.filter(e=>!e.startsWith('runningSummary ')).map(e=>e.replace(/ -?\d+,-?\d+,\d+,\d+ /,' ')),
   dialog:state.dialog.map(d=>d.startsWith('activityDialog ')?'activityDialog':d)});
  for(const [shape,listing] of [['desktop_bridge.py',plain],['multi + desktop_ui',multi]])for(const width of [390,1280]){
   const theirs=await capture(admin,listing(),width),mine=await capture(ours,listing(),width);
   for(const name of Object.keys(theirs)){theirs[name]=known(theirs[name]);mine[name]=known(mine[name])}
   assert.deepEqual(Object.keys(mine),Object.keys(theirs));
   for(const name of Object.keys(theirs)){
    const differs=Object.keys(theirs[name]).filter(key=>JSON.stringify(mine[name][key])!==JSON.stringify(theirs[name][key]));
    assert.deepEqual(differs,[],`${shape}: ${name} at ${width}px looks as on the admin's page:\n`+differs.map(key=>key+'\n admin: '+JSON.stringify(theirs[name][key])+'\n ours:  '+JSON.stringify(mine[name][key])).join('\n'));
   }
  }
 }else console.log(`note: ${ADMIN_LIVE} is not in this checkout; skipped the side-by-side comparison`);
 assert.deepEqual(errors,[]);
 console.log('PASS: desktop workspace (no provider, or multi with desktop_ui) is the admin\'s page ('+ADMIN_LIVE+'): his two rings and menu rows, no 整理 button, the confirmation dialog with 整理表达, his 近期会话 section, his 重命名/分叉, queue strip and 待回答'+(admin?`; same as ${ADMIN_LIVE} at 390/1280`:''));
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
