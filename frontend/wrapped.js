// Untrusted values (names from imported archives) are escaped before entering markup.
const { escapeHtml: esc, toNumber: num } = window.SpoolifyHtml;

const MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const MONTHS_FULL = ["January","February","March","April","May","June","July","August","September","October","November","December"];
const DAYS = ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"];
const PROF_ORDER = ["afternoon","evening","morning","night"];
const BAR_CLS = {night:"bn",morning:"bm",afternoon:"ba",evening:"be"};

// ── Dropdown ──────────────────────────────────────────────────────────────────
const yrBtn   = document.getElementById("yr-btn");
const yrPanel = document.getElementById("yr-panel");
const yrLbl   = document.getElementById("yr-lbl");

yrBtn.addEventListener("click", e => {
  e.stopPropagation();
  yrPanel.classList.contains("open") ? closeDD() : openDD();
});
document.addEventListener("click", closeDD);
document.addEventListener("keydown", e => { if(e.key==="Escape") closeDD(); });
function openDD()  { yrPanel.classList.add("open");  yrBtn.setAttribute("aria-expanded","true");  }
function closeDD() { yrPanel.classList.remove("open"); yrBtn.setAttribute("aria-expanded","false"); }

function populateDD(years, sel) {
  yrLbl.textContent = sel;
  yrPanel.innerHTML = "";
  years.slice().reverse().forEach(y => {
    const btn = document.createElement("button");
    btn.className = "yr-opt" + (y===sel?" sel":"");
    btn.setAttribute("role","option");
    btn.setAttribute("aria-selected", y===sel?"true":"false");
    btn.textContent = y;
    btn.addEventListener("click", e => { e.stopPropagation(); closeDD(); if(y!==sel) loadWrapped(y); });
    yrPanel.appendChild(btn);
  });
}

// ── Formatters ────────────────────────────────────────────────────────────────
function fmtHour(h) {
  if(h===null||h===undefined) return "—";
  const p=h<12?"AM":"PM", d=h%12===0?12:h%12;
  return `${d} ${p}`;
}
function fmtMonth(m) {
  if(m === null || m === undefined || m === "") return "—";
  // Handle "YYYY-MM" format — extract just the month part
  if(typeof m === "string" && m.includes("-")) m = m.split("-").pop();
  const idx = parseInt(m, 10) - 1;
  return (idx >= 0 && idx < 12) ? MONTHS[idx] : String(m);
}
function fmtDate(ts) {
  if(!ts) return "—";
  return ts.slice(0,10);
}

// Peak hour of the UTC hourly array (hours are shown in UTC; see C-10).
function utcPeakHour(hourlyMinutes) {
  if (!hourlyMinutes || !hourlyMinutes.length) return null;
  const maxVal = Math.max(...hourlyMinutes);
  return maxVal === 0 ? null : hourlyMinutes.indexOf(maxVal);
}

// ── Ranked list ───────────────────────────────────────────────────────────────
function renderRanked(el, items, rowFn) {
  el.innerHTML = "";
  if(!items||!items.length) {
    const p=document.createElement("p"); p.className="list-empty"; p.textContent="No data for this year."; el.appendChild(p); return;
  }
  const maxM = items[0].minutes || 1;
  items.forEach((item,i)=>{
    const li=document.createElement("li"); li.className="ranked-item";
    const rCls=i===0?"r1":i===1?"r2":i===2?"r3":"";
    const pct=maxM>0?Math.round(item.minutes/maxM*100):0;
    li.innerHTML=`<span class="rank-n ${rCls}">${i+1}</span>
      <div class="rank-info">${rowFn(item)}<div class="rank-bar-wrap"><div class="rank-bar" style="width:${pct}%"></div></div></div>`;
    el.appendChild(li);
  });
}

// ── Profile ───────────────────────────────────────────────────────────────────
function renderProfile(data) {
  const p=data.profile?.primary;
  document.getElementById("prof-primary").textContent = p ? p.charAt(0).toUpperCase()+p.slice(1)+" listener" : "—";
  const el=document.getElementById("prof-bars"); el.innerHTML="";
  const pct=data.profile?.bucket_pct||{};
  PROF_ORDER.slice().sort((a,b)=>(pct[b]||0)-(pct[a]||0)).forEach(lbl=>{
    const v=num(pct[lbl]);
    el.insertAdjacentHTML("beforeend",`<div class="pb-row">
      <span class="pb-lbl">${lbl}</span>
      <div class="pb-track"><div class="pb-fill ${BAR_CLS[lbl]}" style="width:${v.toFixed(1)}%"></div></div>
      <span class="pb-pct">${v.toFixed(0)}%</span></div>`);
  });
}

// ── Heatmap ───────────────────────────────────────────────────────────────────
function renderHeatmap(heatmapRows, year) {
  const lookup={};
  heatmapRows.forEach(r=>{ lookup[r.date]=r; });
  const maxMin=Math.max(...heatmapRows.map(r=>r.minutes),1);

  function level(m, plays) {
    if(!m && !plays) return 0;
    if(!m) return 1; // has plays but <1 min
    const p=m/maxMin;
    if(p<.2) return 1; if(p<.45) return 2; if(p<.75) return 3; return 4;
  }

  const start=new Date(0);
  start.setUTCFullYear(year,0,1);
  const startDow=start.getUTCDay(); // 0=Sun
  const cells=[];
  // padding before Jan 1
  for(let i=0;i<startDow;i++) cells.push({empty:true});
  const end=new Date(start);
  end.setUTCMonth(11,31);
  for(let d=new Date(start);d<=end;d.setUTCDate(d.getUTCDate()+1)) {
    const ds=d.toISOString().slice(0,10);
    cells.push({date:ds, data:lookup[ds]||null});
  }
  // pad to full columns
  while(cells.length%7!==0) cells.push({empty:true});

  // month labels
  const weeks=cells.length/7;
  const monthEl=document.getElementById("hm-months");
  monthEl.innerHTML="";
  // add space for dow labels
  monthEl.style.paddingLeft="33px";
  let lastMonth=-1, colW=15; // 13px cell + 2px gap
  const spans=new Array(weeks).fill(-1);
  cells.forEach((c,idx)=>{
    if(c.empty||!c.date) return;
    const m=parseInt(c.date.slice(5,7),10)-1;
    const col=Math.floor(idx/7);
    if(m!==lastMonth){ spans[col]=m; lastMonth=m; }
  });
  const row=document.createElement("div");
  row.style.cssText="display:flex;width:100%";
  for(let w=0;w<weeks;w++){
    const sp=document.createElement("span");
    sp.style.cssText=`display:inline-block;width:${colW}px;flex-shrink:0;overflow:visible;`;
    sp.textContent=spans[w]>=0?MONTHS[spans[w]]:"";
    row.appendChild(sp);
  }
  monthEl.appendChild(row);

  // grid cells
  const grid=document.getElementById("hm-grid");
  grid.innerHTML="";
  const tip=document.getElementById("hm-tip");

  cells.forEach(c=>{
    const div=document.createElement("div");
    if(c.empty) { div.className="hm-cell hm-empty"; }
    else {
      const lv=level(c.data?.minutes||0, c.data?.plays||0);
      div.className=`hm-cell hm${lv}`;
      div.dataset.date=c.date;
      if(c.data) {
        div.dataset.min=c.data.minutes;
        div.dataset.plays=c.data.plays;
      }
      div.addEventListener("mouseenter", e=>{
        const d=c.date;
        const hrs=c.data?Math.round(c.data.minutes/60):0;
        const plays=num(c.data?.plays);
        const min=num(c.data?.minutes);
        tip.innerHTML=`<b>${d}</b> &nbsp;${hrs}h ${min%60}m &nbsp;·&nbsp; ${plays.toLocaleString()} plays`;
        tip.style.display="block";
      });
      div.addEventListener("mousemove", e=>{
        tip.style.left=(e.clientX+14)+"px";
        tip.style.top=(e.clientY-10)+"px";
      });
      div.addEventListener("mouseleave", ()=>{ tip.style.display="none"; });
    }
    grid.appendChild(div);
  });
}

// ── Monthly trend bar chart ───────────────────────────────────────────────────
function renderMonthly(rows, peakMonthNum) {
  const el=document.getElementById("monthly-chart");
  if(!rows||!rows.length){ el.innerHTML='<p class="list-empty">No monthly data.</p>'; return; }
  const maxM=Math.max(...rows.map(r=>r.minutes),1);
  const peakM=parseInt(peakMonthNum,10)||0;
  let html='<div class="bar-chart">';
  rows.forEach(r=>{
    const barH=Math.max(r.minutes/maxM*68,2).toFixed(0);
    const isPeak=r.month===peakM;
    const hrs=Math.round(r.minutes/60);
    html+=`<div class="bar-col" title="${MONTHS_FULL[r.month-1]}: ${hrs}h, ${num(r.plays).toLocaleString()} plays">
      <div class="bar-fill${isPeak?" peak":""}" style="height:${barH}px"></div>
      <div class="bar-lbl">${MONTHS[r.month-1]}</div></div>`;
  });
  html+="</div>";
  el.innerHTML=html;
}

// ── Weekday bar chart ─────────────────────────────────────────────────────────
function renderWeekday(wdMap) {
  const el=document.getElementById("weekday-chart");
  const note=document.getElementById("weekday-note");
  const keys=["Mon","Tue","Wed","Thu","Fri","Sat","Sun"];
  const vals=keys.map(k=>wdMap[k]?.minutes||0);
  const maxV=Math.max(...vals,1);
  const topIdx=vals.indexOf(Math.max(...vals));
  let html='<div class="bar-chart">';
  keys.forEach((k,i)=>{
    const barH=Math.max(vals[i]/maxV*68,2).toFixed(0);
    const hrs=Math.round(vals[i]/60);
    html+=`<div class="bar-col" title="${k}: ${hrs}h">
      <div class="bar-fill${i===topIdx?" peak":""}" style="height:${barH}px"></div>
      <div class="bar-lbl">${k}</div></div>`;
  });
  html+="</div>";
  el.innerHTML=html;
  note.textContent=`Your biggest listening day is ${keys[topIdx]}.`;
}

// ── 24h heatmap ───────────────────────────────────────────────────────────────
function renderHourGrid(hourlyUtc) {
  const maxV=Math.max(...hourlyUtc,1);
  const el=document.getElementById("hr-grid"); el.innerHTML="";
  hourlyUtc.forEach((m,h)=>{
    const p=m/maxV;
    const opacity=m===0?0.05:0.15+p*0.85;
    const div=document.createElement("div");
    div.className="hr-cell";
    div.style.background=`rgba(139,92,246,${opacity.toFixed(2)})`;
    div.title=`${fmtHour(h)} UTC: ${Math.round(m/60)}h`;
    el.appendChild(div);
  });
}

// ── Diversity ─────────────────────────────────────────────────────────────────
function renderDiversity(div, totalPlays) {
  const ua  = num(div.unique_artists);
  const ut  = num(div.unique_tracks);
  const uab = num(div.unique_albums);
  const repeatScore = ut > 0 ? Math.round(totalPlays / ut * 10) / 10 : 0;
  document.getElementById("diversity-content").innerHTML=`
    <div style="display:flex;flex-direction:column;gap:.6rem">
      <div style="display:flex;justify-content:space-between"><span style="color:var(--muted);font-size:.82rem">Unique artists</span><span style="font-weight:600">${ua.toLocaleString()}</span></div>
      <div style="display:flex;justify-content:space-between"><span style="color:var(--muted);font-size:.82rem">Unique tracks</span><span style="font-weight:600">${ut.toLocaleString()}</span></div>
      <div style="display:flex;justify-content:space-between"><span style="color:var(--muted);font-size:.82rem">Unique albums</span><span style="font-weight:600">${uab.toLocaleString()}</span></div>
      <div style="display:flex;justify-content:space-between;padding-top:.4rem;border-top:1px solid var(--border)">
        <span style="color:var(--muted);font-size:.82rem">Avg plays per track</span>
        <span style="font-weight:600;color:var(--pl)">${repeatScore}×</span>
      </div>
    </div>`;
}

// ── Skip stats ────────────────────────────────────────────────────────────────
function renderSkip(skip) {
  document.getElementById("skip-content").innerHTML=`
    <div style="margin-bottom:.75rem">
      <div class="stat-val gpi" style="font-size:2rem">${skip.skip_rate == null ? "—" : `${num(skip.skip_rate)}%`}</div>
      <div class="stat-lbl">of plays with known skip status</div>
      <div style="font-size:.75rem;color:var(--muted);margin-top:.4rem;line-height:1.4">Includes shuffle and autoplay tracks Spotify marked as skipped before completion.</div>
    </div>`;
  const skippedItems=(skip.most_skipped_tracks||[]).map(item=>({...item,minutes:item.skips}));
  renderRanked(document.getElementById("skipped-list"), skippedItems,
    item=>`<div class="rank-name">${esc(item.track)}</div><div class="rank-sub">${esc(item.artist)} · ${num(item.skips)} skips</div>`);
  if(!skip.most_skipped_tracks?.length) document.getElementById("skipped-card").style.display="none";
}

// ── Platforms ─────────────────────────────────────────────────────────────────
function renderPlatforms(platforms) {
  const el=document.getElementById("platform-list");
  if(!platforms?.length){ document.getElementById("platform-card").style.display="none"; return; }
  el.innerHTML="";
  platforms.forEach(p=>{
    el.insertAdjacentHTML("beforeend",`<div class="plat-row">
      <span class="plat-name">${esc(p.platform)}</span>
      <div class="plat-bar-track"><div class="plat-bar-fill" style="width:${num(p.pct)}%"></div></div>
      <span class="plat-pct">${num(p.pct)}%</span></div>`);
  });
}

// ── Milestones ────────────────────────────────────────────────────────────────
function renderMilestones(ms, year) {
  const el=document.getElementById("milestone-grid"); el.innerHTML="";
  const add=(label,track,artist,detail)=>{
    if(!track) return;
    el.insertAdjacentHTML("beforeend",`<div class="ms-card">
      <p class="ms-label">${esc(label)}</p>
      <div class="ms-track">${esc(track)}</div>
      <div class="ms-artist">${esc(artist)}</div>
      <div class="ms-date">${esc(detail)}</div></div>`);
  };
  if(ms.first_track) add("First track of "+year, ms.first_track.track, ms.first_track.artist, fmtDate(ms.first_track.ts));
  if(ms.last_track)  add("Last track of "+year,  ms.last_track.track,  ms.last_track.artist,  fmtDate(ms.last_track.ts));
  if(ms.top_daily_repeat) add(
    "Most repeated in a day",
    ms.top_daily_repeat.track,
    ms.top_daily_repeat.artist,
    `${ms.top_daily_repeat.count}× on ${ms.top_daily_repeat.date}`
  );
  if(!el.children.length) el.insertAdjacentHTML("beforeend","<p class=\"list-empty\">No milestones found.</p>");
}

// ── Main render ───────────────────────────────────────────────────────────────
function render(data) {
  // Low-data notice
  const noticeEl=document.getElementById("low-data");
  if(data.total_plays<200){
    document.getElementById("low-data-text").textContent=
      `Only ${data.total_plays.toLocaleString()} plays in ${data.year} — may be a partial or early year.`;
    noticeEl.style.display="flex";
  } else { noticeEl.style.display="none"; }

  // Hero
  document.getElementById("hero-year").textContent=data.year;
  const hrs=Math.round(data.total_minutes/60);
  const allUnknown = data.duration_quality?.unknown_plays > 0 && data.duration_quality.unknown_plays === data.total_plays;
  document.getElementById("hero-tag").textContent=
        (allUnknown ? `${data.total_plays.toLocaleString()} plays · listening time unavailable` :
      `${hrs.toLocaleString()} hours from ${data.total_plays.toLocaleString()} plays`) +
    (data.duration_quality?.estimated_ms ? " · includes estimated listening time" : "");
  const quality = data.duration_quality;
  if (quality && (quality.estimated_ms || quality.unknown_plays)) {
    document.getElementById("s-hours").title =
      `${Math.round(quality.recorded_ms / 60000)} recorded minutes, ${Math.round(quality.estimated_ms / 60000)} estimated minutes` +
      (quality.unknown_plays ? `, ${quality.unknown_plays} plays without duration` : "");
  }

  // Key stats
  document.getElementById("s-hours").textContent=allUnknown ? "—" : hrs.toLocaleString();
  document.getElementById("s-plays").textContent=data.total_plays.toLocaleString();
  document.getElementById("s-month").textContent=fmtMonth(data.peak_month);
  const utcPeak=utcPeakHour(data.hourly_minutes||[]);
  document.getElementById("s-hour").textContent=fmtHour(utcPeak);
  document.getElementById("s-streak").textContent=(data.streaks?.longest||0)+" days";
  document.getElementById("s-active").textContent=(data.streaks?.active_days||0).toLocaleString()+" days";
  document.getElementById("s-skip").textContent=data.skip_stats?.skip_rate == null ? "—" : data.skip_stats.skip_rate+"%";
  document.getElementById("s-uartists").textContent=(data.diversity?.unique_artists||0).toLocaleString();

  // Lists
  renderRanked(document.getElementById("artists-list"), data.top_artists,
    i=>`<div class="rank-name">${esc(i.artist)}</div><div class="rank-sub">${Math.round(num(i.minutes)/60).toLocaleString()} hrs</div>`);
  renderRanked(document.getElementById("tracks-list"), data.top_tracks,
    i=>`<div class="rank-name">${esc(i.track)}</div><div class="rank-sub">${esc(i.artist)}</div>`);
  renderRanked(document.getElementById("albums-list"), data.top_albums,
    i=>`<div class="rank-name">${esc(i.album)}</div><div class="rank-sub">${esc(i.artist)} · ${Math.round(num(i.minutes)/60).toLocaleString()} hrs</div>`);

  renderHeatmap(data.heatmap||[], data.year);
  renderMonthly(data.monthly_trend||[], data.peak_month);
  renderWeekday(data.weekdays||{});
  renderProfile(data);
  renderHourGrid(data.hourly_minutes||new Array(24).fill(0));
  renderDiversity(data.diversity||{}, data.total_plays);
  renderSkip(data.skip_stats||{skip_rate:0,most_skipped_tracks:[]});
  renderPlatforms(data.platforms||[]);
  renderMilestones(data.milestones||{}, data.year);

  document.getElementById("loading-state").style.display="none";
  document.getElementById("content").style.display="block";
}

// ── Load ──────────────────────────────────────────────────────────────────────
async function loadWrapped(year) {
  document.getElementById("loading-state").style.display="block";
  document.getElementById("error-state").style.display="none";
  document.getElementById("content").style.display="none";

  const url=year?`/api/wrapped?year=${year}`:"/api/wrapped";
  let data;
  try {
    const res=await fetch(url,{credentials:"include"});
    if(res.status===401){ window.location.href="/login"; return; }
    if(!res.ok){
      const err=await res.json().catch(()=>({detail:"Unknown error"}));
      throw new Error(err.detail||`HTTP ${res.status}`);
    }
    const json=await res.json();
    data=json.data||json;
    populateDD(data.available_years||[data.year], data.year);
  } catch(e){
    document.getElementById("loading-state").style.display="none";
    document.getElementById("error-state").style.display="block";
    document.getElementById("error-state").textContent=`Could not load data: ${e.message}`;
    return;
  }
  try {
    render(data);
  } catch(e){
    console.error("Wrapped render error:", e);
    document.getElementById("loading-state").style.display="none";
    document.getElementById("error-state").style.display="block";
    document.getElementById("error-state").textContent=`Render error: ${e.message} — try reloading. If this persists, check the browser console.`;
  }
}

const params=new URLSearchParams(location.search);
loadWrapped(params.get("year")?parseInt(params.get("year"),10):null);
