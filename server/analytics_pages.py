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
    <div class="sub">家庭多设备观众聚合 · 频道份额 · 时段偏好 · 情绪与姿态画像</div>
  </div>
  <div class="bar" style="margin:0"><button class="ghost" onclick="location.href='/households'">家庭用户画像 →</button> <button class="ghost" onclick="openReport()">汇报页（打印 / PDF）→</button></div>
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
    ['最新数据秒在看总人数',k.current_viewers_latest_second+' 人','窗口均值 '+k.current_viewers_window_avg+' 人'],
    ['此刻最热频道（Top1）',tc?(esc(tc.label)):'-',tc?('在该秒 '+tc.people+' 人 · 占 '+tc.people_pct+'%'):'暂无'],
    ['当前份额领先频道（60s）',nw.channels.length?esc(nw.channels[0].label):'-',nw.channels.length?('份额 '+ (nw.channels[0].share_pct!=null?nw.channels[0].share_pct+'%':'-') +' · 均 '+nw.channels[0].avg_concurrent_people+' 人'):''],
    ['窗口累计观众时长',k.window_viewer_hours+' 小时','统计窗口 '+k.window_seconds+' 秒'],
    ['在线设备 / 覆盖家庭',k.devices_online+' / '+k.devices_total+' 台','共 '+k.households_total+' 户 · 活跃 '+k.window_active_households+' 户'],
    ['数据新鲜度',ov.snapshot.data_age_s!=null?('延迟 '+ov.snapshot.data_age_s+'s'):'-','含板端封口与上传延迟']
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
  if(qt){localStorage.setItem('pm_admin_token',qt);(function(){const u=new URL(location.href);u.searchParams.delete('token');history.replaceState({},'',u.pathname+(u.searchParams.toString()?('?'+u.searchParams.toString()):''))})()}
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


HOUSEHOLDS_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PineaMeter Center · 家庭用户画像</title>
<style>
body{margin:0;background:#0f141a;color:#e8edf2;font-family:-apple-system,"PingFang SC",sans-serif;font-size:14px}
.wrap{max-width:1460px;margin:0 auto;padding:22px 20px}
a{color:#93c5fd;text-decoration:none}
h1{font-size:21px;margin:0 0 6px}h3{font-size:15px;margin:0 0 8px;color:#e8edf2}
input,select{background:#171e26;border:1px solid #2a3541;border-radius:6px;color:#e8edf2;padding:7px 10px;font-size:13px}
button{background:#24a87a;border:0;border-radius:6px;color:#fff;padding:7px 12px;font-weight:600;cursor:pointer}
button.ghost{background:#1f2933;color:#cbd5e1;padding:6px 10px;font-size:12px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 14px;align-items:center}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:14px;margin:14px 0}
.card{background:#151b22;border:1px solid #232d38;border-radius:9px;padding:14px 16px;break-inside:avoid}
.muted{color:#8b98a5;font-size:12px}
.tags{display:flex;flex-wrap:wrap;gap:5px;margin:8px 0}
.tag{font-size:11px;background:#172a3a;border:1px solid #2b5876;color:#93c5fd;border-radius:4px;padding:2px 7px}
.tag2{font-size:11px;background:#1c2b22;border:1px solid #2f6b4f;color:#6ee7b7;border-radius:4px;padding:2px 7px}
.mock-banner{background:#2b2110;border:1px solid #b45309;color:#fcd34d;padding:9px 14px;border-radius:8px;margin:10px 0;font-weight:600;font-size:13px}
.kv4{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:10px 0;background:#11171e;border-radius:6px;padding:8px}
.kv4 div{text-align:center}.kv4 .k{font-size:11px;color:#8b98a5}.kv4 .v{font-size:15px;font-weight:600;margin-top:2px}
.hbars{margin:8px 0}
.hb{display:flex;align-items:center;gap:8px;margin:4px 0;font-size:12px}
.hb .l{width:122px;color:#cbd5e1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hb .t{flex:1;background:#1b242e;height:12px;border-radius:3px;overflow:hidden}
.hb .f{height:12px;background:#3b82f6;border-radius:3px}
.hb .v{width:58px;text-align:right;color:#cbd5e1}
.heat24{display:flex;gap:2px;margin:6px 0 2px}
.hcell{flex:1;height:16px;border-radius:2px;min-width:6px}
.hticks{display:flex;justify-content:space-between;font-size:10px;color:#64748b;margin-bottom:4px}
.stk{display:flex;height:10px;border-radius:3px;overflow:hidden;background:#232d38;min-width:120px}
.sw{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:3px;vertical-align:middle}
.panel{background:#151b22;border:1px solid #232d38;border-radius:9px;padding:16px 18px;margin-bottom:14px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(440px,1fr));gap:14px}
.vbars{display:flex;align-items:flex-end;gap:4px;height:130px;border-bottom:1px solid #2a3541;padding-top:10px}
.vbar-col{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%}
.vbar{width:100%;background:#3b82f6;border-radius:2px 2px 0 0;min-height:1px}
table{width:100%;border-collapse:collapse}
th,td{padding:6px 8px;border-bottom:1px solid #232d38;text-align:left;font-size:12.5px}
th{color:#94a3b2;background:#1b242e}
</style></head><body><div class="wrap">
<div class="bar" style="justify-content:space-between;margin-top:0">
  <div>
    <h1>PineaMeter Center <span class="muted">家庭用户画像</span></h1>
    <div class="sub">按「户」聚合观看偏好、常看时段与情绪姿态倾向 · <a href="/analytics">← 收视洞察大屏</a> · <a href="/report">数据汇报页</a> · <a href="/">设备管理台</a></div>
  </div>
  <div class="bar" style="margin:0"><span id="msg" class="muted"></span></div>
</div>
<div id="mockBanner" class="mock-banner" style="display:none">MOCK 模拟数据模式：各家庭画像来自不同设定的模拟家庭原型（非真实用户），仅用于验证画像聚合与展示能力。</div>
<div class="bar">
  <input id="tok" type="password" placeholder="Admin Token" style="width:230px">
  <button onclick="saveTok();renderView()">连接</button>
  <input id="q" placeholder="搜索家庭名或 ID" style="width:170px">
  <select id="tagSel"><option value="">全部标签</option></select>
  <select id="sortSel">
    <option value="watch_desc">排序：日均活跃时长</option>
    <option value="active_hours">排序：累计活跃时长</option>
    <option value="people_scale">排序：同看人数规模</option>
    <option value="happy_high">排序：开心表情占比</option>
    <option value="phone_high">排序：手机分心占比</option>
  </select>
  <select id="hoursSel"><option value="6">近 6 小时</option><option value="24" selected>近 24 小时</option><option value="48">近 48 小时</option><option value="72">近 72 小时</option></select>
  <button onclick="applyFilters()">筛选 / 刷新</button>
</div>
<div class="panel" style="padding:9px 14px;margin-bottom:10px">
  <span class="muted">姿态色例：</span>
  <span class="muted"><i class="sw" style="background:#3b82f6"></i>坐姿</span>
  <span class="muted" style="margin-left:10px"><i class="sw" style="background:#22c55e"></i>站立</span>
  <span class="muted" style="margin-left:10px"><i class="sw" style="background:#f59e0b"></i>躺卧</span>
  <span class="muted" style="margin-left:10px"><i class="sw" style="background:#64748b"></i>其它</span>
  <span style="margin:0 12px;color:#334155">|</span>
  <span class="muted">表情色例：</span>
  <span class="muted"><i class="sw" style="background:#22c55e"></i>开心</span>
  <span class="muted" style="margin-left:8px"><i class="sw" style="background:#60a5fa"></i>平静</span>
  <span class="muted" style="margin-left:8px"><i class="sw" style="background:#f59e0b"></i>惊讶</span>
  <span class="muted" style="margin-left:8px"><i class="sw" style="background:#a78bfa"></i>低落</span>
  <span class="muted" style="margin-left:8px"><i class="sw" style="background:#f87171"></i>皱眉</span>
</div>
<div id="viewRoot"></div>
</div>
<script>
let tok='', state={offset:0,limit:20,tagListLoaded:false}, currentDetail=null;
const P_COLORS={sitting:'#3b82f6',standing:'#22c55e',lying:'#f59e0b',other:'#64748b'};
const E_COLORS={happy:'#22c55e',neutral:'#60a5fa',surprised:'#f59e0b',sad:'#a78bfa',frown:'#f87171',other:'#475569'};

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function initStateFromUrl(){
  const u=new URL(location.href);
  tok=(u.searchParams.get('token')||localStorage.getItem('pm_admin_token')||'').trim();
  if(u.searchParams.has('token')){localStorage.setItem('pm_admin_token',tok);u.searchParams.delete('token');history.replaceState({},'',u.pathname+(u.searchParams.toString()?('?'+u.searchParams.toString()):''))}
  document.getElementById('tok').value=tok;
  const h=u.searchParams.get('hours');if(h)document.getElementById('hoursSel').value=h;
  state.hh=u.searchParams.get('hh')||'';
}
function syncUrl(){
  const u=new URL(location.href);
  if(state.hh)u.searchParams.set('hh',state.hh);else u.searchParams.delete('hh');
  u.searchParams.set('hours',document.getElementById('hoursSel').value);
  u.searchParams.delete('token');
  history.replaceState({},'',u.pathname+u.search);
}
function saveTok(){tok=document.getElementById('tok').value.trim();localStorage.setItem('pm_admin_token',tok)}
async function api(path){
  const r=await fetch(path,{headers:{'X-Admin-Token':tok}});
  const d=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d;
}
function tagsHtml(tags){
  return (tags||[]).slice(0,5).map((t,i)=>'<span class="'+(i%2?'tag2':'tag')+'">'+esc(t)+'</span>').join('')||'<span class="muted">暂无强特征标签</span>';
}
function hbars(list, valKey='share_pct'){
  if(!list||!list.length)return '<div class="muted">暂无偏好数据</div>';
  const maxV=Math.max(1,...list.map(x=>x[valKey]||0));
  return '<div class="hbars">'+list.map(x=>{
    const w=Math.max(1,Math.min(100,(x[valKey]||0)/maxV*100));
    const vs=(x[valKey]==null)?'单列':(esc(x[valKey])+'%');
    return '<div class="hb"><div class="l" title="'+esc(x.label)+'">'+esc(x.label)+'</div><div class="t"><div class="f" style="width:'+w.toFixed(1)+'%"></div></div><div class="v">'+vs+'</div></div>';
  }).join('')+'</div>';
}
function stack(d, colors){
  return '<div class="stk">'+Object.keys(colors).map(k=>'<div style="width:'+Math.max(0,Math.min(100,d[k]||0)).toFixed(1)+'%;background:'+colors[k]+'"></div>').join('')+'</div>';
}
function heat24Html(intens, title){
  let cells='';
  for(let h=0;h<24;h++){
    const v=(intens&&intens[h]!=null)?intens[h]:0;
    const a=(0.06+v*0.82).toFixed(2);
    cells+='<div class="hcell" style="background:rgba(59,130,246,'+a+')" title="'+String(h).padStart(2,'0')+':00 · 相对活跃强度 '+(v*100).toFixed(0)+'%"></div>';
  }
  return '<div style="font-size:12px;margin-top:8px;color:#cbd5e1">'+esc(title)+'</div><div class="heat24">'+cells+'</div><div class="hticks"><span>0点</span><span>6点</span><span>12点</span><span>18点</span><span>23点</span></div>';
}
async function loadList(){
  if(!tok){document.getElementById('viewRoot').innerHTML='<div class="panel muted">请在上方输入 Admin Token 后点击「连接」。</div>';return}
  const q=encodeURIComponent(document.getElementById('q').value.trim());
  const tag=encodeURIComponent(document.getElementById('tagSel').value);
  const sort=document.getElementById('sortSel').value;
  const h=document.getElementById('hoursSel').value;
  const d=await api('/api/admin/analytics/households?hours='+h+'&limit='+state.limit+'&offset='+state.offset+'&q='+q+'&tag='+tag+'&sort='+sort);
  if(d.mock_mode)document.getElementById('mockBanner').style.display='block';
  if(!state.tagListLoaded||(!tag&&!q)){
    const sel=document.getElementById('tagSel');
    const cur=tag;
    sel.innerHTML='<option value="">全部标签</option>'+d.all_tags.map(t=>'<option value="'+esc(t)+'"'+(t===cur?' selected':'')+'>'+esc(t)+'</option>').join('');
    state.tagListLoaded=true;
  }
  const pages=Math.max(1,Math.ceil(d.total/state.limit));
  const curPage=Math.floor(state.offset/state.limit)+1;
  let html='<div class="bar" style="justify-content:space-between"><div class="muted">符合条件的家庭共 <b style="color:#e8edf2">'+d.total+'</b> 户 · 当前第 '+curPage+' / '+pages+' 页 · 24 格热力为该户自身作息强度（越蓝越常看）</div><div><button class="ghost" onclick="changePage(-1)">← 上一页</button> <button class="ghost" onclick="changePage(1)">下一页 →</button></div></div>';
  if(!d.items.length){
    html+='<div class="panel muted">没有符合条件的家庭数据（可清空筛选条件，或确认中心有 viewer_seconds 数据 / 开启 mock 模式）。</div>';
  }else{
    html+='<div class="cards">'+d.items.map(s=>{
      const tch=(s.top_channels||[]).slice(0,3);
      const gp=(s.genre_prefs||[]).slice(0,3).map(g=>esc(g.label)+' '+g.share_pct+'%').join(' · ');
      const pt=(s.posture_top||[]).map(x=>esc(x.label)+' '+x.pct+'%').join(' · ');
      const et=(s.expression_top||[]).map(x=>esc(x.label)+' '+x.pct+'%').join(' · ');
      return '<div class="card" data-hid="'+esc(s.household_id)+'">'+
        '<div style="display:flex;justify-content:space-between;align-items:center"><h3 style="margin:0">'+esc(s.name)+'</h3><button class="ghost" onclick="openDetail(\''+esc(s.household_id)+'\')">查看详情 →</button></div>'+
        '<div class="tags">'+tagsHtml(s.tags)+'</div>'+
        '<div style="font-size:12px;color:#cbd5e1;margin-top:6px">观看偏好：<b>'+esc(s.top_channel_label)+'</b>（'+(tch[0]?tch[0].share_pct:'-')+'%）'+(tch[1]?' · '+esc(tch[1].label)+' '+tch[1].share_pct+'%':'')+'</div>'+
        (gp?'<div class="muted">类型偏好：'+gp+'</div>':'')+
        heat24Html(s.hour_intensity,'常看时段：'+s.dominant_daypart_label+' · 高峰 '+s.peak_hour_label)+
        '<div class="kv4">'+
          '<div><div class="k">日均有人看</div><div class="v">'+s.daily_active_hours+'h</div></div>'+
          '<div><div class="k">同看规模</div><div class="v">'+s.avg_people_when_active+'人</div></div>'+
          '<div><div class="k">面向屏幕</div><div class="v">'+s.facing_tv_pct+'%</div></div>'+
          '<div><div class="k">看手机</div><div class="v">'+s.phone_gaze_pct+'%</div></div>'+
        '</div>'+
        '<div style="display:grid;grid-template-columns:120px 1fr;gap:8px;align-items:center;font-size:11.5px;margin-top:4px"><div class="muted">姿态倾向</div>'+stack(s.posture_pct,P_COLORS)+'<div class="muted">表情倾向</div>'+stack(s.expression_pct,E_COLORS)+'</div>'+
        '<div class="muted" style="margin-top:5px">'+pt+'<br>'+et+'</div>'+
      '</div>';
    }).join('')+'</div>';
  }
  document.getElementById('viewRoot').innerHTML=html;
}
async function loadDetail(){
  if(!tok){document.getElementById('viewRoot').innerHTML='<div class="panel muted">请在上方输入 Admin Token 后点击「连接」。</div>';return}
  const h=document.getElementById('hoursSel').value;
  const d=await api('/api/admin/analytics/households/detail?household_id='+encodeURIComponent(state.hh)+'&hours='+h);
  if(d.mock_mode)document.getElementById('mockBanner').style.display='block';
  currentDetail=d;
  const s=d.profile;
  const maxAct=Math.max(60,...s.hourly_curve.map(x=>x.avg_active_s));
  const vb=s.hourly_curve.map(c=>{
    const ht=Math.max(1,Math.round((c.avg_active_s/maxAct)*100));
    return '<div class="vbar-col" title="'+c.label+' 日均活跃 '+(c.avg_active_s/60).toFixed(1)+' 分钟 · 平均 '+c.avg_people+' 人"><div class="vbar" style="height:'+ht+'%"></div></div>';
  }).join('');
  const xl=[0,3,6,9,12,15,18,21,23].map(hh=>'<span>'+String(hh).padStart(2,'0')+'</span>').join('');
  const dpRows=s.dayparts.map(x=>'<div class="hb"><div class="l" style="width:150px">'+esc(x.label)+'</div><div class="t"><div class="f" style="width:'+Math.min(100,x.pct)+'%"></div></div><div class="v">'+x.pct+'%</div></div>').join('');
  const gpHtml=s.genre_prefs.length?'<div style="margin-top:10px;font-size:12px;color:#93c5fd">内容类型偏好</div>'+hbars(s.genre_prefs):'';
  const tagWhy=(s.tag_details||[]).map(t=>'<li style="margin:4px 0"><span class="tag">'+esc(t.tag)+'</span> <span class="muted" style="margin-left:6px">'+esc(t.why)+'</span></li>').join('');
  const pRows=Object.entries(s.posture_pct).map(([k,v])=>'<tr><td>'+esc(k)+'</td><td>'+v+'%</td></tr>').join('');
  const eRows=Object.entries(s.expression_pct).map(([k,v])=>'<tr><td>'+esc(k)+'</td><td>'+v+'%</td></tr>').join('');

  document.getElementById('viewRoot').innerHTML=
    '<div class="bar" style="justify-content:space-between"><button class="ghost" onclick="backList()">← 返回家庭画像列表</button><button onclick="exportDetailJson()">导出该户画像 JSON</button></div>'+
    '<div class="panel"><div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px"><h2 style="margin:0;font-size:18px;color:#e8edf2">'+esc(s.name)+'</h2><span class="muted">窗口：近 '+d.hours+' 小时 · 家庭 ID '+esc(s.household_id)+'</span></div>'+
      '<div class="tags">'+tagsHtml(s.tags)+'</div>'+
      '<div class="kv4" style="grid-template-columns:repeat(6,1fr)">'+
        '<div><div class="k">日均活跃时长</div><div class="v">'+s.daily_active_hours+' h/天</div></div>'+
        '<div><div class="k">窗口总观众时长</div><div class="v">'+s.viewer_hours+' h</div></div>'+
        '<div><div class="k">同看人数均值</div><div class="v">'+s.avg_people_when_active+' 人</div></div>'+
        '<div><div class="k">面向屏幕率</div><div class="v">'+s.facing_tv_pct+'%</div></div>'+
        '<div><div class="k">看手机占比</div><div class="v">'+s.phone_gaze_pct+'%</div></div>'+
        '<div><div class="k">平均观看距离</div><div class="v">'+(s.avg_distance_m!=null?s.avg_distance_m+'m':'-')+'</div></div>'+
      '</div>'+
      '<details style="margin-top:8px"><summary style="cursor:pointer;color:#93c5fd;font-size:12.5px">查看每条画像标签的触发依据（纯规则计算）</summary><ul style="margin-top:8px;padding-left:18px">'+tagWhy+'</ul></details>'+
    '</div>'+
    '<div class="grid2">'+
      '<div class="panel"><h3>24 小时常看时段分布（日均活跃分钟）</h3><div class="vbars">'+vb+'</div><div class="hticks" style="margin-top:4px"><span>00</span><span>03</span><span>06</span><span>09</span><span>12</span><span>15</span><span>18</span><span>21</span><span>23</span></div><div class="muted" style="margin-top:8px">主力时段：'+esc(s.dominant_daypart_label)+' · 高峰小时：'+esc(s.peak_hour_label)+'</div></div>'+
      '<div class="panel"><h3>分时段收视占比（按观众·秒）</h3>'+dpRows+'</div>'+
    '</div>'+
    '<div class="grid2">'+
      '<div class="panel"><h3>常看频道偏好（全部）</h3>'+hbars(d.all_channels)+'</div>'+
      '<div class="panel"><h3>内容与类型偏好</h3>'+gpHtml+'<div class="muted" style="margin-top:10px">Top 频道文字摘要：'+esc(s.top_channel_label)+'</div></div>'+
    '</div>'+
    '<div class="grid2">'+
      '<div class="panel"><h3>姿态倾向分布</h3><div style="margin-bottom:10px">'+stack(s.posture_pct,P_COLORS)+'</div><table><tr><th>姿态枚举</th><th>占比</th></tr>'+pRows+'</table></div>'+
      '<div class="panel"><h3>表情倾向分布</h3><div style="margin-bottom:10px">'+stack(s.expression_pct,E_COLORS)+'</div><table><tr><th>表情枚举</th><th>占比</th></tr>'+eRows+'</table></div>'+
    '</div>';
}
function openDetail(hid){state.hh=hid;syncUrl();renderView()}
function backList(){state.hh='';syncUrl();renderView()}
function changePage(delta){
  state.offset=Math.max(0,state.offset+delta*state.limit);
  renderView();
}
function applyFilters(){state.offset=0;saveTok();if(state.hh){state.hh='';syncUrl()}renderView()}
function renderView(){
  const fn=state.hh?loadDetail:loadList;
  document.getElementById('viewRoot').innerHTML='<div class="panel muted">加载中…</div>';
  fn().then(()=>{document.getElementById('msg').textContent='已更新 '+new Date().toLocaleTimeString('zh-CN',{hour12:false})}).catch(e=>{
    document.getElementById('viewRoot').innerHTML='<div class="panel" style="color:#fca5a5">加载失败：'+esc(e.message)+'（请检查 Admin Token 是否正确）</div>';
    document.getElementById('msg').textContent='';
  });
}
function exportDetailJson(){
  if(!currentDetail)return;
  const b=new Blob([JSON.stringify(currentDetail,null,2)],{type:'application/json;charset=utf-8'});
  const u=URL.createObjectURL(b);const a=document.createElement('a');
  a.href=u;a.download='household_profile_'+currentDetail.profile.household_id+'.json';
  document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(u);
}
initStateFromUrl();
renderView();
</script></body></html>
"""
