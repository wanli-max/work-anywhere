const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');

(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
  page.setDefaultTimeout(5000);
  const errors=[],posts=[],jobs=new Map(),now=Date.now()/1000;
  const busy='11111111-1111-1111-1111-111111111111',other='22222222-2222-2222-2222-222222222222';
  const tasks=id=>[...jobs.values()].filter(j=>j.thread_id===id&&j.status==='waiting');
  const enqueue=(text,at)=>{const id=String(jobs.size+1).padStart(32,'0');jobs.set(id,{id,thread_id:busy,text,created_at:at,status:'waiting'});return id};
  const original=enqueue('汇总本周回测结果',now-30);
  let legacy=false,steer=false;
  const started=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','codex')});
  await page.route('**/*',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',providers:[{id:'codex',ready:true}],projects:[{id:'p',name:'MiniTrading',provider:'codex',threads:[busy,other].map(id=>({id,provider:'codex',title:id===busy?'复核回测结果':'检查行情',status:{type:id===busy?'active':'idle'},runtime_phase:id===busy?'running':'idle',queued_count:tasks(id).length,can_stop_current:id===busy,interrupt_control:id===busy?{job_id:'a'.repeat(32),turn_id:'turn-1'}:null,updated_at:now}))}]}});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'Codex 默认',provider:'codex'}]}});
   if(path==='/api/codex/usage')return route.fulfill({json:{usageByProvider:{codex:{rateLimitsByLimitId:{codex:{primary:{windowDurationMins:300,usedPercent:15},secondary:{windowDurationMins:10080,usedPercent:30}}}}}}});
   if(path.endsWith('/turns')){
    const body=request.postDataJSON();posts.push(body);
    if(steer)return route.fulfill({json:{status:'steered',thread_id:busy,message_id:'inserted'}});
    return route.fulfill({json:{status:'waiting',thread_id:busy,job_id:enqueue(body.text,Date.now()/1000)}});
   }
   if(path.endsWith('/interrupt'))return route.fulfill({json:{job_id:'a'.repeat(32),turn_id:'turn-1',status:'interrupt_requested',queue_preserved:true}});
   if(path.includes('/jobs/'))return route.fulfill({json:jobs.get(path.split('/').pop())||{}});
   if(path.endsWith('/goal'))return route.fulfill({json:{goal:null}});// the Codex /goal card reads this beside the history
   if(path.includes('/threads/')){
    const id=path.split('/').pop(),pending=tasks(id);
    const pairs=pending.flatMap(j=>[{id:j.id+':user',role:'user',text:j.text},{id:j.id+':waiting',role:'system',text:'任务已收到，等待执行'}]);
    assert.equal(new URL(request.url()).searchParams.get('queue'),'separate');
    const messages=[{id:'a1',role:'assistant',text:'正在核对交易记录。'},...(id===busy?started:[]),...(legacy?pairs:[])];
    return route.fulfill({json:{messages,next_cursor:null,...(legacy?{}:{queued_instructions:pending.map(({id,text})=>({id,preview:text}))})}});
   }
   return route.fulfill({json:{}});
  });
  const open=id=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
  const strip=page.locator('#queuedInstructions');
  const queue=expected=>page.waitForFunction(texts=>JSON.stringify([...document.querySelectorAll('#queuedInstructions .queued-instruction-text')].map(e=>e.textContent))===JSON.stringify(texts),expected);
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  await open(busy);await queue(['汇总本周回测结果']);
  assert.equal(await strip.locator('.queued-instruction-label').innerText(),'排队中');
  await page.fill('#reply','核对成交量过滤条件');await page.click('#send');
  await queue(['汇总本周回测结果','核对成交量过滤条件']);
  assert.equal(posts[0].mode,'queue');
  assert.deepEqual(await strip.locator('.queued-instruction-label').allTextContents(),['排队 1','排队 2']);
  assert.equal(await strip.locator('button').count(),0);
  assert.doesNotMatch(await page.locator('#history').innerText(),/等待执行|汇总本周回测结果|核对成交量过滤条件/);
  await page.waitForFunction(()=>document.querySelector('#threadActivity').textContent.includes('排队 2'));
  for(const width of [320,390,1280]){
   await page.setViewportSize({width,height:844});
   // Read both boxes in one frame; ResizeObserver may refit the composer after a viewport change.
   await page.waitForFunction(width=>{const r=document.querySelector('#queuedInstructions').getBoundingClientRect(),input=document.querySelector('#composerWrap .composer').getBoundingClientRect();return r.width>0&&r.width<=width&&r.x>=0&&Math.abs(r.bottom-input.top)<2},width);
   if(width===390)await page.screenshot({path:'artifacts/codex-queue-mobile.png'});
  }
  await open(other);await strip.waitFor({state:'hidden'});
  await open(busy);await queue(['汇总本周回测结果','核对成交量过滤条件']);
  await page.reload();await page.waitForFunction(()=>selectedThread?.id===document.querySelector('#projects .thread.active')?.dataset.threadId&&!!selectedThread);
  await queue(['汇总本周回测结果','核对成交量过滤条件']);
  jobs.get(original).status='running';started.push({id:original+':user',role:'user',text:'汇总本周回测结果'});
  await page.evaluate(()=>eventStream.dispatchEvent(new MessageEvent('changes',{data:JSON.stringify({jobs:true,projects:true})})));
  await queue(['核对成交量过滤条件']);
  await page.locator('#history .bubble.user').filter({hasText:'汇总本周回测结果'}).waitFor();
  const old=enqueue('旧桥接也能看见',now+500);legacy=true;
  await page.evaluate(()=>queueSync({history:true}));await queue(['核对成交量过滤条件','旧桥接也能看见']);
  await page.click('#send');await page.waitForFunction(()=>!stopBusy);await queue(['核对成交量过滤条件','旧桥接也能看见']);
  assert.equal(await page.inputValue('#reply'),'');assert.equal(jobs.get(old).status,'waiting');
  steer=true;
  await page.evaluate(()=>{localStorage.setItem('workanywhere-running-send','steer');refreshComposerMode()});
  await page.fill('#reply','现在补充一个条件');await page.click('#send');
  await page.locator('[data-message-id="local:steer:inserted"]').waitFor();
  assert.equal(posts.at(-1).mode,'steer');assert.equal(await strip.isVisible(),true);
  steer=false;
  await page.fill('#reply','这条等下一轮');await page.click('#send');await queue(['核对成交量过滤条件','旧桥接也能看见','这条等下一轮']);
  assert.equal(posts.at(-1).mode,'steer','a requested insertion that the bridge queued uses the strip');
  assert.doesNotMatch(await page.locator('#history').innerText(),/这条等下一轮/);
  assert.deepEqual(errors,[]);
  console.log('PASS: Codex composer queue, per-session order, narrow and wide layouts, reload, dispatch, stop and steer');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
