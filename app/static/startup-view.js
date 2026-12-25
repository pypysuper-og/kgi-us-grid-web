"use strict";
// Presentation only. The server computes all paths, prices and quantities.
const StartupView=(()=>{
  const make=(tag,text,cls)=>{
    const node=document.createElement(tag);
    if(cls)node.className=cls;
    if(text!=null)node.textContent=text;
    return node;
  };
  function quote(q){
    if(!q)return "待估 · 尚無有效行情，收到有效新行情再算";
    const stamp=q.source_time||q.received_time;
    if(!stamp)return q.source+"　USD "+q.price+(q.label?" · "+q.label:"")+"（情境價格）";
    const when=new Date(stamp).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",hour12:false});
    return q.source+"　USD "+q.price+" · "+(q.source_time?"行情":"接收")+"時間 "+when+"（台灣）";
  }
  function policy(t){
    if(t.policy==="recross")return "已觸價先等行情回到門檻內側，再等重新穿越";
    if(t.policy==="limit")return "啟動最多補 "+t.max_levels+" 格"+(t.used?"，已用 "+t.used+" 格":"")+"，用完等重新穿越";
    return "逐格補齊，每筆全成後等下一次有效行情";
  }
  const name=side=>side==="sell"?"賣出":"買進";
  // Preserve the server's decimal amounts, including large totals and trailing cents.
  const usd=value=>"USD "+String(value).replace(/\B(?=(\d{3})+\.)/g,",");
  const touched=t=>"已觸價 · "+name(t.side)+" "+t.levels+" 格、"+t.shares+" 股";
  function effect(t,withRange=true){
    if(t?.levels==null)return "跨格待估 · 尚無有效行情";
    if(!t.levels)return "尚未觸價 · 0 格";
    if(t.allowed_levels==null||t.allowed_shares==null||t.allowed_total==null)return touched(t)+" · 啟動上限待估";
    const first=t.allowed_levels
      ?"最多先"+name(t.side)+" "+t.allowed_levels+" 格、"+t.allowed_shares+" 股 · 限價合計 "+usd(t.allowed_total)
      :(t.policy==="limit"&&t.used>=t.max_levels?"補格額度已用完 · ":"")+"等重新穿越 · 暫不"+name(t.side)+"（0 股）";
    return first+(withRange&&t.allowed_levels!==t.levels?"　／　"+touched(t):"");
  }
  function path(t,title,selected,choose){
    const row=make("div",null,"startup-path"+(selected?" selected":""));
    const left=make("div"),right=make("div");
    left.append(make("strong",title+" "+t.anchor),make("small","下一買點 "+(t.next_buy??"—")+"　賣點 "+(t.next_sell??"—")));
    right.append(make("strong",effect(t,false),t.levels>1?"startup-risk":""),make("small",
      t.allowed_inventory==null?"持股 "+t.inventory+" 股 · 每筆 "+t.quantity+" 股":
      "持股 "+t.inventory+" → "+t.allowed_inventory+" 股"+(t.side==="sell"?" · 賣出限價試算":"")));
    row.append(left,right);
    if(choose){
      const b=make("button",selected?"已選用":"選用","secondary");
      b.type="button";b.disabled=selected;b.setAttribute("aria-label","選用"+title+" "+t.anchor);
      b.addEventListener("click",choose);row.append(b);
    }
    if(t.allowed_levels!=null&&t.allowed_levels!==t.levels)row.append(make("small",
      touched(t)+" · 未套用限制的限價合計 "+usd(t.limit_total)+"。上方已套用啟動設定。","startup-allowed"));
    return row;
  }
  function panel(data,{edit=false,onPick=null,mode="live",compact=false}={}){
    const box=make("section",null,"startup-trial"+(compact?" compact":""));
    const choices=data.choices||{},selected=data.selected,t=choices[selected]||data;
    const heading=make("div",null,"startup-trial-head");
    heading.append(make("strong","啟動跨格試算"),make("small",quote(t.quote)));
    box.append(heading);
    if(t.previous_review){
      const prior=t.previous_review;
      box.append(make("p","上次啟動已暫停，第一筆尚未送出。當時"+effect(prior)+"。","startup-risk"),
        make("small",quote(prior.quote)));
      if(!t.quote)box.append(make("small",t.reuse_previous?
        "這次確認沿用上次的方向及股數上限。只用新的有效行情判斷，風險增加仍須再確認。":
        "設定、錨點或股數已變更。上次試算僅供參考，新行情跨多格會再請本人確認。"));
    }
    if(edit&&choices.reset&&Number(choices.keep?.anchor)!==Number(choices.reset.anchor)){
      for(const [key,label] of [["keep","保留錨點"],["reset","重設至起始價"]]){
        if(choices[key])box.append(path(choices[key],label,selected===key,onPick&&(()=>onPick(key))));
        else box.append(make("p","原錨點已超出新範圍，無法保留。","startup-risk"));
      }
      if(choices.aligned_preview){
        const fold=make("details");
        fold.append(make("summary","貼近行情 · 僅比較"),path(choices.aligned_preview,"最近格線",false),
          make("small","從起始價按固定格距尋找範圍內最近的格線，精確至美分，等距時取較高價。不會自動套用。"));
        box.append(fold);
      }
    }else box.append(path(t,"錨點",false));
    box.append(make("small",policy(t)+"。"+(t.waiting_side?"目前正在等"+name(t.waiting_side)+"門檻重新穿越。":"")));
    if(!compact){
      box.append(make("small","假設行情不變、逐筆全成且額度足夠。限價總額不含費用，實際成交金額另計。"));
      if(mode==="live"){
        box.append(make("small","未預見的跨多格、方向反轉或超出已確認股數，會在首筆送出前暫停，請本人重新確認。"));
        if(typeof state!=="undefined"&&state?.ledger?.version<8)
          box.append(make("small","記錄跨格保護狀態時，帳本可能升至第 8 版。要保留舊版相容性，請先備份。","startup-risk"));
      }
    }
    return box;
  }
  const setting=p=>policy({policy:p.startup_policy,max_levels:p.startup_max_levels??1});
  return {panel,effect,quote,policy,setting};
})();
