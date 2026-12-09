const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}}),errors=[],sent=[];
  page.setDefaultTimeout(6000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
  const tid='11111111-1111-4111-8111-111111111111',other='22222222-2222-4222-8222-222222222222';
  const project={id:'p',name:'work-anywhere',root:'/work',provider:'claude',threads:[{id:tid,title:'产品优化 2',provider:'claude',model:'default',status:{type:'idle'},updated_at:100},{id:other,title:'另一条会话',provider:'claude',model:'default',status:{type:'idle'},updated_at:99}]};
  const commands=[{name:'compact',title:'压缩上下文',description:'将早期对话整理为摘要，继续当前会话；会使用额度'},
   {name:'context',title:'查看上下文',description:'查看大小及组成'},
   {name:'effort',title:'调整推理强度',description:'例如 /effort medium'},
   {name:'clear',title:'清空上下文',disabled:true,reason:'请使用新建会话，原会话会保留'},
   {name:'custom:review',description:'<img src=x onerror=alert(1)>',aliases:['review']}];
  let state='loading',reads=0,delay,release;
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url()),path=url.pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path.includes('markdown-it'))return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path.endsWith('/projects'))return route.fulfill({json:{provider:'multi',online:true,providers:[{id:'claude',ready:true},{id:'codex',ready:true}],projects:[project]}});
   if(path.endsWith('/models'))return route.fulfill({json:{models:[{id:'default',name:'Claude 默认',provider:'claude'},{id:'sonnet',name:'Sonnet',provider:'claude'}]}});
   if(path.endsWith('/turns')){sent.push(JSON.parse(route.request().postData()));return route.fulfill({json:{job_id:'a'.repeat(32),thread_id:tid,status:'waiting'}})}
   if(path.includes('/threads/')){
    if(url.searchParams.get('commands')==='1'){
     reads++;
     if(state==='delayed'){delay=true;await new Promise(r=>release=r)}
     if(state==='old')return route.fulfill({json:{messages:[]}});
     if(state==='offline')return route.fulfill({status:503,json:{error:'机器离线'}});
     const loading=state==='loading'&&reads===1;
     return route.fulfill({json:{native_commands:{state:loading?'loading':'ready',commands:loading?[]:commands}}});
    }
    return route.fulfill({json:{messages:[],next_cursor:null,queued_instructions:[]}});
   }
   if(path.includes('/jobs/'))return route.fulfill({json:{id:'a'.repeat(32),thread_id:tid,status:'completed'}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test');await page.waitForFunction(()=>projects.length>0);
  await page.evaluate(id=>openThread(projects[0],projects[0].threads.find(t=>t.id===id)),tid);
  await page.fill('#reply','/');await page.waitForSelector('.slash-notice');assert.match(await page.locator('#slashMenu').innerText(),/读取/);
  await page.waitForSelector('.slash-item');assert.equal(await page.locator('.slash-item').count(),5);
  assert.equal(sent.length,0,'opening and selecting commands never sends a task');
  await page.locator('.slash-item').filter({hasText:'压缩上下文'}).click();assert.equal(await page.inputValue('#reply'),'/compact ');assert.equal(sent.length,0);
  await page.fill('#reply','/compact 保留待办');await page.click('#send');await page.waitForFunction(()=>!document.querySelector('#reply').value);
  assert.equal(sent.length,1);assert.equal(sent[0].text,'/compact 保留待办');
  await page.fill('#reply','/compcat');await page.click('#send');assert.match(await page.locator('#composeError').innerText(),/不支持/);assert.equal(sent.length,1);assert.equal(await page.inputValue('#reply'),'/compcat');
  await page.fill('#reply','/clear');await page.click('#send');assert.match(await page.locator('#composeError').innerText(),/新建会话/);assert.equal(sent.length,1);
  await page.fill('#reply','/con');await page.keyboard.press('Tab');assert.equal(await page.inputValue('#reply'),'/context ');assert.equal(sent.length,1);
  await page.fill('#reply','/');await page.keyboard.press('ArrowDown');assert.equal(await page.locator('#reply').getAttribute('aria-activedescendant'),'slash-option-1');await page.keyboard.press('Escape');assert(await page.locator('#slashMenu').isHidden());
  await page.fill('#reply','/con');await page.dispatchEvent('#reply','keydown',{key:'Enter',isComposing:true,keyCode:229});assert.equal(await page.inputValue('#reply'),'/con');assert.equal(sent.length,1,'IME confirmation does not execute a command');
  await page.evaluate(()=>{window.savedCommandEnterSends=enterSends;enterSends=()=>false});await page.keyboard.press('Enter');assert.equal(await page.inputValue('#reply'),'/con\n');assert.equal(sent.length,1,'phone Enter keeps a newline');await page.evaluate(()=>{enterSends=window.savedCommandEnterSends});
  fs.mkdirSync('artifacts/native-commands',{recursive:true});
  for(const width of [320,390,1280])for(const theme of ['gemini-light','gemini-dark','classic','orange']){
   await page.setViewportSize({width,height:844});await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);await page.fill('#reply','/');
   assert.equal(await page.locator('#slashMenu img').count(),0,'command descriptions are plain text');
   const fit=await page.locator('#slashMenu').evaluate(m=>({screen:document.documentElement.scrollWidth<=innerWidth,menu:m.scrollWidth<=m.clientWidth,height:m.querySelector('button').getBoundingClientRect().height}));
   assert(fit.screen&&fit.menu&&fit.height>=44,JSON.stringify({width,theme,fit}));
   if(width===390)await page.screenshot({path:'artifacts/native-commands/'+theme+'.png',animations:'disabled'});
  }
  await page.fill('#reply','/review focus on tests');await page.click('#send');await page.waitForFunction(()=>!document.querySelector('#reply').value);assert.equal(sent.at(-1).text,'/review focus on tests');
  await page.evaluate(()=>claudeCommandCatalogs.clear());state='old';await page.fill('#reply','/');await page.waitForFunction(()=>document.querySelector('#slashMenu').textContent.includes('尚未支持'));
  await page.fill('#reply','/compact');await page.click('#send');assert.match(await page.locator('#composeError').innerText(),/尚未支持/);assert.equal(sent.length,2);
  await page.evaluate(()=>claudeCommandCatalogs.clear());state='offline';await page.fill('#reply','/');await page.waitForFunction(()=>document.querySelector('#slashMenu').textContent.includes('机器离线'));
  state='normal';await page.locator('#slashMenu button').click();await page.waitForSelector('.slash-item');
  await page.evaluate(()=>claudeCommandCatalogs.clear());state='delayed';await page.fill('#reply','/');while(!delay)await page.waitForTimeout(10);
  await page.evaluate(id=>openThread(projects[0],projects[0].threads.find(t=>t.id===id)),other);release();await page.waitForTimeout(100);assert(await page.locator('#slashMenu').isHidden());assert.equal(await page.inputValue('#reply'),'');
  await page.evaluate(()=>{selectedThread.provider='codex';updateSlashMenu()});await page.fill('#reply','/');assert.match(await page.locator('#slashMenu').innerText(),/goal/);assert(!await page.locator('#slashMenu').innerText().then(x=>x.includes('/compact')));
  assert.deepEqual(errors,[]);console.log('PASS: discovery, native dispatch, unknown/disabled guards, aliases, loading/offline/old bridge, keyboard, provider/session isolation, mobile themes');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
