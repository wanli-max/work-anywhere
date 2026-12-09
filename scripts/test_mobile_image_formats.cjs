// Real image resources/rendering; synthetic pixels and a non-login QR, no models.
// Requires the optional QR_TEST_DEPS described by image_format_fixture.py.
const {spawn,spawnSync}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs'),path=require('path');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn('python',['-u','scripts/image_format_fixture.py'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',s=>stderr+=s);
 const first=new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('fixture timeout: '+stderr.slice(-2000))),15000);readline.createInterface({input:child.stdout}).on('line',s=>{try{const data=JSON.parse(s);clearTimeout(timer);resolve(data)}catch{}})});
 try{
  const fixture=await first,base='http://127.0.0.1:'+fixture.port,output=process.env.TEST_SCREENSHOTS||'artifacts';fs.mkdirSync(output,{recursive:true});
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage(),errors=[];page.setDefaultTimeout(8000);page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','claude'));
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   for(const expected of fixture.images){
    const img=page.locator('img[data-local-image-path][alt="'+expected.name+'"]');
    await img.waitFor();await img.scrollIntoViewIfNeeded();
    await page.waitForFunction(({name,width,height})=>{const img=document.querySelector('img[data-local-image-path][alt="'+name+'"]');return img?.complete&&img.naturalWidth===width&&img.naturalHeight===height},expected);
    const src=await img.getAttribute('src');assert(src.includes('/threads/'+fixture.thread+'/image?'));
    const resource=await context.request.get(base+src);assert.equal(resource.status(),200);assert.equal(resource.headers()['content-type'],expected.mime);
    assert.equal(resource.headers()['x-content-type-options'],'nosniff');assert.deepEqual(await resource.body(),Buffer.from(expected.bytes,'base64'));
    const bounds=await img.boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width+1);assert(Math.abs(bounds.width/bounds.height-expected.width/expected.height)<.02);
    const screenshot=path.join(output,'image-format-'+expected.name+'-'+width+'.png');await img.screenshot({path:screenshot});
    if(expected.payload){const result=spawnSync('python',['scripts/image_format_fixture.py','--decode',screenshot,expected.payload],{encoding:'utf8'});assert.equal(result.status,0,result.stderr||result.stdout);assert.equal(JSON.parse(result.stdout).decoded,expected.payload)}
   }
   await page.reload();for(const expected of fixture.images){const img=page.locator('img[data-local-image-path][alt="'+expected.name+'"]');await img.scrollIntoViewIfNeeded();await page.waitForFunction(name=>document.querySelector('img[data-local-image-path][alt="'+name+'"]')?.naturalWidth>0,expected.name)}
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS real PNG/JPEG/GIF/WebP MIME/bytes/rendering, path forms, aspect/reload at 1280/390; QR decoded from rendered element screenshots; no models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
