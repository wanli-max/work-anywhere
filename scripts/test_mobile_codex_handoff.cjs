// Native Codex handoff is explicit. Opening a branch must never submit a turn.
const fs=require('node:fs'), assert=require('node:assert/strict');
const {chromium,webkit}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const source='11111111-1111-4111-8111-111111111111', branch='22222222-2222-4222-8222-222222222222';
(async()=>{
 const browser=process.env.TEST_WEBKIT?await webkit.launch():await chromium.launch({executablePath:process.env.CHROME_PATH});
 try{
  for(const width of [390,1280]){
   const page=await browser.newPage({viewport:{width,height:844},isMobile:width<700,hasTouch:width<700});
   page.setDefaultTimeout(6000);
   const errors=[], posts=[];
   let created=false,blocked=true,modelReads=0;
   page.on('pageerror',error=>errors.push(error.message));
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','codex')});
   const original={id:source,provider:'codex',title:'原会话',local_open:true,can_fork_codex:true,model:'a',updated_at:100,status:{type:'idle'}};
   await page.route('**/*',route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
    if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
    if(path.endsWith('/models')){
     modelReads++;
     return route.fulfill({json:{models:[
      {id:'default',provider:'claude',name:'Claude 默认'},
      {id:'default',provider:'codex',name:'跟随 CLI · Alpha',cli_model:'a'},
      {id:'a',provider:'codex',name:'Alpha'},
      {id:'b',provider:'codex',name:'Beta',reasoning_efforts:['low','high','xhigh'],default_effort:'high',fast_tier:'priority'}
     ]}});
    }
    if(path.endsWith('/projects'))return route.fulfill({json:{provider:'multi',machine:'217',machines:[{id:'217',label:'217'}],
     providers:[{id:'codex',ready:true}],projects:[{id:'project',name:'demo',root:'/demo',provider:'codex',threads:[
      original,...(created?[{id:branch,provider:'codex',title:'新分支',model:'a',continued_from:source,status:{type:'idle'},updated_at:120}]:[])]}]}});
    if(req.method()==='POST'){
     const body=req.postDataJSON();posts.push({path,body});
     if(path==='/api/codex/threads/'+source+'/fork'&&!blocked){
      created=true;return route.fulfill({json:{thread_id:branch,title:body.title}});
     }
     return route.fulfill({status:409,json:{error:'测试拒绝'}});
    }
    if(path.includes('/threads/'))return route.fulfill({json:{messages:[{id:'one',role:'assistant',text:'已完成的历史'}],next_cursor:null}});
    return route.fulfill({json:{}});
   });
   await page.goto('http://workanywhere.test');
   await page.waitForFunction(()=>projects.length&&modelList?.length);
   const open=()=>page.evaluate(id=>{const f=findThread(id);return openThread(f.project,f.thread)},source);
   await open();
   assert.equal(await page.innerText('#send'),'在网页接续');
   assert((await page.innerText('#handoffText')).includes('各自独立'));
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   await page.fill('#reply','保留草稿');
   await page.click('#send');await page.click('#forkCancel');assert.equal(posts.length,0);
   await page.click('#send');await page.click('#forkConfirm');
   await page.waitForFunction(()=>!forkBusy);
   assert.equal(await page.inputValue('#reply'),'保留草稿');
   assert.equal(await page.evaluate(()=>selectedThread.id),source);
   blocked=false;
   await page.click('#modelButton');await page.click('#modelOptions [data-value="b"]');
   await page.click('#send');await page.fill('#forkTitleInput','新分支');await page.click('#forkConfirm');
   await page.waitForFunction(id=>selectedThread?.id===id&&!forkBusy,branch);
   assert.equal(await page.inputValue('#reply'),'保留草稿');
   assert.equal(await page.inputValue('#modelSelect'),'b');
   assert.equal(posts.length,2);assert(posts.every(p=>p.path.endsWith('/fork')));
   assert.deepEqual(posts.at(-1).body,{title:'新分支'});
   assert.equal(await page.innerText('#send'),'发送');
   const old=modelReads;
   await page.evaluate(()=>modelsReadAt=0);await page.click('#modelButton');
   await page.waitForFunction(()=>!modelRequest);assert(modelReads>old);
   assert.equal(await page.inputValue('#effortSelect'),'high');
   await page.locator('#effortButtons button').last().click();
   await page.keyboard.press('Escape');
   await page.click('#send');await page.waitForFunction(()=>!directBusy);
   assert.equal(posts.at(-1).path,'/api/codex/threads/'+branch+'/turns');
   assert.equal(posts.at(-1).body.thinking,'xhigh');assert.equal(posts.at(-1).body.model,'b');
   await open();
   assert.equal(await page.inputValue('#reply'),'保留草稿');
   assert(await page.isVisible('#openContinuation'));
   original.external_active=true;
   await page.evaluate(()=>loadProjects(true));
   assert(await page.isDisabled('#send'));assert(await page.isVisible('#terminalNote'));
   original.external_active=false;original.local_open=false;original.can_fork_codex=false;
   await page.evaluate(()=>loadProjects(true));
   assert.equal(await page.innerText('#send'),'发送');
   await page.click('#send');await page.waitForFunction(()=>!directBusy);
   assert.equal(posts.at(-1).path,'/api/codex/threads/'+source+'/turns');
   assert.deepEqual(errors,[]);await page.close();
  }
  console.log('PASS 390/1280 explicit Codex fork, failure and cancel, draft, model refresh, effort, original release');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
