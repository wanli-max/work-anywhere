// Actual default hook -> two package rounds -> recipient UI with sender offline.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const mode=process.env.GEMINI_ROUND_BACKEND,gemini=['desktop','standalone'].includes(mode);
 const shots=gemini?'artifacts/gemini-'+mode+'-rounds':'artifacts';fs.mkdirSync(shots,{recursive:true});
 const child=spawn(process.env.PYTHON||'python',['-u',gemini?'scripts/test_gemini_forward_rounds.py':'scripts/test_forward_hosting.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const pending=[];readline.createInterface({input:child.stdout}).on('line',line=>pending.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),30000);pending.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=async body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900},acceptDownloads:true});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(10000);const errors=[],local=[];
   page.on('pageerror',error=>errors.push(error.message));
   page.on('request',request=>{if(/\/api\/codex\/.*(?:file|resource)|file:\/\//.test(request.url()))local.push(request.url())});
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   const open=async()=>{await page.click('#inboxButton');await page.locator('.inbox-item').first().click()};
   await page.goto(base);await open();
   assert.match(await page.locator('#inboxDetailNote').innerText(),/第 2 轮/);
   assert.equal(await page.locator('#inboxDetailBody .forward-package-asset').count(),2);
   await page.waitForFunction(()=>[...document.querySelectorAll('#inboxDetailBody img')].every(image=>image.complete&&image.naturalWidth===320));
   const [download]=await Promise.all([page.waitForEvent('download'),page.locator('#inboxDetailBody a').filter({hasText:'下载 回复 报告.pdf'}).click()]);
   assert.deepEqual(fs.readFileSync(await download.path()),Buffer.from('%PDF exact default reply'));
   await page.locator('#inboxDetailBody').evaluate(element=>element.scrollTop=0);
   fs.mkdirSync('artifacts',{recursive:true});await page.screenshot({path:shots+'/default-hosting-inbox-'+width+'.png',animations:'disabled'});
   await page.reload();await open();
   await page.waitForFunction(()=>[...document.querySelectorAll('#inboxDetailBody img')].every(image=>image.complete&&image.naturalWidth===320));
   assert.equal(await page.locator('#inboxDetailBody .forward-package-asset').count(),2);
   assert.deepEqual(local,[],'received copies never request sender local paths');
   assert.deepEqual(await command({op:'state'}),{router_calls:2,pending:0},'opening/reloading adds no routing or model work');
   assert.deepEqual(errors,[]);await context.close();
  }
  process.stdout.write('Default hook/two-round recipient image+PDF, offline source and reload passed at 1280/390; router outputs synthetic, model workers stopped.\n');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>{child.once('exit',resolve);setTimeout(()=>{child.kill();resolve()},5000).unref()})}
})().catch(error=>{console.error(error);process.exitCode=1});
