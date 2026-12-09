// Invoked by test_preview_routing.py against isolated real cloud/desktop HTTP servers.
const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=process.env.PREVIEW_CDP_URL?await chromium.connectOverCDP(process.env.PREVIEW_CDP_URL):await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 try{
  for(const viewport of (process.env.PREVIEW_ALL_VIEWPORTS?[{width:1280,height:900},{width:390,height:844}]:[{width:1280,height:900}])){
  const page=await browser.newPage({viewport}),errors=[];page.setDefaultTimeout(7000);
  page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url());
   if(url.pathname==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(url.pathname==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(url.pathname.startsWith('/api/codex/')){
    const response=await route.fetch({url:process.env.PREVIEW_API_URL+url.pathname+url.search,headers:{'X-WorkAnywhere-User':'jontyhuang'}});
    return route.fulfill({response});
   }
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');
  for(const machine of ['217','218']){
   if(machine==='218'){if(viewport.width<=700)await page.click('#back');await page.locator('#machineSwitch button[data-machine="218"]').click()}
   await page.getByText('Preview '+machine,{exact:true}).first().click();
   for(const [label,expected] of [['relative','answer from machine '+machine],['cross','authorized '+machine],['uri','answer from machine '+machine],['line','answer from machine '+machine]]){
    await page.locator('#messages').getByRole('link',{name:label,exact:true}).click();
    await page.waitForFunction(expected=>document.querySelector('#filePreviewBody').textContent.includes(expected),expected);
    assert((await page.locator('#filePreviewBody').innerText()).includes(expected));
    if(process.env.TEST_SCREENSHOTS&&label==='relative'){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/linux-preview-'+machine+'-'+viewport.width+'.png',fullPage:true})}
    await page.click('#filePreviewClose');
   }
  }
  await page.unrouteAll({behavior:'wait'});
  assert.deepEqual(errors,[]);console.log('PASS: user link clicks -> real cloud API -> selected desktop bridge -> dynamic authorized file bytes, both machines; width '+viewport.width);
  await page.close();
  }
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
