/* 收藏媒体库 —— 沉浸看图页（photo.html）。
 * 依赖 app-common.js（$ / KIND_LABEL / fmtSize / fmtDate / fmtDuration / escapeHtml / toast）。
 * 依赖 app-media.js（fillLibrarySelect / startPolling / renderSidebarLive 不在此页使用）。
 *
 * 设计要点：
 *  - 一屏一张，scroll-snap 纵向吸附，上下即切换；同组保持连续。
 *  - 分页拉取（每页 60），接近末尾自动续拉；幻灯片内容按可视范围懒构建。
 *  - 图片支持滚轮 / 按钮 / 双击缩放与拖拽平移，切图自动复位。
 *  - 收藏与打标复用现有 /api/collections/update、/api/tags 接口。
 */
const PER_PAGE = 60;
const FAV_COLLECTION = "看图收藏";   // 看图页「收藏」按钮落盘的固定收藏夹

const S = {
  library: "", kind: "", tag: "", order: "seq", q: "",
  items: [], page: 0, pages: 0, total: 0, hasMore: false, loading: false,
  groups: [], idx: -1, zoom: 1, tx: 0, ty: 0,
  collections: [], stripFor: "", sideOpen: true, slideEls: [], playingEl: -1, gen: 0,
};

const stage = $("stage"), strip = $("strip"), side = $("side");

function say(msg, ms){
  const el = $("toast");
  el.textContent = msg; el.classList.add("show");
  clearTimeout(say._t);
  say._t = setTimeout(()=>el.classList.remove("show"), ms || 1900);
}

/* ---------------- 数据加载 ---------------- */

function queryOf(page){
  const p = new URLSearchParams({
    page, per: PER_PAGE, library: S.library,
    kind: S.kind, tag: S.tag, q: S.q, sort: "desc",
    include_hidden: "0",
  });
  return p;
}

/* 按组打乱：顺序模式下组内本来就连续，随机时只挪组的位置 */
function shuffleGroups(items){
  const groups = [], order = [];
  items.forEach(it=>{
    const k = it.grouped_id ? "g:" + it.grouped_id : "m:" + it.msg_id + ":" + it.library_id;
    const last = groups[groups.length - 1];
    if(last && last.key === k) last.rows.push(it);
    else { groups.push({key: k, rows: [it]}); order.push(groups.length - 1); }
  });
  for(let i = order.length - 1; i > 0; i--){
    const j = Math.floor(Math.random() * (i + 1));
    [order[i], order[j]] = [order[j], order[i]];
  }
  const out = [];
  order.forEach(i=>out.push(...groups[i].rows));
  return out;
}

async function loadPage(first){
  const gen = S.gen;
  if(S.loading && !first) return;          // 正在加载时，增量请求直接丢弃，避免重复拉同一页
  if(S.loading && first){
    // 只有重载才等上一次结束（等完再判断条件是否已变）
    while(S.loading) await new Promise(res=>setTimeout(res, 40));
  }
  if(gen !== S.gen) return;
  S.loading = true;
  try{
    const r = await fetch("/api/files?" + queryOf(first ? 1 : S.page + 1));
    const d = await r.json();
    if(gen !== S.gen) return;
    if(!d.ok){ say(d.error || "加载失败"); return; }
    let items = d.items || [];
    if(S.order === "rand" && items.length) items = shuffleGroups(items);
    S.page = d.page; S.pages = d.pages; S.total = d.total;
    S.hasMore = S.page < S.pages;
    if(first){
      S.items = items;
      S.idx = -1;
      stage.innerHTML = "";
      S.slideEls = [];
    } else {
      S.items = S.items.concat(items);
    }
    appendSlides(items.length, first ? 0 : S.items.length - items.length);
    rebuildGroups();
    updateCount();
    if(first){
      if(!S.items.length){ $("empty").style.display = ""; strip.style.display = "none"; }
      else goTo(0, false);
    }
  } finally {
    S.loading = false;
  }
}

/* ---------------- 幻灯片 ---------------- */

function appendSlides(count, offset){
  const frag = document.createDocumentFragment();
  for(let i = 0; i < count; i++){
    const el = document.createElement("div");
    el.className = "pslide";
    el.dataset.i = String(offset + i);
    el.innerHTML = '<div class="pstage"></div>';
    frag.appendChild(el);
    S.slideEls.push(el);
    io.observe(el);
  }
  stage.appendChild(frag);
}

function rebuildGroups(){
  S.groups = [];
  S.items.forEach((it, i)=>{
    const k = it.grouped_id ? "g:" + it.grouped_id : "m:" + it.msg_id + ":" + it.library_id;
    const last = S.groups[S.groups.length - 1];
    if(last && last.key === k) last.ids.push(i);
    else S.groups.push({key: k, ids: [i]});
  });
}

function groupOf(i){
  return S.groups.findIndex(g=>g.ids.includes(i));
}

function isPicture(it){
  return it.kind === "photo" || it.kind === "sticker";
}

function slideContent(it){
  const broken = it.kind !== "text" && it.exists === false;
  const cold = it.state === "cold" || it.state === "restoring";
  if(cold || broken){
    const pic = it.thumb ? `<img src="${it.thumb}" alt="">` : "";
    const why = it.state === "restoring" ? "正在从归档包还原…"
      : cold ? "原文件已归档到网盘，这里只有缩略图"
      : "本地文件缺失，这里只有缩略图";
    return `<div class="pnote">${pic ? `<img src="${it.thumb}" style="max-width:70vw;max-height:60vh;object-fit:contain;opacity:.7">` : ""}
      <div>${escapeHtml(why)}</div>
      ${it.msg_id ? `<button type="button" class="ghost" data-restore="${it.msg_id}" style="padding:7px 16px">还原原文件</button>` : ""}
    </div>`;
  }
  if(it.kind === "video" || it.kind === "animation"){
    const poster = it.thumb ? ` poster="${it.thumb}"` : "";
    return `<video src="${it.url}"${poster} controls playsinline preload="metadata" muted loop></video>`;
  }
  if(isPicture(it)) return `<img src="${it.url}" alt="">`;
  if(it.kind === "text") return `<div class="pnote" style="max-width:760px;padding:0 24px;line-height:1.9;color:#cfd8e6;white-space:pre-wrap">${escapeHtml(it.caption || "（空文本）")}</div>`;
  if(it.kind === "audio" || it.kind === "voice")
    return `<div class="pnote"><audio src="${it.url}" controls style="width:min(560px,80vw)"></audio></div>`;
  return `<div class="pnote">该类型无法直接预览
    <a href="${it.url}" target="_blank" style="color:#7cabff">下载查看</a></div>`;
}

/* 只为可视区附近的幻灯片构建内容，避免几百张图同时解码 */
const io = new IntersectionObserver(entries=>{
  entries.forEach(e=>{
    if(!e.isIntersecting) return;
    const el = e.target, i = +el.dataset.i, it = S.items[i];
    if(!it) return;
    const box = el.querySelector(".pstage");
    if(box.dataset.built !== "1"){
      box.innerHTML = slideContent(it);
      box.dataset.built = "1";
    }
  });
}, {root: stage, rootMargin: "150% 0px"});

function mountObserver(el){ io.observe(el); }

/* ---------------- 切换与定位 ---------------- */

function slideHeight(){ return stage.clientHeight || window.innerHeight; }

function goTo(i, smooth){
  if(i < 0 || i >= S.items.length) return;
  S.idx = i;
  S.suppressScroll = true;      // 程序化滚动期间忽略 scroll 推导，避免中途页触发整屏重绘
  stage.scrollTo({top: i * slideHeight(), behavior: smooth === false ? "auto" : "smooth"});
  renderCurrent();
  clearTimeout(goTo._t);
  goTo._t = setTimeout(()=>{ S.suppressScroll = false; }, smooth === false ? 60 : 420);
}

async function step(delta){
  const next = S.idx + delta;
  if(next < 0) return;
  if(next >= S.items.length){
    if(!S.hasMore){ say("已经是最后一张"); return; }
    while(S.loading) await new Promise(res=>setTimeout(res, 40));
    await loadPage(false);
    if(next >= S.items.length){ say("已经是最后一张"); return; }
  }
  goTo(next);
}

async function stepGroup(delta){
  if(S.idx < 0) return;
  const gi = groupOf(S.idx);
  let target = gi + delta;
  if(target >= S.groups.length){
    if(!S.hasMore){
      // 已在最后一组：PgDn 退化为「跳到本组最后一张」
      const last = S.groups[gi].ids[S.groups[gi].ids.length - 1];
      if(S.idx !== last){ goTo(last); return; }
      say("已经是最后一组"); return;
    }
    while(S.loading) await new Promise(res=>setTimeout(res, 40));
    await loadPage(false);
    rebuildGroups();
    if(target >= S.groups.length){ say("已经是最后一组"); return; }
  }
  if(target < 0){
    // 已在第一组：PgUp 退化为「回到本组第一张」
    const first = S.groups[0].ids[0];
    if(S.idx !== first){ goTo(first); return; }
    say("已经是第一组"); return;
  }
  goTo(S.groups[target].ids[0]);
}

function updateCount(){
  $("cnt").textContent = S.total ? `${S.idx + 1} / ${S.total}` : "";
}

/* ---------------- 当前项 UI ---------------- */

function renderCurrent(){
  const it = S.items[S.idx];
  updateCount();
  $("btnPrev").disabled = S.idx <= 0;
  $("btnNext").disabled = S.idx >= S.items.length - 1 && !S.hasMore;
  $("btnPrevG").disabled = groupOf(S.idx) <= 0;
  if(!it){
    $("empty").style.display = "";
    strip.style.display = "none";
    return;
  }
  $("empty").style.display = "none";
  // 视频：只播当前项，其余暂停（只处理上一个，避免随页数线性遍历）
  if(S.playingEl && S.playingEl !== S.idx){
    const pv = S.slideEls[S.playingEl] && S.slideEls[S.playingEl].querySelector("video");
    if(pv && !pv.paused) pv.pause();
  }
  const cv = S.slideEls[S.idx] && S.slideEls[S.idx].querySelector("video");
  if(cv){ cv.play().catch(()=>{}); S.playingEl = S.idx; } else S.playingEl = -1;
  // 组内缩略图条
  const gi = groupOf(S.idx);
  const g = S.groups[gi];
  if(g && g.ids.length > 1) renderStrip(g);
  else { strip.style.display = "none"; S.stripFor = ""; }
  renderSide(it);
  renderFav(it);
  resetZoom();
  S.slideEls[S.idx] && mountObserver(S.slideEls[S.idx]);
}

function renderStrip(g){
  const key = g.key + "@" + g.ids.length;
  if(S.stripFor === key) { markStrip(g); return; }
  S.stripFor = key;
  strip.style.display = "";
  strip.innerHTML = g.ids.map((i, n)=>{
    const m = S.items[i];
    const thumb = m.thumb || (isPicture(m) && m.exists !== false ? m.url : "");
    return `<div class="ps${i === S.idx ? " on" : ""}" data-i="${i}" title="${escapeHtml(m.name || "")}">
      ${thumb ? `<img loading="lazy" src="${thumb}" alt="">` : `<div style="font-size:10px;color:#8b97a8;display:flex;height:100%;align-items:center;justify-content:center">${KIND_LABEL[m.kind] || ""}</div>`}
      <span class="pn">${n + 1}</span></div>`;
  }).join("");
  markStrip(g);
}

function markStrip(g){
  [...strip.children].forEach(el=>{
    const on = +el.dataset.i === S.idx;
    el.classList.toggle("on", on);
    if(on){
      // 只用 strip 自身的横向滚动，绝不能 scrollIntoView（会连带滚动舞台跳到别的页）
      const target = el.offsetLeft - (strip.clientWidth - el.offsetWidth) / 2;
      strip.scrollTo({left: Math.max(0, target), behavior: "smooth"});
    }
  });
}

/* ---------------- 缩放 / 拖拽 ---------------- */

function currentImg(){
  const el = S.slideEls[S.idx];
  return el ? el.querySelector("img") : null;
}

function applyZoom(){
  const el = S.slideEls[S.idx];
  const img = currentImg();
  $("zoomv").textContent = Math.round(S.zoom * 100) + "%";
  if(!el) return;
  el.classList.toggle("zoomed", S.zoom > 1);
  if(!img) return;
  if(S.zoom <= 1){
    img.style.transform = "";
    S.tx = S.ty = 0;
  } else {
    img.style.transform = `translate(${S.tx}px, ${S.ty}px) scale(${S.zoom})`;
  }
}

function setZoom(z){
  S.zoom = Math.min(6, Math.max(1, z));
  if(S.zoom === 1){ S.tx = S.ty = 0; }
  applyZoom();
}

function resetZoom(){ S.zoom = 1; S.tx = S.ty = 0; applyZoom(); }

function zoomAt(delta, cx, cy){
  const before = S.zoom;
  const next = Math.min(6, Math.max(1, before * (delta > 0 ? 1.18 : 1 / 1.18)));
  if(next === before) return;
  // 以指针位置为中心缩放
  const rect = stage.getBoundingClientRect();
  const px = cx - rect.left - rect.width / 2;
  const py = cy - rect.top - rect.height / 2;
  const k = next / before;
  S.tx = px - (px - S.tx) * k;
  S.ty = py - (py - S.ty) * k;
  S.zoom = next;
  if(S.zoom === 1){ S.tx = S.ty = 0; }
  applyZoom();
}

/* 缩放态下把图片限制在可视区内，避免拖丢 */
function clampPan(){
  const img = currentImg();
  if(!img) return;
  const r = img.getBoundingClientRect();
  const w = stage.clientWidth, h = stage.clientHeight;
  const maxX = Math.max(0, (r.width - w) / 2 + 40);
  const maxY = Math.max(0, (r.height - h) / 2 + 40);
  S.tx = Math.min(maxX, Math.max(-maxX, S.tx));
  S.ty = Math.min(maxY, Math.max(-maxY, S.ty));
}

stage.addEventListener("wheel", e=>{
  if(e.ctrlKey || S.zoom > 1){
    e.preventDefault();
    zoomAt(-e.deltaY, e.clientX, e.clientY);
    if(S.zoom > 1){ clampPan(); applyZoom(); }
  }
}, {passive: false});

stage.addEventListener("dblclick", e=>{
  if(!currentImg()) return;
  if(S.zoom > 1) resetZoom();
  else { S.zoom = 2; S.tx = 0; S.ty = 0; applyZoom(); }
});

let dragFrom = null;
stage.addEventListener("pointerdown", e=>{
  if(S.zoom <= 1 || e.button !== 0) return;
  dragFrom = {x: e.clientX, y: e.clientY, tx: S.tx, ty: S.ty};
  S.slideEls[S.idx].classList.add("dragging");
});
stage.addEventListener("pointermove", e=>{
  if(!dragFrom) return;
  S.tx = dragFrom.tx + (e.clientX - dragFrom.x);
  S.ty = dragFrom.ty + (e.clientY - dragFrom.y);
  clampPan(); applyZoom();
});
stage.addEventListener("pointerup", ()=>{
  if(!dragFrom) return;
  dragFrom = null;
  S.slideEls[S.idx] && S.slideEls[S.idx].classList.remove("dragging");
});

/* ---------------- 信息面板 ---------------- */

function collsOf(it){
  // 聚合视图下 S.collections 含多个库的同名 id，按库过滤，避免误操作别的库的收藏夹
  const ids = it.collection_ids || [];
  const map = new Map((S.collections || [])
    .filter(c=>!c.library_id || c.library_id === it.library_id)
    .map(c=>[c.id, c.name]));
  return ids.filter(id=>map.has(id)).map(id=>({id, name: map.get(id)}));
}

function renderSide(it){
  if(!it) return;
  const tags = (it.tags || []);
  const colls = collsOf(it);
  const dims = it.width && it.height ? `${it.width} × ${it.height}` : "—";
  side.innerHTML = `
    <h3>${escapeHtml(it.name || "(无文件名)")}</h3>
    <dl>
      <dt>类型</dt><dd>${KIND_LABEL[it.kind] || it.kind}</dd>
      <dt>媒体库</dt><dd>${escapeHtml(it.library_name || "—")}</dd>
      <dt>大小</dt><dd>${fmtSize(it.size)}</dd>
      <dt>分辨率</dt><dd class="mono">${dims}</dd>
      ${it.duration ? `<dt>时长</dt><dd>${fmtDuration(it.duration)}</dd>` : ""}
      <dt>时间</dt><dd>${fmtDate(it.date)}</dd>
      <dt>收藏夹</dt><dd>${colls.length ? colls.map(c=>escapeHtml(c.name)).join("、") : '<span style="color:#6f7c8d">未收藏</span>'}</dd>
      <dt>消息</dt><dd class="mono">${it.msg_id}</dd>
      ${it.grouped_id ? `<dt>相册组</dt><dd class="mono">${escapeHtml(String(it.grouped_id))}</dd>` : ""}
    </dl>
    ${it.caption ? `<div class="sec"><div class="sec-t">描述</div>
      <div style="color:#aab6c6">${escapeHtml(it.caption)}</div></div>` : ""}
    <div class="sec">
      <div class="sec-t">标签（当前文件）</div>
      <div class="tagline" data-tags>${tags.length
        ? tags.map(t=>`<span class="tag">${escapeHtml(t)}<span class="x" data-rm="${escapeHtml(t)}">×</span></span>`).join("")
        : '<span style="color:#6f7c8d">暂无标签</span>'}</div>
      <div class="tagedit">
        <input id="tagInput" placeholder="加标签，逗号/空格分隔">
        <button type="button" id="tagAdd">添加</button>
      </div>
      <div class="rowbtn">
        <button type="button" data-taggroup="1">给本组打同样标签</button>
      </div>
    </div>
    <div class="sec">
      <div class="sec-t">路径</div>
      <div class="mono" style="font-size:11.5px;color:#8b97a8;word-break:break-all">${escapeHtml(it.path)}</div>
    </div>`;
}

/* ---------------- 收藏 / 打标 ---------------- */

async function loadCollections(){
  const r = await fetch("/api/collections?library=" + encodeURIComponent(S.library));
  const d = await r.json();
  S.collections = d.ok ? (d.collections || []) : [];
}

async function ensureDefaultCollection(libId){
  const lib = libId || S.library;
  if(!lib || lib === "all"){
    say("聚合视图下无法归属收藏夹，请先在顶部选一个具体媒体库");
    return null;
  }
  let c = (S.collections || []).find(x=>x.name === FAV_COLLECTION && x.library_id === lib);
  if(c) return c;
  const r = await fetch("/api/collections/create", {method: "POST",
    body: JSON.stringify({library: lib, name: FAV_COLLECTION})});
  const d = await r.json();
  if(!d.ok){ say(d.error || "创建收藏夹失败"); return null; }
  if(lib === S.library) await loadCollections();
  return d.collection;
}

function renderFav(it){
  const favs = collsOf(it).filter(c=>c.name === FAV_COLLECTION);
  const b = $("btnFav");
  b.textContent = favs.length ? "♥" : "♡";
  b.classList.toggle("on", favs.length > 0);
  b.title = favs.length ? `取消「${FAV_COLLECTION}」收藏（L）` : `收藏到「${FAV_COLLECTION}」（L）`;
}

async function toggleFav(){
  const it = S.items[S.idx];
  if(!it) return;
  const favs = collsOf(it).filter(c=>c.name === FAV_COLLECTION);
  if(favs.length){
    const r = await fetch("/api/collections/update", {method: "POST",
      body: JSON.stringify({targets: [{library_id: it.library_id, sha256: it.sha256}],
                            add: [], remove: favs.map(c=>c.id)})});
    const d = await r.json();
    if(!d.ok){ say(d.error || "操作失败"); return; }
    const drop = new Set(favs.map(c=>c.id));
    it.collection_ids = (it.collection_ids || []).filter(id=>!drop.has(id));
    say("已取消收藏");
  } else {
    const c = await ensureDefaultCollection(it.library_id);
    if(!c) return;
    const r = await fetch("/api/collections/update", {method: "POST",
      body: JSON.stringify({targets: [{library_id: it.library_id, sha256: it.sha256}],
                            add: [c.id], remove: []})});
    const d = await r.json();
    if(!d.ok){ say(d.error || "操作失败"); return; }
    it.collection_ids = [...(it.collection_ids || []), c.id];
    say(`已收藏到「${FAV_COLLECTION}」`);
  }
  renderFav(it);
  renderSide(it);
}

function parseTags(text){
  return [...new Set(String(text || "").split(/[,，;；\s]+/)
    .map(x=>x.replace(/^[#＃]+/, "").trim()).filter(x=>x && !x.split("/").some(s=>!s.trim())))];
}

async function postTags(items, add, remove){
  const targets = items.map(it=>({library_id: it.library_id, sha256: it.sha256}));
  const r = await fetch("/api/tags", {method: "POST", body: JSON.stringify({targets, add, remove})});
  return r.json();
}

async function addTagsToCurrent(tags, wholeGroup){
  const it = S.items[S.idx];
  if(!it || !tags.length) return;
  let targets = [it];
  if(wholeGroup){
    const gi = groupOf(S.idx);
    const g = S.groups[gi];
    targets = g ? g.ids.map(i=>S.items[i]) : [it];
  }
  const d = await postTags(targets, tags, []);
  if(!d.ok){ say(d.error || "打标失败"); return; }
  targets.forEach(m=>{ m.tags = [...new Set([...((m.tags || [])), ...tags])]; });
  say(`已为 ${targets.length} 个文件添加标签`);
  renderSide(it);
  if(S.stripFor) S.stripFor = "";  renderCurrent();
}

async function removeTag(tag){
  const it = S.items[S.idx];
  if(!it) return;
  const d = await postTags([it], [], [tag]);
  if(!d.ok){ say(d.error || "删除失败"); return; }
  it.tags = (it.tags || []).filter(t=>t !== tag);
  say("已删除标签");
  renderSide(it);
}

/* ---------------- 事件绑定 ---------------- */

$("kindSeg").addEventListener("click", e=>{
  const b = e.target.closest("[data-kind]"); if(!b) return;
  [...$("kindSeg").children].forEach(x=>x.classList.toggle("on", x === b));
  S.kind = b.dataset.kind;
  reload();
});

$("orderSeg").addEventListener("click", e=>{
  const b = e.target.closest("[data-order]"); if(!b) return;
  [...$("orderSeg").children].forEach(x=>x.classList.toggle("on", x === b));
  S.order = b.dataset.order;
  reload();
});

$("tagSelect").addEventListener("change", e=>{ S.tag = e.target.value; reload(); });
$("btnReload").onclick = ()=>reload();
$("btnSide").onclick = ()=>toggleSide();
$("btnPrev").onclick = ()=>step(-1);
$("btnNext").onclick = ()=>step(1);
$("btnPrevG").onclick = ()=>stepGroup(-1);
$("btnNextG").onclick = ()=>stepGroup(1);
$("btnZoomIn").onclick = ()=>setZoom(S.zoom * 1.25);
$("btnZoomOut").onclick = ()=>setZoom(S.zoom / 1.25);
$("btnFit").onclick = ()=>resetZoom();
$("btnFav").onclick = ()=>toggleFav();

strip.addEventListener("click", e=>{
  const el = e.target.closest("[data-i]"); if(!el) return;
  goTo(+el.dataset.i);
});

stage.addEventListener("click", async e=>{
  const b = e.target.closest("[data-restore]");
  if(b){ startRestore(+b.dataset.restore, b); return; }
  // 点击空白处隐藏/显示控件；点图片本身不处理
  if(e.target.closest("video,audio,button,a")) return;
  if(S.zoom > 1) return;
  document.body.classList.toggle("hide-ui");
});

side.addEventListener("click", e=>{
  const rm = e.target.closest("[data-rm]");
  if(rm){ removeTag(rm.dataset.rm); return; }
  if(e.target.closest("#tagAdd")){
    const tags = parseTags($("tagInput") && $("tagInput").value);
    if(!tags.length){ say("请输入标签"); return; }
    addTagsToCurrent(tags, false);
    return;
  }
  if(e.target.closest("[data-taggroup]")){
    const tags = parseTags($("tagInput") && $("tagInput").value);
    if(!tags.length){ say("请先在输入框填写标签"); return; }
    addTagsToCurrent(tags, true);
  }
});

side.addEventListener("keydown", e=>{
  if(e.target.id !== "tagInput" || e.key !== "Enter") return;
  e.preventDefault();
  const tags = parseTags(e.target.value);
  if(tags.length) addTagsToCurrent(tags, false);
});

function toggleSide(){
  S.sideOpen = !S.sideOpen;
  document.body.classList.toggle("side-off", !S.sideOpen);
}

document.addEventListener("keydown", e=>{
  if(e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
  switch(e.key){
    case "ArrowDown": case " ": e.preventDefault(); step(1); break;
    case "ArrowUp": e.preventDefault(); step(-1); break;
    case "ArrowRight": case "PageDown": e.preventDefault(); stepGroup(1); break;
    case "ArrowLeft": case "PageUp": e.preventDefault(); stepGroup(-1); break;
    case "s": case "S": toggleSide(); break;
    case "h": case "H": document.body.classList.toggle("hide-ui"); break;
    case "l": case "L": toggleFav(); break;
    case "f": case "F": fullscreen(); break;
    case "0": resetZoom(); break;
    case "+": case "=": setZoom(S.zoom * 1.25); break;
    case "-": setZoom(S.zoom / 1.25); break;
    case "Escape":
      if(document.body.classList.contains("hide-ui")) document.body.classList.remove("hide-ui");
      else location.href = "/viewer.html";
      break;
  }
});

function fullscreen(){
  if(document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen && document.documentElement.requestFullscreen();
}

/* 滚动位置 → 当前索引（不用 scroll 事件直接改 UI，节流到帧） */
let scrollTick = null;
stage.addEventListener("scroll", ()=>{
  if(scrollTick) return;
  scrollTick = requestAnimationFrame(()=>{
    scrollTick = null;
    if(S.suppressScroll) return;
    const i = Math.round(stage.scrollTop / slideHeight());
    if(i >= 0 && i < S.items.length && i !== S.idx){
      S.idx = i;
      renderCurrent();
    }
    // 接近末尾时预取下一页（S.page 已到最后一页就不再触发）
    if(S.hasMore && !S.loading && i >= S.items.length - 6) loadPage(false);
  });
});

window.addEventListener("resize", ()=>{
  const h = slideHeight();
  S.slideEls.forEach((el, i)=>{ el.style.height = h + "px"; });
  stage.scrollTo({top: S.idx * h, behavior: "auto"});
});

/* ---------------- 冷文件还原 ---------------- */

async function startRestore(msgId, btn){
  const it = S.items.find(x=>String(x.msg_id) === String(msgId));
  btn.disabled = true; btn.textContent = "正在请求…";
  const r = await fetch("/api/restore/start", {method: "POST",
    body: JSON.stringify({msg_ids: [msgId], library_id: it ? it.library_id : undefined})});
  const d = await r.json();
  if(d.need_download){
    say(`请先把 ${d.need_download.join("、")} 放进 restore/ 目录`, 6000);
    btn.disabled = false; btn.textContent = "还原原文件";
    return;
  }
  if(!d.ok){
    say(d.error || "还原请求失败");
    btn.disabled = false; btn.textContent = "还原原文件";
    return;
  }
  say("已开始还原，完成后会自动刷新");
  for(let i = 0; i < 600; i++){
    await new Promise(res=>setTimeout(res, 1200));
    const st = await (await fetch("/api/restore/status")).json();
    const job = st.job || {};
    if(job.status === "running") continue;
    if(job.status === "error"){ say(job.error || "还原失败", 6000); break; }
    break;
  }
  reload(true);
}

/* ---------------- 启动 ---------------- */

async function loadTags(){
  const r = await fetch("/api/tags?library=" + encodeURIComponent(S.library));
  const d = await r.json();
  const sel = $("tagSelect");
  const prev = S.tag;
  sel.innerHTML = '<option value="">全部标签</option>' +
    (d.tags || []).map(t=>`<option value="${escapeHtml(t.tag)}">${escapeHtml(t.tag)} (${t.count})</option>`).join("");
  sel.value = prev;
}

function reload(keepIndex){
  const keepMsg = keepIndex && S.items[S.idx] ? S.items[S.idx].msg_id : null;
  S.gen++;
  S.items = []; S.page = 0; S.hasMore = false; S.idx = -1;
  S.stripFor = ""; strip.style.display = "none"; strip.innerHTML = "";
  loadPage(true).then(()=>{
    if(keepMsg){
      const i = S.items.findIndex(x=>x.msg_id === keepMsg);
      if(i >= 0) goTo(i, false);
    }
  });
}

async function init(){
  const qp = new URLSearchParams(location.search);
  S.kind = qp.get("kind") || "";
  S.tag = qp.get("tag") || "";
  S.order = qp.get("order") === "rand" ? "rand" : "seq";
  S.q = qp.get("q") || "";
  [...$("kindSeg").children].forEach(b=>b.classList.toggle("on", b.dataset.kind === S.kind));
  [...$("orderSeg").children].forEach(b=>b.classList.toggle("on", b.dataset.order === S.order));

  await fillLibrarySelect($("libSelect"), {
    includeAll: true,
    value: qp.get("library") || undefined,
    onChange: v=>{ S.library = v; loadCollections().then(()=>{ loadTags(); reload(); }); },
  });
  S.library = $("libSelect").value || "";
  await Promise.all([loadCollections(), loadTags()]);
  await loadPage(true);

  // 从媒体浏览跳过来时定位到指定消息
  const wantMsg = qp.get("msg_id");
  if(wantMsg){
    let i = S.items.findIndex(x=>String(x.msg_id) === String(wantMsg));
    if(i < 0 && S.hasMore){
      // 目标不在第一页：继续往后翻几页找
      for(let n = 0; n < 8 && i < 0 && S.hasMore; n++){
        await loadPage(false);
        i = S.items.findIndex(x=>String(x.msg_id) === String(wantMsg));
      }
    }
    if(i >= 0) goTo(i, false);
  }
  [...S.slideEls].forEach(mountObserver);
}

init();
