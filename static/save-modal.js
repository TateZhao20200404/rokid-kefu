// 公共「存为话术库」弹窗，供 index.html / script.html 复用。
// 用法：页面引入本文件后，调用 window.SaveModal.open(prefill, overwrite)。
// prefill = { name, french, english, chinese, tips }；overwrite = true 表示同名覆盖（否则自动加序号）。
// 保存成功后若需刷新页面数据，给 window.SaveModal.onSaved 赋一个 async 函数即可。
(function () {
  var MODAL_HTML =
    '<div id="saveModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:50;align-items:center;justify-content:center;">' +
    '  <div style="background:#fff;border-radius:10px;width:560px;max-width:92vw;max-height:90vh;overflow:auto;padding:22px;">' +
    '    <h3 style="margin-bottom:4px;">💾 存为话术库</h3>' +
    '    <p style="font-size:12px;color:#8892a6;margin-bottom:14px;">保存到 kb/话术手册.md；同名场景会覆盖，新场景名则追加。</p>' +
    '    <label for="svName" style="display:block;font-size:13px;color:#4a5568;margin:10px 0 6px;">场景名（必填）</label>' +
    '    <input id="svName" type="text" placeholder="如：异议 · 要求免费样品" style="width:100%;padding:9px 12px;border:1px solid #d5dbe5;border-radius:6px;font-size:14px;">' +
    '    <div style="display:flex;justify-content:space-between;align-items:center;margin:10px 0 6px;">' +
    '      <label for="svFrench" style="font-size:13px;color:#4a5568;">法文</label>' +
    '      <button type="button" id="autoFr" style="background:#fff;border:1px solid #2563eb;color:#2563eb;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;">🇫🇷 自动补法语</button>' +
    '    </div>' +
    '    <textarea id="svFrench" rows="4" style="width:100%;padding:9px 12px;border:1px solid #d5dbe5;border-radius:6px;font-size:14px;font-family:inherit;"></textarea>' +
    '    <div style="display:flex;justify-content:space-between;align-items:center;margin:10px 0 6px;">' +
    '      <label for="svEnglish" style="font-size:13px;color:#4a5568;">英文</label>' +
    '      <button type="button" id="autoEn" style="background:#fff;border:1px solid #2563eb;color:#2563eb;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;">🇬🇧 自动补英文</button>' +
    '    </div>' +
    '    <textarea id="svEnglish" rows="4" style="width:100%;padding:9px 12px;border:1px solid #d5dbe5;border-radius:6px;font-size:14px;font-family:inherit;"></textarea>' +
    '    <div style="display:flex;justify-content:space-between;align-items:center;margin:10px 0 6px;">' +
    '      <label for="svChinese" style="font-size:13px;color:#4a5568;">中文对照</label>' +
    '      <button type="button" id="autoZh" style="background:#fff;border:1px solid #2563eb;color:#2563eb;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;">🇨🇳 自动补中文</button>' +
    '    </div>' +
    '    <textarea id="svChinese" rows="4" style="width:100%;padding:9px 12px;border:1px solid #d5dbe5;border-radius:6px;font-size:14px;font-family:inherit;"></textarea>' +
    '    <label for="svTips" style="display:block;font-size:13px;color:#4a5568;margin:10px 0 6px;">使用提醒（可选）</label>' +
    '    <textarea id="svTips" rows="2" style="width:100%;padding:9px 12px;border:1px solid #d5dbe5;border-radius:6px;font-size:14px;font-family:inherit;"></textarea>' +
    '    <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px;">' +
    '      <button id="svCancel" style="padding:9px 18px;border:1px solid #d5dbe5;background:#fff;color:#5b6b8c;border-radius:6px;font-size:14px;cursor:pointer;">取消</button>' +
    '      <button id="svSave" style="padding:9px 18px;border:none;background:#16a34a;color:#fff;border-radius:6px;font-size:14px;cursor:pointer;">保存到话术库</button>' +
    '    </div>' +
    '    <div id="svMsg" style="margin-top:12px;font-size:13px;min-height:18px;"></div>' +
    '  </div>' +
    '</div>';
  document.body.insertAdjacentHTML('beforeend', MODAL_HTML);

  var saveModal = document.getElementById('saveModal');
  var svName = document.getElementById('svName');
  var svFrench = document.getElementById('svFrench');
  var svEnglish = document.getElementById('svEnglish');
  var svChinese = document.getElementById('svChinese');
  var svTips = document.getElementById('svTips');
  var svMsg = document.getElementById('svMsg');
  var svOverwrite = false;

  function closeSave() { saveModal.style.display = 'none'; }

  async function autoFill(target) {
    var src = target === 'zh' ? svFrench.value.trim() : svChinese.value.trim();
    if (!src) { svMsg.textContent = target === 'zh' ? '请先填「法文」' : '请先填「中文对照」'; return; }
    svMsg.textContent = '翻译中…';
    var r = await fetch('/api/translate', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: src, target: target })
    });
    var d = await r.json();
    if (d.ok) {
      if (target === 'fr') svFrench.value = d.translated;
      else if (target === 'en') svEnglish.value = d.translated;
      else svChinese.value = d.translated;
      svMsg.textContent = '✅ 已自动补齐';
    } else {
      svMsg.textContent = '❌ ' + (d.error || '翻译失败');
    }
  }

  document.getElementById('autoFr').addEventListener('click', function () { autoFill('fr'); });
  document.getElementById('autoEn').addEventListener('click', function () { autoFill('en'); });
  document.getElementById('autoZh').addEventListener('click', function () { autoFill('zh'); });
  document.getElementById('svCancel').addEventListener('click', closeSave);
  saveModal.addEventListener('click', function (e) { if (e.target === saveModal) closeSave(); });
  document.getElementById('svSave').addEventListener('click', async function () {
    var name = svName.value.trim();
    if (!name) { svMsg.textContent = '请填写场景名'; return; }
    if (!svFrench.value.trim() || !svEnglish.value.trim() || !svChinese.value.trim()) { svMsg.textContent = '三语都需要：请补全法文、英文和中文（可用自动补按钮）'; return; }
    var r = await fetch('/api/save_script', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name, french: svFrench.value, english: svEnglish.value, chinese: svChinese.value, tips: svTips.value, overwrite: svOverwrite })
    });
    var data = await r.json();
    if (data.ok) {
      svMsg.textContent = '✅ 已保存为「' + (data.saved_name || name) + '」（共 ' + data.scenarios + ' 个场景）';
      if (typeof window.SaveModal.onSaved === 'function') {
        try { await window.SaveModal.onSaved(data, data.saved_name || name); } catch (e) {}
      }
      setTimeout(closeSave, 800);
    } else {
      svMsg.textContent = '❌ ' + (data.error || '保存失败');
    }
  });

  function openSave(prefill, overwrite) {
    svName.value = prefill.name || '';
    svFrench.value = prefill.french || '';
    svEnglish.value = prefill.english || '';
    svChinese.value = prefill.chinese || '';
    svTips.value = prefill.tips || '';
    svOverwrite = !!overwrite;
    svMsg.textContent = '';
    saveModal.style.display = 'flex';
    svName.focus();
  }

  window.SaveModal = { open: openSave, close: closeSave, onSaved: null };
})();
