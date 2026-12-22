/* Ame 配音。常用操作只需试听、使用；自定义的参数保留在折叠区。 */
(function (global) {
  'use strict';
  const LP = global.LP ||= {};
  const options = [
    ['private', '私聊', '轻声微哑，带一点气音'],
    ['sleepy', '困困', '声音低一点，慢慢说'],
    ['sweet', '撒娇', '语调上扬，咬字更轻快'],
    ['original', '旧版', '之前的配音'],
    ['custom', '自定义', '你保存的音色'],
  ];
  const sliders = {
    ja: [
      ['speedScale', '语速', .5, 2], ['pitchScale', '音高', -.15, .15],
      ['whisper', '耳语混合', 0, .5], ['intonationScale', '抑扬', 0, 2],
      ['volumeScale', '音量', 0, 2], ['pauseLengthScale', '停顿', 0, 2],
      ['prePhonemeLength', '开头留白', 0, 1], ['postPhonemeLength', '结尾留白', 0, 1],
    ],
    en: [
      ['rate', '语速', .6, 1.8], ['pitch', '音高', -12, 12], ['heart_mix', 'Heart 混合', 0, 1],
      ['breath', '气声', -40, 0], ['nasal', '鼻音', 0, 6], ['close', '贴麦感', 0, 4],
    ],
  };

  const markup = `<div class="voice-settings ame-voice">
    <div class="ame-voice-bar">
      <div class="seg character-voice-tabs" role="group" aria-label="配音语言">
        <button type="button" class="seg-opt" data-character-voice-tab="ja" aria-pressed="true">日本語</button>
        <button type="button" class="seg-opt" data-character-voice-tab="en" aria-pressed="false">English</button>
      </div>
      <button type="button" class="btn-sm" data-character-voice-back>← 回聊天</button>
    </div>
    <div class="ame-line">
      <img src="assets/avatars/ame-head.png" alt="Ame" width="51" height="51">
      <textarea rows="2" aria-label="试听台词" maxlength="480" placeholder="写一句想听的话" data-character-voice-text disabled></textarea>
      <button type="button" class="btn-sm" data-character-voice-example>用示例</button>
    </div>
    <div class="ame-choices" data-character-voice-choices>
      ${options.map(([id, label, note]) => `<div class="ame-choice" data-choice="${id}" hidden>
        <div class="ame-description"><strong>${label}</strong><span>${note}</span></div>
        <button type="button" data-play="${id}" aria-label="试听${label}">▶ 试听</button>
        <button type="button" data-use="${id}" aria-label="使用${label}">使用</button>
      </div>`).join('')}
    </div>
    <div class="ame-feedback">
      <span role="status" data-character-voice-status>正在读取配音…</span>
      <button type="button" class="btn-sm" data-character-voice-undo hidden>撤销</button>
      <button type="button" class="btn-sm" data-character-voice-retry hidden>重试</button>
    </div>
    <p class="settings-note" data-character-voice-credit></p>
    <details class="settings-fold" data-character-voice-advanced hidden>
      <summary>微调声音和更换声库</summary>
      <div class="ame-advanced">
        <div class="field">
          <label for="ame-voice-source">基础音色</label>
          <select id="ame-voice-source" data-character-voice-list></select>
          <span class="settings-note" data-character-voice-catalog></span>
          <button type="button" class="btn-sm" data-character-voice-reload hidden>重新加载声库</button>
        </div>
        <div data-character-voice-sliders></div>
        <div class="voice-form-actions">
          <button type="button" data-play="draft" data-character-voice-preview>▶ 试听</button>
          <button type="button" class="primary" data-character-voice-save>保存微调</button>
          <button type="button" data-character-voice-reset>恢复默认</button>
          <button type="button" data-character-voice-discard>取消微调</button>
        </div>
        <span role="status" data-character-voice-result></span>
      </div>
    </details>
  </div>`;

  async function request(path, method = 'GET', body, signal) {
    const response = await fetch('/api/voice/' + path, {
      method, cache: 'no-store', signal,
      ...(body && {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
    });
    if (!response.ok) {
      const {detail} = await response.json().catch(() => ({}));
      throw new Error(typeof detail === 'string' ? detail : '配音暂时不可用，请重试。');
    }
    return method === 'POST' ? response.blob() : response.json();
  }

  function wire(root) {
    const find = name => root.querySelector(`[data-character-voice-${name}]`);
    const tabs = [...root.querySelectorAll('[data-character-voice-tab]')];
    const rows = [...root.querySelectorAll('[data-choice]')];
    const sample = find('text'), status = find('status'), advanced = find('advanced');
    const list = find('list'), controls = find('sliders'), save = find('save'), undo = find('undo');
    const notices = {}, texts = {}, previous = {}, cache = new Map();
    let lang = 'ja', data, draft, loading, saving, active, catalog, fetching, catalogFailed;
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    const dirty = (l) => Boolean(data && !same(draft[l], data.saved[l]));
    const voiceFor = id => {
      if (id === 'draft') return draft[lang];
      if (id === 'custom') return data.saved[lang];
      if (id === 'original') return data.original[lang];
      return data.presets[id][lang];
    };
    function supported(voice) {
      if (lang === 'ja') return data.voicevox.available;
      const names = data.english_voices;
      return names.includes(voice.base) && (!voice.heart_mix || names.includes('af_heart'));
    }

    function paint() {
      const ready = Boolean(data);
      for (const tab of tabs) {
        const on = tab.dataset.characterVoiceTab === lang;
        tab.classList.toggle('active', on);
        tab.setAttribute('aria-pressed', String(on));
      }
      sample.disabled = !ready;
      find('example').disabled = !ready || sample.value === data.samples[lang];
      find('retry').hidden = ready || Boolean(loading);
      status.textContent = notices[lang] || (!ready ? (loading ? '正在读取配音…' : '没能读取配音。') : '');
      if (!ready) return;
      const current = options.find(([id]) => same(data.saved[lang], voiceFor(id)))[0];
      for (const row of rows) {
        const id = row.dataset.choice;
        const selected = current === id;
        row.hidden = id === 'custom' && !selected;
        row.classList.toggle('is-current', selected);
        row.classList.toggle('is-playing', active?.id === id);
        const use = row.querySelector('[data-use]');
        use.textContent = selected ? '使用中' : saving?.id === id && saving.lang === lang ? '保存中' : '使用';
        use.disabled = selected || !!saving || !supported(voiceFor(id));
        use.setAttribute('aria-pressed', String(selected));
        use.setAttribute('aria-label', (selected ? '使用中，' : '使用') + row.querySelector('strong').textContent);
      }
      for (const btn of root.querySelectorAll('[data-play]')) {
        const id = btn.dataset.play, busy = active?.id === id;
        const action = busy ? (active.audio ? '■ 停止' : '取消') : '▶ 试听';
        btn.textContent = action;
        btn.setAttribute('aria-label', action.replace(/^[▶■] /, '') + (options.find(o => o[0] === id)?.[1] || '微调'));
        btn.setAttribute('aria-pressed', String(busy));
        btn.disabled = !supported(voiceFor(id));
      }
      const voice = data.saved[lang];
      const source = lang === 'ja' ? 'VOICEVOX:' + voice.speaker :
        (voice.heart_mix ? 'Kokoro · Nicole + Heart' : 'Kokoro · ' + voice.base);
      find('credit').textContent = source;
      if (!notices[lang] && !supported(voice)) status.textContent = lang === 'ja'
        ? '日语配音引擎不可用。' : '当前英语音色不可用，请在下方更换声库。';
      undo.hidden = !previous[lang];
      undo.disabled = !!saving;
      advanced.hidden = false;
      const locked = saving?.lang === lang;
      list.disabled = locked || list.options.length < 2;
      for (const input of controls.querySelectorAll('input')) input.disabled = locked;
      save.disabled = !!saving || !dirty(lang) || !supported(draft[lang]);
      find('reset').disabled = locked || same(draft[lang], data.defaults[lang]);
      find('discard').disabled = locked || !dirty(lang);
      find('result').textContent = dirty(lang) ? (notices[lang] || '微调尚未保存') : '';
    }

    function stop() {
      if (!active) return;
      const job = active;
      active = null;
      job.controller.abort();
      job.audio?.pause();
      if (job.url) URL.revokeObjectURL(job.url);
      if (notices[lang] === '正在合成…') notices[lang] = '';
      paint();
    }

    async function play(id) {
      const repeat = active?.id === id;
      stop();
      if (repeat) return;
      const text = sample.value.trim();
      if (!/[\p{N}\p{L}]/u.test(text)) {
        notices[lang] = '请写一句想听的话。';
        sample.focus(); paint(); return;
      }
      LP.stage?.stopSpeech?.();
      LP.jine?.stopSpeech?.();
      const job = active = {id, controller: new AbortController()};
      const body = {language: lang, text, voice: voiceFor(id)};
      const key = JSON.stringify(body);
      notices[lang] = cache.has(key) ? '' : '正在合成…';
      paint();
      try {
        const wav = cache.get(key) || await request('preview', 'POST', body, job.controller.signal);
        if (active !== job) return;
        if (wav.size < 1000000) {
          cache.set(key, wav);
          if (cache.size > 8) cache.delete(cache.keys().next().value);
        }
        notices[lang] = '';
        job.url = URL.createObjectURL(wav);
        const audio = job.audio = new Audio(job.url);
        audio.onended = () => { if (active === job) stop(); };
        audio.onerror = () => { if (active === job) { notices[lang] = '播放失败，请重试。'; stop(); } };
        LP.stage?.voice?.(audio);
        paint();
        await audio.play();
      } catch (e) {
        if (active !== job) return;
        notices[lang] = e instanceof TypeError ? '连接中断，请再点一次试听。' : e.message;
        stop();
      }
    }

    function drawControls() {
      if (!data) return;
      const voice = draft[lang], ja = lang === 'ja';
      const params = ja ? voice.params : voice;
      const items = ja ? (catalog || []) : data.english_voices.map(base => ({base, label: base}));
      const id = v => String(ja ? v.style : v.base);
      const label = v => ja ? v.speaker + ' · ' + v.style_name : v.base;
      list.replaceChildren(...items.map(v => new Option(label(v), id(v))));
      if (!items.some(v => id(v) === id(voice))) list.prepend(new Option(label(voice), id(voice)));
      list.value = id(voice);
      find('catalog').textContent = ja && fetching ? '正在加载声库…' : ja && catalogFailed ? '声库没能加载。' : '';
      find('reload').hidden = !ja || !catalogFailed;
      controls.innerHTML = sliders[lang].filter(([key]) => {
        if (key === 'whisper') return [47, 48, 49].includes(voice.style);
        if (key === 'heart_mix') return voice.base === 'af_nicole' && data.english_voices.includes('af_heart');
        return true;
      }).map(([key, label, min, max]) => `<label class="voice-slider">
        <span>${label}</span><input type="range" id="character-voice-${key}" min="${min}" max="${max}"
          step="0.01" data-param="${key}" value="${params[key]}"><output for="character-voice-${key}">${params[key].toFixed(2)}</output>
        </label>`).join('');
      paint();
    }

    async function loadCatalog() {
      if (!advanced.open || lang !== 'ja' || !data?.voicevox.available || fetching || catalog) return;
      fetching = true;
      catalogFailed = false;
      drawControls();
      try {
        const speakers = await request('voicevox/speakers');
        catalog = speakers.flatMap(s => s.styles.map(t => ({speaker:s.name, style_name:t.name, style:t.id})));
      } catch { catalogFailed = true; }
      finally { fetching = false; if (lang === 'ja') drawControls(); }
    }

    function show(language) {
      stop();
      lang = language;
      sample.lang = lang;
      sample.value = texts[lang] ?? data?.samples[lang] ?? '';
      drawControls();
      paint();
      void loadCatalog();
    }

    async function applyVoice(id, voice) {
      if (saving || !voice) return;
      if (active && !same(voiceFor(active.id), voice)) stop();
      const l = lang;
      saving = {lang:l, id};
      notices[l] = '';
      paint();
      try {
        const result = await request('character', 'PATCH', voice);
        const other = l === 'ja' ? 'en' : 'ja';
        if (!dirty(other)) draft[other] = structuredClone(result.saved[other]);
        previous[l] = id === 'undo' ? null : data.saved[l];
        data = result;
        draft[l] = structuredClone(data.saved[l]);
        const label = options.find(([key]) => same(voice, key === 'custom' ? data.saved[l] :
          (key === 'original' ? data.original : data.presets[key])[l]))[1];
        notices[l] = (l === 'ja' ? '日语' : '英语') + '已换成「' + label + '」';
        if (lang === l) drawControls();
        if (LP.state?.chatMain?.language === l) void LP.api?.warmSpeech?.(l).catch(() => {});
      } catch (e) {
        notices[l] = e instanceof TypeError ? '保存失败，请检查连接后重试。' : e.message;
      } finally { saving = null; paint(); }
    }

    async function refresh() {
      if (loading || saving) return;
      const current = LP.state?.chatMain?.language;
      const desired = current === 'en' || current === 'ja' ? current : lang;
      if (data) { if (!dirty('ja') && !dirty('en')) show(desired); return; }
      loading = true;
      notices.ja = notices.en = '';
      show(desired);
      try {
        data = await request('character');
        draft = structuredClone(data.saved);
        show(lang);
      } catch { notices[lang] = '没能读取配音。'; }
      finally { loading = false; paint(); }
    }

    tabs.forEach(tab => tab.onclick = () => show(tab.dataset.characterVoiceTab));
    root.querySelectorAll('[data-play]').forEach(btn => btn.onclick = () => play(btn.dataset.play));
    root.querySelectorAll('[data-use]').forEach(btn => btn.onclick = () => applyVoice(btn.dataset.use, voiceFor(btn.dataset.use)));
    find('back').onclick = () => LP.appShell.switchTab('talk');
    find('retry').onclick = refresh;
    find('example').onclick = () => { stop(); sample.value = texts[lang] = data.samples[lang]; notices[lang] = ''; paint(); };
    sample.oninput = () => { stop(); texts[lang] = sample.value; notices[lang] = ''; paint(); };
    undo.onclick = () => applyVoice('undo', previous[lang]);
    advanced.ontoggle = () => { if (advanced.open) void loadCatalog(); };
    find('reload').onclick = loadCatalog;
    list.onchange = () => {
      stop();
      const v = draft[lang];
      if (lang === 'ja') {
        Object.assign(v, catalog.find(o => String(o.style) === list.value));
        if (![47,48,49].includes(v.style)) v.params.whisper = 0;
      } else {
        v.base = list.value;
        v.heart_mix = 0;
      }
      notices[lang] = '';
      drawControls();
    };
    controls.oninput = ({target}) => {
      if (!target.dataset.param) return;
      stop();
      const params = lang === 'ja' ? draft.ja.params : draft.en;
      params[target.dataset.param] = target.valueAsNumber;
      target.nextElementSibling.value = target.valueAsNumber.toFixed(2);
      notices[lang] = '';
      paint();
    };
    function restore(voice) {
      stop();
      draft[lang] = structuredClone(voice);
      notices[lang] = '';
      drawControls();
    }
    find('reset').onclick = () => restore(data.defaults[lang]);
    find('discard').onclick = () => restore(data.saved[lang]);
    save.onclick = () => applyVoice('draft', draft[lang]);
    return {
      refresh, stop,
      isDirty: () => dirty('ja') || dirty('en'),
      discard() {
        if (!data) return;
        draft = structuredClone(data.saved);
        restore(data.saved[lang]);
      },
    };
  }

  LP.settingsVoice = {markup, wire};
})(window);
