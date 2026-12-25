"use strict";
// Keep the progress surface separate from the shared action dialog and its form state.
const GridProgress=(()=>{
  if(location.pathname.startsWith("/showcase"))return null;
  const stages={
    live_settings:["待確認實單設定","確認設定"],
    ready_to_check:["待查核","開始查核"],
    checking:["自動對帳中",""],
    discrepancy:["對帳待處理","查看差異"],
    final_confirmation:["待最終確認","查看確認內容"],
    rechecking:["啟動前複查中",""],
    completed:["已啟動正式監控","收起"]
  };
  const steps={contracts:"商品",positions:"庫存",orders:"委託",executions:"成交",compare:"比對"};
  const bar=el("section"),head=el("div"),title=el("strong"),names=el("span"),detail=el("div");
  const age=el("span"),action=button("",()=>resume(),"secondary"),track=el("div");
  bar.id="agent-progress";bar.hidden=true;bar.setAttribute("aria-label","AI 實單啟動進度");
  head.setAttribute("role","status");head.setAttribute("aria-live","polite");
  head.append(title,names);bar.append(head,age,detail,track,action);$("notice").after(bar);
  let revision=-1,current=null,stamp="",timer=null,dismissed="",loading=false;
  const seen=new Set();
  const key=g=>g&&[revision,g.plan_id,g.stage,g.attempt,g.stage_at].join("/");
  const working=g=>g?.stage==="checking"||g?.stage==="rechecking";
  const visible=()=>!document.hidden&&!nativeHidden&&!closed;
  const foreground=()=>visible()&&document.hasFocus();
  const canPresent=()=>foreground()&&!document.querySelector("dialog[open]")&&
    !document.activeElement?.matches("input,textarea,select,[contenteditable=true]");
  const find=(s,id)=>s?.live_groups?.find(g=>g.plan_id===id);
  async function mark(g,kind,rev=revision){
    if(!g||!g.stage||g.stage==="completed")return;
    const id=key(g)+"/"+kind;
    if(kind!=="visibility"&&seen.has(id))return;
    if(kind!=="visibility")seen.add(id);
    try{
      const reply=await request("/api/agent/notice",{method:"POST",body:JSON.stringify({
        plan_id:g.plan_id,stage:g.stage,stage_at:g.stage_at,revision:rev,attempt:g.attempt,kind,
        visible:visible(),focused:document.hasFocus(),observed_ms:Date.now()
      })});
      if(!reply.recorded)seen.delete(id);
    }catch{seen.delete(id);} // An observation cannot reject or launch a strategy.
  }
  function settings(kind){
    const req=startIntent?.agentRequest;
    if(req)return mark(find(state.agent,req.plan_id),kind,req.revision);
  }
  function painted(g){
    if(!g||g.stage==="completed")return;
    const groupKey=key(g);
    requestAnimationFrame(()=>{
      if(key(current)!==groupKey||bar.hidden||!bar.isConnected)return;
      mark(g,"rendered");
      if(foreground()&&!document.querySelector("dialog[open]"))mark(g,"visible");
    });
  }
  function visibility(){
    if(current&&!bar.hidden){
      mark(current,"visibility");
      if(foreground())painted(current);
    }
  }
  for(const event of ["focus","blur"])window.addEventListener(event,visibility);
  document.addEventListener("visibilitychange",visibility);
  document.addEventListener("close",()=>painted(current),true);
  function tick(){
    const start=Date.parse(current?.stage_at);
    age.textContent=working(current)&&Number.isFinite(start)?"已等 "+Math.max(0,Math.floor((Date.now()-start)/1000))+" 秒":"";
  }
  function observe(s){
    if(!s||s.revision<revision)return;
    if(revision!==s.revision){revision=s.revision;seen.clear();stamp="";}
    const groups=s.live_groups||[];
    const receipt=s.last_activation;
    const completed=receipt&&key(receipt)!==dismissed&&receipt.grids.every(t=>state.strategies.some(
      row=>row.id===t.id&&row.revision===t.revision&&row.status==="active"));
    const g=groups.find(working)||groups.find(row=>row.stage==="final_confirmation")||groups[0]||(completed?receipt:null);
    current=g;
    const label=g&&stages[g.stage];
    if(!label){bar.hidden=true;stamp="";clearInterval(timer);timer=null;return;}
    const busy=working(g),done=g.stage==="completed",n=g.grids.length;
    const subjects=[...new Set(g.grids.map(t=>state.strategies.find(row=>row.id===t.id)?.params.symbol).filter(Boolean))].join("、");
    const summary=label[0]+" · "+n+" 組";
    const next=[key(g),g.report_step,subjects,groups.length,n].join("|");
    if(stamp===next)return summary;
    stamp=next;bar.hidden=false;bar.dataset.stage=g.stage;
    bar.classList.toggle("in-flight",busy);
    title.textContent=summary;
    names.textContent=[subjects,groups.length>1?"另有 "+(groups.length-1)+" 批，請從 AI 查看":""].filter(Boolean).join(" · ");
    names.title=names.textContent;
    const prefix=g.grids.some(row=>row.updated)?"設定已套用":"已核准";
    detail.textContent=done?"複查通過，監控已啟動。請通知 Agent 查回原計畫。":
      g.stage==="discrepancy"?prefix+"，整批尚未啟動。核對差異後可重新查核。":
      g.stage==="final_confirmation"?prefix+"，對帳一致，尚未啟動。本人確認後會再複查。":
      g.stage==="rechecking"?"已收到確認，整批複查通過才會啟動。":
      prefix+"，尚未啟動。"+(busy?"查核期間可繼續使用工作台。":"請在工作台繼續。");
    track.replaceChildren();track.hidden=!busy;
    if(busy){
      const index=Object.keys(steps).indexOf(g.report_step);
      Object.values(steps).forEach((name,i)=>{
        const tag=el("span",(i<index?"✓ ":i===index?"正在核對":"")+name);
        if(i===index)tag.setAttribute("aria-current","step");
        track.append(tag);
      });
      const checking=$("action-dialog").querySelector(".agent-live-check");
      if(g.stage==="rechecking"&&checking?.dataset.plan===g.plan_id){
        const active=$("action-dialog").querySelector(".operation-status strong");
        if(active)active.textContent="啟動前複查中 · "+(steps[g.report_step]||"整批資料")+"，全數通過才會啟動";
      }
    }
    clearInterval(timer);tick();timer=busy?setInterval(tick,1000):null;
    action.textContent=label[1];action.hidden=busy;action.disabled=busy||loading;
    painted(g);
    return summary;
  }
  async function resume(){
    if(loading||!current||working(current))return;
    if(current.stage==="completed"){dismissed=key(current);observe(state.agent);return;}
    const id=current.plan_id;
    loading=true;action.disabled=true;
    try{await GridAgent.resume(id);}
    catch(error){toast(error.message);}
    finally{loading=false;action.disabled=working(current);}
  }
  return {observe,mark,settings,visibility,canPresent,foreground,find,working};
})();
