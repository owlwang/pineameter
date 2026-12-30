"""HTML pages for Center business analytics: interactive /analytics dashboard and printable /report."""

ANALYTICS_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PineaMeter Center · 收视洞察大屏</title>
<style>
body{margin:0;background:#0f141a;color:#e8edf2;font-family:-apple-system,"PingFang SC",sans-serif;font-size:14px}
.wrap{max-width:1480px;margin:0 auto;padding:20px 22px 36px}
a{color:#93c5fd;text-decoration:none}
h1{font-size:21px;margin:0 0 5px}
h2{font-size:16px;margin:0 0 8px;color:#e8edf2;font-weight:600}
h3{font-size:13px;margin:0 0 8px;color:#cbd5e1;font-weight:600}
.sub{color:#8b98a5;font-size:12.5px}
input,select{background:#171e26;border:1px solid #2a3541;border-radius:6px;color:#e8edf2;padding:6px 9px;font-size:12.5px}
button{background:#24a87a;border:0;border-radius:6px;color:#fff;padding:7px 12px;font-weight:600;cursor:pointer;font-size:12.5px}
button.ghost{background:#1f2933;color:#cbd5e1;padding:6px 11px;font-size:12px;border:1px solid #2b3644}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0;align-items:center}
.topnav{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap}
.mock-banner{background:#2b2110;border:1px solid #b45309;color:#fcd34d;padding:8px 14px;border-radius:8px;margin:10px 0;font-weight:600;font-size:12.5px}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}
@media(max-width:1100px){.kpis{grid-template-columns:repeat(2,1fr)}}
.kcard{background:#151b22;border:1px solid #232d38;border-radius:9px;padding:11px 13px;position:relative}
.kcard .k{font-size:12px;color:#8b98a5}
.kcard .v{font-size:22px;font-weight:700;margin-top:4px;color:#f8fafc;line-height:1.2}
.kcard .u{font-size:12px;font-weight:500;color:#94a3b8;margin-left:3px}
.kcard .n{font-size:11.5px;color:#94a3b8;margin-top:5px;line-height:1.4}
.kcard svg{position:absolute;right:10px;top:10px;width:104px;height:28px;opacity:.9}
.panel{background:#151b22;border:1px solid #232d38;border-radius:9px;padding:14px 16px;margin-top:14px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(460px,1fr));gap:14px}
.grid3{display:grid;grid-template-columns:repeat(auto-fit,minmax(370px,1fr));gap:14px}
.sm-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(275px,1fr));gap:10px;margin-top:8px}
.sm-card{background:#11171e;border:1px solid #232d38;border-radius:8px;padding:10px 12px;cursor:pointer;transition:border-color .15s}
.sm-card:hover{border-color:#3b82f6}
.sm-card.solo{border-color:#38bdf8;background:#12202c}
.chip{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:14px;background:#1b242e;border:1px solid #2b3644;font-size:12px;cursor:pointer;color:#e8edf2;user-select:none}
.chip.off{opacity:.42}
.sw{display:inline-block;width:9px;height:9px;border-radius:2px;flex-shrink:0}
.legend{display:flex;gap:7px;flex-wrap:wrap;margin:8px 0 4px}
.chart-wrap{position:relative;width:100%}
.ctip{position:absolute;pointer-events:none;background:rgba(13,19,26,.96);border:1px solid #3b4b5e;border-radius:7px;padding:9px 11px;font-size:12px;z-index:10;min-width:210px;box-shadow:0 4px 16px rgba(0,0,0,.35)}
.ctip .t{font-weight:600;color:#f8fafc;margin-bottom:5px;border-bottom:1px solid #232d38;padding-bottom:4px}
.ctip .r{display:flex;justify-content:space-between;gap:16px;margin:3px 0}
table{width:100%;border-collapse:collapse}
th,td{padding:6px 8px;border-bottom:1px solid #232d38;text-align:right;font-size:12px;white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{background:#1b242e;color:#94a3b8;font-weight:600}
thead tr.grp th{background:#161f29;color:#93c5fd;font-size:11.5px;text-align:center;border-bottom:1px solid #2b3644}
.scroll{overflow-x:auto}
.hbar-row{display:flex;align-items:center;gap:10px;margin:6px 0}
.hbar-label{width:118px;flex-shrink:0;font-size:12px;color:#cbd5e1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hbar-track{flex:1;background:#1b242e;height:16px;border-radius:4px;overflow:hidden}
.hbar-fill{background:#3b82f6;height:16px;border-radius:4px}
.hbar-val{width:128px;text-align:right;font-size:11.5px;color:#cbd5e1;flex-shrink:0}
.stk{display:flex;height:11px;border-radius:3px;overflow:hidden;background:#232d38;min-width:100px}
.muted{color:#8b98a5;font-size:12px}
.pos{color:#34d399}.neg{color:#f87171}
details summary{cursor:pointer;color:#93c5fd;font-size:12.5px;outline:none}
.def-list{margin:8px 0 0;padding-left:18px;color:#94a3b8;font-size:12px;line-height:1.65}
.stat-strip{display:flex;gap:22px;flex-wrap:wrap;margin-top:8px;padding-top:8px;border-top:1px solid #232d38;font-size:12.5px;color:#cbd5e1}
.stat-strip b{color:#f8fafc}
</style></head><body><div class="wrap">
<div class="topnav">
  <div>
    <h1>PineaMeter Center <span class="sub" style="font-size:15px;font-weight:500">收视洞察大屏 · 全局数据驾驶舱</span></h1>
    <div class="sub">全局同时在看与各频道历史趋势 · 收视率 / 份额 / 到达率 / 人均时长 · 换台流动 · 广告注意力 · 地区与人群画像</div>
  </div>
  <div class="bar" style="margin:0">
    <button class="ghost" onclick="location.href='/'">设备管理台</button>
    <button class="ghost" onclick="location.href='/households'">家庭用户画像 →</button>
    <button class="ghost" onclick="openReport()">汇报页（打印 / PDF）→</button>
  </div>
</div>
<div id="mockBanner" class="mock-banner" style="display:none">MOCK 模拟数据模式：本页所有数字均来自内置多家庭模拟器（非真实观众测量），仅用于演示全局收视大屏与指标口径。</div>
<div class="panel" style="margin-top:12px;padding:10px 14px">
  <div class="bar" style="margin:0">
    <input id="tok" type="password" placeholder="Admin Token（与设备管理台共用）" style="width:250px">
    <button onclick="saveTok();reloadAll(true)">连接 / 刷新</button>
    <span class="muted">时间窗口</span>
    <select id="winH" onchange="onWindowChange()">
      <option value="1">近 1 小时</option>
      <option value="6">近 6 小时</option>
      <option value="24" selected>近 24 小时</option>
      <option value="48">近 48 小时</option>
      <option value="168">近 7 天</option>
    </select>
    <span class="muted">趋势桶</span>
    <select id="bucketS" onchange="loadTrendsOnly()">
      <option value="0" selected>自动粒度</option>
      <option value="60">1 分钟</option>
      <option value="300">5 分钟</option>
      <option value="900">15 分钟</option>
      <option value="1800">30 分钟</option>
      <option value="3600">1 小时</option>
    </select>
    <label class="muted"><input type="checkbox" id="auto" checked style="width:auto;vertical-align:middle"> 自动刷新（5s 实时 / 30s 深度指标）</label>
    <span id="msg" class="muted"></span>
  </div>
</div>

<div class="kpis" id="kpis"></div>

<div class="panel">
  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
    <div>
      <h2>各频道观看人数历史趋势与全局收视走势</h2>
      <div class="sub">主图支持人数 / 份额 / 终端收视率切换；点击图例芯片开关频道曲线，点击「+ 添加频道」加入任意频道，点击下方单台小卡可单独聚焦</div>
    </div>
    <div class="bar" style="margin:0">
      <select id="metric" onchange="onMetricChange()">
        <option value="people" selected>指标：同时观看人数（人）</option>
        <option value="share">指标：收视份额 Share（%）</option>
        <option value="rating">指标：终端收视率 Rating（%）</option>
      </select>
      <label class="muted" id="totalLineWrap"><input type="checkbox" id="totalLine" checked onchange="renderMainTrend()" style="width:auto;vertical-align:middle"> 全局总人数</label>
      <label class="muted" id="ydayWrap"><input type="checkbox" id="yday" checked onchange="renderAllCharts()" style="width:auto;vertical-align:middle"> 昨日同时段虚线</label>
      <select id="addCh" onchange="addChannel(this.value);this.value=''"><option value="">+ 添加频道到趋势</option></select>
    </div>
  </div>
  <div class="legend" id="mainLegend"></div>
  <div class="chart-wrap" id="mainChartWrap">
    <div id="mainChart"></div>
    <div id="chTip" class="ctip" style="display:none"></div>
  </div>
  <div class="stat-strip" id="trendStrip"></div>
</div>

<div class="panel">
  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
    <div>
      <h2>每个台自己的观看人数历史趋势（单台独立视图）</h2>
      <div class="sub">每张卡固定从 0 起算人数（人），彩色实线为各台各时间桶平均同时观看人数，灰虚线为窗口均值，灰点虚线为昨日同时段；点击卡片在主图单独聚焦该台</div>
    </div>
    <button class="ghost" id="soloClearBtn" style="display:none" onclick="clearSolo()">取消单台聚焦</button>
  </div>
  <div class="sm-grid" id="smGrid"></div>
</div>

<div class="panel">
  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
    <div>
      <h2>各频道收视调研核心指标明细（Rating / Share / Reach / ATV / 驻留与换台 / 广告注意力）</h2>
      <div class="sub" id="metricsWindowNote">加载后显示统计窗口与人口基数说明</div>
    </div>
    <div class="bar" style="margin:0">
      <button class="ghost" onclick="setUniversePrompt()">设置推及人口基数</button>
      <select id="reachSel" onchange="changeReachMin(this.value)">
        <option value="30">有效到达门槛 ≥30 秒</option>
        <option value="60" selected>有效到达门槛 ≥60 秒</option>
        <option value="180">有效到达门槛 ≥180 秒</option>
      </select>
    </div>
  </div>
  <div class="scroll" style="margin-top:8px"><table id="tamTable" style="min-width:1340px"></table></div>
  <details style="margin-top:10px"><summary>查看各项指标计算公式与行业口径依据（GB/T 30350-2013 / 广电收视大数据指标规范 / T/CSMPTE 27—2023 / 板端 industry_metrics）</summary>
    <ul class="def-list" id="defList"></ul>
  </details>
</div>

<div class="grid3">
  <div class="panel">
    <h2>频道人流迁入迁出（换台路径 Top 15）</h2>
    <div class="sub" id="flowNote" style="margin-bottom:8px">同一观众在不同已识别频道间的直接切换人次</div>
    <div id="flowBars"></div>
    <div class="stat-strip" id="netSummary" style="flex-direction:column;gap:4px"></div>
  </div>
  <div class="panel">
    <h2>累计有效到达曲线（Reach Build）</h2>
    <div class="sub" id="reachNote" style="margin-bottom:6px">随时间推移累计触达规模的增长曲线</div>
    <div id="reachChart"></div>
    <div class="legend" id="reachLegend"></div>
  </div>
  <div class="panel">
    <h2>地区收视分布（按家庭所在城市）</h2>
    <div class="sub" id="regionNote" style="margin-bottom:8px">各地区平均同时在看人数与本地最热频道</div>
    <div id="regionBars"></div>
  </div>
</div>

<h2 style="margin:22px 0 0;color:#93c5fd">实时收视快照与近 60 秒排行</h2>
<div class="grid2">
  <div class="panel" style="margin-top:10px">
    <h3>此刻大家在看哪个台（最新数据秒人数占比，合计 100%）</h3>
    <div id="snapInfo" class="muted" style="margin-bottom:8px"></div>
    <div id="snapBars"></div>
  </div>
  <div class="panel" style="margin-top:10px">
    <h3>最近 60 秒频道收视排行（收视份额 / 平均同时人数）</h3>
    <div id="nowInfo" class="muted" style="margin-bottom:8px"></div>
    <div class="scroll"><table id="nowTable"></table></div>
  </div>
</div>

<h2 style="margin:22px 0 0;color:#93c5fd">分时段热力与频道观众特征（与画像页同源）</h2>
<div class="panel">
  <h3>分时段 × 热门频道热力图（哪个时段看什么台的人多）</h3>
  <div id="heatSummary" class="muted" style="margin-bottom:8px"></div>
  <div class="scroll"><table id="heatTable" style="font-size:12px"></table></div>
</div>
<div class="panel">
  <h3>各频道观众画像：表情、姿态与专注度</h3>
  <div class="muted" style="margin-bottom:8px">
    姿态：<span class="sw" style="background:#3b82f6"></span>坐姿
    <span class="sw" style="background:#22c55e;margin-left:10px"></span>站立
    <span class="sw" style="background:#f59e0b;margin-left:10px"></span>躺卧
    <span class="sw" style="background:#64748b;margin-left:10px"></span>其它/不明
    　表情：
    <span class="sw" style="background:#22c55e"></span>开心
    <span class="sw" style="background:#60a5fa;margin-left:10px"></span>平静
    <span class="sw" style="background:#f59e0b;margin-left:10px"></span>惊讶
    <span class="sw" style="background:#a78bfa;margin-left:10px"></span>低落
    <span class="sw" style="background:#f87171;margin-left:10px"></span>皱眉
    <span class="sw" style="background:#475569;margin-left:10px"></span>其它
  </div>
  <div class="scroll"><table id="profTable"></table></div>
</div>

<div class="panel">
  <h2>数据汇报与明细导出</h2>
  <div class="bar">
    <button onclick="downloadCsv('tam_metrics')">导出收视调研核心指标 CSV</button>
    <button onclick="downloadCsv('trends')">导出历史趋势序列 CSV</button>
    <button onclick="downloadCsv('channel_share')">导出频道份额 CSV</button>
    <button onclick="downloadCsv('flow')">导出换台路径 CSV</button>
    <button onclick="downloadCsv('regions')">导出地区分布 CSV</button>
    <button onclick="downloadCsv('hourly_channel')">导出时段热力 CSV</button>
    <button onclick="downloadCsv('channel_profile')">导出观众画像 CSV</button>
    <button class="ghost" onclick="openReport()">查看 / 打印汇报页</button>
  </div>
  <div class="sub">CSV 均带 UTF-8 BOM，可直接用 Excel 打开中文；指标口径参考 GB/T 30350-2013《电视收视率分析常用指标及通用电视收视率计算规则》、广电总局《广播电视收视大数据指标及计算方法》与 T/CSMPTE 27—2023。</div>
</div>
</div>
<script>
let tok='', timer=null, tickN=0;
let trendsData=null, metricsData=null, allChLabels=[], lastOv=null, lastNw=null;
let hiddenChs=new Set(), soloCh=null;
let chColorMap={};
const PAL=['#38bdf8','#f59e0b','#22c55e','#f87171','#a78bfa','#fb7185','#2dd4bf','#facc15','#60a5fa','#c084fc','#34d399','#f97316'];
const P_COLORS={sitting:'#3b82f6',standing:'#22c55e',lying:'#f59e0b',other:'#64748b'};
const E_COLORS={happy:'#22c55e',neutral:'#60a5fa',surprised:'#f59e0b',sad:'#a78bfa',frown:'#f87171',other:'#475569'};

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmtT(sec){if(!sec)return '-';return new Date(sec*1000).toLocaleTimeString('zh-CN',{hour12:false})}
function fmtDT(sec){if(!sec)return '-';const d=new Date(sec*1000);return (d.getMonth()+1)+'-'+String(d.getDate()).padStart(2,'0')+' '+String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0')}
function fv(v,unit){return (v==null||!isFinite(v))?'<span class="muted">-</span>':(esc(v)+(unit||''))}
function colorOf(ch){
  if(chColorMap[ch])return chColorMap[ch];
  const used=new Set(Object.values(chColorMap));
  const pick=PAL.find(c=>!used.has(c))||PAL[Object.keys(chColorMap).length%PAL.length];
  chColorMap[ch]=pick;return pick;
}
function niceCeil(v){if(!isFinite(v)||v<=0)return 1;const p=Math.pow(10,Math.floor(Math.log10(v)));const f=v/p;const steps=[1,1.2,1.5,2,2.5,3,4,5,6,8,10];const nf=steps.find(s=>f<=s)||10;return nf*p}
function pathFrom(arr,xAt,yAt){
  let d='',pen=false;
  for(let i=0;i<arr.length;i++){
    const v=arr[i];
    if(v==null||!isFinite(v)){pen=false;continue}
    d+=(pen?'L':'M')+xAt(i).toFixed(1)+' '+yAt(v).toFixed(1)+' ';pen=true;
  }
  return d.trim();
}
function sparkSvg(arr,color){
  const vs=(arr||[]).filter(v=>v!=null&&isFinite(v));
  if(vs.length<2)return '';
  const mn=Math.min(...vs),mx=Math.max(...vs),rg=(mx-mn)||1;
  const pts=(arr||[]).map((v,i)=>v==null?null:(i/(arr.length-1)*136+2).toFixed(1)+','+(25-(v-mn)/rg*21).toFixed(1)).filter(Boolean).join(' ');
  return '<svg viewBox="0 0 140 28"><polyline points="'+pts+'" fill="none" stroke="'+color+'" stroke-width="1.8"/></svg>';
}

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
async function postApi(path,body){
  const r=await fetch(path,{method:'POST',headers:{'X-Admin-Token':tok,'Content-Type':'application/json'},body:JSON.stringify(body)});
  const t=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error('HTTP '+r.status+' '+(t.error||''));return t;
}

function barsHtml(items,valKey,pctKey,suffix){
  if(!items||!items.length)return '<div class="muted">暂无数据（确认设备正在上传 viewer_seconds，或启用 mock 模式）</div>';
  const maxV=Math.max(1,...items.map(x=>x[valKey]||0));
  return items.slice(0,12).map(x=>{
    const w=Math.max(1,Math.min(100,(x[valKey]||0)/maxV*100));
    return '<div class="hbar-row"><div class="hbar-label" title="'+esc(x.label||x.region)+'">'+esc(x.label||x.region)+'</div>'+
      '<div class="hbar-track"><div class="hbar-fill" style="width:'+w.toFixed(1)+'%"></div></div>'+
      '<div class="hbar-val">'+esc(x[valKey])+(suffix||'')+' · '+esc(x[pctKey])+'%</div></div>';
  }).join('');
}
function stackBar(dist,colors){
  return '<div class="stk">'+Object.keys(colors).map(k=>'<div style="width:'+Math.max(0,Math.min(100,dist[k]||0)).toFixed(1)+'%;background:'+colors[k]+'"></div>').join('')+'</div>';
}

async function loadKpis(){
  const [ov,nw]=await Promise.all([api('/api/admin/analytics/overview?window_s=60'),api('/api/admin/analytics/channels/now?window_s=60')]);
  lastOv=ov;lastNw=nw;
  renderKpisCards();
}
function renderKpisCards(){
  if(!lastOv||!lastNw)return;
  const ov=lastOv,nw=lastNw;
  if(ov.mock_mode)document.getElementById('mockBanner').style.display='block';
  const k=ov.kpis,tc=ov.top_channel_now,ts=ov.snapshot,sumTr=trendsData?trendsData.summary:null;
  const amS=metricsData?metricsData.summary:null, st=metricsData?metricsData.settings:null;
  const curTot=k.current_viewers_latest_second;

  const topShare=nw.channels.find(c=>!c.is_unlocked)||null;
  const c1=[
    '<div class="k">此刻在看总人数（最新数据秒）</div><div class="v">'+curTot+'<span class="u">人</span></div>'+sparkSvg(trendsData?trendsData.total_people:[],'#38bdf8')+'<div class="n">窗口均值 '+(sumTr?sumTr.avg_total_people:'-')+' 人 · 近 60s 均值 '+k.current_viewers_window_avg+' 人</div>',
    '<div class="k">窗口峰值同时在看</div><div class="v">'+(sumTr?sumTr.peak_total_people:'-')+'<span class="u">人</span></div><div class="n">'+(sumTr&&sumTr.peak_label?('出现于 '+esc(sumTr.peak_label)):'所选时间窗口内')+'</div>',
    '<div class="k">此刻最热频道（Top1）</div><div class="v" style="font-size:19px">'+(tc?esc(tc.label):'-')+'</div><div class="n">'+(tc?('该秒 '+tc.people+' 人 · 人数占比 '+tc.people_pct+'%'):'暂无')+'</div>',
    '<div class="k">窗口份额第一频道</div><div class="v" style="font-size:19px">'+(topShare?esc(topShare.label):'-')+'</div><div class="n">'+(topShare?('近 60s 份额 '+topShare.share_pct+'% · 均 '+topShare.avg_concurrent_people+' 人'):'暂无')+'</div>',
    '<div class="k">总收视率 TR / 有效家庭占比</div><div class="v">'+(amS&&amS.tr_pop_pct!=null?(amS.tr_pop_pct+'<span class="u">%</span>'):'-' )+'</div><div class="n">'+ (amS?('有效家庭占比 '+fv(amS.hut_household_pct,'%')+' · 终端总收视率 '+fv(amS.tr_terminal_pct,'%')):'深度指标加载中')+'</div>',
    '<div class="k">有效到达家庭（去重）</div><div class="v">'+(amS?amS.raw_reach_households:'-')+'<span class="u">户</span></div><div class="n">'+(amS?('家庭到达率 '+fv(amS.raw_reach_hh_pct,'%')+' · ≥'+metricsData.reach_min_s+'s · 基数 '+((st&&st.effective_population)?st.effective_population:'未设')):'逐秒窗口统计中')+'</div>',
    '<div class="k">观众人均收视时长 ATV</div><div class="v">'+(amS&&amS.raw_atv_minutes!=null?amS.raw_atv_minutes:'-')+'<span class="u">分钟</span></div><div class="n">'+(amS?('人均日收视 '+fv(amS.per_capita_daily_min,' 分')+' · 窗口总时长 '+amS.total_viewer_hours+' h'):'统计中')+'</div>',
    '<div class="k">节目 vs 广告注意力差</div><div class="v">'+(amS&&amS.prog_minus_ad_pp!=null?('+'+amS.prog_minus_ad_pp):'-')+'<span class="u">pp</span></div><div class="n">'+(amS?('节目注意力 '+fv(amS.prog_attention_pct,'%')+' / 广告注意力 '+fv(amS.ad_attention_pct,'%')):'统计中')+'</div>'
  ];
  document.getElementById('kpis').innerHTML=c1.map(x=>'<div class="kcard">'+x+'</div>').join('');

  const s=ov.snapshot;
  document.getElementById('snapInfo').textContent='快照秒桶：'+s.time_label+' · 该秒合计 '+s.total_people+' 人 · 同秒各台人数占比合计 100%';
  document.getElementById('snapBars').innerHTML=barsHtml(s.channels,'people','people_pct',' 人');
  document.getElementById('nowInfo').textContent='统计窗口截至 '+fmtT(nw.max_ts)+'（'+nw.effective_seconds+' 秒有效窗口）· 份额% = 已锁定频道观众·秒占比';
  document.getElementById('nowTable').innerHTML='<tr><th>#</th><th>频道</th><th>平均人数</th><th>收视份额</th><th>家庭数</th><th>窗口触达</th><th>面向屏幕</th></tr>'+
    nw.channels.slice(0,10).map(r=>'<tr><td>'+r.rank+'</td><td>'+esc(r.label)+'</td><td>'+r.avg_concurrent_people+'</td><td>'+(r.share_pct!=null?r.share_pct+'%':'单列')+'</td><td>'+r.households+'</td><td>'+r.window_reach_viewers+'</td><td>'+r.facing_tv_pct+'%</td></tr>').join('');
}

function trendsUrl(){
  const h=document.getElementById('winH').value, b=document.getElementById('bucketS').value;
  return '/api/admin/analytics/trends?hours='+h+'&bucket_s='+b+'&top_channels=10&include_unlocked=0';
}
async function loadTrendsOnly(){
  trendsData=await api(trendsUrl());
  renderLegend();renderMainTrend();renderSmallMultiples();
}

function chMetricArr(ch,metric){
  if(!trendsData)return [];
  if(metric==='share')return trendsData.ch_shares[ch]||[];
  if(metric==='rating')return trendsData.ch_ratings_terminal[ch]||[];
  return trendsData.ch_people[ch]||[];
}
function visibleSeriesKeys(){
  if(!trendsData)return [];
  const all=trendsData.series.map(s=>s.channel_key);
  if(soloCh)return all.includes(soloCh)?[soloCh]:all.slice(0,1);
  return all.filter(k=>!hiddenChs.has(k));
}
function renderLegend(){
  const el=document.getElementById('mainLegend');
  if(!trendsData){el.innerHTML='';return}
  const totOff=!document.getElementById('totalLine').checked;
  let html='<span class="chip'+(totOff?' off':'')+'" id="chipTotal" style="border-color:#64748b"><span class="sw" style="background:#f8fafc"></span>全局总人数</span>';
  html+=trendsData.series.map(s=>{
    const c=colorOf(s.channel_key),off=hiddenChs.has(s.channel_key)||(soloCh&&soloCh!==s.channel_key);
    return '<span class="chip'+(off?' off':'')+'" data-ch="'+esc(s.channel_key)+'"><span class="sw" style="background:'+c+'"></span>'+esc(s.label)+'</span>';
  }).join('');
  el.innerHTML=html;
  document.getElementById('chipTotal').onclick=()=>{
    const cb=document.getElementById('totalLine');cb.checked=!cb.checked;onMetricToggleUI();renderMainTrend();
  };
  el.querySelectorAll('[data-ch]').forEach(node=>{
    node.onclick=()=>{
      const ch=node.getAttribute('data-ch');
      if(soloCh){soloCh=null;hiddenChs.clear();}
      if(hiddenChs.has(ch))hiddenChs.delete(ch);else hiddenChs.add(ch);
      renderLegend();renderMainTrend();renderSmallMultiples();
    };
  });
  const addSel=document.getElementById('addCh');
  const curIn=new Set(trendsData.series.map(s=>s.channel_key));
  addSel.innerHTML='<option value="">+ 添加频道到趋势</option>'+allChLabels.filter(c=>!curIn.has(c.channel_key)).map(c=>'<option value="'+esc(c.channel_key)+'">'+esc(c.label)+'</option>').join('');
}
async function addChannel(ch){
  if(!ch)return;
  if(trendsData.series.some(s=>s.channel_key===ch)){hiddenChs.delete(ch);soloCh=null;renderLegend();renderMainTrend();renderSmallMultiples();return}
  const h=document.getElementById('winH').value,b=document.getElementById('bucketS').value;
  trendsData=await api('/api/admin/analytics/trends?hours='+h+'&bucket_s='+b+'&top_channels=10&channels='+encodeURIComponent(ch));
  hiddenChs.delete(ch);soloCh=null;
  renderLegend();renderMainTrend();renderSmallMultiples();
}
function onMetricToggleUI(){
  const m=document.getElementById('metric').value;
  document.getElementById('totalLineWrap').style.display=m==='people'?'':'none';
  document.getElementById('ydayWrap').style.display=m==='people'?'':'none';
}
function onMetricChange(){
  const m=document.getElementById('metric').value;
  if(m!=='people'&&soloCh){/* keep solo per channel rating/share */}
  onMetricToggleUI();renderMainTrend();
}
function renderAllCharts(){renderMainTrend();renderSmallMultiples()}

function renderMainTrend(){
  const box=document.getElementById('mainChart');
  if(!trendsData||!trendsData.ts||!trendsData.ts.length){box.innerHTML='<div class="muted">所选窗口暂无趋势数据</div>';document.getElementById('trendStrip').innerHTML='';return}
  const metric=document.getElementById('metric').value;
  const ts=trendsData.ts, n=ts.length;
  const W=1360,H=380,L=64,R=24,T=18,B=40,pw=W-L-R,ph=H-T-B;
  const xAt=i=>L+(n<=1?pw/2:i/(n-1)*pw);
  const keys=visibleSeriesKeys();
  const showTot=(metric==='people'&&document.getElementById('totalLine').checked);
  const showY=(metric==='people'&&document.getElementById('yday').checked&&trendsData.yesterday&&trendsData.yesterday.available);

  let maxV=metric==='share'?10:5;
  const scanArr=a=>{for(const v of a){if(v!=null&&isFinite(v)&&v>maxV)maxV=v}};
  for(const ch of keys)scanArr(chMetricArr(ch,metric));
  if(showTot)scanArr(trendsData.total_people);
  if(showY)scanArr(trendsData.yesterday.total_people);
  const yMax=niceCeil(maxV*1.05);
  const yAt=v=>T+ph-(v/yMax)*ph;
  const unit=metric==='people'?'人':'%';

  let svg='<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:auto;display:block" id="mainSvg">';
  for(let g=0;g<=4;g++){
    const gv=yMax*g/4,gy=yAt(gv);
    svg+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+gy.toFixed(1)+'" y2="'+gy.toFixed(1)+'" stroke="#232d38" stroke-width="1"/>';
    svg+='<text x="'+(L-8)+'" y="'+(gy+4).toFixed(1)+'" text-anchor="end" fill="#8b98a5" font-size="11">'+gv.toFixed(metric==='people'?0:1)+unit+'</text>';
  }
  const xtN=Math.min(11,n);
  for(let k=0;k<xtN;k++){
    const idx=Math.round(k*(n-1)/Math.max(1,xtN-1)),xx=xAt(idx);
    svg+='<line x1="'+xx.toFixed(1)+'" x2="'+xx.toFixed(1)+'" y1="'+T+'" y2="'+(T+ph)+'" stroke="#1a222c" stroke-width="1"/>';
    svg+='<text x="'+xx.toFixed(1)+'" y="'+(H-12)+'" text-anchor="middle" fill="#8b98a5" font-size="11">'+esc(trendsData.labels[idx])+'</text>';
  }
  if(showY){
    svg+='<path d="'+pathFrom(trendsData.yesterday.total_people,xAt,yAt)+'" fill="none" stroke="#94a3b8" stroke-width="1.8" stroke-dasharray="6 4" opacity="0.85"/>';
  }
  for(const ch of keys){
    svg+='<path d="'+pathFrom(chMetricArr(ch,metric),xAt,yAt)+'" fill="none" stroke="'+colorOf(ch)+'" stroke-width="'+(soloCh?2.6:1.8)+'" stroke-linejoin="round" stroke-linecap="round"/>';
  }
  if(showTot){
    svg+='<path d="'+pathFrom(trendsData.total_people,xAt,yAt)+'" fill="none" stroke="#f8fafc" stroke-width="2.8" stroke-linejoin="round"/>';
  }
  svg+='<g id="crossG" style="display:none"><line id="crossL" y1="'+T+'" y2="'+(T+ph)+'" stroke="#cbd5e1" stroke-width="1" stroke-dasharray="3 3"/></g>';
  svg+='<rect id="hitRect" x="'+L+'" y="'+T+'" width="'+pw+'" height="'+ph+'" fill="transparent"/>';
  svg+='</svg>';
  box.innerHTML=svg;

  const svgEl=document.getElementById('mainSvg'),crossG=document.getElementById('crossG'),crossL=document.getElementById('crossL'),tip=document.getElementById('chTip');
  document.getElementById('hitRect').addEventListener('mousemove',e=>{
    const r=svgEl.getBoundingClientRect();
    const mx=(e.clientX-r.left)*(W/r.width);
    let idx=Math.round((mx-L)/pw*(n-1));idx=Math.max(0,Math.min(n-1,idx));
    const cx=xAt(idx);
    crossG.style.display='block';crossL.setAttribute('x1',cx.toFixed(1));crossL.setAttribute('x2',cx.toFixed(1));
    const rows=[];
    if(metric==='people'&&trendsData.total_people[idx]!=null)rows.push({c:'#f8fafc',l:'全局总在看',v:trendsData.total_people[idx]+' 人'});
    const items=[];
    for(const ch of keys){
      const arr=chMetricArr(ch,metric),v=arr[idx];
      if(v!=null)items.push({ch,v,label:(trendsData.series.find(s=>s.channel_key===ch)||{}).label||ch});
    }
    items.sort((a,b)=>b.v-a.v);
    for(const it of items)rows.push({c:colorOf(it.ch),l:it.label,v:it.v+(metric==='people'?' 人':'%')});
    if(showY&&trendsData.yesterday.total_people[idx]!=null)rows.push({c:'#94a3b8',l:'昨日同时段',v:trendsData.yesterday.total_people[idx]+' 人'});
    tip.innerHTML='<div class="t">'+esc(trendsData.labels[idx])+'</div>'+rows.slice(0,14).map(r=>'<div class="r"><span><span class="sw" style="background:'+r.c+'"></span>'+esc(r.l)+'</span><b>'+esc(r.v)+'</b></div>').join('');
    tip.style.display='block';
    const px=cx*(r.width/W);
    tip.style.left=(px<r.width*0.64?(px+16):(px-tip.offsetWidth-16))+'px';
    tip.style.top='12px';
  });
  document.getElementById('hitRect').addEventListener('mouseleave',()=>{crossG.style.display='none';tip.style.display='none'});

  const s=trendsData.summary;
  const chgTxt=s.change_vs_yesterday_pct!=null?('（较昨日同时段 '+(s.change_vs_yesterday_pct>=0?'+':'')+s.change_vs_yesterday_pct+'%）'):'';
  document.getElementById('trendStrip').innerHTML=
    '<span>窗口平均同时在看：<b>'+s.avg_total_people+' 人</b></span>'+
    '<span>峰值：<b>'+s.peak_total_people+' 人</b>'+(s.peak_label?('（'+esc(s.peak_label)+'）'):'')+'</span>'+
    '<span>昨日同时段均值：<b>'+(s.yesterday_avg_total_people!=null?s.yesterday_avg_total_people+' 人':'无数据')+'</b> <span class="muted">'+esc(chgTxt)+'</span></span>'+
    '<span>累计观众时长：<b>'+s.total_viewer_hours+' 小时</b></span>'+
    '<span class="muted">桶粒度 '+trendsData.bucket_s+' 秒 · 共 '+n+' 个时间桶'+(soloCh?' · 当前单台聚焦中':'')+'</span>';
}

function renderSmallMultiples(){
  const grid=document.getElementById('smGrid');
  document.getElementById('soloClearBtn').style.display=soloCh?'':'none';
  if(!trendsData||!trendsData.series.length){grid.innerHTML='<div class="muted">暂无单台趋势数据</div>';return}
  const showY=document.getElementById('yday').checked&&trendsData.yesterday&&trendsData.yesterday.available;
  grid.innerHTML=trendsData.series.map(s=>{
    const ch=s.channel_key, arr=trendsData.ch_people[ch]||[];
    const vals=arr.filter(v=>v!=null&&isFinite(v));
    const mean=vals.length?vals.reduce((a,b)=>a+b,0)/vals.length:0;
    const peak=vals.length?Math.max(...vals):0;
    const yMax=niceCeil(Math.max(1,peak)*1.12);
    const W=280,H=92,L=26,R=8,T=14,B=16,pw=W-L-R,ph=H-T-B;
    const xAt=i=>L+(arr.length<=1?pw/2:i/(arr.length-1)*pw);
    const yAt=v=>T+ph-(v/yMax)*ph;
    const line=pathFrom(arr,xAt,yAt);
    const c=colorOf(ch);
    let area='';
    if(line){
      const firstIdx=arr.findIndex(v=>v!=null),lastIdx=(()=>{for(let i=arr.length-1;i>=0;i--)if(arr[i]!=null)return i;return 0})();
      area='M'+xAt(firstIdx).toFixed(1)+' '+(T+ph).toFixed(1)+' '+line.slice(1)+'L'+xAt(lastIdx).toFixed(1)+' '+(T+ph).toFixed(1)+' Z';
    }
    const yMean=yAt(mean);
    let yd='';
    if(showY){yd='<path d="'+pathFrom(trendsData.yesterday.ch_people[ch]||[],xAt,yAt)+'" fill="none" stroke="#94a3b8" stroke-width="1.1" stroke-dasharray="3 3" opacity="0.7"/>';}
    const pkIdx=arr.indexOf(peak);
    const isSolo=soloCh===ch;
    const tamRow=metricsData?metricsData.channels.find(r=>r.channel_key===ch):null;
    return '<div class="sm-card'+(isSolo?' solo':'')+'" data-sm="'+esc(ch)+'">'+
      '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px"><b style="font-size:13px;color:#e8edf2">'+esc(s.label)+'</b><span class="muted" style="font-size:11px">'+(isSolo?'聚焦中（点击恢复）':'点击主图聚焦')+'</span></div>'+
      '<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:auto;display:block;margin-top:4px">'+
        '<text x="2" y="'+(T+4)+'" fill="#64748b" font-size="9">'+yMax+'</text>'+
        '<text x="10" y="'+(T+ph)+'" fill="#64748b" font-size="9">0</text>'+
        (area?'<path d="'+area+'" fill="'+c+'" opacity="0.13"/>':'')+
        yd+
        '<path d="'+line+'" fill="none" stroke="'+c+'" stroke-width="1.8"/>'+
        '<line x1="'+L+'" x2="'+(W-R)+'" y1="'+yMean.toFixed(1)+'" y2="'+yMean.toFixed(1)+'" stroke="#94a3b8" stroke-width="1" stroke-dasharray="3 3" opacity="0.7"/>'+
        (vals.length&&pkIdx>=0?'<rect x="'+(xAt(pkIdx)-2.2).toFixed(1)+'" y="'+(yAt(peak)-2.2).toFixed(1)+'" width="4.4" height="4.4" fill="'+c+'"/>':'')+
        '<text x="'+(W-R)+'" y="10" text-anchor="end" fill="#cbd5e1" font-size="10">均 '+mean.toFixed(1)+' · 峰 '+peak.toFixed(1)+'</text>'+
      '</svg>'+
      '<div class="muted" style="font-size:11px">窗口均 '+s.avg_people+' 人'+(tamRow?(' · 份额 '+fv(tamRow.share_pct,'%')+' · 终端收视率 '+fv(tamRow.rating_terminal_pct,'%')):'')+'</div>'+
    '</div>';
  }).join('');
  grid.querySelectorAll('[data-sm]').forEach(el=>{
    el.onclick=()=>{
      const ch=el.getAttribute('data-sm');
      if(soloCh===ch){soloCh=null;}else{soloCh=ch;hiddenChs.delete(ch);}
      renderLegend();renderMainTrend();renderSmallMultiples();
    };
  });
}
function clearSolo(){soloCh=null;renderLegend();renderMainTrend();renderSmallMultiples()}

async function loadMetrics(){
  const h=document.getElementById('winH').value;
  const [am,rg]=await Promise.all([
    api('/api/admin/analytics/audience-metrics?hours='+h),
    api('/api/admin/analytics/regions?hours='+h)
  ]);
  metricsData=am;
  renderTamTable();
  renderFlow(am);
  renderReachCurve(am);
  renderRegions(rg);
  renderKpisCards();
  if(trendsData)renderSmallMultiples();
  if(metricsData.settings&&metricsData.reach_min_s)document.getElementById('reachSel').value=String(metricsData.reach_min_s);
  renderLegend();
}

function renderTamTable(){
  if(!metricsData)return;
  const am=metricsData, rw=am.raw_window, st=am.settings;
  document.getElementById('metricsWindowNote').innerHTML=
    '分钟汇总窗口：'+esc(fmtDT(am.from_ts))+' ~ '+esc(fmtDT(am.to_ts))+'　｜　逐秒明细行为窗口（到达/ATV/驻留/换台）：'+
    (rw?(esc(rw.from_label)+' ~ '+esc(rw.to_label)+'，占所选窗口 '+rw.coverage_pct_of_requested+'%'):'暂无原始秒数据')+
    '　｜　人口基数：<b style="color:#e8edf2">'+st.effective_population+'</b>（'+esc(st.population_note)+'）';
  let h='<thead><tr class="grp"><th style="text-align:left">频道</th><th colspan="5">所选窗口汇总（分钟预聚合）</th><th colspan="3">到达与收视时长（逐秒窗口）</th><th colspan="4">驻留与换台流（逐秒窗口）</th><th colspan="3">节目 / 广告注意力（所选窗口）</th></tr>'+
    '<tr><th>频道（类型）</th><th>平均人数</th><th>峰值人数</th><th>份额%</th><th>人口收视率%</th><th>终端收视率%</th>'+
    '<th>到达家庭</th><th>家庭到达率%</th><th>人均 ATV(分)</th>'+
    '<th>均驻留(分)</th><th>流入</th><th>流出</th><th>净流入</th>'+
    '<th>节目注意力</th><th>广告注意力</th><th>差值(pp)</th></tr></thead><tbody>';
  for(const r of am.channels){
    const net=r.net_switch;
    const netHtml=net>0?'<span class="pos">+'+net+'</span>':(net<0?'<span class="neg">'+net+'</span>':String(net));
    const dpp=r.prog_minus_ad_pp;
    const dHtml=dpp==null?'<span class="muted">-</span>':(dpp>=0?'<span class="pos">+'+dpp+'</span>':'<span class="neg">'+dpp+'</span>');
    h+='<tr><td><div>'+esc(r.label)+'</div><div class="muted" style="font-size:10.5px">'+esc(r.genre)+'</div></td>'+
      '<td>'+r.avg_concurrent_people+'</td><td>'+r.peak_concurrent_people+'</td><td>'+fv(r.share_pct,'%')+'</td>'+
      '<td>'+fv(r.rating_pop_pct,'%')+'</td><td>'+fv(r.rating_terminal_pct,'%')+'</td>'+
      '<td>'+(r.is_unlocked?'-':r.reach_households)+'</td><td>'+fv(r.reach_hh_pct,'%')+'</td><td>'+fv(r.atv_minutes,'')+'</td>'+
      '<td>'+fv(r.avg_stay_min,'')+'</td><td>'+r.switch_in+'</td><td>'+r.switch_out+'</td><td>'+netHtml+'</td>'+
      '<td>'+fv(r.prog_attention_pct,'%')+'</td><td>'+fv(r.ad_attention_pct,'%')+'</td><td>'+dHtml+'</td></tr>';
  }
  h+='</tbody>';
  document.getElementById('tamTable').innerHTML=h;
  document.getElementById('defList').innerHTML=Object.values(am.definitions).map(d=>'<li>'+esc(d)+'</li>').join('');
}

function renderFlow(am){
  const fl=am.flows_top||[];
  const maxC=Math.max(1,...fl.map(f=>f.count));
  document.getElementById('flowNote').textContent='逐秒明细窗口内共发生 '+am.summary.total_switches+' 次直接换台（间隔 ≤10s）';
  document.getElementById('flowBars').innerHTML=fl.length?fl.map(f=>{
    const w=Math.max(3,Math.min(100,f.count/maxC*100));
    return '<div class="hbar-row"><div class="hbar-label" style="width:160px" title="'+esc(f.from_label+' → '+f.to_label)+'">'+esc(f.from_label)+' → '+esc(f.to_label)+'</div><div class="hbar-track"><div class="hbar-fill" style="width:'+w.toFixed(1)+'%;background:#38bdf8"></div></div><div class="hbar-val" style="width:54px">'+f.count+' 次</div></div>';
  }).join(''):'<div class="muted">该逐秒窗口内暂无明显跨频道切换记录</div>';
  const idd=(am.channels||[]).filter(c=>!c.is_unlocked).slice().sort((a,b)=>b.net_switch-a.net_switch);
  const gain=idd.filter(c=>c.net_switch>0).slice(0,3), loss=idd.filter(c=>c.net_switch<0).slice(-3).reverse();
  document.getElementById('netSummary').innerHTML=
    '<div>净流入最多：'+(gain.map(c=>esc(c.label)+' <b class="pos">+'+c.net_switch+'</b>').join('、')||'<span class="muted">暂无</span>')+'</div>'+
    '<div>净流出最多：'+(loss.map(c=>esc(c.label)+' <b class="neg">'+c.net_switch+'</b>').join('、')||'<span class="muted">暂无</span>')+'</div>';
}

function renderReachCurve(am){
  const rc=am.reach_curve||{},box=document.getElementById('reachChart');
  if(!rc.available||!rc.points.length){box.innerHTML='<div class="muted">暂无累计到达曲线数据</div>';document.getElementById('reachLegend').innerHTML='';return}
  document.getElementById('reachNote').textContent='逐秒明细窗口内，累计观看 ≥'+am.reach_min_s+' 秒的去重规模增长（实线：全部触达标识；彩色：Top5 频道标识）';
  const pts=rc.points,n=pts.length;
  const W=430,H=210,L=44,R=12,T=14,B=28,pw=W-L-R,ph=H-T-B;
  const maxV=Math.max(1,...pts.map(p=>Math.max(p.total_reach,...Object.values(p.channels||{}))));
  const yMax=niceCeil(maxV);
  const xAt=i=>L+(n<=1?pw/2:i/(n-1)*pw),yAt=v=>T+ph-(v/yMax)*ph;
  const arrAll=pts.map(p=>p.total_reach);
  let svg='<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:auto;display:block">';
  for(let g=0;g<=3;g++){const gv=yMax*g/3,gy=yAt(gv);svg+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+gy+'" y2="'+gy+'" stroke="#232d38"/><text x="'+(L-6)+'" y="'+(gy+4)+'" text-anchor="end" fill="#8b98a5" font-size="10">'+Math.round(gv)+'</text>'}
  [0,Math.floor((n-1)/2),n-1].forEach(i=>{svg+='<text x="'+xAt(i)+'" y="'+(H-8)+'" text-anchor="middle" fill="#8b98a5" font-size="10">'+esc(pts[i].label)+'</text>'});
  for(const s of (rc.series||[])){svg+='<path d="'+pathFrom(pts.map(p=>(p.channels||{})[s.channel_key]),xAt,yAt)+'" fill="none" stroke="'+colorOf(s.channel_key)+'" stroke-width="1.5"/>';}
  svg+='<path d="'+pathFrom(arrAll,xAt,yAt)+'" fill="none" stroke="#f8fafc" stroke-width="2.4"/>';
  svg+='</svg>';
  box.innerHTML=svg;
  document.getElementById('reachLegend').innerHTML='<span class="muted">白线=全部累计触达</span>'+(rc.series||[]).map(s=>'<span class="chip" style="cursor:default"><span class="sw" style="background:'+colorOf(s.channel_key)+'"></span>'+esc(s.label)+'</span>').join('');
}

function renderRegions(rg){
  document.getElementById('regionNote').textContent=(rg.available&&rg.raw_window)?('逐秒明细窗口内聚合 · 各城市平均同时在看人数与占比（覆盖 '+(rg.raw_window.covered_s)+' 秒）'):'暂无地区数据';
  const list=rg.regions||[], maxA=Math.max(1,...list.map(r=>r.avg_people));
  document.getElementById('regionBars').innerHTML=list.length?list.map(r=>{
    const w=Math.max(3,Math.min(100,r.avg_people/maxA*100));
    const t1=(r.top_channels||[])[0];
    return '<div class="hbar-row"><div class="hbar-label" title="'+esc(r.region)+'">'+esc(r.region)+'</div><div class="hbar-track"><div class="hbar-fill" style="width:'+w.toFixed(1)+'%;background:#22c55e"></div></div><div class="hbar-val" style="width:86px">'+r.avg_people+' 人 ('+r.share_of_present_pct+'%)</div></div>'+
      '<div class="muted" style="font-size:11px;margin:-3px 0 5px 126px">本地最热：'+(t1?(esc(t1.label)+'（份额 '+t1.share_pct+'%）'):'-')+' · 活跃 '+r.households_active+' 户</div>';
  }).join(''):'<div class="muted">暂无地区数据（家庭未填写 location 时全部归入「未填写地区」）</div>';
}

async function loadHeatAndProfile(){
  const h=document.getElementById('winH').value;
  const [hm,pf]=await Promise.all([
    api('/api/admin/analytics/time-heatmap?hours='+h+'&top_channels=8'),
    api('/api/admin/analytics/audience-profile?hours='+h)
  ]);
  const nonEmpty=(hm.rows||[]).filter(r=>r.total_identified_person_s>0);
  if(nonEmpty.length){
    const peak=nonEmpty.slice().sort((a,b)=>b.total_identified_person_s-a.total_identified_person_s)[0];
    const topTxt=(peak.top3||[]).map(t=>esc(t.label)+' '+t.share_pct+'%').join('、');
    document.getElementById('heatSummary').innerHTML='观众最高峰时段：<b style="color:#e8edf2">'+esc(peak.label)+'</b>（总平均 '+peak.avg_people_total+' 人）· 该时段热门：'+topTxt+'　｜　单元格 % 为该小时频道份额，下方数字为该小时平均同时人数';
  }else document.getElementById('heatSummary').textContent='所选时段暂无汇总数据';
  let ht='<tr><th>时段</th><th>平均总人数</th>'+hm.channels.map(c=>'<th>'+esc(c.label)+'</th>').join('')+'<th>该时段 Top 频道</th></tr>';
  ht+=hm.rows.map(r=>{
    const tds=hm.channels.map(c=>{
      const cell=r.cells[c.channel_key]||{share_pct:0,avg_people:0};
      const a=Math.min(0.62,Math.max(0,cell.share_pct)/45);
      return '<td style="background:rgba(59,130,246,'+a.toFixed(2)+');text-align:right">'+cell.share_pct+'%<br><span style="font-size:10.5px;color:#cbd5e1">'+cell.avg_people+'人</span></td>';
    }).join('');
    const t3=(r.top3||[]).slice(0,2).map(t=>esc(t.label)+' '+t.share_pct+'%').join(' / ')||'-';
    return '<tr><td style="white-space:nowrap">'+esc(r.label)+'</td><td>'+r.avg_people_total+'</td>'+tds+'<td style="font-size:11.5px;color:#cbd5e1">'+t3+'</td></tr>';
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

async function loadChannelOptions(){
  const cs=await api('/api/admin/analytics/channels/share?hours='+document.getElementById('winH').value);
  allChLabels=(cs.channels||[]).filter(c=>!c.is_unlocked).map(c=>({channel_key:c.channel_key,label:c.label}));
}

function onWindowChange(){hiddenChs.clear();soloCh=null;reloadAll(true)}
async function reloadAll(full){
  if(!tok){document.getElementById('msg').textContent='请输入 Admin Token 后点击「连接 / 刷新」';return}
  document.getElementById('msg').textContent='加载中…';
  try{
    onMetricToggleUI();
    await loadTrendsOnly();
    const jobs=[loadKpis()];
    if(full){jobs.push(loadMetrics(),loadHeatAndProfile(),loadChannelOptions())}
    await Promise.all(jobs);
    renderLegend();renderMainTrend();renderSmallMultiples();renderKpisCards();
    document.getElementById('msg').textContent='已更新 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
  }catch(e){
    document.getElementById('msg').textContent='请求失败：'+e.message+'（请检查 Admin Token）';
  }
}
async function setUniversePrompt(){
  const cur=metricsData&&metricsData.settings?metricsData.settings.universe_population:0;
  const v=prompt('输入推及总人口基数（人）。\n用于人口收视率 Rating%、总收视率 TR 与人口到达率计算。\n输入 0 表示恢复自动使用家庭登记成员人数。',String(cur||0));
  if(v==null)return;
  const n=parseInt(v,10);
  if(isNaN(n)||n<0){alert('请输入非负整数');return}
  try{await postApi('/api/admin/analytics/settings',{universe_population:n});await loadMetrics();await loadKpis()}catch(e){alert('设置失败：'+e.message)}
}
async function changeReachMin(v){
  try{await postApi('/api/admin/analytics/settings',{reach_min_s:parseInt(v,10)});await loadMetrics();await loadKpis()}catch(e){alert('设置失败：'+e.message)}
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
if(tok){reloadAll(true)}else{document.getElementById('msg').textContent='请输入 Admin Token 后点击「连接 / 刷新」'}
timer=setInterval(()=>{
  if(!tok||!document.getElementById('auto').checked)return;
  tickN++;
  loadKpis().catch(()=>{});
  loadTrendsOnly().catch(()=>{});
  if(tickN%6===0){loadMetrics().catch(()=>{})}
},5000);
</script></body></html>"""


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
    (function(){
      if(!d.tam||!d.tam.channels)return '';
      const s=d.tam.summary,ts=d.trend_summary||{};
      const rows=d.tam.channels.filter(r=>!r.is_unlocked).slice(0,10).map(r=>'<tr><td>'+esc(r.label)+'</td><td>'+r.avg_concurrent_people+'</td><td>'+(r.share_pct!=null?r.share_pct+'%':'-')+'</td><td>'+(r.rating_pop_pct!=null?r.rating_pop_pct+'%':'未设基数')+'</td><td>'+(r.rating_terminal_pct!=null?r.rating_terminal_pct+'%':'-')+'</td><td>'+r.reach_households+'（'+r.reach_hh_pct+'%）</td><td>'+(r.atv_minutes!=null?r.atv_minutes+' 分':'-')+'</td><td>'+(r.avg_stay_min!=null?r.avg_stay_min+' 分':'-')+'</td><td>'+(r.net_switch>0?('+'+r.net_switch):r.net_switch)+'</td><td>'+(r.prog_minus_ad_pp!=null?r.prog_minus_ad_pp:'-')+'</td></tr>').join('');
      const tsLine=ts.avg_total_people!=null?('<p>窗口平均同时在看 <b>'+ts.avg_total_people+' 人</b>，峰值 <b>'+ts.peak_total_people+' 人</b>'+(ts.peak_label?('（'+esc(ts.peak_label)+'）'):'')+'；昨日同时段均值 '+(ts.yesterday_avg_total_people!=null?ts.yesterday_avg_total_people+' 人':'无')+(ts.change_vs_yesterday_pct!=null?('，同比变化 '+(ts.change_vs_yesterday_pct>=0?'+':'')+ts.change_vs_yesterday_pct+'%'):'')+'。</p>'):'';
      return '<h2>三、收视调研核心指标（Rating / Share / Reach / ATV / 驻留换台 / 广告注意力）</h2>'+
        tsLine+
        '<p class="note">总收视率 TR（人口口径）='+(s.tr_pop_pct!=null?s.tr_pop_pct+'%':'未设基数')+'；终端总收视率='+(s.tr_terminal_pct!=null?s.tr_terminal_pct+'%':'-')+'；窗口有效家庭占比='+s.hut_household_pct+'%；节目注意力 '+s.prog_attention_pct+'% vs 广告注意力 '+s.ad_attention_pct+'%（差值 '+s.prog_minus_ad_pp+' 个百分点）。人口基数：'+esc(d.tam.settings.population_note)+'。</p>'+
        '<table><tr><th>频道</th><th>平均人数</th><th>份额</th><th>人口收视率</th><th>终端收视率</th><th>到达家庭(率)</th><th>人均ATV</th><th>均驻留</th><th>净流入</th><th>节目-广告差pp</th></tr>'+rows+'</table>'+
        '<div class="note">到达家庭、ATV、驻留与净流入基于逐秒明细覆盖窗口精确计算'+(d.tam.raw_window?('（'+esc(d.tam.raw_window.from_label)+' ~ '+esc(d.tam.raw_window.to_label)+'）'):'')+'；平均人数与份额基于所选全窗口分钟汇总。详细口径见大屏指标说明。</div>';
    })()+
    '<h2>四、观众最多的时段排行 Top 8（按时段平均人数从高到低）</h2>'+
    '<table><tr><th>时段</th><th>时段平均总人数</th><th>该时段观众最多的频道（份额%，平均人数）</th></tr>'+(hrRows||'<tr><td colspan="3">暂无数据</td></tr>')+'</table>'+
    '<h2>五、各频道观众画像（姿态、情绪与专注度）</h2>'+
    '<table><tr><th>频道</th><th>收视份额</th><th>主要姿态</th><th>主要表情</th><th>面向屏幕%</th><th>看手机%</th><th>平均距离m</th></tr>'+(pfRows||'<tr><td colspan="7">暂无数据</td></tr>')+'</table>'+
    '<h2>六、统计口径说明</h2>'+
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
      '<div class="panel"><h3>24 小时常看时段分布（日均活跃分钟）</h3><div class="vbars">'+vb+'</div><div class="hticks" style="margin-top:4px"><span>0点</span><span>3点</span><span>6点</span><span>9点</span><span>12点</span><span>15点</span><span>18点</span><span>21点</span><span>23点</span></div><div class="muted" style="margin-top:8px">主力时段：'+esc(s.dominant_daypart_label)+' · 高峰小时：'+esc(s.peak_hour_label)+'</div></div>'+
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
