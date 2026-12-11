// Real loopback HTTP and Chrome service worker; synthetic shell, no accounts/models.
const assert=require('node:assert/strict'),http=require('node:http'),{execFileSync}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const worker=execFileSync(process.env.PYTHON||'python',['-X','utf8','-B','-c',"import sys;sys.path.insert(0,'services/api');from push import SERVICE_WORKER;print(SERVICE_WORKER)"],{encoding:'utf8'});
(async()=>{
 let version='one',deny=false,server,browser;
 try{
  server=http.createServer((req,res)=>{
   res.setHeader('Cache-Control','no-store');
   if(req.url==='/sw.js'){res.setHeader('Content-Type','application/javascript');return res.end(worker)}
   if(req.url.startsWith('/assets/')){res.setHeader('Content-Type','application/javascript');return res.end('// synthetic asset')}
   if(req.url==='/login'){res.setHeader('Content-Type','text/html');return res.end('<title>Login</title><h1>Sign in</h1>')}
   if(typeof deny==='number'){res.writeHead(deny,{'Content-Type':'text/html'});return res.end('<title>Denied</title>Denied')}
   if(deny){res.writeHead(302,{Location:'/login'});return res.end()}
   res.setHeader('Content-Type','text/html');res.end('<!doctype html><title>Shell '+version+'</title><h1>Shell '+version+'</h1>');
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  const url='http://127.0.0.1:'+server.address().port;
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  const context=await browser.newContext(),page=await context.newPage();
  await page.goto(url);await page.evaluate(async()=>{await navigator.serviceWorker.register('/sw.js');await navigator.serviceWorker.ready;if(!navigator.serviceWorker.controller)await new Promise(r=>navigator.serviceWorker.addEventListener('controllerchange',r,{once:true}))});
  await page.reload();assert.equal(await page.title(),'Shell one');
  version='two';await page.reload();assert.equal(await page.title(),'Shell two','online reload must show newly deployed shell immediately');
  await page.evaluate(async()=>{await fetch('/assets/synthetic.js');if(await caches.match('/'))throw Error('authenticated document was cached')});
  await context.setOffline(true);await page.reload();assert.match(await page.locator('body').innerText(),/暂时无法连接网站/,'offline navigation must not restore an obsolete authenticated document');
  assert.equal(await page.evaluate(async()=>{const r=await fetch('/assets/synthetic.js');return r.text()}),'// synthetic asset','static asset cache remains usable offline');
  await context.setOffline(false);deny=true;await page.reload();assert.equal(await page.title(),'Login','auth redirect must never show cached signed-in shell');
  await context.setOffline(true);await page.goto(url);assert.match(await page.locator('body').innerText(),/暂时无法连接网站/,'auth redirect never exposes a cached signed-in document');
  for(const status of [401,403]){
   await context.setOffline(false);deny=false;await page.goto(url);assert.equal(await page.title(),'Shell two');
   deny=status;await page.reload();assert.equal(await page.title(),'Denied');
   await context.setOffline(true);await page.reload();assert.match(await page.locator('body').innerText(),/暂时无法连接网站/);
  }
  console.log('PASS: actual HTTP/Chrome worker uses fresh network documents, bounded offline error, cached static assets and no authenticated-document fallback');
 }finally{if(browser)await browser.close();if(server)await new Promise(r=>server.close(r))}
})().catch(e=>{console.error(e);process.exitCode=1});
