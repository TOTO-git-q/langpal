/* teacher-ui.js — 领学中枢、9 分钟多维摸底、4 套流利度工坊、ULM 能力图谱、档案督学设置、TBLT 聊天横幅 */
(function (global) {
  'use strict';
  const LP = global.LP = global.LP || {};
  const { el, button } = LP.util;

  const STRAND_LABEL = { form: '聚焦', input: '输入', fluency: '流利', output: '输出' };
  const MODALITY_LABEL = { reading: '阅读', listening: '听力', writing: '写作', speaking: '口语', vocab_grammar: '词汇语法' };
  const FLUENCY_LABEL = { speed_read: '速读计时', narrow_listen: '窄听力复听', freewrite: '10 分钟自由写', speak_432: '4/3/2 口语复述' };
  const STATUS_LABEL = { unknown: '未测', emerging: '学习中', proficient: '已达标', mastered: '已掌握', remediation: '需补地基' };
  const STAGE_LABEL = { awaiting_first: '第 1 次独立表达', elicit: '补充缺漏信息', recast: '跟着用自然表达', completed: '已完成' };

  async function api(path, method = 'GET', body) {
    const opts = { method, cache: 'no-store' };
    if (body !== undefined) {
      opts.headers = { 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(body);
    }
    const res = await fetch('/api' + path, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(typeof data.detail === 'string' ? data.detail : '没连上');
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function langNow(override) {
    return override || LP.learning?.currentLanguage?.() || LP.state?.chatMain?.language || 'en';
  }

  function ensureDialog(id) {
    let dlg = document.getElementById(id);
    if (!dlg) {
      dlg = el('dialog', '', 'td-dialog');
      dlg.id = id;
      document.body.append(dlg);
      dlg.addEventListener('click', (ev) => { if (ev.target === dlg) dlg.close(); });
    }
    return dlg;
  }

  function fmtClock(sec) {
    const s = Math.max(0, Math.floor(sec));
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }

  function notifyChanged() {
    document.dispatchEvent(new CustomEvent('lp:teacher-updated'));
  }

  // =========================================================================
  // 1. 执行任意领学步骤（零决策一键直达）
  // =========================================================================
  async function runStep(step, language) {
    if (!step) return;
    const lang = langNow(language || step.action?.language);
    const act = step.action || {};
    switch (act.type || step.kind) {
      case 'diagnostic':
        return openDiagnostic(lang, act.course_id);
      case 'review':
        return LP.learning.openReview({ language: lang });
      case 'lesson':
        return LP.lesson.start(lang, act.lesson_id, { mode: act.mode || 'pretest', courseId: act.course_id });
      case 'fluency':
        return openFluency(lang, act.mode || 'speed_read');
      case 'listening': {
        LP.appShell.switchTab('listening');
        await LP.appShell.ready('listening');
        if (LP.listening?.start) {
          await LP.listening.start({ format: act.format && act.format !== 'auto' ? act.format : undefined });
        }
        return;
      }
      case 'reading_quick': {
        try {
          const picked = await api('/daily/pick-reading', 'POST', { language: lang });
          if (picked.source === 'course_passage' && picked.lesson_id) {
            return LP.lesson.start(lang, picked.lesson_id, { mode: 'pretest', courseId: picked.course_id });
          }
        } catch { /* fallback to reading tab */ }
        LP.appShell.switchTab('reading');
        return;
      }
      case 'tblt':
        return startTblt(lang, { templateId: act.template_id, skillId: act.skill_id });
      case 'output':
        if (act.template_id) return startTblt(lang, { templateId: act.template_id, skillId: act.skill_id });
        LP.appShell.switchTab('talk');
        return;
      default:
        LP.appShell.switchTab('today');
    }
  }

  async function runCurrentStep(language) {
    const lang = langNow(language);
    const session = await api('/daily/session?language=' + encodeURIComponent(lang));
    if (session.current_step) {
      return runStep(session.current_step, lang);
    }
    LP.toast?.('今天这门语言的领学步骤都完成啦！');
    LP.appShell.switchTab('today');
  }

  // =========================================================================
  // 2. 今日领学主卡（挂在「今天」页顶部）
  // =========================================================================
  async function mountConductor(slot, language, onRefresh) {
    const lang = langNow(language);
    slot.replaceChildren(el('p', '正在排今天的课…', 'lt-wait'));
    let session;
    try {
      session = await api('/daily/session?language=' + encodeURIComponent(lang));
    } catch {
      slot.replaceChildren();
      return;
    }

    const card = el('section', '', 'td-hero');
    const top = el('div', '', 'td-hero-top');
    const prof = session.profile || {};
    const trackText = (prof.goal_exam || lang) + ' · ' + (prof.daily_minutes || 20) + ' 分钟/天' + (prof.blend_everyday ? ' · 含日常实用' : '');
    top.append(el('span', trackText, 'td-track-pill'));

    const tools = el('div', '', 'td-hero-tools');
    tools.append(
      button('9 分钟摸底', () => void openDiagnostic(lang, prof.goal_exam), 'td-tool-btn'),
      button('流利度工坊', () => void openFluency(lang), 'td-tool-btn'),
      button('能力图谱', () => void openGraph(lang), 'td-tool-btn'),
      button('目标与督学', () => void openProfile(lang), 'td-tool-btn'),
    );
    top.append(tools);
    card.append(top);

    // 主按钮区
    const cur = session.current_step;
    const cta = el('div', '', 'td-cta-row');
    const info = el('div', '', 'td-cta-info');
    if (session.all_done || !cur) {
      info.append(
        el('div', '✓ 今日领学已通关（' + (session.progress?.done || 0) + '/' + (session.progress?.total || 0) + '）', 'td-cta-kicker'),
        el('div', '今天的任务都做完了，可以放心找糖糖聊天或加练流利度', 'td-cta-title'),
      );
      const bonus = button('加练 5 分钟流利度', () => void openFluency(lang), 'td-cta-btn');
      cta.append(info, bonus);
    } else {
      const kicker = el('div', '', 'td-cta-kicker');
      if (cur.strand) kicker.append(el('span', STRAND_LABEL[cur.strand] || cur.strand, 'td-strand ' + cur.strand));
      kicker.append(el('span', '进度 ' + (session.progress?.done || 0) + '/' + (session.progress?.total || 0) + ' · 剩余约 ' + (session.estimated_minutes || cur.minutes || 5) + ' 分钟'));
      info.append(
        kicker,
        el('div', cur.title || '开始今天的学习', 'td-cta-title'),
        el('p', cur.rationale || cur.subtitle || '', 'td-cta-why'),
      );
      const goLabel = (session.progress?.done || 0) > 0 ? '▶ 继续下一步' : '▶ 开始今天的学习';
      const goBtn = button(goLabel, async () => {
        goBtn.disabled = true;
        try { await runStep(cur, lang); }
        catch (err) { LP.toast?.(err.message || '没打开'); }
        finally { goBtn.disabled = false; }
      }, 'td-cta-btn');
      cta.append(info, goBtn);
    }
    card.append(cta);

    // 步骤队列
    const list = el('ol', '', 'td-queue');
    (session.steps || []).forEach((step, idx) => {
      const isCur = cur && cur.id === step.id;
      const li = el('li', '', 'td-step-row' + (step.done ? ' done' : '') + (isCur ? ' current' : ''));
      li.append(el('span', step.done ? '✓' : String(idx + 1), 'td-step-mark'));
      li.append(el('span', STRAND_LABEL[step.strand] || '学习', 'td-strand ' + (step.strand || 'form')));
      const body = el('div', '', 'td-step-body');
      body.append(
        el('span', step.title + (step.minutes ? '（' + step.minutes + 'm）' : ''), 'td-step-title'),
        el('span', step.rationale || step.subtitle || '', 'td-step-sub'),
      );
      li.append(body);
      const acts = el('div', '', 'td-step-acts');
      if (!step.done) {
        acts.append(button('去做', () => void runStep(step, lang).catch((e) => LP.toast?.(e.message))));
        acts.append(button('跳过', async () => {
          try {
            await api('/daily/session/skip', 'POST', { language: lang, step_id: step.id });
            notifyChanged();
            onRefresh?.();
          } catch (e) { LP.toast?.(e.message); }
        }, 'td-skip-btn'));
      }
      li.append(acts);
      list.append(li);
    });
    card.append(list);

    // ULM 四股线均衡条 + 短板提醒
    const ulm = session.ulm_summary;
    if (ulm?.strands?.strands) {
      const strip = el('div', '', 'td-strands-strip');
      for (const key of ['input', 'output', 'form', 'fluency']) {
        const s = ulm.strands.strands[key] || { minutes: 0, pct: 0 };
        const cell = el('div', '', 'td-strand-cell' + (ulm.strands.most_deficient === key ? ' low' : ''));
        const head = el('div', '', 'td-strand-head');
        head.append(el('span', STRAND_LABEL[key] + ' (目标25%)'), el('b', Math.round(s.pct || 0) + '% · ' + Math.round(s.minutes || 0) + 'm'));
        const track = el('div', '', 'td-strand-track');
        const fill = el('div', '', 'td-strand-fill');
        fill.style.width = Math.min(100, Math.round(s.pct || 0)) + '%';
        track.append(fill);
        cell.append(head, track);
        strip.append(cell);
      }
      card.append(strip);
    }
    if (ulm) {
      const alerts = el('div', '', 'td-alerts');
      if (ulm.remediation_count > 0) alerts.append(el('span', '⚠ ' + ulm.remediation_count + ' 个前置地基待补强', 'td-alert-chip'));
      if (ulm.top_error && ulm.top_error.count > 0) alerts.append(el('span', '近期主要短板：' + ulm.top_error.label + '（' + ulm.top_error.remedy_hint + '）', 'td-alert-chip'));
      if (ulm.total_nodes) alerts.append(el('span', '能力节点：达标 ' + (ulm.proficient_count || 0) + ' / ' + ulm.total_nodes + '（掌握 ' + (ulm.mastered_count || 0) + '）', 'td-alert-chip ok'));
      if (alerts.childElementCount) card.append(alerts);
    }

    slot.replaceChildren(card);
  }

  // =========================================================================
  // 3. 9 分钟 4 段多维摸底弹窗
  // =========================================================================
  async function openDiagnostic(language, courseId) {
    const lang = langNow(language);
    const dlg = ensureDialog('td-diag-dialog');
    dlg.replaceChildren(el('div', '正在准备 9 分钟多维摸底…', 'td-dlg-body'));
    if (!dlg.open) dlg.showModal();

    let run;
    try {
      run = await api('/diagnostic/start', 'POST', { language: lang, ...(courseId ? { course_id: courseId } : {}), include_audio: true });
    } catch (err) {
      dlg.replaceChildren(el('div', err.message, 'td-dlg-body'));
      return;
    }

    const blocks = run.blocks || {};
    const order = ['lextale', 'ctest_cloze', 'listen_split', 'short_produce'];
    const labels = { lextale: '1. 词汇快筛', ctest_cloze: '2. 结构挖空', listen_split: '3. 听音/理解分离', short_produce: '4. 短产出' };
    let activeIdx = 0;
    const startedAt = Date.now();
    const state = {
      lextale: new Array((blocks.lextale?.items || []).length).fill(null),
      ctest_cloze: new Array((blocks.ctest_cloze?.items || []).length).fill(''),
      listen_split: (blocks.listen_split?.items || []).map(() => ({ audio_answer: null, meaning_answer: null, opened: false })),
      short_produce: { text: '' },
    };

    const wrap = el('div', '', 'td-dlg-wrap');
    const head = el('header', '', 'td-dlg-head');
    const timer = el('span', fmtClock(run.budget_seconds || 540), 'td-dlg-timer');
    const closeBtn = button('×', () => dlg.close(), 'lt-close');
    head.append(el('h2', '9 分钟多维水平摸底（' + LP.languages.label(lang) + '）'), timer, closeBtn);
    const body = el('div', '', 'td-dlg-body');
    const foot = el('footer', '', 'td-dlg-foot');
    wrap.append(head, body, foot);
    dlg.replaceChildren(wrap);

    const tick = setInterval(() => {
      if (!dlg.open) { clearInterval(tick); return; }
      const left = Math.max(0, (run.budget_seconds || 540) - Math.floor((Date.now() - startedAt) / 1000));
      timer.textContent = fmtClock(left);
    }, 1000);
    dlg.addEventListener('close', () => clearInterval(tick), { once: true });

    function paint() {
      body.replaceChildren();
      const tabs = el('div', '', 'td-tabs');
      order.forEach((key, i) => {
        const b = button(labels[key], () => { activeIdx = i; paint(); }, 'td-tab');
        b.setAttribute('aria-selected', String(i === activeIdx));
        tabs.append(b);
      });
      body.append(tabs);

      const cur = order[activeIdx];
      if (cur === 'lextale') {
        body.append(el('p', '快速判断哪些是真实存在的词、哪些是造出来的假词（别猜，不认识就点「假词/不认识」）。', 'td-cta-why'));
        const grid = el('div', '', 'td-lex-grid');
        (blocks.lextale?.items || []).forEach((item, i) => {
          const card = el('div', '', 'td-lex-card');
          const w = el('div', item.word + (item.reading ? '（' + item.reading + '）' : ''), 'td-lex-word');
          w.lang = lang;
          const btns = el('div', '', 'td-lex-btns');
          const yes = button('真词', () => { state.lextale[i] = true; paint(); });
          const no = button('假词/不识', () => { state.lextale[i] = false; paint(); });
          yes.setAttribute('aria-pressed', String(state.lextale[i] === true));
          no.setAttribute('aria-pressed', String(state.lextale[i] === false));
          btns.append(yes, no);
          card.append(w, btns);
          grid.append(card);
        });
        body.append(grid);
      } else if (cur === 'ctest_cloze') {
        if (blocks.ctest_cloze?.text) {
          const p = el('div', blocks.ctest_cloze.text, 'td-passage-box');
          p.lang = lang;
          body.append(p);
        }
        const grid = el('div', '', 'td-cloze-grid');
        (blocks.ctest_cloze?.items || []).forEach((item, i) => {
          const box = el('div', '', 'td-cloze-item');
          const lbl = el('label', '[' + item.slot + '] ' + (item.stem || ''));
          lbl.lang = lang;
          const inp = el('input');
          inp.lang = lang;
          inp.value = state.ctest_cloze[i] || '';
          inp.placeholder = lang === 'en' ? '补全缺的字母' : '填入助词/读音/活用';
          inp.oninput = () => { state.ctest_cloze[i] = inp.value; };
          box.append(lbl, inp);
          grid.append(box);
        });
        body.append(grid);
      } else if (cur === 'listen_split') {
        body.append(el('p', '先盲听选第一题；如果听不清，再展开原文答对照题（用于区分「没听清」和「词汇/语法不懂」）。', 'td-cta-why'));
        (blocks.listen_split?.items || []).forEach((item, i) => {
          const st = state.listen_split[i];
          const box = el('div', '', 'td-split-card');
          const audio = el('audio');
          audio.controls = true;
          audio.preload = 'none';
          audio.src = item.audio_url;
          const q1 = el('strong', '听音题 ' + (i + 1) + '：' + item.question);
          q1.lang = lang;
          const opts1 = el('div', '', 'td-opt-list');
          (item.options || []).forEach((text, oi) => {
            const b = button(text, () => { st.audio_answer = oi; paint(); }, 'td-opt-btn');
            b.lang = lang;
            b.setAttribute('aria-pressed', String(st.audio_answer === oi));
            opts1.append(b);
          });
          box.append(audio, q1, opts1);
          const toggle = button(st.opened ? '收起原文对照' : '听完 / 听不清 → 展开原文对照题', () => { st.opened = !st.opened; paint(); }, 'td-tool-btn');
          box.append(toggle);
          if (st.opened) {
            const tr = el('div', item.transcript || '', 'td-passage-box');
            tr.lang = lang;
            const q2 = el('strong', '原文理解对照：' + item.meaning_question);
            q2.lang = lang;
            const opts2 = el('div', '', 'td-opt-list');
            (item.meaning_options || []).forEach((text, oi) => {
              const b = button(text, () => { st.meaning_answer = oi; paint(); }, 'td-opt-btn');
              b.lang = lang;
              b.setAttribute('aria-pressed', String(st.meaning_answer === oi));
              opts2.append(b);
            });
            box.append(tr, q2, opts2);
          }
          body.append(box);
        });
      } else if (cur === 'short_produce') {
        const pr = el('div', blocks.short_produce?.prompt || '', 'td-passage-box');
        pr.lang = lang;
        const ta = el('textarea', '', 'td-textarea');
        ta.lang = lang;
        ta.value = state.short_produce.text;
        ta.placeholder = lang === 'en' ? 'Write 2-3 sentences in English...' : '用日语写 2-3 句话…';
        ta.oninput = () => { state.short_produce.text = ta.value; };
        body.append(pr, ta);
      }

      foot.replaceChildren();
      if (activeIdx > 0) foot.append(button('上一步', () => { activeIdx -= 1; paint(); }));
      if (activeIdx < order.length - 1) foot.append(button('下一步', () => { activeIdx += 1; paint(); }));
      const sub = button('交卷并生成能力体检', submitDiag, 'td-cta-btn');
      foot.append(sub);
    }

    async function submitDiag() {
      const elapsed = Math.max(1, Math.floor((Date.now() - startedAt) / 1000));
      const payload = { elapsed_seconds: elapsed };
      if (state.lextale.some((v) => v !== null)) payload.lextale = state.lextale.map((v) => Boolean(v));
      if (state.ctest_cloze.some((v) => String(v).trim())) payload.ctest_cloze = state.ctest_cloze;
      if (state.listen_split.some((s) => s.audio_answer !== null || s.meaning_answer !== null)) {
        payload.listen_split = state.listen_split.map((s) => ({ audio_answer: s.audio_answer, meaning_answer: s.meaning_answer }));
      }
      if (state.short_produce.text.trim()) payload.short_produce = { text: state.short_produce.text.trim() };

      body.replaceChildren(el('p', '正在计算 Elo 水位与 BKT 能力图谱…', 'lt-wait'));
      foot.replaceChildren();
      try {
        const res = await api('/diagnostic/submit', 'POST', { run_id: run.run_id, answers: payload });
        clearInterval(tick);
        renderDiagReport(res);
        notifyChanged();
      } catch (err) {
        LP.toast?.(err.message);
        paint();
      }
    }

    function renderDiagReport(res) {
      body.replaceChildren();
      body.append(el('h3', '摸底体检完成 · 推荐初始难度：' + (res.recommended_difficulty || 'intermediate')));
      const nums = el('div', '', 'lt-numbers');
      const blk = res.blocks || {};
      if (blk.lextale && blk.lextale.status !== 'unknown') nums.append(metric(Math.round((blk.lextale.balanced_accuracy || 0) * 100) + '%', '词汇平衡识别'));
      if (blk.ctest_cloze && blk.ctest_cloze.status !== 'unknown') nums.append(metric((blk.ctest_cloze.correct || 0) + '/' + (blk.ctest_cloze.total || 0), '结构与形态'));
      if (blk.listen_split && blk.listen_split.status !== 'unknown') nums.append(metric((blk.listen_split.audio_correct || 0) + '/' + (blk.listen_split.total || 0), '盲听理解'));
      if (blk.short_produce && blk.short_produce.status !== 'unknown') nums.append(metric((blk.short_produce.slots_passed || 0) + '/' + (blk.short_produce.slots_total || 0), '产出槽位'));
      nums.append(metric(String((res.skipped_units || []).length), '自动跳过课数'));
      body.append(nums);
      if ((res.error_signals || []).length) {
        body.append(el('div', '检测到重点短板信号：' + res.error_signals.join('、'), 'td-alert-chip'));
      }
      if ((res.unknown_blocks || []).length) {
        body.append(el('p', '未作答模块已诚实标记为「未知」（' + res.unknown_blocks.join('、') + '），后续在日常练习里自动隐形补齐。', 'td-cta-why'));
      }
      foot.replaceChildren(
        button('看完整能力图谱', () => { dlg.close(); void openGraph(lang); }),
        button('按这份计划开始今天', async () => { dlg.close(); await api('/daily/session/refresh', 'POST', { language: lang }); notifyChanged(); void runCurrentStep(lang); }, 'td-cta-btn'),
      );
    }

    paint();
  }

  function metric(val, lbl) {
    const b = el('div', '', 'lt-number');
    b.append(el('strong', val), el('span', lbl));
    return b;
  }

  // =========================================================================
  // 4. 流利度工坊弹窗（Paul Nation 4 套零生词提速练法）
  // =========================================================================
  async function openFluency(language, initialMode = 'speed_read') {
    const lang = langNow(language);
    const dlg = ensureDialog('td-fluency-dialog');
    const modes = ['speed_read', 'narrow_listen', 'freewrite', 'speak_432'];
    let mode = modes.includes(initialMode) ? initialMode : 'speed_read';
    let timerId = null;

    const wrap = el('div', '', 'td-dlg-wrap');
    const head = el('header', '', 'td-dlg-head');
    const clockEl = el('span', '0:00', 'td-dlg-timer');
    head.append(el('h2', '流利度工坊 · 零生词提速（' + LP.languages.label(lang) + '）'), clockEl, button('×', () => dlg.close(), 'lt-close'));
    const body = el('div', '', 'td-dlg-body');
    const foot = el('footer', '', 'td-dlg-foot');
    wrap.append(head, body, foot);
    dlg.replaceChildren(wrap);
    if (!dlg.open) dlg.showModal();
    dlg.addEventListener('close', () => clearInterval(timerId), { once: true });

    async function loadMode(nextMode) {
      clearInterval(timerId);
      mode = nextMode;
      clockEl.textContent = '0:00';
      body.replaceChildren();
      foot.replaceChildren();
      const tabs = el('div', '', 'td-tabs');
      modes.forEach((m) => {
        const b = button(FLUENCY_LABEL[m], () => void loadMode(m), 'td-tab');
        b.setAttribute('aria-selected', String(m === mode));
        tabs.append(b);
      });
      body.append(tabs);
      const stage = el('div', '加载练习中…', '');
      body.append(stage);

      try {
        if (mode === 'speed_read') await mountSpeedRead(stage);
        else if (mode === 'narrow_listen') await mountNarrowListen(stage);
        else if (mode === 'freewrite') await mountFreewrite(stage);
        else await mountSpeak432(stage);
      } catch (err) {
        stage.replaceChildren(el('p', err.message, 'lt-error'));
      }
    }

    async function mountSpeedRead(stage) {
      const data = await api('/fluency/speed-read/start', 'POST', { language: lang });
      let t0 = 0, elapsed = 0;
      const answers = new Array((data.questions || []).length).fill(null);

      function renderStart() {
        stage.replaceChildren(
          el('p', '原则：全程不查词、不回读，一口气读完按「读完了」再答 2 道大意题。目标基线：' + (data.target_rate || 200) + (lang === 'ja' ? ' 字/分' : ' WPM'), 'td-cta-why'),
          el('strong', data.title + '（' + data.unit_count + (lang === 'ja' ? ' 字' : ' 词') + '）'),
        );
        foot.replaceChildren(button('开始计时阅读', () => {
          t0 = Date.now();
          timerId = setInterval(() => { clockEl.textContent = fmtClock((Date.now() - t0) / 1000); }, 500);
          renderReading();
        }, 'td-cta-btn'));
      }

      function renderReading() {
        const p = el('div', data.text, 'td-passage-box');
        p.lang = lang;
        stage.replaceChildren(el('strong', data.title), p);
        foot.replaceChildren(button('读完了 → 测大意', () => {
          clearInterval(timerId);
          elapsed = Math.max(5, Math.round((Date.now() - t0) / 1000));
          clockEl.textContent = fmtClock(elapsed);
          renderQuiz();
        }, 'td-cta-btn'));
      }

      function renderQuiz() {
        stage.replaceChildren(el('p', '用时 ' + elapsed + ' 秒。选出每题答案：', 'td-cta-why'));
        (data.questions || []).forEach((q, qi) => {
          const box = el('div', '', 'td-split-card');
          const qt = el('strong', (qi + 1) + '. ' + q.question); qt.lang = lang;
          const opts = el('div', '', 'td-opt-list');
          (q.options || []).forEach((opt, oi) => {
            const b = button(opt, () => { answers[qi] = oi; renderQuiz(); }, 'td-opt-btn');
            b.lang = lang; b.setAttribute('aria-pressed', String(answers[qi] === oi));
            opts.append(b);
          });
          box.append(qt, opts);
          stage.append(box);
        });
        foot.replaceChildren(button('提交成绩', async () => {
          if (answers.some((a) => a === null)) { LP.toast?.('先答完两道大意题'); return; }
          const res = await api('/fluency/speed-read/submit', 'POST', { passage_id: data.passage_id, active_seconds: elapsed, answers, repeated: false });
          notifyChanged();
          stage.replaceChildren(
            el('h3', (res.beat_baseline ? '✓ 突破个人基线！' : '本次速读记录已保存')),
            el('div', '读速：' + res.rate_per_min + (lang === 'ja' ? ' 字/分' : ' WPM') + '（基线 ' + (res.target_rate || '-') + '） · 理解率 ' + Math.round((res.comprehension || 0) * 100) + '%', 'td-alert-chip ok'),
            el('p', res.feedback || '', 'td-cta-why'),
          );
          foot.replaceChildren(button('再来一篇', () => void loadMode('speed_read')), button('完成', () => dlg.close(), 'td-cta-btn'));
        }, 'td-cta-btn'));
      }
      renderStart();
    }

    async function mountNarrowListen(stage) {
      const data = await api('/fluency/narrow-listen/start', 'POST', { language: lang });
      const t0 = Date.now();
      let plays = 0;
      const answers = new Array((data.questions || []).length).fill(null);

      function render() {
        const audio = el('audio');
        audio.controls = true;
        audio.src = data.audio_url;
        audio.onplay = () => { plays += 1; };
        stage.replaceChildren(
          el('strong', data.title + '（熟悉话题原速盲听）'),
          el('p', '尽量一遍听懂不重播，系统会分开记录「一遍过」和「重听」。', 'td-cta-why'),
          audio,
        );
        (data.questions || []).forEach((q, qi) => {
          const box = el('div', '', 'td-split-card');
          const qt = el('strong', (qi + 1) + '. ' + q.question); qt.lang = lang;
          const opts = el('div', '', 'td-opt-list');
          (q.options || []).forEach((opt, oi) => {
            const b = button(opt, () => { answers[qi] = oi; render(); }, 'td-opt-btn');
            b.lang = lang; b.setAttribute('aria-pressed', String(answers[qi] === oi));
            opts.append(b);
          });
          box.append(qt, opts);
          stage.append(box);
        });
        foot.replaceChildren(button('提交听力结果', async () => {
          if (answers.some((a) => a === null)) { LP.toast?.('先选完题目'); return; }
          const elapsed = Math.max(5, Math.round((Date.now() - t0) / 1000));
          const res = await api('/fluency/narrow-listen/submit', 'POST', { clip_id: data.clip_id, active_seconds: elapsed, answers, replays: Math.max(0, plays - 1), used_captions: false });
          notifyChanged();
          stage.replaceChildren(
            el('h3', res.clean_pass ? '✓ 零重播一次通关！' : '窄听力已记录'),
            el('div', '理解率 ' + Math.round((res.comprehension || 0) * 100) + '% · 重播 ' + Math.max(0, plays - 1) + ' 次', 'td-alert-chip ok'),
          );
          foot.replaceChildren(button('换一段', () => void loadMode('narrow_listen')), button('完成', () => dlg.close(), 'td-cta-btn'));
        }, 'td-cta-btn'));
      }
      render();
    }

    async function mountFreewrite(stage) {
      const data = await api('/fluency/freewrite/start', 'POST', { language: lang });
      const t0 = Date.now();
      timerId = setInterval(() => {
        const left = Math.max(0, (data.limit_seconds || 600) - Math.floor((Date.now() - t0) / 1000));
        clockEl.textContent = fmtClock(left);
      }, 1000);
      const ta = el('textarea', '', 'td-textarea');
      ta.lang = lang;
      ta.placeholder = lang === 'en' ? 'Keep typing without stopping to edit grammar...' : '不要停下来纠结语法，顺着意思一直往下写…';
      const pr = el('div', data.prompt, 'td-passage-box'); pr.lang = lang;
      stage.replaceChildren(
        el('p', '规则：10 分钟不停笔自由写，此时绝不抠语法错，专注把脑子里的意思流利倾倒出来。', 'td-cta-why'),
        pr, ta,
      );
      foot.replaceChildren(button('交卷记录语速', async () => {
        clearInterval(timerId);
        const elapsed = Math.max(10, Math.round((Date.now() - t0) / 1000));
        const res = await api('/fluency/freewrite/submit', 'POST', { prompt_id: data.prompt_id, text: ta.value.trim() || ' ', active_seconds: elapsed });
        notifyChanged();
        stage.replaceChildren(
          el('h3', '自由写完成！'),
          el('div', '产出 ' + res.units + (lang === 'ja' ? ' 字' : ' 词') + ' · 速度 ' + res.rate_per_min + (lang === 'ja' ? ' 字/分' : ' WPM'), 'td-alert-chip ok'),
          el('p', res.note || '', 'td-cta-why'),
        );
        foot.replaceChildren(button('完成', () => dlg.close(), 'td-cta-btn'));
      }, 'td-cta-btn'));
    }

    async function mountSpeak432(stage) {
      const data = await api('/fluency/speak-432/start', 'POST', { language: lang });
      const limits = data.round_limits || [240, 180, 120];
      const rounds = limits.map((lim) => ({ limit_seconds: lim, active_seconds: lim, transcript: '', facts_covered: 3 }));
      let rIdx = 0, running = false, rStart = 0;

      function render() {
        stage.replaceChildren();
        stage.append(
          el('strong', '话题：' + data.topic),
          el('p', '把同一段事实依次在 4 分钟 → 3 分钟 → 2 分钟内压缩讲完，倒逼口语流利自动化。', 'td-cta-why'),
        );
        const ul = el('ul', '', 'td-queue');
        (data.facts || []).forEach((f) => { const li = el('li', '• ' + f, 'td-step-row'); li.lang = lang; ul.append(li); });
        stage.append(ul);
        const cur = rounds[rIdx];
        const card = el('div', '', 'td-split-card');
        card.append(el('strong', '第 ' + (rIdx + 1) + ' / 3 轮（限时 ' + Math.round(cur.limit_seconds / 60) + ' 分钟）'));
        const ta = el('textarea', '', 'td-textarea');
        ta.placeholder = '（可选）顺手记录刚才讲的关键词/转写，用于统计语速';
        ta.value = cur.transcript;
        ta.oninput = () => { cur.transcript = ta.value; };
        const covRow = el('div', '', 'td-radio-row');
        covRow.append(el('span', '本轮覆盖事实数：'));
        for (const n of [0, 1, 2, 3]) {
          const b = button(String(n) + ' 条', () => { cur.facts_covered = n; render(); });
          b.setAttribute('aria-pressed', String(cur.facts_covered === n));
          covRow.append(b);
        }
        card.append(covRow, ta);
        stage.append(card);

        foot.replaceChildren();
        if (!running) {
          foot.append(button('开始本轮倒计时', () => {
            running = true; rStart = Date.now();
            clearInterval(timerId);
            timerId = setInterval(() => {
              const left = Math.max(0, cur.limit_seconds - Math.floor((Date.now() - rStart) / 1000));
              clockEl.textContent = fmtClock(left);
            }, 500);
            render();
          }));
        }
        if (rIdx < 2) {
          foot.append(button('完成本轮 → 下一轮压缩', () => {
            if (running) { cur.active_seconds = Math.max(10, Math.round((Date.now() - rStart) / 1000)); running = false; clearInterval(timerId); }
            rIdx += 1; clockEl.textContent = fmtClock(rounds[rIdx].limit_seconds); render();
          }, 'td-cta-btn'));
        } else {
          foot.append(button('提交三轮复述成绩', async () => {
            if (running) { cur.active_seconds = Math.max(10, Math.round((Date.now() - rStart) / 1000)); running = false; clearInterval(timerId); }
            const res = await api('/fluency/speak-432/submit', 'POST', { prompt_id: data.prompt_id, rounds });
            notifyChanged();
            stage.replaceChildren(
              el('h3', '✓ 4/3/2 三轮压缩口语完成！'),
              el('div', '流利度增速：' + (res.fluency_gain >= 0 ? '+' : '') + (res.fluency_gain || 0), 'td-alert-chip ok'),
            );
            foot.replaceChildren(button('完成', () => dlg.close(), 'td-cta-btn'));
          }, 'td-cta-btn'));
        }
      }
      clockEl.textContent = fmtClock(limits[0]);
      render();
    }

    void loadMode(mode);
  }

  // =========================================================================
  // 5. ULM 能力图谱与错因体检弹窗
  // =========================================================================
  async function openGraph(language) {
    const lang = langNow(language);
    const dlg = ensureDialog('td-graph-dialog');
    const wrap = el('div', '', 'td-dlg-wrap');
    const head = el('header', '', 'td-dlg-head');
    head.append(el('h2', '统一学习者模型 · 能力图谱（' + LP.languages.label(lang) + '）'), button('×', () => dlg.close(), 'lt-close'));
    const body = el('div', '加载能力图谱中…', 'td-dlg-body');
    const foot = el('footer', '', 'td-dlg-foot');
    foot.append(button('关闭', () => dlg.close()));
    wrap.append(head, body, foot);
    dlg.replaceChildren(wrap);
    if (!dlg.open) dlg.showModal();

    let dash;
    try { dash = await api('/ulm/dashboard?language=' + encodeURIComponent(lang)); }
    catch (err) { body.replaceChildren(el('p', err.message, 'lt-error')); return; }

    body.replaceChildren();
    // 1. Elo 分模态水位
    const eloBox = el('section', '', 'lt-bars');
    eloBox.append(el('h3', '分模态能力水位（Pelánek Elo θ）'));
    for (const [mod, info] of Object.entries(dash.abilities || {})) {
      const pct = Math.max(4, Math.min(100, Math.round(((info.theta + 2.5) / 5.0) * 100)));
      const row = el('div', '', 'lt-bar');
      const fill = el('span', '', 'lt-bar-fill');
      fill.style.setProperty('--v', pct + '%');
      row.append(el('span', MODALITY_LABEL[mod] || mod, 'lt-bar-label'), fill, el('b', (info.theta >= 0 ? '+' : '') + Number(info.theta).toFixed(2) + ' (' + info.n + ')'));
      eloBox.append(row);
    }
    body.append(eloBox);

    // 2. 14 天错误归因
    const activeErrors = (dash.errors || []).filter((e) => (e.count || 0) > 0);
    if (activeErrors.length) {
      const errBox = el('section', '', 'lt-bars');
      errBox.append(el('h3', '近 14 天错因归因与处方'));
      for (const e of activeErrors.slice(0, 5)) {
        const row = el('div', '', 'lt-bar');
        const fill = el('span', '', 'lt-bar-fill');
        fill.style.setProperty('--v', Math.round((e.share || 0) * 100) + '%');
        row.append(el('span', e.label + ' → ' + e.remedy_hint, 'lt-bar-label'), fill, el('b', e.count + ' 次'));
        errBox.append(row);
      }
      body.append(errBox);
    }

    // 3. 三层 24 节点图谱
    const tierNames = { 1: 'Tier 1 · 地基与母语中文瓶颈', 2: 'Tier 2 · 语篇与结构', 3: 'Tier 3 · 日常实用与备考任务' };
    for (const tier of [1, 2, 3]) {
      const nodes = (dash.nodes || []).filter((n) => n.tier === tier);
      if (!nodes.length) continue;
      const sec = el('section', '', 'td-tier-sec');
      sec.append(el('h3', tierNames[tier]));
      const grid = el('div', '', 'td-node-grid');
      for (const n of nodes) {
        const cell = el('div', '', 'td-node ' + (n.status || 'unknown'));
        const top = el('div', '', 'td-node-top');
        top.append(el('span', n.title, 'td-node-title'), el('span', Math.round((n.mastery || 0) * 100) + '%', 'td-node-pct'));
        cell.append(top, el('span', (STATUS_LABEL[n.status] || n.status) + ' · 隐式信用 ' + Math.round((n.implicit_credit || 0) * 100) + '%', 'td-node-meta'));
        grid.append(cell);
      }
      sec.append(grid);
      body.append(sec);
    }
  }

  // =========================================================================
  // 6. 目标档案与糖糖督学设置弹窗
  // =========================================================================
  async function openProfile(language) {
    const lang = langNow(language);
    const dlg = ensureDialog('td-profile-dialog');
    const wrap = el('div', '', 'td-dlg-wrap');
    const head = el('header', '', 'td-dlg-head');
    head.append(el('h2', '学习目标与糖糖督学设置（' + LP.languages.label(lang) + '）'), button('×', () => dlg.close(), 'lt-close'));
    const body = el('div', '加载设置中…', 'td-dlg-body');
    const foot = el('footer', '', 'td-dlg-foot');
    wrap.append(head, body, foot);
    dlg.replaceChildren(wrap);
    if (!dlg.open) dlg.showModal();

    let prof, sup, presets;
    try {
      [prof, sup, presets] = await Promise.all([
        api('/teacher/profile?language=' + encodeURIComponent(lang)),
        api('/teacher/supervision'),
        LP.api.getTeachingPresets().then((r) => (r.items || []).filter((c) => c.language === lang)),
      ]);
    } catch (err) { body.replaceChildren(el('p', err.message, 'lt-error')); return; }

    const form = el('div', '', 'td-form');
    const selExam = el('select');
    for (const c of presets) selExam.append(new Option(c.title, c.id, false, c.id === prof.goal_exam));
    const f1 = el('div', '', 'td-field');
    f1.append(el('label', '主修课程 / 目标主线'), selExam);

    let dailyMin = prof.daily_minutes || 20;
    const minRow = el('div', '', 'td-radio-row');
    const paintMin = () => minRow.replaceChildren(...[10, 15, 20, 30, 45, 60].map((m) => {
      const b = button(m + ' 分钟', () => { dailyMin = m; paintMin(); });
      b.setAttribute('aria-pressed', String(dailyMin === m));
      return b;
    }));
    paintMin();
    const f2 = el('div', '', 'td-field');
    f2.append(el('label', '每天学习时长预算'), minRow);

    const chkBlend = el('input'); chkBlend.type = 'checkbox'; chkBlend.checked = prof.blend_everyday !== false;
    const lblBlend = el('label', '', 'td-check'); lblBlend.append(chkBlend, '备考同时融合「日常实用能力主线」');

    const chkSkip = el('input'); chkSkip.type = 'checkbox'; chkSkip.checked = prof.skip_overviews !== false;
    const lblSkip = el('label', '', 'td-check'); lblSkip.append(chkSkip, '自动跳过纯考纲概览课（直接练干货）');

    let supMode = sup.mode || 'ame';
    const supRow = el('div', '', 'td-radio-row');
    const supLabels = [['ame', '糖糖式催学（推荐）'], ['gentle', '温柔领航'], ['off', '关闭督学']];
    const paintSup = () => supRow.replaceChildren(...supLabels.map(([v, t]) => {
      const b = button(t, () => { supMode = v; paintSup(); });
      b.setAttribute('aria-pressed', String(supMode === v));
      return b;
    }));
    paintSup();
    const f3 = el('div', '', 'td-field');
    f3.append(el('label', '糖糖督学强度'), supRow);

    const chkStart = el('input'); chkStart.type = 'checkbox'; chkStart.checked = Boolean(sup.start_on_today);
    const lblStart = el('label', '', 'td-check'); lblStart.append(chkStart, '打开软件默认先落在「今天」页（防一上来就聊天摸鱼）');

    form.append(f1, f2, lblBlend, lblSkip, f3, lblStart);
    body.replaceChildren(form);

    foot.replaceChildren(
      button('取消', () => dlg.close()),
      button('保存并刷新今日计划', async () => {
        try {
          await api('/teacher/profile', 'PUT', {
            language: lang,
            goal_exam: selExam.value || prof.goal_exam,
            daily_minutes: dailyMin,
            blend_everyday: chkBlend.checked,
            skip_overviews: chkSkip.checked,
            sync_course: true,
          });
          await api('/teacher/supervision', 'PUT', { mode: supMode, start_on_today: chkStart.checked });
          await api('/daily/session/refresh', 'POST', { language: lang });
          document.dispatchEvent(new Event('lp:teaching-settings'));
          notifyChanged();
          LP.toast?.('学习目标与督学设置已生效');
          dlg.close();
        } catch (err) { LP.toast?.(err.message); }
      }, 'td-cta-btn'),
    );
  }

  // =========================================================================
  // 7. TBLT 微任务启动 & 聊天页顶部横幅 / 今日下一步快捷条
  // =========================================================================
  async function startTblt(language, { templateId, skillId, transfer = false } = {}) {
    const lang = langNow(language);
    try {
      await api('/tblt/start', 'POST', {
        language: lang,
        ...(templateId ? { template_id: templateId } : {}),
        ...(skillId ? { skill_id: skillId } : {}),
        transfer: Boolean(transfer),
      });
      await LP.api.putMainChat({ language: lang }).catch(() => {});
      await LP.jine?.refreshMain?.().catch(() => {});
      LP.appShell.switchTab('talk');
      notifyChanged();
      LP.toast?.('微任务已就绪：直接在聊天框用目标语言跟糖糖说即可');
    } catch (err) {
      LP.toast?.(err.message);
    }
  }

  async function syncChatBanner(tbltHost, dailyHost, language) {
    const lang = langNow(language);
    if (!tbltHost || !dailyHost) return;
    let active = null;
    try { active = await api('/tblt/active?language=' + encodeURIComponent(lang)); } catch { active = null; }
    if (active && active.id) {
      dailyHost.hidden = true;
      tbltHost.hidden = false;
      const head = el('div', '', 'jm-tblt-head');
      head.append(
        el('strong', '微任务：' + active.title),
        el('span', STAGE_LABEL[active.stage] || active.stage, 'jm-tblt-stage'),
        button('结束任务', async () => {
          await api('/tblt/stop', 'POST', { run_id: active.id }).catch(() => {});
          void syncChatBanner(tbltHost, dailyHost, lang);
        }, 'jm-tblt-stop'),
      );
      const brief = el('p', active.learner_brief || active.goal || '', 'jm-tblt-brief');
      const facts = el('div', '', 'jm-tblt-facts');
      (active.learner_facts || []).forEach((f) => { const s = el('span', f, 'jm-tblt-fact'); s.lang = lang; facts.append(s); });
      tbltHost.replaceChildren(head, brief, facts);
      return;
    }
    tbltHost.hidden = true;
    // 无微任务时显示轻量的今日下一步快捷条（防弱模型没吐 [do:daily] 时用户也能一键上车）
    try {
      const session = await api('/daily/session?language=' + encodeURIComponent(lang));
      const cur = session?.current_step;
      if (!session || session.all_done || !cur) { dailyHost.hidden = true; return; }
      dailyHost.hidden = false;
      dailyHost.replaceChildren(
        el('span', '今日领学 ' + (session.progress?.done || 0) + '/' + (session.progress?.total || 0) + ' · 下一步：' + cur.title + '（约 ' + (cur.minutes || 5) + ' 分钟）'),
        button('一键开始 →', () => void runStep(cur, lang), 'jm-daily-go'),
      );
    } catch {
      dailyHost.hidden = true;
    }
  }

  LP.teacherUI = {
    mountConductor,
    runStep,
    runCurrentStep,
    openDiagnostic,
    openFluency,
    openGraph,
    openProfile,
    startTblt,
    syncChatBanner,
  };
})(window);
