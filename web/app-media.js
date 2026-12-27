/* 收藏媒体库 —— 媒体端（media_service.py, 8766）页面脚本。
 * 依赖 app-common.js 的 $ / KINDS / KIND_LABEL / fmtSize / fmtDate / escapeHtml / toast 等纯工具。
 * viewer / archive 两页共用：媒体库下拉、精简状态轮询、库管理（新建/设为当前/删除）。
 */

/* ===================== 登录态 ===================== */
/* 任何接口返回 401（未登录/会话过期）都整页跳回登录页，并记住来源页。
 * 任何接口返回 423 表示「保险箱已锁定」：原地弹解锁框，解锁成功后**重试这次请求**，
 * 不整页刷新（方案 §5.6：播放器与滚动位置原地复位）。 */
const _rawFetch = window.fetch.bind(window);
window.fetch = async function(input, init){
  let r = await _rawFetch(input, init);
  if(r.status === 401 && !location.pathname.endsWith("/login.html")){
    const next = encodeURIComponent(location.pathname + location.search);
    location.replace("/login.html?next=" + next);
    return r;
  }
  if(r.status === 423){
    const retried = init && init._vaultRetried;
    const ok = await showUnlockDialog();
    if(ok && !retried){
      // 解锁成功：只重试这一个请求，页面状态（播放进度/滚动/筛选）原地保留
      const next = Object.assign({}, init || {}, {_vaultRetried: true});
      r = await _rawFetch(input, next);
      resetVaultState();
    }
  }
  return r;
};

/* ===================== 保险箱（加密库） ===================== */
/* 方案 §5.6：服务启动即 LOCKED；密码只走 POST /api/vault/unlock，
 * 不写 localStorage、不进 URL。锁定后页面上的播放会立即失败 → 触发 423。 */
let _unlockPromise = null;

async function fetchVaultStatus(libraryId){
  const q = libraryId ? "?library=" + encodeURIComponent(libraryId) : "";
  try {
    const r = await fetch("/api/vault/status" + q);
    const d = await r.json();
    return d.ok ? d : null;
  } catch(e){ return null; }
}

async function unlockVault(libraryId, password){
  const r = await fetch("/api/vault/unlock", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({library_id: libraryId || null, password})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "解锁失败");
  return d;
}

async function lockVault(libraryId){
  const r = await fetch("/api/vault/lock", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({library_id: libraryId || null})});
  return r.json();
}

/* 解锁后的原地复位：<video>/<audio> 重新挂回原 src 并回到原进度，
 * 图片与背景图重设同一 URL（服务端已可读明文，浏览器会重新取）。
 * 不刷新整页 —— 列表筛选、滚动位置、弹层都保留。 */
function resetVaultState(){
  document.querySelectorAll("video, audio").forEach(el => {
    const src = el.dataset.vaultSrc || el.currentSrc || el.src;
    if(!src) return;
    const t = el.currentTime || 0;
    const wasPlaying = !el.paused;
    el.dataset.vaultSrc = src;
    el.pause();
    el.src = src;
    el.load();
    const seek = () => { try { el.currentTime = t; } catch(e){} };
    el.addEventListener("loadedmetadata", seek, {once:true});
    if(wasPlaying) el.play().catch(() => {});
  });
  document.querySelectorAll("img").forEach(img => {
    const src = img.dataset.vaultSrc || img.currentSrc || img.src;
    if(!src) return;
    img.dataset.vaultSrc = src;
    img.src = src;
  });
  if(typeof refreshVaultBadge === "function") refreshVaultBadge();
}

/* 媒体元素原生加载失败（<video src> 不经过 fetch，拿不到 423）：
 * 若此时保险箱确实锁定，就弹解锁框，成功后原地复位播放器。 */
document.addEventListener("error", async ev => {
  const el = ev.target;
  if(!el || (el.tagName !== "VIDEO" && el.tagName !== "AUDIO")) return;
  if(!el.src || el.dataset.vaultRetried === "1") return;
  const st = await fetchVaultStatus();
  const locked = st && st.supported &&
    (st.libraries || []).some(l => l.vaulted && l.locked);
  if(!locked) return;
  el.dataset.vaultRetried = "1";
  el.dataset.vaultSrc = el.src;
  const ok = await showUnlockDialog();
  if(ok) resetVaultState();
  else setTimeout(() => { delete el.dataset.vaultRetried; }, 1000);
}, true);

/* 解锁弹窗：同一时刻只允许一个，多次 423 共用同一个 Promise。 */
function showUnlockDialog(libraryId){
  if(_unlockPromise) return _unlockPromise;
  _unlockPromise = new Promise(resolve => {
    const mask = document.createElement("div");
    mask.className = "login-body";
    mask.style.cssText = "position:fixed;inset:0;z-index:9999;display:flex;" +
      "align-items:center;justify-content:center;background:rgba(0,0,0,.55)";
    mask.innerHTML = `
      <div class="login-card" style="margin:0">
        <div class="login-logo">保险箱已锁定</div>
        <p class="login-tip">该媒体库已加密，输入保险箱密码后才能浏览与播放。</p>
        <form id="vaultForm" autocomplete="off">
          <div class="field"><label for="vaultPwd">保险箱密码</label>
            <input id="vaultPwd" type="password" autocomplete="current-password" required autofocus></div>
          <button class="primary login-submit" type="submit">解锁</button>
        </form>
        <div class="login-err" id="vaultErr"></div>
      </div>`;
    document.body.appendChild(mask);
    const done = ok => { mask.remove(); _unlockPromise = null; resolve(ok); };
    mask.querySelector("#vaultForm").onsubmit = async ev => {
      ev.preventDefault();
      const btn = mask.querySelector("button");
      btn.disabled = true;
      try {
        await unlockVault(libraryId, mask.querySelector("#vaultPwd").value);
        done(true);
      } catch(err){
        mask.querySelector("#vaultErr").textContent = err.message;
        btn.disabled = false;
      }
    };
  });
  return _unlockPromise;
}

async function refreshVaultBadge(){
  const box = $("sideVault");
  if(!box) return;
  const st = await fetchVaultStatus();
  if(!st || !st.supported){ box.style.display = "none"; return; }
  const vaulted = (st.libraries || []).filter(l => l.vaulted);
  if(!vaulted.length){ box.style.display = "none"; return; }
  box.style.display = "";
  const locked = vaulted.filter(l => l.locked).length;
  box.innerHTML = locked
    ? `<span style="color:#e0b24a">🔒 保险箱已锁定 ${locked}/${vaulted.length}</span> ` +
      `<a href="#" id="btnVaultUnlock">解锁</a>`
    : `<span>🔓 保险箱已解锁</span> <a href="#" id="btnVaultLock">锁定</a>`;
  const btn = $("btnVaultUnlock") || $("btnVaultLock");
  if(btn) btn.onclick = async ev => {
    ev.preventDefault();
    if($("btnVaultUnlock")){
      const ok = await showUnlockDialog();
      if(ok) resetVaultState();          // 原地复位，不刷新
    } else {
      await lockVault();
      resetVaultState();                 // 锁定后立刻把播放器置为不可用
      refreshVaultBadge();
    }
  };
}

/* 侧边栏显示锁定状态 + 手动锁定按钮（加密库才有）。 */
async function initVaultBadge(){
  await refreshVaultBadge();
}
document.addEventListener("DOMContentLoaded", initVaultBadge);

async function logout(){
  try { await fetch("/api/auth/logout", {method:"POST"}); } catch(e){}
  location.replace("/login.html");
}

/* 侧边栏底部显示当前登录账号 + 退出。 */
async function initUserBadge(){
  const box = $("sideUser");
  if(!box) return;
  try {
    const r = await fetch("/api/auth/session");
    const d = await r.json();
    if(!d.authenticated) return;
    if(d.no_auth){ box.innerHTML = `<b>${escapeHtml(d.user)}</b>`; return; }
    box.innerHTML = `<b>${escapeHtml(d.user)}</b> · ` +
      `<a href="#" id="btnLogout">退出登录</a>`;
    $("btnLogout").onclick = ev => { ev.preventDefault(); logout(); };
  } catch(e){}
}
if(document.readyState === "loading")
  document.addEventListener("DOMContentLoaded", initUserBadge);
else initUserBadge();

/* ===================== 媒体库（媒体端独占管理） ===================== */
async function fetchLibraries(){
  const r = await fetch("/api/libraries");
  const d = await r.json();
  return d.ok ? d : {libraries: [], active: null};
}

/* 渲染一个 <select> 为库列表。opts: { value, includeAll, onChange } */
function fillLibrarySelect(select, opts={}){
  return fetchLibraries().then(({libraries, active})=>{
    const val = opts.value || active;
    select.innerHTML = "";
    if(opts.includeAll){
      const o = document.createElement("option");
      o.value = "all"; o.textContent = "全部库（聚合）";
      if(val === "all") o.selected = true;
      select.appendChild(o);
    }
    libraries.forEach(l=>{
      const o = document.createElement("option");
      o.value = l.id;
      o.textContent = l.name + (l.exists ? "" : "（离线）") + (l.id === active ? " ★" : "");
      if(val === l.id) o.selected = true;
      select.appendChild(o);
    });
    if(opts.onChange) select.onchange = () => opts.onChange(select.value);
    select._libs = libraries;
    return {libraries, active};
  });
}

async function createLibrary(name, path){
  const r = await fetch("/api/libraries", {method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify({name, path})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "创建失败");
  return d.library;
}
async function activateLibrary(id){
  const r = await fetch("/api/libraries/" + encodeURIComponent(id) + "/activate", {method:"POST"});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "切换失败");
  return d;
}
/* 编辑库：改名 / 换目录。moveFiles=true 时同时把库目录整体搬到新路径。 */
async function updateLibrary(id, name, path, moveFiles){
  const r = await fetch("/api/libraries/" + encodeURIComponent(id) + "/update", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name, path, move_files: !!moveFiles})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "保存失败");
  return d.library;
}
async function deleteLibrary(id){
  const r = await fetch("/api/libraries/" + encodeURIComponent(id), {method:"DELETE"});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "删除失败");
  return d;
}

/* ===================== 精简状态轮询 ===================== */
async function fetchStatus(){
  try {
    const r = await fetch("/api/status");
    const d = await r.json();
    return d.ok ? d : null;
  } catch(e){ return null; }
}

/* 每 interval 毫秒拉一次 /api/status（精简版），把整个对象交给回调。返回停止函数。 */
function startPolling(cb, interval=1500){
  const tick = async ()=>{ const st = await fetchStatus(); if(st) cb(st); };
  tick();
  const id = setInterval(tick, interval);
  return ()=>clearInterval(id);
}

/* 媒体端侧边栏：归档/还原/视觉判重/导入等后台任务状态 + 在线库数（无下载字段）。 */
function renderSidebarLive(st){
  st = st || {};
  const a = st.archive || {}, r = st.restore || {}, im = st.import || {};
  const dt = st.dark_thumbs || {}, vj = st.visual || {};
  let label = "空闲", busy = false;
  if(a.status === "running"){ label = "归档中"; busy = true; }
  else if(r.status === "running"){ label = "还原中"; busy = true; }
  else if(vj.status === "running"){
    // 视觉判重扫描：指纹阶段有 done/total，聚类阶段只显示消息
    const p = vj.progress || {};
    label = p.total ? `疑似重复扫描 ${p.done||0}/${p.total}` : (vj.message || "疑似重复扫描中");
    busy = true;
  }
  else if((st.telegram || {}).status === "running"){
    const p = st.telegram.progress || {};
    label = p.total ? `导入下载 ${p.done||0}/${p.total}` : (st.telegram.message || "导入下载中");
    busy = true;
  }
  else if((st.migrate || {}).status === "running"){ label = "迁移中"; busy = true; }
  else if(dt.status === "running"){
    const p = dt.progress || {};
    label = p.total ? `重抽纯色缩略图 ${p.done||0}/${p.total}` : "重抽纯色缩略图";
    busy = true;
  }
  else if((st.thumb_repair || {}).status === "running"){
    const p = st.thumb_repair.progress || {};
    label = p.total ? `补缩略图 ${p.done||0}/${p.total}` : "补缩略图";
    busy = true;
  }
  else if((st.thumb_orphan || {}).status === "running"){
    const p = st.thumb_orphan.progress || {};
    label = p.total ? `清理冗余缩略图 ${p.done||0}/${p.total}` : "清理冗余缩略图";
    busy = true;
  }
  else if((st.export || {}).status === "running"){
    const p = st.export.progress || {};
    label = p.total ? `导出中 ${p.done||0}/${p.total}` : "导出中";
    busy = true;
  }
  else if((st.delete || {}).status === "running"){
    const p = st.delete.progress || {};
    label = p.total ? `删除中 ${p.done||0}/${p.total}` : "删除中";
    busy = true;
  }
  else if(im.status === "running"){    const p = im.progress || {};
    label = p.total ? `导入中 ${p.done||0}/${p.total}` : "导入中";
    const q = im.queued || 0;
    if(q > 0) label += `（排队 ${q}）`;
    busy = true;
  }
  // 供页面判断后台导入是否在跑（据此开放“查看进度”入口）
  window.__importRunning = (im.status === "running");
  // 工具栏按钮随后台任务高亮，关闭弹窗后仍能一眼看到入口
  const ib = $("btnImport");
  if(ib){
    ib.textContent = window.__importRunning ? "导入中… 查看" : "导入文件夹";
    ib.style.color = window.__importRunning ? "var(--accent, #e0b24a)" : "";
    ib.style.borderColor = window.__importRunning ? "var(--accent, #e0b24a)" : "";
  }
  const box = $("sideLive");
  if(box){
    box.classList.toggle("on", busy);
    box.title = window.__importRunning ? "点击查看导入进度" : "";
    box.style.cursor = window.__importRunning ? "pointer" : "";
  }
  if($("liveState")) $("liveState").textContent = label;
  const n = (st.libraries_online || []).length;
  if($("liveLibs")) $("liveLibs").textContent = `在线库 ${n}`;
  // 保险箱状态随状态轮询刷新（解锁/锁定在别的标签页操作时也能同步显示）
  const v = st.vault || {};
  const vb = $("sideVault");
  if(vb && v.vaulted){
    vb.style.display = "";
    vb.innerHTML = v.locked
      ? `<span style="color:#e0b24a">🔒 保险箱已锁定</span> <a href="#" id="btnVaultUnlock">解锁</a>`
      : `<span>🔓 保险箱已解锁</span> <a href="#" id="btnVaultLock">锁定</a>`;
    const btn = $("btnVaultUnlock") || $("btnVaultLock");
    if(btn) btn.onclick = async ev => {
      ev.preventDefault();
      if($("btnVaultUnlock")){
        const ok = await showUnlockDialog();
        if(ok) resetVaultState();        // 原地复位，不整页刷新
      } else {
        await lockVault();
        resetVaultState();
        refreshVaultBadge();
      }
    };
  }
}
