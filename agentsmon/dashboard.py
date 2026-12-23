"""Live status web page — `agentsmon dashboard`.

Pure standard-library HTTP server (no Flask/FastAPI). Serves one self-contained page that polls
``/api/state`` and renders the same layout as a clean status page: a **Persistent agents** table
and one availability card per **service** (status dot, Uptime / Availability-SLA / Latency
metrics, and a day-by-day availability timeline). A background thread probes services on an
interval and appends to the uptime DB, so just leaving the dashboard running builds history.
Binds 127.0.0.1 by default; optional HTTP Basic auth (config.dashboard.auth). UI text is English.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
import os
import shlex
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import bridges, config, db, detect, keepalive, probe, plugins, host_stats


def password_hash(password: str) -> str:
    """Hash a dashboard password for storage (we never keep the plaintext in config)."""
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _action_allowed(headers) -> bool:
    """A state-changing request must carry the ``X-Agentsmon`` header the page sets. A form or a
    plain fetch from another site cannot add a custom header without a CORS preflight (which
    this server never answers), so a page you happen to have open elsewhere cannot stop or
    restart your agents behind your back — even with HTTP auth cached (audit 2026-09-05)."""
    try:
        return (headers.get("X-Agentsmon") or "").strip().lower() == "action"
    except Exception:
        return False


def _auth_ok(header: str | None, user: str, pwhash: str) -> bool:
    if not header or not header.startswith("Basic "):
        return False
    try:
        raw = base64.b64decode(header[6:]).decode("utf-8")
    except Exception:
        return False
    u, _, pw = raw.partition(":")
    return hmac.compare_digest(u, user) and hmac.compare_digest(password_hash(pw), pwhash)


AGENT_TABLE = r"""
  <section class="mb-6" data-svc="KEY" HIDDEN>
    <div class="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 bg-white border-slate-200">
      <span class="svc-dot h-3 w-3 rounded-full bg-slate-300 shrink-0"></span>
      <h2 class="text-base font-semibold">TITLE</h2>
      <span class="agents-count ml-auto text-sm font-medium text-slate-400">loading…</span>
      <span class="svc-chev text-slate-400 text-xs ml-2 select-none" title="collapse / expand">▾</span>
    </div>
    <div class="svc-body">
    <div class="rounded-lg border border-slate-200 bg-white overflow-x-auto">
      <table class="agent-table w-full text-sm" style="table-layout:fixed;min-width:852px"><colgroup><col style="width:170px"><col style="width:150px"><col class="mobile-hide" style="width:230px"><col class="mobile-hide" style="width:97px"><col style="width:140px"><col style="width:65px"></colgroup><thead>
        <tr class="text-[11px] uppercase tracking-wide text-slate-400 border-b border-slate-100">
          <th class="text-left font-medium pl-4 pr-2 py-2">Agent</th>
          <th class="text-left font-medium px-2 py-2">Model</th>
          <th class="mobile-hide text-left font-medium px-2 py-2">Session ID / Port</th>
          <th class="mobile-hide text-left font-medium px-2 py-2">Started</th>
          <th class="text-left font-medium px-2 py-2">Status</th>
          <th class="text-right font-medium px-2 py-2"></th>
        </tr></thead>
        <tbody class="agent-rows"><tr><td colspan="6" class="px-3 py-3 text-slate-400">loading…</td></tr></tbody>
      </table>
    </div>
    <p class="agents-note text-[11px] text-slate-400 mt-2">NOTE</p>
    </div>
  </section>"""


USAGE_SECTION = r"""<div id="usage-sections"></div>"""

USAGE_SVC = r"""
  <section class="mb-6">
    <div class="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 bg-white border-slate-200">
      <span class="svc-dot h-3 w-3 rounded-full bg-slate-300 shrink-0"></span>
      <h2 class="min-w-0 flex items-center gap-2.5 text-base font-semibold"><span class="usage-title whitespace-nowrap"></span><span class="usage-agent truncate text-xs font-normal text-slate-400"></span></h2>
      <span class="svc-state ml-auto whitespace-nowrap text-sm font-medium text-slate-400"></span>
      <span class="svc-chev text-slate-400 text-xs ml-2 select-none" title="collapse / expand">▾</span>
    </div>
    <div class="svc-body"></div>
  </section>"""


PAGE = r"""<!DOCTYPE html><html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Agents Monitoring</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>🤖</text></svg>">
<script src="/static/tailwind.js"></script>
<style>.scheduled-table{table-layout:fixed;min-width:680px}@media(max-width:640px){.agent-table .mobile-hide{display:none}.agent-table{min-width:0!important;width:100%!important}.agent-table col:nth-child(1){width:25%!important}.agent-table col:nth-child(2){width:25%!important}.agent-table col:nth-child(5){width:30%!important}.agent-table col:last-child{width:20%!important}}.bar{transition:opacity .15s ease}.bar:hover{opacity:.65}.usage-day-divider::before{content:"";position:absolute;left:-3px;top:-4px;bottom:-4px;width:1px;border-radius:1px;background:#94a3b8}.copied-flash{color:#059669!important;transition:color .1s}#toast{transition:opacity .2s ease}.agent-rows td{overflow:hidden}.sid{display:block;overflow:hidden;text-overflow:ellipsis}.topic-grid{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(5.5rem,.95fr) repeat(3,minmax(0,1fr)) auto;align-items:center;width:100%;column-gap:.75rem}.topic-cell{min-width:0;overflow-wrap:anywhere}.topic-actions{min-width:0;display:flex;justify-content:flex-end}.topic-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.topic-state{display:inline-flex;align-items:center;gap:.375rem;white-space:nowrap}@media(max-width:640px){.topic-grid{width:100%;grid-template-columns:repeat(2,minmax(0,1fr));gap:.25rem .75rem}.topic-actions{grid-column:1/-1}}</style>
</head><body class="bg-slate-50 text-slate-800 antialiased">
<dialog id="model-default-dialog" aria-labelledby="default-title" class="rounded-lg border border-slate-200 p-5 shadow-xl text-slate-800">
  <form method="dialog" class="text-sm">
    <h2 id="default-title" class="font-semibold"></h2>
    <p id="default-current" class="my-2"></p>
    <p class="mb-3 text-slate-500">Only new topics will use this setting.</p>
    <label class="block mb-3">Model <select id="default-model" class="block w-full border rounded p-1"></select></label>
    <label class="block mb-3">Reasoning effort <select id="default-effort" class="block w-full border rounded p-1"></select></label>
    <p role="alert" id="default-error" class="mb-2 text-red-700"></p>
    <div class="flex gap-2 justify-end">
      <button value="cancel" class="border rounded px-3 py-1">Cancel</button>
      <button type="button" id="default-save" class="bg-sky-700 text-white rounded px-3 py-1 disabled:opacity-50">Save default</button>
    </div>
  </form>
</dialog>
<div id="toast" class="fixed left-1/2 bottom-5 -translate-x-1/2 bg-slate-800 text-white text-sm px-2 py-1.5 rounded-md shadow-lg opacity-0 pointer-events-none" style="z-index:50">&nbsp;</div>
<div id="app" class="mx-auto px-5 py-6" style="max-width:1100px">
  <section id="host-stats" class="mb-6" hidden>
    <h2 class="text-base font-semibold mb-3">Host</h2>
    <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3" id="host-tiles"></div>
  </section>
AGENT_TABLES
  <div id="services"></div>
  <section id="scheduled-jobs" class="mb-6" hidden>
    <h2 class="text-base font-semibold mb-3">Scheduled jobs</h2>
    <div id="scheduled-job-errors" class="mb-3"></div>
    <div class="rounded-lg border border-slate-200 bg-white overflow-x-auto">
      <table class="w-full text-sm scheduled-table"><thead>
        <tr class="text-[11px] uppercase tracking-wide text-slate-400 border-b border-slate-100">
          <th class="text-left font-medium px-3 py-2">Job</th><th class="text-left font-medium px-2 py-2">Source</th>
          <th class="text-left font-medium px-2 py-2">Schedule</th><th class="text-left font-medium px-2 py-2">Last run</th>
          <th class="text-left font-medium px-2 py-2">State</th>
        </tr></thead><tbody id="scheduled-job-rows"></tbody></table>
    </div>
  </section>
  <p class="text-center text-[11px] text-slate-300" id="footer">auto-refresh</p>
</div>

<template id="usage-tpl">USAGE_SVC</template>
<template id="svc-tpl">
  <section class="mb-6">
    <div class="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 bg-white border-slate-200">
      <span class="svc-dot h-3 w-3 rounded-full bg-slate-300 shrink-0"></span>
      <h2 class="svc-name text-base font-semibold"></h2>
      <span class="svc-state ml-auto text-sm font-medium text-slate-400">loading…</span>
      <span class="svc-chev text-slate-400 text-xs ml-2 select-none" title="collapse / expand">▾</span>
    </div>
    <div class="svc-body">
    <div class="grid grid-cols-3 gap-3 mb-3">
      <div class="rounded-lg border border-slate-200 bg-white p-3">
        <p class="text-[11px] uppercase tracking-wide text-slate-400">Uptime</p>
        <p class="m-uptime text-lg font-semibold mt-0.5">–</p>
        <p class="text-[11px] text-slate-400">since first check or last outage</p>
      </div>
      <div class="rounded-lg border border-slate-200 bg-white p-3">
        <p class="text-[11px] uppercase tracking-wide text-slate-400">Availability</p>
        <p class="m-sla text-lg font-semibold mt-0.5">–</p>
        <p class="m-sla-sub text-[11px] text-slate-400">SLA</p>
      </div>
      <div class="rounded-lg border border-slate-200 bg-white p-3">
        <p class="m-x-label text-[11px] uppercase tracking-wide text-slate-400">Latency</p>
        <p class="m-x text-lg font-semibold mt-0.5">–</p>
        <p class="m-x-sub text-[11px] text-slate-400">health check</p>
      </div>
    </div>
    <div class="svc-rows-wrap rounded-lg border border-slate-200 bg-white overflow-x-auto mb-3" hidden>
      <table class="w-full text-sm" style="table-layout:fixed;min-width:680px"><colgroup><col style="width:24%"><col style="width:30%"><col style="width:12%"><col style="width:12%"><col style="width:22%"></colgroup><thead>
        <tr class="text-[11px] uppercase tracking-wide text-slate-400 border-b border-slate-200">
          <th class="text-left font-medium px-2 py-2">Check</th>
          <th class="rows-value-label text-left font-medium px-2 py-2">Address</th>
          <th class="text-left font-medium px-2 py-2">Latency</th>
          <th class="text-left font-medium px-2 py-2">Uptime</th>
          <th class="text-left font-medium px-2 py-2">Status</th>
        </tr></thead>
        <tbody class="svc-rows"></tbody>
      </table>
    </div>
    <div class="rounded-lg border border-slate-200 bg-white p-4">
      <div class="flex items-center justify-between mb-2">
        <h3 class="text-xs font-semibold text-slate-500">Availability History</h3>
        <span class="svc-tl-window text-[11px] text-slate-400"></span>
      </div>
      <div class="svc-timeline flex items-end gap-[2px] h-8"></div>
      <div class="flex items-center justify-between mt-2 text-[11px] text-slate-400">
        <span class="svc-tl-start"></span>
        <div class="flex items-center gap-3">
          <span class="flex items-center gap-1"><span class="h-2 w-2 rounded-sm bg-emerald-500"></span>Operational</span>
          <span class="flex items-center gap-1"><span class="h-2 w-2 rounded-sm bg-rose-500"></span>Outage</span>
          <span class="flex items-center gap-1"><span class="h-2 w-2 rounded-sm bg-slate-200"></span>No data</span>
        </div>
        <span>now</span>
      </div>
    </div>
    </div>
  </section>
</template>

<script>
const STATE = {
  operational: ["bg-emerald-500", "Operational", "text-emerald-600", "bg-emerald-50 border-emerald-200"],
  outage:      ["bg-rose-500", "Outage", "text-rose-600", "bg-rose-50 border-rose-200"],
  nodata:      ["bg-slate-300", "No data / not running", "text-slate-400", "bg-white border-slate-200"],
};
const VENDOR = { "anthropic":"bg-orange-100 text-orange-700", "openai":"bg-emerald-100 text-emerald-700",
  "google":"bg-violet-100 text-violet-700", "gold":"bg-amber-100 text-amber-700",
  "red":"bg-rose-100 text-rose-700", "other":"bg-slate-100 text-slate-600" };
// Optional background highlight behind the agent NAME (like the model tags), text stays normal.
const NAME_BG = { "red":"bg-rose-100", "gold":"bg-amber-100", "green":"bg-emerald-100", "blue":"bg-sky-100" };
function fmtDuration(s){if(s==null)return "–";const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);
  return d?`${d}d ${h}h`:h?`${h}h ${m}m`:`${m}m`;}
function fmtTime(u){return u?new Date(u*1000).toLocaleString():"";}
function fmtPct(n){return n==null?"–":(Number.isInteger(n)?n.toFixed(0):n.toFixed(1)).replace(/\.0$/,"")+"%";}
function fmtReset(ts, now){
  if(!ts)return "reset unknown";
  const sec=Math.max(0, Math.floor(ts-now));
  const rel=fmtDuration(sec);
  const d=new Date(ts*1000), pad=n=>String(n).padStart(2,"0");
  return `resets in ${rel} · ${d.toLocaleDateString("en-GB",{weekday:"short"})} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function fmtLat(ms){return ms==null?"–":(ms<1?"<1 ms":ms+" ms");}
function hostGauge(value,scale=100,warn=70,critical=90){
  if(value==null)return '<span class="text-2xl font-semibold text-slate-400">–</span>';
  const pct=Math.max(0,Math.min(100,value/scale*100)), color=pct>=critical?'#f43f5e':pct>=warn?'#f59e0b':'#10b981';
  const dash=126*(1-pct/100);
  return `<svg viewBox="0 0 100 58" class="w-28 h-16" aria-hidden="true"><path d="M10 50 A40 40 0 0 1 90 50" fill="none" stroke="#e2e8f0" stroke-width="9" stroke-linecap="round"/><path d="M10 50 A40 40 0 0 1 90 50" fill="none" stroke="${color}" stroke-width="9" stroke-linecap="round" stroke-dasharray="126" stroke-dashoffset="${dash}"/><text x="50" y="47" text-anchor="middle" font-size="16" font-weight="600" fill="#1e293b">${Math.round(value/scale*100)}%</text></svg>`;
}
function hostTile(title,gauge,caption){return `<div class="rounded-lg border border-slate-200 bg-white p-3 min-w-0"><p class="text-[11px] uppercase tracking-wide text-slate-400">${title}</p><div class="h-[4.5rem] flex items-center justify-center">${gauge}</div><p class="text-[11px] text-slate-500 text-center break-words">${caption}</p></div>`;}
function hostBytes(n){if(n==null)return "–";return n>=1024*1024?`${(n/1024/1024).toFixed(1)} MB/s`:`${(n/1024).toFixed(0)} KB/s`;}
function hostGB(n){return n==null?"–":`${(n/1024/1024/1024).toFixed(1)} GB`;}
function renderHost(h){
  const section=document.getElementById("host-stats"); section.hidden=!h; if(!h)return;
  const s=h.settings||{network_max_mbps:1000,warn_percent:70,critical_percent:90}, warn=s.warn_percent, critical=s.critical_percent;
  const c=h.cpu,m=h.memory,n=h.network,d=h.disk;
  const load=c&&c.load?c.load.map(x=>Number(x).toFixed(1)).join("/"):"–";
  const mem=m?`${hostGB(m.used)} / ${hostGB(m.total)} · wired ${hostGB(m.wired)} · compressed ${hostGB(m.compressed)} · swap ${hostGB(m.swap_used)} · free ${m.pressure_free_percent==null?"–":m.pressure_free_percent+"%"}`:"–";
  const net=n&&n.rx_bps!=null&&n.tx_bps!=null?Math.max(n.rx_bps,n.tx_bps):null;
  const netCaption=n?`↓ ${hostBytes(n.rx_bps)} · ↑ ${hostBytes(n.tx_bps)}`:"–";
  const disk=d?`${hostGB(d.used)} / ${hostGB(d.total)} · ${hostGB(d.free)} free`:"–";
  const uptime=h.uptime==null?"–":`${Math.floor(h.uptime/86400)} d ${Math.floor(h.uptime%86400/3600)} h ${Math.floor(h.uptime%3600/60)} min`;
  document.getElementById("host-tiles").innerHTML=[hostTile("CPU",hostGauge(c&&c.percent,100,warn,critical),`load ${load} · ${c&&c.cores!=null?c.cores:"–"} cores`),hostTile("Memory",hostGauge(m&&m.percent,100,warn,critical),mem),hostTile("Network",hostGauge(net,s.network_max_mbps*1e6/8,warn,critical),netCaption),hostTile("Disk",hostGauge(d&&d.percent,100,warn,critical),disk),hostTile("Uptime",`<span class="text-lg font-semibold text-slate-700">${uptime}</span>`,"since boot")].join("");
}
function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
const q=(r,s)=>r.querySelector(s);

// One bar = one day; narrow cards show only the most recent days that fit (>= ~4px per bar incl. gap).
function timelineDays(w){return w>=360||w<=0?90:w>=180?45:30;}
function renderTimeline(root, buckets, windowDays){
  const tl=q(root,".svc-timeline"); tl.innerHTML=""; const GREEN=98;
  tl._tl={root,buckets,windowDays};
  const n=timelineDays(tl.clientWidth), shown=buckets.length>n?buckets.slice(-n):buckets;
  tl.dataset.days=n;
  shown.forEach(b=>{
    const el=document.createElement("div"); let cls,status;
    if(b.uptime_pct==null){cls="bg-slate-200";status="no data";}
    else if(b.uptime_pct>=GREEN){cls="bg-emerald-500";status=`${b.uptime_pct}% uptime`;}
    else{cls="bg-rose-500";status=`outage (${b.uptime_pct}% uptime)`;}
    el.className="bar flex-1 rounded-sm h-full "+cls;
    el.title=`${new Date(b.start*1000).toLocaleDateString()} · ${status}`;
    tl.appendChild(el);
  });
  q(root,".svc-tl-window").textContent="last "+(buckets.length>n?n:windowDays)+" days";
  if(shown.length) q(root,".svc-tl-start").textContent=new Date(shown[0].start*1000).toLocaleDateString();
  watchBars(); if(usageRO) usageRO.observe(tl);
}
function renderService(root, s){
  const st=STATE[s.state]||STATE.nodata;
  q(root,".svc-head").className="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 cursor-pointer "+st[3];
  q(root,".svc-dot").className="svc-dot h-3 w-3 rounded-full shrink-0 "+st[0];
  const se=q(root,".svc-state"); se.textContent=st[1]; se.className="svc-state ml-auto text-sm font-medium "+st[2];
  q(root,".m-uptime").textContent=fmtDuration(s.uptime_seconds);
  q(root,".m-sla").textContent=s.sla!=null?s.sla.toFixed(2)+" %":"–";
  q(root,".m-sla-sub").textContent="over "+s.sla_window_days+" days ("+(s.sla_samples||0)+" samples)";
  if(s.metric==="agents"){
    q(root,".m-x-label").textContent="Agents";
    q(root,".m-x").textContent=(s.metric_value!=null?s.metric_value:"–")+(s.metric_value!=null?" running":"");
    q(root,".m-x-sub").textContent="live in tmux";
  }else if(s.metric==="system_latency"){
    q(root,".m-x-label").textContent="Avg latency";
    q(root,".m-x").textContent=fmtLat(s.system_latency_ms);
    q(root,".m-x-sub").textContent=(s.system_latency_n||0)+" source"+(s.system_latency_n===1?"":"s");
  }else if(s.metric==="avg_latency"){
    q(root,".m-x-label").textContent="Avg latency";
    q(root,".m-x").textContent=fmtLat(s.avg_latency_ms);
    q(root,".m-x-sub").textContent="over "+s.sla_window_days+" days";
  }else{
    q(root,".m-x-label").textContent="Latency";
    q(root,".m-x").textContent=fmtLat(s.latency_ms);
    q(root,".m-x-sub").textContent=s.metric_sub||"health check";
  }
  renderTimeline(root, s.timeline, s.timeline_days);
  renderRows(root, s.rows||[], s.row_details===true);
}
// Module rows (one website / tunnel / db per line) — same shape as the agent tables.
function renderRows(root, rows, details=false){
  const wrap=q(root,".svc-rows-wrap"); if(!wrap) return;
  wrap.hidden=!rows.length; if(!rows.length) return;
  q(root,".rows-value-label").textContent=details?"Detail":"Address";
  const tb=q(root,".svc-rows");
  tb.innerHTML=rows.map(r=>{
    const st=STATE[r.state]||STATE.nodata;
    const addr=r.url?r.url.replace(/^https?:\/\//,"").replace(/\/$/,""):"";
    const sla=r.sla!=null?` · ${r.sla.toFixed(2)} % / ${r.sla_samples||0} samples`:"";
    return `<tr class="border-b border-slate-100 last:border-0">`+
      `<td class="px-2 py-1.5 font-medium text-slate-700 whitespace-nowrap">${esc(r.name)}</td>`+
      `<td class="px-2 py-1.5"><span class="text-xs text-slate-500 ${details?'break-words':'font-mono whitespace-nowrap'}">${esc(details?(r.detail||''):addr)}</span></td>`+
      `<td class="px-2 py-1.5 text-slate-600 text-xs whitespace-nowrap">${fmtLat(r.latency_ms)}</td>`+
      `<td class="px-2 py-1.5 text-slate-600 text-xs whitespace-nowrap" title="time since the last real outage${esc(sla)}">${fmtDuration(r.uptime_seconds)}</td>`+
      `<td class="px-2 py-1.5" title="${esc(r.detail||"")}${r.last_ts?" · "+esc(fmtTime(r.last_ts)):""}"><span class="inline-flex items-center gap-1.5 whitespace-nowrap text-xs font-medium ${st[2]}"><span class="h-2 w-2 rounded-full ${st[0]} shrink-0"></span>${st[1]}</span></td>`+
    `</tr>`;}).join("");
}
function renderCell(cell){
  if(!cell) return "–";
  const tones={ok:"text-emerald-600",warning:"text-amber-600",error:"text-rose-600",muted:"text-slate-400"};
  const bars=(cell.bars||[]).map(b=>`<div title="${esc(b.title)}" class="mb-1"><span>${esc(b.label)} ${b.percent}%</span><div class="h-1 bg-slate-100 rounded"><div class="h-1 rounded ${b.percent>=90?'bg-rose-500':b.percent>=70?'bg-amber-500':'bg-emerald-500'}" style="width:${b.percent}%"></div></div></div>`).join("");
  return `<span title="${esc(cell.title)}" class="${tones[cell.tone]||''}">${esc(cell.text)}</span>`+bars;
}
// "Usage" section (usage_plugin.view = "section"): the same plugin cells as the column, as large per-account blocks.
function usageLimit(b){
  const m=b.window_minutes;
  return {label:m?(m<=1440?"Session":m>=10080?"Weekly":b.label):b.label, used_percent:b.percent, remaining_percent:100-b.percent,
          window_minutes:m, resets_at:b.reset};
}
function renderUsageBars(root, limits){
  const box=root.querySelector(".usage-bars");
  if(!box) return;
  box.innerHTML="";
  (limits||[]).forEach(limit=>{
    const row=document.createElement("div");
    row.className="sm:grid sm:grid-cols-[1fr_210px] sm:gap-5 items-start";
    row.innerHTML=`<div><div class="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500">${esc(limit.label)}</div><div class="grid gap-[2px] usage-bar-cells"></div><div class="relative mt-1 h-3 usage-time-track"></div></div>`+
      `<div class="mt-1 sm:mt-0 sm:text-right"><p class="text-lg font-semibold leading-tight text-slate-800">${fmtPct(limit.used_percent)} <span class="text-sm font-normal text-slate-500">used · ${fmtPct(limit.remaining_percent)} left</span></p><p class="text-[11px] text-slate-400 mt-0.5">${esc(fmtReset(limit.resets_at, Date.now()/1000))}</p></div>`;
    box.appendChild(row);
    const cells=row.querySelector(".usage-bar-cells");
    const pct=limit.used_percent||0;
    const windowSec=(limit.window_minutes||0)*60;
    const resetAt=limit.resets_at||0;
    let timePct=null;
    if(windowSec>0 && resetAt>0){
      const now=Date.now()/1000;
      const startAt=resetAt-windowSec;
      timePct=Math.max(0, Math.min(100, ((now-startAt)/windowSec)*100));
    }
    const isWeekly=(limit.label||"").toLowerCase()==="weekly";
    const N=usageBlockCount(cells.clientWidth-(isWeekly?30:0));
    cells.dataset.blocks=N;
    const makeCell=(i)=>{
      const el=document.createElement("div");
      const used=i<=Math.ceil(pct*N/100-1e-9);
      const overused=used && timePct!=null && i>Math.floor(timePct*N/100);   // block reaches past the pace marker
      el.className="bar h-5 rounded-[2px] "+(used?(overused?"bg-rose-500":"bg-emerald-500"):"bg-slate-200");
      el.title=`${limit.label} · ${fmtPct(pct)} used${timePct==null?"":` · ${fmtPct(timePct)} time elapsed`} · block ${i}/${N}`;
      return el;
    };
    if(isWeekly){
      cells.classList.add("usage-bar-weekly");
      cells.style.gridTemplateColumns="repeat(7,minmax(0,1fr))";
      cells.style.gap="5px";
      for(let day=0;day<7;day++){
        const start=Math.floor((day*N)/7)+1;
        const end=Math.floor(((day+1)*N)/7);
        const segment=document.createElement("div");
        segment.className="relative grid gap-[2px]";
        if(day>0) segment.classList.add("usage-day-divider");
        segment.style.gridTemplateColumns=`repeat(${end-start+1},minmax(0,1fr))`;
        for(let i=start;i<=end;i++) segment.appendChild(makeCell(i));
        cells.appendChild(segment);
      }
    }else{
      cells.style.gridTemplateColumns=`repeat(${N},minmax(0,1fr))`;
      for(let i=1;i<=N;i++) cells.appendChild(makeCell(i));
    }
    const track=row.querySelector(".usage-time-track");
    if(timePct!=null){
      const marker=document.createElement("div");
      marker.className="absolute top-0 h-[6.4px] w-2.5 -translate-x-1/2 rounded-[1px] bg-emerald-800";
      // Place the marker on the block where the elapsed time falls (the weekly bar has day gaps).
      const blocks=cells.querySelectorAll(".bar"), x=timePct*N/100, b=blocks[Math.min(N-1,Math.floor(x))];
      if(b){const r=b.getBoundingClientRect(), t=track.getBoundingClientRect();
        marker.style.left=`${r.left-t.left+(Math.min(x,N)-Math.min(N-1,Math.floor(x)))*r.width}px`;}
      else marker.style.left=`${timePct}%`;
      marker.style.clipPath="polygon(50% 0, 100% 100%, 0 100%)";
      marker.title=`${limit.label} time pace · ${fmtPct(timePct)} elapsed`;
      track.appendChild(marker);
    }
  });
  watchUsageBars(root);
}
// Block count follows the measured bar width (>= ~4px per block incl. gap), like Fredy MC's usage meter.
function usageBlockCount(w){return w>=400||w<=0?100:w>=200?50:25;}
let usageCache=null, usageRO=null, usageTimer=null;
function watchBars(){ // one shared debounced observer for usage bars and availability timelines
  if(!window.ResizeObserver || usageRO) return;
  usageRO=new ResizeObserver(()=>{
    clearTimeout(usageTimer);
    usageTimer=setTimeout(()=>{
      const stale=[...document.querySelectorAll(".usage-bar-cells")].some(c=>{
        const w=c.clientWidth-(c.classList.contains("usage-bar-weekly")?30:0);
        return w>0 && usageBlockCount(w)!=+c.dataset.blocks;});
      if(stale && usageCache) renderUsage(usageCache.root, usageCache.rows);
      document.querySelectorAll(".svc-timeline").forEach(t=>{
        const w=t.clientWidth;
        if(w>0 && t._tl && timelineDays(w)!=+t.dataset.days) renderTimeline(t._tl.root,t._tl.buckets,t._tl.windowDays);});
    },150);
  });
}
function watchUsageBars(root){
  watchBars(); if(!usageRO) return;
  root.querySelectorAll(".usage-bar-cells").forEach(c=>usageRO.observe(c));
}
function currentUsageLegend(){
  return `<div class="flex items-center gap-3">`+
    `<span class="flex items-center gap-1"><span class="h-2 w-2 rounded-sm bg-emerald-500"></span>Used</span>`+
    `<span class="flex items-center gap-1"><span class="h-2 w-2 rounded-sm bg-rose-500"></span>Overused</span>`+
    `<span class="flex items-center gap-1"><span class="h-2 w-2 rounded-sm bg-slate-200"></span>Unused</span>`+
  `</div>`;
}
function usageState(cell,limits,now){
  if(!limits.length) return ["bg-slate-300","Unused","text-slate-400","bg-white border-slate-200"];
  if(limits.some(l=>(l.used_percent||0)>=100)) return ["bg-rose-500","Depleted","text-rose-600","bg-rose-50 border-rose-200"];
  if(cell.tone==="muted"){
    return ["bg-amber-500","Stale","text-amber-600","bg-amber-50 border-amber-200"];
  }
  const over=limits.some(l=>{ // same rule as the "Overused" cells: used% ahead of elapsed-time%
    if(!(l.window_minutes>0 && l.resets_at>0)) return false;
    const t=Math.max(0,Math.min(100,(now-(l.resets_at-l.window_minutes*60))/(l.window_minutes*60)*100));
    return (l.used_percent||0)>t;
  });
  if(over) return ["bg-rose-500","Overused","text-rose-600","bg-rose-50 border-rose-200"];
  return ["bg-emerald-500","Operational","text-emerald-600","bg-emerald-50 border-emerald-200"];
}
function renderUsage(root, rows){
  usageCache={root,rows};
  const keys=rows.map(r=>r.cell.account||(r.cell.title||"").split(" · ")[0]||r.name);
  const wanted=keys.join("|");
  if(root.dataset.keys!==wanted){
    root.innerHTML=""; root.dataset.keys=wanted;
    rows.forEach(()=>root.insertAdjacentHTML("beforeend",document.getElementById("usage-tpl").innerHTML));
  }
  const now=Date.now()/1000;
  rows.forEach(({name,cell},i)=>{
    const sec=root.children[i], limits=(cell.bars||[]).map(usageLimit), st=usageState(cell,limits,now);
    const ageSec=cell.as_of?Math.max(0,now-cell.as_of):null;
    const captured=ageSec===null?"":ageSec<120?"just now":fmtDuration(ageSec)+" ago";
    q(sec,".svc-head").className="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 cursor-pointer "+st[3];
    q(sec,".svc-dot").className="svc-dot h-3 w-3 rounded-full shrink-0 "+st[0];
    q(sec,".usage-title").textContent=keys[i]+" usage"; q(sec,".usage-agent").textContent=name;
    const se=q(sec,".svc-state"); se.className="svc-state ml-auto whitespace-nowrap text-sm font-medium text-right "+st[2];
    se.textContent=st[1];
    const body=q(sec,".svc-body");
    body.innerHTML=limits.length?
      `<div class="rounded-lg border border-slate-200 bg-white p-4">`+
        `<div class="space-y-4 usage-bars"></div>`+
        `<div class="flex items-center justify-between text-[11px] text-slate-400 mt-3"><span>${captured}</span>${currentUsageLegend()}</div>`+
      `</div>`:"";
    if(limits.length) renderUsageBars(body, limits);
    initCollapse(sec,"usage:"+keys[i]+(keys.indexOf(keys[i])<i?":"+i:""),1);
  });
}
function renderColumns(root,columns){
  const table=q(root,"table"), head=q(root,"thead tr");
  head.querySelectorAll(".plugin-column").forEach(n=>n.remove());
  columns.forEach(c=>{const th=document.createElement("th");th.className="plugin-column text-left font-medium px-2 py-2";th.textContent=c.title;head.insertBefore(th,head.lastElementChild);});
  const widths=[[170,""],[150,""],[230,"mobile-hide"],[97,"mobile-hide"],[140,""],...columns.map(()=>[100,""]),[88,""]];
  q(root,"colgroup").innerHTML=widths.map(([w,c])=>`<col class="${c}" style="width:${w}px">`).join('');
  table.style.minWidth=widths.reduce((a,[w])=>a+w,0)+"px";
}
function renderActions(a,table,slot=null){
  const stopped=a.status==="Stopped (manual)";
  const defs=a.plugin?(a.row_actions||[]):(a.actions===false?[]:[{id:"restart",label:"Restart "+a.name,icon:"restart"},
    stopped?{id:"stop",label:"Remove "+a.name,icon:"stop",confirm:`Remove agent "${a.name}" from Agents Monitoring? Its conversation files stay on disk.`}
           :{id:"stop",label:"Stop "+a.name,icon:"stop"}]);
  const paths={restart:'M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6',stop:'M18 6 6 18M6 6l12 12',run:'M8 5l11 7-11 7z'};
  const button=x=>`<button class="agent-act inline-flex align-middle p-1 rounded text-slate-400 ${x.icon==='stop'?'hover:text-rose-600 hover:bg-rose-50':'hover:text-sky-600 hover:bg-slate-100'}" data-act="${esc(x.id)}" data-name="${esc(a.name)}" ${a.plugin?`data-table="${esc(table)}" data-row="${esc(a.id)}"`:''} data-confirm="${esc(x.confirm||'')}" title="${esc(x.label)}"><svg viewBox="0 0 24 24" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[x.icon]||paths.run}"/></svg></button>`;
  if(a.plugin){
    const buttons=defs.map(button).join("");
    return buttons+((a.actions===false||a.actions_locked)?'<span class="text-xs text-slate-300 ml-0.5 align-middle" title="Actions controlled by the provider">🔒</span>':'');
  }
  const x=defs.find(d=>d.id===slot);
  const icon=x?button(x):'<span class="inline-block h-6 w-6 align-middle"></span>';
  const lock=slot==="stop"&&(a.actions===false||a.actions_locked)?'<span class="text-xs text-slate-300 ml-0.5 align-middle" title="Actions controlled by the provider">🔒</span>':'';
  return icon+lock;
}
function renderAgents(root, agents, summary=null, columns=[]){
  renderColumns(root, columns);
  const tb=q(root,".agent-rows");
  const on=agents.some(a=>a.alive&&!a.needs_login); const running=agents.filter(a=>a.alive&&!a.needs_login).length;
  q(root,".svc-head").className="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 cursor-pointer "+(on?"bg-emerald-50 border-emerald-200":"bg-white border-slate-200");
  q(root,".svc-dot").className="svc-dot h-3 w-3 rounded-full shrink-0 "+(on?"bg-emerald-500":"bg-slate-300");
  const cnt=q(root,".agents-count");
  // Use the same health summary for every provider's table.
  cnt.textContent=`${running}/${agents.length} healthy`;
  cnt.className="agents-count ml-auto text-sm font-medium "+(agents.length&&running===agents.length?"text-emerald-600":running?"text-amber-600":"text-slate-400");
  if(summary){
    const state=summary.up?STATE.operational:(summary.rows.length||summary.error?STATE.outage:STATE.nodata);
    q(root,".svc-head").className="svc-head flex items-center gap-2.5 mb-3 rounded-lg border px-3 py-2 cursor-pointer "+state[3];
    q(root,".svc-dot").className="svc-dot h-3 w-3 rounded-full shrink-0 "+state[0];
    cnt.textContent=`${running}/${agents.length} healthy`;
    cnt.className="agents-count ml-auto text-sm font-medium "+state[2];
    q(root,".agents-note").textContent=summary.error||summary.note||"";
  }
  if(!agents.length){tb.innerHTML=`<tr><td colspan="${6+columns.length}" class="px-3 py-3 text-slate-400">${esc(summary?(summary.error||"No agents found."):"No tmux sessions found.")}</td></tr>`;return;}
  tb.innerHTML="";
  agents.forEach(a=>{
    const tcls=VENDOR[a.vendor]||"bg-slate-100 text-slate-600";
    const copy=a.resume_cmd||a.session_id||"";
    const tip=copy?`${copy} (click to copy)`:"no resume";
    let sid;
    if(a.session_id){
      sid=`<span class="sid font-mono text-xs text-slate-600 whitespace-nowrap cursor-pointer hover:text-sky-600" title="${esc(tip)}" data-copy="${esc(copy)}">${esc(a.session_id)}</span>`;
    }else if(a.kind==="daemon" && a.port){
      // Daemons (gateways) have no session id — show the port they actually listen on instead.
      sid=`<span class="font-mono text-xs text-slate-500 whitespace-nowrap" title="gateway port">:${a.port}</span>`;
    }else if(a.bridge_row){
      sid=`<span class="text-xs text-slate-300">—</span>`;
    }else{
      sid=`<span class="text-xs text-slate-300 cursor-help" title="${esc(tip)}">— none</span>`;
    }
    const ok=a.alive&&!a.needs_login; const dot=a.bridge_row?(a.status==="Running"?"bg-emerald-500":a.status==="Stale"?"bg-amber-500":"bg-rose-500"):(a.needs_login?"bg-amber-500":(ok?"bg-emerald-500":(a.plugin?"bg-rose-500":"bg-slate-300")));
    // Health is the visible status for every agent; latency is supplementary detail.
    const statusTxt=a.status||(ok?"Running":"Idle");
    const statusTip=[a.status_detail||a.status,
      ok&&a.latency_ms!=null?`latency ${fmtLat(a.latency_ms)}`:""].filter(Boolean).join(" · ");
    const stCls=a.bridge_row?(a.status==="Running"?"text-slate-600":a.status==="Stale"?"text-amber-600":"text-rose-600"):(a.needs_login?"text-amber-600":(ok?"text-slate-600":"text-slate-400"));
    const tr=document.createElement("tr"); tr.className="border-b border-slate-100 last:border-0";
    const nameBg=NAME_BG[a.name_color];
    const nameInner=nameBg?`<span class="inline-block rounded px-1.5 py-0.5 ${nameBg}">${esc(a.name)}</span>`:esc(a.name);
    // Only tmux agents can be attached to; daemons (kind "daemon", e.g. OpenClaw/Hermes) aren't in
    // tmux. For a tmux agent, clicking its name copies the attach command (toast feedback so the
    // column width never jumps).
    const attachCmd=a.attach_command||"";
    const nameCell=(a.kind!=="daemon"&&!a.bridge_row)
      ? `<span class="agent-name cursor-pointer hover:text-sky-600" data-copy="${esc(attachCmd)}" title="${esc(attachCmd)} (click to copy)">${nameInner}</span>`
      : nameInner;
    const copyIcon=a.attach_command?`<button class="inline-flex align-middle p-1 rounded text-slate-400 hover:text-sky-600 hover:bg-slate-100" data-copy="${esc(a.attach_command)}" title="Copy attach command" aria-label="Copy attach command"><svg viewBox="0 0 24 24" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg></button>`:(a.plugin?"":`<span class="inline-block h-6 w-6 align-middle"></span>`);
    // Telegram deep-link icon for agents bridged to a bot (opens t.me/<bot> in a new tab).
    const tg=a.telegram_url?` <a href="${esc(a.telegram_url)}" target="_blank" rel="noopener" title="Open @${esc(a.telegram_bot)} in Telegram" class="inline-flex align-middle ml-1 hover:opacity-70"><svg viewBox="0 0 24 24" class="h-4 w-4" fill="#229ED9"><path d="M9.78 18.65l.28-4.23 7.68-6.92c.34-.31-.07-.46-.52-.19L7.74 13.3 3.64 12c-.88-.25-.89-.86.2-1.3l15.97-6.16c.73-.27 1.43.18 1.15 1.3l-2.72 12.81c-.19.91-.74 1.13-1.5.71L12.6 16.3l-1.99 1.93c-.23.23-.42.42-.83.42z"/></svg></a>`:"";
    const recovery=a.restart_warning?`<br><span class="text-[11px] text-amber-600" title="${esc(a.restart_warning)}">⚠ Fresh conversation</span>`:"";
    const badgeStyle = "max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap";
    const badgeClass = "inline-block rounded px-1.5 py-0.5 text-[11px] font-medium align-middle "+tcls;
    const labelTip = a.account ? a.label+" · Account: "+a.account : a.label;
    let badge = `<span title="${esc(labelTip)}" class="${badgeClass}" style="${badgeStyle}">${esc(a.label)}</span>`;
    if(a.model_default_ref){
      const waiting = pendingDefault(a);
      const label = a.bridge_row ? a.label : "New topics · "+(a.default_model || "Agent default");
      const button = `<button type="button" class="default-picker ${badgeClass} underline decoration-dotted"
        style="${badgeStyle}" title="${esc(labelTip)} · Change the default for new topics"
        aria-label="Change default for new topics on ${esc(a.name)} · ${esc(label)}" ${waiting?"disabled":""}>${waiting?"Updating…":esc(label)}</button>`;
      badge = a.bridge_row ? button : badge+"<br>"+button;
    }
    tr.innerHTML=
      `<td class="pl-4 pr-2 py-1.5 font-medium text-slate-700 whitespace-nowrap" style="text-overflow:ellipsis" title="${esc(a.name)}">${nameCell}${tg}${recovery}</td>`+
      `<td class="px-2 py-1.5 whitespace-nowrap">${badge}${a.metadata_error?'<br><span class="text-[11px] text-amber-600">Incomplete data</span>':""}</td>`+
      `<td class="mobile-hide px-2 py-1.5">${sid}</td>`+
      `<td class="mobile-hide px-2 py-1.5 text-slate-500 text-xs whitespace-nowrap" title="${esc(a.status_detail||'')}">${a.age!=null?"ago "+fmtDuration(a.age):"–"}</td>`+
      `<td class="px-2 py-1.5" title="${esc(statusTip)}"><span class="inline-flex items-center gap-1.5 whitespace-nowrap ${stCls}"><span class="h-2 w-2 rounded-full ${dot} shrink-0"></span><span class="flex flex-col">${esc(statusTxt)}</span></span></td>`+
      columns.map(c=>`<td class="px-2 py-1.5 text-xs">${renderCell((a.cells||{})[c.id])}</td>`).join("")+
      `<td class="px-2 py-1.5 text-right whitespace-nowrap">${a.plugin?renderActions(a,root.dataset.svc)+copyIcon:a.bridge_row?'<span class="inline-block h-6 w-6 align-middle"></span>'+renderActions(a,root.dataset.svc,"restart")+'<span class="inline-block h-6 w-6 align-middle"></span>':copyIcon+renderActions(a,root.dataset.svc,"restart")+renderActions(a,root.dataset.svc,"stop")}</td>`;
    if(a.model_default_ref) tr.querySelector(".default-picker").onclick=()=>chooseMaster(a);
    tb.appendChild(tr);
    (a.topics||[]).forEach(t=>tb.appendChild(renderTopic(t,a.topics_stale,6+columns.length)));
  });
}
// Read-only sub-row for one topic of a bridge, shown under its master agent.
function renderTopic(t,stale,span){
  const tr=document.createElement("tr"); tr.className="border-b border-slate-100 last:border-0 topic-row";
  const age=s=>s==null?"":fmtDuration(s);
  const k=n=>n<1000?String(n):Math.round(n/1000)+"k";
  const ctx=t.ctx_tokens?`${k(t.ctx_tokens)}${t.ctx_percent!=null?" · "+fmtPct(t.ctx_percent):""}`:"";
  const run=t.status==="live"?(t.alive?(t.busy?["bg-sky-500","active","text-sky-600"]:["bg-emerald-500","idle","text-emerald-600"]):["bg-rose-500","not running","text-rose-600"]):
    t.status==="parked"?["bg-slate-300","parked","text-slate-500"]:t.status==="waiting"?["bg-amber-500","waiting","text-amber-600"]:["bg-slate-300",t.status||"?","text-slate-500"];
  const state=`<span class="topic-state ${stale?"text-slate-400":run[2]}"${stale?' title="bridge status stale"':""}><span class="h-2 w-2 rounded-full ${stale?"bg-slate-300":run[0]} shrink-0"></span>${esc(run[1])}</span>`;
  const name=esc(t.title||"topic "+t.thread);
  const contextClass=t.ctx_percent!=null&&t.ctx_percent>=80?"text-amber-600":"";
  const vendorCls=t.model_vendor==="claude"?VENDOR.anthropic:t.model_vendor==="gpt"?VENDOR.openai:VENDOR.other;
  const selected=t.selected_model, last=t.model;
  const selectedLabel=t.selected_model_label||selected, lastLabel=t.model_label||last;
  const badge=label=>`<span class="inline-block max-w-full whitespace-normal rounded px-1.5 py-0.5 text-[11px] font-medium ${vendorCls}">${esc(label)}</span>`;
  const caption=text=>`<span class="text-[9px] leading-none text-slate-400">${esc(text)}</span>`;
  const effort=t.selected_effort;
  const modelInfo=[], modelLines=[];
  if(selected){
    const suffix=effort?" · "+effort:"";
    modelInfo.push("Selected model: "+selected+suffix);
    modelLines.push(badge(selectedLabel+suffix));
  }else if(effort){
    modelInfo.push("Selected effort: "+effort);
    modelLines.push(badge("Effort · "+effort));
  }
  if(last&&last!==selected){
    modelInfo.push("Last used: "+last);
    if(!modelLines.length)modelLines.push(caption("Last used"),badge(lastLabel));
    else if(!selected||lastLabel!==selectedLabel)modelLines.push(caption("Last used "+lastLabel));
  }
  const model=modelLines.length?`<span class="topic-cell flex flex-col items-start gap-0.5" title="${esc(modelInfo.join(" · "))}">${modelLines.join("")}</span>`:`<span class="topic-cell">—</span>`;
  const activity=age(t.last_activity_age); const compacted=age(t.last_compact_age);
  const activityLabel=activity?activity+" ago":""; const compactedLabel=compacted?compacted+" ago":"";
  const activityIcon='<svg viewBox="0 0 24 24" class="h-3.5 w-3.5 shrink-0" stroke="currentColor" stroke-width="2" fill="none"><polyline points="2 12 7 12 10 6 14 18 17 12 22 12"/></svg>';
  const contextIcon='<svg viewBox="0 0 24 24" class="h-3.5 w-3.5 shrink-0" stroke="currentColor" stroke-width="2" fill="none"><path d="M12 5a4 4 0 0 0-7 3 4 4 0 0 0 0 7 4 4 0 0 0 7 3m0-13a4 4 0 0 1 7 3 4 4 0 0 1 0 7 4 4 0 0 1-7 3M12 5v14"/></svg>';
  const compactIcon='<svg viewBox="0 0 24 24" class="h-3.5 w-3.5 shrink-0" stroke="currentColor" stroke-width="2" fill="none"><path d="M3 8h7m-3-3 3 3-3 3M21 16h-7m3-3-3 3 3 3M12 5v14"/></svg>';
  const info=(icon,value,tip,cls="")=>value?`<span class="topic-cell inline-flex items-center gap-1 ${cls}" title="${esc(tip)}">${icon}${esc(value)}</span>`:`<span class="topic-cell"></span>`;
  const cells=[model,`<span class="topic-cell">${state}</span>`,
    info(activityIcon,activityLabel,`last activity ${activity} ago`),info(contextIcon,ctx,`context ${ctx}`,contextClass),
    info(compactIcon,compactedLabel,`compacted ${compacted} ago`)];
  const copyIcon=t.attach_command?`<button class="inline-flex align-middle p-1 rounded text-slate-400 hover:text-sky-600 hover:bg-slate-100" data-copy="${esc(t.attach_command)}" title="Copy attach command" aria-label="Copy attach command"><svg viewBox="0 0 24 24" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg></button>`:`<span class="inline-block h-6 w-6 align-middle"></span>`;
  const closeIcon=t.close_ref?`<button class="inline-flex align-middle p-1 rounded text-slate-400 hover:text-rose-600 hover:bg-rose-50" data-close-ref="${esc(t.close_ref)}" data-close-title="${name}" title="Close topic (archive)" aria-label="Close topic (archive)"><svg viewBox="0 0 24 24" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg></button>`:`<span class="inline-block h-6 w-6 align-middle"></span>`;
  const restartIcon=t.restart_ref?`<button class="inline-flex align-middle p-1 rounded text-slate-400 hover:text-sky-600 hover:bg-slate-100" data-restart-ref="${esc(t.restart_ref)}" data-restart-title="${name}" title="Restart topic session" aria-label="Restart topic session"><svg viewBox="0 0 24 24" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6"/></svg></button>`:`<span class="inline-block h-6 w-6 align-middle"></span>`;
  tr.innerHTML=`<td class="pl-10 pr-2 py-1 text-xs ${stale?"text-slate-400":"text-slate-500"}"><span class="topic-cell topic-name block font-medium text-slate-600" title="${name}">${name}</span></td><td colspan="${span-1}" class="px-2 py-1 text-xs ${stale?"text-slate-400":"text-slate-500"}"><div class="topic-grid">${cells.join("")}<div class="topic-actions">${copyIcon}${restartIcon}${closeIcon}</div></div></td>`;
  return tr;
}
// Collapsible blocks. The first OPEN_BY_DEFAULT blocks (agents table + the first service cards)
// start expanded, the rest fold to their header line; a click on any header toggles it and the
// choice is remembered per block in localStorage (a long list of modules stays scannable).
const OPEN_BY_DEFAULT=3;
const collapseKey=n=>"agentsmon.collapsed:"+n;
function setCollapsed(root,collapsed,persist){
  const b=q(root,".svc-body"),c=q(root,".svc-chev"); if(!b) return;
  b.hidden=collapsed; if(c) c.textContent=collapsed?"▸":"▾"; root.dataset.collapsed=collapsed?"1":"0";
  if(persist){ try{ localStorage.setItem(collapseKey(root.dataset.cname||""),collapsed?"1":"0"); }catch(e){} }
}
function initCollapse(root,name,index){
  if(root.dataset.cname===name) return;
  root.dataset.cname=name; let v=null; try{ v=localStorage.getItem(collapseKey(name)); }catch(e){}
  setCollapsed(root, v==null ? index>=OPEN_BY_DEFAULT : v==="1", false);
}
document.addEventListener("click",e=>{
  const h=e.target.closest(".svc-head"); if(!h||e.target.closest("a,button")) return;
  const root=h.closest("section"); if(!root) return;
  setCollapsed(root, root.dataset.collapsed!=="1", true);
});
async function refresh(){
  try{
    const d=await (await fetch("/api/state",{credentials:"same-origin"})).json();
    document.getElementById('app').style.maxWidth=(1100+(d.columns||[]).length*100)+'px';
    renderHost(d.host);
    const agentsRoot=document.querySelector('section[data-svc="agents"]');
    renderAgents(agentsRoot, d.agents, null, d.columns||[]); initCollapse(agentsRoot,"agents",0);
    const usageRoot=document.getElementById("usage-sections");
    const usageRows=d.usage_view==="section"?[...d.agents,...(d.agent_tables||[]).flatMap(t=>t.rows)]
      .filter(a=>(a.cells||{})["usage:limits"]).map(a=>({name:a.name,cell:a.cells["usage:limits"]})):[];
    renderUsage(usageRoot, usageRows);
    const tables=document.getElementById("plugin-tables");
    const wanted=(d.agent_tables||[]).map(t=>t.id).join("|");
    if(tables.dataset.keys!==wanted){
      tables.innerHTML="";
      (d.agent_tables||[]).forEach(t=>{
        const root=document.getElementById("agent-table-tpl").content.firstElementChild.cloneNode(true);
        root.dataset.svc=t.id; tables.appendChild(root);
      });
      tables.dataset.keys=wanted;
    }
    (d.agent_tables||[]).forEach((t,i)=>{
      const root=tables.children[i]; q(root,"h2").textContent=t.title;
      renderAgents(root,t.rows,t,d.columns||[]); initCollapse(root,t.id,i+1);
    });
    document.getElementById("plugin-loading").hidden=!d.plugin_loading;
    const errors=document.getElementById("plugin-errors"); errors.replaceChildren();
    (d.plugin_errors||[]).forEach(p=>{
      const box=document.createElement("div"); box.className="mb-4 border border-rose-200 bg-rose-50 rounded-lg p-3";
      box.textContent=p.name+": "+p.detail; errors.appendChild(box);
    });
    const box=document.getElementById("services"); const tpl=document.getElementById("svc-tpl");
    if(box.childElementCount!==d.services.length){
      box.innerHTML=""; d.services.forEach(()=>box.appendChild(tpl.content.cloneNode(true)));
    }
    const sections=box.querySelectorAll("section");
    d.services.forEach((s,i)=>{ const root=sections[i]; q(root,".svc-name").textContent=s.name; renderService(root,s); initCollapse(root,s.name,i+1+(d.agent_tables||[]).length); });
    const scheduled=document.getElementById("scheduled-jobs");
    scheduled.hidden=!d.scheduled_jobs;
    if(d.scheduled_jobs){
      const errors=document.getElementById("scheduled-job-errors"); errors.replaceChildren();
      (d.scheduled_jobs.errors||[]).forEach(error=>{
        const box=document.createElement("div"); box.className="mb-2 border border-rose-200 bg-rose-50 rounded-lg p-3 text-sm";
        box.textContent=(error.source||"Scheduled jobs")+": "+(error.detail||error); errors.appendChild(box);
      });
      const rank={failed:0,missed:1,unknown:2,unloaded:2,ok:3};
      const rows=[...(d.scheduled_jobs.jobs||[])].sort((a,b)=>(rank[a.state]??2)-(rank[b.state]??2));
      const body=document.getElementById("scheduled-job-rows"); body.replaceChildren();
      rows.forEach(job=>{
        const tr=document.createElement("tr"); tr.className="border-b border-slate-100 last:border-0";
        [job.id,job.source,job.schedule,job.last_run_at?new Date(job.last_run_at).toLocaleString()+" (approx.)":"–",job.state].forEach((value,i)=>{
          const td=document.createElement("td"); td.className="px-2 py-2"+(i===0?" pl-3":""); td.textContent=value||"–";
          if(i===0 && job.last_run_at) td.title="Last run time is approximate to the sampling interval";
          if(i===4 && job.detail) td.title=job.detail;
          tr.appendChild(td);
        }); body.appendChild(tr);
      });
    }
    document.getElementById("footer").textContent="updated "+new Date().toLocaleTimeString()+` · core v${d.core.version} (${d.core.state})`;
  }catch(e){document.getElementById("footer").textContent="connection lost…";}
}
function copyText(text){
  if(navigator.clipboard && window.isSecureContext){ return navigator.clipboard.writeText(text); }
  // Fallback for plain http (e.g. over a VPN IP): clipboard API needs a secure context.
  const ta=document.createElement("textarea"); ta.value=text; ta.style.position="fixed"; ta.style.opacity="0";
  document.body.appendChild(ta); ta.focus(); ta.select();
  let copied=false; try{ copied=document.execCommand("copy"); }catch(e){} document.body.removeChild(ta);
  return copied?Promise.resolve():Promise.reject(new Error("copy unavailable"));
}
let _toastTimer;
function showToast(msg){
  const t=document.getElementById("toast"); if(!t) return;
  t.textContent=msg; t.style.opacity="1";
  clearTimeout(_toastTimer); _toastTimer=setTimeout(()=>{ t.style.opacity="0"; }, 1300);
}
document.addEventListener("click", e=>{
  const el=e.target.closest("[data-copy]"); if(!el) return;
  copyText(el.dataset.copy).then(()=>{
    // Flash the element green + toast — no textContent swap, so column width never jumps.
    el.classList.add("copied-flash");
    setTimeout(()=>el.classList.remove("copied-flash"), 700);
    showToast("✓ Copied to clipboard");
  }).catch(()=>{ prompt("Copy this command into Terminal:",el.dataset.copy); });
});
// Restart / Stop buttons → POST /api/agent/action, then refresh. Stop asks for confirmation.
document.addEventListener("click",async e=>{const btn=e.target.closest("[data-restart-ref]");if(!btn)return;const title=btn.dataset.restartTitle;if(!confirm(`Restart topic “${title}”? The agent process is killed and resumed with the same conversation; a reply in progress is lost.`))return;try{const r=await fetch("/api/topic/restart",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-Agentsmon":"action"},body:JSON.stringify({ref:btn.dataset.restartRef})});const d=await r.json();showToast(d.message||d.error||"Restart failed");if(d.ok)setTimeout(refresh,600)}catch(_){showToast("Restart failed")}});
document.addEventListener("click",async e=>{const btn=e.target.closest("[data-close-ref]");if(!btn)return;const title=btn.dataset.closeTitle;if(!confirm(`Close topic “${title}”? Same as /close in Telegram.`))return;try{const r=await fetch("/api/topic/close",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-Agentsmon":"action"},body:JSON.stringify({ref:btn.dataset.closeRef})});const d=await r.json();showToast(d.message||d.error||"Close failed");if(d.ok)setTimeout(refresh,600)}catch(_){showToast("Close failed")}});

const pendingDefaults = new Map();
function pendingDefault(a) {
  const change = pendingDefaults.get(a.model_default_ref);
  if (!change) return false;
  if (Date.now() < change.until && a.default_model === change.oldModel && a.default_effort === change.oldEffort) return true;
  pendingDefaults.delete(a.model_default_ref);
  return false;
}
function chooseMaster(a) {
  const dialog = document.getElementById("model-default-dialog");
  const model = document.getElementById("default-model");
  const effort = document.getElementById("default-effort");
  const save = document.getElementById("default-save");
  const error = document.getElementById("default-error");
  const oldModel = a.default_model, oldEffort = a.default_effort, ref = a.model_default_ref;
  document.getElementById("default-title").textContent = a.name + " · New topics";
  document.getElementById("default-current").textContent = "Current default · " + ([oldModel,oldEffort].filter(Boolean).join(" / ") || "Agent default");
  error.textContent = "";
  const fill = (el,values,selected) => {
    el.replaceChildren(...values.map(x=>new Option(x,x)));
    if (values.includes(selected)) el.value = selected;
    else el.selectedIndex = -1;
  };
  const changed = () => {
    save.disabled = !model.value || !effort.value || (oldModel === model.value && oldEffort === effort.value);
  };
  fill(model,Object.keys(a.model_options),oldModel);
  model.onchange = () => {
    fill(effort,a.model_options[model.value] || [],effort.value || oldEffort);
    changed();
  };
  fill(effort,a.model_options[oldModel] || [],oldEffort);
  effort.onchange = changed;
  changed();
  save.onclick = async () => {
    if (save.disabled) return;
    save.disabled = true;
    dialog.querySelector("button[value=cancel]").disabled = model.disabled = effort.disabled = true;
    dialog.oncancel = e=>e.preventDefault();
    try {
      const r = await fetch("/api/topic/model-default",{
        method:"POST", credentials:"same-origin", headers:{"Content-Type":"application/json","X-Agentsmon":"action"},
        body: JSON.stringify({ref,model:model.value,effort:effort.value,expected_model:oldModel,expected_effort:oldEffort})
      });
      if (!r.ok || !(await r.json()).ok) throw new Error();
      pendingDefaults.set(ref,{oldModel,oldEffort,until:Date.now()+35000});
      dialog.close();
      showToast("Saved for new topics");
      refresh();
      setTimeout(refresh,16000);
    } catch (_) {
      error.textContent = "Could not confirm the change. Close and reopen after refreshing.";
      refresh();
    } finally {
      dialog.oncancel = null;
      dialog.querySelector("button[value=cancel]").disabled = model.disabled = effort.disabled = false;
    }
  };
  dialog.showModal();
}

document.addEventListener("click", async e=>{
  const btn=e.target.closest(".agent-act"); if(!btn) return;
  const name=btn.dataset.name, act=btn.dataset.act;
  if(btn.dataset.confirm && !confirm(btn.dataset.confirm)) return;
  if(act==="stop" && !btn.dataset.confirm && !confirm(`Stop agent "${name}"? It won't be auto-restarted until you press ↻.`)) return;
  btn.disabled=true; btn.classList.add("opacity-40");
  showToast((btn.dataset.table?"Running action for ":act==="restart"?"↻ Restarting ":"✕ Stopping ")+name+"…");
  try{
    const r=await fetch("/api/agent/action",{method:"POST",credentials:"same-origin",
      headers:{"Content-Type":"application/json","X-Agentsmon":"action"},body:JSON.stringify({name,action:act,table:btn.dataset.table,row:btn.dataset.row})});
    const j=await r.json().catch(()=>({}));
    showToast((j&&j.ok?"✓ ":"⚠ ")+((j&&j.message)||(r.ok?"done":"failed")));
  }catch(err){ showToast("⚠ "+err); }
  setTimeout(refresh, act==="restart"?2500:600);
});
refresh(); setInterval(refresh, POLL*1000);
</script></body></html>"""

PAGE=PAGE.replace('USAGE_SVC',USAGE_SVC).replace('AGENT_TABLES',
    AGENT_TABLE.replace('KEY','agents').replace('HIDDEN','').replace('TITLE','Persistent Agents')
        .replace('NOTE','tmux sessions running an agent, linked by their <code>--resume</code> session id')+
    '<div id="plugin-tables"></div>'+USAGE_SECTION+
    '<div id="plugin-loading" role="status" hidden class="mb-4 border border-slate-200 bg-slate-50 text-slate-600 rounded-lg p-3">'
    'Plugins loading: Awaiting a fresh bounded check</div><div id="plugin-errors"></div>'+
    '<template id="agent-table-tpl">'+AGENT_TABLE.replace('KEY','plugin').replace('HIDDEN','')
        .replace('TITLE','Agents').replace('NOTE','')+'</template>')


def _service_state(cfg: dict, running_agents: int = 0) -> list[dict]:
    win_days = int(cfg.get("probe", {}).get("sla_window_days", 90))
    tdays = int(cfg.get("probe", {}).get("timeline_days", 90))
    min_outage = int(cfg.get("probe", {}).get("min_outage_samples", 3))
    out = []
    for s in cfg.get("services", []):
        name = s.get("name")
        if not name:
            continue
        cur = db.last(name)
        sla_pct, samples = db.sla(name, win_days * 86400)
        lat = cur["latency"] if (cur and cur["latency"] is not None) else None
        metric = s.get("metric", "latency")   # "latency" | "agents" (show running-agent count)
        out.append({
            "name": name,
            "up": bool(cur and cur["up"]),
            "state": "operational" if (cur and cur["up"]) else ("outage" if cur else "nodata"),
            "detail": cur["detail"] if cur else "no data yet",
            "last_ts": cur["ts"] if cur else None,
            "latency_ms": round(lat * 1000) if lat is not None else None,
            "avg_latency_ms": (lambda a: round(a * 1000) if a is not None else None)(db.avg_latency(name, win_days * 86400)),
            "health_url": s.get("health_url"),
            "metric": metric, "metric_value": running_agents if metric == "agents" else None,
            "metric_sub": s.get("latency_label", "module" if s.get("command") else "health check"),
            "source": s.get("source", "config"),
            "row_details": s.get("row_details") is True or s.get("kind") == "bridges",
            "rows": _service_rows(name, win_days, min_outage),
            "uptime_seconds": db.uptime_seconds(name, min_outage),
            "sla": sla_pct, "sla_window_days": win_days, "sla_samples": samples,
            "timeline": db.timeline(name, tdays * 86400, tdays), "timeline_days": tdays,
        })
    return out


def _service_rows(service: str, win_days: int, min_outage: int) -> list[dict]:
    """Per-row state for a module that reports ``rows`` (one website/tunnel/db per line). Each row
    is its own sample series ``"<service> › <row>"`` with uptime and SLA like a service."""
    out = []
    for r in probe.service_rows(service):
        rname = service + probe.ROW_SEP + r["name"]
        cur = db.last(rname)
        sla_pct, samples = db.sla(rname, win_days * 86400)
        lat = cur["latency"] if (cur and cur["latency"] is not None) else None
        out.append({"name": r["name"], "url": r.get("url") or "",
                    "up": bool(cur and cur["up"]),
                    "state": "operational" if (cur and cur["up"]) else ("outage" if cur else "nodata"),
                    "detail": cur["detail"] if cur else "no data yet", "last_ts": cur["ts"] if cur else None,
                    "latency_ms": round(lat * 1000) if lat is not None else None,
                    "sla": sla_pct, "sla_samples": samples,
                    "uptime_seconds": db.uptime_seconds(rname, min_outage)})
    return out


def _tg_link(value: str) -> tuple[str, str]:
    """Normalise a Telegram reference (``@bot``, ``bot``, or a full ``https://t.me/bot`` URL) into
    (url, username)."""
    v = (value or "").strip()
    if v.startswith("http"):
        return v, v.rstrip("/").split("/")[-1].lstrip("@")
    uname = v.lstrip("@")
    return f"https://t.me/{uname}", uname


def _attach_command(socket: str, session: str) -> str:
    return f"env -u TMUX tmux -S {shlex.quote(socket)} attach -t {shlex.quote('='+session)}"


def _add_master_picker(row, spec, found):
    if found.get('model_options') and not found.get('stale') and spec.get('cli') and row.get('alive', True):
        row['model_default_ref'] = bridges.model_default_ref(spec)
        row['model_options'] = found['model_options']
        row['default_model'] = found.get('default_model') or ''
        row['default_effort'] = found.get('default_effort') or ''


def _apply_bridge_default(row: dict, spec: dict, found: dict) -> None:
    model = found.get('default_model')
    alias = bridges.claude_alias(model)
    if model:
        label = detect.prettify_model(alias or model)
        effort = found.get('default_effort')
        row['label'] = f'{label} · {effort}' if effort else label
    else:
        row['label'] = spec.get('label') or '—'
    _add_master_picker(row, spec, found)
    if not row.get('vendor') or row['vendor'] == 'other':
        row['vendor'] = ('anthropic' if alias or model and model.startswith('claude-') else
                         detect.vendor_for_model(model)) or row.get('vendor') or 'other'


def _agents_state(cfg: dict) -> list[dict]:
    """Pinned daemons (OpenClaw/Hermes…) first, then running tmux agents, with config display
    overrides (tag/label → label, vendor → tag colour) applied."""
    overrides = {a["name"]: a for a in cfg.get("agents", []) if a.get("name")}
    from .identity import restart_warnings
    warnings = restart_warnings(cfg)
    # Sessions listed in `hidden_sessions` are owned by a dedicated module (e.g. the sandbox
    # agents block) and must not also appear in this auto-discovered list, where they get a wrong
    # model tag. Each entry is an exact session name or a `prefix*` glob (reported 2026-09-15).
    hidden = cfg.get("hidden_sessions", []) or []
    def _hidden(name):
        for h in hidden:
            if h.endswith("*") and name.startswith(h[:-1]):
                return True
            if name == h:
                return True
        return False
    tmux = [a for a in detect.configured_agents(cfg)
            if (a["alive"] or a['name'] in overrides) and not _hidden(a["name"])]
    for a in tmux:
        ov = overrides.get(a["name"], {})
        if a['name'] in warnings:
            a['restart_warning'] = warnings[a['name']]
        if ov.get("tag") or ov.get("label"):
            a["label"] = ov.get("tag") or ov["label"]
        if ov.get("vendor"):
            a["vendor"] = ov["vendor"]
        if ov.get("restart") and not a.get('identity_conflict') and a.get('session_id'):
            from .identity import explicit_id
            old = explicit_id(ov['restart'], detect.UUID_RE)
            if old == a['session_id']:
                a['resume_cmd'] = ov['restart']
    agents = detect.pinned_agents(cfg.get("pinned_daemons", [])) + tmux
    from . import bridges
    bridge_states = {spec['name']: (spec, state, note) for spec, state, note in bridges.states(cfg)
                     if spec.get('name') and bridges.kind_of(spec) == 'a2tt'}
    for spec in bridges.master_specs(cfg):
        master = next((a for a in agents if a.get("name") == spec["master"]), None)
        state_info = bridge_states.get(spec.get('name'))
        if master is None and state_info:
            daemon, state, note = state_info
            master = {'name': daemon['name'], 'kind': 'a2tt-bridge', 'label': daemon.get('label') or '—',
                      'vendor': daemon.get('vendor') or 'other', 'alive': state == 'running',
                      'status': state.capitalize(), 'status_detail': note, 'age': None,
                      'actions': True, 'bridge_row': True}
            if daemon.get('telegram'):
                master['telegram_bot'], master['telegram_url'] = _tg_link(daemon['telegram'])
            agents.append(master)
        found = bridges.topics(spec) if master else None
        if found:
            if master.get('kind') == 'a2tt-bridge':
                _apply_bridge_default(master, spec, found)
            elif sum(s.get('master') == spec['master'] for s in bridges.master_specs(cfg)) == 1:
                _add_master_picker(master, spec, found)
            tmpdir = found.get('tmux_tmpdir') or '/tmp'
            socket = str((Path(tmpdir).expanduser() / f'tmux-{os.getuid()}' / 'default').absolute())
            for topic in found['items']:
                session = topic.pop('_tmux_session', None)
                if session and topic.get('alive'):
                    topic['attach_command'] = _attach_command(socket, session)
            master["topics"] = master.get("topics", []) + found["items"]
            master["topics_stale"] = master.get("topics_stale", False) or found["stale"]
    for name, (daemon, state, note) in bridge_states.items():
        if daemon.get('master') or any(a.get('name') == name for a in agents):
            continue
        row = {'name': name, 'kind': 'a2tt-bridge', 'label': daemon.get('label') or '—',
               'vendor': daemon.get('vendor') or 'other', 'alive': state == 'running',
               'status': state.capitalize(), 'status_detail': note, 'age': None,
               'actions': True, 'bridge_row': True}
        if daemon.get('telegram'):
            row['telegram_bot'], row['telegram_url'] = _tg_link(daemon['telegram'])
        agents.append(row)
        found = bridges.topics(daemon)
        if found:
            _apply_bridge_default(row, daemon, found)
            tmpdir = found.get('tmux_tmpdir') or '/tmp'
            socket = str((Path(tmpdir).expanduser() / f'tmux-{os.getuid()}' / 'default').absolute())
            for topic in found['items']:
                session = topic.pop('_tmux_session', None)
                if session and topic.get('alive'):
                    topic['attach_command'] = _attach_command(socket, session)
            row['topics'] = found['items']
            row['topics_stale'] = found['stale']
    # Telegram deep-link icon. Two sources, explicit wins:
    #  1) an explicit `telegram` field on an agent/daemon config entry (for daemons with their OWN
    #     native bot, e.g. OpenClaw/Hermes) — value is a @username or a full t.me URL;
    #  2) auto: a tmux session bridged via Agent2Telegram (reads only the non-secret bot username).
    explicit = {d["name"]: d["telegram"] for d in
                (cfg.get("pinned_daemons", []) + cfg.get("agents", []) + cfg.get("daemons", []))
                if d.get("name") and d.get("telegram")}
    links = detect.telegram_links()
    for a in agents:
        if a.get('bridge_row'):
            continue
        if a.get('kind') != 'daemon':
            tmpdir = os.environ.get('TMUX_TMPDIR') or '/tmp'
            socket = str((Path(tmpdir).expanduser() / f'tmux-{os.getuid()}' / 'default').absolute())
            session = a.get('tmux_session') or a.get('name')
            a['attach_command'] = _attach_command(socket, session)
        bot = explicit.get(a.get("name")) or links.get(a.get("name"))
        if bot:
            url, uname = _tg_link(bot)
            a["telegram_bot"] = uname
            a["telegram_url"] = url
    return agents


def _set_enabled(name: str, enabled: bool) -> None:
    """Persist enabled=true/false on the named agent/daemon in the RAW config file (so keepalive
    stops reviving a stopped agent). Targeted edit — preserves the rest of the user's file."""
    path = config.DEFAULT_PATH
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return
    changed = False
    for key in ("agents", "daemons"):
        for entry in raw.get(key, []):
            if entry.get("name") == name:
                entry["enabled"] = enabled
                changed = True
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)


def _remove_agent(name: str) -> bool:
    """Drop a stopped agent's entry from the RAW config file (targeted edit, rest preserved)."""
    path = config.DEFAULT_PATH
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return False
    agents = raw.get("agents", [])
    kept = [a for a in agents if a.get("name") != name]
    if len(kept) == len(agents):
        return False
    raw["agents"] = kept
    path.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o600)
    return True


def _agent_action(name: str, action: str) -> tuple[bool, str]:
    """Dashboard row actions. action: 'restart' | 'stop'. Returns (ok, message)."""
    cfg = config.load()
    tmux_bin = shutil.which(cfg.get("tmux_bin", "tmux")) or "tmux"
    agent = next((a for a in cfg.get("agents", []) if a.get("name") == name), None)
    daemon = next((d for d in cfg.get("daemons", []) if d.get("name") == name), None)
    if not agent and not daemon:
        return False, f"unknown agent '{name}'"
    configured_masters = {a.get('name') for a in cfg.get('agents', []) + cfg.get('pinned_daemons', [])}
    if daemon and daemon.get('kind') == 'a2tt' and daemon.get('bridge_config') and action != 'restart' \
            and daemon.get('master') not in configured_masters:
        return False, 'a2tt bridge rows support restart only.'
    if daemon and not daemon.get('manager'):
        from . import managed, wizard
        owner = managed.discover(daemon)
        if owner:
            # bootout removes the live PID. Remember its owner before stopping,
            # so a later restart cannot fall back to a standalone command.
            try:
                raw = json.loads(config.DEFAULT_PATH.read_text())
                entry = next(d for d in raw['daemons'] if d['name'] == name)
                entry['manager'] = owner
                if not wizard._write_json(config.DEFAULT_PATH, raw):
                    raise OSError('save failed')
            except (OSError, ValueError, KeyError, StopIteration):
                return False, 'Could not preserve the service owner; action refused.'
            daemon = {**daemon, 'manager':owner}
    if action == "restart":
        if agent:
            from . import identity
            live = detect.discover_agents(config.agent_matches(cfg))
            pins = identity.pin_sessions(cfg, live)
            agent = identity.safe_restart(agent, live, pins)
            if agent is None:
                return False, 'Restart blocked: configure a safe fresh_start command.'
        # Re-enable (in case it was stopped) and relaunch fresh so it picks up new config (e.g. MCP).
        _set_enabled(name, True)
        if agent:
            identity.record_restart(agent)
            if agent.get('restart_warning'):
                keepalive._log(f"agent '{name}': WARNING: {agent['restart_warning']}")
            keepalive._start(agent, tmux_bin, recreate=True)   # kill session + recreate + resume cmd
            return True, agent.get('restart_warning') or f"restarting {name}"
        from . import managed
        return managed.action(daemon, 'restart')
    if action == "stop":
        # A second stop on an already stopped agent removes it from the dashboard/config.
        # Only the monitoring entry goes; conversation files and the CLI stay untouched.
        if agent and not agent.get("enabled", True) and subprocess.run(
                [tmux_bin, "has-session", "-t", name], capture_output=True, timeout=10).returncode != 0:
            return (True, f"removed {name}") if _remove_agent(name) else (False, f"could not remove {name}")
        # Disable first so keepalive won't revive it, then kill the session / process.
        _set_enabled(name, False)
        if agent:
            subprocess.run([tmux_bin, "kill-session", "-t", name], capture_output=True, timeout=10)
            return True, f"stopped {name}"
        from . import managed
        return managed.action(daemon, 'stop')
    return False, f"unknown action '{action}'"


def _host_state(cfg):
    settings = cfg.get("host_stats", {})
    sample = host_stats.latest()
    if not settings.get("enabled") or not sample:
        return None
    return {**sample, "settings": {k: settings[k] for k in
            ("network_max_mbps", "warn_percent", "critical_percent")}}


def _state() -> bytes:
    cfg = config.load()
    agents = _agents_state(cfg)
    for a in agents:
        a['id'] = a.get('name', '')
    extra = plugins.collect(cfg, agents)
    hidden = set(extra['hidden_sessions'])
    agents = [a for a in agents if a.get('name') not in hidden]
    for patch in extra['patches']:
        candidates=[(a['id'],a) for a in agents]
        candidates += [(t['id']+':'+a['id'],a) for t in extra['tables'] for a in t['rows']]
        for identity,a in candidates:
            if identity == patch['row_id']:
                a.setdefault('cells', {}).update(patch.get('cells', {}))
                a.update({k:v for k,v in patch.items() if k not in ('row_id','cells')})
    running = sum(1 for a in agents if a.get("alive"))
    services = _service_state(cfg, running)
    services = [s for s in services if s['name'] not in extra['hidden_services']]
    # System-wide current latency = average across every component with a health endpoint
    # (pinned daemons + services), deduped by URL — feeds a "system_latency" metric card.
    lat_by_url: dict[str, int] = {}
    for item in agents + services:
        url, lm = item.get("health_url"), item.get("latency_ms")
        if url and lm is not None:
            lat_by_url.setdefault(url, lm)
    sysavg = round(sum(lat_by_url.values()) / len(lat_by_url)) if lat_by_url else None
    for s in services:
        s["system_latency_ms"] = sysavg
        s["system_latency_n"] = len(lat_by_url)
    from .integrity import status as core_status
    up = cfg.get("usage_plugin")
    usage_view = up.get("view", "column") if isinstance(up, dict) else "column"
    columns = [c for c in extra['columns'] if usage_view != "section" or c['id'] != "usage:limits"]
    data = {"time": int(time.time()), "agents": agents, "agent_tables": extra['tables'],
            "usage_view": usage_view, "columns": columns, "plugin_errors": extra['errors'], "plugins": extra['plugins'],
            "plugin_loading": extra.get('loading', False),
            "core": core_status(), "services": services,
            "scheduled_jobs": _scheduled_jobs_state(cfg),
            "host": _host_state(cfg)}
    return json.dumps(data).encode()


def _scheduled_jobs_state(cfg):
    if not cfg.get("scheduled_jobs", {}).get("enabled"):
        return None
    try:
        return json.loads((config.state_dir() / "scheduled_jobs.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _probe_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            probe.probe_once(config.load())
        except Exception:
            pass
        stop.wait(int(config.load().get("probe", {}).get("interval_seconds", 60)))


def _scheduled_jobs_loop(stop: threading.Event, cfg: dict) -> None:
    from . import scheduled_jobs
    interval = int(cfg.get("scheduled_jobs", {}).get("interval_seconds", 60))
    while not stop.is_set():
        try:
            scheduled_jobs.tick(cfg)
        except Exception:
            pass
        stop.wait(interval)


def _host_stats_loop(stop: threading.Event, cfg: dict) -> None:
    interval = int(cfg.get("host_stats", {}).get("interval_seconds", 5))
    while not stop.is_set():
        host_stats.tick(cfg.get("host_stats", {}).get("disk_path", "/"))
        sample = _host_state(cfg)
        if sample is not None:
            try:
                target = config.state_dir() / "host_stats.json"
                temp = target.with_name(target.name + ".tmp")
                temp.write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
                temp.replace(target)
            except OSError:
                pass
        stop.wait(interval)


_STATIC_TAILWIND = (Path(__file__).parent / "static" / "tailwind.js").read_bytes()


def _loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def require_auth_or_die(host: str, cfg: dict) -> None:
    """Fail closed: a dashboard reachable from anything but loopback must have HTTP auth
    configured (audit 2026-09-08). Without it anyone on that network could stop or restart
    agents. `agentsmon setup` sets dashboard.auth; loopback-only installs stay optional."""
    auth = cfg.get("dashboard", {}).get("auth") or {}
    if _loopback(host) or (auth.get("user") and auth.get("pwhash")):
        return
    raise SystemExit(
        f"refusing to listen on {host} without dashboard.auth (user + pwhash) in the config — "
        "the page can stop and restart agents. Bind 127.0.0.1 or set the password via `agentsmon setup`."
    )


def serve(host: str, port: int) -> None:
    # Bring an older config up to the current schema on startup (e.g. fold per-daemon availability
    # cards into the synthetic Multi-Agent System card). The dashboard restarts on every update,
    # so this self-heals existing installs without needing a special migration step.
    try:
        from . import wizard
        cfg0 = config.load()
        if wizard.migrate_config(cfg0):
            config.save(cfg0)
    except Exception:
        pass
    cfg = config.load()
    server = make_server(host, port, cfg)
    print(f"Agents Monitoring dashboard → http://{host}:{port}  (Ctrl-C to stop)")
    if cfg.get("services"):
        threading.Thread(target=_probe_loop, args=(threading.Event(),), daemon=True).start()
    if cfg.get("scheduled_jobs", {}).get("enabled"):
        threading.Thread(target=_scheduled_jobs_loop, args=(threading.Event(), cfg), daemon=True).start()
    if cfg.get("host_stats", {}).get("enabled"):
        threading.Thread(target=_host_stats_loop, args=(threading.Event(), cfg), daemon=True).start()
    write_pidfile()
    server.serve_forever()


def make_server(host: str, port: int, cfg: dict):
    """Same handler for production and isolated HTTP acceptance tests."""
    require_auth_or_die(host, cfg)
    poll = cfg.get("dashboard", {}).get("poll_seconds", 15)
    page = PAGE.replace("POLL", str(poll)).encode()
    auth = cfg.get("dashboard", {}).get("auth") or {}
    auth_user, auth_hash = auth.get("user"), auth.get("pwhash")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _denied(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Agents Monitoring"')
            self.end_headers()

        def do_GET(self):
            if auth_user and auth_hash and not _auth_ok(self.headers.get("Authorization"),
                                                        auth_user, auth_hash):
                return self._denied()
            if self.path.startswith("/api/state"):
                body = _state()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            elif self.path == "/" or self.path.startswith("/index"):
                body = page
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
            elif self.path == "/static/tailwind.js":
                # Served from the package, not cdn.tailwindcss.com: a third party that can change
                # a script running on this origin could drive the control endpoint (audit 2026-09-08).
                body = _STATIC_TAILWIND
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "public, max-age=86400")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if auth_user and auth_hash and not _auth_ok(self.headers.get("Authorization"),
                                                        auth_user, auth_hash):
                return self._denied()
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            if parsed.path == "/api/topic/model-default":
                if not _action_allowed(self.headers):
                    self.send_error(403)
                    return
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 4096:
                        raise ValueError("invalid request size")
                    params = json.loads(self.rfile.read(length))
                    argv, env = bridges.model_default_command(config.load(), params)
                    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=15)
                    status = 200 if result.returncode == 0 else 409
                except (ValueError, RecursionError):
                    status = 400
                except (OSError, subprocess.SubprocessError):
                    status = 503
                message = "Saved" if status == 200 else "Could not save. Refresh and check the current default."
                body = json.dumps({"ok": status == 200, "message": message}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path in ("/api/topic/close", "/api/topic/restart"):
                if not _action_allowed(self.headers):
                    self.send_error(403); return
                try:
                    length=int(self.headers.get("Content-Length",0)); params=json.loads(self.rfile.read(length) or b"{}")
                    ref=params.get('ref') if isinstance(params,dict) else None
                    if not isinstance(ref,str): raise ValueError('unknown topic')
                    cfg=config.load(); target=None; thread=None
                    command = 'restart' if parsed.path.endswith('/restart') else 'close'
                    ref_field = 'restart_ref' if command == 'restart' else 'close_ref'
                    for spec in bridges.topic_specs(cfg):
                        found=bridges.topics(spec)
                        for topic in (found or {}).get('items',[]):
                            if topic.get(ref_field) == ref: target=spec; thread=topic['thread']; break
                        if target: break
                    if not target: raise ValueError('unknown topic')
                    argv, env=bridges.close_command(target,thread,command)
                    result=subprocess.run(argv,env=env,capture_output=True,text=True,timeout=15)
                    output=(result.stdout or result.stderr).strip()
                    message=output.splitlines()[0] if output else command+' command failed'
                    body=json.dumps({'ok':result.returncode==0,'message':message}).encode(); status=200 if result.returncode==0 else 409
                except Exception as exc:
                    body=json.dumps({'ok':False,'message':str(exc)}).encode(); status=400 if isinstance(exc,ValueError) else 500
                self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
            if parsed.path != "/api/agent/action":
                self.send_response(404)
                self.end_headers()
                return
            if not _action_allowed(self.headers):
                body = json.dumps({"ok": False, "error": "missing X-Agentsmon header (cross-site request?)"}).encode()
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try: length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError: length = -1
            if not 0 <= length <= 16384:
                self.send_error(413); return
            raw = self.rfile.read(length) if length else b""
            params = {}
            try:
                params = json.loads(raw or b"{}")
            except ValueError:
                params = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
            if not isinstance(params, dict):
                self.send_error(400); return
            qs = parse_qs(parsed.query)
            name = params.get("name") or (qs.get("name", [None])[0])
            act = params.get("action") or (qs.get("action", [None])[0])
            table, row = params.get('table'), params.get('row')
            if table is not None:
                if not all(isinstance(x,str) and 0<len(x)<=240 for x in (table,row,act)):
                    self.send_error(400); return
                ok, msg = plugins.manager(config.load()).action(table,row,act)
                body = json.dumps({'ok':ok,'message':msg}).encode()
                status = 200 if ok else 409
            elif not isinstance(name,str) or not name or act not in ("restart", "stop"):
                body = json.dumps({"ok": False, "error": "need name + action (restart|stop)"}).encode()
                status = 400
            else:
                try:
                    ok, msg = _agent_action(name, act)
                except Exception as exc:                      # never 500 the dashboard on a bad action
                    ok, msg = False, str(exc)
                body = json.dumps({"ok": ok, "message": msg}).encode()
                status = 200 if ok else 500
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((host, port), Handler)


def pidfile_path():
    return config.state_dir() / "dashboard.pid"


def write_pidfile() -> None:
    """Record our PID so the installer can stop exactly this process. It used to
    ``pkill -f "agentsmon dashboard"``, which also killed any shell whose command line merely
    mentioned that string — including the script that was running the install (2026-09-04)."""
    try:
        pidfile_path().write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
