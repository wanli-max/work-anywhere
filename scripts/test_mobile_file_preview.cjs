const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const fixtureFiles={'GOAL.md':'# Synthetic goal\n目标版本：fixture-preview\n','GOAL-PROMPT.md':'# Synthetic prompt\n你是测试夹具\n'};
const tid='11111111-1111-1111-1111-111111111111',other='22222222-2222-2222-2222-222222222222';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 try{
  const page=await browser.newPage({viewport:{width:process.env.VISUAL_MOBILE?390:1280,height:process.env.VISUAL_MOBILE?844:900}});page.setDefaultTimeout(5000);const requests=[],errors=[];let hold=null;
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url()),path=url.pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:{machine:'win',machines:[{id:'win',label:'Windows'},{id:'other',label:'Other'}],projects:[{id:'p',name:'project',threads:[{id:tid,title:'test',status:{type:'idle'},updated_at:300},{id:other,title:'Other',status:{type:'idle'},updated_at:200}]}]}});
   if(path.endsWith('/file')){
    const target=url.searchParams.get('path');requests.push({target,machine:url.searchParams.get('machine'),path});if(hold){const wait=hold;hold=null;await wait}
    const name=target.split(/[\\/]/).pop();
    const failure={'missing.md':[404,'文件不存在或已移动'],'denied.md':[403,'此文件不允许通过预览读取'],'offline.md':[503,'目标电脑未连接'],'cwd.md':[409,'会话缺少有效的项目工作目录']}[name];
    if(failure)return route.fulfill({status:failure[0],json:{error:failure[1]}});
    const text=fixtureFiles[name];return route.fulfill({json:{name,text,markdown:true}});
   }
   if(path==='/api/codex/threads/'+tid){
    const text='[GOAL](E:/projects/upstream-work-anywhere/ignore_docs/GOAL.md) [PROMPT](E:/projects/upstream-work-anywhere/ignore_docs/GOAL-PROMPT.md) '+['missing','denied','offline','cwd'].map(x=>`[${x}](${x}.md)`).join(' ');
    return route.fulfill({json:{messages:[{id:'a',role:'assistant',text}],next_cursor:null}});
   }
   return route.fulfill({json:{models:[]}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length);
  await page.evaluate(tid=>{const f=findThread(tid);return openThread(f.project,f.thread)},tid);
  for(const [label,name] of [['GOAL','GOAL.md'],['PROMPT','GOAL-PROMPT.md']]){
   await page.locator('#messages').getByRole('link',{name:label,exact:true}).click();
   const text=fixtureFiles[name];
   await page.waitForFunction(()=>document.querySelector('#filePreviewBody').textContent!=='正在读取文件…');
   assert.equal(await page.locator('#filePreviewTitle').innerText(),name);
   assert((await page.locator('#filePreviewBody').innerText()).includes(text.split(/\r?\n/).find(x=>x.startsWith('目标版本：')||x.startsWith('你是'))||text.split(/\r?\n/)[1]));
   if(process.env.TEST_SCREENSHOTS&&label==='GOAL'){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/preview-'+(process.env.VISUAL_MOBILE?'mobile':'desktop')+'.png',fullPage:true})}
   assert.equal(requests.at(-1).machine,'win');assert.equal(requests.at(-1).path,`/api/codex/threads/${tid}/file`);
   await page.click('#filePreviewClose');
  }
  for(const [label,message] of [['missing','文件不存在'],['denied','不允许'],['offline','未连接'],['cwd','有效的项目工作目录']]){
   await page.locator('#messages').getByRole('link',{name:label,exact:true}).click();
   await page.waitForFunction(message=>document.querySelector('#filePreviewBody').textContent.includes(message),message);await page.click('#filePreviewClose');
  }
  let release;hold=new Promise(resolve=>release=resolve);
  const before=requests.length;await page.locator('#messages').getByRole('link',{name:'GOAL',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#filePreviewBody').textContent==='正在读取文件…');
  for(let i=0;requests.length===before;i++){assert(i<500,'preview request never arrived');await page.waitForTimeout(10)}
  await page.evaluate(other=>{const f=findThread(other);return openThread(f.project,f.thread)},other);
  release();await page.waitForFunction(()=>document.querySelector('#filePreviewBody').textContent.includes('已切换'));
  await page.click('#filePreviewClose');
  const paths=await page.evaluate(()=>['E:/my%20project/%E4%B8%AD%E6%96%87.md','E:\\my project\\中文.md','file:///E:/my%20project/%E4%B8%AD%E6%96%87.md','notes.md#L12'].map(localTextPath));
  assert.deepEqual(paths,['E:/my project/中文.md','E:\\my project\\中文.md','E:/my project/中文.md','notes.md']);
  assert.equal(await page.evaluate(()=>localTextPath('file:///E:/literal%2520.md')),'E:/literal%20.md','file URI is decoded exactly once');
  assert.deepEqual(errors,[]);console.log('PASS: Markdown link clicks, local file contents, selected machine/thread, Windows paths and distinct errors (mock API)');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
