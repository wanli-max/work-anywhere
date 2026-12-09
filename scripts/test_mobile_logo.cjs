const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// The brand mark is the open-orbit silhouette painted with the theme's text gradient, so it changes colour with the theme.
// The admin's theme redesign (cd4aaea, 2026-12-08) gave 霓虹暗夜 its own neon gradient and 林间青雾 a green-to-amber one, the
// sidebar's mark a little brighter than the empty page's; the tab icon is unchanged.
const GEMINI='rgb(66, 133, 244)',NEON='rgb(56, 232, 255)',CLASSIC={'.brand':'rgb(45, 112, 83)','#empty':'rgb(40, 100, 73)'};
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:800}});const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path==='/api/codex/projects')return route.fulfill({json:{projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',status:{type:'idle'}}]}]}});
 return route.fulfill({json:{}});
 });
 const mark=selector=>page.evaluate(selector=>{const s=getComputedStyle(document.querySelector(selector),'::before');return {content:s.content,image:s.backgroundImage,colour:s.backgroundColor,shadow:s.boxShadow,mask:s.maskImage||s.webkitMaskImage,width:s.width,height:s.height}},selector);
 const token=name=>page.evaluate(name=>getComputedStyle(document.documentElement).getPropertyValue(name).trim(),name);
 const favicon=()=>page.evaluate(()=>document.getElementById('favicon')?.href||'');
 const choose=async value=>{await page.click('#settingsButton');await page.locator(`#settingsDialog input[name="theme"][value="${value}"]`).check();await page.click('#settingsClose');};
 const expectLogo=async(colour,label)=>{
  for(const selector of ['.brand','#empty']){
   const m=await mark(selector),start=typeof colour==='string'?colour:colour[selector];
   assert.equal(m.content,'""',`${label}: ${selector} no longer shows the letter W`);
   assert.ok(m.mask.startsWith('url("data:image/svg+xml'),`${label}: ${selector} is cut to the mark shape`);
   assert.ok(m.image.startsWith('linear-gradient(')&&m.image.includes(start),`${label}: ${selector} is painted with the theme gradient`);
   assert.equal(m.colour,'rgba(0, 0, 0, 0)',`${label}: ${selector} has no background tile`);
   assert.equal(m.shadow,'none',`${label}: ${selector} has no tile shadow`);
  }
 };

 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 await expectLogo(GEMINI,'gemini-light');
 assert.ok((await favicon()).startsWith('data:image/svg+xml'),'the page has an SVG tab icon');
 assert.ok((await favicon()).includes('4285f4'),'the tab icon starts with the Gemini gradient');
 assert.deepEqual([(await mark('.brand')).width,(await mark('.brand')).height],['30px','30px']);
 assert.deepEqual([(await mark('#empty')).width,(await mark('#empty')).height],['52px','52px']);
 assert.equal(await token('--brand-gradient'),'','the old W gradient is gone');
 assert.equal(await token('--brand-shadow'),'','the old W shadow is gone');

 await choose('gemini-dark');
 await expectLogo(NEON,'gemini-dark');
 await choose('classic');
 await expectLogo(CLASSIC,'classic');
 assert.ok((await favicon()).includes('1e7150'),'the tab icon turns green with the classic theme');
 await page.reload();await page.waitForSelector('.project summary');
 assert.ok((await favicon()).includes('1e7150'),'a reload in classic starts with the green tab icon');
 // The orange (Claude) theme paints the sidebar mark in its flat terracotta (the admin's palette) and uses the Gemini tab icon.
 await choose('orange');
 const orange=await mark('.brand');
 assert.ok(orange.mask.startsWith('url("data:image/svg+xml'),'orange: the mark keeps its shape');
 assert.deepEqual([orange.image,orange.colour],['none','rgb(183, 92, 61)'],'orange: the mark is painted terracotta');
 assert.ok((await favicon()).includes('4285f4'),'orange uses the Gemini tab icon');
 await choose('gemini-light');
 await expectLogo(GEMINI,'back to gemini-light');
 assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
