"use strict";
const recoveryUnselected="unselected";
let recoveryIntent=null,recoveryPlan=null,recoveryBusy=false,recoveryContext=null,recoveryApplying=false,recoveryResultBusy=false,recoveryOutcome=null;
function eligibleStrategies(){return state.strategies.filter(s=>s.status!=="archived"&&(s.mode==="demo"||s.owner===`${s.mode}:${state.owner}`));}
async function openRecovery(ids=null,start=false,after=null){
 if(recoveryBusy)return;
 if(ids===null&&!state.owner&&state.strategies.some(s=>s.mode!=="demo"&&s.status!=="archived")){
  recoveryIntent={ids:null,start,after};renderConnection();$("login-error").textContent="請先登入選帳，再返回全部恢復監控。";
  if(!$("login-dialog").open)$("login-dialog").showModal();return;
 }
 const targets=ids===null?eligibleStrategies():state.strategies.filter(s=>ids.includes(s.id));
 if(!targets.length){toast("目前帳戶沒有可恢復的策略");return;}
 const context={ids:targets.map(s=>s.id),start,after,prepared:false,owner:state.owner,generation:state.generation};
 const liveTargets=targets.filter(s=>s.mode==="live");
 const account=liveTargets.length&&state.selected?[state.selected.broker_id,state.selected.account].filter(Boolean).join(" · "):"";
 const takesOver=targets.some(s=>["checking","retry_wait","connection_wait"].includes(state.recovery_status?.[s.id]?.state));
 $("recovery-context-note").textContent=[
  account?`正式帳戶 ${account}`:"",
  start&&liveTargets.some(s=>s.status!=="active")?"正式監控啟動後，符合網格條件時可送出實單。":"",
  takesOver?"這次查核會接手所選策略的背景自動恢復。":""
 ].filter(Boolean).join("　");
 recoveryContext=context;recoveryPlan=null;recoveryBusy=true;
 $("recovery-title").textContent=start?(targets.length===1?`查核並啟動｜${targets[0].params.name}`:"查核並啟動監控"):"委託與庫存對帳";
 $("recovery-confirm").textContent=start?"確認啟動監控":"確認對帳・保持暫停";
 $("recovery-error").textContent="";$("recovery-selection-note").textContent="";$("recovery-confirm").disabled=true;
 $("recovery-body").setAttribute("aria-busy","true");
 $("recovery-body").replaceChildren(el("p",`正在準備 ${targets.length} 組策略的查核；完成後接續實單確認或委託與部位核對，無須重複啟動。`));
 if(!$("recovery-dialog").open)$("recovery-dialog").showModal();
 try{
  if(state.recovery_status!==undefined)await command("recovery_takeover",{strategy_ids:context.ids});
  if(recoveryContext!==context||!$("recovery-dialog").open)return;
  context.prepared=true;
  if(start&&targets.some(s=>s.mode==="live"&&s.status!=="active")&&!state.live_available){
   recoveryIntent={ids:context.ids,start,after};recoveryContext=null;$("recovery-dialog").close();
   openLiveSettings(null,targets);return;
  }
 }catch(e){
  if(recoveryContext===context&&$("recovery-dialog").open){
   $("recovery-body").replaceChildren();
   $("recovery-error").textContent=e.message+"；尚未套用配對或啟動新策略，可按重新查核。";
  }
  return;
 }finally{recoveryBusy=false;$("recovery-body").setAttribute("aria-busy","false");}
 if(recoveryContext!==context||!$("recovery-dialog").open)return;
 await loadRecovery();
}
function recoveryOrderControls(){
 return [...$("recovery-body").querySelectorAll("[data-recovery-order]")];
}
function updateRecoveryConfirmation(){
 const controls=recoveryOrderControls();
 const waiting=controls.filter(control=>control.value===recoveryUnselected).length;
 const deferred=controls.filter(control=>control.value==="").length;
 $("recovery-selection-note").textContent=recoveryPlan?(waiting?`還有 ${waiting} 筆委託，請選擇券商單或保留待處理。`:deferred?`已保留 ${deferred} 筆待處理，對應策略會保持暫停。`:""):"";
 const held=new Set((recoveryPlan?.inventory??[]).filter(group=>group.pending_original).map(group=>group.symbol));
 const targets=(recoveryPlan?.strategies??[]).filter(s=>s.status!=="active");
 const allHeld=targets.length>0&&targets.every(s=>s.mode==="live"&&held.has(s.symbol)&&!s.orders.length);
 $("recovery-confirm").disabled=recoveryBusy||!recoveryPlan||waiting>0||allHeld;
 for(const button of $("recovery-body").querySelectorAll("[data-adjustment-start]"))
  button.disabled=recoveryBusy||recoveryApplying||!recoveryPlan;
}
function recoveryInventory(group){
 const section=el("section",undefined,"recovery-card recovery-inventory");
 section.append(el("h3",`${group.symbol} 同標的持股摘要`));
 const held=group.broker_quantity,allocated=group.allocated_quantity;
 const rows=[["券商帳戶持股",held==null?"待確認":`${held} 股`],["策略已分配",`${allocated} 股`]];
 rows.push(...group.positions.map(position=>{
  const target=recoveryContext.ids.length===1&&recoveryContext.ids[0]===position.strategy_id;
  return [`　${position.name}${target?"（本次查核）":""}`,`${position.quantity} 股`];
 }));
 if(held!=null){
  const difference=held-allocated;
  if(group.pending)rows.push(["待確認差額",`${difference} 股`]);
  else if(difference<0)rows.push(["已分配超過券商持股",`${-difference} 股`]);
  else rows.push(["未分配持股",`${difference} 股`]);
 }
 section.append(table(["持股歸屬","股數"],rows));
 if(group.pending_original)section.append(el("p","同商品的原委託成交明細仍待核對。請稍後按「重新查核」，核對成交與持股後再確認。","notice"));
 else if(held==null)section.append(el("p","券商庫存待確認，請重新查核。","help"));
 else if(held===allocated&&!group.pending)section.append(el("p","庫存核對一致","help"));
 else if(!group.pending&&state.position_adjustment_supported&&recoveryContext.ids.length===1){
  const context=recoveryContext,id=context.ids[0];
  const target=state.strategies.find(s=>s.id===id);
  if(target?.mode==="live"&&target.status==="paused"&&target.params.symbol===group.symbol){
   const adjust=button("部位調整",()=>safe(async()=>{
    if(recoveryBusy||recoveryApplying||!recoveryPlan||recoveryContext!==context)return;
    const [s]=await recoveryResultTargets([id],context);
    if(recoveryBusy||recoveryApplying||!recoveryPlan||recoveryContext!==context||!$("recovery-dialog").open)return;
    recoveryPlan=null;recoveryIntent=null;cancelStartFlow();$("recovery-dialog").close();
    openPositionAdjustment(s);
   },"recovery-error"));
   adjust.dataset.adjustmentStart=id;
   section.append(el("p","手動賣出後可直接減少策略股數。需要計入成本或損益時，可補登買賣明細。","help"),adjust);
  }
 }
 return section;
}
async function loadRecovery(){
 if(recoveryBusy||!recoveryContext)return;
 const context=recoveryContext;
 if(!context.prepared)return openRecovery(context.ids,context.start,context.after);
 recoveryBusy=true;recoveryPlan=null;$("recovery-confirm").disabled=true;
 $("recovery-body").setAttribute("aria-busy","true");
 $("recovery-error").textContent="";
 $("recovery-body").replaceChildren(el("p","正在讀取券商委託、成交與庫存，整理可配對項目…"));
 $("recovery-selection-note").textContent="";
 try{
  const plan=await command("recovery_preview",{strategy_ids:context.ids,report_timezone:$("recovery-timezone").value||null});
  if(recoveryContext!==context||!$("recovery-dialog").open)return;
  recoveryPlan=plan;
  const body=$("recovery-body");body.replaceChildren();
  for(const group of recoveryPlan.inventory??[])body.append(recoveryInventory(group));
  const livePendingTargets=recoveryPlan.strategies.filter(s=>s.mode==="live"&&s.status!=="active");
  if(context.start&&livePendingTargets.length)$("recovery-confirm").textContent="確認啟動正式監控";
  for(const s of recoveryPlan.strategies){
   const card=el("section",undefined,"recovery-card");
   const active=s.status==="active";
   const orders=active?[]:s.orders;
   card.append(el("h3",`${s.name} · ${modeNames[s.mode]}`),el("p",`本策略持股 ${s.local_quantity} 股 · ${active?"已在監控中":`待配對委託 ${orders.length} 筆`}`));
   if(context.start&&!active)card.append(s.startup?StartupView.panel(s.startup,{mode:s.mode}):
     el("p","跨格待估 · 配對舊委託可能改變錨點與持股。對帳後依新行情試算，未預見的實單跨多格會先暫停請你確認。","notice"));
   for(const o of orders){
    const group=el("div",undefined,"recovery-order"),label=el("label",`${o.side==="buy"?"買進":"賣出"} ${o.quantity} 股 × ${o.price}；本地建立 ${timeLabel(o.created_at)}`);
    const select=el("select");select.dataset.recoveryOrder=o.id;select.setAttribute("aria-label",`配對 ${s.name} 委託`);
    const choose=el("option","請選擇券商單或保留待處理");choose.value=recoveryUnselected;choose.disabled=true;
    const none=el("option","保留待處理");none.value="";select.append(choose,none);
    for(const candidate of o.options){
     const suggested=o.basis!=="identity"&&candidate.key===o.choice?"建議 · ":"";
     const opt=el("option",`${suggested}${candidate.org} · ${candidate.status} · ${candidate.quantity} 股 × ${candidate.price} / 成交 ${candidate.filled} · ${candidate.time||"來源時間未提供"}`);
     opt.value=candidate.key;select.append(opt);
    }
    select.value=o.basis==="identity"&&o.choice?o.choice:recoveryUnselected;
    const info=el("p",undefined,"help");
    const describe=()=>{
     const candidate=o.options.find(x=>x.key===select.value);
     const suggested=o.options.find(x=>x.key===o.choice);
     if(candidate){
      const basis=o.basis==="identity"&&select.value===o.choice?"已由確定識別自動帶入":"手動配對：請核對券商單號、量價與時間";
      info.textContent=[basis,candidate.message,candidate.error||candidate.warning].filter(Boolean).join("。");
     }else if(select.value===recoveryUnselected&&o.options.length){
      info.textContent=["建議／手動配對：請核對券商單號、量價與時間",suggested?.error||suggested?.warning].filter(Boolean).join("。");
     }else{
      info.textContent="尚未確認券商單號，可保留待處理並重新查核。";
     }
     info.className=candidate?.error?"error":"help";
    };
    select.addEventListener("change",()=>{describe();updateRecoveryConfirmation();});describe();label.append(select);group.append(label,info);card.append(group);
   }
   body.append(card);
  }
 }catch(e){if(recoveryContext===context&&$("recovery-dialog").open){recoveryPlan=null;$("recovery-body").replaceChildren();$("recovery-error").textContent=e.message+"；請按重新查核。";}}
 finally{recoveryBusy=false;$("recovery-body").setAttribute("aria-busy","false");updateRecoveryConfirmation();}
}
$("recovery-dialog").addEventListener("close",()=>{
 if($("recovery-dialog").open)return;
 recoveryContext=null;recoveryPlan=null;updateRecoveryConfirmation();
});
$("recovery-refresh").addEventListener("click",()=>safe(loadRecovery,"recovery-error"));
$("recovery-timezone").addEventListener("change",()=>safe(loadRecovery,"recovery-error"));
async function recoveryResultAction(fn){
 if(recoveryResultBusy)return;recoveryResultBusy=true;$("recovery-result-error").textContent="";
 const controls=[...$("recovery-result-dialog").querySelectorAll("button")],disabled=controls.map(b=>b.disabled);
 controls.forEach(b=>b.disabled=true);
 try{await fn();}catch(e){$("recovery-result-error").textContent=e.message;}
 finally{recoveryResultBusy=false;controls.forEach((b,i)=>b.disabled=disabled[i]);}
}
async function recoveryResultTargets(ids,context){
 await refresh();
 if(state.owner!==context.owner||state.generation!==context.generation)throw Error("帳戶會話已變更，請返回工作台重新查核。");
 const targets=ids.map(id=>state.strategies.find(s=>s.id===id));
 if(targets.some(s=>!s||s.status==="archived"||s.mode!=="demo"&&s.owner!==`${s.mode}:${state.owner}`))throw Error("策略或所屬帳戶已變更，請返回工作台重新查核。");
 if(targets.some(s=>s.status==="active"))throw Error("其中策略目前已在監控，請返回工作台查看最新狀態。");
 return targets;
}
function showRecoveryResult(result,context,updateError=""){
 const rows=result.results,blocked=rows.filter(r=>r.status==="blocked"),active=rows.filter(r=>r.status==="active").length,reconciled=rows.filter(r=>r.status==="reconciled").length;
 recoveryOutcome={ids:blocked.map(r=>r.id),context};
 $("recovery-result-title").textContent=`${context.start?"恢復監控結果":"查核結果"}：${blocked.length?(active||reconciled?"部分完成":context.start?"尚未啟動":"仍需處理"):"已完成"}`;
 $("recovery-result-summary").textContent=`本次結果 · 監控中 ${active} 組 · 已對帳 ${reconciled} 組 · 需處理 ${blocked.length} 組`;
 $("recovery-result-error").textContent=updateError;
 const body=$("recovery-result-body");body.replaceChildren();
 for(const row of rows){
  const needsAction=row.status==="blocked",card=el("section",undefined,`recovery-result-card${needsAction?" needs-action":""}`),head=el("div",undefined,"recovery-result-head");card.dataset.strategyId=row.id;
  head.append(el("h3",row.name),el("span",needsAction?"需處理":row.status==="active"?"監控中":"已對帳・待啟動",`pill${needsAction?" warn":""}`));
  card.append(head,el("p",row.message));
  if(needsAction){
   const settings=/停止日期/.test(row.message),actions=el("div",undefined,"recovery-result-actions");
   card.append(el("p",settings?"請核對並調整停止日期；儲存後重新查核與確認啟動。":"請核對阻擋原因，重新查核委託、成交與庫存後再確認。","help"));
   actions.append(button(settings?"調整策略設定":"重新查核此策略",()=>recoveryResultAction(async()=>{
    const [s]=await recoveryResultTargets([row.id],context);
    if(settings){selected=s.id;render();await openStrategy(s);if($("strategy-dialog").open){const field=fieldInput("end_date");field.scrollIntoView({block:"center"});field.focus({preventScroll:true});}}
    else{$("recovery-result-dialog").close();await openRecovery([s.id],context.start);}
   })));
   if(/分配後持股超過券商持股/.test(row.message)){
    if(state.position_adjustment_supported)actions.append(button("部位調整",()=>recoveryResultAction(async()=>{
     const [s]=await recoveryResultTargets([row.id],context);openPositionAdjustment(s);
    })));
    actions.append(button("交接既有部位",()=>recoveryResultAction(async()=>{const [s]=await recoveryResultTargets([row.id],context);openInventoryHandoff(null,s);})));
   }
   card.append(actions);
  }
  if(row.status==="reconciled"&&!context.start){
   const actions=el("div",undefined,"recovery-result-actions");
   actions.append(button("啟動這組策略",()=>recoveryResultAction(async()=>{
    const [s]=await recoveryResultTargets([row.id],context);
    $("recovery-result-dialog").close();
    await startStrategy(s);
   }),"primary"));
   card.append(actions);
  }
  body.append(card);
 }
 $("recovery-result-recheck").disabled=!blocked.length;
 $("recovery-result-recheck").textContent=`重新查核待處理${blocked.length?`（${blocked.length} 組）`:"策略"}`;
 if(!$("recovery-result-dialog").open)$("recovery-result-dialog").showModal();
 $("recovery-result-title").focus({preventScroll:true});
}
$("recovery-result-recheck").addEventListener("click",()=>recoveryResultAction(async()=>{
 const outcome=recoveryOutcome;if(!outcome?.ids.length)return;
 const targets=await recoveryResultTargets(outcome.ids,outcome.context);
 $("recovery-result-dialog").close();await openRecovery(targets.map(s=>s.id),outcome.context.start);
}));
$("recovery-result-dialog").addEventListener("close",()=>{recoveryOutcome=null;});
$("recovery-result-dialog").addEventListener("cancel",e=>{if(recoveryResultBusy)e.preventDefault();});
$("recovery-dialog").addEventListener("cancel",e=>{if(recoveryApplying)e.preventDefault();});
$("recovery-confirm").addEventListener("click",async()=>{
 const controls=recoveryOrderControls();
 if(recoveryBusy||!recoveryPlan||controls.some(control=>control.value===recoveryUnselected))return;
 recoveryBusy=true;recoveryApplying=true;$("recovery-confirm").disabled=true;$("recovery-error").textContent="";
 const context=recoveryContext,close=document.querySelector('#recovery-dialog [data-close="recovery-dialog"]');close.disabled=true;
 const selections=Object.fromEntries(controls.map(control=>[control.dataset.recoveryOrder,control.value]));
 try{
  const result=await command("recovery_confirm",{version:recoveryPlan.version,selections,confirm:true,start:context.start});
  recoveryPlan=null;
  let updateError="";try{await refresh();}catch(e){updateError=`已收到本次查核結果；畫面更新失敗：${e.message}。請稍後返回工作台確認。`;}
  $("recovery-dialog").close();recoveryContext=null;
  const complete=result.results.length&&result.results.every(r=>r.status!=="blocked")&&(context.after||context.start&&result.results.every(r=>r.status==="active"));
  if(!complete||updateError){
   cancelStartFlow();recoveryIntent=null;showRecoveryResult(result,context,updateError);
  }
  else{toast(`${context.start?"已恢復監控":"已完成對帳"} ${result.results.length} 組；詳情可查看策略事件與成交紀錄`);if(context.after)await safe(context.after);}
 }catch(e){recoveryPlan=null;$("recovery-error").textContent=e.message+"；請按重新查核。";}
 finally{recoveryBusy=false;recoveryApplying=false;close.disabled=false;}
});
const oldReconcile=reconcile;
reconcile=async function(s,resume=false){
 if(s.mode!=="live")return oldReconcile(s,resume);
 const retry=resume&&startIntent?.retry_order_id;
 await openRecovery([s.id],resume&&!retry,retry?continueStartFlow:null);
 if(resume&&!retry)cancelStartFlow();
};
async function offerResumeAfterLogin(){
 if(startIntent||recoveryIntent||$("recovery-dialog").open||$("recovery-result-dialog").open)return;
 const paused=eligibleStrategies().filter(s=>s.mode!=="demo"&&s.status==="paused");
 if(!paused.length)return;
 let resume=false;
 actionDialog("登入完成：是否恢復全部監控？",`目前帳戶有 ${paused.length} 組暫停策略。先查核委託、成交與庫存，最後由你確認；不會因登入就直接下單。`,[
  {text:"查核並恢復全部",cls:"primary",fn:async()=>{resume=true;}},
  {text:"暫不恢復",fn:async()=>{}},
 ],async()=>{if(resume)await openRecovery(paused.map(s=>s.id),true);});
}
$("monitor-all-start").addEventListener("click",()=>safe(()=>openRecovery(null,true)));
$("monitor-all-stop").addEventListener("click",()=>{
 let result;
 actionDialog("全部停止監控","停止所有未封存策略的新單。請選擇保留在途委託，或嘗試撤銷目前帳戶的本機委託；未確認的撤單仍需查核。",[
  {text:"全部停止，保留委託",fn:async()=>{result=await command("bulk_stop",{cancel:false});}},
  {text:"全部停止，嘗試撤單",cls:"danger",fn:async()=>{result=await command("bulk_stop",{cancel:true});}},
 ],async()=>{const body=el("div");body.append(table(["策略","結果"],result.results.map(r=>[r.name,r.message+(r.orders?.length?"；"+r.orders.map(o=>o.result).join("；"):"")])));actionDialog("全部停止結果",body,[{text:"關閉",fn:async()=>{}}]);});
});
