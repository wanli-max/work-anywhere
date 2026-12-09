const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace): the last 权限 picked is the default for new sessions only. An existing session shows and
// sends this browser's choice for it, else the mode it last ran with (the bridge lists `permission` only below full
// access), else 完全放权; a send carries `permission` exactly when it differs from what the bridge assumes.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];
 const picked='11111111-1111-1111-1111-111111111111',plain='22222222-2222-2222-2222-222222222222',edits='33333333-3333-3333-3333-333333333333',lowered='44444444-4444-4444-4444-444444444444';
 const thread=(id,title,extra={})=>({id,title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300,...extra});
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}];
 const listing={provider:'multi',device:'217',providers,projects:[{id:'claude-wa',name:'work-anywhere',provider:'claude',root:'/home/u/wa',threads:[
  thread(picked,'这台浏览器选过每步需批准'),thread(plain,'上次完全放权运行'),thread(edits,'上次自动接受改文件',{permission:'edits'}),thread(lowered,'上次每步需批准，这里改回完全放权',{permission:'ask'})]}]};
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(([a,d])=>{window.EventSource=class extends EventTarget{close(){}};
  if(!sessionStorage.getItem('seeded')){sessionStorage.setItem('seeded','1');localStorage.setItem('workanywhere-provider','claude');localStorage.setItem('workanywhere-send-mode','fast');
   localStorage.setItem('workanywhere-permissions',JSON.stringify({[a]:'ask',[d]:'full',default:'ask'}))}},[picked,lowered]);
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'默认',provider:'claude'}]}});
  if(request.method()==='POST'){posts.push({path,body:JSON.parse(request.postData()||'null')});return route.fulfill({status:202,json:{job_id:String(posts.length).padStart(32,'0'),thread_id:path.split('/')[4],status:'waiting'}})}
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a-'+path.split('/')[4].slice(0,2),role:'assistant',text:'上一轮'}],next_cursor:null}});
  if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'running'}});
  return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 const open=id=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const checked=async()=>{await page.click('#modelButton');await page.waitForSelector('#permissionOptions [data-permission]');
  const mode=await page.locator('#permissionOptions [aria-checked="true"]').getAttribute('data-permission');await page.keyboard.press('Escape');return mode};
 const send=async id=>{
  await open(id);await page.waitForSelector(`[data-message-id="a-${id.slice(0,2)}"]`);
  const shown=await checked(),before=posts.length;
  await page.fill('#reply','继续');await page.press('#reply','Enter');
  for(let i=0;i<100&&posts.length===before;i++)await new Promise(r=>setTimeout(r,20));
  assert.equal(posts.length,before+1,'sent');assert.equal(posts.at(-1).path,`/api/codex/threads/${id}/turns`);
  await new Promise(r=>setTimeout(r,200));// let the send settle before the next session
  return [shown,posts.at(-1).body.permission];
 };

 assert.deepEqual(await send(plain),['full',undefined],'last ran with full access: 完全放权, not the last pick, and nothing to send');
 assert.equal(await page.locator('#permissionIcon').isVisible(),false,'no mark below full access');
 assert.deepEqual(await send(edits),['edits',undefined],'its own mode, which the bridge already assumes');
 assert.deepEqual(await send(picked),['ask','ask'],'this browser\'s choice for the session, sent because the bridge assumes full');
 assert.deepEqual(await send(lowered),['full','full'],'a choice back to full access is sent, the bridge assumes ask');
 // A new session takes the last pick.
 assert.equal(await page.evaluate(()=>JSON.parse(submitBody('immediate',{kind:'new',projectId:'claude-wa',projectName:'work-anywhere',text:'新任务'})).permission),'ask','a new session uses the last pick');
 await page.evaluate(()=>document.querySelector('#back').click());// back to the list (hidden at 1280)
 assert.equal(await page.evaluate(()=>currentPermission()),'ask','with no session open the menu offers the default for a new one');
 // A reply to a session the list does not show (yet) sends nothing: the bridge keeps that session's own mode.
 assert.equal(await page.evaluate(()=>JSON.parse(submitBody('immediate',{kind:'reply',threadId:'55555555-5555-5555-5555-555555555555',text:'继续'})).permission),undefined);

 assert.deepEqual(errors,[]);
 console.log('PASS: 权限 of an existing session is its own (browser choice, else last run, else full); the last pick applies to new sessions only; sends carry permission only when the bridge assumes otherwise');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
