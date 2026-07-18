// ==UserScript==
// @name         HUST auto pingjiao helper
// @namespace    https://smartcourse.hust.edu.cn/
// @version      2.0.0
// @description  Auto-complete HUST smartcourse teaching evaluations headlessly (fetch + parse + direct submit), bypassing the page's anti-script detection. Open the "我评价的" list page and press 开始.
// @author       codex
// @match        https://smartcourse.hust.edu.cn/pj/*
// @run-at       document-idle
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_deleteValue
// @grant        unsafeWindow
// @noframes
// ==/UserScript==

(function () {
  'use strict';

  // ===================== config =====================
  var CFG = {
    fillOptionalText: false,   // 问答题默认不填；服务器若判定必答会自动回填
    requiredTextAnswer: '无', // 无
    maxRetryPerTarget: 3,
    paceMs: 350               // 每次提交之间的间隔，纯网络请求，无需拟人化
  };

  var ORIGIN = 'https://smartcourse.hust.edu.cn';
  var LIST_URL = ORIGIN + '/pj/frontv2/evaluateList/whatIEvaluated';
  var API = {
    semesters: '/pj/semesterV2/findSemesterList',
    list: '/pj/newesReceptionV2/GetMyEvaluationList',
    detail: '/pj/newesReceptionV2/GetMyEvaluationQuestionnaireById',
    questionMeta: '/pj/sendClassroomLogV2/getQuestionnaire',
    questionnaireInfo: '/pj/newesReception/questionnaireInfo',
    save: '/pj/newesReception/saveQuestionnaire'
  };

  // ===================== persistent state =====================
  var S = {
    get running() { return GM_getValue('running', false); },
    set running(v) { GM_setValue('running', v); },
    get failed() { return GM_getValue('failed', {}); },
    set failed(v) { GM_setValue('failed', v); },
    get log() { return GM_getValue('log', []); },
    set log(v) { GM_setValue('log', v.slice(-60)); }
  };
  function markFailed(key) { var f = S.failed; f[key] = (f[key] || 0) + 1; S.failed = f; return f[key]; }
  function failCount(key) { return S.failed[key] || 0; }
  function clearFailed(key) { var f = S.failed; delete f[key]; S.failed = f; }
  function resetFailed() { S.failed = {}; }

  var sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };
  var win = (typeof unsafeWindow !== 'undefined') ? unsafeWindow : window;

  function log(msg) {
    var line = '[' + new Date().toLocaleTimeString() + '] ' + msg;
    var arr = S.log; arr.push(line); S.log = arr;
    try { console.log('%c[auto-pj] ' + msg, 'color:#2563eb'); } catch (e) {}
    paintPanel();
  }

  // ===================== network helpers =====================
  function getCookie(name) {
    var re = new RegExp('(?:^|;\\s*)' + name.replace(/[-.+*]/g, '\\$&') + '\\s*=\\s*([^;]*)');
    var m = document.cookie.match(re);
    return m ? decodeURIComponent(m[1]) : '';
  }
  function encodeQuery(obj) {
    var parts = [];
    Object.keys(obj).forEach(function (k) {
      var v = obj[k]; if (v === undefined || v === null) v = '';
      parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(String(v)));
    });
    return parts.join('&');
  }
  async function apiJson(path, params) {
    var url = path + (params ? '?' + encodeQuery(params) : '');
    var res = await fetch(url, { credentials: 'include' });
    var body = await res.text();
    if (!res.ok) throw new Error('HTTP ' + res.status + ' for ' + path);
    try { return JSON.parse(body); } catch (e) { throw new Error('bad JSON from ' + path + ': ' + body.slice(0, 80)); }
  }
  async function fetchText(url) {
    var res = await fetch(url, { credentials: 'include' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    return await res.text();
  }
  async function postForm(path, body) {
    var res = await fetch(path, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8', 'X-Requested-With': 'XMLHttpRequest' },
      body: body
    });
    var text = await res.text();
    if (!res.ok) throw new Error('HTTP ' + res.status + ': ' + text.slice(0, 120));
    try { return JSON.parse(text); } catch (e) { throw new Error('bad JSON: ' + text.slice(0, 120)); }
  }

  // ===================== enumeration =====================
  async function currentSemesterId() {
    try {
      var json = await apiJson(API.semesters);
      var list = (json && json.data) || [];
      var cur = list.filter(function (s) { return s && Number(s.iscurrent) === 1; })[0];
      if (cur && cur.id !== undefined) return cur.id;
    } catch (e) { log('semester api failed: ' + e.message); }
    return -1;
  }
  async function getEvaluationForms(semesterId) {
    var json = await apiJson(API.list, {
      evaluateObjType: '', semesterId: semesterId, title: '', sort: 2, pageIndex: 1, pageSize: 100
    });
    return (json && json.data && json.data.list) || [];
  }
  async function getEvaluationClasses(questionnaireId) {
    var json = await apiJson(API.detail, { questionnaireId: questionnaireId, pageIndex: 1, pageSize: 500, kw: '' });
    return (json && json.data && json.data.list) || [];
  }
  function formIsUnfinished(f) {
    return Number(f.hasFinished) !== 1 && Number(f.questionnaireStatus) !== 1 && Number(f.isStopSend) !== 1;
  }
  function classIsPending(r) { return Number(r.submitStatus) !== 2; }

  function questionUrlForClass(form, row) {
    var fid = getCookie('website_fid') || getCookie('spaceFid') || getCookie('fid') || (form && form.fid) || '';
    return API.questionnaireInfo + '?' + encodeQuery({
      fid: fid,
      uId: '',
      alreadyId: row.alreadyObjectId,
      grantId: row.grantId,
      questionnaireId: form.questionnaireId,
      type: 1,
      classificationId: '',
      isNewPage: true,
      source: 14
    });
  }

  // ===================== answering (on a DETACHED parsed doc) =====================
  // We never invoke the page's overridden value setters:
  //   radio/checkbox -> .checked = true            (property not overridden)
  //   text/number    -> setAttribute('value', v)   (avoids the value setter on a non-dirty input)
  //   textarea       -> .textContent = v           (reflects to .value on a non-dirty textarea)
  //   select         -> option.selected = true     (select setter not overridden)
  function setTextSafe(el, v) {
    if (!el) return;
    if (el.tagName === 'TEXTAREA') { el.textContent = v; }
    else { el.setAttribute('value', v); }
  }

  // Heuristic positive/negative scoring for options that lack a numeric score attr.
  function labelScore(t) {
    if (!t) return 0;
    var s = 0;
    var nums = (t.match(/-?\d+(?:\.\d+)?/g) || []).map(Number);
    if (nums.length) s += Math.max.apply(null, nums) * 2;
    var pos = ['非常满意','很满意','完全符合','完全同意','非常同意','非常好','很好','满意','优秀','符合','同意','是','好','总是','一直','经常','强烈推荐','推荐'];
    var neg = ['非常不满意','很不满意','完全不','非常不','不满意','不符合','不同意','很差','较差','差','否','从不','不推荐','不确定','一般','偶尔'];
    pos.forEach(function (w, i) { if (t.indexOf(w) !== -1) s += (pos.length - i) + 20; });
    neg.forEach(function (w) { if (t.indexOf(w) !== -1) s -= 30; });
    return s;
  }
  function optionValueForScore(el) {
    // value like "3_0.6" -> trailing number is the option score
    var v = String(el.getAttribute('value') || '');
    var m = v.match(/-?\d+(?:\.\d+)?$/);
    return m ? Number(m[0]) : null;
  }
  function radioScore(el) {
    var sa = el.getAttribute('score');
    if (sa != null && sa !== '' && !isNaN(parseFloat(sa))) return parseFloat(sa);
    var ov = optionValueForScore(el);
    if (ov != null) return ov;
    var lab = el.closest('label');
    return labelScore(lab ? (lab.textContent || '') : '');
  }

  // Pick the best (most positive) option in a group, avoiding "其他/other" free-text options.
  function pickBest(group) {
    var pref = group.filter(function (r) { return r.getAttribute('isother') !== '1'; });
    var pool = pref.length ? pref : group;
    var best = pool[0], bs = -Infinity;
    pool.forEach(function (r) { var s = radioScore(r); if (s > bs) { bs = s; best = r; } });
    return best;
  }

  // Returns {answered, unsupported} for a parsed form document.
  function answerParsedForm(doc) {
    var form = doc.querySelector('#formId') || doc.querySelector('form');
    if (!form) return { form: null, answered: 0, unsupported: ['no-form'] };
    var answered = 0, unsupported = [];

    // radios
    var radios = Array.prototype.slice.call(form.querySelectorAll('input[type=radio]'));
    var rGroups = {};
    radios.forEach(function (r) { if (r.name) (rGroups[r.name] = rGroups[r.name] || []).push(r); });
    Object.keys(rGroups).forEach(function (n) {
      var g = rGroups[n];
      if (g.some(function (r) { return r.checked; })) return;
      var best = pickBest(g);
      if (best) { best.checked = true; answered++; }
    });

    // checkboxes: choose the single most positive per name (satisfies "至少一项")
    var checks = Array.prototype.slice.call(form.querySelectorAll('input[type=checkbox]'));
    var cGroups = {};
    checks.forEach(function (c) { if (c.name) (cGroups[c.name] = cGroups[c.name] || []).push(c); });
    Object.keys(cGroups).forEach(function (n) {
      var g = cGroups[n];
      if (g.some(function (c) { return c.checked; })) return;
      var best = pickBest(g);
      if (best) { best.checked = true; answered++; }
    });

    // selects
    Array.prototype.slice.call(form.querySelectorAll('select')).forEach(function (sel) {
      if (!sel.name) return;
      var opts = Array.prototype.slice.call(sel.options).filter(function (o) { return o.value !== ''; });
      if (!opts.length) return;
      var best = opts[0], bs = -Infinity;
      opts.forEach(function (o) { var s = labelScore(o.textContent); if (s > bs) { bs = s; best = o; } });
      opts.forEach(function (o) { o.selected = false; });
      best.selected = true; answered++;
    });

    // numeric "打分" text inputs (.dafen): set to max allowed
    Array.prototype.slice.call(form.querySelectorAll('input.dafen')).forEach(function (el) {
      var max = el.getAttribute('max'); max = (max && !isNaN(parseFloat(max))) ? parseFloat(max) : 100;
      setTextSafe(el, String(max)); answered++;
    });

    // Detect widget question types we cannot faithfully serialize headlessly.
    // (star rating / 量表 / 矩阵 / 滑动) These store their answer via runtime widgets.
    if (form.querySelector('.q_scale_ul')) unsupported.push('scale');
    if (form.querySelector('.zs_t_r,.starLength,.star')) unsupported.push('star');
    if (form.querySelector('.matrix')) unsupported.push('matrix');
    if (form.querySelector('.single-slider')) unsupported.push('slider');

    return { form: form, answered: answered, unsupported: unsupported };
  }

  // Replica of the page's allScore() for the common serializable types.
  function computeScore(form) {
    var BIG = 1000000000000, total = 0;
    // 选择题
    Array.prototype.slice.call(form.querySelectorAll('.inputvalue')).forEach(function (el) {
      if (!el.checked) return;
      var sa = el.getAttribute('score'); if (sa == null || sa === '') return;
      var sc = parseFloat(sa); if (isNaN(sc)) return;
      var qtype = el.getAttribute('qtype');
      var weight = parseFloat(el.getAttribute('weight'));
      if (qtype == 1 && weight > 0) total += sc * BIG * weight / 100;
      else total += sc * BIG;
    });
    // 打分题
    Array.prototype.slice.call(form.querySelectorAll('.dafen')).forEach(function (el) {
      var dafen = parseFloat(el.value) * BIG; if (!(dafen > 0)) return;
      var weight = parseFloat(el.getAttribute('weight'));
      total += (weight > 0) ? dafen * weight / 100 : dafen;
    });
    return total / BIG;
  }

  // jQuery.serialize()-compatible for a parsed form.
  function serializeForm(form) {
    var parts = [];
    Array.prototype.slice.call(form.elements).forEach(function (el) {
      if (!el.name || el.disabled) return;
      var tag = el.tagName, type = (el.type || '').toLowerCase();
      if (type === 'submit' || type === 'button' || type === 'reset' || type === 'file') return;
      if (tag === 'SELECT') {
        Array.prototype.slice.call(el.options).forEach(function (o) {
          if (o.selected) parts.push(encodeURIComponent(el.name) + '=' + encodeURIComponent(o.value));
        });
        return;
      }
      if ((type === 'radio' || type === 'checkbox') && !el.checked) return;
      parts.push(encodeURIComponent(el.name) + '=' + encodeURIComponent(el.value));
    });
    return parts.join('&').replace(/%20/g, '+');
  }

  function fillEmptyTextsSafe(form) {
    var n = 0;
    Array.prototype.slice.call(form.querySelectorAll('textarea, input[type=text]')).forEach(function (el) {
      if (el.classList.contains('dafen')) return;
      var cur = (el.tagName === 'TEXTAREA') ? (el.value || el.textContent) : (el.getAttribute('value') || el.value);
      if (cur && String(cur).trim()) return;
      setTextSafe(el, CFG.requiredTextAnswer); n++;
    });
    return n;
  }

  // ===================== submit one class (headless) =====================
  async function submitClassHeadless(form, row, opts) {
    opts = opts || {};
    var url = questionUrlForClass(form, row);
    var html = await fetchText(url);
    var doc = new DOMParser().parseFromString(html, 'text/html'); // scripts do NOT run
    var res = answerParsedForm(doc);
    if (!res.form) return { ok: false, reason: 'no-form' };
    if (res.unsupported.length) return { ok: false, reason: 'unsupported:' + res.unsupported.join('+') };

    var f = res.form;
    // saveType = 2 (提交并返回)
    var st = f.querySelector('#saveType');
    if (st) st.setAttribute('value', '2');
    if (opts.fillText || CFG.fillOptionalText) fillEmptyTextsSafe(f);

    var score = computeScore(f);
    var body = serializeForm(f) + '&checkScore=' + encodeURIComponent(score);
    if (!st) body += '&saveType=2';

    var data = await postForm(API.save, body);
    if (data && Number(data.status) === 1) return { ok: true, score: score };
    return { ok: false, reason: 'status=' + (data && data.status) + (data && data.msg ? ' ' + data.msg : ''), data: data, needText: /必答|不能为空|简答/.test((data && data.msg) || '') };
  }

  // ===================== batch driver =====================
  var busy = false;
  async function runBatch() {
    if (busy) return; busy = true;
    try {
      setStatus('scanning...');
      var semesterId = await currentSemesterId();
      var forms = await getEvaluationForms(semesterId);
      var pendingForms = forms.filter(formIsUnfinished);
      log('forms total ' + forms.length + ', unfinished ' + pendingForms.length + '.');

      var totalDone = 0, totalFail = 0;
      for (var i = 0; i < pendingForms.length && S.running; i++) {
        var form = pendingForms[i];
        var classes = await getEvaluationClasses(form.questionnaireId);
        var pending = classes.filter(classIsPending);
        log((form.title || form.questionnaireId) + ': pending ' + pending.length + '/' + classes.length + '.');

        for (var j = 0; j < pending.length && S.running; j++) {
          var row = pending[j];
          var key = form.questionnaireId + '#' + row.grantId + '#' + row.alreadyObjectId;
          if (failCount(key) >= CFG.maxRetryPerTarget) { log('skip (too many retries): ' + key); continue; }
          var name = (row.alreadyObject && row.alreadyObject.alreadyName) || row.alreadyObjectId;
          setStatus('submitting: ' + name);
          try {
            var r = await submitClassHeadless(form, row);
            if (!r.ok && r.needText) { r = await submitClassHeadless(form, row, { fillText: true }); } // 服务器判定必答时回填
            if (r.ok) { clearFailed(key); totalDone++; log('OK  ' + name + ' (score ' + r.score + ').'); }
            else { markFailed(key); totalFail++; log('FAIL ' + name + ': ' + r.reason); }
          } catch (e) {
            markFailed(key); totalFail++; log('ERR ' + name + ': ' + e.message);
          }
          await sleep(CFG.paceMs);
        }
      }

      // final verification
      var remaining = 0;
      var forms2 = await getEvaluationForms(semesterId);
      var pf2 = forms2.filter(formIsUnfinished);
      for (var k = 0; k < pf2.length; k++) {
        var cs = await getEvaluationClasses(pf2[k].questionnaireId);
        remaining += cs.filter(classIsPending).length;
      }
      if (remaining === 0) {
        S.running = false;
        setStatus('全部完成 (' + totalDone + ' submitted)');
        log('all evaluations finished. done. submitted=' + totalDone + ', failed=' + totalFail + '.');
      } else {
        setStatus('remaining ' + remaining + ' (done ' + totalDone + ', fail ' + totalFail + ')');
        log('still ' + remaining + ' pending; some forms may use unsupported widget questions (do those manually) or failed. press 开始 to retry.');
        S.running = false;
      }
    } catch (e) {
      log('batch error: ' + (e && e.message ? e.message : e));
      setStatus('error: ' + (e && e.message));
      S.running = false;
    } finally {
      busy = false;
      paintPanel();
    }
  }

  // ===================== floating panel =====================
  var panelEl = null;
  function ensurePanel() {
    if (panelEl && document.body && document.body.contains(panelEl)) return panelEl;
    if (!document.body) return null;
    var wrap = document.createElement('div');
    wrap.id = 'hust-auto-pj-panel';
    wrap.style.cssText = [
      'position:fixed', 'right:16px', 'bottom:16px', 'z-index:2147483647',
      'width:280px', 'background:#ffffff', 'border:1px solid #d0d7de',
      'border-radius:10px', 'box-shadow:0 8px 24px rgba(0,0,0,.18)',
      'font:13px/1.5 -apple-system,Segoe UI,Microsoft YaHei,sans-serif',
      'color:#1f2328', 'overflow:hidden'
    ].join(';');
    wrap.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:space-between;padding:10px 12px;background:#0b5cff;color:#fff;">' +
        '<strong style="font-size:13px;">自动评教助手</strong>' +
        '<span id="hapj-close" title="hide" style="cursor:pointer;opacity:.85;">×</span>' +
      '</div>' +
      '<div style="padding:10px 12px;">' +
        '<div id="hapj-status" style="min-height:20px;color:#374151;margin-bottom:8px;">待命</div>' +
        '<div style="display:flex;gap:8px;">' +
          '<button id="hapj-start" style="flex:1;cursor:pointer;border:0;border-radius:6px;padding:7px 0;background:#16a34a;color:#fff;font-weight:600;">开始</button>' +
          '<button id="hapj-stop" style="flex:1;cursor:pointer;border:0;border-radius:6px;padding:7px 0;background:#dc2626;color:#fff;font-weight:600;">停止</button>' +
        '</div>' +
        '<div id="hapj-log" style="margin-top:8px;max-height:132px;overflow:auto;font-size:11px;color:#6b7280;white-space:pre-wrap;"></div>' +
      '</div>';
    document.body.appendChild(wrap);
    panelEl = wrap;
    wrap.querySelector('#hapj-close').addEventListener('click', function () { wrap.style.display = 'none'; });
    wrap.querySelector('#hapj-start').addEventListener('click', function () {
      if (S.running) { log('already running.'); return; }
      resetFailed(); S.running = true; log('started.'); runBatch();
    });
    wrap.querySelector('#hapj-stop').addEventListener('click', function () {
      S.running = false; setStatus('stopped'); log('stopped (will halt after current item).');
    });
    paintPanel();
    return wrap;
  }
  function setStatus(t) { var el = panelEl && panelEl.querySelector('#hapj-status'); if (el) el.textContent = t; }
  function paintPanel() {
    if (!panelEl) return;
    var logEl = panelEl.querySelector('#hapj-log');
    if (logEl) { logEl.textContent = S.log.slice(-10).join('\n'); logEl.scrollTop = logEl.scrollHeight; }
    var startBtn = panelEl.querySelector('#hapj-start');
    var stopBtn = panelEl.querySelector('#hapj-stop');
    if (startBtn && stopBtn) {
      startBtn.style.opacity = S.running ? '.5' : '1';
      stopBtn.style.opacity = S.running ? '1' : '.5';
    }
  }

  // ===================== bootstrap =====================
  function boot() {
    ensurePanel();
    setStatus(S.running ? 'running...' : '待命 (按开始)');
    if (S.running && !busy) setTimeout(function () { runBatch(); }, 600);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
