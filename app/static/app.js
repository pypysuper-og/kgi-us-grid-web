"use strict";
const $ = id => document.getElementById(id);
const modeNames={demo:"離線展示",paper:"行情模擬",live:"正式交易"};
const stateNames={active:"監控中",paused:"已暫停",archived:"已封存",prepared:"準備送單",awaiting_report:"等待回報",working:"委託中",partially_filled:"部分成交",filled:"全部成交",canceled:"已撤銷",not_sent:"本機未送出",rejected:"被拒",expired:"已失效",unknown:"結果未明"};
let diagnostics=null,diagnosticBusy=false,loginPending=false,selectionPending=false,shutdownPending=false;
let token="",state=null,selected=null,tab="plan",editing=null,closed=false,pollBusy=false;
let backendError="";
const reportSelection=new Map();
const activityControls=new WeakMap();
const terminal=new Set(["filled","canceled","rejected","expired","not_sent"]);
let shutdownId=null,shutdownCancel=false,shutdownAccepted=false,shutdownForcePending=false;
let shutdownInstance=null,shutdownForceSupported=false,shutdownDraftNote="";
function el(tag,text,className){const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text);if(className)n.className=className;return n;}
function button(text,fn,cls="secondary"){const n=el("button",text,cls);n.type="button";n.addEventListener("click",fn);return n;}
function number(value,digits=2){return value===null||value===undefined?"未知":Number(value).toLocaleString("zh-TW",{maximumFractionDigits:digits});}
function limitLabel(value){return value===null||value===undefined||value===""?"未另設限制":`${number(value)} USD`;}
function inventoryLimitLabel(value){return value===null||value===undefined||value===""?"未另設持股上限":`${number(value,0)} 股`;}
function timeLabel(value){if(!value)return "未知";return new Date(value).toLocaleString("zh-TW",{hour12:false});}
function toast(text){$("toast").textContent=text;$("toast").hidden=false;setTimeout(()=>$("toast").hidden=true,4500);}
function renderNotice(){
 const newerState=state?.audit_seq!==undefined&&(!diagnostics||state.audit_seq>diagnostics.seq);
 const error=newerState?state.audit_error:diagnostics?diagnostics.error:state?.audit_error;
 const w=newerState?{}:diagnostics?.writer||{},code=w.winerror?`Windows ${w.winerror}`:w.errno?`errno ${w.errno}`:"";
 const auditError=error?[error,w.reason,code,w.attempt?`已重試 ${w.attempt} 次`:""].filter(Boolean).join(" · "):"";
 const text=backendError||state?.fault||auditError||[state?.live_reason,state?.stage?.includes("重連")?state.stage:""].filter(Boolean).join(" · ");
 if($("notice").textContent!==text)$("notice").textContent=text;
}
async function request(url,options={}){let response;try{response=await fetch(url,{...options,headers:{"Content-Type":"application/json","X-Grid-Token":token,...options.headers}});}catch{throw Error("引擎暫時無回應；請查核狀態，不要重送交易");}if(!response.ok){const data=await response.json().catch(()=>({}));throw Error(typeof data.detail==="string"?data.detail:"輸入或操作不符合條件");}return response.json();}
function beginActivity(action,payload){
 const actions={inventory_handoff:[payload.confirm?"正在重驗並交接部位，完成後保持暫停":"正在查核交接的庫存、委託與成本","inventory-handoff-dialog"],inventory_handoff_status:["正在查詢本次交接結果","inventory-handoff-dialog"],strategy_export:["正在整理策略參數檔","strategy-transfer-dialog"],strategy_import:[payload.apply?"正在建立所選策略（保持暫停）":"正在檢查策略檔案","strategy-transfer-dialog"],lookup:[`正在查核 ${payload.symbol} 商品、取得行情與確認訂閱`,"editor-market","#market-refresh"],preview:["正在計算網格預覽","strategy-form","#preview"],create:["正在儲存策略","strategy-form"],edit:["正在儲存策略變更","strategy-form"],login:["正在登入券商，等待驗證結果","login-dialog"],select_account:["正在初始化所選帳戶","login-dialog"],reconnect:["正在安排重新連線","login-dialog"],live_control:["正在更新本次實單設定","live-dialog","#live-form button[type=submit],#live-disable"],reconcile:["正在核對委託、成交與庫存"],recovery_takeover:["正在準備委託與部位查核，完成後接續下一步",$("recovery-dialog").open?"recovery-dialog":undefined,"#monitor-all-start,#recovery-refresh,#recovery-timezone,#recovery-confirm"],recovery_preview:["正在向券商讀取委託、成交與庫存","recovery-dialog","#monitor-all-start,#recovery-refresh,#recovery-timezone"],recovery_confirm:["正在重新核對庫存並套用確認結果","recovery-dialog","#recovery-refresh,#recovery-timezone,[data-recovery-order]"],order_diagnostics:["正在查詢券商委託報表","order-diagnostics-dialog"],order_evidence:["正在讀取送單依據","order-diagnostics-dialog"],start:["正在確認策略並啟動監控","action-dialog"],retry_order:["正在查核並提交新的委託","action-dialog"],backup:["正在建立與驗證帳本備份"]};
 actions.position_adjustment=[payload.align?
  (payload.confirm?"正在核對委託與最新持股，完成後保持暫停":"正在查詢券商持股"):
  (payload.confirm?"正在重驗庫存與成交，確認補登結果":"正在查核券商持股、當日委託與成交"),"adjustment-dialog"];
 actions.position_adjustment_status=["正在查詢本次調整結果","adjustment-dialog"];
 actions.agent_review=[payload.approve?"正在重新核對條件並處理計畫，請勿重複核准":"正在處理拒絕的計畫","agent-review-dialog"];
 actions.agent_confirm=["正在重新查核整批，完成前請勿重複確認","action-dialog"];
 const info=actions[action];if(!info)return ()=>{};
 const [message,targetId,selectors]=info,target=targetId?$(targetId):document.body;
 let slot=target.querySelector(":scope > .operation-status");
 if(!slot){slot=el("div",undefined,"operation-status");slot.setAttribute("role","status");slot.setAttribute("aria-live","polite");if(!targetId)slot.classList.add("operation-floating");if(targetId==="strategy-form")$("editor-scroll").before(slot);else if(target.querySelector(".dialog-head"))target.querySelector(".dialog-head").after(slot);else target.append(slot);}
 const key=crypto.randomUUID(),started=Date.now(),copy=el("div"),elapsed=el("small","等待回應中…"),spinner=el("span",undefined,"activity-spinner"),bar=el("div",undefined,"activity-track");spinner.setAttribute("aria-hidden","true");bar.setAttribute("aria-hidden","true");copy.append(el("strong",message),elapsed);slot.replaceChildren(spinner,copy,bar);slot.dataset.operation=key;slot.hidden=false;slot.setAttribute("aria-busy","true");
 const controls=selectors?[...document.querySelectorAll(selectors)]:[];controls.forEach(n=>{const saved=activityControls.get(n)||{count:0,disabled:n.disabled};saved.count++;activityControls.set(n,saved);n.disabled=true;});
 const timer=setInterval(()=>{elapsed.textContent=`已等待 ${Math.floor((Date.now()-started)/1000)} 秒 · 資料回傳後繼續`;},1000);
 return ()=>{clearInterval(timer);if(slot.dataset.operation===key){slot.hidden=true;slot.setAttribute("aria-busy","false");}controls.forEach(n=>{const saved=activityControls.get(n);if(!--saved.count){n.disabled=saved.disabled;activityControls.delete(n);}});};
}
async function command(action,payload={}){
 const done=beginActivity(action,payload);
 try{
 const id=crypto.randomUUID();await request(`/api/commands/${action}`,{method:"POST",body:JSON.stringify({request_id:id,payload})});
 return await waitForCommandResult(id);
 }finally{done();}
}
async function waitForCommandResult(id){
 const deadline=Date.now()+90000;
 while(Date.now()<deadline){const result=await request(`/api/commands/${id}`);if(result.status==="error")throw Error(result.message);if(result.status==="done")return result.result;await new Promise(r=>setTimeout(r,350));}
 throw Error("操作仍在處理；請查看狀態。畫面逾時不代表交易失敗，也不會自動重送。");
}
async function safe(fn,target){try{return await fn();}catch(e){if(target)$(target).textContent=e.message;else toast(e.message);}}
function table(headers,rows){const wrap=el("div",undefined,"table-wrap"),t=el("table"),head=el("thead"),tr=el("tr");headers.forEach(h=>tr.append(el("th",h)));head.append(tr);t.append(head);const body=el("tbody");rows.forEach(row=>{const r=el("tr");row.forEach(value=>{const cell=el("td");if(value instanceof Node)cell.append(value);else cell.textContent=value??"未知";r.append(cell);});body.append(r);});t.append(body);wrap.append(t);return wrap;}
function badge(text,cls="neutral"){return el("span",text,"pill "+cls);}
function strategy(){return state?.strategies.find(s=>s.id===selected);}
function position(sid){return state?.report.rows.find(p=>p.strategy_id===sid);}
function settlementLabel(value){return value==="TWD"?"TWD 台幣":value==="MUT"?"MUT 外幣":"未知";}
function canRetry(s,o){const orders=state.orders.filter(x=>x.strategy_id===s.id);return s.mode==="live"&&s.status==="paused"&&o?.id===orders.at(-1)?.id&&o?.status==="rejected"&&!o.unknown&&!o.filled&&!orders.some(x=>!terminal.has(x.status)||x.unknown);}
function defaultParams(){const d=new Date();d.setDate(d.getDate()+30);return {name:"DEMO-01 示意網格",symbol:"DEMO-01",mode:"demo",direction:"both",start_price:"100",gap:"2",gap_unit:"amount",quantity:10,min_inventory:0,initial_inventory:0,max_inventory:null,initial_cost:null,opening_confirmed:false,lower_price:"80",upper_price:"120",max_order_value:null,daily_buy_limit:null,currency:"MUT",end_date:d.toISOString().slice(0,10),quote_max_age:15,pause_buys_below_lower:false,startup_policy:"continue",startup_max_levels:1};}
async function takeOverRecovery(s){if(s&&state?.recovery_status!==undefined)await command("recovery_takeover",{strategy_ids:[s.id]});}
function openStrategy(s=null){return safe(async()=>{await takeOverRecovery(s);openGridEditor(s);});}

function readParams(){const p={};for(const input of $("strategy-form").elements){if(!input.name)continue;p[input.name]=input.type==="checkbox"?input.checked:input.value;}for(const key of ["quantity","min_inventory","initial_inventory","quote_max_age"])p[key]=Number(p[key]);for(const key of ["initial_cost","max_order_value","daily_buy_limit","max_inventory"])p[key]=p[key]===""?null:p[key];if(p.max_inventory!==null)p.max_inventory=Number(p.max_inventory);p.startup_max_levels=p.startup_policy==='limit'?Number(p.startup_max_levels):1;return p;}
function actionDialog(title,content,actions,afterSuccess=null){
 const dialog=$("action-dialog");if(dialog.dataset.busy==="true")return;
 $("action-title").textContent=title;$("action-body").replaceChildren();if(content instanceof Node)$("action-body").append(content);else $("action-body").append(el("p",content));$("action-error").textContent="";$("action-buttons").replaceChildren();
 for(const action of actions){const b=button(action.text,async()=>{
  if(dialog.dataset.busy==="true")return;
  const controls=[...dialog.querySelectorAll("button")],previous=controls.map(control=>control.disabled);let released=false;
  const release=()=>{if(released)return;released=true;delete dialog.dataset.busy;dialog.removeAttribute("aria-busy");controls.forEach((control,i)=>{control.disabled=previous[i];});};
  dialog.dataset.busy="true";dialog.setAttribute("aria-busy","true");controls.forEach(control=>{control.disabled=true;});
  try{await action.fn();dialog.close();release();await refresh();if(afterSuccess)await afterSuccess();}catch(e){$("action-error").textContent=e.message;}finally{release();}
 },action.cls||"secondary");$("action-buttons").append(b);}
 if(!dialog.open)dialog.showModal();
}
$("action-dialog").addEventListener("cancel",event=>{if($("action-dialog").dataset.busy==="true"){event.preventDefault();event.stopImmediatePropagation();}});
function startNeedsRecovery(s,orders=state.orders){return !s.reconciled||orders.some(order=>order.strategy_id===s.id&&order.unknown);}
function startStrategy(s){return beginStartFlow(s);}

function stopStrategy(s){return safe(async()=>{await takeOverRecovery(s);showStopStrategy(s);});}
function showStopStrategy(s){const pending=state.orders.filter(o=>o.strategy_id===s.id&&(!terminal.has(o.status)||o.unknown));actionDialog("停止策略：選擇未成交單處理",`${s.params.name} 有 ${pending.length} 筆在途／未知委託。兩種選項都會停止新單、保留已成交部位，不會平倉。`,[{text:"停止並保留未成交單",fn:()=>command("stop",{strategy_id:s.id,cancel:false})},{text:"停止並撤銷本策略委託",cls:"danger",fn:()=>command("stop",{strategy_id:s.id,cancel:true})}]);}
async function reconcile(s,resume=false){const result=await command("reconcile",{strategy_id:s.id});const body=el("div");body.append(el("p",result.explanation),el("p",`策略持股 ${result.position.quantity} 股；未知委託 ${result.unknown_orders} 筆。${result.matched?"目前帳本一致，可確認後重新啟動。":"存在差異或契約尚未驗證，暫不開放自動交易。"}`));body.append(el("pre",JSON.stringify(result.broker,null,2)));const actions=result.matched&&!result.unknown_orders?[{text:"確認對帳",cls:"primary",fn:()=>command("reconcile",{strategy_id:s.id,confirm:true,version:result.version})}]:[{text:"保留暫停",fn:async()=>{cancelStartFlow();}}];actionDialog("對帳與恢復",body,actions,resume?continueStartFlow:null);}
function renderStrategies(){
 const list=$("strategies"),top=list.scrollTop,left=list.querySelector(".table-wrap")?.scrollLeft||0;
 const visible=visibleStrategies();
 $("empty").hidden=visible.length>0;
 const existing=state.strategies.some(s=>s.status!=="archived");
 const archivedView=$("status-filter").value==="archived";
 $("empty-title").textContent=archivedView?"目前沒有符合的封存策略":existing?"目前篩選沒有符合的網格":"建立你的第一組網格";
 $("empty-message").textContent=archivedView?"封存後的策略可在這裡查看歷史，或還原為暫停。請檢查搜尋文字與模式篩選。":existing?"可切換「所有模式」查看其他策略，或自行新增網格。":"自行選擇商品、執行模式與網格參數。新增後保持暫停。";
 let wrap=list.querySelector(".table-wrap");
 if(!wrap){wrap=table(["監控狀態","執行","策略名稱／目前狀態","商品／最新行情","起始價位","持股","停止日期（台灣）","管理"],[]);wrap.querySelector("table").className="strategy-table";list.append(wrap);}
 const tbody=wrap.querySelector("tbody"),existingRows=new Map([...tbody.children].map(row=>[row.dataset.strategyId,row]));
 let cursor=tbody.firstElementChild;
 for(const s of visible){
  const p=position(s.id),ownOrders=state.orders.filter(o=>o.strategy_id===s.id),system=WorkspaceView.systemStatus(s,state),liveGroup=WorkspaceView.agentGroup(s,state),fingerprint=JSON.stringify([liveGroup?.plan_id,liveGroup?.stage,s,p?.quantity,ownOrders,system?.state]);
  let row=existingRows.get(s.id);
  if(!row||row._strategyFingerprint!==fingerprint){
   const previous=row;row=el("tr",undefined,"strategy-card");row.dataset.strategyId=s.id;row._strategyFingerprint=fingerprint;
   row.tabIndex=0;row.setAttribute("aria-label",`策略 ${s.params.name}`);
   const pick=()=>{selected=s.id;renderStrategies();renderDetail();};
   row.addEventListener("click",e=>{if(!e.target.closest("button"))pick();});
   row.addEventListener("keydown",e=>{if((e.key==="Enter"||e.key===" ")&&e.target===row){e.preventDefault();pick();}});
   const name=el("div",undefined,"strategy-name");name.append(el("strong",s.params.name),el("small",modeNames[s.mode]));
   name.append(WorkspaceView.summaryNode(true));
   const actions=el("div",undefined,"row-actions");
   if(s.status==="archived"){
    actions.append(button("查看歷史",()=>{selected=s.id;render();document.querySelector('[data-tab="events"]').click();}),button("還原為暫停",()=>actionDialog("還原封存策略",`${s.params.name} 將回到策略清單並保持暫停。停止日期與歷史保留，請核對設定後再啟動。`,[{text:"確認還原",fn:()=>command("unarchive",{strategy_id:s.id,revision:s.revision})}])));
   }else{
    if(system){
     actions.append(button("異常說明",()=>showHelp("system")));
     if(["retry_wait","checking","connection_wait"].includes(system.state))actions.append(button("停止自動恢復",()=>safe(()=>command("recovery_takeover",{strategy_ids:[s.id]}))));
    }
    actions.append(button(s.mode==="live"?"只對帳":"對帳",()=>safe(()=>reconcile(s))));
    if(s.mode==="live"&&s.status==="paused"&&state.position_adjustment_supported)
     actions.append(button("部位調整",()=>openPositionAdjustment(s)));
    actions.append(button("編輯",()=>openStrategy(s)));
    if((p?.quantity??0)>0)actions.append(button("交接部位",()=>openInventoryHandoff(s)));
    actions.append(button("封存",()=>s.mode!=="live"&&(p?.quantity??0)>0?openSimulationExit(s):actionDialog("封存策略","僅無部位、無在途委託且已停止的策略可封存。正式持股可先交接給其他策略；歷史仍保留。",[{text:"確認封存",fn:()=>command("archive",{strategy_id:s.id})}])));
   }
   actions.append(button("複製",()=>safe(()=>copyStrategy(s))));
   if(s.mode==="live"&&s.status!=="archived"){
    actions.append(button("查單",()=>openOrderDiagnostics(s)));
    const latest=state.orders.filter(o=>o.strategy_id===s.id).at(-1);
    if(canRetry(s,latest))actions.append(button("重新送單",()=>beginRetryFlow(s,latest),"danger"));
   }
   const cells=[badge(system?"系統異常":stateNames[s.status],system?"bad":s.status==="active"?"":"neutral"),s.status==="archived"?"—":button(s.status==="active"?"停止":s.mode==="live"&&startNeedsRecovery(s,ownOrders)?"查核並啟動":"啟動",()=>s.status==="active"?stopStrategy(s):startStrategy(s),s.status==="active"?"secondary":"primary"),name,marketCell(s),number(s.params.start_price),`${p?.quantity??0} 股`,s.params.end_date,actions];
   if(liveGroup){
    const busy=GridProgress.working(liveGroup);
    cells[1]=button(busy?(liveGroup.stage==="checking"?"對帳中":"複查中"):"查看 AI 計畫",()=>safe(()=>GridAgent.resume(liveGroup.plan_id)));
    cells[1].disabled=busy;
   }
   for(const value of cells){const cell=el("td");if(value instanceof Node)cell.append(value);else cell.textContent=value;row.append(cell);}
   if(previous){if(cursor===previous)cursor=row;previous.replaceWith(row);}
  }
  if(row!==cursor)tbody.insertBefore(row,cursor);cursor=row.nextElementSibling;
  row.classList.toggle("active-selection",s.id===selected);row.setAttribute("aria-selected",String(s.id===selected));
  WorkspaceView.updateSummary(row.querySelector(".strategy-summary"),WorkspaceView.describeStrategy(s,state,Date.now(),!!backendError));
  const market=row.querySelector(".market-cell small"),q=state.quotes?.[s.id];
  WorkspaceView.setText(market,s.mode==="demo"?(q?`${number(q.price)} USD（離線）`:"離線行情"):marketText(state.market?.[s.params.symbol],s.params.symbol));
  existingRows.delete(s.id);
 }
 for(const row of existingRows.values())row.remove();
 wrap.hidden=!visible.length;wrap.scrollLeft=left;list.scrollTop=top;
 renderSettings();
}
function renderSettings(){
 const host=$("strategy-settings"),s=strategy(),top=host.scrollTop;
 if(!host.querySelector("h3")){host.append(el("h3","策略設定內容"));host.querySelector("h3").append(helpButton("settings"));}
 if(!s){if(!host.querySelector(".settings-empty"))host.append(el("p","選取上方策略查看設定。","help settings-empty"));host.querySelector(".settings-grid")?.remove();host.querySelector(".settings-note")?.remove();return;}
 host.querySelector(".settings-empty")?.remove();
 const p=s.params,pos=position(s.id),q=state.quotes[s.id];
 let grid=host.querySelector(".settings-grid");if(!grid){grid=el("dl",undefined,"settings-grid");host.append(grid);}
 const fields=[["結算方式（後續新單）",settlementLabel(p.currency)],["策略名稱",p.name],["監控商品",p.symbol],["策略方向",p.direction==="both"?"雙邊買賣":p.direction==="buy"?"單邊買進":"單邊賣出"],["執行模式",modeNames[s.mode]],["起始價位",number(p.start_price)],["網格基準",number(s.anchor)],["網格間距",`${number(p.gap)} ${p.gap_unit==="percent"?"%（起始價）":"USD"}`],["每筆股數",`${p.quantity} 股`],["庫存下限",`${p.min_inventory} 股`],["庫存上限",inventoryLimitLabel(p.max_inventory)],["目前部位",`${pos?.quantity??0} 股`],["最新行情",s.mode==="demo"?(q?`${number(q.price)} USD（離線）`:"尚未取得"):marketText(state.market?.[p.symbol],p.symbol)],["買價下界",number(p.lower_price)],["賣價上界",number(p.upper_price)],["單筆金額上限",limitLabel(p.max_order_value)],["每日買入上限",limitLabel(p.daily_buy_limit)]];
 fields.push(["啟動跨格",StartupView.setting(p)]);
 fields.push(["行情低於買價下界",p.pause_buys_below_lower?"不新增買單，回到範圍自動繼續":"只限制委託限價，允許較低成交價"]);
 if(grid.children.length!==fields.length*2)grid.replaceChildren(...fields.flatMap(([label])=>[el("dt",label),el("dd")]));
 fields.forEach(([label,value],i)=>{WorkspaceView.setText(grid.children[i*2],label);WorkspaceView.setText(grid.children[i*2+1],value);});
 let note=host.querySelector(".settings-note");if(!note){note=el("p",undefined,"settings-note");host.append(note);}
 WorkspaceView.setText(note,(s.reason||"設定僅供查閱；修改請按策略列的「編輯」。")+(q&&s.mode==="demo"?` 行情來源：${q.source} · ${timeLabel(q.source_time)}`:""));host.scrollTop=top;
}
function renderDetail(){
 if(!state)return;
 const s=strategy(),body=$("detail"),ownOrders=state.orders.filter(o=>o.strategy_id===s?.id),identity=JSON.stringify([s?.id,tab]);
 const relevant=["orders","fills","events"].includes(tab)?null:tab==="pnl"?[position(s?.id),state.report.version,reportSelection.get(s?.id)]:null;
 const key=JSON.stringify([identity,s?.params,s?.anchor,position(s?.id)?.quantity,position(s?.id)?.manual_count,relevant]);
 const focused=body._detailIdentity===identity&&body.contains(document.activeElement)&&document.activeElement.matches("input,select,textarea");
 if(body._detailKey!==key&&!focused){
  const top=body.scrollTop,left=body.scrollLeft;buildDetail();
  if(s)body.prepend(WorkspaceView.summaryNode());
  body._detailKey=key;body._detailIdentity=identity;body.scrollTop=top;body.scrollLeft=left;
 }
 if(s){
  if(["orders","fills","events"].includes(tab))refreshHistory(s,tab);
  if(tab==="fills"&&position(s.id)?.manual_count)refreshHistory(s,"adjustments");
  const summary=body.querySelector(":scope > .strategy-summary");if(summary)WorkspaceView.updateSummary(summary,WorkspaceView.describeStrategy(s,state,Date.now(),!!backendError));
  const chart=body.querySelector(".live-grid");if(chart)WorkspaceView.drawGrid(chart,WorkspaceView.gridModel(s.params,s.anchor,position(s.id)?.quantity??0),WorkspaceView.displayQuote(s,state),WorkspaceView.pendingOrders(s,state));
 }
}
function renderPlanDetail(body,s){
 const model=WorkspaceView.gridModel(s.params,s.anchor,position(s.id)?.quantity??0),chart=el("figure",undefined,"live-grid");
 body.append(chart);
 if(!model){body.append(el("p","網格參數需核對。","help"));return;}
 const summary=el("div",undefined,"summary-line");summary.append(el("span",`目前持股 ${model.inventory} 股`),el("span",`每筆 ${model.quantity} 股`),el("span",`固定價差 USD ${number(model.gap)}`));body.append(summary);
 body.append(table(["方向","觸發／限價","每筆股數","規劃後庫存"],model.rows.map(r=>[r.side==="buy"?"買進":"賣出",number(r.price),r.quantity,`${r.inventory} 股`])));
 body.append(el("p","規劃為預估，每側最多顯示100筆；每策略一次只持有一筆未結束網格委託，全部成交後才移動基準。","help"));
}
function buildDetail(){const s=strategy(),body=$("detail");body.replaceChildren();$("detail-title").textContent=s?s.params.name:"策略與帳本";$("detail-mode").textContent=s?modeNames[s.mode]:"尚未選取";if(!s){body.append(el("p","選擇左側策略開始查看","empty-small"));return;}const p=position(s.id),orders=state.orders.filter(o=>o.strategy_id===s.id);const tips=el("div",undefined,"detail-tips");tips.append(button("？ "+(tab==="pnl"?"成本與日期說明":"本頁使用說明"),()=>showHelp(tab==="pnl"?"pnl":tab==="events"?"reconcile":"details"),"ghost"));body.append(tips);if(tab==="plan"){renderPlanDetail(body,s);}
else if(tab==="orders"){
 if(s.mode==="live")body.append(button("查詢券商委託",()=>openOrderDiagnostics(s)));
 buildHistory(body,s,"orders");
}
else if(tab==="fills"){
 if(p?.manual_count){
  body.append(el("h3",`手動補登 · ${p.manual_count} 筆`));
  buildHistory(body,s,"adjustments");
  body.append(el("h3","網格委託成交"));
 }
 buildHistory(body,s,"fills");body.append(el("p","只呈現已確認成交。來源時間與接收時間分開顯示；金額以 USD 計算。","help"));
}
else if(tab==="pnl"){renderPnl(body,s,p);}
else{buildHistory(body,s,"events");}}
function historyTable(s,kind,rows){
 if(kind==="adjustments")return table(["成交時間（台灣）","方向","股數","成交價 USD","費用 USD","結算方式","外部單號","補登時間"],rows.flatMap(r=>r.trades.map(t=>[
  adjustmentTime(t.time),t.side==="buy"?"買進":"賣出",t.quantity,t.price,t.fee??"待核對",settlementLabel(t.settlement_currency),t.reference||"未填",timeLabel(r.time)
 ])));
 if(kind==="fills"){
  const simulated=s.mode==="demo"||s.mode==="paper";
  const prices=simulated?["委託限價","模擬成交價"]:[];
  return table(["時間與來源","方向",...prices,"股數","成交金額 USD","送單結算方式"],rows.map(f=>[
   f.time_quality==="received"?`來源 ${f.source_time||"未提供"}（時區／日期未確認）；接收 ${timeLabel(f.received_at)}`:timeLabel(f.time),
   f.side==="buy"?"買進":"賣出",
   ...(simulated?[number(f.limit_price),number(Number(f.value)/f.quantity,6)]:[]),
   f.quantity,number(f.value),settlementLabel(f.settlement_currency)
  ]));
 }
 if(kind==="events")return table(["時間","事件"],rows.map(e=>[timeLabel(e.time),e.message]));
 return table(["方向","限價","成交／委託","狀態與原因","原單號","送單結算方式","操作"],rows.map(o=>{
  const actions=el("div",undefined,"row-actions");
  actions.append(button("送單依據",()=>openOrderEvidence(o)));
  if(canRetry(s,o))actions.append(button("重新送單",()=>beginRetryFlow(s,o),"danger"));
  if(o.unknown&&s.mode==="live")actions.append(button("查核配對",()=>safe(()=>openRecovery([s.id],false))));
  if(o.filled&&terminal.has(o.status))actions.append(button("核對費用",()=>feeDialog(o)));
  return [o.side==="buy"?"買進":"賣出",number(o.price),`${o.filled} / ${o.quantity}`,`${stateNames[o.status]||o.status}${o.unknown?" · 待核對":""}${o.raw_status?" · "+o.raw_status:""}`,o.broker_org||"等待回報",settlementLabel(o.settlement_currency),actions];
 }));
}
function renderPnl(body,s,p){
 const saved=reportSelection.get(s.id)||{day:"",row:null,version:null};
 const controls=el("div",undefined,"summary-line"),input=el("input"),content=el("div");
 input.type="date";input.value=saved.day;input.setAttribute("aria-label","損益日期");
 input.addEventListener("change",()=>{saved.day=input.value;saved.row=null;reportSelection.set(s.id,saved);});
 function show(row){content.replaceChildren(table(["項目","數值"],[["目前設定結算方式",settlementLabel(row.current_settlement_currency)],["歷史成交結算方式",(row.historical_settlement_currencies||[]).map(settlementLabel).join("、")||"尚無成交"],["目前持股",`${row.quantity} 股`],["目前總成本 USD",number(row.cost)],["移動平均成本 USD",number(row.average_cost)],[saved.day?`${saved.day} 已實現 USD`:"累計已實現 USD",number(row.realized)],["成交時間狀態",row.time_complete===false?"日期歸屬待核對；成本依接收順序暫估，單日損益未知":"來源時間可確認"],["費用狀態",row.fees_complete?"已登錄（離線預設0，可核對）":"尚未完整，損益暫估"]]));}
 controls.append(input,button("查詢",()=>safe(async()=>{const report=await command("report",{day:input.value||null});Object.assign(saved,{day:input.value,row:report.rows.find(r=>r.strategy_id===s.id),version:report.summary_version});reportSelection.set(s.id,saved);show(saved.row);})),button("匯出 Excel",()=>{window.location.href="/api/export.xlsx"+(input.value?"?day="+encodeURIComponent(input.value):"");}));
 if(s.params.initial_inventory>0&&!p.opening_replaced)controls.append(button("核對期初成本",()=>openingDialog(s)));
 if(p.handoffs?.length){const history=el("section",undefined,"handoff-history");history.append(el("h3","部位承接來源（原成交與損益仍留來源策略）"),table(["來源","股數","確認當時成本 USD","交接時間"],p.handoffs.map(h=>[h.source_name,h.quantity,number(h.cost_at_confirmation),timeLabel(h.time)])));body.append(history);}
 body.append(controls,content);
 if(saved.day&&(!saved.row||saved.version!==state.report.version))content.append(el("p","日期已選取或帳本已更新，請按查詢取得該日報表。"));else show(saved.row||p);
 body.append(el("p","依美東成交日篩選已實現損益；持倉與成本為目前值。美元記帳，不含未實現損益與台幣換匯損益。","help"));
}
function openingDialog(s){const body=el("div"),amount=el("input"),reason=el("input");body.append(el("p",`請核對期初 ${s.params.initial_inventory} 股的總成本（USD），不是目前剩餘持股成本。更正以追加記錄保存並重算歷史。`));amount.type="number";amount.min="0";amount.step=".01";amount.setAttribute("aria-label","期初總成本 USD");reason.placeholder="成本來源／更正原因";reason.setAttribute("aria-label","成本來源");body.append(amount,reason);actionDialog("核對期初成本",body,[{text:"保存成本",cls:"primary",fn:()=>command("opening_cost",{strategy_id:s.id,amount:amount.value,reason:reason.value})}]);}
function feeDialog(order){const body=el("div");body.append(el("p","輸入此筆委託的累計實際美元費用；更正會追加記錄並重算，不會修改成交股數。"));const amount=el("input");amount.type="number";amount.min="0";amount.step=".01";amount.value="0";amount.setAttribute("aria-label","累計費用 USD");const reason=el("input");reason.placeholder="費用來源／更正原因";reason.setAttribute("aria-label","費用來源");body.append(amount,reason);actionDialog("核對費用",body,[{text:"保存費用",cls:"primary",fn:()=>command("fee",{order_id:order.id,amount:amount.value,reason:reason.value})}]);}
function renderEngineStatus(){
 const failed=!!(backendError||state?.fault);
 $("connection").textContent=backendError?"引擎無回應":state?.fault?"引擎需檢查":state?"引擎已準備":"引擎準備中";
 $("connection").className="pill"+(failed?" bad":"");
 const badge=$("market-clock"),detail=$("clock-detail");
 const label=failed?null:WorkspaceView.clockLabel(state?.market_clock);
 badge.hidden=detail.hidden=!label;
 if(label){
  badge.className="pill "+label.tone;
  WorkspaceView.setText(badge,label.short);
  badge.title=label.detail;
  WorkspaceView.setText(detail,label.detail);
 }
}
function render(){if(typeof loadLayout==="function")loadLayout(state.ui_preferences);const live=state.strategies.filter(s=>s.status!=="archived");$("metric-active").textContent=live.filter(s=>s.status==="active").length;$("metric-orders").textContent=state.orders.filter(o=>!terminal.has(o.status)||o.unknown).length;$("metric-holdings").textContent=state.report.rows.reduce((v,r)=>v+r.quantity,0);renderWorkbenchUX();renderNotice();renderEngineStatus();$("freshness").textContent="最近更新 "+timeLabel(state.updated_at);const visible=visibleStrategies();if(!visible.some(s=>s.id===selected))selected=visible[0]?.id||null;renderStrategies();renderDetail();renderAccounts();renderEditorMarket();}
async function refresh(){if(pollBusy||closed)return;pollBusy=true;try{state=await request("/api/state");backendError="";render();}catch(e){backendError=e.message;renderEngineStatus();renderNotice();if(state){renderStrategies();renderDetail();renderEditorMarket();}}finally{pollBusy=false;}}
const HELP={
 lab:["美股網格實驗室",["按「實驗室」，完成 SuperPy 登入並選定帳戶後會自動開啟研究紀錄。點選一筆回看，或按「新增研究」輸入美股代號。可在「實驗設定」切換教學樣本、合成情境或 CSV。自動回看至少需要 15 筆日線。","結果上方的「網格適合度」以估計日和本次設定為準。按「分數怎麼算」看逐步計算和參考資料。分數不代表未來勝率。六個分頁下方另有明細和方法。按「研究紀錄」搜尋手動或 Agent 的實驗，切回來會保留編輯中的設定。","在研究結果右上角按「帶回工作台建草稿」，核對起始價、固定價差與區間後，按「在工作台開啟草稿」。請確認執行模式、每筆股數、幣別與停止日。帶回時不會修改原網格、啟動監控或送單。","從「持股與股數」可固定每次股數或唯讀帶入既有網格。可以先在 AI 點亮「網格實驗室」，研究前再登入並選定帳戶。研究既有網格還需要查看網格與股數。帶入多組網格時，預覽會顯示「檢視格線與整併」，請核對交接方向。沒有新格線入選時，仍可請 Agent 單獨預覽整併，保留接管方原設定。","按「啟動試算與逐筆回放」，可帶入網格、比較保留與重設錨點、核對同日全成的盤中紀錄。回放與日線研究分開，不會改帳。"]],
 agent:["AI 連線與操作權限",["按 AI，選好模式，點亮需要的權限方塊，按「啟動 MCP」並把連線指引貼給本機 Agent。可先連線，等需要帳戶時再登入。首次選定帳戶後沿用原權限與剩餘時間，先前被擋下的操作不會自動執行。","選「檢查權限」可按任務查看還缺哪些權限。「查看缺項」只會帶到第一個缺少的選項，請自行勾選。登入與選帳要另行完成。","六個方塊可複選，再按一次就關閉。整理網格可選「查看網格」、「網格實驗室」及「部位交接與整併」。要修改設定再開「網格與草稿」。「連動」表示交接也要用到這些查詢。顯示「部分」時可展開微調。過往研究另選，啟動監控有獨立開關。","未送審的預覽會顯示剩餘秒數，多份時顯示最早到期的一份。送審後，本人審閱不倒數，仍需有效授權。券商查核若需要等待，請 Agent 用原預覽編號查回結果，避免重送。送審後 Agent 先回報並暫停，不輪詢。審閱不倒數，可按「稍後處理」，再從 AI 入口開啟原單。核准或拒絕後請告訴 Agent，讓它查原計畫、核對結果。關閉 MCP、換帳或連線授權到期後須重新核對。只完成備份時會說明未交接部位。結果未確認時請核對帳本，勿重送。","先在對話答覆待釐清的問題，再從獨立視窗核對總計畫，一次核准所有列出的變更。新增的提案需更新後才會納入。正式監控會核對全批庫存、委託和成交。有差異時請處理後重新查核。全部相符後由本人最後確認，工作台會再查一次，通過才一起啟動。","關閉個別功能會拒絕後續操作。關閉 MCP 不會停止監控、撤單或平倉。要停止交易請回策略清單操作。","上方進度列會顯示對帳、待最終確認及啟動前複查。切到別的視窗時會嘗試閃動工作列按鈕一次。完成目前的輸入後，可從進度列回到同一份計畫。"]],
 adjustment:["手動買賣後如何調整",["手動賣出後，只想讓網格股數符合庫存，按「部位調整」，看過前後股數後按「確認減少」。這不會新增成交或改變已實現損益。","如果要記入買進成本或賣出損益，改按「補登買賣明細」。同一筆賣出只處理一次。","同商品若有原委託成交待核對，先按「只對帳」，避免把原單成交重複補登。","兩種調整都不會送單，完成後策略保持暫停。要恢復監控，請先按「只對帳」。","券商未列出持股時，先核對外部成交，另向券商確認全數賣出且持股為零。勾選後按「重新核對並歸零」。同商品仍有其他分配或在途委託、查詢失敗或資料變動時，請先釐清。"]],
 system:["系統異常與自動恢復",["「系統異常」表示程式處理發生錯誤，例如記憶體不足；它與庫存差異或券商拒單分開顯示。先看策略列的原因與下一次查核時間。","可恢復異常會暫停該策略，沿用原帳戶與剩餘額度查核委託及庫存，通過後恢復原監控，不重送既有委託。自動查核採指數退避：1、2、4、8秒起，最高每300秒一次，無重試次數上限；畫面顯示實際已開始的重試次數。","可按「停止自動恢復」接手；開啟對帳、查單、編輯或停止也會取消背景恢復。只看異常說明不會取消。人工接手只取消排程、保留次數；自動或手動恢復監控成功後停止重試並歸零，日誌保留故障識別、每次結果及恢復前累計次數。","未知委託仍須先查原單；先排除系統原因，再對帳及啟動。登出或重啟不延續自動恢復授權；舊紀錄未保存類型時顯示原因未記錄，不猜測拒單或記憶體不足。"]],
 orderLimit:["送單筆數限制",["這是進階選用的本程式實單額度；留空不啟用。所有正式策略共用，買單與賣單每次進入送單流程各計1筆。查詢、撤單、離線與行情模擬不計。","確認新單未送出會退回這一筆。送出後被拒、結果未明或之後撤銷仍會占用筆數。重新送出新委託另計1筆。買1筆再賣1筆，共2筆。","填20並啟用，表示從現在起最多再嘗試20筆；重新設定會將剩餘額度改為20，不是加在原本剩餘額度上。這不是每日自動重置的限制。","用完後，下一次觸發新單的策略會暫停，已送出的委託仍會追蹤，不會自動撤單或平倉。可調整或清空額度後重新確認並啟動暫停策略；設定不會自動啟動策略。","已選用的金額上限與持股限制分別生效。程式重啟後不沿用實單授權，需重新確認。"]],
 overview:["工作台怎麼用",["啟動時，進度視窗會出現在前方。若切到其他視窗，可再次雙擊相同入口帶回進度視窗。亮光由左往右移動的步驟正在執行，打勾的步驟已完成。首次開啟舊帳本會自動建立索引。「啟動詳情」顯示目前進度及逾時的步驟，引擎載入後可隱藏視窗。","清單載入前可先選模式和明細分頁。「全部啟動監控」和「需處理」的查看按鈕會在清單載入後開放。頂端「引擎已準備」表示工作台引擎可以回應；券商登入與帳戶連線另看右側標示。「引擎需檢查」請看錯誤提示；「引擎無回應」時目前操作結果仍須核對。","按「新增網格」自行選擇模式，可用逐步精靈完成參數與預覽，再另行啟動。所有策略都需要另按啟動，儲存不會執行交易。","桌面左側是策略與設定，右側用分頁查看規劃、委託、成交、成本與事件。窄畫面用「策略與設定／規劃與紀錄」切換。主畫面固定，長資料在區塊內捲動。","「更多功能 → 離線行情」開啟測試小視窗；上方「功能說明」可閱讀完整手冊，各區「？」可連到對應主題。關閉後回到原工作台。","關閉瀏覽器不會停止後端。離開前請停止策略，或用「結束程式」選擇未成交單的處理方式。"]],
 strategies:["策略監控與停止",["「條件監控」列出下一次買賣價位與股數，尚未觸發時持續監看，不代表已送出委託。從全部啟動進入登入後，選帳完成會接續顯示準備與查核進度，等待時不必重複啟動；關閉後不會在稍後自動接續或確認啟動。","點選策略列可查看該策略的設定與紀錄；切換分頁或查看說明不會啟停策略。","啟動後等待新行情。停止只禁止新單；每次停止時可選保留委託或撤銷本策略的未成交單，不會賣掉已成交持股。","撤單若未送出，原委託仍可能成交，請先查單。部分成交後撤單會保留實際部位並暫停。先核對剩餘持股，再重新啟動；不自動補足原委託。","正式策略封存前需無部位、無在途單並停止；可先交接剩餘部位。模擬持股可確認結束模擬並封存；已封存策略由清單狀態篩選找回；停止、編輯或對帳前需先還原為暫停，舊視窗的操作不會改變封存狀態。","啟動時先看跨格試算。先讀套用補格上限後的股數與限價合計，展開再核對已觸價格數。如果首筆有效行情出現未預見的多格、方向反轉或超過確認股數，正式策略會在送出前暫停。按「核對跨格試算」查看，再由本人確認。"]],
 settings:["策略設定內容",["這裡是所選策略的唯讀摘要。修改請按策略列的「編輯」；需先停止策略並處理在途委託。","網格基準在委託全部成交後推進；起始價是建立策略的參數，兩者可能不同。","最新行情是上次取得的資料，來源時間列在下方；顯示數字不代表資料仍即時有效。","預覽會比較保留錨點與重設為起始價的差異。最近格線只供比較。啟動時可逐格補齊、限制本段補格數，或等行情重新穿越。"]],
 details:["規劃、委託與成交",["規劃：顯示從目前基準推算的價格與股數，不代表已送出這些委託。每策略同時最多一筆未結束網格單。","委託：查看原單號、狀態及累計成交。「本機未送出」表示該筆未交給券商。方法返回或券商受理不等於成交，結果未明時請對帳，不要重送。","成交頁只列已確認成交。離線展示與行情模擬會並列委託限價和每股模擬成交價。成本和損益按當次成交價計算。整筆成交後，基準移到該格限價，等下次查價再判斷下一格。"]],
 modes:["三種模式的差別",["離線展示：完全本機，使用「離線行情」演練，可在任何時間測試；精靈不要求登入或行情。","行情模擬：需要正式唯讀登入取得行情，但委託在本機撮合；只在正常盤執行。可先在未登入時設定與預覽，儲存時再登入選帳。這不是券商提供的美股模擬環境。","正式交易：登入選帳後，核對帳戶並明確啟用實單，再對帳與啟動正式策略。額外預算及筆數在進階選填。斷線暫停新單，同帳戶重連查核一致後恢復原監控；登出或程式重啟仍須重新啟用。"]],
 gap:["網格間距與觸發",["固定金額：例如起始100、間距2，下一買點98、下一賣點102。全部成交後才推進基準。","百分比：以起始價換算一次固定價差，不是每次複利重算。例如起始200、間距1%即固定2美元。","只有真實成交數量會改變本地持股。規劃表只是預估，部分成交時仍先追蹤同一筆委託。","行情不變也可能連續觸價。預覽可看格數、股數、限價合計和可能持股。限制啟動補格數時，行情仍在觸價區，停止、重開或只放寬持股限制都會保留已用格數。確認未送出或委託終止且零成交，會退回預留格數。若取消或到期後才收到成交訊息，策略會暫停。即使價格已回穿或選擇逐格補齊，也要等成交明細到齊再對帳。"]],
 inventory:["期初部位與庫存界線",["只支援現股多頭與整數股。最少保留與最多股數放在進階選用；有設定時，期初股數必須在界線內。","期初股數需自行核對來源，不能把舊設定或別的策略持股直接當作本策略庫存。","成本請填這批期初股票的美元總成本，不是每股均價。未知留空，系統不當成0；之後可在成本頁追加核對。部位交接可移交給空網格、合併獨立部位或更正重複期初。交接時若收到原委託成交通知，請先按「只對帳」，核對後再交接。","合併會加總股數與成本，保留接管網格設定和錨點，已實現損益各自保留。交接查核會接手兩邊的背景恢復，完成後仍需另行核對與啟動。"]],
 limits:["選用金額上限與停止日期",["單筆金額上限與每日買入上限位於進階設定，留空不啟用；既有設定繼續生效。上限以USD計算，不含後續補登的費用；股數另受此策略最多持股數約束。","每日買入按美東成交日計算。停止日期沿用台灣時間，含當日；到期只停新單，未成交委託仍可能存在。","選用的帳戶預算只涵蓋本程式管理的委託，不能當成券商帳戶可用資金。"]],
 pnl:["成本與損益怎麼看",["移動加權平均：買入成交及買入費用加入成本，賣出依當時均價扣除成本；賣出費用扣減已實現損益。","選日期只篩選該美東日的已實現損益與買賣金額；持股、總成本及均價始終是目前值。選好日期後按「查詢」。","費用可在委託頁追加核對；離線／行情模擬預設0。期初成本未知或費用不完整時，不要把暫估值當成最終淨損益。","目前以USD記帳，不含未實現損益、TWD換匯損益、股利或拆股。"]],
 reconcile:["對帳與重新啟動",["正式策略首次可按「查核並啟動」。只想核對帳本時按「只對帳」，完成後可從「啟動這組策略」接續。","看到「原委託成交明細仍待核對」時，請按「查單」比對成交股數、逐筆成交價和委託號碼。若已通知全部成交，請等明細到齊再按「重新查核」。若部分成交後撤單成功，只需核對已成交的股數。查單不會重送或補登入帳。同帳戶同商品的其他策略也要等明細核對後再啟動。","同標的持股摘要會列出券商持股、未封存策略的已分配合計與個別部位。建議配對請逐筆選擇，確認時會重查帳本與券商資料。","原因空白的正式拒單會按原始序號補查券商當日委託。已保存的查核可在「查單」查看本機快照。目前只有 4001「交易時間已結束」且確認正常盤已重新開放、零成交與庫存一致時，才恢復原監控。仍休市時於下一次正常開盤再查核一次。原單須屬於本輪監控，恢復後首筆送單須等待具有可確認來源時間的新行情。若券商會話中斷或相關回報變更，請重新對帳。","有未知委託或來源資料不足時保留暫停；不要以重新送單試探結果。封存策略請先還原，封存前已開啟的確認不能直接套用。模擬帳本一致不等於正式券商對帳通過。","待最終確認時先核對跨格試算。沒有有效行情會標示待估。若已暫停請本人確認，會列出上次觸發的方向與股數，舊行情不會用來送單。"]],
 backup:["備份與還原",["先備份，再調整啟動補格設定。儲存非預設的啟動補格設定，或記錄已用格數、等待重新穿越、待本人核對等保護狀態，會將帳本升至第 8 版。v0.1.21 無法開啟，改回預設值也不會降版。","「更多功能」會列出帳本版本、最近通過檢查的備份時間與檔名。升級後另做備份時，也會列出升級前已驗證的備份。若檔案已移走、大小或修改時間有變，清單就不再顯示。較早建立、沒有驗證紀錄的檔案請到 runtime 的 backups 資料夾確認。","使用 restore.py 還原到尚不存在的新目錄。工具會先檢查網格帳本格式與完整性。若欄位數量或順序不符，會在建立目錄前停止，請改選完整備份。退回 v0.1.21 需使用升級前的備份。詳細步驟見 README。","備份會保留當時已收到、仍待核對的原單成交訊息。還原後請再核對券商委託、成交與持股。運作中不要自行刪除-wal／-shm檔案。"]],
 import:["策略匯入與匯出",["勾選單筆或多筆策略匯出JSON。只攜帶參數，不帶庫存、成本、帳戶、委託、成交或實單授權。","匯入先預覽並勾選，確認後建立為暫停策略；不覆寫現有策略。同一檔案重複匯入會略過已建立項目。","支援新版策略檔與舊版陣列。舊格式轉為離線展示；新檔保留模式，行情模擬與正式策略須登入選帳並查核商品。","非預設的啟動跨格設定會用版本 3 匯出。檔案只攜帶設定，不含當次補格進度、核准結果或待確認狀態。"]],
 quote:["離線行情演練",["僅影響離線展示策略，不登入或送出券商委託。商品需與策略一致，並先啟動策略。","「單次最多成交股數」留空可全數成交，填 0 只掛單，填 3 則每筆委託在這次行情最多成交 3 股。即使這次剛好補足剩餘股數，也要等下次送入行情才會判斷下一格。","以基準 100、間距 5 為例，第一次送入 90，只買第一格，限價 95、模擬成交價 90。再送入 91 不買，之後送入 89 才買第二格，限價 90、模擬成交價 89。關閉行情視窗不會停止策略。"]]
};
function showHelp(key){
 const [title,paragraphs]=HELP[key]||HELP.overview;
 $("help-title").textContent=title;$("help-body").replaceChildren();
 const list=el("ol");for(const text of paragraphs)list.append(el("li",text));$("help-body").append(list);
 if(typeof openManual==="function")$("help-body").append(button("在完整說明閱讀此主題",()=>{$("help-dialog").close();openManual(key);},"manual-link"));
 if(!$("help-dialog").open)$("help-dialog").showModal();
}
function helpButton(key){const b=button("?",()=>showHelp(key),"help-trigger");b.setAttribute("aria-label",HELP[key][0]+"說明");b.title=HELP[key][0];return b;}
function setupHelp(){
 document.querySelectorAll("[data-help]").forEach(b=>b.addEventListener("click",()=>showHelp(b.dataset.help)));
 for(const [selector,key]of [[".strategies-panel h2","strategies"],[".detail-panel h2","details"],["#quote-title","quote"],["#strategy-form-title","settings"]])document.querySelector(selector).after(helpButton(key));
 for(const [id,key]of [["backup","backup"],["import-open","import"]])$(id).after(helpButton(key));
 for(const [name,key]of [["mode","modes"],["gap","gap"],["initial_inventory","inventory"],["initial_cost","inventory"],["max_order_value","limits"],["end_date","limits"]]){
  const input=$("strategy-form").elements.namedItem(name),label=input.closest("label"),title=el("span",undefined,"label-title");
  title.append(label.firstChild,helpButton(key));label.prepend(title);
 }
}
$("quote-open").addEventListener("click",()=>$("quote-dialog").showModal());
document.querySelectorAll("[data-workspace]").forEach(b=>b.addEventListener("click",()=>{
 document.querySelector(".workspace").dataset.view=b.dataset.workspace;
 document.querySelectorAll("[data-workspace]").forEach(t=>t.classList.toggle("selected",t===b));
}));
setupHelp();
document.querySelectorAll("[data-close]").forEach(b=>b.addEventListener("click",()=>$(b.dataset.close).close()));
document.querySelectorAll("[data-tab]").forEach(b=>b.addEventListener("click",()=>{tab=b.dataset.tab;document.querySelectorAll("[data-tab]").forEach(t=>t.classList.toggle("selected",t===b));renderDetail();}));
$("new-strategy").addEventListener("click",()=>openStrategy());
$("strategy-form").addEventListener("submit",e=>{e.preventDefault();saveEditor();});
$("preview").addEventListener("click",()=>safe(previewEditor,"strategy-error"));
$("empty-create").addEventListener("click",()=>openStrategy());
$("quote-form").addEventListener("submit",e=>{e.preventDefault();const f=e.currentTarget;safe(async()=>{await command("quote",{symbol:f.elements.symbol.value,price:f.elements.price.value,fill_limit:f.elements.fill_limit.value===""?null:Number(f.elements.fill_limit.value)});await refresh();toast("離線行情已送入");});});
let backupBusy=false;
async function backupLedger(){
 if(backupBusy)return;
 backupBusy=true;
 try{
  const r=await command("backup");
  toast("已建立並驗證備份："+r.file);
  await refresh();
 }finally{backupBusy=false;}
}
$("backup").addEventListener("click",()=>safe(backupLedger));
$("login-open").addEventListener("click",()=>{renderConnection();$("login-dialog").showModal();});
$("login-form").addEventListener("submit",e=>{e.preventDefault();if(loginPending)return;const f=e.currentTarget,payload={person_id:f.elements.person_id.value,password:f.elements.password.value,confirm_production:f.elements.confirm_production.checked};f.elements.password.value="";f.elements.person_id.value="";loginPending=true;$("login-error").textContent="";renderConnection();safe(async()=>{try{await command("login",payload);await refresh();await pollDiagnostics();}finally{payload.password="";payload.person_id="";loginPending=false;renderConnection();}},"login-error");});
$("reconnect").addEventListener("click",()=>safe(async()=>{
 await command("reconnect");await pollDiagnostics();
 if(startIntent?.lab){$("login-dialog").close();await continueStartFlow();}
},"login-error"));
$("live-open").addEventListener("click",()=>{cancelStartFlow();openLiveSettings();});
$("live-form").addEventListener("submit",e=>{e.preventDefault();const f=e.currentTarget,b=f.querySelector("button[type=submit]");if(b.disabled)return;b.disabled=true;safe(async()=>{try{if(startIntent?.agentRequest)await GridProgress.settings("settings_submitted");await command("live_control",{enable:true,confirm:f.elements.confirm.checked,daily_buy_limit:f.elements.daily_buy_limit.value||null,max_orders:f.elements.max_orders.value===""?null:Number(f.elements.max_orders.value),report_timezone:f.elements.report_timezone.value||null});$("live-dialog").close();await refresh();toast("實單設定已完成");await continueStartFlow();}finally{b.disabled=false;}},"live-error");});
$("live-disable").addEventListener("click",()=>safe(async()=>{await command("live_control",{enable:false});$("live-dialog").close();await refresh();},"live-error"));
$("logout").addEventListener("click",()=>{$("login-dialog").close();actionDialog("登出帳戶","會先停止相關策略的新單。保留未成交單時，登出後券商仍可能成交；選撤單則須確認結果後才能登出。",[{text:"保留委託並登出",fn:()=>command("logout",{cancel:false})},{text:"撤銷本機委託後登出",cls:"danger",fn:()=>command("logout",{cancel:true})}]);});
function requestWorkbenchExit(){
 if(shutdownPending||$("action-dialog").dataset.busy==="true")return;
 if(closed)return;
 if(shutdownId||state?.shutdown_progress){
  const progress=state?.shutdown_progress;
  if(!shutdownId&&progress){shutdownId=progress.id;shutdownCancel=progress.cancel;shutdownAccepted=true;}
  void shutdown(shutdownCancel);return;
 }
 if(typeof closeShowcase==="function")closeShowcase();
 if(typeof manualPage!=="undefined"&&manualPage.open)manualPage.close();
 const finish=async cancel=>{
  if(typeof flushEditorDraft==="function"){
   const saved=await Promise.race([flushEditorDraft().then(()=>true,()=>false),new Promise(resolve=>setTimeout(()=>resolve(false),500))]);
   if(!saved)shutdownDraftNote="草稿保存尚未確認。";
  }
  void shutdown(cancel);
 };
 actionDialog("要繼續使用，還是結束程式？","結束前會嘗試保存目前草稿、停止監控、登出券商並保存帳本；草稿保存失敗時，未保存的輸入可能遺失。持股不會平倉。未確認的委託仍須至券商查核。",[{text:"繼續使用",cls:"primary",fn:async()=>{}},{text:"保留委託並結束",fn:()=>finish(false)},{text:"嘗試撤單後結束",cls:"danger",fn:()=>finish(true)}]);
}
window.requestDesktopClose=requestWorkbenchExit;
window.completeDesktopShutdown=orders=>{
 closed=true;shutdownPending=false;document.querySelectorAll("dialog[open]").forEach(d=>d.close());$("shutdown-screen").hidden=false;showShutdownOrders(orders);
 document.querySelector(".shutdown-symbol").textContent="✓";$("shutdown-title").textContent="程式已結束，仍有委託需查核";$("shutdown-message").textContent="券商已登出，背景與帳本已完成收尾。請先記下下方委託，再關閉視窗。";$("shutdown-detail").textContent="程式結束不代表委託已撤銷；請至券商確認。";$("shutdown-back").hidden=true;
 const close=button("我已記下待查核委託，關閉視窗",()=>window.gridDesktop?window.gridDesktop.closeCompletedWindow():window.pywebview.api.close_completed_window(),"primary");close.id="desktop-final-close";if(!$("desktop-final-close"))$("shutdown-orders").after(close);
};
$("shutdown-open").addEventListener("click",requestWorkbenchExit);
$("shutdown-back").addEventListener("click",()=>{$("shutdown-screen").hidden=true;closed=false;refresh();});
window.addEventListener("DOMContentLoaded",()=>safe(async()=>{try{const session=await request("/api/session");token=session.token;shutdownInstance=session.instance;shutdownForceSupported=session.force_shutdown_supported===true;await refresh();await pollDiagnostics();startWorkbenchPolling();}catch(e){backendError=e.message;renderEngineStatus();throw e;}}));

function renderAccounts(){
 const selector=$("account-selector"),accounts=state?.accounts||[],key=JSON.stringify(accounts);
 if(selector.dataset.accounts===key)return;selector.dataset.accounts=key;selector.replaceChildren();
 for(const a of accounts)selector.append(button(`${a.broker_id} · ${a.account} · ${a.account_flag}`,async()=>{if(selectionPending)return;selectionPending=true;const continuingStart=!!(startIntent||recoveryIntent);$("login-error").textContent="";renderConnection();try{await command("select_account",{account:a.account,broker_id:a.broker_id});await refresh();await pollDiagnostics();$("login-dialog").close();toast("正式帳戶已選定；實單需另行啟用");await continueStartFlow();if(!continuingStart)await offerResumeAfterLogin();}catch(e){$("login-error").textContent=e.message;}finally{selectionPending=false;renderConnection();}},"primary"));
}
function renderConnection(){
 const c=diagnostics?.connection||{},phase=c.phase||"logged_out",connected=phase==="connected"&&diagnostics?.actor_alive;
 const titles={logged_out:"券商未登入",logging_in:"正式登入中",login_failed:"登入失敗",select_account:"登入成功・待選帳",selecting_account:"帳戶初始化中",connected:"正式帳戶已連線",disconnected:"券商已斷線",reconnect_wait:"斷線・等待重連",reconnecting:"正在重連",reconnect_exhausted:"重連待處理",logging_out:"正在登出",logout_failed:"登出未完成"};
 $("broker-connection").textContent=diagnostics&&!diagnostics.actor_alive?"交易服務已停止":titles[phase]||phase;
 $("broker-connection").className="pill "+(connected?"":phase==="logged_out"?"neutral":"bad");
 $("broker-connection").title=c.message||titles[phase]||phase;
 $("account").textContent=c.selected?`${c.selected.broker_id} · ${c.selected.account}`:"未選帳戶";
 $("live-open").textContent=state?.live_available&&connected?"實單已啟用":"實單設定";
 $("live-open").classList.toggle("armed",!!state?.live_available&&connected);
 const wait=c.retry_at?` · 第 ${c.attempt+1} 次重連於 ${Math.max(0,Math.ceil(c.retry_at-Date.now()/1000))} 秒後`:"";
 $("login-stage").textContent=(c.message||titles[phase]||phase)+wait;
 const accountPhase=["select_account","selecting_account"].includes(phase),sessionPhase=!accountPhase&&!["logged_out","login_failed","logging_in"].includes(phase);
 $("login-form").hidden=accountPhase||sessionPhase;$("account-step").hidden=!accountPhase;$("connected-step").hidden=!sessionPhase;
 $("account-agent-note").hidden=!state?.agent?.awaiting_account;
 const loginBusy=loginPending||phase==="logging_in",loginForm=$("login-form");
 loginForm.querySelectorAll("input,button[type=submit]").forEach(control=>{control.disabled=loginBusy;});
 loginForm.setAttribute("aria-busy",String(loginBusy));
 loginForm.querySelector("button").textContent=loginBusy?"登入中…":"登入凱基";
 $("connected-account").textContent=c.selected?`${c.selected.broker_id} · ${c.selected.account}`:"會話尚未選帳，請查看連線狀態";
 $("login-phase-title").textContent=accountPhase?"登入成功 → 選擇帳戶":sessionPhase?"連線狀態與 SDK 輸出":"登入即時輸出";
 for(const [id,active]of [["step-login",!accountPhase&&!sessionPhase],["step-account",accountPhase],["step-ready",sessionPhase]])$(id).classList.toggle("current",active);
 $("account-selector").querySelectorAll("button").forEach(b=>b.disabled=selectionPending||phase==="selecting_account");
 $("reconnect").disabled=["logged_out","login_failed","logging_in","logging_out","logout_failed","selecting_account","reconnecting"].includes(phase);
 $("logout").disabled=["logged_out","logging_in","logging_out"].includes(phase);
 renderNotice();
}
async function pollDiagnostics(){
 if(diagnosticBusy||closed||shutdownPending)return;diagnosticBusy=true;
 try{diagnostics=await request("/api/diagnostics");const output=$("sdk-output"),content=diagnostics.lines.map(l=>`${new Date(l.time).toLocaleTimeString("zh-TW",{hour12:false})}  ${l.message}`).join("\n")||"等待登入輸出…";if(output.textContent!==content){const bottom=output.scrollTop+output.clientHeight>=output.scrollHeight-30;output.textContent=content;if(bottom)output.scrollTop=output.scrollHeight;}renderConnection();}catch{ $("broker-connection").textContent="券商狀態未知（引擎無回應）";$("broker-connection").className="pill bad"; }finally{diagnosticBusy=false;}
}
function renderShutdownProgress(progress){
 if(!progress||shutdownForcePending)return;
 const stages={accepted:"正在等待背景接手",stopping:"正在停止策略",cancelling:"正在處理已選擇的撤單",market_cleanup:"正在停止行情訂閱",logging_out:"等待券商登出確認",cleanup:"券商已登出，正在保存帳本並結束背景"};
 const operations={"USData.get_snapshots":"行情快照","SubOrder.create_order":"送單","SubOrder.cancel_order":"撤單","SubOrder.get_trades":"委託查詢",logout:"券商登出"};
 const operation=operations[progress.sdk_operation]||progress.sdk_operation;
 const stage=progress.phase==="accepted"&&operation?"等待既有券商作業回覆（"+operation+"）":stages[progress.phase];
 const seconds=Math.max(0,Math.floor((Date.now()-Date.parse(progress.since))/1000));
 if(stage)$("shutdown-message").textContent=seconds>=15?stage+" · 已等候 "+seconds+" 秒":stage;
 $("shutdown-detail").textContent="已停止受理新交易。"+(progress.cancel?"嘗試撤單":"保留委託")+" · 關閉編號 "+progress.id+"。"+shutdownDraftNote;
 $("shutdown-force").hidden=!(shutdownForceSupported&&progress.force_available);
}

$("shutdown-force").addEventListener("click",()=>{
 if(shutdownForcePending)return;
 actionDialog("確認強制關閉","強制關閉會立即停止本機工作台。券商登出、在途委託及最新帳本寫入可能仍待查核。請先在券商端核對委託，重新開啟後完成對帳。",[
  {text:"繼續等待",fn:async()=>{}},
  {text:"確認強制關閉",cls:"danger",fn:async()=>{
   shutdownForcePending=true;
   try{
    await request("/api/shutdown/force",{method:"POST",signal:AbortSignal.timeout(4000),body:JSON.stringify({confirm:true,instance:shutdownInstance})});
    closed=true;
    $("shutdown-force").hidden=true;
    $("shutdown-back").hidden=true;
    $("shutdown-title").textContent="已要求強制關閉";
    $("shutdown-message").textContent="本機工作台即將停止";
    $("shutdown-detail").textContent="券商登出、委託及帳本收尾仍需查核。";
   }catch(error){shutdownForcePending=false;throw error;}
  }}
 ]);
});

async function shutdown(cancel){
 if(shutdownPending||shutdownForcePending)return;
 shutdownPending=true;
 document.querySelectorAll("dialog[open]").forEach(dialog=>dialog.close());
 $("shutdown-screen").hidden=false;
 $("shutdown-back").hidden=true;
 $("shutdown-force").hidden=true;
 document.querySelector(".shutdown-symbol").textContent="…";
 $("shutdown-title").textContent="正在結束程式";
 $("shutdown-message").textContent="正在確認關閉指令…";
 $("shutdown-detail").textContent=shutdownDraftNote||"請保留此視窗直到收到結果。";
 showShutdownOrders([]);
 try{
  if(!shutdownId){shutdownId=crypto.randomUUID();shutdownCancel=cancel;}
  if(!shutdownAccepted){
   const ack=await request("/api/commands/shutdown",{method:"POST",signal:AbortSignal.timeout(4000),body:JSON.stringify({request_id:shutdownId,payload:{cancel:shutdownCancel}})});
   shutdownId=ack.command_id;
   shutdownAccepted=true;
   renderShutdownProgress(ack.shutdown_progress);
  }
  const deadline=Date.now()+90000;
  let result;
  while(Date.now()<deadline&&!shutdownForcePending){
   const receipt=await request("/api/commands/"+shutdownId,{signal:AbortSignal.timeout(4000)});
   renderShutdownProgress(receipt.shutdown_progress);
   if(receipt.status==="error")throw Error(receipt.message);
   if(receipt.status==="done"){result=receipt.result;break;}
   await new Promise(resolve=>setTimeout(resolve,350));
  }
  if(shutdownForcePending)return;
  if(!result)throw Error("關閉仍在處理，請查看同一筆操作的進度。");
  showShutdownOrders(result.unresolved_orders||[]);
  if(!result.shutdown||!result.logout_confirmed)throw Error("尚未取得登出與結束確認");
  closed=true;
  $("shutdown-force").hidden=true;
  $("shutdown-message").textContent="已確認登出，等待後端結束…";
  if(window.__GRID_DESKTOP__){$("shutdown-detail").textContent="桌面視窗會在確認背景收尾後關閉；未確認委託會保留在結果畫面。";return;}
  for(let i=0;i<20;i++){await new Promise(r=>setTimeout(r,500));try{await fetch("/api/session",{signal:AbortSignal.timeout(1500)});}catch(e){if(e.name==="TimeoutError")continue;$("shutdown-message").textContent="網頁服務已停止，等待背景程序釋放環境鎖…";await new Promise(r=>setTimeout(r,3500));document.querySelector(".shutdown-symbol").textContent="✓";$("shutdown-title").textContent="程式已結束";$("shutdown-message").textContent="可以關閉視窗";$("shutdown-detail").textContent="券商已登出，帳本與稽核紀錄已保存。下方未確認委託請另至券商查核；仍有效的委託可能繼續成交。";return;}}
  throw Error("已確認登出，但尚未確認後端結束，請查看執行視窗。");
 }catch(e){
  if(shutdownForcePending)return;
  document.querySelector(".shutdown-symbol").textContent="!";
  $("shutdown-title").textContent="尚未確認程式結束";
  $("shutdown-message").textContent=e.message;
  $("shutdown-detail").textContent=shutdownId?"可返回工作台，從「結束程式」查詢原關閉編號 "+shutdownId+"。"+shutdownDraftNote:shutdownDraftNote;
  $("shutdown-back").hidden=false;
  closed=false;
  if(shutdownForceSupported)try{
   const latest=await request("/api/state",{signal:AbortSignal.timeout(2000)});
   $("shutdown-force").hidden=!latest.force_shutdown_available;
  }catch{}
 }finally{shutdownPending=false;}
}
