const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// The admin's features from his live page (merged 2026-12-07) on the CLI bridges' page (claude_bridge.py, 'multi'):
// - 重命名/分叉 need /threads/<id>/rename and /fork, and the queue strip's 取消排队/立即执行 /jobs/<id>/cancel and /run,
//   which claude_bridge.py does not have: hidden, for every tool. Claude messages queued behind a running turn stay in the
//   conversation (任务已收到，等待执行), as the CLI bridge lists it, and ■ 停止 still takes queued ones back.
// - 待回答 (a form to answer), 未读消息 and 清空 in 新建任务 need nothing from the bridge and work here too. 近期会话 opens from
//   the notifications button, which the CLI page has hidden since before (as 刷新).
// - Our own features stay: 最近 at the top right, the model button's warning dot, 整理, 运行中发送. Since the admin's c02a7db
//   (2026-12-08) the quota next to the model is his 周/5H rings and 清空 is in the CLI composer too; 4e23f77 brought his
//   近期会话 section back above the projects.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];let jobStatus='waiting';
 const now=Math.floor(Date.now()/1000);
 const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
 const thread=(n,title,provider,extra={})=>({id:id(n),title,provider,model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:now-600,...extra});
 const running={status:{type:'active'},runtime_phase:'running'};
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}];
 const listing={provider:'multi',device:'217',providers,projects:[
  {id:'claude-wa',name:'work-anywhere',provider:'claude',root:'/home/u/work-anywhere',threads:[thread(1,'Claude 会话','claude',running),thread(2,'问一个问题','claude',{updated_at:now-1200}),thread(3,'上周的会话','claude',{updated_at:now-8*86400}),thread(6,'刚刚的会话','claude',{updated_at:now-300})]},
  {id:'codex-wa',name:'work-anywhere',provider:'codex',root:'/home/u/work-anywhere',threads:[thread(4,'Codex 会话','codex')]},
  {id:'gemini-wa',name:'work-anywhere',provider:'gemini',root:'/home/u/work-anywhere',threads:[thread(5,'Gemini 会话','gemini')]}]};
 const history={[id(1)]:[{id:'a1',role:'assistant',text:'进行中的回复'}],
  [id(2)]:[{id:'u1',role:'user',text:'帮我选'},{id:'q1',role:'assistant',text:'先选一个',questions:[{question:'用哪个？',options:['A','B']}]}]};
 const usage={usageByProvider:{claude:{rateLimitsByLimitId:{claude:{primary:{windowDurationMins:300,usedPercent:85,resetsAt:now+3600},secondary:{windowDurationMins:10080,usedPercent:40,resetsAt:now+86400}}}}}};
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>{errors.push('dialog: '+d.message());void d.dismiss()});
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path==='/api/codex/models')return route.fulfill({json:{models:['claude','codex','gemini'].map(provider=>({id:'default',name:'默认',provider}))}});
  if(path==='/api/codex/usage')return route.fulfill({json:usage});
  if(request.method()==='POST'){
   const body=JSON.parse(request.postData()||'null');posts.push({path,body});
   if(path.endsWith('/stop')){history[id(1)]=history[id(1)].filter(m=>!m.id.startsWith('c'));return route.fulfill({json:{stopped:null,cancelled:['排队的话']}})}
   // As claude_bridge.py: a message sent while the turn runs waits (mode 'queue'); its rename/fork/cancel/run do not exist.
   if(/\/(rename|fork|cancel|run)$/.test(path))return route.fulfill({status:404,json:{error:'Not found'}});
   // claude_bridge.py lists a waiting job in the session's history until it runs.
   if(body.mode==='queue')history[id(1)].push({id:'c'.repeat(32)+':user',role:'user',text:body.text},{id:'c'.repeat(32)+':waiting',role:'system',text:'任务已收到，等待执行'});
   return route.fulfill({status:202,json:{job_id:'c'.repeat(32),thread_id:path.split('/')[4],status:'waiting'}});
  }
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:history[path.split('/')[4]]||[{id:'a1',role:'assistant',text:'回复'}],next_cursor:null}});
  if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:jobStatus,thread_id:id(1)}});
  return route.fulfill({json:{}});
 });
 const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const open=async(n,message)=>{await page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id(n));await page.waitForSelector(`[data-message-id="${message}"]`);await frames()};
 const shown=selector=>page.evaluate(selector=>{const e=document.querySelector(selector);return !!e&&!e.hidden&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden'},selector);
 const sections=()=>page.locator('#projects > section.activity-section').evaluateAll(nodes=>nodes.map(n=>n.id+':'+n.querySelector('.activity-heading').textContent));

 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 assert.deepEqual(await page.evaluate(()=>[cliMode(),cliBridge(),document.documentElement.className]),[true,true,'cli-mode'],'the CLI bridges\' page');

 // 待回答: once the prefetch has read the question, the session sits under 未读消息 and is counted.
 await page.waitForSelector(`#runningTasks .thread[data-thread-id="${id(2)}"] .task-label`);
 assert.deepEqual(await sections(),['runningTasks:运行与未读 · 2','recentTasks:近期会话 · 2'],'running and unread share a section above recent sessions');
 assert.equal(await page.locator(`#runningTasks .thread[data-thread-id="${id(2)}"]`).getAttribute('aria-label'),'问一个问题，有新消息');
 assert.equal(await page.locator(`#runningTasks .thread[data-thread-id="${id(2)}"] .task-label`).innerText(),'待回答');
 assert.equal(await page.locator('#notificationCount').innerText(),'1');
 assert.equal(await page.locator('#back').evaluate(()=>renderBackLabel()||document.querySelector('#back').getAttribute('aria-label')),'返回会话列表，1 个会话有新消息');
 await open(1,'a1');
 assert.equal(await shown('#runningSummary'),true,'最近 at the top right of a conversation, as on the desktop page');

 // No 重命名/分叉 for any tool, the CLI bridges have no rename or fork endpoints.
 const header=async()=>[await shown('#renameThread'),await shown('#forkThread')];
 assert.deepEqual(await header(),[false,false],'Claude: no 重命名/分叉');
 for(const [tool,n] of [['codex',4],['gemini',5]]){
  await page.locator(`#providerSwitch button[data-provider="${tool}"]`).click();await open(n,'a1');
  assert.deepEqual(await header(),[false,false],tool+': no 重命名/分叉 either');
 }
 await page.locator('#providerSwitch button[data-provider="claude"]').click();

 // Sent while the turn runs, the message queues and stays in the conversation as before; nothing in the strip.
 await open(1,'a1');
 await page.fill('#reply','排队的话');
 assert.equal(await page.locator('#send').innerText(),'排队发送');
 await page.click('#send');
 await page.waitForFunction(()=>document.querySelector('#reply').value==='');
 assert.deepEqual(posts.at(-1),{path:`/api/codex/threads/${id(1)}/turns`,body:{text:'排队的话',confirmed:true,model:'default',mode:'queue'}},'sent straight away, no dialog');
 assert.equal(await page.evaluate(()=>document.querySelector('#confirmDialog').open),false);
 await page.waitForFunction(()=>/排队的话[\s\S]*任务已收到，等待执行/.test(document.querySelector('#history').innerText),null,{timeout:5000});
 assert.equal(await page.locator('#history .bubble.user').filter({hasText:'排队的话'}).count(),1,'the queued message is in the conversation, once');
 assert.equal(await shown('#queuedInstructions'),false,'no queue strip');
 assert.equal(await page.locator('#queuedInstructions .queued-instruction').count(),0);
 // ■ 停止 (the empty box's button) takes the queued message back into the box.
 assert.equal(await page.locator('#send').innerText(),'■ 停止');
 await page.click('#send');await page.waitForFunction(()=>document.querySelector('#reply').value==='排队的话');
 assert.deepEqual(posts.at(-1),{path:`/api/codex/threads/${id(1)}/stop`,body:{}});
 assert.equal(posts.filter(p=>/\/(rename|fork|cancel|run)$/.test(p.path)).length,0,'never asks the bridge for what it lacks');
 await page.fill('#reply','');

 // Our composer: the admin's two rings (c02a7db), the warning dot on the model button, 整理 with text, 清空; the CLI row's
 // own spacing (8px since c02a7db).
 await page.evaluate(()=>loadUsage(true));await page.waitForSelector('#usage .usage-week');await frames();
 assert.deepEqual(await page.evaluate(()=>{const button=document.querySelector('#modelButton'),row=document.querySelector('#composerWrap .compose-actions');
  return [[...document.querySelectorAll('#usage .weekly-ring')].map(r=>r.innerText.trim()),document.querySelector('#quota').childElementCount,button.classList.contains('quota-warning'),getComputedStyle(button,'::after').content,getComputedStyle(row).columnGap,getComputedStyle(row).justifyContent]}),
  [['周','5H'],0,true,'""','8px','flex-end'],'his two rings, the dot, the CLI row\'s spacing');
 assert.equal(await shown('#clear'),true,'清空 in the CLI composer');
 await page.fill('#reply','整理一下');await frames();
 assert.equal(await shown('#rewriteDraft'),true,'整理 with text');
 await page.fill('#reply','');

 // 新建会话: his 清空 empties the name.
 await page.click('#newButton');
 await page.fill('#newTitle','新的会话');await page.click('#newClear');
 assert.equal(await page.inputValue('#newTitle'),'');
 await page.click('#newCancel');

 // Settings keep 运行中发送, with its roomy choices.
 await page.click('#settingsButton');
 assert.equal(await shown('#runningSendOptions'),true);
 assert.equal(await page.locator('#runningSendOptions label').first().evaluate(l=>getComputedStyle(l).minHeight),'46px');
 await page.click('#settingsClose');

 // Answering the form: 待回答 goes once the computer has the answer.
 jobStatus='delivered';
 await open(2,'q1');
 await page.locator('.question-form input[type=radio]').first().check();
 await page.locator('.question-form button[type=submit]').click();
 await page.waitForFunction(()=>!document.querySelector('#threadActivity').textContent.includes('待回答'));
 assert.deepEqual(posts.at(-1).path,`/api/codex/threads/${id(2)}/turns`);
 assert.deepEqual(errors,[]);
 console.log('PASS: CLI page: no 重命名/分叉 or desktop queue actions; Claude queued replies stay in the conversation, 待回答 / 运行与未读 / 新建 清空 work, the composer (his rings, 清空, our 整理 and dot) and 运行中发送 stay');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
