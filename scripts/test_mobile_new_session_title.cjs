const fs=require('fs'),assert=require('assert'),{execFileSync}=require('child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// 新建会话 on the CLI workspace (Jonty, 2026-12-09): the dialog asks for a name only. 创建 creates the session empty on the
// chosen tool, project and model and opens it with the composer focused; nothing is sent to the agent. The first message
// from the composer is an ordinary send, and starts the CLI session. Left unnamed, the session is named after that message.
// The desktop workspace (the admin's page) keeps its 任务内容 dialog: compared with his latest page (BASE; his multi-select
// 190ee17 names each project option by machine too). Re-pin with ADMIN_LIVE in test_desktop_matches_admin.cjs.
const BASE='ada3b8b';
const SHOTS='/tmp/wa-newtitle-shots';
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 fs.mkdirSync(SHOTS,{recursive:true});
 const errors=[],dialogs=[];let page,posts,backend,failNext=null;
 const idle='11111111-1111-1111-1111-111111111111',made=n=>'aaaaaaaa-0000-4000-8000-'+String(n).padStart(12,'0');
 const cliListing=()=>({provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}],projects:[
  {id:'claude-mat',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[
   {id:idle,title:'Idle chat',provider:'claude',model:'sonnet',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300,can_rename:true}]},
  {id:'codex-mat',name:'mat_llm',provider:'codex',root:'/home/u/mat_llm',threads:[]},
  {id:'gemini-mat',name:'mat_llm',provider:'gemini',root:'/home/u/mat_llm',threads:[]}]});
 const models={models:[{id:'default',name:'Claude 默认',provider:'claude'},{id:'sonnet',name:'Sonnet',provider:'claude'},
  {id:'default',name:'Codex 默认',provider:'codex'},{id:'gpt-test',name:'GPT test',provider:'codex'},{id:'default',name:'Gemini 默认',provider:'gemini'}]};
 // The bridge as far as the page can tell: a name and no text creates an empty session (新会话 until its first message names
 // it); a message is queued on the session (the CLI would start then); a task with text starts a session as before.
 const start=async(html,listing,viewport)=>{
  backend={listing,messages:{},untitled:new Set(),next:0};posts=[];
  page=await browser.newPage({viewport});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>{dialogs.push(d.message());void d.dismiss()});
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
  await page.route('**/*',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname,find=id=>backend.listing.projects.flatMap(p=>p.threads).find(t=>t.id===id);
   if(path==='/')return route.fulfill({contentType:'text/html',body:html});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:backend.listing});
   if(path==='/api/codex/models')return route.fulfill({json:models});
   if(request.method()==='POST'){
    const body=JSON.parse(request.postData());posts.push({path,body});
    if(failNext){const error=failNext;failNext=null;return route.fulfill({status:409,json:{error}})}
    const created=path.match(/^\/api\/codex\/projects\/([^/]+)\/threads$/),project=created&&backend.listing.projects.find(p=>p.id===created[1]);
    if(project&&!('text' in body)){
     const id=made(++backend.next),title=body.title.trim()||'新会话';if(!body.title.trim())backend.untitled.add(id);
     project.threads.unshift({id,title,provider:project.provider,model:body.model||'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:1000+backend.next,can_rename:true,can_cancel_queued:true});
     backend.messages[id]=[];
     return route.fulfill({status:201,json:{thread_id:id,title,status:'idle'}});
    }
    const turn=path.match(/^\/api\/codex\/threads\/([0-9a-f-]{36})\/turns$/),threadId=turn?turn[1]:made(++backend.next);
    if(turn&&backend.untitled.delete(threadId))find(threadId).title=body.text.trim().split('\n')[0].slice(0,80);
    return route.fulfill({status:202,json:{job_id:String(posts.length).repeat(32),thread_id:threadId,status:'waiting'}});
   }
   const history=path.match(/^\/api\/codex\/threads\/([0-9a-f-]{36})$/);
   if(history)return route.fulfill({json:{messages:backend.messages[history[1]]||[{id:'a1',role:'assistant',text:'上一轮的回复'}],next_cursor:null}});
   if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'waiting',events:[],next:0}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 };
 const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const shown=selector=>page.evaluate(selector=>{const e=document.querySelector(selector);return !!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden'},selector);
 const dialogOpen=id=>page.evaluate(id=>document.getElementById(id).open,id);
 const posted=async count=>{for(let i=0;posts.length<count;i++){assert(i<250,'the POST never arrived');await page.waitForTimeout(20)}};
 // Slides and fades done, so the dialog is measured at rest.
 const settled=async()=>{await frames();await page.evaluate(()=>Promise.all(document.getAnimations().filter(a=>a.effect?.getComputedTiming().iterations!==Infinity).map(a=>a.finished.catch(()=>{}))));await frames()};
 // What the new-session dialog shows.
 const dialogState=async()=>{await settled();return page.evaluate(()=>{
  const d=document.querySelector('#newDialog'),box=e=>{const r=e.getBoundingClientRect();return [r.left,r.top,r.width,r.height].map(Math.round).join(',')};
  const visible=e=>!!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden';
  return {text:d.innerText.replace(/\s+/g,' ').trim(),box:box(d),fields:[...d.querySelectorAll('label,input,textarea,select,button')].filter(visible).map(e=>(e.id||e.tagName.toLowerCase())+' '+box(e))};
 })};

 for(const width of [1280,390]){
  await start(fs.readFileSync('apps/mobile/index.html','utf8'),cliListing(),{width,height:width<500?844:900});
  if(width<500)assert.equal(await shown('#newButton'),true,'a phone starts on the list, where 新建 is');
  else{await page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},idle);await page.waitForSelector('[data-message-id="a1"]')}

  // The dialog asks for a name, not a task.
  await page.click('#newButton');await settled();
  assert.equal(await page.locator('#newDialog h2').innerText(),'新建会话');
  assert.equal(await shown('#newTitle'),true,'会话名称 field');
  assert.equal(await page.locator('label[for="newTitle"]').innerText(),'会话名称');
  assert.equal(await page.getAttribute('#newTitle','placeholder'),'可不填，默认用第一条消息');
  assert.equal(await page.getAttribute('#newTitle','maxlength'),'80');
  assert.equal(await page.evaluate(()=>document.querySelector('#newTitle').tagName+'/'+document.querySelector('#newTitle').type),'INPUT/text','one line');
  assert.equal(await shown('#newTask'),false,'no 任务内容 box');
  assert.equal(await shown('label[for="newTask"]'),false);
  assert.equal(await page.locator('#newReview').innerText(),'创建');
  for(const field of ['#newTool','#newProject','#newModel'])assert.equal(await shown(field),true,field+' stays');
  // It sits inside the dialog, as wide as the other fields, and nothing in the dialog overlaps or scrolls sideways.
  const layout=await page.evaluate(()=>{
   const d=document.querySelector('#newDialog'),r=d.getBoundingClientRect(),name=document.querySelector('#newTitle').getBoundingClientRect(),project=document.querySelector('#newProject').getBoundingClientRect();
   const items=[...d.querySelectorAll('h2,label,input,select,button')].filter(e=>e.getClientRects().length&&!e.closest('#newTool')).map(e=>({id:e.id||e.tagName,box:e.getBoundingClientRect()}));
   const overlaps=[];for(const [i,a] of items.entries())for(const b of items.slice(i+1))if(a.box.right>b.box.left+0.5&&b.box.right>a.box.left+0.5&&a.box.bottom>b.box.top+0.5&&b.box.bottom>a.box.top+0.5)overlaps.push(a.id+'/'+b.id);
   return {inside:name.left>=r.left&&name.right<=r.right,sameWidth:Math.abs(name.width-project.width)<1,height:Math.round(name.height),overlaps,sideways:d.scrollWidth>d.clientWidth+1,page:document.documentElement.scrollWidth<=innerWidth};
  });
  assert.deepEqual(layout,{inside:true,sameWidth:true,height:layout.height,overlaps:[],sideways:false,page:true},'dialog layout at '+width+'px');
  assert(layout.height>=40&&layout.height<=56,'a single-line field: '+layout.height+'px');
  await page.screenshot({path:`${SHOTS}/dialog-${width}.png`});
  await page.fill('#newTitle','整理交易日志');await frames();
  await page.screenshot({path:`${SHOTS}/dialog-${width}-named.png`});

  // 创建 creates the session, empty, with the chosen tool, project and model, and opens it: nothing is sent to the agent.
  await page.click('#newTool [data-provider="codex"]');await page.selectOption('#newProject','codex-mat');await page.selectOption('#newModel','gpt-test');
  await page.click('#newReview');
  await page.waitForFunction(()=>!document.querySelector('#newDialog').open);
  assert.deepEqual(posts,[{path:'/api/codex/projects/codex-mat/threads',body:{title:'整理交易日志',model:'gpt-test'}}],'a name only: no text');
  const first=made(1);
  await page.waitForFunction(id=>selectedThread?.id===id&&document.activeElement?.id==='reply',first);
  assert.equal(await dialogOpen('confirmDialog'),false);
  assert.equal(await page.locator('#threadTitle').innerText(),'整理交易日志');
  assert.equal(await shown('#reply'),true,'the composer is on screen');
  assert.equal(await page.evaluate(()=>document.querySelectorAll('#messages .bubble, #live .bubble').length),0,'an empty session: no messages, no 任务已收到');
  assert.deepEqual(await page.evaluate(()=>Object.keys(trackedJobs)),[],'no job');
  assert.equal(await page.locator('#providerSwitch [aria-pressed="true"]').getAttribute('data-provider'),'codex','the page follows the session\'s tool');
  assert.equal(await page.inputValue('#modelSelect'),'gpt-test','the composer has the chosen model');
  await settled();await page.screenshot({path:`${SHOTS}/session-${width}.png`});
  if(width<500)await page.click('#back');
  await page.waitForSelector(`#projects .thread[data-thread-id="${first}"]`);
  assert((await page.locator(`#projects .thread[data-thread-id="${first}"]`).innerText()).includes('整理交易日志'),'listed like any session');
  if(width<500)await page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},first);
  await frames();

  // The first message is an ordinary send from the composer.
  await page.fill('#reply','把交易日志整理成表格');await page.click('#send');await posted(2);
  assert.deepEqual(posts[1],{path:`/api/codex/threads/${first}/turns`,body:{text:'把交易日志整理成表格',confirmed:true,model:'gpt-test',mode:'queue'}});
  // The bridge lists its sessions with can_cancel_queued: a message it has not started yet waits at the composer, as for any send.
  await page.waitForFunction(job=>job in trackedJobs,'2'.repeat(32));
  await page.evaluate(()=>queueSync({projects:true}));await page.waitForTimeout(100);
  assert.equal(await page.locator('#threadTitle').innerText(),'整理交易日志','the name stays');

  // Left unnamed: 新会话 until the first message names it. Enter in the name field creates as well.
  if(width<500)await page.click('#back');
  await page.click('#newButton');
  assert.equal(await page.inputValue('#newTitle'),'','a created session leaves the field empty');
  await page.click('#newTool [data-provider="claude"]');await page.selectOption('#newProject','claude-mat');
  await page.locator('#newTitle').press('Enter');
  await page.waitForFunction(()=>!document.querySelector('#newDialog').open);
  assert.deepEqual(posts[2],{path:'/api/codex/projects/claude-mat/threads',body:{title:''}});
  const second=made(2);
  await page.waitForFunction(id=>selectedThread?.id===id&&document.activeElement?.id==='reply',second);
  assert.equal(await page.locator('#threadTitle').innerText(),'新会话');
  assert.equal(await page.locator('#providerSwitch [aria-pressed="true"]').getAttribute('data-provider'),'claude');
  await page.fill('#reply','修复登录页\n细节见日志');await page.click('#send');await posted(4);
  assert.deepEqual(posts[3],{path:`/api/codex/threads/${second}/turns`,body:{text:'修复登录页\n细节见日志',confirmed:true,model:'default',mode:'queue'}});
  await page.waitForFunction(job=>job in trackedJobs,'4'.repeat(32));
  await page.evaluate(()=>queueSync({projects:true}));
  await page.waitForFunction(()=>document.querySelector('#threadTitle').textContent==='修复登录页');

  // A refused create keeps the dialog open with the name and says why.
  if(width<500)await page.click('#back');
  await page.click('#newButton');await page.fill('#newTitle','不会创建');
  failNext='项目目录已不存在，只能查看历史';await page.click('#newReview');
  await page.waitForSelector('#newError:not(.hidden)');
  assert.equal(await page.locator('#newError').innerText(),'创建失败：项目目录已不存在，只能查看历史');
  assert.equal(await dialogOpen('newDialog'),true);
  assert.equal(await page.inputValue('#newTitle'),'不会创建');
  assert.equal(await page.locator('#threadTitle').innerText(),'修复登录页','the open session stays');
  // 清空 empties the name.
  await page.click('#newClear');assert.equal(await page.inputValue('#newTitle'),'');
  await page.click('#newCancel');
  assert.equal(posts.length,5);
  await page.close();
 }

 // The desktop workspace keeps its dialog: 任务内容, 核对任务 / 开始执行, and the task goes out as before.
 let base=null;try{base=execFileSync('git',['show',BASE+':apps/mobile/index.html'],{encoding:'utf8',stdio:['ignore','pipe','ignore']})}catch{}
 const plain=()=>({device:'Windows',projects:[{id:'p1',name:'work-anywhere',threads:[{id:idle,title:'整理首页布局',model:'gpt-5.5',status:{type:'idle'},updated_at:300}]}]});
 const multi=()=>({provider:'multi',desktop_ui:true,device:'Windows',providers:[{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true},{id:'claude',name:'Claude Code',ready:false}],
  projects:[{id:'p1',name:'work-anywhere',provider:'codex',threads:[{id:idle,title:'整理首页布局',provider:'codex',model:'gpt-5.5',status:{type:'idle'},updated_at:300}]}]});
 const desktop=async(html,listing,width)=>{
  await start(html,listing,{width,height:width<500?844:900});
  await page.click('#newButton');const state=await dialogState();
  await page.fill('#newTask','新开一个任务');await page.click('#newReview');await frames();
  if(await dialogOpen('confirmDialog'))await page.click('#confirmSend');
  await posted(1);const sent=posts.slice();await page.close();return {state,sent};
 };
 for(const [shape,listing] of [['desktop_bridge.py',plain],['multi + desktop_ui',multi]])for(const width of [390,1280]){
  const mine=await desktop(fs.readFileSync('apps/mobile/index.html','utf8'),listing(),width);
  assert(mine.state.text.includes('任务内容'),shape+': 任务内容');assert(!mine.state.text.includes('会话名称'),shape+': no 会话名称');
  assert(!mine.state.fields.some(f=>f.startsWith('newTitle ')),shape+': no name field');
  assert.equal(mine.sent[0].body.text,'新开一个任务',shape+': the task is sent');
  if(base)assert.deepEqual(mine,await desktop(base,listing(),width),`${shape} at ${width}px: the dialog and what it sends are as before`);
 }
 if(!base)console.log(`note: ${BASE} is not in this checkout; skipped the comparison with the page before 新建会话`);
 assert.deepEqual(dialogs,[],'no browser dialogs');
 assert.deepEqual(errors,[]);
 console.log('PASS: 新建会话 on the CLI workspace names the session and creates it empty (title only), opens it with the composer focused; the first message is an ordinary send; unnamed sessions take its first line; the desktop dialog is unchanged (390/1280)');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
