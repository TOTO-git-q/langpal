// Offline regression: 设置 › 模型与账号（Google Antigravity / ChatGPT 双引擎，模型和档位读到什么显示什么）
// + Google 登录 / 取消 + ChatGPT 登录（桌面壳 IPC / 没有壳时开浏览器，链接总能复制）+ 课程管家选哪家。
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {createMock} from './ui/mock-api.mjs';
const {chromium}=await import(process.env.LANGPAL_PLAYWRIGHT_MODULE||'playwright-core');
const root=process.env.LANGPAL_SOURCE_ROOT||path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const types={'.html':'text/html; charset=utf-8','.js':'text/javascript','.mjs':'text/javascript','.css':'text/css','.svg':'image/svg+xml','.png':'image/png','.ttf':'font/ttf','.json':'application/json'};
const browser=await chromium.launch({executablePath:process.env.LANGPAL_CHROME_PATH||undefined,headless:true,args:['--mute-audio']});

async function open(mockOptions={},{desktop=false}={}){
 const page=await browser.newPage({viewport:{width:1100,height:800}});page.setDefaultTimeout(8000);
 const errors=[],calls=[];page.on('pageerror',e=>errors.push(String(e)));
 const {handle}=createMock(mockOptions);
 if(desktop)await page.addInitScript(()=>{window.ipcOpened=[];window.langpalDesktop={isDesktop:true,minimize(){},toggleMaximize(){},close(){},openChatGPTLogin:async url=>{window.ipcOpened.push(url);return {opened:true};}};});
 else await page.addInitScript(()=>{window.opened=[];window.open=url=>{window.opened.push(url);return null;};});
 await page.route('**/*',async route=>{
  const req=route.request(),u=new URL(req.url());
  assert.equal(u.hostname,'models.test','External requests forbidden: '+req.url());
  if(u.pathname.startsWith('/api/')){
   const body=req.postData();calls.push({method:req.method(),path:u.pathname,body:(()=>{try{return JSON.parse(body);}catch{return body;}})()});
   const result=handle(req.url(),req.method(),body);
   if(!result)return route.fulfill({status:404,json:{detail:'mock: 未登记'}});
   return result.json!==undefined?route.fulfill({status:result.status,json:result.json}):route.fulfill({status:result.status,contentType:result.contentType,body:result.body});
  }
  const file=path.join(root,'frontend',u.pathname==='/'?'index.html':decodeURIComponent(u.pathname));
  try{return route.fulfill({contentType:types[path.extname(file)]||'application/octet-stream',body:await fs.readFile(file)});}
  catch{return route.fulfill({status:404,body:''});}
 });
 await page.goto('http://models.test/');
 await page.waitForSelector('#jine-messages .jm-row');
 return {page,errors,calls};
}
const models=async page=>{await page.evaluate(()=>LP.appShell.switchTab('settings'));await page.click('[data-settings-tab="models"]');await page.locator('[data-engine-now] strong').waitFor();};
const noOverflow=async page=>{for(const width of [1100,768,390]){await page.setViewportSize({width,height:800});assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'overflow at '+width);}await page.setViewportSize({width:1100,height:800});};

try {
 // 1. 模型页：只留 Google / ChatGPT 两家；模型和档位来自接口；未声明档位的标 default（虚线）
 {
  const {page,errors,calls}=await open({});
  await models(page);
  assert.deepEqual(await page.locator('#f-chat-engine option').evaluateAll(o=>o.map(x=>x.value)),['google','chatgpt']);
  assert.deepEqual(await page.locator('#f-utility-engine option').evaluateAll(o=>o.map(x=>x.value)),['auto','chatgpt','google']);
  await page.waitForFunction(()=>document.querySelector('#f-model-google').options.length>=3);
  assert.deepEqual(await page.locator('#f-model-google option').evaluateAll(o=>o.map(x=>x.value)),['gemini-4-neon','gemini-4-hydrogen','gemini-pro-orchestrator']);
  assert.deepEqual(await page.locator('#f-reasoning-google option').evaluateAll(o=>o.map(x=>x.textContent)),['低','中','高','很高']);
  assert.equal(await page.locator('#f-reasoning-google').inputValue(),'medium');
  await page.selectOption('#f-model-google','gemini-4-hydrogen');
  await page.waitForTimeout(150);
  assert.deepEqual(await page.locator('#f-reasoning-google option').evaluateAll(o=>o.map(x=>x.value)),['low','high']);
  assert.equal(calls.filter(c=>c.path==='/api/engines/google/reasoning').at(-1).body.model,'gemini-4-hydrogen');
  await page.selectOption('#f-model-google','gemini-pro-orchestrator');await page.waitForTimeout(150);
  assert.equal(await page.locator('#f-reasoning-google').evaluate(n=>n.classList.contains('guessed')),true);
  // 没登录的 ChatGPT 不去读模型
  assert.equal(calls.some(c=>c.path==='/api/engines/chatgpt/models'),false);
  await page.locator('[data-usage-panel] .usage-row').first().waitFor();
  await noOverflow(page);
  assert.deepEqual(errors,[]);
  await page.close();
 }
 // 2. Google 未登录时显示登录按钮，可发起登录与取消
 {
  const {page,errors,calls}=await open({googleOut:true});
  await models(page);
  const gCard=page.locator('[data-engine-block="google"]');
  await gCard.getByRole('button',{name:'登录 Google'}).click();
  await gCard.getByRole('button',{name:'取消'}).waitFor();
  assert.ok(calls.some(c=>c.path==='/api/engines/google/login'));
  await gCard.getByRole('button',{name:'取消'}).click();
  await gCard.getByRole('button',{name:'登录 Google'}).waitFor();
  assert.ok(calls.some(c=>c.path==='/api/engines/google/cancel'));
  assert.deepEqual(errors,[]);
  await page.close();
 }
 // 3. ChatGPT 登录：没有桌面壳 → window.open；链接总能复制；可以取消
 {
  const {page,errors,calls}=await open({});
  await models(page);
  const card=page.locator('[data-engine-block="chatgpt"]');
  await card.getByRole('button',{name:'登录 ChatGPT'}).click();
  await card.locator('[data-gpt="login"]').waitFor();
  assert.match(await card.locator('[data-gpt="link"]').inputValue(),/^http:\/\/127\.0\.0\.1:\d+\/begin\?ticket=/);
  assert.deepEqual(calls.find(c=>c.path==='/api/workspace-agent/siwc/login').body,{approved:true});
  assert.equal((await page.evaluate(()=>window.opened)).length,1);
  assert.equal(await card.locator('[data-gpt="login"]').getAttribute('data-opened'),'false');
  await card.getByRole('button',{name:'取消'}).click();
  await card.getByRole('button',{name:'登录 ChatGPT'}).waitFor();
  assert.ok(calls.some(c=>c.path==='/api/workspace-agent/siwc/cancel'));
  assert.deepEqual(errors,[]);
  await page.close();
 }
 {
  // 有桌面壳 → 走 IPC
  const {page,errors}=await open({},{desktop:true});
  await models(page);
  await page.locator('[data-engine-block="chatgpt"]').getByRole('button',{name:'登录 ChatGPT'}).click();
  await page.waitForFunction(()=>window.ipcOpened.length===1);
  assert.equal(await page.locator('[data-gpt="login"]').getAttribute('data-opened'),'true');
  assert.deepEqual(errors,[]);
  await page.close();
 }
 {
  // 已登录：显示邮箱、模型和档位来自账号
  const {page,errors,calls}=await open({gpt:true});
  await models(page);
  await page.locator('.gpt-who').getByText('p-chan@example.com').waitFor();
  await page.waitForFunction(()=>document.querySelector('#f-model-chatgpt').options.length===2);
  assert.equal(await page.locator('#f-model-chatgpt').inputValue(),'gpt-5.5');
  await page.selectOption('#f-reasoning-chatgpt','high');await page.waitForTimeout(150);
  assert.deepEqual(calls.filter(c=>c.path==='/api/engines/chatgpt/reasoning').at(-1).body,{model:'gpt-5.5',effort:'high'});
  await noOverflow(page);
  assert.deepEqual(errors,[]);
  await page.close();
 }
 // 4. 降级：醒目，写清主引擎和现在用的
 {
  const {page,errors}=await open({degraded:true});
  await models(page);
  await page.waitForFunction(()=>document.querySelector('[data-engine-now]').classList.contains('degraded'));
  assert.match(await page.locator('[data-engine-now]').innerText(),/现在用[\s\S]*ChatGPT[\s\S]*Google \(Antigravity\) 用不了/);
  assert.deepEqual(errors,[]);
  await page.close();
 }
 // 5. 课程管家：默认跟主引擎（请求里不带 provider）；换一家就带上；选中的那家不可用时说一句、不能发
 {
  const {page,errors,calls}=await open({});
  await page.evaluate(()=>LP.appShell.switchTab('workspace-agent'));
  await page.waitForFunction(()=>document.querySelector('.workspace-agent')?.getAttribute('aria-busy')==='false');
  const picker=page.locator('.workspace-agent-model');
  assert.equal(await picker.inputValue(),'main');
  assert.match(await picker.locator('option').first().innerText(),/默认 · Google/);
  await page.fill('#workspace-agent-input','hi');
  await page.locator('.workspace-agent-send').click();
  await page.waitForFunction(()=>document.querySelector('#workspace-agent-input').value==='');
  assert.equal('provider' in calls.find(c=>c.path==='/api/workspace-agent/plan').body,false);
  await picker.selectOption('chatgpt'); // 还没登录
  assert.match(await page.locator('.workspace-agent-provider').innerText(),/ChatGPT 用不了/);
  assert.equal(await page.locator('.workspace-agent-provider button').innerText(),'去设置');
  await page.fill('#workspace-agent-input','again');
  assert.equal(await page.locator('.workspace-agent-send').isDisabled(),true);
  assert.deepEqual(errors,[]);
  await page.close();
 }
 console.log('PASS: dual engines (Google + ChatGPT), models/levels, Google login/cancel, ChatGPT IPC/copy/cancel, degraded banner, concierge provider picker, 390/768/1100 widths.');
} finally { await browser.close(); }
