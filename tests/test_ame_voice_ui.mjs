// Offline full-app test. Loads actual audio in muted Chromium, including cancellation and quick switching.
import {strict as assert} from 'node:assert';
import {readFile, readdir, mkdir} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
import {createMock} from './ui/mock-api.mjs';
const {chromium} = await import(process.env.LANGPAL_PLAYWRIGHT_MODULE || 'playwright-core');
const base = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const out = process.env.LANGPAL_VOICE_SCREENSHOTS;
const wavDir = path.join(base, 'backend/app/services/voice_samples');
const wav = await readFile(path.join(wavDir, (await readdir(wavDir)).find(p => p.endsWith('.wav'))));
const browser = await chromium.launch({executablePath:process.env.LANGPAL_CHROME_PATH, headless:true, args:['--mute-audio']});
const types = {'.html':'text/html;charset=utf-8','.js':'text/javascript','.css':'text/css','.json':'application/json',
  '.svg':'image/svg+xml','.png':'image/png','.woff2':'font/woff2'};
const make = (style,whisper,heart_mix) => ({
  ja:{style,speaker:'ナースロボ＿タイプＴ',style_name:style === 47 ? 'ノーマル' : '楽々',
    params:{speedScale:1,pitchScale:0,whisper,intonationScale:1,volumeScale:1,pauseLengthScale:1,prePhonemeLength:.1,postPhonemeLength:.1}},
  en:{base:'af_nicole',heart_mix,rate:1,pitch:2,breath:-35,nasal:1,close:2}
});
const presets = {private:make(48,.34,.4),sleepy:make(47,.31,.24),sweet:make(48,.15,.58)};
let saved = structuredClone(presets.private);
const config = () => ({presets,original:make(49,0,0),defaults:presets.private,saved,voicevox:{available:true,running:false},
  english_voices:['af_heart','af_nicole'],samples:{ja:'ねえ、もう寝ちゃうの？　あとちょっとだけ、そばにいて。',en:'Hey, are you going to sleep already? Stay with me a little longer.'}});
try {
  const page = await browser.newPage({viewport:{width:1100,height:760}});
  page.setDefaultTimeout(8500);
  const errors = [], patches = [], played = [], reads = [];
  let loads = 0, fail = false, failRead = false, delay = 0;
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(() => {
    window.sounds = [];
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function() { sounds.push(this); return play.call(this); };
  });
  const {handle} = createMock({solo:true,chatBubbleLimit:1});
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname;
    assert.equal(url.hostname,'ame.test');
    if (p === '/api/voice/character') {
      if (req.method() === 'PATCH') {
        const v = req.postDataJSON();
        if (fail) return route.fulfill({status:503,json:{detail:'临时不可用'}});
        saved[v.base ? 'en':'ja'] = v;
        patches.push(v);
      }
      return route.fulfill({json:config()});
    }
    if (p === '/api/voice/voicevox/speakers') {
      loads++;
      return route.fulfill({json:[{name:'ナースロボ＿タイプＴ',styles:[{name:'ノーマル',id:47},{name:'楽々',id:48}]},
        {name:'小夜/SAYO',styles:[{name:'ノーマル',id:46}]}]});
    }
    if (p.endsWith('/warm')) return route.fulfill({status:202,json:{ok:true}});
    if (p === '/api/voice/preview' || p.endsWith('/speech')) {
      if (p.endsWith('/speech')) reads.push(p);
      else played.push(req.postDataJSON());
      if (delay) await new Promise(r=>setTimeout(r,delay));
      if (failRead) return route.fulfill({status:502,json:{detail:'试听失败'}});
      return route.fulfill({contentType:'audio/wav',body:wav});
    }
    if (p.startsWith('/api/')) {
      const r = handle(req.url(),req.method(),req.postData());
      if (!r) return route.fulfill({status:404,json:{detail:'missing fixture'}});
      return route.fulfill(r);
    }
    const file = path.join(base,'frontend',p==='/'?'index.html':decodeURIComponent(p));
    try { return await route.fulfill({contentType:types[path.extname(file)] || 'application/octet-stream',body:await readFile(file)}); }
    catch { return route.fulfill({status:404,body:''}); }
  });
  const click = selector => page.locator(selector).click();
  const pressed = selector => page.locator(selector).getAttribute('aria-pressed');
  const shown = selector => page.locator(selector).isVisible();
  const shot = async name => { if (out) { await mkdir(out,{recursive:true}); await page.screenshot({path:path.join(out,name+'.png')}); } };
  const playing = () => page.waitForFunction(()=>sounds.at(-1)?.currentTime > .05 && !sounds.at(-1)?.paused);
  const silent = () => page.waitForFunction(()=>sounds.every(a=>a.paused));
  await page.goto('http://ame.test/');
  await page.waitForSelector('#jine-messages [data-action="speak"]');
  await page.waitForFunction(()=>LP.stage.character && LP.state.chatMain?.primary_id);
  assert.equal(await pressed('#jm-auto-read'),'false');
  await shot('chat');
  const speechBtn = page.locator('#jine-messages [data-action="speak"]').last();
  delay = 380;
  await speechBtn.click();
  await speechBtn.click();
  await page.waitForTimeout(500);
  assert.equal(await page.evaluate(()=>sounds.length),0,'cancelled chat voice must stay silent');
  delay = 0;
  await click('#jm-voice');
  await page.waitForSelector('[data-use="private"][aria-pressed="true"]');
  assert.equal(loads,0,'no full catalog on opening');
  assert.equal(await page.locator('[data-character-voice-advanced]').evaluate(d=>d.open),false);
  await page.evaluate(()=>document.fonts.ready);
  await shot('voice-ja');
  for (const width of [1100,900,768,390,340]) {
    await page.setViewportSize({width,height:844});
    const overflow = await page.evaluate(()=>['.settings-form-area','.ame-voice','.ame-choices','.ame-line'].filter(s=>{
      const e=document.querySelector(s);return e.scrollWidth>e.clientWidth+1;
    }));
    assert.deepEqual(overflow,[], 'overflow at '+width);
    if(width===390) await shot('voice-narrow');
  }
  await page.setViewportSize({width:1100,height:760});
  await click('[data-play="sleepy"]');
  await playing();
  assert.deepEqual(played.at(-1).voice,presets.sleepy.ja);
  await click('[data-play="private"]');
  await playing();
  assert.equal(await page.evaluate(()=>sounds.filter(a=>!a.paused).length),1);
  await click('[data-play="private"]');
  await silent();
  assert.equal(patches.length,0,'auditions do not save');
  await click('[data-use="sleepy"]');
  await page.waitForSelector('[data-use="sleepy"][aria-pressed="true"]');
  assert.deepEqual(saved.ja,presets.sleepy.ja);
  assert.deepEqual(saved.en,presets.private.en);
  await click('[data-character-voice-undo]');
  await page.waitForSelector('[data-use="private"][aria-pressed="true"]');
  assert.deepEqual(saved,presets.private);
  await click('[data-character-voice-tab="en"]');
  await shot('voice-en');
  await click('[data-use="sweet"]');
  await page.waitForSelector('[data-use="sweet"][aria-pressed="true"]');
  assert.deepEqual(saved.en,presets.sweet.en);
  assert.deepEqual(saved.ja,presets.private.ja);
  await page.fill('[data-character-voice-text]','Stay here, please.');
  await click('[data-play="sweet"]');
  await playing();
  assert.equal(played.at(-1).text,'Stay here, please.');
  await click('[data-character-voice-tab="ja"]');
  await silent();
  fail=true;
  await click('[data-use="sleepy"]');
  await page.waitForFunction(()=>document.querySelector('[data-character-voice-status]').textContent.includes('临时'));
  assert.equal(await pressed('[data-use="private"]'),'true');
  fail=false;
  await click('[data-character-voice-advanced] > summary');
  await page.waitForFunction(()=>document.querySelector('#ame-voice-source')?.options.length===3);
  await page.selectOption('#ame-voice-source','46');
  assert.equal(await shown('[data-param="whisper"]'),false);
  assert.equal(await page.evaluate(()=>LP.settings.isDirty()),true);
  await click('[data-character-voice-discard]');
  assert.equal(await page.evaluate(()=>LP.settings.isDirty()),false);
  await page.locator('[data-param="whisper"]').press('ArrowRight');
  await click('[data-character-voice-save]');
  await page.waitForSelector('[data-use="custom"][aria-pressed="true"]');
  assert.equal(saved.ja.params.whisper,.35);
  await shot('voice-advanced');
  await click('[data-character-voice-advanced] > summary');
  await page.fill('[data-character-voice-text]','あした、会える？');
  failRead=true;
  await click('[data-play="sweet"]');
  await page.waitForFunction(()=>document.querySelector('[data-character-voice-status]').textContent==='试听失败');
  failRead=false;
  delay=350;
  const count = await page.evaluate(()=>sounds.length);
  await click('[data-play="sweet"]');
  await click('[data-character-voice-back]');
  await page.waitForTimeout(450);
  assert.equal(await page.evaluate(()=>sounds.length),count,'leaving cancels a late preview');
  delay=0;
  await click('#jm-auto-read');
  const start=reads.length;
  await page.fill('#jine-input','まだ起きてる？');
  await page.press('#jine-input','Enter');
  await playing();
  assert.equal(reads.length,start+1);
  assert.equal(await pressed('#jm-auto-read'),'true');
  await click('#jm-auto-read');
  await silent();
  const readCount=reads.length;
  await page.evaluate(()=>{ LP.stage.speak(881); LP.stage.speak(882); LP.stage.speak(883); });
  await playing();
  await page.waitForTimeout(160);
  assert.deepEqual(reads.slice(readCount),['/api/chat/messages/881/speech','/api/chat/messages/882/speech']);
  await page.evaluate(()=>{sounds.at(-1).currentTime=sounds.at(-1).duration-.05;});
  await page.waitForFunction(()=>LP.stage.speakingId===882 && sounds.at(-1).currentTime>.05);
  await page.evaluate(()=>LP.stage.stopSpeech());
  await silent();
  assert.equal(await page.evaluate(()=>LP.stage.speakingId===undefined),true);
  await page.setViewportSize({width:390,height:844});
  await shot('chat-narrow');
  assert.equal(await page.evaluate(()=>{
    const a=document.querySelector('#jm-voice').getBoundingClientRect();
    const b=document.querySelector('#jm-more').getBoundingClientRect();
    return a.bottom<=b.top && b.bottom<=document.querySelector('.jm-top').getBoundingClientRect().bottom;
  }),true);
  const stage = await browser.newPage();
  stage.on('pageerror', e=>errors.push(String(e)));
  await stage.route('**/*',route=>route.fulfill({contentType:'text/html',body:'<div id="sw-view"></div><form id="sw-chat"><input><button class="sw-voice"></button><button class="sw-send"></button></form>'}));
  await stage.goto('http://stage.test/');
  await stage.addScriptTag({path:path.join(base,'frontend/js/stage-chat.js')});
  await stage.evaluate(()=>{
    for (const id of [1,2]) stageChat.feed('bubble',{message_id:id,text:'line'+id,speak:true,show:true});
    stageChat.feed('speech',{message_id:1,state:'start'});
    stageChat.feed('speech',{message_id:1,state:'end'});
    stageChat.feed('speech',{message_id:2,state:'start'});
    stageChat.feed('speech',{message_id:2,state:'cancel'});
  });
  assert.equal(await stage.evaluate(()=>stageChat.state().text),'line2');
  await stage.waitForFunction(()=>!stageChat.state().bubble,null,{timeout:4000});
  assert.deepEqual(errors,[]);
  console.log('PASS Ame voice: quick access, real decoding, cancel/switch, isolated settings, undo, errors, custom, autoplay and layout.');
} finally { await browser.close(); }
