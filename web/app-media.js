/* 收藏媒体库 —— 媒体端（media_service.py, 8766）页面脚本。
 * 依赖 app-common.js 的 $ / KINDS / KIND_LABEL / fmtSize / fmtDate / escapeHtml / toast 等纯工具。
 * viewer / archive 两页共用：媒体库下拉、精简状态轮询、库管理（新建/设为当前/删除）。
 */

/* ===================== 登录态 ===================== */
/* 任何接口返回 401（未登录/会话过期）都整页跳回登录页，并记住来源页。
 * 任何接口返回 423 表示「保险箱已锁定」：原地弹解锁框，解锁成功后**重试这次请求**，
 * 不整页刷新（方案 §5.6：播放器与滚动位置原地复位）。
 * 409 + sealing=true 表示「该库正在加密」：不弹解锁框（输密码也没用），
 * 由 askSealWait() 提示并让调用方按空结果处理。 */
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
  if(r.status === 409){
    try{ r.clone().json().then(d => { if(d && d.sealing) onSealingHit(); }).catch(()=>{}); }catch(e){}
  }
  return r;
};

/* 命中「正在加密」：只更新横幅，不打断当前页面（加密完成会自动恢复）。 */
function onSealingHit(){
  window.__sealingHit = true;
  if(typeof refreshSealBanner === "function") refreshSealBanner();
}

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
  const d = await r.json();
  if(d && d.ok) purgeLockedMedia();
  return d;
}

/* V-12：锁定后回收浏览器内存中的明文媒体（清 src / 清播放器状态 / 打断 bfcache） */
function purgeLockedMedia(){
  try{
    document.querySelectorAll("video,img").forEach(el => {
      el.removeAttribute("src");
      try{ el.load && el.load(); }catch(_e){}
    });
    if(typeof viewer !== "undefined" && viewer.state){
      viewer.state.items = [];
      viewer.state.index = 0;
    }
    if(!location.pathname.endsWith("/viewer.html") || !location.search.includes("locked=1")){
      location.replace("/viewer.html?locked=1");
    }
  }catch(_e){}
}

/* ===================== 就地加密（网页入口） ===================== */
/* 服务运行中直接迁移该库：加密全程该库不可读写（其它库不受影响），
 * 密码只走 POST body，不写 localStorage、不进 URL。 */
async function sealPreflight(libraryId){
  const q = libraryId ? "?library=" + encodeURIComponent(libraryId) : "";
  const r = await fetch("/api/vault/seal/preflight" + q);
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "体检失败");
  return d;
}

async function startSeal(libraryId, password, forceOutsideLinks){
  const r = await fetch("/api/vault/seal/start", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({library_id: libraryId || null, password,
      confirm: "SEAL", force_outside_links: !!forceOutsideLinks})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "启动加密失败");
  return d;
}

/* 清理库外硬链接：直接删除（不进回收站），回收站里的连 $I 元数据一起删。 */
async function cleanupOutsideLinks(libraryId, entries){
  const r = await fetch("/api/vault/seal/cleanup-links", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({library_id: libraryId || null, entries})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "清理失败");
  return d;
}

async function fetchSealStatus(){
  try{
    const r = await fetch("/api/vault/seal/status");
    const d = await r.json();
    return d.ok ? d : null;
  }catch(e){ return null; }
}

/* 顶部横幅：当前库正在加密时显示进度，完成/失败后显示结论。 */
async function refreshSealBanner(){
  const st = await fetchSealStatus();
  const box = $("impBanner");
  if(!st || !box) return;
  const seal = st.seal || {};
  if(!seal.status || seal.status === "idle") return;
  // 只对「当前选中的库」展示：切到别的库就该干干净净，正常浏览
  const cur = (typeof viewer !== "undefined" && viewer.state) ? viewer.state.library : null;
  if(cur && cur !== "all" && seal.library_id && cur !== seal.library_id) return;

  const name = escapeHtml(seal.library_name || "");
  if(seal.status === "running"){
    const p = seal.progress || {};
    const pct = p.total ? Math.floor(100 * (p.done||0) / p.total) : 0;
    box.className = "imp-banner";
    box.style.display = "block";
    box.innerHTML = `<div><b>🔐 正在加密「${name}」</b> ` +
      (p.total ? `${pct}%（${p.done||0}/${p.total}）` : "准备中…") +
      ` · 该库暂时不可浏览/播放，切到其它库不受影响</div>`;
    return;
  }
  if(seal.status === "done"){
    box.className = "imp-banner";
    box.style.display = "block";
    box.innerHTML = `<button class="imp-close" title="关闭">✕</button>
      <div><b>✓ 加密完成「${name}」</b>：该库现在需要密码解锁才能浏览。
      请立即把 <code>.vault/vault.header</code> 异地备份一份（丢失后密码正确也无法解密）。</div>`;
  } else {
    box.className = "imp-banner err";
    box.style.display = "block";
    box.innerHTML = `<button class="imp-close" title="关闭">✕</button>
      <div><b>加密失败「${name}」：</b>${escapeHtml(seal.error || "未知错误")}
      <div class="muted" style="margin-top:4px">数据未丢失（逐组事务，失败只到当前位置）。
      终端执行 <code>python vault_migrate.py status &lt;库根&gt;</code> 看进度，
      重跑 <code>run</code> 可续跑，或 <code>rollback</code> 回退成明文。</div></div>`;
  }
  const btn = box.querySelector(".imp-close");
  if(btn) btn.onclick = ()=>{ box.style.display = "none"; };
}

/* 加密向导：体检结果 + 密码 + 二次确认。
 * 库外硬链接会列出具体路径并允许逐条清理（直接删除，不进回收站）；
 * 也可勾选「只加密本库」强制跳过（库外那条链接会保留为明文）。 */
async function openSealDialog(libraryId){
  let pre;
  try{ pre = await sealPreflight(libraryId); }
  catch(e){ toast(e.message, 5000); return; }
  if(pre.vaulted){
    toast(`库「${pre.library.name}」已是加密库（${pre.state || "无状态文件"}）`, 4000);
    return;
  }
  const mask = document.createElement("div");
  mask.className = "login-body";
  mask.style.cssText = "position:fixed;inset:0;z-index:9999;display:flex;" +
    "align-items:center;justify-content:center;background:rgba(0,0,0,.55)";
  const problems = pre.problems || [];
  const links = pre.outside_links || [];
  // 库外硬链接已单独成面板，正文问题里去掉，避免同一件事重复两遍
  const otherProblems = problems.filter(p => !p.includes("库外硬链接"));
  const probHtml = otherProblems.length
    ? `<details open><summary style="cursor:pointer;color:#e06a6a">
        体检未通过（${otherProblems.length} 项，需先处理）</summary>
        <div style="max-height:150px;overflow:auto;font-size:12px;line-height:1.7;
          color:#ffdcdc;margin-top:6px">${otherProblems.map(p=>escapeHtml(p)).join("<br>")}</div>
       </details>`
    : "";
  const linkHtml = links.length
    ? `<details open style="margin-top:8px"><summary style="cursor:pointer;color:#e0b96a">
        库外硬链接（${links.length} 组，需清理或改为只加密本库）</summary>
        <div style="max-height:180px;overflow:auto;font-size:12px;line-height:1.8;
          margin-top:6px" id="sealLinks">
          ${links.map((item, gi) => `
            <div style="margin-bottom:6px">
              <div style="color:#c9d1de;word-break:break-all">库内：${escapeHtml(item.repr)}
                <span class="muted">（${item.in_recycle ? "回收站" : "回收站外"}）</span></div>
              ${(item.outside||[]).map((p, pi) => `
                <div style="display:flex;gap:8px;align-items:flex-start">
                  <span style="flex:1;color:#ffdcdc;word-break:break-all">　库外：${escapeHtml(p)}</span>
                  <button class="ghost" type="button" data-gi="${gi}" data-pi="${pi}"
                    style="padding:1px 8px;font-size:11px">删除</button>
                </div>`).join("")}
            </div>`).join("")}
        </div>
        <div style="text-align:right;margin-top:4px">
          <button class="ghost" type="button" id="sealCleanAll"
            style="padding:3px 12px;font-size:12px">全部清理</button></div>
       </details>`
    : "";
  const forceHtml = pre.force_allowed
    ? `<label style="display:flex;gap:8px;align-items:flex-start;font-size:12px;
        color:#c9d1de;margin-top:8px;cursor:pointer">
        <input type="checkbox" id="sealForce" style="margin-top:2px">
        <span>只加密本库：不清理库外硬链接，直接跳过它们。
        <b style="color:#e0b96a">库外那份仍是明文</b>（可能被其它程序/回收站读到）。</span>
      </label>`
    : "";
  const exempt = (pre.exempt_dirs||[]).length
    ? `<div class="muted" style="font-size:12px;margin-top:6px">不加密的目录：
        ${pre.exempt_dirs.map(d=>`${escapeHtml(d.name)}/（${d.entries} 项）`).join("、")}</div>`
    : "";
  mask.innerHTML = `
    <div class="login-card" style="margin:0;max-width:560px;width:min(560px,92vw)">
      <div class="login-logo">加密媒体库「${escapeHtml(pre.library.name)}」</div>
      <div style="font-size:13px;line-height:1.9;margin:10px 0 4px">
        媒体总量 <b>${fmtSize(pre.bytes||0)}</b> · 对象组 <b>${pre.groups||0}</b>
        · 缩略图 <b>${pre.thumbs||0}</b> · 索引行 <b>${pre.db_rows||0}</b><br>
        库根：<code style="font-size:12px">${escapeHtml(pre.root||"")}</code>
      </div>
      <div style="font-size:12px;line-height:1.8;color:#c9d1de;margin-top:8px">
        加密期间<b>该库将不可浏览/播放/打标</b>（其它库不受影响），完成后该库需输密码解锁。
        密码<b>无法找回</b>，请先确认已备份 <code>.vault/vault.header</code> 的存放方案。
      </div>
      ${probHtml}${linkHtml}${forceHtml}${exempt}
      <div style="font-size:12px;color:#9ad7b3;margin-top:6px" id="sealReady"></div>
      <form id="sealForm" autocomplete="off" style="margin-top:12px">
        <div class="field"><label for="sealPwd">加密密码（至少 12 位且含 3 类字符：小写/大写/数字/符号，忘记无法找回）</label>
          <input id="sealPwd" type="password" autocomplete="new-password" required></div>
        <div class="field"><label for="sealPwd2">再输一遍确认</label>
          <input id="sealPwd2" type="password" autocomplete="new-password" required></div>
        <button class="primary login-submit" type="submit">开始加密</button>
      </form>
      <div class="login-err" id="sealErr"></div>
      <div style="text-align:right;margin-top:8px">
        <button class="ghost" id="sealCancel" style="padding:6px 14px">取消</button></div>
    </div>`;
  document.body.appendChild(mask);
  const close = ()=>mask.remove();
  mask.querySelector("#sealCancel").onclick = close;

  const submitBtn = mask.querySelector("button[type=submit]");
  const readyTip = mask.querySelector("#sealReady");
  const forceBox = mask.querySelector("#sealForce");
  const refreshGating = () => {
    const force = !!(forceBox && forceBox.checked);
    if(links.length && !force){
      submitBtn.disabled = true;
      readyTip.textContent = "先清理上面的库外硬链接，或勾选「只加密本库」。";
      readyTip.style.color = "#e0b96a";
    }else if(otherProblems.length){
      submitBtn.disabled = true;
      readyTip.textContent = "还有其它体检问题需先处理。";
      readyTip.style.color = "#e06a6a";
    }else{
      submitBtn.disabled = false;
      readyTip.textContent = force
        ? "将只加密库内路径，库外那份保持明文。"
        : "体检通过，可以开始加密。";
      readyTip.style.color = "#9ad7b3";
    }
  };
  if(forceBox) forceBox.onchange = refreshGating;
  refreshGating();

  const doCleanup = async (entries, btn) => {
    if(!confirm("直接删除这些库外硬链接（不进回收站，不可恢复）。\n库内文件不受影响，继续？")) return;
    if(btn){ btn.disabled = true; }
    try{
      const res = await cleanupOutsideLinks(libraryId, entries);
      const bad = (res.failed || []).length;
      const good = (res.removed || []).length;
      toast(bad ? `已清理 ${good} 条，${bad} 条失败` : `已清理 ${good} 条库外链接`, 4000);
    }catch(e){ toast(e.message, 5000); return; }
    close();
    openSealDialog(libraryId);      // 重新体检：链接消失后按钮自动可用
  };
  mask.querySelectorAll("#sealLinks button[data-gi]").forEach(btn => {
    btn.onclick = () => {
      const item = links[+btn.dataset.gi];
      const p = item.outside[+btn.dataset.pi];
      doCleanup([{repr: item.repr, outside: [p]}], btn);
    };
  });
  const cleanAll = mask.querySelector("#sealCleanAll");
  if(cleanAll) cleanAll.onclick = () => doCleanup(links, cleanAll);

  mask.querySelector("#sealForm").onsubmit = async ev =>{
    ev.preventDefault();
    const p1 = mask.querySelector("#sealPwd").value;
    const p2 = mask.querySelector("#sealPwd2").value;
    const err = mask.querySelector("#sealErr");
    const fail = msg => { err.textContent = msg; err.classList.add("show"); };
    if(p1.length < 12){ fail("保险箱密码至少 12 位"); return; }
    const classes = [/[a-z]/, /[A-Z]/, /[0-9]/, /[^A-Za-z0-9]/].filter(re => re.test(p1)).length;
    if(classes < 3){ fail("保险箱密码需至少包含 3 类字符（小写/大写/数字/符号）"); return; }
    if(p1 !== p2){ fail("两次输入不一致"); return; }
    err.textContent = ""; err.classList.remove("show");
    const force = !!(forceBox && forceBox.checked);
    submitBtn.disabled = true;
    try{
      await startSeal(libraryId, p1, force && links.length > 0);
      close();
      toast("已开始加密，可在顶部横幅查看进度", 4000);
      if(typeof load === "function") load();      // 立刻把当前库切成空列表
      refreshSealBanner();
    }catch(e){
      fail(e.message);
      submitBtn.disabled = false;
    }
  };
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

/* 解锁弹窗：同一时刻只允许一个，多次 423 共用同一个 Promise。
 * 服务端 /api/vault/unlock 在未传 library_id 时只解 active_library，
 * 而 active_library 可能是明文库（会返回「该库不是加密库」）；因此这里
 * 列出所有处于锁定态的加密库，始终按具体 library_id 提交解锁。 */
function showUnlockDialog(libraryId){
  if(_unlockPromise) return _unlockPromise;
  _unlockPromise = (async () => {
    let locked = [], active = null;
    try {
      const [vs, ls] = await Promise.all([
        fetchVaultStatus().catch(() => null),
        fetch("/api/libraries").then(r => r.json()).catch(() => null),
      ]);
      locked = ((vs && vs.libraries) || []).filter(l => l.vaulted && l.locked);
      active = ls && ls.active;
    } catch(e){}
    if(libraryId && !locked.some(l => l.id === libraryId)){
      locked = [{id: libraryId, name: libraryId}, ...locked];
    }
    if(!locked.length) locked = [{id: libraryId || null, name: "当前库"}];
    const defId = libraryId || (locked.some(l => l.id === active) ? active : locked[0].id);
    return await new Promise(resolve => {
      const mask = document.createElement("div");
      mask.className = "login-body";
      mask.style.cssText = "position:fixed;inset:0;z-index:9999;display:flex;" +
        "align-items:center;justify-content:center;background:rgba(0,0,0,.55)";
      const selHtml = locked.length > 1
        ? `<div class="field"><label for="vaultLib">加密库</label>
             <select id="vaultLib" style="width:100%">${locked.map(l =>
               `<option value="${escapeHtml(l.id)}"${l.id === defId ? " selected" : ""}>` +
               `${escapeHtml(l.name || l.id)}</option>`).join("")}</select></div>`
        : "";
      mask.innerHTML = `
        <div class="login-card" style="margin:0">
          <div class="login-logo">保险箱已锁定</div>
          <p class="login-tip">该媒体库已加密，输入保险箱密码后才能浏览与播放。</p>
          <form id="vaultForm" autocomplete="off">
            ${selHtml}
            <div class="field"><label for="vaultPwd">保险箱密码</label>
              <input id="vaultPwd" type="password" autocomplete="current-password" required autofocus></div>
            <button class="primary login-submit" type="submit">解锁</button>
          </form>
          <div class="login-err" id="vaultErr"></div>
        </div>`;
      document.body.appendChild(mask);
      const done = ok => { mask.remove(); resolve(ok); };
      mask.querySelector("#vaultForm").onsubmit = async ev => {
        ev.preventDefault();
        const btn = mask.querySelector("button");
        btn.disabled = true;
        try {
          const sel = mask.querySelector("#vaultLib");
          const lid = sel ? sel.value : defId;
          await unlockVault(lid, mask.querySelector("#vaultPwd").value);
          await refreshVaultBadge();
          done(true);
        } catch(err){
          mask.querySelector("#vaultErr").textContent = err.message;
          btn.disabled = false;
        }
      };
    });
  })().finally(() => { _unlockPromise = null; });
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
    : `<span>🔓 保险箱已解锁</span> <a href="#" id="btnVaultLock">锁定</a> ` +
      `<a href="#" id="btnVaultPasswd">修改密码</a>`;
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
  const pwBtn = $("btnVaultPasswd");
  if(pwBtn) pwBtn.onclick = ev => { ev.preventDefault(); changeVaultPasswordDialog(); };
}

/* ===================== V-27：修改保险箱密码（A 档） ===================== */
async function changeVaultPassword(libraryId, oldPwd, newPwd){
  const r = await fetch("/api/vault/password", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({library_id: libraryId || null,
      old_password: oldPwd, new_password: newPwd})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "修改密码失败");
  return d;
}

function changeVaultPasswordDialog(){
  fetchVaultStatus().then(st => {
    if(!st || !st.supported) return;
    const unlocked = (st.libraries || []).filter(l => l.vaulted && !l.locked);
    if(!unlocked.length){ toast("保险箱处于锁定状态，请先解锁"); return; }
    const defId = unlocked[0] && unlocked[0].id;
    const mask = document.createElement("div");
    mask.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:9999;display:flex;align-items:center;justify-content:center";
    const selHtml = unlocked.length > 1
      ? `<div class="field"><label for="cpLib">加密库</label>
           <select id="cpLib" style="width:100%">${unlocked.map(l =>
             `<option value="${escapeHtml(l.id)}"${l.id === defId ? " selected" : ""}>` +
             `${escapeHtml(l.name || l.id)}</option>`).join("")}</select></div>`
      : "";
    mask.innerHTML = `
      <div class="login-card" style="margin:0">
        <div class="login-logo">修改保险箱密码</div>
        <p class="login-tip">只重写 vault.header，不重加密媒体与 B 库（A 档）。</p>
        <form id="cpForm" autocomplete="off">
          ${selHtml}
          <div class="field"><label for="cpOld">旧密码</label>
            <input id="cpOld" type="password" autocomplete="current-password" required autofocus></div>
          <div class="field"><label for="cpNew">新密码（至少 12 位且含 3 类字符）</label>
            <input id="cpNew" type="password" autocomplete="new-password" required></div>
          <div class="field"><label for="cpNew2">再输一遍新密码</label>
            <input id="cpNew2" type="password" autocomplete="new-password" required></div>
          <button class="primary login-submit" type="submit">修改密码</button>
        </form>
        <div class="login-err" id="cpErr"></div>
        <div style="text-align:right;margin-top:8px">
          <button class="ghost" id="cpCancel" style="padding:6px 14px">取消</button></div>
      </div>`;
    document.body.appendChild(mask);
    mask.querySelector("#cpCancel").onclick = () => mask.remove();
    mask.querySelector("#cpForm").onsubmit = async ev => {
      ev.preventDefault();
      const err = mask.querySelector("#cpErr");
      const fail = msg => { err.textContent = msg; err.classList.add("show"); };
      const pOld = mask.querySelector("#cpOld").value;
      const p1 = mask.querySelector("#cpNew").value;
      const p2 = mask.querySelector("#cpNew2").value;
      if(p1.length < 12){ fail("保险箱密码至少 12 位"); return; }
      const classes = [/[a-z]/, /[A-Z]/, /[0-9]/, /[^A-Za-z0-9]/].filter(re => re.test(p1)).length;
      if(classes < 3){ fail("保险箱密码需至少包含 3 类字符（小写/大写/数字/符号）"); return; }
      if(p1 !== p2){ fail("两次输入不一致"); return; }
      const sel = mask.querySelector("#cpLib");
      const lid = sel ? sel.value : defId;
      const btn = mask.querySelector("button[type=submit]");
      btn.disabled = true;
      try{
        const d = await changeVaultPassword(lid, pOld, p1);
        mask.remove();
        alert((d && d.notice) || "密码已修改成功");
      }catch(e){
        fail(e.message);
        btn.disabled = false;
      }
    };
  });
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
      `<a href="#" id="btnLoginPasswd">修改密码</a> · ` +
      `<a href="#" id="btnLogout">退出登录</a>`;
    $("btnLoginPasswd").onclick = ev => { ev.preventDefault(); changeLoginPasswordDialog(); };
    $("btnLogout").onclick = ev => { ev.preventDefault(); logout(); };
  } catch(e){}
}
if(document.readyState === "loading")
  document.addEventListener("DOMContentLoaded", initUserBadge);
else initUserBadge();

/* 修改登录密码（当前账号；改密后其它端的登录会话失效） */
async function changeLoginPassword(oldPwd, newPwd){
  const r = await fetch("/api/auth/password", {method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({old_password: oldPwd, new_password: newPwd})});
  const d = await r.json();
  if(!d.ok) throw new Error(d.error || "修改密码失败");
  return d;
}

function changeLoginPasswordDialog(){
  const mask = document.createElement("div");
  mask.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:9999;display:flex;align-items:center;justify-content:center";
  mask.innerHTML = `
    <div class="login-card" style="margin:0">
      <div class="login-logo">修改登录密码</div>
      <p class="login-tip">修改后其它设备上的登录会话将失效，当前页面保持登录。</p>
      <form id="lpForm" autocomplete="off">
        <div class="field"><label for="lpOld">旧密码</label>
          <input id="lpOld" type="password" autocomplete="current-password" required autofocus></div>
        <div class="field"><label for="lpNew">新密码（至少 8 位）</label>
          <input id="lpNew" type="password" autocomplete="new-password" required></div>
        <div class="field"><label for="lpNew2">再输一遍新密码</label>
          <input id="lpNew2" type="password" autocomplete="new-password" required></div>
        <button class="primary login-submit" type="submit">修改密码</button>
      </form>
      <div class="login-err" id="lpErr"></div>
      <div style="text-align:right;margin-top:8px">
        <button class="ghost" id="lpCancel" style="padding:6px 14px">取消</button></div>
    </div>`;
  document.body.appendChild(mask);
  mask.querySelector("#lpCancel").onclick = () => mask.remove();
  mask.querySelector("#lpForm").onsubmit = async ev => {
    ev.preventDefault();
    const err = mask.querySelector("#lpErr");
    const fail = msg => { err.textContent = msg; err.classList.add("show"); };
    const pOld = mask.querySelector("#lpOld").value;
    const p1 = mask.querySelector("#lpNew").value;
    const p2 = mask.querySelector("#lpNew2").value;
    if(p1.length < 8){ fail("密码至少 8 位"); return; }
    if(new Set(p1).size < 4){ fail("密码过于简单（字符种类太少）"); return; }
    if(p1 !== p2){ fail("两次输入不一致"); return; }
    if(p1 === pOld){ fail("新密码不能与旧密码相同"); return; }
    const btn = mask.querySelector("button[type=submit]");
    btn.disabled = true;
    try{
      await changeLoginPassword(pOld, p1);
      mask.remove();
      toast("登录密码已修改");
    }catch(e){
      fail(e.message);
      btn.disabled = false;
    }
  };
}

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

/* ===================== V-26：播放期 keepalive ===================== */
/* 仅当页面里有正在播放（未暂停）的 video/audio 时，每 25s 报一次心跳，
 * 防止空闲自动锁定把正在看的片子打断；暂停/结束时心跳自然停止。 */
let _kaLast = 0, _kaPlaying = false;
function _anyMediaPlaying(){
  const els = document.querySelectorAll("video,audio");
  for(const el of els){ if(!el.paused && !el.ended && el.readyState > 2) return true; }
  return false;
}
async function _sendKeepalive(){
  const lib = (typeof viewer !== "undefined" && viewer.state && viewer.state.library) || null;
  try{
    await fetch("/api/vault/keepalive", {method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify({library_id: (lib && lib !== "all") ? lib : null})});
  }catch(_e){}
}
function _kaTick(){
  const playing = _anyMediaPlaying();
  _kaPlaying = playing;
  const now = Date.now();
  if(playing && now - _kaLast >= 25000){
    _kaLast = now;
    _sendKeepalive();
  }
}
document.addEventListener("timeupdate", _kaTick, true);
document.addEventListener("play", ()=>{ _kaLast = 0; _kaTick(); }, true);
document.addEventListener("pause", _kaTick, true);
document.addEventListener("ended", _kaTick, true);
window.addEventListener("beforeunload", ()=>{ if(_kaPlaying) _sendKeepalive(); });
setInterval(_kaTick, 15000);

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
  // 加密任务进度随轮询刷新横幅（加密中该库不可浏览，进度条就在这里看）
  const seal = st.seal || {};
  if(seal.status === "running" && $("liveState")){
    const p = seal.progress || {};
    $("liveState").textContent = p.total
      ? `加密中 ${p.done||0}/${p.total}` : (seal.message || "加密中");
    if($("sideLive")) $("sideLive").classList.add("on");
  }  if(seal.status === "running" || window.__sealWasRunning) refreshSealBanner();
  const was = window.__sealWasRunning;
  window.__sealWasRunning = seal.status === "running";
  // 加密刚结束且结束的是当前库：自动重新拉一次列表（此时库已解锁，可直接浏览）
  if(was && seal.status !== "running" && typeof load === "function"
     && typeof viewer !== "undefined" && seal.library_id
     && viewer.state.library === seal.library_id && !window.__sealReloaded){
    window.__sealReloaded = true;
    load();
  }
  if(seal.status === "running") window.__sealReloaded = false;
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
