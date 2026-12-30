"""HTML pages for Center business analytics: interactive /analytics dashboard and printable /report."""

ANALYTICS_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PineaMeter Center · 收视洞察大屏</title>
<style>
body{margin:0;background:#0f141a;color:#e8edf2;font-family:-apple-system,"PingFang SC",sans-serif;font-size:14px}
.wrap{max-width:1440px;margin:0 auto;padding:22px 20px}
a{color:#93c5fd;text-decoration:none}
h1{font-size:21px;margin:0 0 6px}h2{font-size:15px;margin:24px 0 10px;color:#93c5fd;font-weight:600}
.sub{color:#8b98a5;font-size:12.5px}
input,select{background:#171e26;border:1px solid #2a3541;border-radius:6px;color:#e8edf2;padding:7px 10px;font-size:13px}
button{background:#24a87a;border:0;border-radius:6px;color:#fff;padding:7px 12px;font-weight:600;cursor:pointer}
button.ghost{background:#1f2933;color:#cbd5e1;padding:6px 10px;font-size:12px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 14px;align-items:center}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(175px,1fr));gap:10px;margin:12px 0}
.card{background:#151b22;border:1px solid #232d38;border-radius:8px;padding:12px 14px}
.card .k{font-size:12px;color:#8b98a5}.card .v{font-size:22px;font-weight:700;margin-top:5px}.card .n{font-size:11.5px;color:#8b98a5;margin-top:4px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(430px,1fr));gap:18px}
.panel{background:#151b22;border:1px solid #232d38;border-radius:8px;padding:14px 16px}
table{width:100%;border-collapse:collapse;background:#151b22;border-radius:8px}
th,td{padding:7px 9px;border-bottom:1px solid #232d38;text-align:left;font-size:12.5px;vertical-align:middle}
th{background:#1b242e;color:#94a3b2;font-weight:600}
.muted{color:#8b98a5;font-size:12px}
.hbar-row{display:flex;align-items:center;gap:10px;margin:7px 0}
.hbar-label{width:132px;flex-shrink:0;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hbar-track{flex:1;background:#1b242e;height:20px;border-radius:4px;position:relative;overflow:hidden}
.hbar-fill{background:#3b82f6;height:20px;border-radius:4px}
.hbar-val{width:130px;text-align:right;font-size:12.5px;flex-shrink:0}
.mock-banner{background:#2b2110;border:1px solid #b45309;color:#fcd34d;padding:9px 14px;border-radius:8px;margin:10px 0;font-weight:600;font-size:13px}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:middle}
.stk{display:flex;height:12px;border-radius:3px;overflow:hidden;background:#232d38;min-width:130px}
.scroll{overflow-x:auto}
</style></head><body><div class="wrap">
<div class="bar" style="justify-content:space-between;margin-top:0">
  <div>
    <h1>PineaMeter Center <span class="muted">收视洞察大屏</span></h1>
    <div class="sub">家庭多设备观众聚合 · 频道份额 · 时段偏好 · 情绪与姿态画像（<a href="/">← 返回设备群管理台</a>）</div>
  </div>
  <div class="bar" style="margin:0"><button class="ghost" onclick="openReport()">打开汇报页（可打印 / 存 PDF）→</button></div>
</div>
<div id="mockBanner" class="mock-banner" style="display:none">MOCK 模拟数据模式：本页数字来自内置模拟器（非真实观众测量），仅用于产品功能与汇报流程演示。</div>
<div class="bar">
  <input id="tok" type="password" placeholder="Admin Token（与设备管理台共用）" style="width:270px">
  <button onclick="saveTok();reloadAll()">连接 / 刷新</button>
  <select id="winH" onchange="loadHistorical()">
    <option value="6">历史窗口：近 6 小时</option>
    <option value="24" selected>历史窗口：近 24 小时</option>
    <option value="48">历史窗口：近 48 小时</option>
  </select>
  <label class="muted"><input type="checkbox" id="auto" checked style="width:auto"> 5 秒自动刷新</label>
  <span id="msg" class="muted"></span>
</div>
<div class="cards" id="cards"></div>

<div class="grid2">
  <div class="panel">
    <h2 style="margin-top:0">此刻大家在看哪个台（最新数据秒人数占比，合计 100%）</h2>
    <div id="snapInfo" class="muted" style="margin-bottom:8px"></div>
    <div id="snapBars"></div>
  </div>
  <div class="panel">
    <h2 style="margin-top:0">最近 60 秒频道收视排行（收视份额 / 平均同时人数）</h2>
    <div id="nowInfo" class="muted" style="margin-bottom:8px"></div>
    <div class="scroll"><table id="nowTable"></table></div>
  </div>
</div>

<h2>分时段 × 热门频道热力图（哪个时段看什么台的人多）</h2>
<div id="heatSummary" class="muted" style="margin-bottom:8px"></div>
<div class="scroll"><table id="heatTable" style="font-size:12px"></table></div>

<h2>各频道观众画像：表情、姿态与专注度</h2>
<div class="panel" style="margin-bottom:10px;padding:10px 14px">
  <div class="muted" style="margin-bottom:5px">姿态色例：
    <span class="sw" style="background:#3b82f6"></span>坐姿
    <span class="sw" style="background:#22c55e;margin-left:10px"></span>站立
    <span class="sw" style="background:#f59e0b;margin-left:10px"></span>躺卧
    <span class="sw" style="background:#64748b;margin-left:10px"></span>其它/不明
  </div>
  <div class="muted">表情色例：
    <span class="sw" style="background:#22c55e"></span>开心
    <span class="sw" style="background:#60a5fa;margin-left:10px"></span>平静
    <span class="sw" style="background:#f59e0b;margin-left:10px"></span>惊讶
    <span class="sw" style="background:#a78bfa;margin-left:10px"></span>低落
    <span class="sw" style="background:#f87171;margin-left:10px"></span>皱眉
    <span class="sw" style="background:#475569;margin-left:10px"></span>其它
  </div>
</div>
<div class="scroll"><table id="profTable"></table></div>

<h2>数据汇报与导出</h2>
<div class="bar">
  <button onclick="downloadCsv('channel_share')">导出频道收视份额 CSV</button>
  <button onclick="downloadCsv('hourly_channel')">导出分时段×频道 CSV</button>
  <button onclick="downloadCsv('channel_profile')">导出观众画像 CSV</button>
  <button class="ghost" onclick="openReport()">查看 / 打印汇报页</button>
  <span class="muted">CSV 带 UTF-8 BOM，可直接用 Excel 打开中文。</span>
</div>
</div>
<script>
let tok='', timer=null;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmtT(sec){if(!sec)return '-';return new Date(sec*1000).toLocaleTimeString('zh-CN',{hour12:false})}
const P_COLORS={sitting:'#3b82f6',standing:'#22c55e',lying:'#f59e0b',other:'#64748b'};
const E_COLORS={happy:'#22c55e',neutral:'#60a5fa',surprised:'#f59e0b',sad:'#a78bfa',frown:'#f87171',other:'#475569'};

function initTok(){
  const q=new URLSearchParams(location.search);const qt=q.get('token');
  tok=(qt||localStorage.getItem('pm_admin_token')||'').trim();
  if(qt){localStorage.setItem('pm_admin_token',qt);history.replaceState({},'',location.pathname)}
  document.getElementById('tok').value=tok;
}
function saveTok(){tok=document.getElementById('tok').value.trim();localStorage.setItem('pm_admin_token',tok)}
async function api(path){
  const r=await fetch(path,{headers:{'X-Admin-Token':tok}});
  const t=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error('HTTP '+r.status+' '+(t.error||''));return t;
}
function barsHtml(items){
  if(!items||!items.length)return '<div class="muted">暂无数据（确认设备正在上传 viewer_seconds，或启用 mock 模式）</div>';
  const maxP=Math.max(1,...items.map(x=>x.people_pct||0));
  return items.slice(0,12).map(x=>{
    const w=Math.max(1,Math.min(100,(x.people_pct||0)/maxP*100));
    return '<div class="hbar-row"><div class="hbar-label" title="'+esc(x.label)+'">'+esc(x.label)+'</div>'+
      '<div class="hbar-track"><div class="hbar-fill" style="width:'+w.toFixed(1)+'%"></div></div>'+
      '<div class="hbar-val">'+esc(x.people)+' 人 · '+esc(x.people_pct)+'%</div></div>';
  }).join('');
}
function stackBar(dist,colors){
  const order=Object.keys(colors);
  const segs=order.map(k=>'<div style="width:'+Math.max(0,Math.min(100,dist[k]||0)).toFixed(1)+'%;background:'+colors[k]+'"></div>').join('');
  return '<div class="stk">'+segs+'</div>';
}
async function loadRealtime(){
  const ov=await api('/api/admin/analytics/overview?window_s=60');
  const nw=await api('/api/admin/analytics/channels/now?window_s=60');
  if(ov.mock_mode)document.getElementById('mockBanner').style.display='block';
  const k=ov.kpis, tc=ov.top_channel_now;
  const cards=[
    ['最新数据秒在看总人数',k.current_viewers_latest_second+' 人','窗口平均同时在看 '+k.current_viewers_window_avg+' 人'],
    ['此刻最热频道（Top1）',tc?(esc(tc.label)):'-',tc?('在该秒 '+tc.people+' 人 · 占 '+tc.people_pct+'%'):'暂无'],
    ['当前份额领先频道（60s）',nw.channels.length?esc(nw.channels[0].label):'-',nw.channels.length?('份额 '+ (nw.channels[0].share_pct!=null?nw.channels[0].share_pct+'%':'-') +' · 均 '+nw.channels[0].avg_concurrent_people+' 人'):''],
    ['窗口累计观众时长',k.window_viewer_hours+' 小时','统计窗口 '+k.window_seconds+' 秒'],
    ['在线设备 / 覆盖家庭',k.devices_online+' / '+k.devices_total+' 台',k.households_total+' 个家庭 · 窗口活跃家庭 '+k.window_active_households+' 个'],
    ['数据新鲜度',ov.snapshot.data_age_s!=null?('延迟 '+ov.snapshot.data_age_s+'s'):'-','受板端封口延迟与上传间隔影响']
  ];
  document.getElementById('cards').innerHTML=cards.map(c=>'<div class="card"><div class="k">'+c[0]+'</div><div class="v" style="font-size:20px">'+c[1]+'</div><div class="n">'+c[2]+'</div></div>').join('');
  const s=ov.snapshot;
  document.getElementById('snapInfo').textContent='快照秒桶：'+s.time_label+'（unix '+ (s.ts_sec||'-') +'）· 该秒合计 '+s.total_people+' 人 · 跨台百分比不重复计数';
  document.getElementById('snapBars').innerHTML=barsHtml(s.channels);
  document.getElementById('nowInfo').textContent='统计窗口截至 '+fmtT(nw.max_ts)+'（'+nw.effective_seconds+' 秒有效窗口）· 份额% = 已锁定频道观众·秒占比（合计 100%）';
  document.getElementById('nowTable').innerHTML='<tr><th>#</th><th>频道</th><th>平均同时人数</th><th>收视份额</th><th>家庭数</th><th>窗口触达人数</th><th>面向屏幕</th></tr>'+
    nw.channels.slice(0,12).map(r=>'<tr><td>'+r.rank+'</td><td>'+esc(r.label)+(r.is_unlocked?'':'')+'</td><td>'+r.avg_concurrent_people+'</td><td>'+(r.share_pct!=null?r.share_pct+'%':'单列')+'</td><td>'+r.households+'</td><td>'+r.window_reach_viewers+'</td><td>'+r.facing_tv_pct+'%</td></tr>').join('');
}
async function loadHistorical(){
  const h=document.getElementById('winH').value;
  const [hm, pf]=await Promise.all([
    api('/api/admin/analytics/time-heatmap?hours='+h+'&top_channels=8'),
    api('/api/admin/analytics/audience-profile?hours='+h)
  ]);
  // Summary sentence: peak hour & morning/news highlight
  const nonEmpty=(hm.rows||[]).filter(r=>r.total_identified_person_s>0);
  if(nonEmpty.length){
    const peak=nonEmpty.slice().sort((a,b)=>b.total_identified_person_s-a.total_identified_person_s)[0];
    const topTxt=(peak.top3||[]).map(t=>esc(t.label)+' '+t.share_pct+'%').join('、');
    document.getElementById('heatSummary').innerHTML='观众最高峰时段：<b style="color:#e8edf2">'+esc(peak.label)+'</b>（总平均 '+peak.avg_people_total+' 人）· 该时段热门：'+topTxt+'　｜　单元格 % 为该小时频道份额，下方数字为该小时平均同时人数';
  }else{
    document.getElementById('heatSummary').textContent='所选时段暂无汇总数据';
  }
  let ht='<tr><th>时段</th><th>平均总人数</th>'+hm.channels.map(c=>'<th>'+esc(c.label)+'</th>').join('')+'<th>该时段 Top 频道</th></tr>';
  ht+=hm.rows.map(r=>{
    const tds=hm.channels.map(c=>{
      const cell=r.cells[c.channel_key]||{share_pct:0,avg_people:0};
      const a=Math.min(0.62,Math.max(0,cell.share_pct)/45);
      return '<td style="background:rgba(59,130,246,'+a.toFixed(2)+');text-align:right">'+cell.share_pct+'%<br><span style="font-size:10.5px;color:#cbd5e1">'+cell.avg_people+'人</span></td>';
    }).join('');
    const t3=(r.top3||[]).slice(0,2).map(t=>esc(t.label)+' '+t.share_pct+'%').join(' / ')||'-';
    return '<tr><td style="white-space:nowrap">'+esc(r.label)+'</td><td style="text-align:right">'+r.avg_people_total+'</td>'+tds+'<td style="font-size:11.5px;color:#cbd5e1">'+t3+'</td></tr>';
  }).join('');
  document.getElementById('heatTable').innerHTML=ht;

  let pt='<tr><th>频道</th><th>平均人数</th><th>份额%</th><th>姿态分布</th><th>主要姿态</th><th>表情分布</th><th>主要表情</th><th>面向屏幕%</th><th>看手机%</th><th>距离(m)</th></tr>';
  pt+=pf.profiles.map(r=>{
    const pp=(r.posture_top||[]).map(x=>esc(x.label)+' '+x.pct+'%').join(' · ')||'-';
    const ep=(r.expression_top||[]).map(x=>esc(x.label)+' '+x.pct+'%').join(' · ')||'-';
    return '<tr><td>'+esc(r.label)+'</td><td>'+r.avg_concurrent_people+'</td><td>'+(r.share_pct!=null?r.share_pct:'-')+'</td>'+
      '<td>'+stackBar(r.posture_pct,P_COLORS)+'</td><td style="font-size:11.5px">'+pp+'</td>'+
      '<td>'+stackBar(r.expression_pct,E_COLORS)+'</td><td style="font-size:11.5px">'+ep+'</td>'+
      '<td>'+r.facing_tv_pct+'%</td><td>'+r.phone_gaze_pct+'%</td><td>'+(r.avg_distance_m!=null?r.avg_distance_m:'-')+'</td></tr>';
  }).join('');
  document.getElementById('profTable').innerHTML=pt;
}
async function reloadAll(){
  try{
    document.getElementById('msg').textContent='加载中…';
    await loadRealtime();
    await loadHistorical();
    document.getElementById('msg').textContent='已更新 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
  }catch(e){
    document.getElementById('msg').textContent='请求失败：'+e.message+'（请检查 Admin Token）';
  }
}
async function downloadCsv(kind){
  try{
    const h=document.getElementById('winH').value;
    const r=await fetch('/api/admin/analytics/export.csv?kind='+kind+'&hours='+h,{headers:{'X-Admin-Token':tok}});
    if(!r.ok)throw new Error('HTTP '+r.status);
    const b=await r.blob();
    const u=URL.createObjectURL(b);const a=document.createElement('a');
    a.href=u;a.download=kind+'_'+h+'h_'+new Date().toISOString().slice(0,10)+'.csv';
    document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(u);
  }catch(e){alert('导出失败：'+e.message)}
}
function openReport(){
  const h=document.getElementById('winH').value;
  window.open('/report?hours='+h,'_blank');
}
initTok();
if(tok){reloadAll()}else{document.getElementById('msg').textContent='请输入 Admin Token 后点击「连接 / 刷新」'}
timer=setInterval(()=>{if(tok&&document.getElementById('auto').checked){loadRealtime().catch(()=>{})}},5000);
</script></body></html>
"""

REPORT_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PineaMeter 收视数据汇报</title>
<style>
body{margin:0;background:#eef2f6;color:#1f2937;font-family:-apple-system,"PingFang SC",sans-serif;font-size:13px;line-height:1.5}
.page{max-width:960px;margin:20px auto;background:#fff;padding:32px 38px;border:1px solid #d8dee8;border-radius:6px}
h1{font-size:22px;margin:0 0 4px;color:#0f172a}
h2{font-size:15px;margin:22px 0 8px;color:#1e3a8a;border-left:4px solid #2563eb;padding-left:8px}
.sub{color:#64748b;font-size:12px}
table{width:100%;border-collapse:collapse;margin:6px 0 10px}
th,td{padding:6px 8px;border:1px solid #dbe2ec;text-align:left;font-size:12px;vertical-align:top}
th{background:#f1f5f9;color:#334155;font-weight:600}
tr{break-inside:avoid}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}
.kpi{border:1px solid #dbe2ec;border-radius:4px;padding:10px 12px}
.kpi .k{font-size:11px;color:#64748b}.kpi .v{font-size:20px;font-weight:700;color:#0f172a;margin-top:3px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
input,select{border:1px solid #cbd5e1;border-radius:4px;padding:6px 9px;font-size:13px;color:#0f172a;background:#fff}
button{background:#2563eb;color:#fff;border:0;border-radius:4px;padding:7px 12px;font-weight:600;cursor:pointer}
button.ghost{background:#f1f5f9;color:#334155;border:1px solid #cbd5e1}
.mock{background:#fef3c7;border:1px solid #d97706;color:#92400e;padding:8px 12px;margin:10px 0;font-weight:600;border-radius:4px}
.note{font-size:11.5px;color:#475569}
@page{size:A4;margin:13mm}
@media print{
  body{background:#fff;margin:0}
  .page{border:0;border-radius:0;box-shadow:none;margin:0;padding:0;max-width:none}
  .no-print{display:none !important}
  *{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
</style></head><body><div class="page">
<div class="toolbar no-print">
  <input id="tok" type="password" placeholder="Admin Token（默认读取已保存令牌）" style="width:240px">
  <select id="hours"><option value="6">近 6 小时</option><option value="24" selected>近 24 小时</option><option value="48">近 48 小时</option></select>
  <button onclick="loadReport()">生成 / 刷新报告</button>
  <button onclick="window.print()">打印 / 另存为 PDF</button>
  <a href="/analytics" style="color:#2563eb;font-size:12px;margin-left:8px">← 返回收视大屏</a>
  <span id="msg" class="sub"></span>
</div>
<div id="doc"><div class="sub">正在加载报告数据…（请确认已填写 Admin Token）</div></div>
</div>
<script>
let tok='';
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function initTok(){
  const q=new URLSearchParams(location.search);const qt=q.get('token');
  tok=(qt||localStorage.getItem('pm_admin_token')||'').trim();
  if(qt){localStorage.setItem('pm_admin_token',qt);history.replaceState({},'',location.pathname+(location.search?location.search.replace(/([?&])token=[^&]*&?/, '$1').replace(/[?&]$/,''):''))}
  document.getElementById('tok').value=tok;
  const qh=q.get('hours');if(qh)document.getElementById('hours').value=qh;
}
async function loadReport(){
  tok=document.getElementById('tok').value.trim();localStorage.setItem('pm_admin_token',tok);
  const h=document.getElementById('hours').value;
  document.getElementById('msg').textContent='生成中…';
  try{
    const r=await fetch('/api/admin/analytics/report?hours='+h,{headers:{'X-Admin-Token':tok}});
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||('HTTP '+r.status));
    render(d);document.getElementById('msg').textContent='已生成';
  }catch(e){document.getElementById('doc').innerHTML='<p style="color:#b91c1c">加载失败：'+esc(e.message)+'（请检查 Admin Token 是否正确）</p>';document.getElementById('msg').textContent=''}
}
function topStr(arr){return (arr||[]).map(x=>esc(x.label)+' '+x.pct+'%').join('；')||'-'}
function render(d){
  const k=d.overview.kpis, tc=d.overview.top_channel_now, s=d.overview.snapshot;
  const snapRows=(s.channels||[]).slice(0,8).map(c=>'<tr><td>'+esc(c.label)+'</td><td>'+c.people+'</td><td>'+c.people_pct+'%</td></tr>').join('');
  const chRows=d.top_channels.map((r,i)=>'<tr><td>'+(i+1)+'</td><td>'+esc(r.label)+'</td><td>'+(r.share_pct!=null?r.share_pct+'%':'单列')+'</td><td>'+r.avg_concurrent_people+'</td><td>'+r.viewer_hours+'</td><td>'+r.facing_tv_pct+'%</td><td>'+topStr(r.posture_top)+'</td><td>'+topStr(r.expression_top)+'</td></tr>').join('');
  const hrRows=d.busiest_hours.slice().reverse().map(r=>{
    const t3=(r.top3||[]).map(t=>esc(t.label)+'（'+t.share_pct+'%，均 '+t.avg_people+' 人）').join('、');
    return '<tr><td>'+esc(r.label)+'</td><td>'+r.avg_people_total+'</td><td>'+t3+'</td></tr>';
  }).join('');
  const pfRows=d.profiles.map(r=>'<tr><td>'+esc(r.label)+'</td><td>'+(r.share_pct!=null?r.share_pct+'%':'-')+'</td><td>'+topStr(r.posture_top)+'</td><td>'+topStr(r.expression_top)+'</td><td>'+r.facing_tv_pct+'%</td><td>'+r.phone_gaze_pct+'%</td><td>'+(r.avg_distance_m!=null?r.avg_distance_m:'-')+'</td></tr>').join('');
  document.getElementById('doc').innerHTML=
    '<h1>PineaMeter 收视洞察数据汇报</h1>'+
    '<div class="sub">汇报时间范围：'+esc(d.range_label)+'（近 '+d.hours+' 小时）　·　生成时间：'+esc(d.generated_at)+'　·　数据来源：Center 多设备聚合</div>'+
    (d.mock_mode?'<div class="mock">MOCK 模拟数据汇报：本报告基于内置模拟器数据生成，仅用于演示汇报格式，不代表真实观众测量结果。</div>':'')+
    '<div class="kpis">'+
      '<div class="kpi"><div class="k">最新数据秒在看人数</div><div class="v">'+k.current_viewers_latest_second+' 人</div></div>'+
      '<div class="kpi"><div class="k">窗口平均同时在看</div><div class="v">'+k.current_viewers_window_avg+' 人</div></div>'+
      '<div class="kpi"><div class="k">窗口累计观众时长</div><div class="v">'+k.window_viewer_hours+' h</div></div>'+
      '<div class="kpi"><div class="k">覆盖设备 / 家庭</div><div class="v">'+k.devices_online+'/'+k.devices_total+' 台</div></div>'+
    '</div>'+
    '<h2>一、当前收视概况（最新数据秒 '+esc(s.time_label)+'）</h2>'+
    '<p>当前最热频道：<b>'+(tc?esc(tc.label):'-')+'</b>'+(tc?('（'+tc.people+' 人，占 '+tc.people_pct+'%）'):'')+'；当前在看总人数占比详情如下（该秒合计 '+s.total_people+' 人）：</p>'+
    '<table><tr><th>频道</th><th>在看人数</th><th>人数占比%</th></tr>'+snapRows+'</table>'+
    '<h2>二、时段频道收视份额 Top 10（'+d.hours+' 小时累计）</h2>'+
    '<table><tr><th>#</th><th>频道</th><th>收视份额</th><th>平均同时人数</th><th>观众小时</th><th>面向屏幕%</th><th>主要姿态</th><th>主要表情</th></tr>'+(chRows||'<tr><td colspan="8">暂无数据</td></tr>')+'</table>'+
    '<div class="note">'+esc(d.share_note)+'</div>'+
    '<h2>三、观众最多的时段排行 Top 8（按时段平均人数从高到低）</h2>'+
    '<table><tr><th>时段</th><th>时段平均总人数</th><th>该时段观众最多的频道（份额%，平均人数）</th></tr>'+(hrRows||'<tr><td colspan="3">暂无数据</td></tr>')+'</table>'+
    '<h2>四、各频道观众画像（姿态、情绪与专注度）</h2>'+
    '<table><tr><th>频道</th><th>收视份额</th><th>主要姿态</th><th>主要表情</th><th>面向屏幕%</th><th>看手机%</th><th>平均距离m</th></tr>'+(pfRows||'<tr><td colspan="7">暂无数据</td></tr>')+'</table>'+
    '<h2>五、统计口径说明</h2>'+
    '<ul class="note">'+
      '<li>【收视份额】某频道观众·秒 ÷ 全部已锁定频道观众·秒（合计=100%），为业界常用时段收视份额口径；“未锁定频道/本地声场”单列展示不纳入分母。</li>'+
      '<li>【最新秒人数占比】单设备内一人一秒只计一次，因此同一秒各频道人数占比严格相加为 100%；跨时段“去重触达人数”因一人可换台会跨频道重复，不做加总。</li>'+
      '<li>【面向屏幕%】采用严格面向屏幕标记（facing_tv）观众·秒占比；【看手机%】为视线标签指向手机（gaze_target=phone）的观众·秒占比。</li>'+
      '<li>【表情与姿态分类】表情含开心/平静/惊讶/低落/皱眉等枚举，姿态含坐姿/站立/躺卧；标签结果融合本地几何与 MiniCPM 视觉语义。</li>'+
      '<li>【数据时效】本报告数据来自各设备主动同步的最新已封口秒数据，当前最新数据延迟约 '+(s.data_age_s!=null?s.data_age_s:'-')+' 秒。</li>'+
    '</ul>';
}
initTok();
if(tok){loadReport()}else{document.getElementById('doc').innerHTML='<p class="sub">请在上方输入 Admin Token 后点击「生成 / 刷新报告」（若已从大屏打开会自动带入令牌）。</p>'}
</script></body></html>
"""
