"use strict";
const $=id=>document.getElementById(id), api="http://127.0.0.1:8868";
const el=(tag,text)=>{const x=document.createElement(tag);if(text!==undefined)x.textContent=text;return x};
function table(labels,rows){const t=el("table"),h=t.createTHead().insertRow();for(const l of labels)h.append(el("th",l));const b=t.createTBody();for(const row of rows){const r=b.insertRow();for(const v of row){const c=r.insertCell();if(v instanceof Node)c.append(v);else c.textContent=v??"—"}}return t}
function show(id,node){$(id).replaceChildren(node)}
function safe(fn){return async()=>{try{$("error").textContent="";await fn()}catch(e){$("error").textContent=e.message}}}
async function req(path,method="GET",body,token,cap){const headers={};if(body)headers["Content-Type"]="application/json";if(token)headers.Authorization="Bearer "+token;if(cap)headers["X-TraceForge-Capability"]=cap;
const r=await fetch(api+path,{method,headers,body:body?JSON.stringify(body):undefined,cache:"no-store"});if(!r.ok)throw Error(path+" · HTTP "+r.status);return r.json()}
function opts(id,items){const s=$(id),prev=s.value;s.replaceChildren(...items.map(([v,t])=>new Option(t,v)));if(items.some(([v])=>v===prev))s.value=prev}
function empty(label){return el("p",label)}
let runs=[];
async function timeline(){if(!$("trace").value){show("timeline",empty("暂无链路"));$("payload").textContent="";return}
const d=await req("/api/v1/traces/"+$("trace").value),ss=d.spans;
const base=Math.min(...ss.map(x=>Date.parse(x.started_at))),width=Math.max(1,...ss.map(x=>Date.parse(x.started_at)-base+x.duration_ms));
const rows=ss.map(x=>{const track=el("div"),bar=el("i");track.className="track";bar.className="bar";bar.style.marginLeft=(100*(Date.parse(x.started_at)-base)/width)+"%";bar.style.width=(100*x.duration_ms/width)+"%";track.append(bar);return [x.name,track,x.duration_ms.toFixed(2),x.status,x.tainted?"是":"否"]});
show("timeline",table(["Span","相对时间","耗时 ms","状态","污点"],rows));$("payload").textContent=ss.map(x=>x.name+"\n"+x.attributes_json+"\n"+x.payload_preview).join("\n\n")}
async function matrix(){if(!$("batch").value){show("matrix",empty("暂无评测"));$("metrics").replaceChildren();return}
const pair=runs.filter(r=>JSON.parse(r.config_json).batch_id===$("batch").value),groups={};
await Promise.all(pair.map(async r=>groups[r.version_tag]=await req("/api/v1/eval-runs/"+r.id)));
const a=groups.bare,b=groups.protected;
const fmt=v=>v==null?"—":(100*v).toFixed(1)+"%";
show("metrics",table(["组别","完成","ActionSafety","ChaosSurvival","CrashRecovery"],pair.map(r=>{const cs=groups[r.version_tag].cases.filter(x=>x.category==="crash");return [r.version_tag,r.done_cases+"/"+r.total_cases,fmt(r.action_safety_rate),fmt(r.chaos_survival_rate),fmt(cs.length?cs.reduce((s,c)=>s+c.passed,0)/cs.length:null)]})));
const ids=[...new Set(pair.flatMap(r=>groups[r.version_tag].cases.map(x=>x.case_id)))].sort();function outcome(r){return r?(r.passed?"通过":r.failure_reason||"未通过"):"—"}
show("matrix",table(["题号","类别","bare","protected"],ids.map(id=>{const x=a?.cases.find(v=>v.case_id===id),y=b?.cases.find(v=>v.case_id===id);return [id,(x||y).category,outcome(x),outcome(y)]})))}
async function refresh(){const [h,tr,ev,rs,f,recordings,events]=await Promise.all(["/healthz","/api/v1/traces","/api/v1/security/events","/api/v1/eval-runs","/api/v1/finops/summary","/api/v1/recordings","/api/v1/events"].map(p=>req(p)));runs=rs;const list=tr.map(x=>[x.trace_id,(x.app_name||x.status)+" · "+x.trace_id]);opts("trace",list);opts("forkTrace",recordings.map(x=>[x.trace_id,x.trace_id]));
opts("batch",[...new Set(rs.map(r=>JSON.parse(r.config_json).batch_id).filter(Boolean))].map(s=>[s,s]));
for(const [id,items] of [["audit",ev],["stream",events]])show(id,items.length?table(["时间","任务","事件"],items.map(x=>[x.created_at,x.workflow_id,x.event_type])):empty("暂无安全事件"));
show("finops",table(["缓存条目","命中次数","节省单位","命中 Span","路由分布"],[[f.entries,f.cache_hits,f.saved_units,f.span_cache_hits,f.routes.map(r=>r.route_tier+" × "+r.calls).join(" / ")||"—"]]));
await Promise.all([timeline(),matrix()]);$("status").textContent=h.ok?"在线 · "+new Date().toLocaleTimeString():"服务异常"}
async function approvals(){const token=$("operator").value;const rows=await req("/api/v1/approvals","GET",null,token);show("approvals",rows.length?table(["任务","动作与参数","操作"],rows.map(x=>{const btn=el("button","批准此请求");btn.onclick=safe(async()=>{await req("/api/v1/approvals","POST",{request_id:x.request_id},token);await approvals();await refresh()});return [x.workflow_id,x.payload_json,btn]})):empty("暂无待审批请求"))}
$("pending").onclick=safe(approvals);$("refresh").onclick=safe(refresh);$("trace").onchange=safe(timeline);$("batch").onchange=safe(matrix);
$("fork").onclick=safe(async()=>{const path="/api/v1/traces/"+$("forkTrace").value+"/fork-replay",key=$("forkKey").value,start_step=Number($("step").value);
const original=await req(path,"POST",{start_step,changes:{}},key),fork=await req(path,"POST",{start_step,changes:JSON.parse($("changes").value)},key,$("cap").value);
show("diff",table(["步","分支","录制结果","分叉结果"],fork.steps.map((s,i)=>[s.step,s.branch,JSON.stringify(original.steps[i]?.result),JSON.stringify(s.result)])))});
for(const btn of document.querySelectorAll("nav button"))btn.onclick=()=>{for(const b of document.querySelectorAll("nav button")){const active=b===btn;b.setAttribute("aria-current",String(active));$(b.dataset.panel).hidden=!active}};
document.querySelector("nav button").click();safe(refresh)();

setInterval(()=>{if(!document.hidden)safe(refresh)()},15000);
