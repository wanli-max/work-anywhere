// Real isolated history API/relay/native-file parsing; no real model or historical approval replay.
const {spawn}=require('child_process'),readline=require('readline'),fs=require('fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_question_replies.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const queue=[];readline.createInterface({input:child.stdout}).on('line',line=>queue.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);queue.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=async body=>{const promise=next();child.stdin.write(JSON.stringify(body)+'\n');return promise};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:1000},permissions:['clipboard-read','clipboard-write']});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[],writes=[];page.on('pageerror',e=>errors.push(e.message));
   page.on('request',request=>{if(request.method()==='POST'&&/\/threads\/.*\/(goal|turns)/.test(new URL(request.url()).pathname))writes.push(request.url())});
   await page.addInitScript(()=>{localStorage.setItem('workanywhere-provider','codex');window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   const latest=page.locator('[data-message-id="'+fixture.thread+':line:76"]');await latest.waitFor();
   assert.equal(await latest.locator('.message-body').innerText(),fixture.expected);
   assert(!(await latest.innerText()).includes('call_synthetic'));
   assert.equal(await latest.locator('script,img').count(),0);
   const broken=page.locator('[data-message-id="'+fixture.thread+':line:77"]');
   assert.match(await broken.locator('.role').innerText(),/保留原文/);assert(await broken.locator('.role').isVisible());
   assert.equal(await broken.locator('.message-body').innerText(),'<send_user_message_question_reply>broken</send_user_message_question_reply>');
   const literal=page.locator('[data-message-id="'+fixture.thread+':line:78"]');
   assert.equal(await literal.locator('.message-body').innerText(),'```xml\n'+fixture.raw_reply+'\n```');
   await latest.locator('.message-body').evaluate(body=>{const range=document.createRange();range.selectNodeContents(body);const selection=getSelection();selection.removeAllRanges();selection.addRange(range)});
   await page.keyboard.press('Control+c');assert.equal((await page.evaluate(()=>navigator.clipboard.readText())).replaceAll('\r\n','\n'),fixture.expected);
   await page.click('#older');const old=page.locator('[data-message-id="'+fixture.thread+':line:1"]');await old.waitFor();
   assert.equal(await old.locator('.message-body').innerText(),fixture.expected);
   // The existing visible assistant forwarding entry starts selection; include a user reply.
   await page.locator('.forward-message').first().click();
   await latest.locator('.forward-select').check();
   await page.click('#forwardSelectionNext');await page.locator('#forwardDialog[open]').waitFor();
   assert((await page.locator('#forwardPreview').inputValue()).includes(fixture.expected));
   await page.keyboard.press('Escape');
   await page.locator('#goalObjectiveText').click();
   assert.equal(await page.locator('#goalObjectiveText').innerText(),fixture.goal_display.trimStart());
   assert.equal(await page.evaluate(()=>getComputedStyle(document.querySelector('#goalObjectiveText')).whiteSpace),'pre-wrap');
   assert.equal(await page.evaluate(()=>goalDisplayText('普通目标\nC:\\temp\\_cache\\file.md\n literal \\n')),'普通目标\nC:\\temp\\_cache\\file.md\n literal \\n');
   await page.screenshot({path:'artifacts/question-replies-'+width+'.png'});
   await page.click('#goalObjectiveText');await page.click('#forwardSelectionCancel');await latest.locator('.message-body').evaluate(body=>body.scrollIntoView({block:'center'}));
   await page.screenshot({path:'artifacts/question-replies-focused-'+width+'.png'});
   await page.click('#goalEditBtn');await page.locator('#goalDialog[open]').waitFor();assert.equal(await page.locator('#goalObjective').inputValue(),fixture.goal_raw);await page.click('#goalCancel');
   await page.reload();await latest.waitFor();assert.equal(await latest.locator('.message-body').innerText(),fixture.expected);
   assert.equal((await command({op:'peek'})).goal.objective,fixture.goal_raw);assert.deepEqual(writes,[]);assert.deepEqual(errors,[]);
   await context.close();
  }
  console.log('PASS trusted question replies, original unknown/code, paths/entities, history pagination/refresh/copy/forward preview and read-only Goal display at 1280/390; real isolated API/relay/native-file storage');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>child.once('exit',resolve))}
})().catch(error=>{console.error(error);process.exitCode=1});
