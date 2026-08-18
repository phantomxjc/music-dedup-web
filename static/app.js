// -*- coding: utf-8 -*-
const $ = (s) => document.querySelector(s);
const fmtTime = (s) => `${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`;
const fmtSize = (b) => b==null?'-':(b>1048576?(b/1048576).toFixed(1)+'M':Math.round(b/1024)+'K');

const socket = io();
let groups = []; let curGroup = -1; let curIdx = 0;
let playingPath = null; let audio = new Audio();
let durMs = 0; let posTimer = null;

// ---------- 环境 ----------
fetch('/api/env').then(r=>r.json()).then(e=>{
  $('#envFfmpeg').textContent = e.ffmeg? '已找到':'未找到'; $('#dotFfmpeg').classList.toggle('on',!!e.ffmeg);
  $('#envFpcalc').textContent = e.fpcalc? '已找到':'未找到'; $('#dotFpcalc').classList.toggle('on',!!e.fpcalc);
  $('#envDir').textContent = e.music_dir || '(未配置)';
  if(e.music_dir) $('#folder').value = e.music_dir;
}).catch(()=>{});

// ---------- 扫描 ----------
$('#btnScan').addEventListener('click', ()=>{
  const fd = $('#folder').value.trim();
  const body = {mode:$('#mode').value, use_ai:$('#useAi').checked, folder:fd};
  setMsg('请求扫描...','');
  fetch('/api/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
    .then(r=>r.json()).then(j=>{ if(!j.ok) setMsg(j.msg||'启动失败','danger'); else setMsg('扫描任务已启动...',''); })
    .catch(e=>setMsg('请求失败:'+e,'danger'));
});

function setMsg(t, kind){ $('#pmsg').innerHTML = t; if(kind==='danger') $('#pmsg').style.color='var(--danger)'; else $('#pmsg').style.color=''; }

socket.on('progress', d=>{
  $('#pbar > i').style.width = (Math.min(100,d.p*100))+'%';
  setMsg(d.msg||'');
});
socket.on('log', d=>{ if(d.line) console.log('[srv]',d.line); });
socket.on('done', d=>{
  $('#pbar > i').style.width = '100%';
  groups = d.groups||[]; renderGroups();
  const ac = (d.auto_checked||[]).length;
  setMsg(`✅ 完成！共 ${groups.length} 组${ac? `（自动勾选 ${ac} 个多余副本待删，无损格式优先）`:''}`,'ok');
  if(ac){ groups.forEach(g=>{ g.items.forEach(it=>{ if(d.auto_checked.includes(it.path)) toggleCheck(it.path,true,false); }); }); rerenderFileChks(); }
});
function renderGroups(){
  const el = $('#groupList'); $('#groupCnt').textContent = `${groups.length} 组`;
  if(!groups.length){ el.innerHTML = `<div class="empty" style="min-height:120px;"><div class="ic">📁</div><p>未发现重复组。</p></div>`; return; }
  el.innerHTML = groups.map((g,i)=>{
    const it=g.items[0]||{}; const ai=g.items.some(x=>x.ai_verdict==='正确');
    return `<div class="g-item" data-i="${i}">
      <div class="gn">${esc(it.final||it.raw||('组'+(i+1))} <span class="badge">${g.count} 首</span>${ai? '<span class="ai">✅AI</span>':''}</div>
      <div class="gm"><span>${esc(it.artist||'')}</span><span>${esc(it.format||'').toUpperCase()}</span></div></div>`;
  }).join('');
  el.querySelectorAll('.g-item').forEach(div=>div.addEventListener('click',()=>selectGroup(+div.dataset.i)));
}
function selectGroup(i){
  curGroup=i; curIdx=0; $('.g-item.active')?.classList.remove('active');
  $('#groupList').querySelector(`.g-item[data-i="${i}"]`)?.classList.add('active');
  const g = groups[i]; if(!g) return;
  const body=$('#fileBody'); body.innerHTML = g.items.map((it,idx)=>{
    const chk = checkSet.has(it.path)? '☑️':'☐';
    const aiV = it.ai_verdict||(it.ai_group||'');
    return `<tr data-path="${escAttr(it.path)}" data-idx="${idx}">
      <td class="chkcell">${chk}</td>
      <td><span class="fmt ${it.format||''}">${(it.format||'-').toUpperCase()}</span></td>
      <td>${esc(it.title||'')}</td><td>${esc(it.raw||'')}</td><td>${esc(it.final||'')}</td>
      <td>${esc(it.artist||'')}</td>
      <td class="aiok">${aiV? '✅':'--'}</td><td>${esc(it.ai_group||'')}</td>
      <td>${it.ai_conf? (it.ai_conf*100).toFixed(0)+'%':'--'}</td>
      <td style="max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escAttr(it.ai_reason||'')}">${esc((it.ai_reason||'').slice(0,18))}</td>
      <td>${fmtSize(it.size)}</td><td>${it.duration? fmtTime(it.duration):'--'}</td>
      <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escAttr(it.path)}">${esc(it.path)}</td></tr>`;
  }).join('');
  body.querySelectorAll('tr').forEach(tr=>{
    tr.addEventListener('click', e=>{
      if(e.target.classList.contains('chkcell')||e.target.tagName==='TD'&&e.target.cellIndex===0) { toggleCheck(tr.dataset.path); rerenderFileChks(); return; }
      const idx=+tr.dataset.idx; playAt(curGroup,idx);
    });
  });
}
function rerenderFileChks(){ if(curGroup<0) return; const g=groups[curGroup]; if(!g) return;
  $('#fileBody').querySelectorAll('tr').forEach(tr=>{ const p=tr.dataset.path; tr.firstElementChild.textContent = checkSet.has(p)? '☑️':'☐'; }); }

// ---------- 勾选 / 删除 ----------
const checkSet = new Set();
function toggleCheck(path, force, rerender=true){ if(force===true) checkSet.add(path); else if(force===false) checkSet.delete(path); else checkSet.has(path)? checkSet.delete(path):checkSet.add(path); if(rerender) rerenderFileChks(); }

$('#btnKeep').addEventListener('click', ()=>{
  if(curGroup<0) return alert('请先选择一个重复组');
  const paths = (groups[curGroup].items||[]).map(x=>x.path);
  fetch('/api/keepone',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths})})
    .then(r=>r.json()).then(j=>{ if(!j.ok) return alert(j.msg); j.checked.forEach(p=>checkSet.add(p)); rerenderFileChks(); setMsg(`仅留一个：标记 ${j.checked.length} 个副本待删（无损优先+体积最大）`,'ok'); }).catch(e=>alert(e));
});
$('#btnDelAll').addEventListener('click', ()=>{
  const arr=[...checkSet]; if(!arr.length) return alert('没有勾选任何文件');
  if(!confirm(`将删除 ${arr.length} 个勾选文件（移入回收站），确定？`)) return;
  fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:arr})})
    .then(r=>r.json()).then(j=>{ if(!j.ok) return alert(j.msg); checkSet.clear(); groups=j.groups||[]; renderGroups(); $('#fileBody').innerHTML=''; setMsg(`✅ 已删除 ${j.deleted} 个文件，剩余 ${groups.length} 组`,'ok'); }).catch(e=>alert(e));
});
$('#btnScrapeSel').addEventListener('click', ()=>{
  const arr=[...checkSet]; if(!arr.length) return alert('请先勾选要补全的文件');
  fetch('/api/scraper/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:arr})})
    .then(r=>r.json()).then(j=>{ if(!j.ok) return alert(j.msg); groups=j.groups||[]; renderGroups(); setMsg(`✅ 已补全 ${j.scraped} 个文件元数据`,'ok'); if(curGroup>=0) selectGroup(curGroup); }).catch(e=>alert(e));
});

// ---------- 播放 ----------
function playAt(gi, idx){
  const g=groups[gi]; if(!g||!g.items[idx]) return;
  const it=g.items[idx]; playingPath=it.path; curGroup=gi; curIdx=idx;
  audio.src = '/api/audio?path='+encodeURIComponent(it.path);
  audio.play().then(()=>{ $('#playBtn').textContent='⏸'; $('#now').innerHTML=esc(it.final||it.raw||it.name)+` <small>${esc(it.artist||'')}</small>`; }).catch(()=>{ /* 不支持则忽略 */ });
  audio.addEventListener('loadedmetadata', ()=>{ durMs = (audio.duration||0)*1000; $('#tot').textContent=fmtTime(audio.duration||0); }, {once:true});
  startPosTimer();
}
function startPosTimer(){ stopPosTimer(); posTimer=setInterval(()=>{ if(!audio.duration) return; const c=audio.currentTime||0; $('#cur').textContent=fmtTime(c); $('#pRange').value=Math.min(1000,c/(audio.duration||1)*1000); },250); }
function stopPosTimer(){ if(posTimer){clearInterval(posTimer);posTimer=null;} }
audio.addEventListener('ended', ()=>{ /* 可扩展自动下一曲 */ });
$('#playBtn').addEventListener('click', ()=>{ if(!playingPath) return; if(audio.paused) audio.play().then(()=>$('#playBtn').textContent='⏸'); else {audio.pause();$('#playBtn').textContent='▶️';} });
$('#stopBtn').addEventListener('click', ()=>{ audio.pause(); audio.currentTime=0; $('#playBtn').textContent='▶️'; $('#cur').textContent='00:00'; $('#pRange').value=0; });
$('#prev').addEventListener('click', ()=>{ if(curGroup<0) return; const g=groups[curGroup]; playAt(curGroup,(curIdx-1+g.items.length)%g.items.length); });
$('#next').addEventListener('click', ()=>{ if(curGroup<0) return; const g=groups[curGroup]; playAt(curGroup,(curIdx+1)%g.items.length); });
$('#pRange').addEventListener('input', e=>{ if(audio.duration) audio.currentTime = (e.target.value/1000)*audio.duration; });

// ---------- 配置弹窗 ----------
function openModal(id){ document.getElementById(id).classList.add('show'); }
function closeModals(){ document.querySelectorAll('.modal-bg').forEach(m=>m.classList.remove('show')); }
document.querySelectorAll('.modal-bg').forEach(m=>m.addEventListener('click',e=>{ if(e.target===m) closeModals(); }));

$('#btnAiCfg').addEventListener('click', ()=>{ openModal('aiModal'); loadAiCfg(); });
$('#btnScrapeCfg').addEventListener('click', ()=>{ openModal('scModal'); loadScCfg(); });
$('#aiSave').addEventListener('click', ()=>{
  const b={api_key:$('#aiKey').value.trim(), base_url:$('#aiBase').value.trim(), model:$('#aiModel').value.trim(), reasoning_effort:$('#aiReason').value};
  fetch('/api/ai/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).then(r=>r.json()).then(j=>{ if(j.ok){$('#aiMsg').textContent='✅ 已保存';setTimeout(closeModals,600);} });
});
$('#aiTest').addEventListener('click', ()=>{ fetch('/api/ai/test',{method:'POST'}).then(r=>r.json()).then(j=>$('#aiMsg').textContent=(j.ok?'✅ ':'❌ ')+j.msg); });
function loadAiCfg(){ fetch('/api/ai/config').then(r=>r.json()).then(j=>{ if(!j.ok) return; const c=j.config||{}; $('#aiBase').value=c.base_url||''; $('#aiModel').value=c.model||''; $('#aiReason').value=c.reasoning_effort||'low'; }); }
function loadScCfg(){ fetch('/api/scraper/config').then(r=>r.json()).then(j=>{ if(!j.ok) return; const c=j.config||{}; $('#scPrefer').value=c.prefer||'auto'; $('#scCover').checked=!!c.download_cover; }); }
$('#scSave').addEventListener('click', ()=>{ const b={enable:$('#useScrape').checked, prefer:$('#scPrefer').value, download_cover:$('#scCover').checked}; fetch('/api/scraper/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).then(r=>r.json()).then(j=>{ if(j.ok) setTimeout(closeModals,400); }); });

// ---------- 工具 ----------
function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function escAttr(s){ return esc(s).replace(/'/g,'&#39;'); }
