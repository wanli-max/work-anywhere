const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// On the CLI workspace (bridge reports provider 'multi') the composer sends straight away:
// no confirmation dialog, the bridge handles an idle or running Claude turn, and errors
// show above the box instead of alert().
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
 const errors=[],dialogs=[],posts=[];let failNext=null,hold=null;
 page.on('pageerror',e=>errors.push(e.message));
 page.on('dialog',d=>{dialogs.push(d.message());void d.dismiss()});
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude');localStorage.setItem('workanywhere-running-send','steer')});
 const idle='11111111-1111-1111-1111-111111111111',busy='22222222-2222-2222-2222-222222222222',local='12121212-1212-1212-1212-121212121212';
 const listing={provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}],projects:[
  {id:'claude-mat',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[
   {id:idle,title:'Idle chat',provider:'claude',model:'sonnet',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300},
   {id:busy,title:'Busy chat',provider:'claude',model:'sonnet',status:{type:'active'},runtime_phase:'running',queued_count:0,can_stop_current:true,interrupt_control:{job_id:'a'.repeat(32),turn_id:'turn-1'},updated_at:400},
   {id:local,title:'Terminal chat',provider:'claude',model:'sonnet',status:{type:'active'},runtime_phase:'running',queued_count:0,updated_at:350,external_active:true}]}]};
 const models={models:[{id:'default',name:'Claude 默认',provider:'claude'},{id:'sonnet',name:'Sonnet',provider:'claude'},{id:'gpt-test',name:'GPT test',provider:'codex'}]};
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path==='/api/codex/models')return route.fulfill({json:models});
  if(request.method()==='POST'){
   const body=JSON.parse(request.postData());posts.push({path,body});
   if(hold){const wait=hold;hold=null;await wait}
   if(failNext){const error=failNext;failNext=null;return route.fulfill({status:409,json:{error}})}
   // 新建会话: a name and no text creates an empty session, as the bridge does (listed as the oldest, so it never decides a default).
   const project=!('text' in body)&&listing.projects.find(p=>path==='/api/codex/projects/'+p.id+'/threads');
   if(project){const id='abcdef00-0000-4000-8000-'+String(posts.length).padStart(12,'0'),title=body.title||'新会话';project.threads.unshift({id,title,provider:project.provider,model:body.model||'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:1});return route.fulfill({status:201,json:{thread_id:id,title,status:'idle'}})}
   return route.fulfill({status:202,json:{job_id:String(posts.length).repeat(32),thread_id:path.endsWith('/turns')?path.split('/')[4]:'new-thread',status:'waiting'}});
  }
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a1',role:'assistant',text:'上一轮的回复'}],next_cursor:null}});
  if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'waiting'}});
  return route.fulfill({json:{}});
 });
 const open=id=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const confirmOpen=()=>page.evaluate(()=>document.querySelector('#confirmDialog').open);
 // The next POST is answered only when the returned function is called, as on a slow connection.
 const holdNextPost=()=>{let release;hold=new Promise(resolve=>release=resolve);return release};
 const posted=async count=>{for(let i=0;posts.length<count;i++){assert(i<250,'the POST never arrived');await page.waitForTimeout(20)}};
 const shownTexts=()=>page.locator('#messages .bubble, #live .bubble').allTextContents();

 await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>projects.length>0);
 await open(idle);await page.waitForSelector('[data-message-id="a1"]');

 // Reply to an idle session: no dialog, queued, confirmed, with the session's model.
 assert.equal(await page.locator('#send').innerText(),'发送');
 // 清空 is in the CLI composer too since the admin's c02a7db (2026-12-08); it empties the box and sends nothing.
 assert.equal(await page.locator('#clear').isVisible(),true,'the CLI composer has the clear button');
 await page.fill('#reply','草稿');await page.click('#clear');
 assert.deepEqual([await page.inputValue('#reply'),posts.length],['',0],'清空 empties the box without sending');
 assert.equal(await page.locator('#jobStatus').innerText(),'Enter 发送，Shift+Enter 换行。');
 await page.fill('#reply','把测试也跑一遍');await page.click('#send');
 await page.waitForFunction(()=>[...document.querySelectorAll('#messages .bubble.user')].some(n=>n.textContent.includes('把测试也跑一遍')));
 assert.equal(await confirmOpen(),false,'sending never opens the confirmation dialog');
 assert.equal(posts.length,1);
 assert.equal(posts[0].path,'/api/codex/threads/'+idle+'/turns');
 assert.deepEqual(posts[0].body,{text:'把测试也跑一遍',confirmed:true,model:'sonnet',mode:'insert'});
 assert.equal(await page.inputValue('#reply'),'');

 // A running session: an empty box's button stops it (typing turns it into 排队发送, see test_mobile_stop.cjs).
 await open(busy);
 assert.equal(await page.locator('#send').innerText(),'■ 停止');
 assert.equal(await page.locator('#terminalNote').isVisible(),false);

 // A session running in a terminal on the computer can't take a message from the web until it ends:
 // the bridge would reject it, so the button is off and a note says why, instead of offering to queue.
 await open(local);
 assert.equal(await page.locator('#send').innerText(),'终端运行中');
 assert.equal(await page.locator('#send').isDisabled(),true);
 assert.equal(await page.locator('#terminalNote').isVisible(),true);
 const sentBefore=posts.length;
 await page.fill('#reply','等终端跑完再发');await page.locator('#reply').press('Enter');
 await page.waitForTimeout(100);
 assert.equal(posts.length,sentBefore,'Enter sends nothing either');
 assert.equal(await page.inputValue('#reply'),'等终端跑完再发','the text stays in the box');
 // Once the terminal run ends, the next refresh turns the button back on.
 Object.assign(listing.projects[0].threads[2],{status:{type:'idle'},runtime_phase:'idle',external_active:false});
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>!document.querySelector('#send').disabled);
 assert.equal(await page.locator('#send').innerText(),'发送');
 assert.equal(await page.locator('#terminalNote').isVisible(),false);
 Object.assign(listing.projects[0].threads[2],{status:{type:'active'},runtime_phase:'running',external_active:true});
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>document.querySelector('#send').disabled);
 // Leaving for a session the web can queue on turns the button back on.
 await open(busy);
 assert.equal(await page.locator('#send').isDisabled(),false);
 assert.equal(await page.locator('#send').innerText(),'■ 停止');
 assert.equal(await page.locator('#terminalNote').isVisible(),false);

 // A rejected send keeps the text and explains why above the box, without alert().
 failNext='这条会话正在本机工具中运行，请等待完成后再续聊';
 await page.fill('#reply','再试一次');await page.locator('#reply').press('Enter');
 await page.waitForSelector('#composeError:not(.hidden)');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：这条会话正在本机工具中运行，请等待完成后再续聊');
 assert.equal(await page.inputValue('#reply'),'再试一次');
 assert.equal(posts.at(-1).body.mode,'insert','a running session takes it into its turn (运行中发送 · 直接插入, chosen in Settings)');
 assert.deepEqual(dialogs,[],'no browser dialogs');
 await page.locator('#reply').press('End');await page.keyboard.type('！');
 assert.equal(await page.locator('#composeError').isVisible(),false,'typing clears the error');

 // Opening another session while a reply is still being sent: the reply goes to the session it was written in,
 // and the session now open keeps its draft and shows nothing of it.
 await open(idle);
 let release=holdNextPost(),sent=posts.length;
 await page.fill('#reply','只发给空闲会话');await page.click('#send');
 await posted(sent+1);
 await open(busy);await page.fill('#reply','忙碌会话的草稿');
 release();
 await page.waitForFunction(job=>job in trackedJobs,String(sent+1).repeat(32));
 assert.equal(posts.at(-1).path,'/api/codex/threads/'+idle+'/turns');
 assert.equal(await page.locator('#threadTitle').innerText(),'Busy chat');
 assert.equal(await page.inputValue('#reply'),'忙碌会话的草稿','the open session keeps its draft');
 assert(!(await shownTexts()).some(text=>text.includes('只发给空闲会话')),'the other session\'s message is not shown here');
 assert(!(await shownTexts()).some(text=>text.includes('任务已收到')),'nor its job status');
 await open(idle);
 assert((await page.locator('#messages .bubble.user').allTextContents()).some(text=>text.includes('只发给空闲会话')),'going back shows the message');

 // If that send fails, the error still shows, naming the session it was meant for.
 release=holdNextPost();sent=posts.length;failNext='这条会话正在本机工具中运行，请等待完成后再续聊';
 await page.fill('#reply','又一条给空闲会话');await page.click('#send');
 await posted(sent+1);
 await open(busy);await page.fill('#reply','忙碌会话的草稿');
 release();
 await page.waitForSelector('#composeError:not(.hidden)');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：这条会话正在本机工具中运行，请等待完成后再续聊（会话「Idle chat」）');
 assert.equal(await page.inputValue('#reply'),'忙碌会话的草稿');

 // A session created while a reply is still being sent does not take that reply: it stays with the session it was written in.
 release=holdNextPost();sent=posts.length;
 await page.fill('#reply','回复还在路上');await page.click('#send');
 await posted(sent+1);
 await page.click('#newButton');await page.fill('#newTitle','另起一个会话');await page.click('#newReview');
 await page.waitForFunction(()=>selectedThread?.title==='另起一个会话');
 assert.deepEqual(posts.at(-1).body,{title:'另起一个会话'});
 release();
 await page.waitForFunction(id=>Object.values(trackedJobs).some(job=>job.threadId===id&&job.text==='回复还在路上'),busy);
 assert.equal(posts.length,sent+2);
 assert.equal(posts[sent].path,'/api/codex/threads/'+busy+'/turns');
 assert(!(await shownTexts()).some(text=>text.includes('回复还在路上')),'the new session does not show the reply');
 await open(busy);
 assert((await page.locator('#messages .bubble.user').allTextContents()).some(text=>text.includes('回复还在路上')));
 assert.deepEqual(dialogs,[],'no browser dialogs');

 // 新建会话: pick tool, project and model and a name in one dialog, then create the session without a confirmation step.
 // The default project is the open session's folder for the chosen tool, else that tool's most recent project.
 listing.projects.push(
  {id:'claude-trading',name:'MiniTrading',provider:'claude',root:'/home/u/trading/MiniTrading',threads:[{id:'33333333-3333-3333-3333-333333333333',title:'Claude trading',provider:'claude',status:{type:'idle'},updated_at:500}]},
  {id:'codex-mat',name:'mat_llm',provider:'codex',root:'/home/u/mat_llm',threads:[{id:'44444444-4444-4444-4444-444444444444',title:'Codex mat',provider:'codex',status:{type:'idle'},updated_at:120}]},
  {id:'codex-trading',name:'MiniTrading',provider:'codex',root:'/home/u/trading/MiniTrading',threads:[{id:'55555555-5555-5555-5555-555555555555',title:'Codex trading',provider:'codex',status:{type:'idle'},updated_at:200}]},
  {id:'codex-others',name:'MiniTrading',provider:'codex',root:'/home/u/others/MiniTrading',threads:[{id:'66666666-6666-6666-6666-666666666666',title:'Codex others',provider:'codex',status:{type:'idle'},updated_at:150}]},
  {id:'gemini-notes',name:'notes',provider:'gemini',root:'/home/u/notes',threads:[{id:'77777777-7777-7777-7777-777777777777',title:'Gemini notes',provider:'gemini',status:{type:'idle'},updated_at:50}]},
  {id:'gemini-old',name:'old',provider:'gemini',root:'/home/u/old',threads:[{id:'88888888-8888-8888-8888-888888888888',title:'Gemini old',provider:'gemini',status:{type:'idle'},updated_at:10}]});
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>projects.some(p=>p.name==='MiniTrading'&&p.provider==='claude'));
 // Picking another tool in the dialog and cancelling leaves the selected tool, the top bar and the list as they were.
 const pressedTool=()=>page.locator('#providerSwitch [aria-pressed="true"]').getAttribute('data-provider');
 // The list shows one group per folder of the selected tool.
 const listedTools=()=>page.evaluate(()=>{const shown=[...document.querySelectorAll('#projects .project')].map(group=>group.dataset.projectId).sort().join();return ['claude','codex','gemini'].filter(tool=>projects.filter(p=>p.provider===tool).map(p=>'folder:'+p.root).sort().join()===shown)});
 await page.click('#newButton');await page.click('#newTool [data-provider="gemini"]');
 assert.equal(await pressedTool(),'claude','picking a tool in the dialog does not switch the top bar');
 await page.click('#newCancel');
 assert.equal(await page.evaluate(()=>activeProvider),'claude');
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-provider')),'claude');
 assert.equal(await pressedTool(),'claude');
 assert.deepEqual(await listedTools(),['claude'],'the list still shows the selected tool\'s sessions');
 // The open session is 'Busy chat' in claude-mat (/home/u/mat_llm); claude's most recent project is claude-trading.
 await page.click('#newButton');
 assert.equal(await page.locator('#newDialog h2').innerText(),'新建会话');
 assert.equal(await page.locator('#newReview').innerText(),'创建');
 assert.deepEqual(await page.locator('#newTool button').evaluateAll(list=>list.map(b=>[b.dataset.provider,b.getAttribute('aria-pressed')])),[['codex','false'],['gemini','false'],['claude','true']]);
 assert.deepEqual(await page.locator('#newProject option').allTextContents(),['MiniTrading','mat_llm']);
 assert.equal(await page.inputValue('#newProject'),'claude-mat','defaults to the open session\'s folder, not the most recent project');
 assert.deepEqual(await page.locator('#newModel option').allTextContents(),['默认','Sonnet']);

 await page.click('#newTool [data-provider="codex"]');
 assert.deepEqual(await page.locator('#newProject option').allTextContents(),['trading/MiniTrading','others/MiniTrading','mat_llm']);
 assert.equal(await page.inputValue('#newProject'),'codex-mat','the chosen tool\'s project in the open session\'s folder');
 assert.deepEqual(await page.locator('#newModel option').allTextContents(),['默认','GPT test']);
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-provider')),'claude','the selected tool changes only when a session is created');
 await page.click('#newTool [data-provider="gemini"]');
 assert.deepEqual(await page.locator('#newProject option').allTextContents(),['notes','old']);
 assert.equal(await page.inputValue('#newProject'),'gemini-notes','a tool with no project in that folder falls back to its most recent project');
 assert.deepEqual(await page.locator('#newModel option').allTextContents(),['默认']);
 await page.click('#newTool [data-provider="codex"]');
 await page.selectOption('#newProject','codex-others');
 await page.click('#newTool [data-provider="claude"]');
 assert.equal(await page.inputValue('#newProject'),'claude-trading','claude has no project in the picked folder');
 await page.click('#newTool [data-provider="codex"]');
 assert.equal(await page.inputValue('#newProject'),'codex-others','switching tools keeps the folder the user picked');
 await page.selectOption('#newModel','gpt-test');
 await page.fill('#newTitle','整理交易日志');
 const before=posts.length;await page.click('#newReview');
 await page.waitForFunction(()=>!document.querySelector('#newDialog').open);
 assert.equal(await confirmOpen(),false,'creating a session never opens the confirmation dialog');
 assert.equal(posts.length,before+1);
 assert.equal(posts.at(-1).path,'/api/codex/projects/codex-others/threads');
 assert.deepEqual(posts.at(-1).body,{title:'整理交易日志',model:'gpt-test'},'a name only: nothing is sent to the agent');
 await page.waitForFunction(()=>document.querySelector('#threadTitle').textContent==='整理交易日志');
 // The session is in Codex, so the page switches to Codex: the top bar, the list and the saved choice agree.
 assert.equal(await pressedTool(),'codex');
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-provider')),'codex');
 assert.deepEqual(await listedTools(),['codex']);

 // With no session open (picking a tool in the top bar closes it), the tool's most recent project is the default.
 await page.click('#providerSwitch [data-provider="claude"]');await page.click('#providerSwitch [data-provider="codex"]');
 await page.click('#newButton');
 assert.equal(await page.locator('#newTool [aria-pressed="true"]').getAttribute('data-provider'),'codex','the last tool is remembered');
 assert.equal(await page.inputValue('#newProject'),'codex-trading','with no open session the tool\'s most recent project is chosen');
 assert.equal(await page.inputValue('#newModel'),'','the model starts at 默认 again');
 assert.equal(await page.inputValue('#newTitle'),'','a created session leaves the name empty');
 // A background refresh while the dialog is open keeps the chosen project, even when another project of the tool becomes the most recent.
 await page.fill('#newTitle','另一个会话');
 listing.projects.find(p=>p.id==='codex-others').threads.unshift({id:'99999999-9999-9999-9999-999999999999',title:'Codex others new',provider:'codex',status:{type:'idle'},updated_at:900});
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>projects.some(p=>p.threads.some(t=>t.title==='Codex others new')));
 assert.deepEqual(await page.locator('#newProject option').allTextContents(),['others/MiniTrading','trading/MiniTrading','mat_llm'],'the refresh reorders the projects');
 assert.equal(await page.inputValue('#newProject'),'codex-trading','but keeps the one already chosen');
 assert.equal(await page.inputValue('#newTitle'),'另一个会话','and the typed name');
 failNext='项目目录已不存在，只能查看历史';
 await page.click('#newReview');
 await page.waitForSelector('#newError:not(.hidden)');
 assert.equal(posts.at(-1).path,'/api/codex/projects/codex-trading/threads');
 assert.equal(await page.locator('#newError').innerText(),'创建失败：项目目录已不存在，只能查看历史');
 assert.equal(await page.evaluate(()=>document.querySelector('#newDialog').open),true,'the dialog stays open on failure');
 assert.equal(await page.inputValue('#newTitle'),'另一个会话');
 await page.click('#newCancel');
 assert.deepEqual(dialogs,[],'no browser dialogs');
 assert.deepEqual(errors,[]);
 console.log('PASS: CLI composer sends without confirmation, sends the Claude preference on idle listings, shows errors inline; 新建会话 picks tool, project, model and a name in one step and sends nothing');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
