/* 媒体浏览模块（viewer.html 专属）
 * 依赖 app.js 提供的 $ / KINDS / KIND_LABEL / fmtSize / fmtDate / escapeHtml /
 * fillLibrarySelect / startPolling / renderSidebarLive。
 */
const viewer = { state: { page: 1, per: 48, tag: "", kind: "", q: "", library: null,
                          since: "", until: "", sort: "desc", collection: "",
                          includeHidden: false },
                 items: [], idx: -1, pick: false, sel: new Map(),
                 detail: null, group: null, collections: [] };
const keyOf = it => it.library_id + "|" + it.path;

/* 无图占位：冷文件/本地缺失时只剩这一块，尽量把能认出来的信息都给出来
   （类型、时长、分辨率、文件名），比干巴巴一个"视频"有用得多。 */
function phHtml(m){
  const label = KIND_LABEL[m.kind] || m.kind;
  const bits = [];
  if(m.duration) bits.push(fmtDuration(m.duration));
  if(m.width && m.height) bits.push(m.width+"×"+m.height);
  const head = bits.length ? `${escapeHtml(label)} · ${bits.join(" · ")}` : escapeHtml(label);
  const name = (m.name && m.name !== "(文本)") ? m.name : (m.path ? m.path.split("/").pop() : "");
  return `<div class="ph"><div>${head}</div>${
    name ? `<div class="ph-name" title="${escapeHtml(name)}">${escapeHtml(name)}</div>` : ""
  }</div>`;
}

/* 列表预览：优先用库内缩略图（原文件迁走也能看个大概），没有再退回原文件 */
function previewHtml(m){
  if(m.kind==="text") return `<div class="ph txt">${escapeHtml(m.caption||"（空文本）")}</div>`;
  if(m.thumb) return `<img loading="lazy" src="${m.thumb}" alt="">`;
  if(m.exists===false) return phHtml(m);
  if(m.kind==="photo"||m.kind==="sticker") return `<img loading="lazy" src="${m.url}" alt="">`;
  if(m.kind==="video"||m.kind==="animation") return `<video preload="metadata" muted playsinline src="${m.url}#t=0.1"></video>`;
  return phHtml(m);
}

/* PDF 判定：库里存的是原始扩展名，按 path 末尾判断即可（不依赖后端新增字段） */
function isPdf(m){
  return m && m.kind==="document" && /\.pdf$/i.test(m.name || m.path || "");
}

/* 二期元数据：用库里存的 width/height 直接定媒体区比例，图片还没加载就已占好位置，
   避免瀑布流跳动；未知时退回 CSS 的 4:3。极端长图/超宽图按 3:5 ~ 1.9:1 限幅，
   否则一张竖长截图会把整行撑得很高。 */
const ASPECT_MIN = 0.6, ASPECT_MAX = 1.9;
function aspectOf(m){
  if(m.kind==="text"||m.kind==="audio"||m.kind==="voice"||m.kind==="document") return 0;
  const w=+m.width||0, h=+m.height||0;
  if(!w||!h) return 0;
  return Math.min(ASPECT_MAX, Math.max(ASPECT_MIN, w/h));
}
function mediaAttr(m){
  const r=aspectOf(m);
  return `style="position:relative${r?`;aspect-ratio:${r.toFixed(4)}`:""}"`;
}

/* 把输入框里的文字拆成标签：逗号、分号、空白都算分隔符，去掉前缀 #。
   含 `/` 的视为层级路径：空段（A//B、首尾 /）非法，提示并丢弃。 */
function parseTags(text){
  const out=[]; const bad=[];
  String(text||"").split(/[,，;；\s]+/).forEach(raw=>{
    const s=raw.replace(/^[#＃]+/,"").trim();
    if(!s) return;
    if(s.includes("/")){
      const segs=s.split("/").map(x=>x.trim());
      if(segs.some(x=>!x)){ bad.push(s); return; }
      out.push(segs.join("/"));
      return;
    }
    out.push(s);
  });
  if(bad.length) toast(`已忽略非法标签（不能含空段）：${bad.join("、")}`);
  return [...new Set(out)];
}

async function postTags(items, add, remove){
  const targets=items.map(it=>({library_id:it.library_id, sha256:it.sha256}));
  const r=await fetch("/api/tags",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({targets, add, remove})});
  return r.json();
}

function syncSelUI(){
  const n=viewer.sel.size;
  const noLib=(viewer.state.library||"")==="all";
  $("selCount").textContent=n+" 项";
  $("btnBulkAdd").disabled=!n;
  $("btnSelectAll").disabled=!viewer.pick;
  $("btnClearSel").disabled=!n;
  $("btnBulkCollect").disabled=!n||noLib;
  $("btnBulkUncollect").disabled=!n||noLib;
  const hasCold=[...viewer.sel.values()].some(x=>x.state==="cold");
  $("btnRestore").disabled=!hasCold;  // 至少选中一个冷文件才可批量还原
  // 导出/删除/转移：工具栏入口严格按勾选内容执行（按标签的入口在标签面板里）
  $("btnExport").disabled = !n || noLib;
  $("btnDelete").disabled = !n || noLib;
  $("btnTransfer").disabled = !n || noLib;
  $("btnExport").title = noLib ? "请先选择单个媒体库" : "";
  $("btnDelete").title = noLib ? "请先选择单个媒体库" : "";
  $("btnTransfer").title = noLib ? "请先选择单个媒体库" : "";
  $("btnPick").textContent=viewer.pick?"退出批量选择":"批量选择";
  $("btnPick").className=viewer.pick?"primary":"ghost";
}

function toggleSel(key){
  const item=viewer.items.find(x=>keyOf(x)===key);
  if(!item) return;
  if(viewer.sel.has(key)) viewer.sel.delete(key); else viewer.sel.set(key,item);
  renderGrid();
  syncSelUI();
}

/* 全选：取当前筛选（库/标签含子标签/搜索/时间/收藏夹）下的全部内容，跨页生效。
   返回项只带定位字段，页内已有的条目用完整信息覆盖（标签、msg_id、state 等）。 */
async function selectAllItems(){
  const p=new URLSearchParams({tag:viewer.state.tag,kind:viewer.state.kind,q:viewer.state.q,
    library:viewer.state.library||"",since:viewer.state.since||"",until:viewer.state.until||"",
    collection:viewer.state.collection||"",include_hidden:viewer.state.includeHidden?"1":"0"});
  try{
    const d=await (await fetch("/api/select-all?"+p)).json();
    if(!d.ok){ toast(d.error||"全选失败"); return; }
    const pageMap=new Map(viewer.items.map(it=>[keyOf(it),it]));
    (d.items||[]).forEach(it=>{
      const key=keyOf(it);
      viewer.sel.set(key, pageMap.get(key) || it);
    });
    toast(`已全选 ${viewer.sel.size} 项（当前筛选范围）`);
    renderGrid(); syncSelUI();
  }catch(e){ toast("全选失败："+e.message); }
}

async function loadStats(){
  const r=await fetch("/api/stats?library="+encodeURIComponent(viewer.state.library||""));
  const data=await r.json();
  if(!data.ok){          // 加密中(409)/锁定(423)：统计一律归零，不显示上一次的旧数字
    $("statsRow").innerHTML="";
    const t=$("tagStats"); if(t){ t.style.display="none"; t.innerHTML=""; }
    return;
  }
  const stats=data.stats||{};
  // 冷存储与本地占用分开统计（方案 7.1）；无冷文件时保持原有 5 项布局
  const cold=stats.cold_files ? [["冷存储",`${stats.cold_files} 个 · ${fmtSize(stats.cold_size)}`]] : [];
  $("statsRow").innerHTML=[["文件",stats.files],["容量",fmtSize(stats.size)],["图片",stats.photos],
    ["视频",stats.videos],["标签",stats.tags],...cold].map(([k,v])=>`<span>${k} <b>${v}</b></span>`).join("");
  loadTagStats();
}

/* 当前选中标签（含子标签）范围内的统计：文件数 / 容量 / 图片 / 视频 */
async function loadTagStats(){
  const box=$("tagStats"); if(!box) return;
  const tag=viewer.state.tag||"";
  if(!tag){ box.style.display="none"; box.innerHTML=""; return; }
  const q=new URLSearchParams({library:viewer.state.library||"", tag});
  const {stats}=await (await fetch("/api/stats?"+q)).json();
  const name=tag==="__untagged__"?"无标签":tag;
  box.style.display="";
  box.innerHTML=[["标签",escapeHtml(name)],["文件",stats.files],["容量",fmtSize(stats.size)],
    ["图片",stats.photos],["视频",stats.videos]].map(([k,v])=>`<span>${k} <b>${v}</b></span>`).join("");
}

/* 标签面板：一级标签横向顺序排列、超宽自动换行；
   选中某个标签后，在其下方单独一行展示该标签下的直接子标签（子集），不再铺满整棵树。 */
async function loadTags(){
  const r=await fetch("/api/tags?library="+encodeURIComponent(viewer.state.library||""));
  const data=await r.json();
  if(!data.ok){          // 加密中(409)/锁定(423)：标签区清空，避免残留旧标签
    $("tagChips").innerHTML="";
    return;
  }
  const {tags}=data;
  const box=$("tagChips"); box.innerHTML="";

  // 构建树：path -> {label, count, children:Set}
  const nodes=new Map();
  const ensure=(full)=>{
    if(nodes.has(full)) return nodes.get(full);
    const parts=full.split("/");
    const node={label:parts[parts.length-1], count:0, children:new Set()};
    nodes.set(full,node);
    if(parts.length>1){
      ensure(parts.slice(0,-1).join("/")).children.add(full);
    }
    return node;
  };
  tags.forEach(t=>{ ensure(t.tag).count=t.count; });
  const roots=[...nodes.keys()].filter(f=>!f.includes("/")).sort();

  const pick=(tag)=>{ viewer.state.tag=tag; viewer.state.page=1; loadTags(); loadTagStats(); load(); syncSelUI(); };
  const mkChip=(parent,label,tag,on,count,title)=>{
    const el=document.createElement("span");
    el.className="chip"+(on?" on":"");
    el.innerHTML=escapeHtml(label)+(count!=null?`<span class="n">${count}</span>`:"");
    if(title) el.title=title;
    el.onclick=()=>pick(tag);
    parent.appendChild(el);
    return el;
  };

  // 一级标签行：全部 / 无标签 + 各根标签，横向排列并自动换行
  const rootRow=document.createElement("div"); rootRow.className="chips";
  mkChip(rootRow,"全部","",viewer.state.tag==="");
  mkChip(rootRow,"无标签","__untagged__",viewer.state.tag==="__untagged__");
  roots.forEach(full=>{
    const on=viewer.state.tag===full || viewer.state.tag.startsWith(full+"/");
    mkChip(rootRow,nodes.get(full).label,full,on,nodes.get(full).count,full);
  });
  box.appendChild(rootRow);

  // 层级路径（面包屑）：顶级 > 一级 > 二级 > …，可任意层级逐级返回
  // 子标签行：展示当前选中标签的直接子标签，支持三级及更深层逐层下钻
  const sel=viewer.state.tag;
  if(sel && sel!=="__untagged__"){
    const parts=sel.split("/");
    const crumbRow=document.createElement("div"); crumbRow.className="chips tag-sub";
    const crumbLabel=document.createElement("span");
    crumbLabel.className="tag-sub-label"; crumbLabel.textContent="层级";
    crumbRow.appendChild(crumbLabel);
    const up=document.createElement("span");
    up.className="chip"; up.textContent="上一层"; up.title="返回上一层标签";
    up.onclick=()=>pick(parts.length>1?parts.slice(0,-1).join("/"):"");
    crumbRow.appendChild(up);
    parts.forEach((_,i)=>{
      const full=parts.slice(0,i+1).join("/");
      const on=i===parts.length-1;
      const el=mkChip(crumbRow,nodes.has(full)?nodes.get(full).label:parts[i],full,on,nodes.has(full)?nodes.get(full).count:null,full);
      if(!on) el.style.opacity=".8";
    });
    box.appendChild(crumbRow);

    const node=nodes.get(sel);
    const kids=node ? [...node.children].sort() : [];
    if(kids.length){
      const subRow=document.createElement("div"); subRow.className="chips tag-sub";
      const label=document.createElement("span");
      label.className="tag-sub-label"; label.textContent="子标签";
      subRow.appendChild(label);
      kids.forEach(full=>mkChip(subRow,nodes.get(full).label,full,false,nodes.get(full).count,full));
      box.appendChild(subRow);
    }
  }
  // 标签级操作：以当前标签为范围（含子标签）导出/删除
  if(sel && sel!=="__untagged__"){
    const actRow=document.createElement("div");
    actRow.className="chips tag-sub";
    const tip=document.createElement("span");
    tip.className="tag-sub-label";
    tip.textContent="此标签（含子标签）";
    actRow.appendChild(tip);
    const mkAct=(label,fn)=>{
      const b=document.createElement("button");
      b.className="ghost"; b.type="button";
      b.style.cssText="padding:4px 10px;font-size:12px";
      b.textContent=label;
      b.title=`范围：${sel} 及其所有子标签`;
      b.onclick=fn;
      actRow.appendChild(b);
    };
    mkAct("导出此标签",()=>openExportModal([sel]));
    mkAct("转移到库",()=>openTransferModal([sel]));
    mkAct("删除此标签内容",()=>openDeleteModal(null,[sel]));
    box.appendChild(actRow);
  }
}

async function loadCollections(){
  const box=$("collChips"); box.innerHTML="";
  const sel=$("bulkColl");
  sel.innerHTML='<option value="">选择收藏夹…</option>';
  // 收藏夹属于具体库（id 是库内自增），「全部库」聚合时无法唯一定位，禁用收藏操作
  if((viewer.state.library||"")==="all"){
    viewer.collections=[];
    box.innerHTML='<span class="muted" style="font-size:12px">收藏夹按媒体库独立，请先选择一个具体的库</span>';
    sel.disabled=true;
    syncSelUI();
    return;
  }
  sel.disabled=false;
  const r=await fetch("/api/collections?library="+encodeURIComponent(viewer.state.library||""));
  const d=await r.json();
  if(!d.ok){             // 加密中(409)/锁定(423)：收藏区清空，不残留旧收藏夹
    viewer.collections=[];
    sel.disabled=true;
    return;
  }
  const list=d.collections||[];
  viewer.collections=list;
  const mk=(label,cid,on,count)=>{
    const el=document.createElement("span"); el.className="chip coll"+(on?" on":"");
    el.innerHTML=label+(count!=null?`<span class="n">${count}</span>`:"");
    el.onclick=()=>{ viewer.state.collection=viewer.state.collection===cid?"":cid; viewer.state.page=1; loadCollections(); load(); };
    box.appendChild(el);
  };
  mk("★ 全部收藏","__any__",viewer.state.collection==="__any__",null);
  mk("未收藏","__none__",viewer.state.collection==="__none__",null);
  list.forEach(c=>mk("★ "+escapeHtml(c.name),String(c.id),
    viewer.state.collection===String(c.id),c.count));
  const prev=sel.value;
  sel.innerHTML='<option value="">选择收藏夹…</option>'+
    list.map(c=>`<option value="${c.id}">${escapeHtml(c.name)}</option>`).join("");
  if(prev && list.some(c=>String(c.id)===prev)) sel.value=prev;
  syncSelUI();
}

function tileHtml(item){
  const key=keyOf(item);
  const picked=viewer.sel.has(key);
  let media=previewHtml(item);
  if((item.kind==="video"||item.kind==="animation") && (item.thumb || item.exists!==false))
    media += `<div style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none">
      <span style="width:38px;height:38px;border-radius:50%;background:rgba(8,10,14,.62);color:#fff;font-size:13px;display:flex;align-items:center;justify-content:center">▶</span></div>`;
  const tags=(item.tags||[]).slice(0,3)
    .map(t=>`<span class="tag" title="${escapeHtml(t)}">${escapeHtml(t.split("/").pop())}</span>`).join("");
  const dur=item.duration ? " · "+fmtDuration(item.duration) : "";
  const libBadge = (viewer.state.library==="all" && item.library_name)
    ? `<span class="badge" style="left:auto;right:6px;top:6px;background:rgba(64,104,255,.85)">${escapeHtml(item.library_name)}</span>` : "";
  const goneBadge = item.remote_deleted
    ? `<span class="badge" style="top:auto;bottom:8px;left:auto;right:6px;background:rgba(240,180,41,.85);color:#1a1204">云端已删</span>` : "";
  // 冷归档：原文件已上云，本地只有缩略图与账本（方案 7.1「冷」角标）
  const cold = item.state==="cold";
  const coldBadge = cold
    ? `<span class="badge" style="top:auto;bottom:8px;left:auto;right:6px;background:rgba(99,102,241,.9)">冷</span>` : "";
  // 正在还原：state=restoring 是 execute_restore 的中间态
  const restoringBadge = item.state==="restoring"
    ? `<span class="badge" style="top:auto;bottom:8px;left:auto;right:6px;background:rgba(240,180,41,.9);color:#1a1204">还原中…</span>` : "";
  const missingBadge = (item.kind!=="text" && item.exists===false && !cold && item.state!=="restoring")
    ? `<span class="badge" style="top:auto;bottom:8px;background:rgba(120,126,140,.9)">本地缺失</span>` : "";
  const copiesBadge = item.copies>1
    ? `<span class="badge" style="top:32px;background:rgba(64,104,255,.85)">另有 ${item.copies-1} 条</span>` : "";
  const star = (item.collection_ids||[]).length
    ? `<span class="badge" style="top:auto;bottom:8px;left:6px;background:rgba(240,180,41,.92);color:#1a1204">★</span>` : "";
  // 转发来源（元数据二期）：卡片上只留一行出处，完整信息在详情里
  const fwd = item.forward_from
    ? `<div class="fwd" title="转发自 ${escapeHtml(item.forward_from)}">↗ ${escapeHtml(item.forward_from)}</div>` : "";
  // 批量模式下用勾选框替代类型角标，避免左上角互相遮挡
  const corner = viewer.pick
    ? `<span class="pickbox">${picked?"✓":""}</span>`
    : `<span class="badge">${KIND_LABEL[item.kind]||item.kind}</span>`;
  // 视觉判重已隐藏：半透明 + 角标（仅在「显示已隐藏」开启时才会出现在列表里）
  const hiddenBadge = item.hidden
    ? `<span class="badge" style="top:auto;bottom:8px;left:6px;background:rgba(160,60,60,.9)">已隐藏</span>` : "";
  return `<div class="tile${picked?" on":""}${item.hidden?" hidden-item":""}" data-k="${escapeHtml(key)}" style="position:relative">
    ${corner}${libBadge}${goneBadge}${coldBadge}${restoringBadge}${missingBadge}${copiesBadge}${star}${hiddenBadge}
    <div class="media" ${mediaAttr(item)}>${media}</div>
    <div class="meta"><div class="t" title="${escapeHtml(item.name||'')}">${escapeHtml(item.name||'(文本)')}</div>
      <div style="margin-top:6px;min-height:18px">${tags}</div>
      <div class="t" style="margin-top:4px">${fmtSize(item.size)}${dur} · ${fmtDate(item.date)}</div>
      ${fwd}</div></div>`;
}

function renderGrid(){
  const grid=$("grid");
  if(!viewer.items.length){
    grid.innerHTML = viewer.sealing
      ? `<div class="empty" style="grid-column:1/-1">该媒体库正在加密，暂不可浏览<br>
          <span class="muted" style="font-size:12px">加密完成后刷新或切回本库即可解锁查看；
          切换其它库不受影响</span></div>`
      : `<div class="empty" style="grid-column:1/-1">没有匹配的文件</div>`;
    return;
  }
  grid.innerHTML=viewer.items.map(tileHtml).join("");
}

async function load(){
  const p=new URLSearchParams({page:viewer.state.page,per:viewer.state.per,tag:viewer.state.tag,
    kind:viewer.state.kind,q:viewer.state.q,library:viewer.state.library||"",
    since:viewer.state.since||"",until:viewer.state.until||"",sort:viewer.state.sort,
    collection:viewer.state.collection||"",include_hidden:viewer.state.includeHidden?"1":"0"});
  const r=await fetch("/api/files?"+p); const data=await r.json();
  // 409 + sealing：该库正在加密。不报错，按空列表渲染并在顶部显示进度。
  viewer.sealing = !!(data && data.sealing);
  if(viewer.sealing && typeof refreshSealBanner === "function") refreshSealBanner();
  if(!data.ok||!data.items.length){
    viewer.items=[]; viewer.idx=-1;
    renderGrid(); $("pager").innerHTML=""; syncSelUI(); return;
  }
  viewer.state.page=data.page;
  viewer.items=data.items;
  if(viewer.detail){  // 刷新后把弹窗条目重新挂到当前页，方向键仍可用
    const di=viewer.items.findIndex(x=>keyOf(x)===keyOf(viewer.detail));
    if(di>=0){ viewer.idx=di; viewer.detail=viewer.items[di]; }
  }
  renderGrid();
  const {page,pages,total}=data;
  $("pager").innerHTML= total?`<button ${page<=1?"disabled":""} data-page="${page-1}">上一页</button>
    <span class="info">第 ${page} / ${pages} 页 · 共 ${total} 个文件</span>
    <button ${page>=pages?"disabled":""} data-page="${page+1}">下一页</button>
    <button data-page="1">首页</button><button data-page="${pages}">末页</button>`:"";
  syncSelUI();
}

function renderModalTags(item){
  const el=$("mTags"); if(!el) return;
  const tags=item.tags||[];
  el.innerHTML = tags.length
    ? tags.map(t=>`<span class="tag" data-rmtag="${escapeHtml(t)}" title="点击删除该标签">${escapeHtml(t)} ×</span>`).join("")
    : '<span class="muted">暂无标签</span>';
}

function renderModalCollections(item){
  const el=$("mColls"); if(!el) return;
  const ids=item.collection_ids||[];
  const byId=new Map((viewer.collections||[]).map(c=>[c.id,c.name]));
  const cur=ids.map(id=>byId.get(id)).filter(Boolean);
  el.innerHTML = (cur.length
      ? cur.map(n=>`<span class="tag">★ ${escapeHtml(n)}</span>`).join("")
      : '<span class="muted">未收藏</span>')
    + `<span class="coll-actions">
         <select id="mCollSelect"><option value="">选择收藏夹…</option>${
           (viewer.collections||[]).map(c=>
             `<option value="${c.id}">${escapeHtml(c.name)}</option>`).join("")}</select>
         <button class="ghost" id="mCollJoin" style="padding:4px 10px">加入</button>
         <button class="ghost" id="mCollQuit" style="padding:4px 10px">移出</button>
       </span>`;
  const sel=$("mCollSelect");
  if(ids.length) sel.value=String(ids[0]);
  $("mCollJoin").onclick=()=>modalCollect(item,[sel.value],[]);
  $("mCollQuit").onclick=()=>modalCollect(item,[],[sel.value]);
}

let relatedSeq=0;
async function renderRelated(item){
  const box=$("mRelated"); if(!box) return;
  const token=++relatedSeq;
  box.innerHTML="";
  if(!item.sha256) return;
  try{
    const p=new URLSearchParams({library:item.library_id||"",sha256:item.sha256});
    const d=await (await fetch("/api/related?"+p)).json();
    if(token!==relatedSeq || viewer.detail!==item || !$("modal").open) return;
    const rows=d.items||[];
    if(rows.length<=1) return;  // 只有一条时不必展示
    box.innerHTML=`<div class="muted" style="font-size:12px;margin-bottom:8px">
        同一内容的 ${rows.length} 条消息（磁盘只存一份，可逐条查看）</div>
      <div class="related">${rows.map(r=>`<button class="ghost${r.msg_id===item.msg_id?" on":""}"
        data-related="${r.msg_id}" data-rlib="${escapeHtml(r.library_id)}">消息 ${r.msg_id} · ${fmtDate(r.date)}${r.exists===false?" · 本地缺失":""}${r.remote_deleted?" · 云端已删":""}</button>`).join("")}</div>`;
  }catch{}
}

function openDetail(item){
  viewer.detail = item;
  viewer.idx = viewer.items.findIndex(x=>keyOf(x)===keyOf(item));
  $("mTitle").textContent=item.name||"(无文件名)";
  const box=$("mMedia");
  const cold = item.state==="cold";
  const restoring = item.state==="restoring";
  const missing = (item.kind!=="text" && item.exists===false && !cold && !restoring);
  if(restoring){
    box.innerHTML = (item.thumb ? `<img src="${item.thumb}" alt="">` : phHtml(item))
      + `<div style="padding:16px;text-align:center">
          <div style="margin:8px 0"><span class="pill warn">还原中…</span>
            正在从归档包解出原文件，完成后自动刷新。</div>
        </div>`;
  }
  else if(cold){
    // 冷文件：缩略图/标签/搜索照常，原文件需从归档包还原（方案 7.1/7.2）
    const pkg = item.archive_id ? `archive_${item.archive_id}.zip` : "（未知包）";
    box.innerHTML = (item.thumb ? `<img src="${item.thumb}" alt="">` : phHtml(item))
      + `<div style="padding:16px;text-align:center">
          <div style="margin:8px 0"><span class="pill warn">冷文件</span>
            原文件已归档到网盘（${escapeHtml(pkg)}），本地仅保留缩略图与账本。</div>
          <button class="primary" id="mRestore" style="margin-top:8px">还原此文件</button>
        </div>`;
  }
  else if(missing){
    box.innerHTML = item.thumb
      ? `<img src="${item.thumb}" alt=""><div class="muted" style="padding:12px">本地文件缺失（可能已迁移），当前仅显示缩略图；把文件放回原路径即可恢复。</div>`
      : phHtml(item) + `<div class="muted" style="padding:12px">本地文件缺失，且没有可用缩略图。</div>`;
  }
  else if(item.kind==="video"||item.kind==="animation") box.innerHTML=`<video src="${item.url}" controls autoplay playsinline></video>`;
  else if(item.kind==="photo"||item.kind==="sticker") box.innerHTML=`<img src="${item.url}" alt="">`;
  else if(item.kind==="audio"||item.kind==="voice") box.innerHTML=`<audio src="${item.url}" controls style="width:100%;margin:26px"></audio>`;
  else if(item.kind==="text") box.innerHTML=`<div class="textview">${escapeHtml(item.caption||"（空文本）")}</div>`;
  else if(isPdf(item)) box.innerHTML=`<iframe src="${item.url}" title="${escapeHtml(item.name||'PDF')}"
    style="width:100%;height:70vh;border:0;background:#fff"></iframe>`;
  else box.innerHTML=`<div class="muted" style="padding:44px">该类型无法直接预览，<a href="${item.url}" target="_blank">下载查看</a></div>`;
  const canNav = viewer.idx>=0 && viewer.items.length>1;
  // 元数据二期：分辨率、音轨信息、转发来源（老库没回填时这些字段为 null，整行不出现）
  const dims = (item.width&&item.height)
    ? `<dt>分辨率</dt><dd class="mono">${item.width} × ${item.height}</dd>` : "";
  const audioMeta = (item.performer||item.title)
    ? `<dt>音轨</dt><dd>${escapeHtml([item.performer,item.title].filter(Boolean).join(" · "))}</dd>` : "";
  const fwdMeta = item.forward_from
    ? `<dt>转发自</dt><dd>${escapeHtml(item.forward_from)}${
        item.forward_date?`<span class="muted"> · ${fmtDate(item.forward_date)}</span>`:""}</dd>` : "";
  $("mMeta").innerHTML=`<dt>类型</dt><dd>${KIND_LABEL[item.kind]||item.kind}</dd>
    <dt>所属库</dt><dd>${escapeHtml(item.library_name||'—')}</dd>
    <dt>大小</dt><dd>${fmtSize(item.size)}</dd>
    ${dims}
    ${item.duration?`<dt>时长</dt><dd>${fmtDuration(item.duration)}</dd>`:""}
    ${audioMeta}${fwdMeta}
    <dt>时间</dt><dd>${fmtDate(item.date)}</dd>
    <dt>标签</dt><dd id="mTags"></dd>
    <dt>收藏夹</dt><dd id="mColls"></dd>
    <dt>描述</dt><dd>${escapeHtml(item.caption)||"—"}</dd><dt>消息 ID</dt><dd class="mono">${item.msg_id}</dd>
    ${item.copies>1?`<dt>同一内容</dt><dd>共 ${item.copies} 条消息（下方可逐条查看）</dd>`:""}
    <dt>相册组</dt><dd class="mono">${item.grouped_id||"—"}</dd>
    <dt>路径</dt><dd class="mono">${escapeHtml(item.path)}
      <button class="ghost" id="mReveal" style="padding:2px 8px;margin-left:8px"
        ${(cold||missing||item.kind==="text")?"disabled":""}
        title="${(cold||missing||item.kind==="text")?"本地没有原文件，无法打开所在目录":"在资源管理器中打开所在目录"}">打开目录</button></dd>
    <dt>SHA256</dt><dd class="mono">${escapeHtml(item.sha256).slice(0,32)}…</dd>
    ${item.url&&!missing?`<dt>原文件</dt><dd><a href="${item.url}" target="_blank">在新标签页打开</a></dd>`:""}
    ${item.kind!=="text"?`<dt>本地</dt><dd>${cold?`<span class="pill warn">已归档（${escapeHtml(item.archive_id||"") }）</span>`:(missing?'<span class="pill warn">缺失（缩略图仍可见）</span>':'在位')}</dd>`:""}
    <dt>云端</dt><dd>${item.remote_deleted?'<span class="pill warn">已从收藏删除</span>':'仍在收藏'}</dd>
    ${canNav?`<dt>切换</dt><dd class="muted">← 上一条 · → 下一条 · PgUp/PgDn 换组</dd>`:""}`;
  renderModalTags(item);
  renderModalCollections(item);
  renderRelated(item);
  $("mTagInput").value="";
  const mRestore=$("mRestore");
  if(mRestore) mRestore.onclick=()=>restoreFiles([item]);
  const mReveal=$("mReveal");
  if(mReveal) mReveal.onclick=()=>revealInFolder(item);
  $("modal").showModal();
  renderGroupPanel(item);
  const mp=$("mPhoto");
  if(mp){
    const openable = ["photo","video","animation","sticker"].includes(item.kind);
    mp.style.display = openable ? "" : "none";
    mp.onclick = ()=>{
      const p=new URLSearchParams({library:item.library_id||"",msg_id:item.msg_id,
        kind:viewer.state.kind||""});
      if(item.grouped_id) p.set("grouped_id",item.grouped_id);
      if(viewer.state.tag) p.set("tag",viewer.state.tag);
      if(viewer.state.q) p.set("q",viewer.state.q);
      window.open("/photo.html?"+p, "_blank");
    };
  }
}

/* ---------------- 在资源管理器中打开所在目录（仅本机可用） ---------------- */
async function revealInFolder(item){
  if(!item.path){ toast("该条目没有文件路径"); return; }
  try{
    const r=await fetch("/api/reveal",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:item.library_id, path:item.path})});
    const d=await r.json();
    if(!d.ok){ toast(d.error||"打开目录失败",4000); return; }
    toast(d.selected?"已在资源管理器中定位文件":"原文件不在位，已打开所在目录");
  }catch(e){ toast("打开目录失败"); }
}

/* ---------------- 冷归档还原（方案 7.2） ---------------- */
async function restoreFiles(items){
  const ids=items.map(x=>x.msg_id).filter(x=>x);
  if(!ids.length){ toast("这些条目没有消息 ID，无法定位归档记录"); return; }
  const coldItems=items.filter(x=>x.state==="cold"||x.state==="restoring");
  if(!coldItems.length){ toast("所选文件都不是冷文件（已在本地）"); return; }
  const r=await fetch("/api/restore/start",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({msg_ids:ids})});
  const d=await r.json();
  if(d.need_download){
    toast(`需要先从网盘下载 ${d.need_download.length} 个包放入 restore/：${d.need_download.join("、")}`,8000);
    return;
  }
  if(!d.ok){ toast(d.error||"还原请求失败"); return; }
  toast(`还原已开始（${coldItems.length} 项）…`);
  setTimeout(load, 800);  // 刷新一次，让 state=restoring 的条目显示「还原中」
  pollRestore();
}

let restorePolling=false;
async function pollRestore(){
  if(restorePolling) return;
  restorePolling=true;
  try{
    for(let i=0;i<600;i++){
      await new Promise(res=>setTimeout(res,1000));
      const r=await fetch("/api/restore/status"); const d=await r.json();
      const job=d.job||{};
      if(job.status==="running"){ toast(job.message||"还原中…"); continue; }
      if(job.status==="error"){ toast(job.error||"还原失败",8000); break; }
      if(job.status==="done"){ toast(job.message||"还原完成"); break; }
      break;  // idle：无任务
    }
  } finally { restorePolling=false; load(); }  // 完成后刷新当前页（state 变化）
}

function stepDetail(delta){
  if(viewer.idx<0) return;  // 从「关联消息」打开的隐藏条目不在当前网格里
  const next=viewer.items[viewer.idx+delta];
  if(next) openDetail(next);
}

/* ===================== 相册组浏览 / 按组打标 ===================== */
let groupSeq=0;

async function fetchGroupMembers(item){
  const p=new URLSearchParams({library:item.library_id||"",page:1,per:200,sort:"asc"});
  if(item.grouped_id) p.set("grouped_id",item.grouped_id);
  else p.set("msg_id",item.msg_id);
  try{
    const d=await (await fetch("/api/files?"+p)).json();
    return d.ok?(d.items||[]):[];
  }catch{ return []; }
}

async function fetchMembersByRef(ref, libraryId){
  const p=new URLSearchParams({library:libraryId||"",page:1,per:200,sort:"asc"});
  if(ref.grouped_id) p.set("grouped_id",ref.grouped_id);
  else p.set("msg_id",ref.msg_id);
  try{
    const d=await (await fetch("/api/files?"+p)).json();
    return d.ok?(d.items||[]):[];
  }catch{ return []; }
}

async function fetchNeighbors(item){
  // 组导航基于整个媒体库（忽略网格的标签/搜索/日期筛选），
  // 否则「带标签组 → 相邻空标签组」会被筛选掉，无法到达。
  const p=new URLSearchParams({library:item.library_id||"",per:viewer.state.per,
    sort:viewer.state.sort,msg_id:item.msg_id});
  if(item.grouped_id) p.set("grouped_id",item.grouped_id);
  try{
    const d=await (await fetch("/api/group-neighbors?"+p)).json();
    return d.ok?d:{prev:null,next:null,index:0,total:0};
  }catch{ return {prev:null,next:null,index:0,total:0}; }
}

function groupThumb(m){
  return previewHtml(m);
}

async function renderGroupPanel(item){
  const box=$("mGroup"); if(!box) return;
  const token=++groupSeq;
  box.innerHTML=`<div class="muted" style="font-size:12px">正在读取相册组…</div>`;
  const [members,nb]=await Promise.all([fetchGroupMembers(item),fetchNeighbors(item)]);
  if(token!==groupSeq || viewer.detail!==item || !$("modal").open) return;
  viewer.group={item,members,nb};
  const gid=item.grouped_id, curKey=keyOf(item);
  const bar=`<div class="mgroup-bar">
      <span>${gid?`相册组 <b class="mono">${escapeHtml(String(gid))}</b>`:"单独文件"}</span>
      <span class="muted">本组 <b>${members.length||1}</b> 个</span>
      ${nb.prev?'<button class="ghost" data-gnav="prev">← 上一组</button>':""}
      ${nb.next?'<button class="ghost" data-gnav="next">下一组 →</button>':""}
      <span class="muted" style="margin-left:auto">第 ${nb.index||1} / ${nb.total||1} 组</span>
    </div>`;
  const strip=members.length>1
    ? `<div class="gstrip">${members.map((m,i)=>`<div class="gitem${keyOf(m)===curKey?" on":""}"
        data-gitem="${escapeHtml(keyOf(m))}" title="${escapeHtml(m.name||"")}">
        ${groupThumb(m)}<span class="gn">${i+1}</span></div>`).join("")}</div>` : "";
  const actions=`<div class="mgroup-actions">
      <button class="primary" data-gtag>给本组 ${members.length||1} 个打标</button>
      ${nb.prev?'<button class="ghost" data-gcopy="prev">沿用上一组标签</button>':""}
      ${nb.next?'<button class="ghost" data-gcopy="next">沿用下一组标签</button>':""}
      <span class="muted" style="font-size:12px">「给本组打标」使用下方输入框</span>
    </div>`;
  box.innerHTML=bar+strip+actions;
}

async function gotoGroup(ref){
  if(!ref) return;
  const cur=viewer.detail;
  let it=viewer.items.find(x=>x.msg_id===ref.msg_id &&
    (!ref.grouped_id || x.grouped_id===ref.grouped_id))
    || viewer.items.find(x=>x.msg_id===ref.msg_id);
  if(!it){
    const p=new URLSearchParams({library:(cur&&cur.library_id)||"",msg_id:ref.msg_id,page:1,per:1});
    try{
      const d=await (await fetch("/api/files?"+p)).json();
      it=(d.items||[])[0];
    }catch{}
  }
  if(it) openDetail(it); else toast("无法定位该组");
}

function mergeTags(items, tags){
  items.forEach(it=>{ it.tags=[...new Set([...(it.tags||[]),...tags])]; });
  const keys=new Set(items.map(keyOf));
  viewer.items.forEach(it=>{
    if(keys.has(keyOf(it))) it.tags=[...new Set([...(it.tags||[]),...tags])];
  });
}

async function groupAddTags(){
  const g=viewer.group; if(!g) return;
  const tags=parseTags($("mTagInput").value);
  if(!tags.length){ toast("请先在下方的标签输入框输入标签"); $("mTagInput").focus(); return; }
  // 成员列表可能尚未加载完/已过期；整组打标前再取一次，避免只命中当前文件
  let members=g.members||[];
  if(members.length<=1 && g.item && g.item.grouped_id){
    members=await fetchGroupMembers(g.item);
    g.members=members;
  }
  if(!members.length){ toast("本组成员读取失败，请重试"); return; }
  const d=await postTags(members,tags,[]);
  if(!d.ok){ toast(d.error||"打标失败"); return; }
  mergeTags(members,tags);
  $("mTagInput").value="";
  renderModalTags(viewer.detail);
  toast(`已给本组 ${d.updated} 项内容添加标签：${tags.join("、")}`);
  loadTags(); load();
}

async function copyGroupTags(ref){
  const g=viewer.group; if(!g||!ref) return;
  const src=await fetchMembersByRef(ref,(viewer.detail||{}).library_id);
  const tags=[...new Set(src.flatMap(m=>m.tags||[]))];
  if(!tags.length){ toast("相邻组没有标签"); return; }
  const d=await postTags(g.members,tags,[]);
  if(!d.ok){ toast(d.error||"打标失败"); return; }
  mergeTags(g.members,tags);
  renderModalTags(viewer.detail);
  toast(`已沿用相邻组的标签：${tags.join("、")}`);
  loadTags(); load();
}

/* ===================== 打标 ===================== */
async function bulkAddTags(){
  const tags=parseTags($("bulkTag").value);
  if(!tags.length){ toast("请先输入标签"); return; }
  const items=[...viewer.sel.values()];
  if(!items.length){ toast("请先勾选要打标的文件"); return; }
  const d=await postTags(items,tags,[]);
  if(!d.ok){ toast(d.error||"打标失败"); return; }
  items.forEach(it=>{ it.tags=[...new Set([...(it.tags||[]),...tags])]; });
  $("bulkTag").value="";
  toast(`已给 ${d.updated} 项内容添加标签：${tags.join("、")}`);
  loadTags(); load();
}

async function modalAddTags(){
  const item=viewer.detail;
  if(!item){ toast("找不到当前文件"); return; }
  const tags=parseTags($("mTagInput").value);
  if(!tags.length){ toast("请先输入标签"); return; }
  const d=await postTags([item],tags,[]);
  if(!d.ok){ toast(d.error||"打标失败"); return; }
  item.tags=[...new Set([...(item.tags||[]),...tags])];
  $("mTagInput").value="";
  renderModalTags(item);
  const n=((viewer.group&&viewer.group.members)||[]).length;
  toast(n>1 ? `已给当前文件添加标签；整组请点上方「给本组 ${n} 个打标」` : "已添加标签");
  loadTags(); load();
}

async function modalRemoveTag(tag){
  const item=viewer.detail;
  if(!item) return;
  const d=await postTags([item],[],[tag]);
  if(!d.ok){ toast(d.error||"删除标签失败"); return; }
  item.tags=(item.tags||[]).filter(x=>x!==tag);
  renderModalTags(item);
  toast(`已删除标签：${tag}`);
  loadTags(); load();
}

async function postCollections(items, add, remove){
  const targets=items.map(it=>({library_id:it.library_id, sha256:it.sha256}));
  const r=await fetch("/api/collections/update",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({targets, add, remove})});
  return r.json();
}

async function modalCollect(item, add, remove){
  const cid=Number(add[0]||remove[0]||0);
  if(!cid){ toast("请先选择收藏夹"); return; }
  const name=((viewer.collections||[]).find(c=>c.id===cid)||{}).name||"";
  const d=await postCollections([item], add.length?[cid]:[], remove.length?[cid]:[]);
  if(!d.ok){ toast(d.error||"收藏操作失败"); return; }
  const ids=new Set(item.collection_ids||[]);
  if(add.length) ids.add(cid); else ids.delete(cid);
  item.collection_ids=[...ids];
  renderModalCollections(item);
  toast(add.length?`已加入收藏夹「${name}」`:`已移出收藏夹「${name}」`);
  loadCollections(); load();
}

/* ===================== 收藏夹：批量加入/移出 ===================== */
async function bulkCollect(add){
  const cid=Number($("bulkColl").value||0);
  if(!cid){ toast("请先选择收藏夹"); return; }
  const items=[...viewer.sel.values()];
  if(!items.length){ toast("请先勾选要收藏的文件"); return; }
  const name=((viewer.collections||[]).find(c=>c.id===cid)||{}).name||"";
  const d=await postCollections(items, add?[cid]:[], add?[]:[cid]);
  if(!d.ok){ toast(d.error||"收藏操作失败"); return; }
  items.forEach(it=>{
    const ids=new Set(it.collection_ids||[]);
    if(add) ids.add(cid); else ids.delete(cid);
    it.collection_ids=[...ids];
  });
  toast(add?`已把 ${d.updated} 项加入收藏夹「${name}」`
            :`已把 ${d.updated} 项移出收藏夹「${name}」`);
  loadCollections(); load();
}

/* ===================== 补标建议（预览后应用） ===================== */
let sugItems=[], sugDismissed=0;

async function refreshSuggestions(){
  sugItems=[];
  $("sugCount").textContent="";
  $("sugList").innerHTML=`<div class="muted" style="font-size:12.5px">正在扫描续组…</div>`;
  $("sugApply").disabled=true;
  $("sugApply").textContent="应用选中";
  try{
    const lib=viewer.state.library||"";
    const d=await (await fetch("/api/tag-suggestions?library="+encodeURIComponent(lib))).json();
    sugItems=(d.suggestions||[]).map(s=>({...s,checked:true}));
    sugDismissed=d.dismissed||0;
  }catch{ sugItems=[]; sugDismissed=0; }
  renderSuggestions();
}

async function openSuggestions(){
  $("sugModal").showModal();
  await refreshSuggestions();
}

function sugThumb(it){
  return previewHtml(it);
}

function renderSuggestions(){
  const box=$("sugList");
  $("sugRestore").style.display = sugDismissed>0 ? "" : "none";
  $("sugRestore").textContent = `恢复已忽略（${sugDismissed}）`;
  if(!sugItems.length){
    box.innerHTML=`<div class="muted" style="font-size:12.5px">没有发现可补标的续组。</div>`;
    $("sugCount").textContent="";
    $("sugApply").disabled=true;
    $("sugApply").textContent="应用选中";
    return;
  }
  $("sugCount").textContent=`共 ${sugItems.length} 组候选`;
  box.innerHTML=sugItems.map((s,i)=>{
    const tags=(s.tags||[]).map(t=>`<span class="tag">${escapeHtml(t)}</span>`).join("");
    const thumbs=(s.to.items||[]).slice(0,12).map(it=>
      `<div class="sthumb" title="${escapeHtml(it.name||"")}">${sugThumb(it)}</div>`).join("");
    return `<div class="sug">
      <input type="checkbox" data-sug="${i}" ${s.checked?"checked":""}>
      <div class="sug-main">
        <div class="sug-title">
          <span class="muted">来源</span><span class="sug-tags">${tags}</span>
          <span class="muted">组 ${escapeHtml(s.from.grouped_id||"单条")} · ${s.from.count} 个</span>
          <span class="muted">→ 目标</span>
          <span class="muted">组 ${escapeHtml(s.to.grouped_id||"单条")} · ${s.to.count} 个（已下载 ${s.to.downloaded!=null?s.to.downloaded:(s.to.items||[]).length}，待补 ${(s.to.items||[]).length}）</span>
        </div>
        <div class="sug-thumbs">${thumbs}</div>
      </div>
      <div class="sug-actions">
        <button class="ghost" data-sugview="${i}">查看对比</button>
        <button class="ghost" data-sugdrop="${i}">弃用</button>
      </div>
    </div>`;
  }).join("");
  updateSugApply();
}

function updateSugApply(){
  const n=sugItems.filter(s=>s.checked).length;
  $("sugApply").disabled=!n;
  $("sugApply").textContent=n?`应用选中（${n}）`:"应用选中";
}

/* 两组资源对比 */
function cmpThumb(it){
  return previewHtml(it);
}

function cmpColumn(side,s){
  const g=side==="from"?s.from:s.to;
  const items=side==="from"?(g.items||[]):(g.preview_items||g.items||[]);
  const untagIds=new Set((s.to.items||[]).map(it=>it.msg_id));
  const tags=(s.tags||[]).map(t=>`<span class="tag">${escapeHtml(t)}</span>`).join("");
  const downloaded=g.downloaded!=null?g.downloaded:items.length;
  const grid=items.length?items.map(it=>{
    const untag=side==="to"&&untagIds.has(it.msg_id);
    return `<div class="cmp-item${untag?" untag":""}">
      <div class="cmp-thumb">${cmpThumb(it)}</div>
      ${untag?'<span class="cmp-badge">待补</span>':""}
      <div class="cmp-name" title="${escapeHtml(it.name||"")}">${escapeHtml(it.name||"")}</div>
    </div>`;
  }).join(""):`<div class="muted" style="font-size:12px">没有已下载文件</div>`;
  return `<div class="cmp-head"><b>${side==="from"?"来源组（已有标签）":"目标组（待补标）"}</b>
      ${tags}
      <span class="muted">组 ${escapeHtml(g.grouped_id||"单条")} · 共 ${g.count} 个 · 已下载 ${downloaded}</span>
    </div>
    <div class="cmp-grid">${grid}</div>`;
}

function openCompare(i){
  const s=sugItems[i];
  if(!s) return;
  $("cmpSub").textContent=`${s.library_name||""} · ${(s.tags||[]).join("、")}`;
  $("cmpLeft").innerHTML=cmpColumn("from",s);
  $("cmpRight").innerHTML=cmpColumn("to",s);
  $("cmpModal").showModal();
}

async function dismissSuggestion(i){
  const s=sugItems[i];
  if(!s) return;
  const r=await fetch("/api/tag-suggestions/dismiss",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({ids:[s.id]})});
  const d=await r.json();
  if(!d.ok){ toast(d.error||"弃用失败"); return; }
  sugItems.splice(i,1);
  sugDismissed+=1;
  renderSuggestions();
  toast("已弃用，不再提示这组");
}

$("sugList").addEventListener("click",e=>{
  const view=e.target.closest("[data-sugview]");
  if(view){ openCompare(Number(view.dataset.sugview)); return; }
  const drop=e.target.closest("[data-sugdrop]");
  if(drop) dismissSuggestion(Number(drop.dataset.sugdrop));
});
$("sugRestore").onclick=async()=>{
  const lib=viewer.state.library||"";
  const r=await fetch("/api/tag-suggestions/restore",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({library:lib})});
  const d=await r.json();
  if(!d.ok){ toast(d.error||"恢复失败"); return; }
  toast(`已恢复 ${d.restored||0} 条忽略`);
  await refreshSuggestions();
};
$("cmpClose").onclick=()=>$("cmpModal").close();
$("cmpModal").addEventListener("click",e=>{ if(e.target===$("cmpModal")) $("cmpModal").close(); });

$("btnSuggest").onclick=openSuggestions;
$("sugClose").onclick=()=>$("sugModal").close();
$("sugModal").addEventListener("click",e=>{ if(e.target===$("sugModal")) $("sugModal").close(); });
$("sugList").addEventListener("change",e=>{
  const cb=e.target.closest("[data-sug]");
  if(!cb) return;
  const i=Number(cb.dataset.sug);
  if(sugItems[i]) sugItems[i].checked=cb.checked;
  updateSugApply();
});
$("sugSelectAll").onclick=()=>{
  const all=sugItems.every(s=>s.checked);
  sugItems.forEach(s=>{ s.checked=!all; });
  renderSuggestions();
};
$("sugApply").onclick=async()=>{
  const chosen=sugItems.filter(s=>s.checked);
  if(!chosen.length) return;
  $("sugApply").disabled=true;
  let groups=0, files=0;
  for(const s of chosen){
    if(!(s.to.items||[]).length) continue;
    const d=await postTags(s.to.items,s.tags||[],[]);
    if(d.ok){ groups++; files+=(d.updated||0); }
  }
  toast(`已补标 ${groups} 组，共 ${files} 项内容`);
  $("sugModal").close();
  loadTags(); load();
};

/* ===================== 标签历史 / 版本恢复 ===================== */
let pendingRestore=null;

function versionOpText(v){
  const wrap=(prefix,tags)=>prefix+tags.map(t=>`<span class="tag">${escapeHtml(t)}</span>`).join("");
  const parts=[];
  if((v.added||[]).length) parts.push(wrap("添加 ",v.added));
  if((v.removed||[]).length) parts.push(wrap("删除 ",v.removed));
  if(!parts.length) parts.push(v.action==="restore"?"恢复标签":"打标");
  return parts.join(" · ");
}

async function loadHistory(){
  const lib=viewer.state.library||"";
  const r=await fetch("/api/tag-versions?library="+encodeURIComponent(lib)+"&limit=50");
  const d=await r.json();
  const rows=$("histRows");
  if(!d.ok){ rows.innerHTML=`<tr><td colspan="4" class="empty">读取失败</td></tr>`; return; }
  $("histLib").textContent = lib==="all"?"全部库":($("libSelect").selectedOptions[0]||{}).textContent||"";
  const vs=d.versions||[];
  if(!vs.length){ rows.innerHTML=`<tr><td colspan="4" class="empty">还没有打标记录</td></tr>`; return; }
  rows.innerHTML=vs.map(v=>{
    const libTag=(lib==="all"&&v.library_name)
      ? `<div class="muted" style="font-size:11px">${escapeHtml(v.library_name)}</div>`:"";
    const at=(v.created_at||"").replace("T"," ");
    return `<tr><td class="muted">${escapeHtml(at)}${libTag}</td>
      <td>${versionOpText(v)}${v.action==="restore"?' <span class="pill warn">恢复</span>':""}</td>
      <td class="muted">${v.affected||0} 项</td>
      <td><button class="ghost" style="padding:5px 10px" data-restore="${v.id}"
        data-lib="${escapeHtml(v.library_id)}" data-libname="${escapeHtml(v.library_name||"")}"
        data-at="${escapeHtml(at)}">恢复</button></td></tr>`;
  }).join("");
}

async function openHistory(){
  pendingRestore=null;
  $("histConfirm").style.display="none";
  $("histRows").innerHTML=`<tr><td colspan="4" class="empty">加载中…</td></tr>`;
  $("histModal").showModal();
  await loadHistory();
}

async function doRestore(){
  if(!pendingRestore) return;
  const r=await fetch("/api/tag-restore",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({
      library_id:pendingRestore.library_id, version:pendingRestore.version})});
  const d=await r.json();
  if(!d.ok){ toast(d.error||"恢复失败"); return; }
  toast(`已恢复该版本的标签（回滚 ${d.restored||0} 项）`);
  pendingRestore=null;
  $("histConfirm").style.display="none";
  loadTags(); load(); loadHistory();
}

/* ===================== 标签管理（整体删除某个标签） ===================== */
async function renderTagManager(){
  const lib=viewer.state.library||"";
  const r=await fetch("/api/tags?library="+encodeURIComponent(lib));
  const {tags}=await r.json();
  $("tagLib").textContent = lib==="all"?"全部库":($("libSelect").selectedOptions[0]||{}).textContent||"";
  const rows=$("tagRows");
  if(!tags.length){ rows.innerHTML=`<tr><td colspan="3" class="empty">暂无标签</td></tr>`; return; }
  rows.innerHTML="";

  // 按路径建树：父标签在前、子标签紧随其后，避免平铺排序把父子拆散
  const nodes=new Map();
  tags.forEach(t=>{
    const parts=t.tag.split("/");
    for(let i=1;i<=parts.length;i++){
      const full=parts.slice(0,i).join("/");
      if(!nodes.has(full)) nodes.set(full,{label:parts[i-1],count:0,children:[]});
    }
    nodes.get(t.tag).count=t.count;
  });
  const roots=[];
  nodes.forEach((n,full)=>{
    const i=full.lastIndexOf("/");
    if(i<0) roots.push(full); else nodes.get(full.slice(0,i)).children.push(full);
  });
  const order=(a,b)=>nodes.get(b).count-nodes.get(a).count||a.localeCompare(b);

  const addRow=(full,depth)=>{
    const n=nodes.get(full);
    const label=escapeHtml(full);
    const tr=document.createElement("tr");
    tr.innerHTML=`<td style="padding-left:${depth*18+12}px">
        <span class="tag" title="${label}">${depth>0?`<span class="muted">↳</span> `:""}${escapeHtml(n.label)}</span>
        ${depth>0?`<span class="muted" style="font-size:11px;margin-left:6px">${label}</span>`:""}
      </td>
      <td class="muted">${n.count}</td>
      <td><button class="ghost" style="padding:5px 8px;margin-right:4px">设置上级</button>
        <button class="danger" style="padding:5px 8px">删除</button></td>`;
    const [btnRep,btnDel]=tr.querySelectorAll("button");
    btnRep.onclick=()=>reparentTag(full);
    btnDel.onclick=()=>deleteTag(full,n.count);
    rows.appendChild(tr);
    n.children.sort(order).forEach(c=>addRow(c,depth+1));
  };
  roots.sort(order).forEach(f=>addRow(f,0));
}

/* 设置上级：把标签整棵子树挂到用户输入的父路径下。
   先 confirm=false 预演影响面，再 confirm=true 执行。 */
async function reparentTag(tag){
  const parent=prompt(`把标签「${tag}」及其所有子标签挂到哪个上级下？\n输入父级路径（如 旅行，可多级用 / 分隔）：`,"");
  if(parent==null) return;
  const p=parent.trim();
  if(!p){ toast("上级标签不能为空"); return; }
  const lib=viewer.state.library||"";
  const pre=await fetch("/api/tags/reparent",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({library:lib, tag, parent:p, confirm:false})}).then(r=>r.json());
  if(!pre.ok){ toast(pre.error||"预演失败"); return; }
  if(!pre.affected){ toast("没有内容带这个标签，无需迁移"); return; }
  if(!confirm(`将把「${tag}」及其子标签整体挂到「${p}」下：\n影响 ${pre.affected} 项内容 / 来自 ${pre.groups} 个分组。\n执行可在标签历史里回滚。确认继续？`)) return;
  const d=await fetch("/api/tags/reparent",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({library:lib, tag, parent:p, confirm:true})}).then(r=>r.json());
  if(!d.ok){ toast(d.error||"迁移失败"); return; }
  toast(`已把「${tag}」挂到「${p}」下，影响 ${d.affected} 项`);
  loadTags(); load(); renderTagManager();
}

async function openTagManager(){
  $("tagRows").innerHTML=`<tr><td colspan="3" class="empty">加载中…</td></tr>`;
  $("tagModal").showModal();
  await renderTagManager();
}

async function deleteTag(tag,count){
  if(!confirm(`删除标签「${tag}」？\n共 ${count} 项内容会移除该标签。\n其余子标签会去掉前缀升为根级（如 ${tag}/子级 → 子级）。\n只删除标签，不会删除任何媒体文件。`)) return;
  const r=await fetch("/api/tags/delete",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({
      library:viewer.state.library||"", tag})});
  const d=await r.json();
  if(!d.ok){ toast(d.error||"删除失败"); return; }
  const extra=d.children?`，${d.children} 个子标签已升为根级`:"";
  toast(`已删除标签「${tag}」，${d.removed} 项内容已移除该标签${extra}`);
  if(viewer.state.tag===tag){ viewer.state.tag=""; viewer.state.page=1; }
  loadTags(); loadStats(); load(); renderTagManager();
}

/* ===================== 收藏夹管理 ===================== */
async function renderCollManager(){
  const lib=viewer.state.library||"";
  const d=await (await fetch("/api/collections?library="+encodeURIComponent(lib))).json();
  $("collLib").textContent = lib==="all"?"全部库（请先选择具体库）":($("libSelect").selectedOptions[0]||{}).textContent||"";
  const list=d.collections||[];
  const rows=$("collRows");
  if(!list.length){ rows.innerHTML=`<tr><td colspan="3" class="empty">暂无收藏夹</td></tr>`; return; }
  rows.innerHTML="";
  list.forEach(c=>{
    const tr=document.createElement("tr");
    tr.innerHTML=`<td><span class="tag">★ ${escapeHtml(c.name)}</span>
        ${lib==="all"?`<span class="muted" style="font-size:11.5px"> · ${escapeHtml(c.library_name||"")}</span>`:""}</td>
      <td class="muted">${c.count}</td>
      <td><button class="danger" style="padding:5px 10px">删除</button></td>`;
    tr.querySelector("button").onclick=()=>deleteCollection(c.id,c.name,c.count);
    rows.appendChild(tr);
  });
}

async function openCollManager(){
  $("collRows").innerHTML=`<tr><td colspan="3" class="empty">加载中…</td></tr>`;
  $("collModal").showModal();
  await renderCollManager();
}

async function createCollection(){
  if((viewer.state.library||"")==="all"){ toast("请先选择一个具体的媒体库"); return; }
  const name=$("newCollName").value.trim();
  if(!name){ toast("请填写收藏夹名称"); return; }
  const r=await fetch("/api/collections/create",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({
      library:viewer.state.library||"", name})});
  const d=await r.json();
  if(!d.ok){ toast(d.error||"创建失败"); return; }
  $("newCollName").value="";
  toast(`已创建收藏夹「${d.collection.name}」`);
  renderCollManager(); loadCollections();
}

async function deleteCollection(id,name,count){
  if(!confirm(`删除收藏夹「${name}」？\n共 ${count} 项内容会移出该收藏夹。\n只删除收藏关系，不会删除任何媒体文件。`)) return;
  const r=await fetch("/api/collections/delete",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({
      library:viewer.state.library||"", id})});
  const d=await r.json();
  if(!d.ok){ toast(d.error||"删除失败"); return; }
  toast(`已删除收藏夹「${name}」`);
  if(viewer.state.collection===String(id)){ viewer.state.collection=""; viewer.state.page=1; }
  renderCollManager(); loadCollections(); load();
}

/* ===================== 事件绑定 ===================== */
$("grid").addEventListener("click",e=>{
  const t=e.target.closest(".tile"); if(!t) return;
  if(viewer.pick){ toggleSel(t.dataset.k); return; }
  const item=viewer.items.find(x=>keyOf(x)===t.dataset.k);
  if(item) openDetail(item);
});
$("pager").addEventListener("click",e=>{
  const b=e.target.closest("[data-page]"); if(!b||b.disabled)return;
  viewer.state.page=parseInt(b.dataset.page); load();
  window.scrollTo({top:0,behavior:"smooth"});
});
let qt=null;
$("q").addEventListener("input",e=>{
  clearTimeout(qt); qt=setTimeout(()=>{viewer.state.q=e.target.value.trim();viewer.state.page=1;load();},320);
});
$("vKind").addEventListener("change",e=>{viewer.state.kind=e.target.value;viewer.state.page=1;load();});
$("vSince").addEventListener("change",e=>{viewer.state.since=e.target.value;viewer.state.page=1;load();});
$("vUntil").addEventListener("change",e=>{viewer.state.until=e.target.value;viewer.state.page=1;load();});
$("vSort").addEventListener("change",e=>{viewer.state.sort=e.target.value;viewer.state.page=1;load();});
$("per").addEventListener("change",e=>{viewer.state.per=parseInt(e.target.value);viewer.state.page=1;load();});
$("showHidden").addEventListener("change",e=>{viewer.state.includeHidden=e.target.checked;viewer.state.page=1;load();});
$("btnReset").onclick=()=>{
  Object.assign(viewer.state,{page:1,tag:"",kind:"",q:"",since:"",until:"",sort:"desc",collection:""});
  $("q").value=""; $("vKind").value=""; $("vSince").value=""; $("vUntil").value=""; $("vSort").value="desc";
  loadTags(); loadCollections(); loadStats(); load();
};
$("btnPick").onclick=()=>{ viewer.pick=!viewer.pick; renderGrid(); syncSelUI(); };
/* 全选：当前筛选范围（库/标签含子标签/搜索等）内的全部内容，不受分页限制 */
$("btnSelectAll").onclick=selectAllItems;
$("btnClearSel").onclick=()=>{ viewer.sel.clear(); renderGrid(); syncSelUI(); };
$("btnRestore").onclick=()=>restoreFiles([...viewer.sel.values()]);
$("btnHistory").onclick=openHistory;
$("btnManageTags").onclick=openTagManager;
$("btnManageColl").onclick=openCollManager;
$("btnCreateColl").onclick=createCollection;
$("newCollName").addEventListener("keydown",e=>{
  if(e.key==="Enter"){ e.preventDefault(); createCollection(); }
});
$("collClose").onclick=()=>$("collModal").close();
$("collModal").addEventListener("click",e=>{ if(e.target===$("collModal")) $("collModal").close(); });
$("btnBulkCollect").onclick=()=>bulkCollect(true);
$("btnBulkUncollect").onclick=()=>bulkCollect(false);
$("tagClose").onclick=()=>$("tagModal").close();
$("tagModal").addEventListener("click",e=>{ if(e.target===$("tagModal")) $("tagModal").close(); });
$("histClose").onclick=()=>$("histModal").close();
$("histModal").addEventListener("click",e=>{ if(e.target===$("histModal")) $("histModal").close(); });
$("histRows").addEventListener("click",e=>{
  const b=e.target.closest("[data-restore]"); if(!b) return;
  pendingRestore={version:parseInt(b.dataset.restore), library_id:b.dataset.lib};
  $("histConfirmText").innerHTML=`确定撤销 <b>${escapeHtml(b.dataset.at)}</b>`+
    (b.dataset.libname?`（${escapeHtml(b.dataset.libname)}）`:"")+
    ` 这次操作及之后的所有打标吗？标签会回到那次操作之前的状态。`;
  $("histConfirm").style.display="";
});
$("histCancel").onclick=()=>{ pendingRestore=null; $("histConfirm").style.display="none"; };
$("histDo").onclick=doRestore;
$("btnBulkAdd").onclick=bulkAddTags;
$("bulkTag").addEventListener("keydown",e=>{
  if(e.key==="Enter"){ e.preventDefault(); bulkAddTags(); }
});
$("mTagAdd").onclick=modalAddTags;
$("mTagInput").addEventListener("keydown",e=>{
  if(e.key==="Enter"){ e.preventDefault(); modalAddTags(); }
});
$("mGroup").addEventListener("click",e=>{
  const nav=e.target.closest("[data-gnav]");
  if(nav){
    const nb=viewer.group&&viewer.group.nb;
    if(nb) gotoGroup(nav.dataset.gnav==="prev"?nb.prev:nb.next);
    return;
  }
  const gi=e.target.closest("[data-gitem]");
  if(gi){
    const m=((viewer.group&&viewer.group.members)||[]).find(x=>keyOf(x)===gi.dataset.gitem);
    if(m) openDetail(m);
    return;
  }
  if(e.target.closest("[data-gtag]")) groupAddTags();
  else {
    const cp=e.target.closest("[data-gcopy]");
    if(cp){
      const nb=viewer.group&&viewer.group.nb;
      if(nb) copyGroupTags(cp.dataset.gcopy==="prev"?nb.prev:nb.next);
    }
  }
});
$("mMeta").addEventListener("click",e=>{
  const rm=e.target.closest("[data-rmtag]");
  if(rm) modalRemoveTag(rm.dataset.rmtag);
});
$("mRelated").addEventListener("click",async e=>{
  const b=e.target.closest("[data-related]"); if(!b) return;
  const p=new URLSearchParams({library:b.dataset.rlib||"",msg_id:b.dataset.related,page:1,per:1});
  try{
    const d=await (await fetch("/api/files?"+p)).json();
    const it=(d.items||[])[0];
    if(it) openDetail(it); else toast("无法定位该消息");
  }catch{ toast("读取失败"); }
});
$("mClose").onclick=()=>$("modal").close();
$("modal").addEventListener("close",()=>{
  relatedSeq++; groupSeq++; viewer.detail=null; viewer.group=null;
  $("mGroup").innerHTML=""; $("mRelated").innerHTML="";
  const v=$("mMedia").querySelector("video,audio"); if(v)v.pause(); $("mMedia").innerHTML="";
});
$("modal").addEventListener("click",e=>{ if(e.target===$("modal")) $("modal").close(); });
document.addEventListener("keydown",e=>{
  if(!$("modal").open) return;
  if(e.target.tagName==="INPUT"||e.target.tagName==="TEXTAREA") return;  // 输入标签时不抢方向键
  if(e.key==="ArrowLeft"){ e.preventDefault(); stepDetail(-1); }
  else if(e.key==="ArrowRight"){ e.preventDefault(); stepDetail(1); }
  else if(e.key==="PageUp"){ e.preventDefault(); gotoGroup(viewer.group&&viewer.group.nb&&viewer.group.nb.prev); }
  else if(e.key==="PageDown"){ e.preventDefault(); gotoGroup(viewer.group&&viewer.group.nb&&viewer.group.nb.next); }
});

/* 先填充媒体库下拉（默认选中活跃库；含「全部库」聚合选项），再加载数据 */
async function initViewer(){
  const {active}=await fillLibrarySelect($("libSelect"),{includeAll:true,
    onChange: id=>{ viewer.state.library=id; viewer.state.page=1; viewer.state.collection=""; loadStats(); loadTags(); loadCollections(); load(); }});
  if(!viewer.state.library) viewer.state.library=active;
  loadStats(); loadTags(); loadCollections(); syncSelUI(); load();
}
initViewer();
/* 库管理（媒体端独占）：新建 / 编辑（改名+换目录）/ 设为当前 / 删除 */
let editingLibId = null;
function openLibModal(mode){
  const edit = mode === "edit";
  $("libModalTitle").textContent = edit ? "编辑媒体库" : "新建媒体库";
  $("btnCreateLib").textContent = edit ? "保存修改" : "创建并设为当前";
  $("libMoveRow").style.display = edit ? "" : "none";
  $("libVaultRow").style.display = "none";   // 新建库还没有目录，不能加密
  $("libModal").showModal();
}
$("btnNewLib").onclick=()=>{
  editingLibId = null;
  $("newLibName").value=""; $("newLibPath").value=""; $("libMoveFiles").checked=true;
  openLibModal("new");
};
$("btnEditLib").onclick=()=>{
  const id=$("libSelect").value;
  if(!id || id==="all"){ toast("请先选择一个具体的库"); return; }
  const lib=(($("libSelect")._libs)||[]).find(l=>l.id===id);
  if(!lib){ toast("找不到该库"); return; }
  editingLibId = id;
  $("newLibName").value = lib.name || "";
  $("newLibPath").value = lib.path || "";
  $("libMoveFiles").checked = true;
  openLibModal("edit");
  refreshLibVaultState(lib);
};
/* 编辑弹窗里的「加密」区块：只有编辑已存在的库时才显示 */
async function refreshLibVaultState(lib){
  const row = $("libVaultRow"), st = $("libVaultState"), btn = $("btnSealLib");
  if(!row) return;
  row.style.display = "";
  st.textContent = "查询中…";
  btn.disabled = true;
  try{
    const r = await fetch("/api/vault/seal/preflight?library=" + encodeURIComponent(lib.id));
    const d = await r.json();
    if(!d.ok){ st.textContent = d.error || "状态未知"; return; }
    if(d.vaulted){
      st.innerHTML = `当前状态：<b>已加密</b>（${escapeHtml(d.state||"未知")}）。
        加密库需输入密码解锁后才能浏览。`;
      btn.textContent = "已是加密库";
      btn.disabled = true;
      return;
    }
    const problems = d.problems || [];
    st.innerHTML = `当前状态：<b>未加密</b> · 媒体 ${fmtSize(d.bytes||0)}
      · 对象组 ${d.groups||0} · 缩略图 ${d.thumbs||0}`
      + (problems.length ? `<br><span style="color:#e06a6a">体检有 ${problems.length} 项问题，点加密可查看</span>` : "");
    btn.textContent = "加密此库…";
    btn.disabled = false;
    // 必须先关编辑弹窗：<dialog> 在 top layer，会把任何 z-index 的浮层压在下面
    btn.onclick = ()=>{ $("libModal").close(); openSealDialog(lib.id); };
  }catch(e){ st.textContent = "查询失败：" + e.message; }
}
$("libModalClose").onclick=()=>$("libModal").close();
$("libModal").addEventListener("click",e=>{ if(e.target===$("libModal")) $("libModal").close(); });
$("btnCreateLib").onclick=async ()=>{
  const name=$("newLibName").value.trim(), path=$("newLibPath").value.trim();
  if(!name){ toast("请填写库名称"); return; }
  if(!path){ toast("请填写目录路径"); return; }
  const editing = editingLibId;
  if(editing){
    const lib=(($("libSelect")._libs)||[]).find(l=>l.id===editing)||{};
    const pathChanged = path !== (lib.path||"");
    const moveFiles = pathChanged && $("libMoveFiles").checked;
    if(pathChanged && !moveFiles && !confirm("只改登记路径、不移动磁盘文件？\n请确认新目录里已经有该库的索引与媒体文件。")) return;
    if(moveFiles && !confirm(`会把库目录整体移动到：\n${path}\n\n原目录内容全部搬走，中途请勿关闭程序。继续？`)) return;
    try{
      await updateLibrary(editing, name, path, moveFiles);
      $("libModal").close();
      editingLibId = null;
      await initViewer();
      toast(`已更新库「${name}」`);
    }catch(e){ toast(e.message); }
    return;
  }
  try{
    const lib=await createLibrary(name,path);
    await activateLibrary(lib.id);
    $("libModal").close();
    await initViewer();
    toast(`已创建并切换到「${lib.name}」`);
  }catch(e){ toast(e.message); }
};
$("btnActivateLib").onclick=async ()=>{
  const id=$("libSelect").value;
  if(!id || id==="all"){ toast("请先选择一个具体的库"); return; }
  try{
    await activateLibrary(id);
    await initViewer();
    toast("已切换为当前库");
  }catch(e){ toast(e.message); }
};
$("btnDeleteLib").onclick=async ()=>{
  const id=$("libSelect").value;
  if(!id || id==="all"){ toast("请先选择一个具体的库"); return; }
  const lib=(($("libSelect")._libs)||[]).find(l=>l.id===id);
  if(!confirm(`确定删除媒体库「${lib?lib.name:id}」？\n只从列表移除登记，不会删除磁盘上的文件与索引。`)) return;
  try{
    await deleteLibrary(id);
    await initViewer();
    toast("已从列表移除该库");
  }catch(e){ toast(e.message); }
};
/* 侧边栏实时状态轮询（浏览页不渲染下载表格，只更新侧栏） */
startPolling(renderSidebarLive);

/* ===================== 导入文件夹 ===================== */
let impPolling = null;
function currentLibName(){
  const id = viewer.state.library;
  if(!id || id==="all") return "全部库（聚合）";
  const lib = (($("libSelect")._libs)||[]).find(l=>l.id===id);
  return lib ? lib.name : id;
}
/* 点侧边栏“导入中”也可随时打开弹窗看进度/结果 */
$("sideLive").addEventListener("click", ()=>{
  const im = window.__lastImport;
  if(window.__importRunning || (im && im.status && im.status!=="idle")) openImportModal(true);
});
/* 打开导入弹窗。viewOnly=true 时保留/恢复后台任务进度与结果，不清空。 */
function openImportModal(viewOnly){
  if(!viewOnly && (!viewer.state.library || viewer.state.library==="all")){
    toast("请先选择一个具体的库再导入"); return;
  }
  $("impLib").textContent = "目标库：" + currentLibName();
  if(!viewOnly){
    $("impDir").value=""; $("impTags").value=""; $("impAction").value="delete";
    $("impProgress").style.display="none"; $("impProgress").textContent="";
    $("impResult").innerHTML="";
    $("impStart").disabled=false;
  }
  $("importModal").showModal();
  // 已有后台任务在跑：直接接管轮询并显示当前进度/结果
  if(window.__importRunning){ startImportPolling(); }
}
function renderImportResult(res){
  const box = $("impResult");
  if(!res){ box.innerHTML=""; return; }
  const cnt = res.counts || {};
  const skipped = res.skipped || [], failed = res.failed || [],
        srcFailed = res.source_failed || [], groups = res.groups || [];
  let html = `<div style="padding:10px 12px;border:1px solid var(--line);border-radius:10px">
    <div style="font-size:13px;line-height:1.9">
      扫描到 <b>${res.scanned||0}</b> 个文件 ·
      已入库 <b>${res.imported||0}</b> 个（图片 ${cnt.photo||0} / 视频 ${cnt.video||0}${
        cnt.document?` / PDF ${cnt.document}`:""}）
      ＝ 新增内容 <b>${res.new||0}</b> ＋ 库内已有内容 <b>${res.deduped||0}</b>（哈希判重）
      <br>扫描阶段跳过 <b>${skipped.length}</b>（隐藏/临时/快捷方式/非图片视频PDF等，与哈希判重无关） ·
      失败 <b>${failed.length}</b>`;
  if(srcFailed.length) html += ` · 源处置失败 <b>${srcFailed.length}</b>`;
  html += `</div>`;
  if((res.imported||0) > 0 && !(res.new||0) && (res.deduped||0) > 0){
    html += `<div class="muted" style="font-size:12px;margin-top:6px">本次没有新增内容：${res.deduped} 个均为库内已有内容，已判重合并复用（媒体库浏览不新增条目）。</div>`;
  }
  (res.warnings||[]).forEach(w=>{ html += `<div class="muted" style="font-size:12px;margin-top:6px;color:#e5c368">⚠ ${escapeHtml(w)}</div>`; });
  if(groups.length){
    html += `<div class="muted" style="font-size:12px;margin-top:10px">按目录分组：</div>
      <div style="font-size:12.5px;line-height:1.8;max-height:180px;overflow:auto">`;
    groups.forEach(g=>{
      html += `<div>${escapeHtml(g.dir)} — ${g.count} 个 · 标签 ${escapeHtml((g.tags||[]).join(", "))}</div>`;
    });
    html += `</div>`;
  }
  const listBlock = (title, arr, fmt, showBox)=>{
    if(!arr || !arr.length) return "";
    if(showBox){
      return `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">${title}（${arr.length}）</summary>
        <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">
        ${arr.map(fmt).join("")}</div></details>`;
    }
    return "";
  };
  html += listBlock("跳过清单", skipped,
    s=>`<div>${escapeHtml(s.path)} — ${escapeHtml(s.reason||"")}</div>`, true);
  html += listBlock("失败清单", failed,
    s=>`<div>${escapeHtml(s.path)} — ${escapeHtml(s.error||"")}</div>`, true);
  html += listBlock("源文件处置失败", srcFailed,
    s=>`<div>${escapeHtml(s.path)} — ${escapeHtml(s.error||"")}</div>`, true);
  html += `</div>`;
  box.innerHTML = html;
}
/* 合并多个目录的导入结果为一份总结（用于队列全部完成后统一展示） */
function mergeImportSummaries(list){
  if(!list || !list.length) return null;
  if(list.length === 1) return list[0];
  const merged = {library: list[0].library, scanned: 0, imported: 0,
    deduped: 0, new: 0,
    counts: {photo:0, video:0, document:0}, skipped: [], failed: [], source_failed: [],
    groups: [], warnings: [], dirs: list.length};
  list.forEach(r=>{
    merged.scanned += r.scanned||0;
    merged.imported += r.imported||0;
    merged.deduped += r.deduped||0;
    merged.new += r.new||0;
    merged.counts.photo += (r.counts&&r.counts.photo)||0;
    merged.counts.video += (r.counts&&r.counts.video)||0;
    merged.counts.document += (r.counts&&r.counts.document)||0;
    (r.skipped||[]).forEach(x=>merged.skipped.push(x));
    (r.failed||[]).forEach(x=>merged.failed.push(x));
    (r.source_failed||[]).forEach(x=>merged.source_failed.push(x));
    (r.groups||[]).forEach(g=>merged.groups.push(g));
    (r.warnings||[]).forEach(w=>merged.warnings.push(w));
  });
  return merged;
}
/* 导入完成：页面顶部常驻总结横幅（关闭弹窗后依然可见，可手动关闭） */
function renderImportBanner(res, errorText){
  const box = $("impBanner");
  if(!box) return;
  if(errorText){
    box.className = "imp-banner err";
    box.style.display = "block";
    box.innerHTML = `<button class="imp-close" title="关闭">✕</button>
      <div><b>导入失败：</b>${escapeHtml(errorText)}</div>`;
    box.querySelector(".imp-close").onclick = ()=>{ box.style.display="none"; };
    return;
  }
  if(!res){ box.style.display="none"; return; }
  const cnt = res.counts || {};
  const skipped = res.skipped || [], failed = res.failed || [],
        srcFailed = res.source_failed || [], groups = res.groups || [];
  let html = `<button class="imp-close" title="关闭">✕</button>
    <div><b>✓ 导入完成</b>${res.dirs ? `（${res.dirs} 个目录）` : ""}
    · 库：${escapeHtml(res.library || "")}
    · 扫描 <b>${res.scanned||0}</b> · 已入库 <b>${res.imported||0}</b>
    （图片 ${cnt.photo||0} / 视频 ${cnt.video||0}${cnt.document?` / PDF ${cnt.document}`:""}）
    ＝ 新增内容 <b>${res.new||0}</b> ＋ 库内已有内容 <b>${res.deduped||0}</b>（哈希判重）
    · 扫描阶段跳过 <b>${skipped.length}</b> · 失败 <b>${failed.length}</b>`;
  if(srcFailed.length) html += ` · 源处置失败 <b>${srcFailed.length}</b>`;
  html += `</div>`;
  if((res.imported||0) > 0 && !(res.new||0) && (res.deduped||0) > 0){
    html += `<div class="muted" style="margin-top:4px">本次没有新增内容：${res.deduped} 个均为库内已有内容，已判重合并复用。</div>`;
  }
  (res.warnings||[]).forEach(w=>{ html += `<div class="muted" style="margin-top:4px;color:#e5c368">⚠ ${escapeHtml(w)}</div>`; });
  if(groups.length){
    html += `<details><summary>按目录分组（${groups.length} 组）</summary>
      <div style="max-height:160px;overflow:auto;padding-left:8px">`;
    groups.forEach(g=>{
      html += `<div>${escapeHtml(g.dir)} — ${g.count} 个 · 标签 ${escapeHtml((g.tags||[]).join(", "))}</div>`;
    });
    html += `</div></details>`;
  }
  const listBlock = (title, arr, fmt)=>{
    if(!arr || !arr.length) return "";
    return `<details><summary>${title}（${arr.length}）</summary>
      <div style="max-height:140px;overflow:auto;padding-left:8px">
      ${arr.map(fmt).join("")}</div></details>`;
  };
  html += listBlock("跳过清单", skipped,
    s=>`<div>${escapeHtml(s.path)} — ${escapeHtml(s.reason||"")}</div>`);
  html += listBlock("失败清单", failed,
    s=>`<div>${escapeHtml(s.path)} — ${escapeHtml(s.error||"")}</div>`);
  html += listBlock("源文件处置失败", srcFailed,
    s=>`<div>${escapeHtml(s.path)} — ${escapeHtml(s.error||"")}</div>`);
  box.className = "imp-banner";
  box.style.display = "block";
  box.innerHTML = html;
  box.querySelector(".imp-close").onclick = ()=>{ box.style.display="none"; };
}
async function pollImport(){
  try{
    const r = await fetch("/api/import/status");
    const d = await r.json();
    const im = d.import || {};
    window.__lastImport = im;
    const box = $("impProgress");
    const queued = im.queued || 0;
    // 服务端累计的本批次结果，前端直接用它做聚合，无需抢时窗口
    const results = im.results || [];
    // 队列未清空时，即使当前任务刚 done 也视为“仍在进行”，继续轮询等下一个开跑
    const active = (im.status==="running") || (queued > 0 && im.status!=="error");
    if(active){
      if(box){
        box.style.display="block";
        if(im.status==="running"){
          const p = im.progress||{};
          box.textContent = im.message || "导入中…";
          if(p.total){ box.textContent += `（${p.done||0}/${p.total}）`; }
        } else {
          box.textContent = "正在切换到下一个目录…";
        }
        if(results.length) box.textContent += ` ｜ 已完成 ${results.length} 个目录`;
        if(queued>0) box.textContent += ` ｜ 队列剩余 ${queued}`;
      }
      return;
    }
    // 全部结束（成功或失败）
    clearInterval(impPolling); impPolling=null;
    const st = $("impStart"); if(st) st.disabled=false;
    if(im.status==="error"){
      if(box){ box.style.display="block"; box.textContent = "导入失败：" + (im.error||"未知错误"); }
      renderImportBanner(null, im.error || "未知错误");
      toast("导入失败");
      return;
    }
    if(im.status==="done" || im.summary){
      if(box) box.style.display="none";
      const merged = mergeImportSummaries(results.length ? results : (im.summary?[im.summary]:[]));
      renderImportResult(merged);
      renderImportBanner(merged);
      toast(results.length>1 ? `全部导入完成（${results.length} 个目录）` : (im.message || "导入完成"));
      // 刷新浏览页（弹窗关着也照常刷新）
      loadStats(); loadTags(); load();
    }
  }catch(e){ /* 忽略轮询抖动 */ }
}
/* 开启/接管导入轮询；后台任务在跑时页面刷新后也能自动续上 */
function startImportPolling(){
  if(impPolling) clearInterval(impPolling);
  impPolling = setInterval(pollImport, 800);
  pollImport();
}
/* 页面加载：若已有后台导入任务，自动打开弹窗展示进度；若刚好已结束则展示总结横幅 */
(async function resumeImportIfRunning(){
  try{
    const r = await fetch("/api/import/status");
    const d = await r.json();
    const im = d.import || {};
    window.__lastImport = im;
    if(im.status==="running" || (im.queued||0) > 0){
      openImportModal(true);
    } else if(im.status==="done" && (im.summary || (im.results||[]).length)){
      renderImportBanner(mergeImportSummaries((im.results||[]).length ? im.results : [im.summary]));
    } else if(im.status==="error"){
      renderImportBanner(null, im.error || "未知错误");
    }
  }catch(e){ /* 忽略 */ }
})();
$("btnImport").onclick=()=>openImportModal(false);
$("impClose").onclick=()=>$("importModal").close();
$("importModal").addEventListener("click",e=>{ if(e.target===$("importModal")) $("importModal").close(); });
$("impBrowse").onclick=async ()=>{
  $("impBrowse").disabled=true;
  try{
    const r = await fetch("/api/pick-folder",{method:"POST"});
    const d = await r.json();
    if(d.ok && d.path){ $("impDir").value = d.path; }
    else toast("未选择目录，可手动粘贴绝对路径");
  }catch(e){ toast("打开目录选择框失败，请手动填写路径"); }
  finally{ $("impBrowse").disabled=false; }
};
$("impStart").onclick=async ()=>{
  const dir = $("impDir").value.trim();
  if(!dir){ toast("请填写或选择要导入的目录"); return; }
  const action = $("impAction").value;
  if(action==="delete" && !confirm("「删除」会把源文件移动进库，源目录中的原始文件将不再保留且不可恢复。\n确定继续？")) return;
  const tags = $("impTags").value.split(/[,，\s]+/).map(t=>t.trim()).filter(Boolean);
  $("impStart").disabled=true;
  $("impProgress").style.display="block"; $("impProgress").textContent="正在提交…";
  $("impResult").innerHTML="";
  try{
    const r = await fetch("/api/import",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:viewer.state.library, root:dir,
        manual_tags:tags, source_action:action})});
    const d = await r.json();
    if(!d.ok){ $("impStart").disabled=false; $("impProgress").style.display="none";
      toast(d.error||"启动导入失败"); return; }
    const banner=$("impBanner"); if(banner) banner.style.display="none";
    // 提交成功后可继续配置下一个目录：清空目录/标签，按钮恢复可用
    $("impDir").value=""; $("impTags").value="";
    $("impStart").disabled=false;
    $("impProgress").textContent = d.queued
      ? `已加入队列（前面还有 ${d.position} 个任务），可继续配置下一个目录`
      : "已开始导入，可继续配置下一个目录排队";
    startImportPolling();
  }catch(e){ $("impStart").disabled=false; toast("请求失败："+e.message); }
};

/* ===================== 导入下载（Telegram 回灌） =====================
 * 与「导入文件夹」独立：源是下载端暂存目录（含 index.sqlite + media/ + .thumbs/），
 * 后端调用 sync_to_media.run_ingest 搬文件并补 B 行；下载目录可在弹窗内修改并记住。 */
let tgPolling = null;

async function openTgImportModal(viewOnly){
  if(!viewOnly && (!viewer.state.library || viewer.state.library==="all")){
    toast("请先选择一个具体的库再回灌"); return;
  }
  $("tgLib").textContent = "目标库：" + currentLibName();
  if(!viewOnly){
    $("tgProgress").style.display="none"; $("tgProgress").textContent="";
    $("tgResult").innerHTML=""; $("tgStart").disabled=false;
  }
  $("tgImportModal").showModal();
  if(!$("tgDir").value){
    try{
      const r = await fetch("/api/telegram/status");
      const d = await r.json();
      if(d.source_dir) $("tgDir").value = d.source_dir;
    }catch(e){ /* 忽略 */ }
  }
  if(window.__tgRunning) startTgPolling();
}

function renderTgResult(im){
  const box = $("tgResult");
  const s = im.summary;
  if(!s){ box.innerHTML=""; return; }
  let html = `<div style="padding:10px 12px;border:1px solid var(--line);border-radius:10px">
    <div style="font-size:13px;line-height:1.9">
      源文件 <b>${s.source_files||0}</b> ·
      新增 <b>${s.added||0}</b> · 更新 <b>${s.updated||0}</b> · 跳过 <b>${s.skipped||0}</b><br>
      搬文件 <b>${s.moved||0}</b>（改名 ${s.renamed||0}，同内容清理 ${s.deduped||0}） ·
      缩略图 <b>${s.thumbs||0}</b> · 消息 <b>${s.messages||0}</b> · 文本 ${s.texts||0} · 云端已删 ${s.deleted||0}
    </div>`;
  const unrecorded = s.unrecorded || [];
  if(unrecorded.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      未登记 A 库记录（${unrecorded.length}）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">
      ${unrecorded.slice(0,200).map(p=>`<div>${escapeHtml(p)}</div>`).join("")}</div></details>`;
  }
  const failed = s.failed || [];
  if(failed.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      搬文件失败（${failed.length}，B 行已回滚）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">
      ${failed.slice(0,200).map(it=>`<div>${escapeHtml(it.path||"")}：${escapeHtml(it.error||"")}</div>`).join("")}</div></details>`;
  }
  const missing = s.missing || [];
  if(missing.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      缺文件跳过（${missing.length}）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">
      ${missing.slice(0,200).map(p=>`<div>${escapeHtml(p)}</div>`).join("")}</div></details>`;
  }
  box.innerHTML = html + `</div>`;
}

async function pollTg(){
  try{
    const r = await fetch("/api/telegram/status");
    const d = await r.json();
    const im = d.telegram || {};
    window.__tgRunning = im.status === "running";
    const box = $("tgProgress");
    if(im.status === "running"){
      if(box){
        box.style.display="block";
        const p = im.progress || {};
        const logs = im.logs || [];
        box.textContent = (p.total ? `回灌中 ${p.done||0}/${p.total}` : (logs[logs.length-1] || "回灌中…"));
      }
      return;
    }
    clearInterval(tgPolling); tgPolling=null;
    const st = $("tgStart"); if(st) st.disabled=false;
    if(im.status === "error"){
      if(box){ box.style.display="block"; box.textContent = "回灌失败：" + (im.error||"未知错误"); }
      toast("回灌失败：" + (im.error||"未知错误"));
      return;
    }
    if(im.status === "done" && im.summary){
      if(box) box.style.display="none";
      renderTgResult(im);
      toast(`回灌完成：新增 ${im.summary.added||0}，搬文件 ${im.summary.moved||0}`);
      loadStats(); loadTags(); load();
    }
  }catch(e){ /* 忽略轮询抖动 */ }
}

function startTgPolling(){
  if(tgPolling) clearInterval(tgPolling);
  tgPolling = setInterval(pollTg, 800);
  pollTg();
}

/* 页面加载：若已有回灌在跑，自动打开弹窗接管进度 */
(async function resumeTgIfRunning(){
  try{
    const r = await fetch("/api/telegram/status");
    const d = await r.json();
    const im = d.telegram || {};
    if(im.status === "running"){
      window.__tgRunning = true;
      openTgImportModal(true);
    }
  }catch(e){ /* 忽略 */ }
})();

$("btnTgImport").onclick = ()=>openTgImportModal(false);
$("tgClose").onclick = ()=>$("tgImportModal").close();
$("tgImportModal").addEventListener("click", e=>{
  if(e.target === $("tgImportModal")) $("tgImportModal").close();
});
$("tgBrowse").onclick = async ()=>{
  $("tgBrowse").disabled = true;
  try{
    const r = await fetch("/api/pick-folder", {method:"POST"});
    const d = await r.json();
    if(d.ok && d.path) $("tgDir").value = d.path;
    else toast("未选择目录，可手动粘贴绝对路径");
  }catch(e){ toast("打开目录选择框失败，请手动填写路径"); }
  finally{ $("tgBrowse").disabled = false; }
};
$("tgStart").onclick = async ()=>{
  const dir = $("tgDir").value.trim();
  if(!dir){ toast("请填写或选择下载目录"); return; }
  $("tgStart").disabled = true;
  $("tgProgress").style.display = "block";
  $("tgProgress").textContent = "正在提交…";
  $("tgResult").innerHTML = "";
  try{
    const r = await fetch("/api/telegram/import", {method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:viewer.state.library, source_dir:dir})});
    const d = await r.json();
    if(!d.ok){
      $("tgStart").disabled = false;
      $("tgProgress").style.display = "none";
      toast(d.error || "启动回灌失败");
      return;
    }
    window.__tgRunning = true;
    $("tgDir").value = d.source_dir || dir;
    startTgPolling();
  }catch(e){ $("tgStart").disabled = false; toast("请求失败：" + e.message); }
};

/* ===================== 视觉判重（媒体端） =====================
 * 方案见 docs/plans/视觉判重方案.md。分组页人工勾选，默认推荐保留项，
 * 其余勾「隐藏」；动作只影响展示/移入回收站，可逆，不阻断下载、不删 A 库。 */
const vstate = { groups: [], scanId: null, poll: null, busy: false,
                 page: 0, pages: 1, total: 0, pending: 0, loading: false,
                 status: "pending", counts: {pending: 0, done: 0, ignored: 0},
                 excludedOpen: new Set(), picks: new Map() };

function visualLibParam(){
  const id = viewer.state.library;
  return (id && id !== "all") ? String(id) : "";
}
/* 标签筛选下拉：填充当前库有内容的标签（含无标签项），保留已选值 */
async function loadVisualTags(){
  const sel = $("visualTag");
  if(!sel) return;
  const cur = sel.value||"";
  try{
    const r = await fetch("/api/tags?library="+encodeURIComponent(visualLibParam()));
    const {tags} = await r.json();
    const opts = (tags||[]).filter(t=>t.count>0)
      .sort((a,b)=>a.tag.localeCompare(b.tag,"zh"))
      .map(t=>`<option value="${escapeHtml(t.tag)}">${escapeHtml(t.tag)} (${t.count})</option>`);
    sel.innerHTML = `<option value="">全部标签</option>`
      + `<option value="__untagged__">无标签</option>` + opts.join("");
    sel.value = cur;
    if(sel.value !== cur) sel.value = "";   // 换库后原标签不存在则回到全部
  }catch(e){ /* 忽略 */ }
}
function vMetaLine(it){
  const bits = [];
  if(it.width && it.height) bits.push(`${it.width}×${it.height}`);
  if(it.bitrate) bits.push(`${Math.round(it.bitrate/1000)}kbps`);
  bits.push(fmtSize(it.size));
  if(it.duration) bits.push(fmtDuration(it.duration));
  bits.push(fmtDate(it.date));
  bits.push(it.state==="cold" ? "冷归档" : (it.exists_any ? "本地存在" : "本地缺失"));
  if(it.hamming!==undefined && it.hamming!==null) bits.push(`dHash ${it.hamming}`);
  return bits.map(escapeHtml).join(" · ");
}
const CONF_LABEL = {high:"高", mid:"中", low:"低"};
function confBadge(g){
  const lv = g.conf_level || "low";
  const cls = lv==="high" ? "ok" : (lv==="mid" ? "warn" : "");
  const title = (g.conf_reasons||[]).join(" · ");
  return `<span class="pill ${cls}" title="${escapeHtml(title)}">置信度 ${g.confidence||0}% · ${CONF_LABEL[lv]||"低"}</span>`;
}
function vCardHtml(it, keep, gidx){
  const isKeep = it.sha256===keep;
  const done = it.decision;
  const isVideo = it.kind==="video" || it.kind==="animation";
  const playable = isVideo && it.url && (it.exists_any ?? it.exists);
  const thumb = it.thumb ? `<img loading="lazy" src="${it.thumb}" alt="">` : `<div class="ph">${escapeHtml(KIND_LABEL[it.kind]||it.kind)}</div>`;
  const playBtn = playable
    ? `<button class="vplay" data-play="${escapeHtml(it.url)}" title="点击播放">▶</button>` : "";
  const tags = (it.tags||[]).slice(0,4).map(t=>`<span class="tag">${escapeHtml(t.split("/").pop())}</span>`).join("");
  const decBadge = done==="trashed" ? `<span class="pill err">已清理</span>`
    : done==="hidden" ? `<span class="pill warn">已隐藏</span>` : "";
  const sha = String(it.sha256||"");
  const shaLine = sha ? `<div class="muted" style="font-size:11px;margin-top:4px;font-family:ui-monospace,Consolas,monospace;word-break:break-all" title="${escapeHtml(sha)}">sha ${escapeHtml(sha.slice(0,16))}…</div>` : "";
  // 「保留 / 隐藏」是同一成员内互斥的单选；已处置成员或非待处置页签只展示当前决定，不可再改
  const hideChecked = done ? (done === "hidden" || done === "trashed") : !isKeep;
  const ctlDisabled = (done || vstate.status !== "pending") ? " disabled" : "";
  // 右上角叉：这条和组内其余内容无关，单独移出本组（不隐藏、不动文件）
  const excludeBtn = `<button class="vexclude" data-exclude="${escapeHtml(it.sha256)}" data-g="${gidx}"
    title="与组内其余内容无关，移出本组">×</button>`;
  return `<div class="vcard${isKeep?" keep":""}${done?" done":""}" data-g="${gidx}" data-sha="${escapeHtml(it.sha256)}">
    <div class="vthumb${playable?" playable":""}">${thumb}${excludeBtn}<div class="vbadges">${isKeep?'<span class="pill ok">推荐保留</span>':""}${decBadge}</div>${playBtn}</div>
    <div class="vmeta"><div class="t" title="${escapeHtml(it.name||'')}">${escapeHtml(it.name||'(无文件名)')}</div>
      <div class="muted" style="font-size:11.5px;margin-top:4px">${vMetaLine(it)}</div>
      <div style="margin-top:5px;min-height:16px">${tags}</div>
      <div class="muted" style="font-size:11px;margin-top:4px">硬链接路径 ${it.copies_paths} 条</div>
      ${shaLine}
      <div class="vctl">
        <label class="chk-inline"><input type="radio" name="act-${gidx}-${sha}" value="keep" ${isKeep?"checked":""}${ctlDisabled}> 保留</label>
        <label class="chk-inline"><input type="radio" name="act-${gidx}-${sha}" value="hide" ${hideChecked?"checked":""}${ctlDisabled}> 隐藏</label>
      </div>
    </div></div>`;
}
/* 已移出的成员：折叠展示，可一键移回本组 */
function vExcludedHtml(it, gidx){
  const thumb = it.thumb ? `<img loading="lazy" src="${it.thumb}" alt="">` : `<div class="ph">${escapeHtml(KIND_LABEL[it.kind]||it.kind)}</div>`;
  return `<div class="vcard excluded" data-sha="${escapeHtml(it.sha256)}">
    <div class="vthumb">${thumb}</div>
    <div class="vmeta"><div class="t" title="${escapeHtml(it.name||'')}">${escapeHtml(it.name||'(无文件名)')}</div>
      <div class="muted" style="font-size:11.5px;margin-top:4px">${vMetaLine(it)}</div>
      <div class="vctl"><button class="ghost" data-vact="unexclude" data-g="${gidx}"
        data-sha="${escapeHtml(it.sha256)}">移回本组</button></div>
    </div></div>`;
}
function renderVisualGroups(){
  const box = $("visualList");
  if(!vstate.groups.length){
    const empty = {
      pending: "没有待处置的疑似重复分组。若尚未扫描，点上方「开始扫描」。",
      done: "还没有已处置的分组。处理完的组会出现在这里。",
      ignored: "还没有标记为非重复的分组。",
    }[vstate.status] || "没有疑似重复分组。";
    box.innerHTML = `<div class="empty">${empty}</div>`;
  }else{
    box.innerHTML = vstate.groups.map((g,gidx)=>{
      const cards = g.items.map(it=>vCardHtml(it, g.keep, gidx)).join("");
      const tab = vstate.status;
      const ignoreBtn = g.ignored
        ? `<button class="ghost" data-vact="unignore" data-g="${gidx}">重新纳入判重</button>`
        : `<button class="ghost" data-vact="ignore" data-g="${gidx}" title="该组不是重复，移出判重列表（不隐藏内容、不动文件）">标记为非重复</button>`;
      // 已处置组：未清理的可以取消处置回到待处置；已清理的顺带从回收站拉回文件
      const nDecided = g.items.filter(it=>it.decision).length;
      const recoverBtn = (tab==="done" && nDecided)
        ? (g.trashed_count
            ? `<button class="ghost" data-vact="recover" data-g="${gidx}" title="从回收站还原文件并取消处置">恢复（回收站还原）</button>`
            : `<button class="ghost" data-vact="recover" data-g="${gidx}" title="取消处置，回到待处置">取消处置</button>`)
        : "";
      const nExc = (g.excluded||[]).length;
      const openExc = vstate.excludedOpen.has(g.full_key);
      const excBtn = nExc
        ? `<button class="ghost" data-vact="showexcluded" data-g="${gidx}">已移出 ${nExc} 项${openExc?" ▲":" ▼"}</button>` : "";
      const excPanel = (nExc && openExc)
        ? `<div class="vexcluded"><div class="muted" style="font-size:11.5px;margin:0 0 6px">
             以下内容已单独移出本组，不再参与判重；文件本身保持不变。</div>
            <div class="vcards">${g.excluded.map(it=>vExcludedHtml(it, gidx)).join("")}</div></div>`
        : "";
      const stateBadge = g.dissolved
        ? `<span class="pill warn">已移出</span>`
        : tab==="done" ? `<span class="pill ok">已处置</span>` : "";
      const headCount = g.dissolved
        ? `剩 ${g.items.length} 个内容`
        : `${g.items.length} 个内容`;
      return `<div class="vgroup${g.ignored?" ignored":""}">
        <div class="vgroup-head">
          <span>第 ${gidx+1} 组 · ${headCount} · ${escapeHtml(g.library_name||"")} · ${confBadge(g)}</span>
          <span class="acts">${stateBadge}${excBtn}${recoverBtn}${ignoreBtn}</span>
        </div>
        <div class="vcards">${cards}</div>${excPanel}</div>`;
    }).join("");
    restoreVisualPicks();
  }
  renderVisualMore();
}
/* 分组页的「保留 / 隐藏」人工勾选存在 vstate.picks（按组身份 group_key），
   这样点别的组（忽略、移出成员、翻页）触发整块重渲染后，本组的手动改选仍能还原，
   不会被服务端默认推荐保留项覆盖。 */
function visualPickKey(g){
  return g ? (g.full_key || g.group_key || "") : "";
}
function snapshotVisualPicks(){
  vstate.groups.forEach((g,gidx)=>{
    const key = visualPickKey(g);
    if(!key) return;
    vstate.picks.set(key, {keep: currentVisualKeep(gidx)});
  });
}
function restoreVisualPicks(){
  if(vstate.status !== "pending") return;   // 已处置/非重复页签的单选只做状态展示，不还原手动勾选
  vstate.groups.forEach((g,gidx)=>{
    const p = vstate.picks.get(visualPickKey(g));
    if(!p || !p.keep) return;    // 没有快照就沿用服务端默认（推荐保留项留 1、其余隐藏）
    if(!g.items.some(it=>it.sha256 === p.keep && !it.decision)) return;
    // 精确还原每条内容的「保留 / 隐藏」单选
    g.items.forEach(it=>{
      if(it.decision) return;      // 已处置成员的单选是禁用的状态展示，不参与还原
      setVisualAct(gidx, it.sha256, it.sha256 === p.keep ? "keep" : "hide");
    });
  });
}
/* 组内单选：每条内容「保留 / 隐藏」二选一且必须选一个，
   同时整组只允许一个「保留」；改选保留会把其余成员自动切到隐藏。 */
function visualActEl(gidx, sha, act){
  return document.querySelector(`input[name="act-${gidx}-${sha}"][value="${act}"]`);
}
function setVisualAct(gidx, sha, act){
  const keep = visualActEl(gidx, sha, "keep");
  const hide = visualActEl(gidx, sha, "hide");
  if(keep) keep.checked = act === "keep" && !keep.disabled;
  if(hide) hide.checked = act === "hide" && !hide.disabled;
}
function syncVisualKeep(gidx, keepSha){
  const g = vstate.groups[Number(gidx)];
  if(!g) return;
  g.items.forEach(it=>{
    if(it.sha256 === keepSha || it.decision) return;
    setVisualAct(gidx, it.sha256, "hide");
  });
}
/* 当前保留项被改选为隐藏时，自动把组内另一条未处置项提为保留，保证组内必有 1 个保留 */
function promoteVisualKeep(gidx, exceptSha){
  const g = vstate.groups[Number(gidx)];
  if(!g) return false;
  const next = g.items.find(it=>it.sha256 !== exceptSha && !it.decision);
  if(!next) return false;
  setVisualAct(gidx, next.sha256, "keep");
  return true;
}
function currentVisualKeep(gidx){
  const el = [...document.querySelectorAll(`input[name^="act-${gidx}-"]`)]
    .find(x=>x.value==="keep" && x.checked);
  return el ? el.name.slice(`act-${gidx}-`.length) : null;
}
/* 分页：首屏只取一页组，余下的按「加载更多」追加，避免一次拉全量把页面卡死 */
function renderVisualMore(){
  const box = $("visualList");
  let more = $("visualMore");
  if(!more){
    more = document.createElement("div");
    more.id = "visualMore";
    more.style.cssText = "text-align:center;margin:6px 0 0";
    box.after(more);
  }
  if(vstate.page < vstate.pages){
    more.style.display = "block";
    more.innerHTML = `<button class="ghost" id="visualMoreBtn"${vstate.loading?" disabled":""}>加载更多（已显示 ${vstate.groups.length} / ${vstate.total} 组）</button>`;
    $("visualMoreBtn").onclick = loadMoreVisualGroups;
  }else if(vstate.total > vstate.groups.length || vstate.total > 0){
    more.style.display = "block";
    more.innerHTML = `<span class="muted" style="font-size:12px">已显示全部 ${vstate.groups.length} 组</span>`;
  }else{
    more.style.display = "none";
    more.innerHTML = "";
  }
}
async function loadVisualGroups(){
  snapshotVisualPicks();      // groups 清空前先记下当前页的手动勾选
  vstate.page = 0; vstate.pages = 1; vstate.groups = [];
  await fetchVisualGroups(1);
}
async function loadMoreVisualGroups(){
  if(vstate.loading || vstate.page >= vstate.pages) return;
  snapshotVisualPicks();
  await fetchVisualGroups(vstate.page + 1);
}
async function fetchVisualGroups(page){
  // 重渲染前先把手动勾选记下来：点忽略/移出成员/翻页都会走这里
  snapshotVisualPicks();
  vstate.loading = true;
  const p = new URLSearchParams({status: vstate.status, page: String(page),
    order: $("visualOrder").value||"conf_desc"});
  const minConf = Number($("visualConf").value||0);
  if(minConf > 0) p.set("min_conf", String(minConf));
  const vtag = $("visualTag").value||"";
  if(vtag) p.set("tag", vtag);
  const lp = visualLibParam(); if(lp) p.set("library", lp);
  try{
    const d = await (await fetch("/api/visual/groups?"+p)).json();
    const batch = d.groups||[];
    vstate.groups = page<=1 ? batch : vstate.groups.concat(batch);
    vstate.page = d.page||page;
    vstate.pages = d.pages||1;
    vstate.total = d.total_groups||vstate.groups.length;
    vstate.pending = d.pending_groups||0;
    vstate.counts = {pending: d.pending_groups||0, done: d.done_groups||0,
                     ignored: d.ignored_groups||0};
    vstate.scanId = d.scan_id||vstate.scanId;
    renderVisualGroups();
    renderVisualCounts();
    const job = d.job||{};
    $("visualSub").textContent = vstate.scanId ? `批次 ${vstate.scanId}` : "";
    if(job.status==="running") $("visualStatus").textContent = job.message||"扫描中…";
    else if(job.summary && job.summary.unavailable) $("visualStatus").textContent = "未检测到 ffmpeg，视觉判重不可用";
    else if(job.summary) $("visualStatus").textContent = `上次扫描：${job.summary.groups||0} 组`;
    else $("visualStatus").textContent = "";
    // 角标：待处置组数
    const badge = $("visualBadge");
    if(badge){ badge.style.display = vstate.pending?"inline-block":"none"; badge.textContent = vstate.pending||""; }
  }catch(e){ /* 忽略 */ }
  finally{ vstate.loading = false; renderVisualMore(); }
}
function renderVisualCounts(){
  $("vCntPending").textContent = vstate.counts.pending||0;
  $("vCntDone").textContent = vstate.counts.done||0;
  $("vCntIgnored").textContent = vstate.counts.ignored||0;
  document.querySelectorAll("#visualStatusTabs button").forEach(b=>{
    b.classList.toggle("on", b.dataset.status === vstate.status);
  });
  // 隐藏/一键处理只对待处置组有意义；「清理已处置」与当前页签无关，有已处置组即可用
  const pend = vstate.status === "pending";
  ["visualApply","visualAuto"].forEach(id=>{ $(id).disabled = !pend; });
  $("visualTrash").disabled = !(vstate.counts.done > 0);
}
function switchVisualStatus(status){
  if(vstate.status === status) return;
  vstate.status = status;
  hideVisualAutoBox();
  renderVisualCounts();
  loadVisualGroups();
}
/* 组级忽略 / 取消忽略：只改分组页展示，不隐藏内容、不动文件 */
async function setVisualIgnored(gidx, ignored){
  const g = vstate.groups[Number(gidx)];
  if(!g) return;
  try{
    const r = await fetch("/api/visual/ignore",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:visualLibParam(),
        groups:[{group_key:g.group_key, items:g.items.map(it=>({sha256:it.sha256}))}],
        ignored})});
    const d = await r.json();
    if(!d.ok){ toast(d.error||"操作失败"); return; }
    toast(ignored ? "已标记为非重复（可在「非重复」中重新纳入判重）" : "已重新纳入判重，回到待处置");
    await loadVisualGroups();
    loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); }
}
/* 已处置组「取消处置 / 恢复」：清掉组内已决定的隐藏记录，回到待处置。
   若该组已清理过，同时把移入回收站的文件按原路径拉回原位。 */
async function recoverVisualGroup(gidx){
  const g = vstate.groups[Number(gidx)];
  if(!g) return;
  const shas = g.items.filter(it=>it.decision).map(it=>it.sha256);
  if(!shas.length){ toast("该组没有可恢复的处置记录"); return; }
  if(g.trashed_count && !confirm(
      `该组有 ${g.trashed_count} 个内容已被移入回收站，将按原路径还原文件并取消处置。继续？`)) return;
  try{
    const r = await fetch("/api/visual/recover",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:g.library_id, shas})});
    const d = await r.json();
    if(!d.ok){ toast(d.error||"恢复失败"); return; }
    const fail = (d.failed||[]).length;
    let msg = `已取消处置 ${d.cleared||0} 个内容`;
    if(d.restored_files) msg += `，从回收站还原 ${d.restored_files} 个文件`;
    if(fail) msg += `，${fail} 项未能还原（需手动从回收站取回）`;
    toast(msg);
    await loadVisualGroups();
    loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); }
}
/* 把单条内容移出所在分组（excluded=false 为移回），不隐藏、不动文件 */
async function excludeVisualMember(g, sha256, excluded=true){
  if(!g.full_key || !sha256) return;
  try{
    const r = await fetch("/api/visual/exclude",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:g.library_id, full_key:g.full_key,
        sha256, excluded})});
    const d = await r.json();
    if(!d.ok){ toast(d.error||"操作失败"); return; }
    toast(excluded ? "已移出本组，不再参与判重" : "已移回本组");
    await loadVisualGroups();
    loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); }
}
function stopVisualPoll(){ if(vstate.poll){ clearInterval(vstate.poll); vstate.poll=null; } }
async function pollVisualStatus(){
  try{
    const d = await (await fetch("/api/visual/status")).json();
    const job = d.visual||{};
    if(job.status==="running"){
      $("visualStatus").textContent = job.message || "扫描中…";
      $("visualScan").disabled = true;
      // 重开弹窗时任务还在跑：补上轮询，别让进度停在打开那一刻
      if(!vstate.poll) vstate.poll = setInterval(pollVisualStatus, 900);
      return;
    }
    $("visualScan").disabled = false;
    stopVisualPoll();
    if(job.status==="error"){ toast("扫描失败："+(job.error||"未知")); }
    await loadVisualGroups();
    if(job.status==="done"){ toast(job.message||"扫描完成"); loadStats(); loadTags(); load(); }
  }catch(e){ stopVisualPoll(); $("visualScan").disabled=false; }
}
async function startVisualScan(){
  const lp = visualLibParam();
  if(!lp){ toast("请先在顶部选择一个具体的库（视觉判重按库扫描）"); return; }
  $("visualScan").disabled = true;
  $("visualStatus").textContent = "正在启动扫描…";
  try{
    const r = await fetch("/api/visual/scan",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:lp})});
    const d = await r.json();
    if(!d.ok){ $("visualScan").disabled=false; toast(d.error||"启动失败"); return; }
    stopVisualPoll(); vstate.poll = setInterval(pollVisualStatus, 900); pollVisualStatus();
  }catch(e){ $("visualScan").disabled=false; toast("请求失败："+e.message); }
}
function collectVisualDecisions(){
  const out = [];
  vstate.groups.forEach((g,gidx)=>{
    if(g.ignored) return;   // 已忽略的组不参与隐藏/清理
    const keep = currentVisualKeep(gidx) || g.keep;
    const hide = g.items
      .filter(it=>!it.decision && it.sha256 !== keep)
      .filter(it=>{
        const el = visualActEl(gidx, it.sha256, "hide");
        return el && el.checked;
      })
      .map(it=>it.sha256);
    out.push({keep, hide});
  });
  return out;
}
async function applyVisual(){
  const groups = collectVisualDecisions();
  const totalHide = groups.reduce((n,g)=>n+g.hide.length,0);
  if(!totalHide){ toast("没有选中要隐藏的内容"); return; }
  try{
    const r = await fetch("/api/visual/apply",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:visualLibParam(), groups})});
    const d = await r.json();
    if(!d.ok){ toast(d.error||"应用失败"); return; }
    await loadVisualGroups();
    // 已处置的组默认退出列表，这里直接换出下一批待处置组
    toast(`已隐藏 ${d.updated||0} 个内容，组内标签统一（新增 ${d.tags_merged||0} 个标签），剩余待处置 ${vstate.pending} 组`);
    loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); }
}
/* 高置信一键处理：先 dry_run 预览，确认后才写决定（只隐藏，可「恢复全部」回滚） */
async function postVisualAuto(dryRun){
  const v = Number($("visualConf").value||0);
  const r = await fetch("/api/visual/apply_auto",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({library_id:visualLibParam(), dry_run:dryRun,
      min_conf: v >= 80 ? v : 95, max_groups: 200})});
  return r.json();
}
function hideVisualAutoBox(){
  const b = $("visualAutoBox"); b.style.display = "none"; b.innerHTML = "";
}
async function previewVisualAuto(){
  if(!visualLibParam()){ toast("请先在顶部选择一个具体的库（一键处理按库执行）"); return; }
  $("visualAuto").disabled = true;
  try{
    const d = await postVisualAuto(true);
    if(!d.ok){ toast(d.error||"预览失败"); return; }
    renderVisualAutoBox(d);
  }catch(e){ toast("请求失败："+e.message); }
  finally{ $("visualAuto").disabled = false; }
}
function renderVisualAutoBox(d){
  const box = $("visualAutoBox");
  const plan = d.plan||[];
  const sk = d.skipped||{};
  box.style.display = "block";
  if(!plan.length){
    box.innerHTML = `<div style="font-size:12.5px;line-height:1.7">
        没有达到置信度 ≥${d.min_conf||95}% 且可直接处理的组。<br>
        待处置 ${d.pending||0} 组：未达阈值 ${sk.low_conf||0} 组、成员过多 ${sk.too_many||0} 组，需人工复审。</div>
      <div style="text-align:right;margin-top:8px"><button class="ghost" id="visualAutoCancel">关闭</button></div>`;
    $("visualAutoCancel").onclick = hideVisualAutoBox;
    return;
  }
  const hidden = plan.reduce((n,p)=>n+p.hide.length,0);
  const rows = plan.slice(0,20).map(p=>{
    const thumbs = (p.items||[]).map(it=>`<span style="display:inline-flex;align-items:center;gap:4px;margin-right:10px">
        ${it.thumb?`<img src="${it.thumb}" alt="" style="width:40px;height:40px;object-fit:cover;border-radius:4px">`:""}
        <span class="muted" style="font-size:11px">${escapeHtml((it.name||"(无文件名)").slice(0,20))}${it.sha256===p.keep?"（保留）":""}</span>
      </span>`).join("");
    return `<div style="padding:6px 0;border-bottom:1px dashed var(--line)">
      <div style="font-size:12px">第 ${p.group_id} 组 · 置信度 ${p.confidence}% · 保留 ${escapeHtml(p.keep_name||"(无文件名)")} · 隐藏 ${p.hide.length} 个</div>
      <div style="margin-top:4px">${thumbs}</div></div>`;
  }).join("");
  box.innerHTML = `<div style="font-size:12.5px;line-height:1.7">
      将自动处理 <b>${plan.length}</b> 组高置信分组，隐藏 <b>${hidden}</b> 个内容（每组保留推荐项）。<br>
      另有未达阈值 ${sk.low_conf||0} 组、成员过多 ${sk.too_many||0} 组留待人工复审。
      ${plan.length>20?`<br>以下为前 20 组预览：`:""}</div>
    <div style="max-height:260px;overflow:auto;margin-top:8px">${rows}</div>
    <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:10px">
      <button class="ghost" id="visualAutoCancel">取消</button>
      <button class="primary" id="visualAutoDo">确认执行</button>
    </div>`;
  $("visualAutoCancel").onclick = hideVisualAutoBox;
  $("visualAutoDo").onclick = doVisualAuto;
}
async function doVisualAuto(){
  const btn = $("visualAutoDo"); if(btn) btn.disabled = true;
  try{
    const d = await postVisualAuto(false);
    if(!d.ok){ toast(d.error||"处理失败"); if(btn) btn.disabled = false; return; }
    hideVisualAutoBox();
    await loadVisualGroups();
    toast(`已自动处理 ${d.groups||0} 组，隐藏 ${d.updated||0} 个内容，组内标签统一（新增 ${d.tags_merged||0} 个标签），剩余待处置 ${vstate.pending} 组`);
    loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); if(btn) btn.disabled = false; }
}
async function restoreVisual(){
  // 分页后前端只持有已加载的组，恢复全部交给后端一次性清空该库决定行
  if(!confirm("恢复该库全部「隐藏 / 已清理」内容为正常展示？（已移入回收站的文件需自行取回）")) return;
  try{
    const r = await fetch("/api/visual/restore",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:visualLibParam(), all:true})});
    const d = await r.json();
    if(!d.ok){ toast(d.error||"恢复失败"); return; }
    toast(`已恢复 ${d.restored||0} 个内容展示（文件夹需自行从回收站取回）`);
    await loadVisualGroups(); loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); }
}
async function openVisualTrashConfirm(){
  if(!vstate.counts.done){ toast("还没有已处置的组可清理"); return; }
  let d;
  try{
    const r = await fetch("/api/visual/trash",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:visualLibParam(), status:"done", dry_run:true})});
    d = await r.json();
    if(!d.ok){ toast(d.error||"预览失败"); return; }
  }catch(e){ toast("请求失败："+e.message); return; }
  if(!d.contents){ toast("已处置组里没有可清理的内容"); return; }
  $("visualConfirmText").innerHTML =
    `将把「已处置」组中未保留的 <b>${d.contents}</b> 个内容（共 <b>${d.paths}</b> 条硬链接路径）` +
    `移入<b>回收站</b>，预计释放 <b>${fmtSize(d.freed||0)}</b>。<br>` +
    `cold/缺失的内容本地无文件，只做隐藏处理。<b>缩略图全部保留</b>，便于复查与还原。` +
    `<br>A 库下载记录保留，清理后不会重新下载；可从回收站还原。`;
  $("visualConfirmChk").checked = false;
  $("visualConfirmDo").disabled = true;
  $("visualConfirm").style.display = "block";
  $("visualConfirm")._groups = [];
}
async function doVisualTrash(){
  try{
    const r = await fetch("/api/visual/trash",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id:visualLibParam(), status:"done"})});
    const d = await r.json();
    if(!d.ok){ toast(d.error||"清理失败"); return; }
    $("visualConfirm").style.display = "none";
    const fail = (d.failed||[]).length;
    toast(`已移入回收站 ${d.moved||0} 个路径，释放 ${fmtSize(d.freed||0)}${fail?`，${fail} 条失败`:""}`);
    await loadVisualGroups(); loadStats(); loadTags(); load();
  }catch(e){ toast("请求失败："+e.message); }
}
$("btnVisual").onclick=async ()=>{
  if(!viewer.state.library || viewer.state.library==="all"){
    toast("请先在顶部选择一个具体的库（视觉判重按库扫描）"); return;
  }
  $("visualConfirm").style.display="none";
  hideVisualAutoBox();
  vstate.status = "pending";
  renderVisualCounts();
  $("visualModal").showModal();
  loadVisualTags();
  await loadVisualGroups();
  pollVisualStatus();
};
$("visualClose").onclick=()=>{ stopVisualPoll(); closeVisualPlayer(); $("visualModal").close(); };
$("visualModal").addEventListener("click",e=>{ if(e.target===$("visualModal")){ stopVisualPoll(); closeVisualPlayer(); $("visualModal").close(); } });
$("visualScan").onclick=startVisualScan;
document.querySelectorAll("#visualStatusTabs button").forEach(b=>{
  b.onclick = ()=>switchVisualStatus(b.dataset.status);
});
/* 视频确认：分组页只有缩略图不方便判断，点缩略图/播放按钮弹层直接播放原文件 */
function openVisualPlayer(url){
  if(!url) return;
  const box = $("visualPlayer");
  $("visualPlayerVideo").src = url;
  box.style.display = "flex";
}
function closeVisualPlayer(){
  const box = $("visualPlayer");
  box.style.display = "none";
  const v = $("visualPlayerVideo");
  v.pause(); v.removeAttribute("src"); v.load();
}
$("visualList").addEventListener("click",e=>{
  // 缩略图右上角叉：只把这一条移出所在分组，不隐藏、不动文件
  const exBtn = e.target.closest("button[data-exclude]");
  if(exBtn){
    e.preventDefault();
    e.stopPropagation();
    const g = vstate.groups[+exBtn.dataset.g];
    if(!g) return;
    excludeVisualMember(g, exBtn.dataset.exclude);
    return;
  }
  const btn = e.target.closest("button[data-vact]");
  if(btn){
    e.preventDefault();
    const act = btn.dataset.vact, gidx = +btn.dataset.g;
    if(act === "unexclude"){
      const g = vstate.groups[gidx];
      if(g){ vstate.excludedOpen.add(g.full_key); excludeVisualMember(g, btn.dataset.sha, false); }
      return;
    }
    if(act === "showexcluded"){
      const g = vstate.groups[gidx];
      if(g){
        if(vstate.excludedOpen.has(g.full_key)) vstate.excludedOpen.delete(g.full_key);
        else vstate.excludedOpen.add(g.full_key);
        renderVisualGroups();
      }
      return;
    }
    if(act === "recover"){ recoverVisualGroup(btn.dataset.g); return; }
    setVisualIgnored(btn.dataset.g, act === "ignore");
    return;
  }
  // 点播放按钮或可播放的缩略图区域 → 弹层播放
  const trigger = e.target.closest("[data-play]") ||
    e.target.closest(".vthumb.playable");
  if(!trigger) return;
  e.preventDefault();
  const url = trigger.dataset.play ||
    trigger.closest(".vcard")?.querySelector("[data-play]")?.dataset.play;
  openVisualPlayer(url);
});
$("visualPlayerClose").onclick=closeVisualPlayer;
$("visualPlayer").addEventListener("click",e=>{
  if(e.target === $("visualPlayer")) closeVisualPlayer();
});
/* 组内互斥：每条内容「保留 / 隐藏」必选其一，且整组只保留 1 个保留项 */
$("visualList").addEventListener("change",e=>{
  const t = e.target;
  if(t instanceof HTMLInputElement && t.type==="radio" && t.name.startsWith("act-")){
    const m = /^act-(\d+)-(.+)$/.exec(t.name);
    if(!m) return;
    const gidx = m[1], sha = m[2];
    if(t.value === "keep"){ syncVisualKeep(gidx, sha); return; }
    // 把原保留项改成隐藏时，自动把组内另一条提为保留，避免整组没有保留项
    if(currentVisualKeep(gidx)) return;
    if(!promoteVisualKeep(gidx, sha)) setVisualAct(gidx, sha, "keep");  // 无可选项则回退本次改选
  }
});
$("visualApply").onclick=applyVisual;
$("visualAuto").onclick=previewVisualAuto;
$("visualConf").addEventListener("change",()=>{ hideVisualAutoBox(); loadVisualGroups(); });
$("visualTag").addEventListener("change",()=>{ hideVisualAutoBox(); loadVisualGroups(); });
$("visualOrder").addEventListener("change",()=>{ hideVisualAutoBox(); loadVisualGroups(); });
$("visualRestore").onclick=restoreVisual;
$("visualTrash").onclick=openVisualTrashConfirm;
$("visualConfirmChk").addEventListener("change",e=>{ $("visualConfirmDo").disabled=!e.target.checked; });
$("visualConfirmCancel").onclick=()=>{ $("visualConfirm").style.display="none"; };
$("visualConfirmDo").onclick=doVisualTrash;

/* ===================== 导出（方案 docs/plans/导出与删除方案.md） =====================
 * 按标签树导出：选中标签按完整祖先路径建目录；同内容多标签按字典序首个命中。
 * 导出范围有两种来源：标签面板的「导出此标签」（按标签，含子标签），
 * 或工具栏「导出」（严格按批量选择勾中的内容）。 */
const expState = { tags: [], items: [], scopeText: "", poll: null, busy: false, canStart: false };

function expShasOfSelection(){
  return [...new Set([...viewer.sel.values()].map(it=>it.sha256).filter(Boolean))];
}
function expLibParam(){
  const id = viewer.state.library;
  return (id && id!=="all") ? String(id) : "";
}
function expMode(){ return document.querySelector('input[name="expMode"]:checked').value; }

async function openExportModal(tags){
  if(!expLibParam()){ toast("请先选择一个具体的库再导出"); return; }
  if(tags && tags.length){
    expState.tags = tags.slice();
    expState.items = [];
    expState.scopeText = `标签 ${tags.join("、")}（含子标签）`;
  }else{
    // 工具栏入口：严格按勾选的内容，不按标签扩大范围
    expState.tags = [];
    expState.items = expShasOfSelection();
    expState.scopeText = `已选 ${expState.items.length} 项（按内容自身标签归档）`;
    if(!expState.items.length){ toast("请先在批量选择中勾选要导出的内容"); return; }
  }
  $("expScope").textContent = expState.scopeText;
  $("expProgress").style.display = "none";
  $("expProgress").textContent = "";
  $("expResult").innerHTML = "";
  $("expStart").disabled = true;
  $("expPreview").innerHTML = '<span class="muted" style="font-size:12px">填写目标目录后自动预览…</span>';
  $("exportModal").showModal();
  if($("expDir").value.trim()) loadExportPreview();
}
function expModeLabel(m){
  return m==="mv" ? "移动（直接移出库内文件，不可撤销）" : "复制（库内文件不动）";
}
async function loadExportPreview(){
  const target = $("expDir").value.trim();
  const box = $("expPreview");
  if(!target){
    box.innerHTML = '<span class="muted" style="font-size:12px">填写目标目录后自动预览…</span>';
    return;
  }
  box.innerHTML = '<span class="muted" style="font-size:12px">正在统计…</span>';
  const qs = new URLSearchParams({library: expLibParam(),
    tags: expState.tags.join(","), items: expState.items.join(","),
    mode: expMode(), target});
  try{
    const r = await fetch("/api/export/preview?"+qs.toString());
    const d = await r.json();
    if(!d.ok){ box.innerHTML = `<span style="color:#f0a3a3;font-size:12.5px">${escapeHtml(d.error||"预览失败")}</span>`; return; }
    renderExportPreview(d);
  }catch(e){
    box.innerHTML = `<span style="color:#f0a3a3;font-size:12.5px">预览失败：${escapeHtml(e.message)}</span>`;
  }
}
function renderExportPreview(d){
  const box = $("expPreview");
  const t = d.totals || {};
  let html = `<div class="exp-tree">` +
    (d.tree||[]).map(n=>`<div style="padding-left:${(n.dir.split("/").length-1)*12}px">
      <span class="dir">${escapeHtml(n.dir.split("/").pop())}/</span>
      <span class="n">${n.contents} 项 · ${fmtSize(n.bytes)}</span></div>`).join("") +
    `</div>`;
  const skip = [];
  if(t.untagged) skip.push(`无标签 ${t.untagged}`);
  if(t.conflict) skip.push(`多标签冲突 ${t.conflict}`);
  if(t.cold) skip.push(`冷归档 ${t.cold}`);
  if(t.missing) skip.push(`本地缺失 ${t.missing}`);
  html += `<div class="exp-stat">共 <b>${t.contents||0}</b> 项 / <b>${t.files||0}</b> 个文件 /
    <b>${fmtSize(t.bytes||0)}</b> · 方式：${escapeHtml(expModeLabel(expMode()))}` +
    (skip.length ? `<br><span class="muted">跳过：${escapeHtml(skip.join("、"))}</span>` : "") + `</div>`;
  (d.warnings||[]).forEach(w=>{
    html += `<div class="muted" style="font-size:12px;margin-top:6px;color:#e5c368">⚠ ${escapeHtml(w)}</div>`;
  });
  if((d.conflicts||[]).length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      多标签归属明细（${d.conflicts.length}）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">` +
      d.conflicts.map(c=>`<div>${escapeHtml(c.sha.slice(0,8))} · ${escapeHtml(c.name||"")} ·
        命中 ${escapeHtml((c.tags||[]).join("、"))} → 归入 ${escapeHtml(c.chosen)}</div>`).join("") +
      `</div></details>`;
  }
  box.innerHTML = html;
  expState.canStart = t.contents > 0;
  $("expStart").disabled = !expState.canStart;
}
function renderExportResult(res){
  const box = $("expResult");
  if(!res){ box.innerHTML=""; return; }
  const p = res.purged || {};
  let html = `<div style="padding:10px 12px;border:1px solid var(--line);border-radius:10px;font-size:13px;line-height:1.9">
    已导出 <b>${res.exported||0}</b> 个文件 · <b>${fmtSize(res.bytes||0)}</b><br>
    目标：<span class="dir">${escapeHtml(res.target||"")}</span>`;
  if(res.mode==="mv"){
    html += `<br>已移动 <b>${res.verified||0}</b> · 库内清理
      <b>${p.removed_paths||0}</b> 条路径 / <b>${p.removed_thumbs||0}</b> 个缩略图 ·
      释放 <b>${fmtSize(p.freed||0)}</b>`;
  }
  html += `</div>`;
  const failed = res.failed || [];
  if(failed.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      失败清单（${failed.length}）</summary><div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">` +
      failed.map(f=>`<div>${escapeHtml(f.dst||f.src||"")} — ${escapeHtml(f.error||"")}</div>`).join("") +
      `</div></details>`;
  }
  box.innerHTML = html;
}
async function pollExport(){
  try{
    const r = await fetch("/api/export/status");
    const d = await r.json();
    const job = d.job || {};
    const box = $("expProgress");
    if(job.status === "running"){
      box.style.display = "block";
      const p = job.progress || {};
      box.textContent = job.message || "导出中…";
      if(p.total) box.textContent += `（${p.done||0}/${p.total}）`;
      return;
    }
    clearInterval(expState.poll); expState.poll = null; expState.busy = false;
    $("expStart").disabled = !expState.canStart;
    $("expCancel").textContent = "取消";
    if(job.status === "error"){
      box.style.display = "block";
      box.textContent = "导出失败：" + (job.error || "未知错误");
      toast("导出失败");
      return;
    }
    if(job.status === "done"){
      box.style.display = "none";
      renderExportResult(job.summary);
      toast("导出完成");
      loadStats(); loadTags(); load();
    }
  }catch(e){ /* 忽略轮询抖动 */ }
}
function startExportPolling(){
  if(expState.poll) clearInterval(expState.poll);
  expState.poll = setInterval(pollExport, 1500);
  pollExport();
}
$("btnExport").onclick=()=>openExportModal(null);
$("expClose").onclick=()=>$("exportModal").close();
$("exportModal").addEventListener("click",e=>{ if(e.target===$("exportModal")) $("exportModal").close(); });
$("expCancel").onclick=()=>{ $("exportModal").close(); };
$("expBrowse").onclick=async ()=>{
  $("expBrowse").disabled=true;
  try{
    const r = await fetch("/api/pick-folder",{method:"POST"});
    const d = await r.json();
    if(d.ok && d.path){ $("expDir").value = d.path; loadExportPreview(); }
    else toast("未选择目录，可手动粘贴绝对路径");
  }catch(e){ toast("打开目录选择框失败，请手动填写路径"); }
  finally{ $("expBrowse").disabled=false; }
};
let expPreviewTimer=null;
$("expDir").addEventListener("input",()=>{
  clearTimeout(expPreviewTimer);
  expPreviewTimer=setTimeout(loadExportPreview, 400);
});
document.querySelectorAll('input[name="expMode"]').forEach(el=>{
  el.addEventListener("change",()=>{ if($("exportModal").open) loadExportPreview(); });
});
$("expStart").onclick=async ()=>{
  const target = $("expDir").value.trim();
  if(!target){ toast("请填写或选择导出目标目录"); return; }
  const mode = expMode();
  if(mode==="mv" && !confirm("移动导出会直接把库内文件移到目标目录并清理库索引（不可撤销）；\n库内同一内容的其它硬链接与缩略图会移入回收站。\n继续？")) return;
  $("expStart").disabled = true;
  $("expProgress").style.display = "block";
  $("expProgress").textContent = "正在提交…";
  $("expResult").innerHTML = "";
  try{
    const r = await fetch("/api/export/start",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id: expLibParam(), tags: expState.tags,
        items: expState.items, target, mode, delete_source: mode==="mv"})});
    const d = await r.json();
    if(!d.ok){ $("expStart").disabled=false; $("expProgress").style.display="none";
      toast(d.error||"启动导出失败"); return; }
    startExportPolling();
  }catch(e){ $("expStart").disabled=false; toast("请求失败："+e.message); }
};

/* ===================== 转移到另一个库 =====================
 * 按标签把源库内容复制进目标库（实体 + 缩略图 + 标签），源库只读。
 * 目标库已有同内容时只合并标签，不重复占空间。
 * 范围来源同导出：工具栏严格按勾选内容，标签面板按标签（含子标签）。 */
const xferState = { tags: [], items: [], scopeText: "", poll: null, busy: false, canStart: false };

function xferMode(){ return $("xferMode").value === "cp" ? "cp" : "mv"; }

function syncXferModeHint(){
  const mv = xferMode() === "mv";
  $("xferHint").textContent = mv
    ? "移动会把实体文件、缩略图与标签一并搬到目标库，并清理源库里该内容的其余硬链接"
    : "复制不会改动源库；目标库已存在的相同内容只合并标签，不重复占空间";
}

async function loadTransferTargets(){
  const sel = $("xferTarget");
  const srcId = expLibParam();
  const {libraries} = await fetchLibraries();
  const options = libraries.filter(l=>l.id!==srcId);
  sel.innerHTML = options.length
    ? options.map(l=>`<option value="${l.id}">${escapeHtml(l.name)}${l.exists?"":"（离线）"}</option>`).join("")
    : '<option value="">没有其它库可转移</option>';
  return options;
}

async function openTransferModal(tags){
  if(!expLibParam()){ toast("请先选择一个具体的库再转移"); return; }
  if(tags && tags.length){
    xferState.tags = tags.slice();
    xferState.items = [];
    xferState.scopeText = `标签 ${tags.join("、")}（含子标签）`;
  }else{
    // 工具栏入口：严格按勾选的内容，不按标签扩大范围
    xferState.tags = [];
    xferState.items = expShasOfSelection();
    xferState.scopeText = `已选 ${xferState.items.length} 项`;
    if(!xferState.items.length){ toast("请先在批量选择中勾选要转移的内容"); return; }
  }
  $("xferScope").textContent = xferState.scopeText;
  $("xferMode").value = "mv";
  syncXferModeHint();
  $("xferProgress").style.display = "none";
  $("xferProgress").textContent = "";
  $("xferResult").innerHTML = "";
  $("xferStart").disabled = true;
  xferState.canStart = false;
  $("xferPreview").innerHTML = '<span class="muted" style="font-size:12px">正在统计…</span>';
  $("transferModal").showModal();
  const options = await loadTransferTargets();
  if(!options.length){
    $("xferPreview").innerHTML =
      '<span style="color:#f0a3a3;font-size:12.5px">至少需要两个媒体库才能转移</span>';
    return;
  }
  loadTransferPreview();
}

async function loadTransferPreview(){
  const box = $("xferPreview");
  const targetId = $("xferTarget").value;
  if(!targetId){
    box.innerHTML = '<span class="muted" style="font-size:12px">请选择目标库</span>';
    return;
  }
  box.innerHTML = '<span class="muted" style="font-size:12px">正在统计…</span>';
  try{
    const r = await fetch("/api/transfer/preview",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id: expLibParam(), target_library_id: targetId,
        tags: xferState.tags, items: xferState.items, mode: xferMode()})});
    const d = await r.json();
    if(!d.ok){
      box.innerHTML = `<span style="color:#f0a3a3;font-size:12.5px">${escapeHtml(d.error||"预览失败")}</span>`;
      return;
    }
    renderTransferPreview(d);
  }catch(e){
    box.innerHTML = `<span style="color:#f0a3a3;font-size:12.5px">预览失败：${escapeHtml(e.message)}</span>`;
  }
}

function renderTransferPreview(d){
  const box = $("xferPreview");
  const t = d.totals || {};
  const mv = (d.mode || "mv") === "mv";
  const skip = [];
  if(t.cold) skip.push(`冷归档 ${t.cold}`);
  if(t.missing) skip.push(`本地缺失 ${t.missing}`);
  if(t.text) skip.push(`纯文本 ${t.text}`);
  const need = d.need_bytes != null ? d.need_bytes : (t.bytes||0);
  let html = `<div class="exp-stat">将${mv?"移动":"复制"} <b>${t.contents||0}</b> 个内容 ·
    <b>${t.files||0}</b> 个文件 / <b>${fmtSize(t.bytes||0)}</b>` +
    (t.merge ? ` · 其中 <b>${t.merge}</b> 个目标库已存在（只合并标签${mv?"、源库照常清理":""}）` : "") +
    (mv && need < (t.bytes||0)
      ? `<br><span class="muted">同卷直接改名，目标盘实际只需 ${fmtSize(need)}</span>` : "") +
    (skip.length ? `<br><span class="muted">跳过：${escapeHtml(skip.join("、"))}</span>` : "") +
    `</div>`;
  (d.warnings||[]).forEach(w=>{
    html += `<div class="muted" style="font-size:12px;margin-top:6px;color:#e5c368">⚠ ${escapeHtml(w)}</div>`;
  });
  const items = d.items || [];
  if(items.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      明细（前 ${items.length} 项）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">` +
      items.map(it=>`<div>${escapeHtml(it.name||"")} · ${fmtSize(it.size||0)}` +
        (it.merge ? ' · <span class="muted">合并标签</span>' : "") + `</div>`).join("") +
      `</div></details>`;
  }
  box.innerHTML = html;
  xferState.canStart = (t.contents||0) > 0;
  $("xferStart").disabled = !xferState.canStart;
}

function renderTransferResult(res){
  const box = $("xferResult");
  if(!res){ box.innerHTML = ""; return; }
  let html = `<div style="padding:10px 12px;border:1px solid var(--line);border-radius:10px;font-size:13px;line-height:1.9">
    已${res.mode==="mv"?"移动":"复制"} <b>${res.copied||0}</b> 个内容 · <b>${fmtSize(res.bytes||0)}</b><br>
    合并标签 <b>${res.merged||0}</b> 个（目标库已有相同内容）<br>` +
    (res.mode==="mv" && res.purged
      ? `源库已清理 <b>${res.purged.removed_paths||0}</b> 条路径 ·
         <b>${res.purged.removed_thumbs||0}</b> 张缩略图 · 释放 <b>${fmtSize(res.purged.freed||0)}</b><br>`
      : "") +
    `目标库：<span class="dir">${escapeHtml(res.target||"")}</span></div>`;
  const purgeFailed = (res.purged && res.purged.failed) || [];
  if(purgeFailed.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      源库清理未完成（${purgeFailed.length}，内容已在目标库，源侧残留可重跑清理）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:120px;overflow:auto;padding-left:8px">` +
      purgeFailed.map(f=>`<div>${escapeHtml(f.path||"")} — ${escapeHtml(f.error||"")}</div>`).join("") +
      `</div></details>`;
  }
  const failed = res.failed || [];
  if(failed.length){
    html += `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
      失败清单（${failed.length}）</summary>
      <div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">` +
      failed.map(f=>`<div>${escapeHtml(f.dst||f.src||"")} — ${escapeHtml(f.error||"")}</div>`).join("") +
      `</div></details>`;
  }
  box.innerHTML = html;
}

async function pollTransfer(){
  try{
    const r = await fetch("/api/transfer/status");
    const d = await r.json();
    const job = d.job || {};
    const box = $("xferProgress");
    if(job.status === "running"){
      box.style.display = "block";
      const p = job.progress || {};
      box.textContent = job.message || "转移中…";
      if(p.total) box.textContent += `（${p.done||0}/${p.total}）`;
      return;
    }
    clearInterval(xferState.poll); xferState.poll = null; xferState.busy = false;
    $("xferStart").disabled = !xferState.canStart;
    $("xferCancel").textContent = "取消";
    if(job.status === "error"){
      box.style.display = "block";
      box.textContent = "转移失败：" + (job.error || "未知错误");
      toast("转移失败");
      return;
    }
    if(job.status === "done"){
      box.style.display = "none";
      renderTransferResult(job.summary);
      toast("转移完成");
      loadStats(); loadTags(); load();
    }
  }catch(e){ /* 忽略轮询抖动 */ }
}

function startTransferPolling(){
  if(xferState.poll) clearInterval(xferState.poll);
  xferState.poll = setInterval(pollTransfer, 1500);
  pollTransfer();
}

$("btnTransfer").onclick=()=>openTransferModal(null);
$("xferClose").onclick=()=>$("transferModal").close();
$("transferModal").addEventListener("click",e=>{ if(e.target===$("transferModal")) $("transferModal").close(); });
$("xferCancel").onclick=()=>$("transferModal").close();
$("xferTarget").addEventListener("change",()=>{ if($("transferModal").open) loadTransferPreview(); });
$("xferMode").addEventListener("change",()=>{ syncXferModeHint();
  if($("transferModal").open) loadTransferPreview(); });
$("xferStart").onclick=async ()=>{
  const targetId = $("xferTarget").value;
  if(!targetId){ toast("请选择目标库"); return; }
  xferState.busy = true;
  $("xferStart").disabled = true;
  $("xferPreview").innerHTML = "";
  $("xferProgress").style.display = "block";
  $("xferProgress").textContent = "正在提交…";
  $("xferResult").innerHTML = "";
  try{
    const r = await fetch("/api/transfer/start",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({library_id: expLibParam(), target_library_id: targetId,
        tags: xferState.tags, items: xferState.items, mode: xferMode()})});
    const d = await r.json();
    if(!d.ok){ $("xferStart").disabled=false; $("xferProgress").style.display="none";
      toast(d.error||"启动转移失败"); return; }
    startTransferPolling();
  }catch(e){ $("xferStart").disabled=false; toast("请求失败："+e.message); }
};

/* ===================== 删除 =====================
 * 默认回收站；永久删除需输入 DELETE。一切以内容 sha 为单位：同内容全部硬链接一起删。 */
const delState = { items: null, tags: [], includeCold: false, poll: null };

function delMode(){ return document.querySelector('input[name="delMode"]:checked').value; }

async function openDeleteModal(items, tags){
  if(!expLibParam()){ toast("请先选择一个具体的库再删除"); return; }
  delState.items = items && items.length ? items : null;
  delState.tags = (tags && tags.length) ? tags.slice() : [];
  delState.includeCold = false;
  if(!delState.items && !delState.tags.length){
    // 工具栏入口：严格按勾选的内容；按标签删除走标签面板的「删除此标签内容」
    delState.items = [...viewer.sel.values()].map(it=>({sha256:it.sha256, path:it.path}));
    if(!delState.items.length){ toast("请先在批量选择中勾选要删除的内容"); return; }
  }
  $("delScope").textContent = delState.tags.length
    ? `标签 ${delState.tags.join("、")}（含子标签）`
    : `已选 ${delState.items.length} 项`;
  document.querySelector('input[name="delMode"][value="trash"]').checked = true;
  $("delConfirmRow").style.display = "none";
  $("delConfirm").value = "";
  $("delColdBox").style.display = "none";
  $("delColdBox").innerHTML = "";
  $("delProgress").style.display = "none";
  $("delResult").innerHTML = "";
  $("delStart").disabled = false;
  $("delPreview").innerHTML = '<span class="muted" style="font-size:12px">正在统计…</span>';
  $("deleteModal").showModal();
  await loadDeletePreview();
}
function delBody(extra){
  const body = {library_id: expLibParam(), include_cold: delState.includeCold};
  if(delState.tags.length) body.tags = delState.tags;
  else body.items = delState.items;
  return Object.assign(body, extra||{});
}
async function loadDeletePreview(){
  try{
    const r = await fetch("/api/delete/preview",{method:"POST",
      headers:{"Content-Type":"application/json"}, body:JSON.stringify(delBody())});
    const d = await r.json();
    if(!d.ok){
      $("delPreview").innerHTML = `<span style="color:#f0a3a3">${escapeHtml(d.error||"统计失败")}</span>`;
      $("delStart").disabled = true; return;
    }
    renderDeletePreview(d);
  }catch(e){
    $("delPreview").innerHTML = `<span style="color:#f0a3a3">统计失败：${escapeHtml(e.message)}</span>`;
    $("delStart").disabled = true;
  }
}
function renderDeletePreview(d){
  const t = d.totals || {};
  $("delPreview").innerHTML = `共 <b>${t.contents||0}</b> 个内容 ·
    <b>${t.paths||0}</b> 个文件路径 · <b>${fmtSize(t.bytes||0)}</b>` +
    (t.text ? ` · 纯文本 ${t.text} 条` : "") +
    (t.cold && !delState.includeCold ? `<br><span class="muted">另有冷归档 ${t.cold} 项默认跳过</span>` : "");
  const cold = d.cold_items || [];
  const box = $("delColdBox");
  if(cold.length){
    box.style.display = "block";
    box.innerHTML = `<div class="cold-box">
      <label class="chk-inline" style="color:#f0a3a3">
        <input type="checkbox" id="delColdChk" ${delState.includeCold?"checked":""}>
        我确认这些内容在归档包内仍有备份，允许清除账本记录（${cold.length} 项）</label>
      <div style="margin-top:6px;max-height:100px;overflow:auto">` +
      cold.slice(0,50).map(c=>`<div>${escapeHtml(c.name||c.sha.slice(0,8))}</div>`).join("") +
      `</div></div>`;
    $("delColdChk").addEventListener("change", async e=>{
      delState.includeCold = e.target.checked;
      await loadDeletePreview();
    });
  }else{
    box.style.display = "none"; box.innerHTML = "";
  }
  $("delStart").disabled = !(t.contents > 0);
}
function renderDeleteResult(res){
  const box = $("delResult");
  if(!res){ box.innerHTML=""; return; }
  const failed = res.failed || [];
  box.innerHTML = `<div style="padding:10px 12px;border:1px solid var(--line);border-radius:10px;font-size:13px;line-height:1.9">
    已删除 <b>${res.contents||0}</b> 个内容 / <b>${res.removed_paths||0}</b> 条路径 /
    <b>${res.removed_thumbs||0}</b> 个缩略图 · 释放 <b>${fmtSize(res.freed||0)}</b>
    ${res.permanent ? "<br><span style='color:#f0a3a3'>已永久删除，不可恢复</span>"
                    : "<br><span class='muted'>已移入回收站，可从系统回收站恢复</span>"}
  </div>` +
  (failed.length ? `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px">
    失败清单（${failed.length}）</summary><div style="font-size:12px;line-height:1.7;max-height:160px;overflow:auto;padding-left:8px">` +
    failed.map(f=>`<div>${escapeHtml(f.path||"")} — ${escapeHtml(f.error||"")}</div>`).join("") +
    `</div></details>` : "");
}
async function pollDelete(){
  try{
    const r = await fetch("/api/delete/status");
    const d = await r.json();
    const job = d.job || {};
    const box = $("delProgress");
    if(job.status === "running"){
      box.style.display = "block";
      const p = job.progress || {};
      box.textContent = job.message || "删除中…";
      if(p.total) box.textContent += `（${p.done||0}/${p.total}）`;
      return;
    }
    clearInterval(delState.poll); delState.poll = null;
    $("delStart").disabled = false;
    if(job.status === "error"){
      box.style.display = "block";
      box.textContent = "删除失败：" + (job.error || "未知错误");
      toast("删除失败");
      return;
    }
    if(job.status === "done"){
      box.style.display = "none";
      renderDeleteResult(job.summary);
      toast("删除完成");
      viewer.sel.clear(); renderGrid(); syncSelUI();
      loadStats(); loadTags(); load();
    }
  }catch(e){ /* 忽略轮询抖动 */ }
}
function startDeletePolling(){
  if(delState.poll) clearInterval(delState.poll);
  delState.poll = setInterval(pollDelete, 1000);
  pollDelete();
}
$("btnDelete").onclick=()=>openDeleteModal(null,null);
$("delClose").onclick=()=>$("deleteModal").close();
$("deleteModal").addEventListener("click",e=>{ if(e.target===$("deleteModal")) $("deleteModal").close(); });
$("delCancel").onclick=()=>$("deleteModal").close();
document.querySelectorAll('input[name="delMode"]').forEach(el=>{
  el.addEventListener("change",()=>{
    const perm = delMode()==="permanent";
    $("delConfirmRow").style.display = perm ? "" : "none";
    if(!perm) $("delConfirm").value = "";
  });
});
$("delStart").onclick=async ()=>{
  const permanent = delMode()==="permanent";
  if(permanent && $("delConfirm").value.trim() !== "DELETE"){
    toast("永久删除需要输入 DELETE 确认"); return;
  }
  const n = (delState.items && delState.items.length) || delState.tags.join("、");
  if(!confirm(permanent
      ? `确定永久删除 ${typeof n==="number" ? n+" 项" : "标签 "+n+" 下的内容"}？不可恢复。`
      : `确定把 ${typeof n==="number" ? n+" 项" : "标签 "+n+" 下的内容"} 移入回收站？`)) return;
  $("delStart").disabled = true;
  $("delProgress").style.display = "block";
  $("delProgress").textContent = "正在提交…";
  $("delResult").innerHTML = "";
  try{
    const r = await fetch("/api/delete/start",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(delBody({permanent, confirm: permanent ? "DELETE" : ""}))});
    const d = await r.json();
    if(!d.ok){ $("delStart").disabled=false; $("delProgress").style.display="none";
      toast(d.error||"启动删除失败"); return; }
    startDeletePolling();
  }catch(e){ $("delStart").disabled=false; toast("请求失败："+e.message); }
};

/* 页面加载：若已有导出/删除任务在跑，接管轮询（关闭弹窗后依然可见侧栏状态） */
(async function resumeExportDelete(){
  try{
    const [e1, e2] = await Promise.all([fetch("/api/export/status"), fetch("/api/delete/status")]);
    const [a, b] = await Promise.all([e1.json(), e2.json()]);
    if((a.job||{}).status === "running") startExportPolling();
    if((b.job||{}).status === "running") startDeletePolling();
  }catch(e){ /* 忽略 */ }
})();
