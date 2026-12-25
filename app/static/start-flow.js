"use strict";
// Navigation retains the selected strategy, never an implicit order/start permission.
let startIntent=null;
function cancelStartFlow(){
 const previous=startIntent;
 startIntent=null;
 if(previous?.agentRequest&&previous.checkId)
  GridAgent.deferLive({...previous.agentRequest,check_id:previous.checkId}).catch(()=>toast("請從 AI 入口核對提案，已離開確認畫面。"));
}
function beginStartFlow(s){startIntent={id:s.id,revision:s.revision};return safe(async()=>{await takeOverRecovery(s);await continueStartFlow();});}
function beginAgentStartFlow(rows,agentRequest){
 startIntent={agentRequest,agentTargets:rows.map(({id,revision})=>({id,revision}))};
 return safe(continueStartFlow);
}
async function continueAgentStartFlow(intent){
 const group=GridProgress.find(state.agent,intent.agentRequest.plan_id);
 const rows=intent.agentTargets.map(t=>state.strategies.find(s=>s.id===t.id&&s.revision===t.revision));
 if(!group||!state.agent?.enabled||state.agent.revision!==intent.agentRequest.revision||!state.owner||
    rows.some(s=>!s||s.status!=="paused"||s.mode!=="live"||s.owner!=="live:"+state.owner)){
   cancelStartFlow();throw Error("授權、帳戶或網格已變更。請核對工作台並重新規劃。");
 }
 render();
 if(GridProgress.working(group)){startIntent=null;return;}
 if(!state.live_available){
   if(!GridProgress.canPresent()){startIntent=null;return;}
   openLiveSettings(null,rows);GridProgress.settings("settings_opened");return;
 }
 const resume=!intent.retry&&["final_confirmation","discrepancy"].includes(group.stage);
 intent.retry=false;
 // A separate operation may open the shared dialog while the broker is busy.
 // Leave that operation in charge of its own startIntent, including Escape.
 startIntent=null;
 const result=await (resume?GridAgent.liveResult(intent.agentRequest):GridAgent.checkLive(intent.agentRequest));
 await presentAgentChecks(intent,result);
}
async function presentAgentChecks(intent,result){
 const req=intent.agentRequest;
 GridProgress.mark(result,"received",req.revision);
 const latest=await request("/api/state");
 const group=GridProgress.find(latest.agent,req.plan_id);
 if(!group||latest.agent.revision!==req.revision||group.stage!==result.stage||
    group.attempt!==result.attempt||group.stage_at!==result.stage_at)return;
 state=latest;render();
 if(startIntent||!GridProgress.canPresent()||result.stage==="live_settings")return;
 const rows=intent.agentTargets.map(t=>state.strategies.find(s=>s.id===t.id&&s.revision===t.revision&&s.status==="paused"));
 if(rows.some(s=>!s))return toast("網格狀態已變更，請從 AI 入口核對。");
 startIntent=intent;
 showAgentChecks(intent,rows,result);
}
function showAgentChecks(intent,rows,result){
 const ready=result.stage==="final_confirmation"&&!!result.check_id;
 intent.checkId=ready?result.check_id:null;
 const panel=el("section",undefined,"agent-live-check"),checks=new Map((result.checks||[]).map(r=>[r.strategy_id,r]));
 panel.dataset.plan=result.plan_id;
 if(ready&&result.message)panel.append(el("p",result.message,"agent-attention"));
 panel.append(el("p",ready?"對帳一致 · 尚未啟動":"待處理 · 整批保持暫停",ready?"agent-ok":"agent-attention"));
 panel.append(el("p",ready?"按下確認時會再查一次。全部符合才一起啟動，之後符合條件時可能立即送出實單。":result.message||"請核對各組資料後再查核。"));
 const groups=new Map();
 for(const row of rows){
  const symbol=row.params.symbol;
  if(!groups.has(symbol))groups.set(symbol,[]);
  groups.get(symbol).push(row);
 }
 for(const [symbol,related] of groups){
  const r=checks.get(related[0].id),matched=related.every(s=>checks.get(s.id)?.status==="matched");
  const line=el("div",undefined,"agent-live-symbol");
  const title=el("div",undefined,"agent-live-title");
  title.append(el("strong",symbol+" · "+related.length+" 組"),el("span",matched?"一致":"待核對",matched?"agent-ok":"agent-attention"));
  line.append(title);
  if(r?.allocated!=null){
   const diff=r.difference==null?"":r.difference>0?" · 未分配 "+r.difference+" 股":r.difference<0?" · 短少 "+(-r.difference)+" 股":"";
   line.append(el("p","券商 "+(r.broker==null?"待確認":r.broker+" 股")+" · 同標的已分配 "+r.allocated+" 股"+diff));
  }
  if(!matched&&r?.difference==null&&r?.reason!==result.message)line.append(el("p",r?.reason||"查核尚未完成。","agent-attention"));
  if(!matched&&r?.difference===0)line.append(el("p",r.reason,"agent-attention"));
  for(const row of related){
   const p=row.params,q=checks.get(row.id)?.quantity;
   const strategy=el("div",undefined,"agent-live-item");
   strategy.append(el("strong",p.name+(q==null?"":" · 分配 "+q+" 股")));
   strategy.append(el("p","每筆 "+p.quantity+" 股 · 持股上限 "+inventoryLimitLabel(p.max_inventory)+" · 每日買入 "+limitLabel(p.daily_buy_limit)+" · "+settlementLabel(p.currency),"agent-meta"));
   const startup=checks.get(row.id)?.startup;
   if(startup)strategy.append(StartupView.panel(startup,{compact:true}));
   line.append(strategy);
  }
  panel.append(line);
 }
 const limits=result.limits;
 if(ready)panel.append(el("p","跨格按各格限價逐筆全成試算，未計費用或額度限制。啟動後第一筆有效行情若意外跨多格、方向反轉或超過已確認股數，該組會在送單前暫停，等你重新確認。","agent-meta"));
 if(limits)panel.append(el("p","帳戶每日買入 "+limitLabel(limits.daily_buy_limit)+" · "+(limits.orders_limit==null?"未另限送單筆數":"本次剩餘 "+Math.max(0,limits.orders_limit-limits.orders_used)+" 筆"),"agent-meta"));
 const buttons=[];
 let next;
 if(ready)buttons.push({text:"確認啟動正式監控",cls:"primary",fn:async()=>{
   const check_id=intent.checkId;
   if(!check_id)throw Error("這次確認已送出，請查看進度，勿重送。");
   intent.checkId=null;
   await GridProgress.mark(result,"confirm_clicked",intent.agentRequest.revision);
   let reply;
   try{reply=await GridAgent.confirmLive({...intent.agentRequest,check_id});}
   catch(error){cancelStartFlow();toast(error.message);return;}
   if(reply.status!=="completed"){
     next=()=>{startIntent=null;return presentAgentChecks(intent,reply);};
    return;
   }
   cancelStartFlow();
   toast("已啟動 "+rows.length+" 組正式監控，請通知 Agent 查回原計畫。");
 }});
 buttons.push({text:"重新查核",cls:ready?"secondary":"primary",fn:()=>{intent.retry=true;intent.checkId=null;next=continueStartFlow;}});
 buttons.push({text:"稍後處理",cls:"secondary",fn:cancelStartFlow});
 const title=ready?(rows.length===1?"啟動策略":"啟動 "+rows.length+" 組正式監控"):"委託與庫存對帳";
 actionDialog(title,panel,buttons,async()=>{if(startIntent===intent&&next)await next();});
 $("action-body").scrollTop=0;
 $("action-buttons").lastElementChild?.focus({preventScroll:true});
 requestAnimationFrame(()=>{
   if(panel.isConnected&&$("action-dialog").open){
     GridProgress.mark(result,"rendered",intent.agentRequest.revision);
     if(GridProgress.foreground())GridProgress.mark(result,"visible",intent.agentRequest.revision);
   }
 });
}
function beginRetryFlow(s,o){startIntent={id:s.id,revision:s.revision,retry_order_id:o.id};safe(async()=>{await takeOverRecovery(s);await continueStartFlow();});}
function openLiveSettings(s=null,targets=null){
 const liveTargets=targets?.filter(row=>row.mode==="live")||[];
 const context=targets?`本次查核 ${targets.length} 組策略：${targets.map(row=>row.params.name).join("、")}。其中 ${liveTargets.length} 組正式策略共用本次實單設定；完成後返回整批對帳／啟動確認。 `:s?`啟動「${s.params.name}」：完成實單確認後返回對帳／啟動流程。 `:"此帳戶的正式策略共用本次實單設定。 ";
 const status=state?.live_available?"實單已啟用":state?.selected?"實單尚未啟用，請核對帳戶並確認":"請先登入並選帳";
 $("live-summary").textContent=context+(state?.selected?`${state.selected.broker_id} · ${state.selected.account}`:"尚未選帳")+" · "+status;
 const f=$("live-form");f.elements.confirm.checked=false;
 const limits=state?.live_limits,used=limits?.orders_used??0,remaining=limits?.orders_limit==null?null:Math.max(0,limits.orders_limit-used);
 $("live-order-budget").textContent=`本次程式執行已用 ${used} 筆；${state?.live_available?(remaining===null?"未另設送單筆數限制":`目前剩餘 ${remaining} 筆`):"目前實單未啟用"}。填入筆數會設定接下來的共用額度，留空則不另設限制。`;
 if(state?.live_preferences!==undefined){
  const saved=state.live_preferences;
  f.elements.daily_buy_limit.value=saved.daily_buy_limit??"";
  f.elements.max_orders.value=saved.max_orders??"";
  f.elements.report_timezone.value=saved.report_timezone??"";
 }else{f.elements.daily_buy_limit.value=limits?.daily_buy_limit??"";f.elements.max_orders.value="";f.elements.report_timezone.value="";}
 $("live-advanced").open=!!(f.elements.daily_buy_limit.value||f.elements.max_orders.value);
 $("live-report-options").open=!!f.elements.report_timezone.value;
 $("live-preference-note").textContent="進階選項會按帳戶記住；每次登入後仍需重新確認實單。已保存的限制會展開顯示，可清空停用。";
 $("live-error").textContent="";if(!$("live-dialog").open)$("live-dialog").showModal();
}
async function continueStartFlow(){
 if(recoveryIntent){const intent=recoveryIntent;recoveryIntent=null;await openRecovery(intent.ids,intent.start,intent.after);return;}
 const intent=startIntent;if(!intent)return;
 state=await request("/api/state");if(startIntent!==intent)return;
 if(intent.lab){
  if(!state.agent?.lab_ready){
   $("login-error").textContent="請先登入 SuperPy 並選定帳戶，完成後會自動開啟實驗室。";
   renderConnection();if(!$("login-dialog").open)$("login-dialog").showModal();return;
  }
  cancelStartFlow();
  return GridLabHost.openLab();
 }
 if(intent.agentTargets)return continueAgentStartFlow(intent);
 const s=state.strategies.find(row=>row.id===intent.id);
 if(!s||s.revision!==intent.revision||s.status==="archived"){cancelStartFlow();throw Error("策略已變更，請重新選擇啟動。");}
 selected=s.id;render();
 if(s.status==="active"){cancelStartFlow();return;}
 if(s.mode!=="demo"&&(!state.owner||s.owner!==`${s.mode}:${state.owner}`)){
  $("login-error").textContent="請登入並選擇此策略所屬帳戶；完成後返回原策略啟動流程。";
  renderConnection();if(!$("login-dialog").open)$("login-dialog").showModal();return;
 }
 if(s.mode==="live"&&!state.live_available){openLiveSettings(s);return;}
 if(startNeedsRecovery(s)){await reconcile(s,true);return;}
 const startup=intent.retry_order_id?null:await command("start_preview",{strategy_id:s.id,revision:s.revision});
 if(startIntent!==intent)return;
 if(document.querySelector("dialog[open]")){cancelStartFlow();return toast("請完成目前操作後重新開啟啟動試算。");}
 const summary=el("section");
 summary.append(el("p",`「${s.params.name}」 · ${modeNames[s.mode]} · ${s.params.symbol}\n後續新單結算：${settlementLabel(s.params.currency)}。${intent.retry_order_id?`原拒單結算：${settlementLabel(state.orders.find(o=>o.id===intent.retry_order_id)?.settlement_currency)}。`:""}\n${intent.retry_order_id?"原單必須已確認拒單且零成交；這會建立新單，並重新檢查行情、價格與額度。":s.mode==="live"?"啟動正式監控後，符合網格條件時可送出實單。":"設定與對帳已就緒。"}每筆 ${s.params.quantity} 股，持股上限：${inventoryLimitLabel(s.params.max_inventory)}；策略每日買入：${limitLabel(s.params.daily_buy_limit)}。\n暫無新行情時會保持監控，收到有效新行情後再判斷，不需重新啟動。`));
 if(startup)summary.append(StartupView.panel(startup,{mode:s.mode}));
 actionDialog(intent.retry_order_id?"確認拒單後重新送單":"啟動策略",summary,[
  {text:intent.retry_order_id?"確認建立新委託":s.mode==="live"?"確認啟動正式監控":"確認啟動",cls:"primary",fn:async()=>{if(intent.retry_order_id){await command("retry_order",{order_id:intent.retry_order_id,revision:s.revision,confirm:true});}else{await command("start",{strategy_id:s.id,revision:s.revision,confirm_live:s.mode==="live",startup_id:startup.startup_id});}cancelStartFlow();}},
  {text:"暫不啟動",fn:async()=>cancelStartFlow()},
 ]);
}
for(const id of ["login-dialog","live-dialog","action-dialog","recovery-dialog"]){
 $(id).addEventListener("cancel",()=>{cancelStartFlow();recoveryIntent=null;});
 document.querySelectorAll(`[data-close="${id}"]`).forEach(b=>b.addEventListener("click",()=>{cancelStartFlow();recoveryIntent=null;}));
}
