const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 try{
  const page=await browser.newPage({viewport:{width:process.env.VISUAL_MOBILE?390:1280,height:process.env.VISUAL_MOBILE?844:900}});page.setDefaultTimeout(5000);
  const errors=[],posts=[],machines=[{id:'217',label:'217'},{id:'218',label:'218'}];let fail=false,hold=null,projectsHold=null;
  const names={'217':{[id(1)]:'Original 217',[id(2)]:'Other conversation'},'218':{[id(1)]:'Original 218'}};
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const req=route.request(),url=new URL(req.url()),path=url.pathname,machine=url.searchParams.get('machine')||'217';
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects'&&projectsHold)await projectsHold;
   if(path==='/api/codex/projects')return route.fulfill({json:{machines,machine,projects:[{id:id(9),name:'Project',root:'C:/test',threads:Object.entries(names[machine]).map(([id,title])=>({id,title,status:{type:'idle'},updated_at:300}))}]}});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[]}});
   if(req.method()==='POST'&&path.endsWith('/rename')){
    const body=JSON.parse(req.postData());posts.push({path,machine,body});if(hold){const wait=hold;hold=null;await wait}
    if(fail)return route.fulfill({status:503,json:{error:'保存失败，请重试'}});
    names[machine][path.split('/')[4]]=body.title;return route.fulfill({json:{ok:true,title:body.title}});
   }
   return route.fulfill({json:{messages:[],next_cursor:null}});
  });
  const open=async tid=>{await page.evaluate(tid=>{const f=findThread(tid);return openThread(f.project,f.thread)},tid)};
  const shot=async name=>{if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/'+name+'-'+(process.env.VISUAL_MOBILE?'mobile':'desktop')+'.png',fullPage:true})}};
  const save=async title=>{await page.click('#renameThread');await page.fill('#renameInput',title);await shot('rename-dialog');await page.click('#renameSave')};
  const closed=()=>page.waitForFunction(()=>!document.querySelector('#renameDialog').open);
  // Desktop lists several machines together; select the exact source, not a filter toggle.
  const switchTo=async machine=>page.evaluate(({tid,machine})=>{const f=findThread(tid,machine);return openThread(f.project,f.thread)},{tid:id(1),machine});
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length);await open(id(1));
  await save('  Saved name  ');await closed();
  assert.equal(await page.locator('#threadTitle').innerText(),'Saved name');
  assert.equal(names['217'][id(2)],'Other conversation');assert.equal(names['218'][id(1)],'Original 218');
  assert.deepEqual(posts[0],{path:`/api/codex/threads/${id(1)}/rename`,machine:'217',body:{title:'Saved name'}});
  await open(id(2));await open(id(1));assert.equal(await page.locator('#threadTitle').innerText(),'Saved name');
  await page.reload();await page.waitForFunction(()=>projects.length);await open(id(1));
  assert.equal(await page.locator('#threadTitle').innerText(),'Saved name','server title survives page reload');
  fail=true;await save('Keep this retry');await page.waitForFunction(()=>document.querySelector('#renameError').textContent.includes('失败'));
  assert.equal(await page.inputValue('#renameInput'),'Keep this retry');
  assert.equal(await page.locator('#threadTitle').innerText(),'Saved name');assert.equal(names['217'][id(1)],'Saved name');
  fail=false;await page.click('#renameSave');await closed();assert.equal(names['217'][id(1)],'Keep this retry');
  await page.click('#renameThread');await page.fill('#renameInput','Cancelled');const count=posts.length;
  await page.click('#renameCancel');assert.equal(posts.length,count);assert.equal(names['217'][id(1)],'Keep this retry');
  await switchTo('218');await save('Second machine');await closed();assert.equal(names['218'][id(1)],'Second machine');
  await switchTo('217');assert.equal(await page.locator('#threadTitle').innerText(),'Keep this retry');
  assert.equal(posts.at(-1).machine,'218');
  let release;hold=new Promise(resolve=>release=resolve);const before=posts.length;
  await save('Late saved source');
  for(let i=0;posts.length===before;i++){assert(i<500);await page.waitForTimeout(10)}
  await page.locator('#renameSave').evaluate(button=>button.click());assert.equal(posts.length,before+1,'double click does not duplicate');
  await page.evaluate(tid=>{const f=findThread(tid);return openThread(f.project,f.thread)},id(2));release();await closed();
  assert.equal(await page.locator('#threadTitle').innerText(),'Other conversation','late save does not rename the newly opened session');
  assert.equal(names['217'][id(1)],'Late saved source');assert.equal(names['217'][id(2)],'Other conversation');
  let releaseProjects;
  projectsHold=new Promise(resolve=>releaseProjects=resolve);
  try{
   await save('Cached persisted name');await closed();
   await page.reload({waitUntil:'domcontentloaded'});
   await page.waitForFunction(()=>document.getElementById('threadTitle').textContent==='Cached persisted name');
   assert.equal(names['218'][id(1)],'Second machine','cache update preserves the same UUID on another machine');
  }finally{releaseProjects();projectsHold=null}
  assert.deepEqual(errors,[]);
  console.log('PASS: rename persistence, reload, session/machine isolation, failure retry and cancellation (mock backend)');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
