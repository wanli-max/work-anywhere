const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// A stopped or failed task leaves half-streamed replies and commands behind. Reopening the session must show
// them as finished, not as still being written: whether the stop arrived while the session was open or not.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
  const busy='22222222-2222-2222-2222-222222222222',other='11111111-1111-1111-1111-111111111111';
  let running=true;
  const thread=(id,title,active)=>({id,title,provider:'gemini',model:'default',status:{type:active?'active':'idle'},runtime_phase:active?'running':'idle',queued_count:0,updated_at:300,history_rev:4});
  const listing=()=>({provider:'multi',device:'217',providers:[{id:'gemini',name:'Gemini',ready:true}],projects:[{id:'gp',name:'proj',provider:'gemini',root:'/h/p',threads:[thread(busy,'Busy',running),thread(other,'Other',false)]}]});
  const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true});page.setDefaultTimeout(5000);
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','gemini')});
  await page.route('**/*',route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:listing()});
   if(path==='/api/codex/threads/'+busy)return route.fulfill({json:{messages:[{id:'u1',role:'user',text:'跑一下'}],next_cursor:null}});
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'o1',role:'assistant',text:'别的会话'}],next_cursor:null}});
   return route.fulfill({json:{}});
  });
  const open=async id=>{
   await page.waitForFunction(id=>typeof findThread==='function'&&!!findThread(id),id);
   await page.evaluate(id=>{const f=findThread(id);return openThread(f.project,f.thread)},id);
   await page.waitForTimeout(400);
  };
  const leftovers=()=>page.evaluate(()=>[...document.querySelectorAll('#messages .bubble.streaming,#messages [data-streaming="1"]')].map(n=>n.dataset.messageId));
  const stream=(id,role,delta)=>page.evaluate(([T,id,role,delta])=>handleStreamEvent({op:'delta',thread_id:T,id,role,phase:role==='command'?'command':'',delta}),[busy,id,role,delta]);
  await page.goto('http://workanywhere.test/');
  // 1. Stopped while open: the bridge sends op 'clear'.
  await open(busy);
  await stream('J:step:2','assistant','我先看一下');await stream('J:cmd:3','command','$ sleep 100');
  // Only the newest bubble of a running session shows as being written (7aed174): the reply before the command does not.
  await page.waitForFunction(()=>[...document.querySelectorAll('#messages [data-streaming="1"]')].map(n=>n.dataset.messageId).join()==='J:cmd:3');
  await page.evaluate(T=>handleStreamEvent({op:'clear',thread_id:T}),busy);
  assert.deepEqual(await page.evaluate(T=>threadCache.get(T).messages.filter(m=>m.streaming).map(m=>m.id),busy),[],'the saved copy is no longer marked as streaming');
  running=false;await page.evaluate(()=>queueSync({projects:true}));await page.waitForFunction(T=>!isRunning(findThread(T).thread),busy);
  await open(other);await open(busy);
  assert.deepEqual(await leftovers(),[],'reopened after a stop: nothing is shown as still being written');
  // 2. Left before the stop: no 'clear' reaches this page, the list says the task is over.
  running=true;await page.evaluate(()=>queueSync({projects:true}));await page.waitForFunction(T=>isRunning(findThread(T).thread),busy);
  await stream('K:step:5','assistant','又开始一轮');
  await page.waitForFunction(()=>document.querySelectorAll('#messages [data-streaming="1"]').length===1);
  await open(other);
  running=false;await page.evaluate(()=>queueSync({projects:true}));await page.waitForFunction(T=>!isRunning(findThread(T).thread),busy);
  await open(busy);
  assert.deepEqual(await leftovers(),[],'a session that is no longer running draws its saved stream as finished');
  assert.deepEqual(errors,[]);
  console.log('stream leftovers: ok');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
