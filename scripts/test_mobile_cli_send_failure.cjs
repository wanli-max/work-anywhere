const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// On a phone the user often sends a reply and goes straight back to the session list.
// If that send then fails, the list says so, and the session gets its unsent text back.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});page.setDefaultTimeout(5000);
 const errors=[],dialogs=[],posts=[];let failNext=null,hold=null;
 page.on('pageerror',e=>errors.push(e.message));
 page.on('dialog',d=>{dialogs.push(d.message());void d.dismiss()});
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 const idle='11111111-1111-1111-1111-111111111111',other='22222222-2222-2222-2222-222222222222';
 const listing={provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}],projects:[
  {id:'claude-mat',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[
   {id:idle,title:'Idle chat',provider:'claude',model:'sonnet',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300},
   {id:other,title:'Other chat',provider:'claude',model:'sonnet',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:200}]}]};
 const models={models:[{id:'default',name:'Claude 默认',provider:'claude'},{id:'sonnet',name:'Sonnet',provider:'claude'}]};
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path==='/api/codex/models')return route.fulfill({json:models});
  if(request.method()==='POST'){
   posts.push({path,body:JSON.parse(request.postData())});
   if(hold){const wait=hold;hold=null;await wait}
   if(failNext){const error=failNext;failNext=null;return route.fulfill({status:409,json:{error}})}
   return route.fulfill({status:202,json:{job_id:String(posts.length).repeat(32),thread_id:path.split('/')[4],status:'waiting'}});
  }
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a1',role:'assistant',text:'上一轮的回复'}],next_cursor:null}});
  if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'waiting'}});
  return route.fulfill({json:{}});
 });
 const thread=id=>page.locator(`#projects .project .thread[data-thread-id="${id}"]`);
 const holdNextPost=()=>{let release;hold=new Promise(resolve=>release=resolve);return release};
 const posted=async count=>{for(let i=0;posts.length<count;i++){assert(i<250,'the POST never arrived');await page.waitForTimeout(20)}};
 // Send from a session and go back to the list before the bridge answers.
 const sendAndGoBack=async(id,text,error)=>{
  await thread(id).click();await page.waitForSelector('#composerWrap:not(.hidden)');
  const release=holdNextPost(),sent=posts.length;failNext=error;
  await page.fill('#reply',text);await page.click('#send');
  await posted(sent+1);
  await page.click('#back');
  assert.equal(await page.locator('#projects').isVisible(),true,'the session list is showing');
  return release;
 };
 const failure=page.locator('#sendFailure');

 await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>projects.length>0);
 await page.locator('#projects details.project > summary').click();
 assert.equal(await failure.isVisible(),false);

 // The send fails while the list is showing: the list says so and names the session.
 let release=await sendAndGoBack(idle,'手机上写的回复','电脑暂时连不上');
 release();
 await failure.waitFor({state:'visible'});
 assert.equal(await failure.innerText(),'发送失败：电脑暂时连不上（会话「Idle chat」）。点这里回到这条会话，内容还在。');
 // Tapping it opens that session with the text back in the box and the reason above it.
 await failure.click();
 await page.waitForSelector('#composerWrap:not(.hidden)');
 assert.equal(await page.locator('#threadTitle').innerText(),'Idle chat');
 assert.equal(await page.inputValue('#reply'),'手机上写的回复');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：电脑暂时连不上');
 await page.click('#back');
 assert.equal(await failure.isVisible(),false,'the notice is gone once its session was opened');
 // And sending it again works.
 await thread(idle).click();
 assert.equal(await page.inputValue('#reply'),'','the text comes back once, not on every visit');
 assert.equal(await page.locator('#composeError').isVisible(),false);

 // Opening the session from the list instead of the notice also brings the text back.
 await page.click('#back');
 release=await sendAndGoBack(idle,'第二条回复','会话不存在');
 release();
 await failure.waitFor({state:'visible'});
 await thread(idle).click();
 assert.equal(await page.inputValue('#reply'),'第二条回复');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：会话不存在');
 const before=posts.length;await page.click('#send');
 await posted(before+1);
 assert.deepEqual(posts.at(-1).body,{text:'第二条回复',confirmed:true,model:'sonnet',mode:'queue'});
 await page.waitForFunction(()=>document.querySelector('#reply').value==='');
 await page.click('#back');
 assert.equal(await failure.isVisible(),false);

 // A send that goes through after leaving shows no notice.
 release=await sendAndGoBack(idle,'这条会成功',null);
 release();
 await page.waitForFunction(job=>job in trackedJobs,String(posts.length).repeat(32));
 assert.equal(await failure.isVisible(),false);

 // Failing while another session is open: the error shows in that session's box, naming the session it was for,
 // and the text returns to its own session.
 release=await sendAndGoBack(idle,'给空闲会话的','任务内容为空或过长');
 await thread(other).click();await page.fill('#reply','另一条的草稿');
 release();
 await page.waitForSelector('#composeError:not(.hidden)');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：任务内容为空或过长（会话「Idle chat」）');
 assert.equal(await page.inputValue('#reply'),'另一条的草稿');
 await page.click('#back');
 assert.equal(await failure.isVisible(),false,'the error was already shown in the open session');
 await thread(idle).click();
 assert.equal(await page.inputValue('#reply'),'给空闲会话的');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：任务内容为空或过长');

 assert.deepEqual(dialogs,[],'no browser dialogs');
 assert.deepEqual(errors,[]);
 console.log('PASS: a send that fails after going back to the list is reported there, and its session gets the text back');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
