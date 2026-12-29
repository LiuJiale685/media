/* 收藏媒体库 —— 沉浸看图页（photo.html）。
 * 依赖 app-common.js（$ / KIND_LABEL / escapeHtml / toast）。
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
const DOUBLE_TAP_MS = 340;           // 两连点判定窗口
const DOUBLE_TAP_DIST = 34;          // 两连点允许的位移

const S = {
  library: "", kind: "", tag: "", order: "rand", q: "",
  items: [], page: 0, pages: 0, total: 0, hasMore: false, loading: false,
  groups: [], idx: -1, zoom: 1, tx: 0, ty: 0,
  seed: 0, muted: true,
  collections: [], stripFor: "", slideEls: [], playingEl: -1, gen: 0,
};

/* 声音是整页的全局开关：切换视频不重置，且记住上次选择 */
const MUTE_KEY = "photo.muted";
try{ S.muted = localStorage.getItem(MUTE_KEY) !== "0"; }catch(e){ /* 隐私模式忽略 */ }

function saveMuted(){
  try{ localStorage.setItem(MUTE_KEY, S.muted ? "1" : "0"); }catch(e){ /* 忽略 */ }
}

/* 把全局声音状态套到一个 video 上；改成有声时顺手尝试继续播放 */
function applyMuted(v){
  if(!v) return;
  v.muted = S.muted;
  if(!S.muted && v.paused) v.play().catch(()=>{});
}

const stage = $("stage"), strip = $("strip");

/* 随机种子：同一 seed 跨页稳定，换种子等于换一套全局随机序 */
function newSeed(){ return Math.floor(Math.random() * 2000000000) + 1; }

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
  // 随机模式：把 seed 交给后端做「整池打乱、跨页稳定」，而不是只打乱当前页
  if(S.order === "rand") p.set("seed", S.seed);
  return p;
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
  // 随机模式是逐文件混排，没有「组」：不建组，换组按钮置灰、组内缩略图条隐藏
  if(S.order === "rand") return;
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
    // 不用原生 controls：切视频时弹出的进度条/暂停键很打断节奏，改用底部自定义控制条
    // muted 属性先按全局开关落好，避免切到新视频时先响一下
    return `<video class="pmedia" src="${it.url}"${poster}
      disablepictureinpicture playsinline preload="metadata"${S.muted ? " muted" : ""} loop></video>`;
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
      el.classList.toggle("has-video", it.kind === "video" || it.kind === "animation");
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
  if(S.order === "rand"){ say("随机模式下不分组，已按文件逐个混排"); return; }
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
  // 换组只在顺序模式下有意义（随机是逐文件混排）
  const canGroup = S.order !== "rand";
  $("btnPrevG").disabled = !canGroup || groupOf(S.idx) <= 0;
  $("btnNextG").disabled = !canGroup;
  $("btnPrevG").title = canGroup ? "上一组（PgUp）" : "随机模式下不分组";
  $("btnNextG").title = canGroup ? "下一组（PgDn）" : "随机模式下不分组";
  if(!it){
    $("empty").style.display = "";
    strip.style.display = "none";
    $("vbar").style.display = "none";
    return;
  }
  $("empty").style.display = "none";
  // 视频：只播当前项，其余暂停（只处理上一个，避免随页数线性遍历）
  if(S.playingEl && S.playingEl !== S.idx){
    const pv = S.slideEls[S.playingEl] && S.slideEls[S.playingEl].querySelector("video");
    if(pv && !pv.paused) pv.pause();
  }
  const cv = S.slideEls[S.idx] && S.slideEls[S.idx].querySelector("video");
  if(cv){ applyMuted(cv); cv.play().catch(()=>{}); S.playingEl = S.idx; } else S.playingEl = -1;
  // 视频铺满整屏后底部让给自定义控制条，组内缩略图条先让位（⌃⌄ 仍可换组）
  document.body.classList.toggle("video-cur", it.kind === "video" || it.kind === "animation");
  syncVideoBar(cv);
  // 组内缩略图条
  const gi = groupOf(S.idx);
  const g = S.groups[gi];
  if(g && g.ids.length > 1) renderStrip(g);
  else { strip.style.display = "none"; S.stripFor = ""; }
  renderFav(it);
  resetZoom();
  // 视频/音频不做缩放，缩放按钮直接置灰，避免按了没反应
  const canZoom = isPicture(it);
  ["btnZoomIn", "btnZoomOut", "btnFit"].forEach(id=>{ $(id).disabled = !canZoom; });
  S.slideEls[S.idx] && mountObserver(S.slideEls[S.idx]);
}

/* ---------------- 自定义视频控制条 ---------------- */

function fmtTime(s){
  if(!Number.isFinite(s) || s < 0) s = 0;
  const m = Math.floor(s / 60), r = Math.floor(s % 60);
  return m + ":" + String(r).padStart(2, "0");
}

/* 切到视频项时把条显示出来并绑定到当前 video；非视频项直接隐藏 */
function syncVideoBar(v){
  const bar = $("vbar");
  if(!v){ bar.style.display = "none"; return; }
  bar.style.display = "";
  $("vPlay").textContent = v.paused ? "▶" : "❚❚";
  $("vMute").textContent = S.muted ? "🔇" : "🔊";
  $("vSeek").value = v.duration ? (v.currentTime / v.duration) * 1000 : 0;
  $("vTime").textContent = fmtTime(v.currentTime) + " / " + fmtTime(v.duration);
}

/* 事件委托：所有 <video> 的进度/播放状态都汇总到同一条控制条 */
function isCurVideo(v){
  const el = S.slideEls[S.idx];
  return !!(v && v.matches && v.matches("video") && el && el.querySelector("video") === v);
}

stage.addEventListener("timeupdate", e=>{
  const v = e.target;
  if(!isCurVideo(v) || !v.duration) return;
  if(!seeking) $("vSeek").value = (v.currentTime / v.duration) * 1000;
  $("vTime").textContent = fmtTime(v.currentTime) + " / " + fmtTime(v.duration);
}, true);

stage.addEventListener("play", e=>{
  if(isCurVideo(e.target)) $("vPlay").textContent = "❚❚";
}, true);

stage.addEventListener("pause", e=>{
  if(isCurVideo(e.target)) $("vPlay").textContent = "▶";
}, true);

stage.addEventListener("loadedmetadata", e=>{
  if(isCurVideo(e.target)) syncVideoBar(e.target);
}, true);

let seeking = false;

$("vSeek").addEventListener("pointerdown", ()=>{ seeking = true; });
$("vSeek").addEventListener("input", e=>{
  const v = currentVideo();
  if(!v || !v.duration) return;
  const t = (e.target.value / 1000) * v.duration;
  $("vTime").textContent = fmtTime(t) + " / " + fmtTime(v.duration);
});
$("vSeek").addEventListener("change", e=>{
  const v = currentVideo();
  seeking = false;
  if(!v || !v.duration) return;
  v.currentTime = (e.target.value / 1000) * v.duration;
});

$("vPlay").onclick = ()=>{
  const v = currentVideo(); if(!v) return;
  if(v.paused) v.play().catch(()=>{}); else v.pause();
};
$("vMute").onclick = ()=>{
  S.muted = !S.muted;              // 全局开关：后续切到的视频沿用同一状态
  saveMuted();
  const v = currentVideo();
  if(v){
    if(S.muted) v.muted = true;
    else applyMuted(v);            // 取消静音后浏览器若暂停了，顺手续播
  }
  $("vMute").textContent = S.muted ? "🔇" : "🔊";
};
$("vFs").onclick = ()=>fullscreen();

function currentVideo(){
  const el = S.slideEls[S.idx];
  return el ? el.querySelector("video") : null;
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
  stage.classList.toggle("zoomed", S.zoom > 1);   // 放大态交给拖拽，禁止原生上下翻页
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

/* 放大上限：按原图像素 1:1 换算（原图宽 / 当前显示宽），再兜底 6 倍、封顶 20 倍 */
const ZOOM_MIN_MAX = 6, ZOOM_MAX_CAP = 20;
const ZOOM_TAP_FIRST = 2;     // 双击第一次放大到 200%
const ZOOM_TAP_RATIO = 1.8;   // 之后每次双击再乘 1.8，直到上限再还原

function maxZoom(){
  const img = currentImg();
  if(!img || img.tagName !== "IMG") return ZOOM_MIN_MAX;   // 视频 / 非图片：沿用固定上限
  const nw = img.naturalWidth, dw = img.clientWidth;
  if(!nw || !dw) return ZOOM_MIN_MAX;                      // 原图还没加载完，先给兜底值
  return Math.min(ZOOM_MAX_CAP, Math.max(ZOOM_MIN_MAX, nw / dw));
}

function setZoom(z){
  if(!currentImg()) return;                                // 只对图片缩放
  S.zoom = Math.min(maxZoom(), Math.max(1, z));
  if(S.zoom === 1){ S.tx = S.ty = 0; }
  applyZoom();
}

function resetZoom(){ S.zoom = 1; S.tx = S.ty = 0; applyZoom(); }

/* 围绕某个屏幕坐标缩放到指定倍数（双击连击时以手指位置为中心） */
function zoomToAt(next, cx, cy){
  const img = currentImg();
  const before = S.zoom;
  if(!img || next <= 1){ resetZoom(); return; }
  const r = img.getBoundingClientRect();
  const c0x = r.left + r.width / 2, c0y = r.top + r.height / 2;
  const k = next / before;
  // 让光标下的点保持不动：图片中心需按 (p-c0)*(1-k) 平移
  S.tx += (cx - c0x) * (1 - k);
  S.ty += (cy - c0y) * (1 - k);
  S.zoom = next;
  applyZoom();      // 先应用新变换，clampPan 才能量到真实尺寸
  clampPan();
  applyZoom();
}

function zoomAt(delta, cx, cy){
  const before = S.zoom;
  const cap = maxZoom();
  const next = Math.min(cap, Math.max(1, before * (delta > 0 ? 1.18 : 1 / 1.18)));
  if(next === before) return;
  zoomToAt(next, cx, cy);
}

/* 连击放大：200% → ×1.8 一档档放大到上限，下一次连击再还原 */
function zoomStep(cx, cy){
  const cap = maxZoom();
  if(S.zoom >= cap - 1e-6){ resetZoom(); return; }
  const next = S.zoom <= 1 ? Math.min(cap, ZOOM_TAP_FIRST)
                           : Math.min(cap, S.zoom * ZOOM_TAP_RATIO);
  zoomToAt(next, cx, cy);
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
  }
}, {passive: false});

/* ---------------- 触屏 / 鼠标手势：放大后四向拖动，100% 才上下翻页 ---------------- */

let drag = null;                                   // 当前拖动
const tap = {time: 0, x: 0, y: 0, uiTimer: null};  // 连击判定 + 单击延迟隐藏菜单

stage.addEventListener("pointerdown", e=>{
  if(e.button > 0) return;
  if(e.target.closest("audio,input,button,a")) return;   // 控件区不参与拖拽/切菜单
  drag = {id: e.pointerId, x: e.clientX, y: e.clientY,
          tx: S.tx, ty: S.ty, zoomed: S.zoom > 1, moved: false};
  if(drag.zoomed){
    stage.setPointerCapture && stage.setPointerCapture(e.pointerId);
    S.slideEls[S.idx] && S.slideEls[S.idx].classList.add("dragging");
  }
});

stage.addEventListener("pointermove", e=>{
  if(!drag || e.pointerId !== drag.id) return;
  const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
  if(!drag.moved && Math.abs(dx) + Math.abs(dy) > 6) drag.moved = true;
  if(!drag.zoomed || !drag.moved) return;          // 未放大：交给原生滚动翻页
  e.preventDefault();
  S.tx = drag.tx + dx;
  S.ty = drag.ty + dy;
  clampPan(); applyZoom();
});

function endDrag(){
  if(!drag) return;
  drag = null;
  S.slideEls[S.idx] && S.slideEls[S.idx].classList.remove("dragging");
}

stage.addEventListener("pointerup", e=>{
  if(!drag || e.pointerId !== drag.id) return;
  const moved = drag.moved;
  endDrag();
  if(moved) return;
  if(e.target.closest("audio,input,button,a")) return;
  const pic = !!currentImg();
  const now = performance.now();
  if(pic && now - tap.time < DOUBLE_TAP_MS &&
     Math.abs(e.clientX - tap.x) < DOUBLE_TAP_DIST &&
     Math.abs(e.clientY - tap.y) < DOUBLE_TAP_DIST){
    clearTimeout(tap.uiTimer);
    // 保留时间戳：连续快速双击会一档档接着放大，直到上限后再还原
    tap.time = now; tap.x = e.clientX; tap.y = e.clientY;
    zoomStep(e.clientX, e.clientY);
    return;
  }
  tap.time = now; tap.x = e.clientX; tap.y = e.clientY;
  // 单击延后一点再隐藏/显示菜单，免得双击缩放时菜单闪一下
  clearTimeout(tap.uiTimer);
  tap.uiTimer = setTimeout(()=>{
    if(S.zoom > 1) return;
    document.body.classList.toggle("hide-ui");
  }, pic ? DOUBLE_TAP_MS : 0);                   // 视频没有双击缩放，立即响应
});

stage.addEventListener("pointercancel", ()=>endDrag());

/* 视频双击默认会进 video 原生全屏（之后就翻不了页），直接吃掉 */
stage.addEventListener("dblclick", e=>{
  if(e.target.closest("video")) e.preventDefault();
});

/* ---------------- 收藏夹归属 ---------------- */

function collsOf(it){
  // 聚合视图下 S.collections 含多个库的同名 id，按库过滤，避免误操作别的库的收藏夹
  const ids = it.collection_ids || [];
  const map = new Map((S.collections || [])
    .filter(c=>!c.library_id || c.library_id === it.library_id)
    .map(c=>[c.id, c.name]));
  return ids.filter(id=>map.has(id)).map(id=>({id, name: map.get(id)}));
}

/* ---------------- 收藏 ---------------- */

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
    headers: {"Content-Type": "application/json"},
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
      headers: {"Content-Type": "application/json"},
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
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({targets: [{library_id: it.library_id, sha256: it.sha256}],
                            add: [c.id], remove: []})});
    const d = await r.json();
    if(!d.ok){ say(d.error || "操作失败"); return; }
    it.collection_ids = [...(it.collection_ids || []), c.id];
    say(`已收藏到「${FAV_COLLECTION}」`);
  }
  renderFav(it);
}

/* ---------------- 事件绑定 ---------------- */

$("kindSeg").addEventListener("click", e=>{
  const b = e.target.closest("[data-kind]"); if(!b) return;
  [...$("kindSeg").children].forEach(x=>x.classList.toggle("on", x === b));
  S.kind = b.dataset.kind;
  if(S.order === "rand") S.seed = newSeed();
  reload();
});

$("orderSeg").addEventListener("click", e=>{
  const b = e.target.closest("[data-order]"); if(!b) return;
  [...$("orderSeg").children].forEach(x=>x.classList.toggle("on", x === b));
  S.order = b.dataset.order;
  if(S.order === "rand") S.seed = newSeed();   // 每次切入随机都换一个新序
  reload();
});

$("tagSelect").addEventListener("change", e=>{
  S.tag = e.target.value;
  if(S.order === "rand") S.seed = newSeed();
  reload();
});
$("btnReload").onclick = ()=>{
  if(S.order === "rand") S.seed = newSeed();   // ↻ 在随机模式下换一批新顺序
  reload();
};
$("btnPrev").onclick = ()=>step(-1);
$("btnNext").onclick = ()=>step(1);
$("btnPrevG").onclick = ()=>stepGroup(-1);
$("btnNextG").onclick = ()=>stepGroup(1);
$("btnZoomIn").onclick = ()=>setZoom(S.zoom * 1.25);
$("btnZoomOut").onclick = ()=>setZoom(S.zoom / 1.25);
$("btnFit").onclick = ()=>resetZoom();
$("btnFs").onclick = ()=>fullscreen();
$("btnFav").onclick = ()=>toggleFav();

strip.addEventListener("click", e=>{
  const el = e.target.closest("[data-i]"); if(!el) return;
  goTo(+el.dataset.i);
});

stage.addEventListener("click", e=>{
  const b = e.target.closest("[data-restore]");
  if(b) startRestore(+b.dataset.restore, b);
  // 隐藏/显示菜单与双击缩放都在 pointerup 里处理（需要区分单击与连击）
});

document.addEventListener("keydown", e=>{
  if(e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
  switch(e.key){
    case "ArrowDown": case " ": e.preventDefault(); step(1); break;
    case "ArrowUp": e.preventDefault(); step(-1); break;
    case "ArrowRight": case "PageDown": e.preventDefault(); stepGroup(1); break;
    case "ArrowLeft": case "PageUp": e.preventDefault(); stepGroup(-1); break;
    case "h": case "H": document.body.classList.toggle("hide-ui"); break;
    case "l": case "L": toggleFav(); break;
    case "f": case "F": fullscreen(); break;
    case "0": resetZoom(); break;
    case "+": case "=": setZoom(S.zoom * 1.25); break;
    case "-": setZoom(S.zoom / 1.25); break;
    case "Escape":
      if(document.body.classList.contains("hide-ui")) document.body.classList.remove("hide-ui");
      else if(document.body.classList.contains("fs") && !document.fullscreenElement) setFsClass(false);
      else location.href = "/viewer.html";
      break;
  }
});

/* 页面级全屏（不是 video 自带全屏）：全屏后仍能上下切换、缩放拖拽 */
function fullscreen(){
  if(document.fullscreenElement){
    document.exitFullscreen().catch(()=>{});
    return;
  }
  if(document.body.classList.contains("fs")){ setFsClass(false); return; }  // 样式全屏再点即退出
  const el = document.documentElement;
  if(el.requestFullscreen){
    // iOS Safari 不支持普通元素全屏，失败就退回「样式全屏」
    el.requestFullscreen().catch(()=>setFsClass(true));
  } else {
    setFsClass(true);
  }
}

/* 样式全屏：铺满可视区，翻页/缩放逻辑保持不变 */
function setFsClass(on){
  document.body.classList.toggle("fs", on);
  const h = slideHeight();
  S.slideEls.forEach(el=>{ el.style.height = h + "px"; });
  stage.scrollTo({top: Math.max(0, S.idx) * h, behavior: "auto"});
}

document.addEventListener("fullscreenchange", ()=>{
  const on = !!document.fullscreenElement;
  document.body.classList.toggle("fs", on);
  const h = slideHeight();
  S.slideEls.forEach(el=>{ el.style.height = h + "px"; });
  stage.scrollTo({top: Math.max(0, S.idx) * h, behavior: "auto"});
});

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
    headers: {"Content-Type": "application/json"},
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

const tagCollator = new Intl.Collator("zh-Hans-CN", {numeric: true, sensitivity: "base"});

async function loadTags(){
  const r = await fetch("/api/tags?library=" + encodeURIComponent(S.library));
  const d = await r.json();
  const sel = $("tagSelect");
  const prev = S.tag;
  const tags = (d.tags || []).slice().sort((a, b)=>tagCollator.compare(a.tag, b.tag));
  sel.innerHTML = '<option value="">全部标签</option>' +
    tags.map(t=>`<option value="${escapeHtml(t.tag)}">${escapeHtml(t.tag)} (${t.count})</option>`).join("");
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
  S.order = qp.get("order") === "seq" ? "seq" : "rand";   // 默认随机顺序
  S.q = qp.get("q") || "";
  const qpSeed = parseInt(qp.get("seed") || "", 10);
  S.seed = S.order === "rand" ? (Number.isFinite(qpSeed) && qpSeed > 0 ? qpSeed : newSeed()) : 0;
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
