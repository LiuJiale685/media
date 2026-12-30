/* 冷归档管理页（archive.html 专属）
 * 依赖 app.js 提供的 $ / fmtSize / fmtDate / escapeHtml / toast /
 * fillLibrarySelect / startPolling / renderSidebarLive。
 *
 * 页面职责（方案第六/七/八节）：
 *   - 环境检查：Bandizip 探测、归档密码状态（未设置则就地设置）
 *   - 触发归档（N 个月前）→ 进度
 *   - staging 包清单 → 逐个「确认已上传」
 *   - 归档包总清单 → 整包还原
 *   - restore/ 缓存展示与清理、从包扫描重建
 */

const arc = { libId:"", status:null, poll:null, tags:[], selTags:new Set(),
              restoreJob:null, restoreStatus:undefined, restoreArchiveId:null };

/* ===================== 通用请求 ===================== */
async function postJSON(url, body){
  const r = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json"},
                             body: JSON.stringify(body||{})});
  let d = {};
  try { d = await r.json(); } catch(e) { d = {ok:false, error:"响应解析失败"}; }
  if(!r.ok && !d.error) d.error = `HTTP ${r.status}`;
  return d;
}

/* ===================== 环境与状态渲染 ===================== */
function renderEnv(st){
  const bits = [];
  bits.push(st.bz_available
    ? `<span class="pill ok">Bandizip 就绪</span>`
    : `<span class="pill err">未找到 bz.exe</span>`);
  bits.push(st.password_set
    ? `<span class="pill ok">归档密码已设置</span>`
    : `<span class="pill warn">归档密码未设置</span>`);
  if(!st.bz_available)
    bits.push(`<span class="muted">请安装 Bandizip，或设置环境变量 BZ_EXE 指向 bz.exe；缺失时归档功能不可用</span>`);
  $("envRow").innerHTML = bits.join("");
  $("pwdBox").style.display = st.password_set ? "none" : "";

  const blocked = !st.bz_available || !st.password_set;
  $("btnArchive").disabled = blocked || (st.job && st.job.status === "running");
  $("btnArchive").title = blocked
    ? (st.bz_available ? "请先设置归档密码" : "请先安装 Bandizip")
    : "";
}

function renderArchiveJob(st){
  const job = st.job || {};
  const total = job.total || 0, done = job.done || 0;
  $("arcBar").style.width = total ? Math.round(done*100/total)+"%" : "0%";
  const label = {idle:"空闲", running:"归档中", done:"已完成", error:"出错"}[job.status] || job.status || "空闲";
  let text = label;
  if(job.status === "running" && total) text += ` · ${done}/${total}`;
  if(job.message) text += ` · ${job.message}`;
  if(job.error) text += ` · ${job.error}`;
  $("arcMsg").textContent = text;
  $("btnArchive").disabled = job.status === "running" ||
    !st.bz_available || !st.password_set;
}

function renderStaging(list){
  $("stagingCount").textContent = `${list.length} 个`;
  const tb = $("stagingRows");
  if(!list.length){
    tb.innerHTML = `<tr><td colspan="7" class="empty">暂无待上传包</td></tr>`;
    return;
  }
  tb.innerHTML = list.map(p => `<tr>
    <td style="font-family:ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</td>
    <td>${escapeHtml(p.month || "—")}</td>
    <td>${fmtSize(p.size)}</td>
    <td>${p.file_count || 0}</td>
    <td style="font-family:ui-monospace,monospace;font-size:11px" title="${escapeHtml(p.sha256||"")}">${escapeHtml((p.sha256||"").slice(0,12))}…</td>
    <td><button class="primary" style="padding:4px 10px;font-size:12px;white-space:nowrap"
      data-confirm="${escapeHtml(p.id)}" style="white-space:nowrap">确认已上传</button></td>
    <td></td>
  </tr>`).join("");
  tb.querySelectorAll("[data-confirm]").forEach(btn => {
    btn.onclick = () => confirmUpload(btn.dataset.confirm);
  });
}

const ARCHIVE_STATUS_LABEL = {staging:"待上传", uploaded:"已上传", local:"本地"};

function renderLedgers(list){
  const box = $("ledgerHint");
  if(!list.length){ box.style.display = "none"; box.textContent = ""; return; }
  box.style.display = "";
  box.innerHTML = "账本备份（<b>明文 SQLite 快照</b>，请自行加密后再上传网盘）："
    + list.map(p => `<b>${escapeHtml(p.name)}</b>（${fmtSize(p.size)}）`).join("、");
}

function renderArchives(list){
  $("archivesCount").textContent = `${list.length} 个`;
  const tb = $("archiveRows");
  if(!list.length){
    tb.innerHTML = `<tr><td colspan="8" class="empty">尚未归档</td></tr>`;
    return;
  }
  const job = arc.restoreJob || {};
  const running = job.status === "running";
  if(!running) arc.restoreArchiveId = null;   // 任务结束清掉「发起还原的包」
  const p = job.progress || {};
  const activeId = running ? (p.archive_id || arc.restoreArchiveId) : null;   // 正在还原的包（解析前用发起时的 id）
  const pctText = p.total ? ` ${p.done||0}/${p.total}` : "";
  tb.innerHTML = list.map(p2 => {
    const st = p2.status || "";
    const cls = st === "staging" ? "warn" : (st === "uploaded" ? "ok" : "");
    const isActive = activeId && activeId === p2.id;
    const op = isActive
      ? `<span class="pill warn" title="正在解包">还原中${pctText}</span>`
      : `<button class="ghost" style="padding:4px 10px;font-size:12px;white-space:nowrap"
          data-restore="${escapeHtml(p2.id)}"
          ${running ? `disabled title="已有还原任务在进行"` : ""}>整包还原</button>`;
    return `<tr>
      <td style="font-family:ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(p2.name)}">${escapeHtml(p2.name)}</td>
      <td>${escapeHtml(p2.month || "—")}</td>
      <td>${fmtSize(p2.size)}</td>
      <td>${p2.file_count || 0}</td>
      <td style="font-family:ui-monospace,monospace;font-size:11px" title="${escapeHtml(p2.sha256||"")}">${escapeHtml((p2.sha256||"").slice(0,12))}…</td>
      <td><span class="pill ${cls}">${ARCHIVE_STATUS_LABEL[st] || st || "—"}</span></td>
      <td>${op}</td>
      <td></td>
    </tr>`;
  }).join("");
  tb.querySelectorAll("[data-restore]").forEach(btn => {
    btn.onclick = () => restorePackage(btn.dataset.restore);
  });
}

function renderCache(st){
  const list = st.restore_cache || [];
  $("restoreDir").textContent = st.restore_dir || "—";
  $("cacheRow").innerHTML = list.length
    ? list.map(p => `<span>${escapeHtml(p.name)} <b>${fmtSize(p.size)}</b></span>`).join("")
      + `<span>合计 <b>${fmtSize(list.reduce((a,b)=>a+(b.size||0),0))}</b></span>`
    : `<span>无缓存包</span>`;
  $("btnClearCache").disabled = !list.length;
}

/* ===================== 操作 ===================== */
function loadStatus(){
  return (async () => {
    const r = await fetch(`/api/archive/status?library=${encodeURIComponent(arc.libId)}`);
    const d = await r.json();
    if(!d.ok) return;
    arc.status = d;
    renderEnv(d);
    renderArchiveJob(d);
    renderStaging(d.staging || []);
    renderLedgers(d.ledger_backups || []);
    renderRestoreJob(d.restore_job);   // 先更新还原状态，供包清单渲染「还原中」标志
    renderDarkThumb(d.dark_thumbs);
    renderThumbRepair(d.thumb_repair);
    renderOrphan(d.thumb_orphan);
    renderArchives(d.archives || []);
    renderCache(d);
  })();
}

/* ===================== 标签归档 ===================== */
function renderArchTags(){
  const box = $("arcTags");
  if(!arc.tags.length){
    box.innerHTML = `<span class="muted" style="font-size:12px">库内暂无标签</span>`;
    return;
  }
  box.innerHTML = arc.tags.map(t => {
    const on = arc.selTags.has(t.tag) ? "on" : "";
    return `<button class="chip ${on}" data-tag="${escapeHtml(t.tag)}">`
      + `${escapeHtml(t.tag)}<span class="n">${t.count || 0}</span></button>`;
  }).join("");
  box.querySelectorAll("[data-tag]").forEach(btn => {
    btn.onclick = () => {
      const tg = btn.dataset.tag;
      if(arc.selTags.has(tg)) arc.selTags.delete(tg); else arc.selTags.add(tg);
      btn.classList.toggle("on");
    };
  });
}

async function loadArchTags(){
  const r = await fetch(`/api/tags?library=${encodeURIComponent(arc.libId)}`);
  const d = await r.json();
  if(!d.ok) return;
  arc.tags = (d.tags || []).filter(t => t.tag);
  for(const tg of [...arc.selTags]) {  // 丢弃已不存在的旧选择
    if(!arc.tags.some(t => t.tag === tg)) arc.selTags.delete(tg);
  }
  renderArchTags();
}

function applyArchiveMode(){
  const byTags = $("arcMode").value === "tags";
  $("monthsField").style.display = byTags ? "none" : "";
  $("tagsField").style.display = byTags ? "" : "none";
  if(byTags) loadArchTags();
}

function renderRestoreJob(job){
  const st = job && job.status ? job.status : "idle";
  const prev = arc.restoreStatus;
  arc.restoreStatus = st;
  arc.restoreJob = job || null;
  if(st === "idle") return;
  const p = job.progress || {};
  if(st === "running"){
    const bar = $("arcBar");
    if(bar && p.total) bar.style.width = Math.round((p.done||0)*100/p.total)+"%";
    $("arcMsg").textContent = `还原中 · ${job.message || "准备中…"}`;
  } else if(st === "error"){
    if(prev !== "error") toast("还原失败：" + (job.error || "未知错误"), 6000);
  } else if(st === "done"){
    $("arcMsg").textContent = job.message || "还原完成";
    if(prev === "running"){  // 只在「进行中 → 完成」这一次弹出提示，避免常驻
      const s = job.summary || {};
      const del = (s.deleted_packages || []).length;
      toast(`还原完成：${s.files || 0} 个文件` + (del ? `，已删除 ${del} 个源包` : ""), 3000);
    }
  }
}

async function startArchive(){
  const body = {library_id: arc.libId};
  let confirmMsg;
  if($("arcMode").value === "tags"){
    const tags = [...arc.selTags];
    if(!tags.length){ toast("请至少选择一个标签", 3000); return; }
    body.tags = tags;
    confirmMsg = `将把命中任一标签（${tags.join("、")}）的本地原文件打包到 archives/，并从本地删除。\n\n`
      + `标签模式忽略「N 个月前」时间条件。缩略图与账本会保留，浏览页照常可用；`
      + `包需要你手动上传网盘后再回来「确认已上传」。\n\n继续？`;
  } else {
    const months = parseInt($("months").value, 10) || 3;
    body.months = months;
    confirmMsg = `将把 ${months} 个月前、本地已有的原文件打包到 archives/，并从本地删除。\n\n`
      + `缩略图与账本会保留，浏览页照常可用；包需要你手动上传网盘后再回来「确认已上传」。\n\n继续？`;
  }
  if(!confirm(confirmMsg)) return;
  $("btnArchive").disabled = true;
  const d = await postJSON("/api/archive/start", body);
  if(!d.ok){ toast(d.error || "启动失败", 6000); $("btnArchive").disabled = false; return; }
  toast("归档已启动", 2500);
}

async function confirmUpload(archiveId){
  const p = (arc.status.staging || []).find(x => x.id === archiveId) || {};
  const msg = `确认归档包已上传到网盘？\n\n`
    + `包名：${p.name || archiveId}\n`
    + `大小：${fmtSize(p.size)}\n`
    + `文件数：${p.file_count || 0}\n`
    + `SHA256：${(p.sha256 || "").slice(0, 16)}…\n\n`
    + `确认后本地 staging 里的包文件会被删除（这是单副本窗口期的结束）。\n`
    + `如果你还没上传，请先取消。`;
  if(!confirm(msg)) return;
  const d = await postJSON("/api/archive/confirm",
                           {library_id: arc.libId, archive_id: archiveId});
  if(!d.ok){ toast(d.error || "确认失败", 6000); return; }
  if((d.missing || []).length) toast("已记账，但 staging 中缺少：" + d.missing.join(", "), 5000);
  else toast("已确认上传，staging 已清理", 3000);
  loadStatus();
}

async function restorePackage(archiveId){
  arc.restoreArchiveId = archiveId;   // 先记下目标包，解包前也能显示「还原中」
  const deleteSource = $("deleteSource") ? $("deleteSource").checked : true;
  const d = await postJSON("/api/restore/start",
                           {library_id: arc.libId, archive_id: archiveId,
                            delete_source: deleteSource});
  if(!d.ok){
    arc.restoreArchiveId = null;
    if(d.need_download){
      const list = (d.need_download || []).join("\n");
      alert(`缺少归档包，请先从网盘下载并放入 restore/ 目录：\n\n${list}\n\n目录：${d.restore_dir || ""}\n\n放好后再次点击「整包还原」。`);
    } else {
      toast(d.error || "还原请求失败", 6000);
    }
    return;
  }
  toast("还原已启动", 2500);
  loadStatus();
}

async function exportLedger(){
  const btn = $("btnExportLedger");
  btn.disabled = true;
  try {
    const d = await postJSON("/api/ledger/export", {library_id: arc.libId});
    if(!d.ok){ toast(d.error || "导出失败", 6000); return; }
    toast(`账本已导出：${d.name}（${fmtSize(d.size)}）。注意：账本包为明文，请自行加密后再上传网盘`, 6000);
    loadStatus();
  } finally {
    btn.disabled = false;
  }
}

async function clearCache(){
  if(!confirm("清空 restore/ 里的还原缓存包？\n\n包在网盘上仍然存在，需要时可重新下载；清空只释放本地空间。"))
    return;
  const d = await postJSON("/api/restore/clear", {library_id: arc.libId});
  if(!d.ok){ toast(d.error || "清理失败", 6000); return; }
  toast(`已清理 ${(d.deleted || []).length} 个文件，释放 ${fmtSize(d.freed)}`, 3500);
  loadStatus();
}

async function rebuild(){
  const zip = $("rebuildZip").value.trim();
  if(!zip){ toast("请填写归档包的完整路径", 3000); return; }
  if(!confirm("从该包的 manifest 重建索引记录？\n\n已存在的记录不会覆盖；用于账本丢失时的兜底恢复。"))
    return;
  const d = await postJSON("/api/restore/rebuild", {library_id: arc.libId, zip});
  if(!d.ok){ toast(d.error || "重建失败", 8000); return; }
  toast(`重建完成：包 ${d.archive_id}，新增 ${d.files_added} 条记录（共 ${d.file_count} 个文件）`, 6000);
  loadStatus();
}

async function savePassword(){
  const p1 = $("pwdNew").value, p2 = $("pwdNew2").value;
  if(p1.length < 6){ toast("密码至少 6 个字符", 3000); return; }
  if(p1 !== p2){ toast("两次输入不一致", 3000); return; }
  if(!confirm("确认设置归档密码？\n\n密码只存在本机 config.json，系统无法找回。"
      + "一旦丢失，云端归档包将永久无法解密——请现在就记录到密码管理器或纸质备份。"))
    return;
  const d = await postJSON("/api/archive/password", {password: p1, confirm_risk: true});
  if(!d.ok){ toast(d.error || "设置失败", 8000); return; }
  $("pwdNew").value = ""; $("pwdNew2").value = "";
  toast("归档密码已保存", 3000);
  loadStatus();
}

/* ===================== 重抽纯色缩略图 ===================== */
function renderDarkThumb(job){
  job = job || {};
  const p = job.progress || {};
  const running = job.status === "running";
  $("darkBar").style.width = (running && p.total)
    ? Math.round((p.done||0)*100/p.total)+"%" : "0%";
  const label = {idle:"空闲", running:"重抽中", done:"已完成", error:"出错"}[job.status] || job.status || "空闲";
  let text = label;
  if(running && p.total) text += ` · ${p.done||0}/${p.total}`;
  if(job.message) text += ` · ${job.message}`;
  if(job.error) text += ` · ${job.error}`;
  $("darkMsg").textContent = text;
  $("btnDarkScan").disabled = running;

  const s = job.summary;
  if(s && !running){
    $("darkResult").innerHTML =
      `<span>检查 <b>${s.checked||0}</b></span>`
      + `<span>纯色 <b>${s.solid||0}</b>（暗 ${s.dark||0} / 亮 ${s.bright||0}）</span>`
      + `<span>修好 <b>${s.fixed||0}</b></span>`
      + `<span>无本地源 <b>${s.no_source||0}</b></span>`;
    const cache = `（本轮判色 ${s.judged||0} 条，复用上次结论 ${s.skipped_cached||0} 条）`;
    $("darkHint").textContent = s.ffmpeg === false
      ? "未检测到 ffmpeg，重抽纯色不可用。"
      : (s.solid ? `建议重跑一次视觉判重以刷新分组（见媒体浏览页的视觉判重）。${cache}` : cache);
  }else{
    $("darkResult").innerHTML = "";
    if(!running) $("darkHint").textContent = "";
  }
}

async function startDarkScan(){
  $("btnDarkScan").disabled = true;
  const d = await postJSON("/api/thumbs/dark/scan", {
    library_id: arc.libId,
    since: $("darkSince").value || null,
    until: $("darkUntil").value || null,
  });
  if(!d.ok){
    toast(d.error || "启动失败", 6000);
    $("btnDarkScan").disabled = false;
    return;
  }
  toast("重抽纯色已启动", 2500);
  loadStatus();
}

/* ===================== 补缺失缩略图 ===================== */
function renderThumbRepair(job){
  job = job || {};
  const p = job.progress || {};
  const running = job.status === "running";
  $("repairBar").style.width = (running && p.total)
    ? Math.round((p.done||0)*100/p.total)+"%" : "0%";
  const label = {idle:"空闲", running:"补图中", done:"已完成", error:"出错"}[job.status] || job.status || "空闲";
  let text = label;
  if(running && p.total) text += ` · ${p.done||0}/${p.total}`;
  if(job.message) text += ` · ${job.message}`;
  if(job.error) text += ` · ${job.error}`;
  $("repairMsg").textContent = text;
  $("btnRepairThumb").disabled = running;

  const s = job.summary;
  if(s && !running){
    $("repairResult").innerHTML =
      `<span>待补 <b>${s.checked||0}</b></span>`
      + `<span>成功 <b>${s.ok||0}</b></span>`
      + `<span>失败 <b>${s.failed||0}</b></span>`
      + `<span>原文件缺失 <b>${s.file_missing||0}</b></span>`;
    $("repairHint").textContent = (!s.ffmpeg && !s.pillow && !s.pdf)
      ? "未检测到 ffmpeg、Pillow 与 PDF 渲染后端，补图不可用。"
      : (s.failed ? "失败的条目已记 missing，可再次点击重试；确认损坏的文件需从来源重新获取。" : "");
  }else{
    $("repairResult").innerHTML = "";
    if(!running) $("repairHint").textContent = "";
  }
}

async function startThumbRepair(){
  $("btnRepairThumb").disabled = true;
  const d = await postJSON("/api/thumbs/repair/scan", {library_id: arc.libId});
  if(!d.ok){
    toast(d.error || "启动失败", 6000);
    $("btnRepairThumb").disabled = false;
    return;
  }
  toast("补缩略图任务已启动", 2500);
  loadStatus();
}

/* ===================== 冗余缩略图 ===================== */
function renderOrphan(job){
  job = job || {};
  const p = job.progress || {};
  const running = job.status === "running";
  const bar = $("orphanBar");
  if(bar) bar.style.width = (running && p.total)
    ? Math.round((p.done||0)*100/p.total)+"%" : "0%";
  const label = {idle:"空闲", running:"清理中", done:"已完成", error:"出错"}[job.status] || job.status || "空闲";
  let text = label;
  if(running && p.total) text += ` · ${p.done||0}/${p.total}`;
  if(job.message) text += ` · ${job.message}`;
  if(job.error) text += ` · ${job.error}`;
  $("orphanMsg").textContent = text;
  $("btnOrphanPurge").disabled = running;

  const s = job.summary;
  if(s && !running){
    $("orphanResult").innerHTML =
      `<span>清理 <b>${s.moved||0}</b> 个</span>`
      + `<span>${fmtSize(s.bytes||0)}</span>`;
    const failed = (s.failed || []).length;
    $("orphanHint").textContent = failed
      ? `${failed} 个移动失败（可能被占用），可再次点击重试。`
      : (s.moved ? "已移入回收站，可从系统回收站恢复。" : "");
  }else{
    $("orphanResult").innerHTML = "";
    if(!running) $("orphanHint").textContent = "";
  }
}

async function startOrphanPurge(){
  $("btnOrphanPurge").disabled = true;
  const s = await postJSON("/api/thumbs/orphan/scan", {library_id: arc.libId});
  if(!s.ok){
    toast(s.error || "检查失败", 6000);
    $("btnOrphanPurge").disabled = false;
    return;
  }
  if(!s.count){
    toast("没有可清理的冗余缩略图", 4000);
    $("btnOrphanPurge").disabled = false;
    return;
  }
  const mb = (s.bytes/1048576).toFixed(1);
  if(!confirm(`将把 ${s.count} 个冗余缩略图（${mb} MB）移入回收站，不影响任何现存内容。继续？`)){
    $("btnOrphanPurge").disabled = false;
    return;
  }
  const d = await postJSON("/api/thumbs/orphan/purge", {library_id: arc.libId});
  if(!d.ok){
    toast(d.error || "启动失败", 6000);
    $("btnOrphanPurge").disabled = false;
    return;
  }
  toast("清理冗余缩略图已启动", 2500);
  loadStatus();
}

/* ===================== 初始化 ===================== */
$("btnArchive").onclick = startArchive;
$("btnSetPwd").onclick = savePassword;
$("btnExportLedger").onclick = exportLedger;
$("btnClearCache").onclick = clearCache;
$("btnRebuild").onclick = rebuild;
$("arcMode").onchange = applyArchiveMode;
$("btnDarkScan").onclick = startDarkScan;
$("btnRepairThumb").onclick = startThumbRepair;
$("btnOrphanPurge").onclick = startOrphanPurge;

fillLibrarySelect($("libSelect"), {
  onChange: v => { arc.libId = v; arc.selTags.clear(); loadStatus(); applyArchiveMode(); }
}).then(({active}) => {
  arc.libId = $("libSelect").value || active;
  loadStatus();
  applyArchiveMode();
  startPolling(st => { renderSidebarLive(st); loadStatus(); }, 1500);
});
