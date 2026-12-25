"use strict";

function adjustmentTime(value){
 const parts=new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Taipei",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}).formatToParts(new Date(value));
 const p=Object.fromEntries(parts.map(({type,value})=>[type,value]));
 return p.year+"-"+p.month+"-"+p.day+" "+p.hour+":"+p.minute+":"+p.second;
}

const positionAdjustmentUI=(()=>{
 const get=name=>$("adjustment-"+name);
 const dialog=get("dialog"),form=get("form"),entries=get("entries"),result=get("result"),error=get("error");
 let target=null,context=null,plan=null,pending=null,busy=false,applied=false,quick=false;
 const sideName=side=>side==="buy"?"買進":side==="sell"?"賣出":"方向待核對";
 const sameSession=()=>context&&context.owner===state?.owner&&context.generation===state?.generation;
 const usd=value=>value==null?"未知":number(value,6);
 const fields=["side","quantity","price","fee","time","settlement_currency","reference"];

 function sync(){
  if(!dialog.open)return;
  const stale=!sameSession(),locked=busy||!!pending||applied;
  const current=state?.strategies.find(s=>s.id===target.id);
  const paused=current?.status==="paused";
  const flat=quick&&!!plan?.flat_review;
  const available=!!plan?.can_apply||flat;
  const ready=available&&!locked&&!stale&&paused&&state?.broker_connected;
  const finished=applied||!!pending;
  dialog.classList.toggle("quantity-only",quick);
  form.hidden=quick||!!plan||finished;
  get("lead").hidden=quick||finished;
  get("help").hidden=quick||finished;
  get("toggle").hidden=!state.inventory_reduction_supported||finished||(!quick&&!!plan);
  get("toggle").disabled=locked||stale||!paused||target.owner!=="live:"+state.owner;
  get("toggle").textContent=quick?"補登買賣明細":"只調整股數";
  get("refresh").hidden=finished||(!quick&&!!plan);
  get("edit").hidden=quick||!plan||finished;
  get("edit").disabled=busy;
  for(const entry of entries.children)entry.disabled=locked;
  get("add").disabled=locked||entries.childElementCount>=50;
  get("preview").disabled=locked||stale||!paused||!state.broker_connected||target.owner!=="live:"+state.owner;
  get("refresh").disabled=get("preview").disabled;
  get("confirm").hidden=!available||finished;
  get("confirm").textContent=flat?"重新核對並歸零":quick?"確認減少 "+(plan?.reduction??0)+" 股":"確認補登，保持暫停";
  get("back").textContent=quick?(applied?"完成":"關閉"):"回工作台";
  get("ack-label").hidden=quick||get("confirm").hidden;
  const needExtra=flat||(!quick&&!!plan&&(plan.unallocated>0||!plan.position_listed));
  get("extra-label").hidden=get("confirm").hidden||!needExtra;
  get("ack").disabled=get("extra").disabled=!ready;
  get("confirm").disabled=!ready||(!quick&&!get("ack").checked)||needExtra&&!get("extra").checked;
  get("status").hidden=!pending;
  get("status").disabled=busy;
  get("close").disabled=get("back").disabled=busy&&!!pending;
  get("login").hidden=applied||!!pending||target.owner==="live:"+state?.owner&&state.broker_connected;
  get("login").disabled=busy;
  for(const b of get("external").querySelectorAll("button"))b.disabled=locked||stale;
  if(!busy&&!pending&&!applied){
   if(stale)error.textContent="帳戶會話已變更，請關閉後重新開啟部位調整。";
   else if(!paused)error.textContent="策略狀態已變更，請先停止監控再重新查核。";
   else if(!state.broker_connected)error.textContent="請先連線並選擇這組策略所屬的正式帳戶。";
  }
 }

 function invalidate(){
  plan=null;get("ack").checked=get("extra").checked=false;
  result.hidden=true;result.replaceChildren();error.textContent="";sync();
 }

 function addTrade(data={}){
  const item=el("fieldset",undefined,"adjustment-entry");
  item.append(el("legend","成交明細"));
  const grid=el("div",undefined,"adjustment-grid");
  function field(name,label,options){
   const wrap=el("label",label),control=el(Array.isArray(options)?"select":"input");
   control.name=name;wrap.className="adjustment-"+name;
   if(Array.isArray(options)){
    for(const [value,text] of options){const o=el("option",text);o.value=value;control.append(o);}
   }else Object.assign(control,options);
   if(data[name]!=null)control.value=data[name];
   control.required=!["fee","reference"].includes(name);
   wrap.append(control);grid.append(wrap);
   return control;
  }
  field("side","買賣方向",[["","請選擇"],["buy","手動買進"],["sell","手動賣出"]]);
  field("quantity","成交股數",{type:"number",min:"1",max:"10000000",step:"1",placeholder:"整數股"});
  field("price","每股成交價 USD",{type:"number",min:"0.00000001",step:"any",placeholder:"實際成交價"});
  field("fee","這筆總費用 USD",{type:"number",min:"0",step:"any",placeholder:"未知留空"});
  field("time","成交時間（台灣）",{type:"datetime-local",step:"1"});
  field("settlement_currency","結算方式",[["unknown","待核對"],["MUT","外幣"],["TWD","台幣"]]);
  field("reference","券商單號（選填）",{type:"text",maxLength:64,placeholder:"成交回報上的單號",autocomplete:"off"});
  item.append(grid,button("移除此筆",()=>{
   item.remove();if(!entries.children.length)addTrade();invalidate();
  },"secondary adjustment-remove"));
  entries.append(item);invalidate();return item;
 }

 function values(){
  return Array.from(entries.children,item=>{
   const t=Object.fromEntries(fields.map(name=>[name,item.elements.namedItem(name).value.trim()]));
   t.quantity=Number(t.quantity);t.fee=t.fee||null;t.time+="+08:00";return t;
  });
 }

 function renderSummary(view){
  const delta=view.broker_quantity-view.allocated_before;
  const cards=el("div",undefined,"adjustment-cards");
  for(const [title,value] of [["券商帳戶持股",view.broker_quantity],["策略已分配合計",view.allocated_before],[target.params.name+" 持股",view.before.quantity],[delta<0?"分配超額":"未分配持股",Math.abs(delta)]]){
   const display=!view.position_listed&&title==="券商帳戶持股"?"報表未列":value+" 股";
   const card=el("div");card.append(el("span",title),el("strong",display));cards.append(card);
  }
  cards.lastChild.classList.toggle("imbalance",delta!==0);
  const note=el("p","台灣時間 "+adjustmentTime(view.checked_at)+" 查核。股數差額僅供核對，請按實際成交填寫。","help");
  get("summary").replaceChildren(cards,note);
  if(!view.position_listed)get("summary").append(el("p","庫存報表未列出此商品，暫按 0 股試算。請先核對是否已全部賣出。","notice"));
  if(view.positions.length>1)get("summary").append(el("p",view.positions.map(p=>p.name+" "+p.quantity+" 股").join("　"),"help"));
 }

 function renderQuantity(view){
  const summary=get("summary");
  if(view.applied){
   summary.replaceChildren(el("p","已調整為 "+view.after.quantity+" 股","adjustment-good"),
    el("p","策略保持暫停，未送單。要繼續監控，請先按「只對帳」。"));
   if(view.owner_confirmed_flat)summary.append(el("p","庫存報表未列此商品，已依你的清倉確認調整。未新增成交或賣出損益。","help"));
   return;
  }
  const other=view.allocated_before-view.before.quantity;
  const balance=view.position_listed?"券商持股 "+view.broker_quantity+" 股":"券商未列出持股";
  summary.replaceChildren(el("div",balance+(other?"，其他策略已分配 "+other+" 股":"")));
  if(view.flat_review){
   const f=view.flat_review;
   const trades=f.sales?("可核對的外部賣單 "+f.sales+" 筆，已成交 "+f.sold+" 股"+(f.all_filled?"（均全成）":"（含部分成交）")):"本次查無可比對的外部賣出成交";
   summary.append(el("p",trades+(f.bought?"，另有外部買進 "+f.bought+" 股":"")+"。","adjustment-evidence"),
    el("p","報表未列不代表已確認為零。請先到券商核對同帳戶的 "+view.symbol+" 持股與成交。","notice"));
   if(f.sales&&(f.sold!==view.before.quantity||f.bought||!f.all_filled)){
    summary.append(el("p","這批成交無法單獨對應本策略的全部股數。請逐筆核對，有疑問時先不要歸零。","notice"));
   }
   get("extra-label").querySelector("span").textContent="我已向券商確認 "+view.symbol+" 全數賣出且持股為 0 股，同意將這組網格的 "+view.before.quantity+" 股歸零。";
  }else if(!view.can_apply){
   summary.append(el("p","本策略目前 "+view.before.quantity+" 股。"+view.blocker));
   return;
  }
  const amounts=el("div",undefined,"adjustment-balance");
  function amount(label,qty){
   const item=el("div");
   item.append(el("span",label),el("strong",qty+" 股"));return item;
  }
  amounts.append(amount("目前股數",view.before.quantity),el("b","→"),amount("調整後",view.after.quantity));
  summary.append(amounts,el("div","只調整這組網格的股數，不會下單或新增成交。"),
   el("div",view.after.quantity?"保留每股成本、已實現損益和網格基準價。":"部位歸零，保留已實現損益和網格基準價。","help"));
  if(view.flat_review)summary.append(el("div","要計入這次賣出的損益，請先改用「補登買賣明細」。","help"));
 }

 function candidates(view){
  const section=get("external");section.replaceChildren();section.hidden=!view.external?.length;
  if(section.hidden)return;
  section.append(el("h3","券商當日成交 · 尚未連結網格"),el("p","核對歸屬後再填入。分筆價格不同時請按實際明細逐筆填寫。","help"));
  for(const t of view.external){
   const row=el("div",undefined,"adjustment-tools");
   row.append(el("span",sideName(t.side)+" "+t.quantity+" 股，總額 "+t.value+" USD · "+(t.reference||"無單號")+" · "+(t.time?adjustmentTime(t.time):"時間待核對")));
   if(t.side==="sell"||t.side==="buy")row.append(button("填入成交",()=>{
    const first=entries.firstElementChild;
    const empty=entries.childElementCount===1&&fields.every(k=>!first.elements.namedItem(k).value||k==="settlement_currency"&&first.elements.namedItem(k).value==="unknown");
    if(t.reference&&Array.from(entries.children).some(item=>item.elements.namedItem("reference").value===t.reference)){
     error.textContent="此單號已在下方明細中，請先核對。";return;
    }
    if(entries.childElementCount-Number(empty)+t.legs.length>50){error.textContent="一次最多填寫 50 筆成交。";return;}
    if(empty)first.remove();
    const added=t.legs.map(leg=>addTrade({side:t.side,quantity:leg.quantity,reference:t.reference,price:leg.price,
     time:leg.time?adjustmentTime(leg.time).replace(" ","T"):"",settlement_currency:["MUT","TWD"].includes(t.currency)?t.currency:"unknown"}));
    added[0].querySelector(t.legs[0].time?"[name=fee]":"[name=time]").focus();
   }));
   section.append(row);
  }
 }

 function showResult(view){
  const before=view.before,after=view.after;
  result.hidden=false;
  result.replaceChildren(el("h3",view.applied?"補登完成 · 保持暫停":"確認調整內容"),
   el("p",view.trades.map(t=>adjustmentTime(t.time)+"　"+sideName(t.side)+" "+t.quantity+" 股 × "+t.price+" USD，費用 "+(t.fee??"未知")+" · "+settlementLabel(t.settlement_currency)+(t.reference?" · "+t.reference:"")).join("\n"),"adjustment-trades"),
   table(["項目","調整前","調整後"],[
    ["本策略持股",before.quantity+" 股",after.quantity+" 股"],
    ["同商品已分配合計",view.allocated_before+" 股",view.allocated_after+" 股"],
    ["剩餘總成本 USD",usd(before.cost),usd(after.cost)],
    ["平均成本 USD",usd(before.average_cost),usd(after.average_cost)],
    ["累計已實現損益 USD",usd(before.realized),usd(after.realized)]
   ]));
  if(view.blocker)result.append(el("p",view.blocker,"error"));
  else if(!view.position_listed)result.append(el("p","券商庫存報表未列出此商品，調整後本機同商品合計 0 股。","notice"));
  else result.append(el("p","券商持股 "+view.broker_quantity+" 股，調整後未分配 "+view.unallocated+" 股。",view.unallocated?"notice":"adjustment-good"));
  if(!after.fees_complete||!after.time_complete||after.cost==null||after.realized==null)
   result.append(el("p","成本、費用或成交時間尚未完整核對，相關損益為暫估或未知。","notice"));
  result.append(el("p","依單號核對當日方向、股數與金額 "+view.verified_count+" / "+view.trades.length+" 筆。其餘依你填寫的明細入帳。","help"));
  if(view.applied)result.append(el("p","已寫入「成交」與「成本損益」。請返回工作台按「只對帳」核對，監控需另行啟動。","adjustment-good"));
  else result.append(el("p","預覽有效 3 分鐘。確認後會重新查核，網格基準維持不變。","help"));
  get("extra-label").querySelector("span").textContent=view.position_listed?
   "我已核對剩餘 "+view.unallocated+" 股屬於策略外持股，保留未分配。":
   "券商庫存報表未列出此商品。我已另外確認所有持股都已賣出，券商持股為 0 股。";
  result.focus({preventScroll:true});
  dialog.scrollTop=0;
 }

 async function run(fn){
  if(busy)return;
  busy=true;error.textContent="";sync();
  try{await fn();}
  catch(e){
   invalidate();error.textContent=e.message+(pending?(quick?" 請查詢本次調整結果，避免重複操作。":" 請先查詢本次入帳結果，避免重複補登。"):"");
   if(dialog.open)error.scrollIntoView({block:"nearest"});
  }finally{busy=false;sync();}
 }

 async function inspect(preview=false){
  const trades=preview?values():null;
  invalidate();
  get("external").hidden=true;
  if(quick)get("summary").replaceChildren();
  const view=await command("position_adjustment",{strategy_id:target.id,...(quick?{align:true}:{trades})});
  if(!dialog.open)return;
  if(!sameSession()||view.context.owner!==context.owner||view.context.generation!==context.generation)
   throw Error("帳戶會話已變更，請重新開啟。");
  if(quick){
   if(!view.align)throw Error("請重新開啟新版工作台。");
   plan=view;renderQuantity(view);dialog.scrollTop=0;return;
  }
  renderSummary(view);
  if(preview){
   plan=view;get("external").hidden=true;sync();showResult(view);
  }else candidates(view);
 }

 async function complete(receipt){
  if(!receipt?.applied||receipt.operation_id!==pending||receipt.strategy_id!==target.id||!!receipt.align!==quick)
   throw Error("查詢結果與本次調整不符，請核對策略持股。");
  applied=true;pending=null;plan=null;
  form.hidden=true;get("refresh").hidden=true;get("external").hidden=true;
  if(quick)renderQuantity(receipt);
  else{
   get("summary").replaceChildren(el("p",adjustmentTime(receipt.completed_at)+" 入帳 · "+receipt.name+" · "+receipt.symbol,"help"));
   showResult(receipt);
  }
  sync();
  await refresh();
 }

 async function confirm(){
  const flat=quick&&!!plan?.flat_review;
  if((!plan?.can_apply&&!flat)||!sameSession()||(flat&&!get("extra").checked))return;
  if(!quick&&(!get("ack").checked||(plan.unallocated||!plan.position_listed)&&!get("extra").checked))return;
  pending=plan.operation_id;sync();
  const payload={strategy_id:target.id,operation_id:pending,version:plan.version,confirm:true};
  if(quick){payload.align=true;if(flat)payload.acknowledge_flat=true;}
  else Object.assign(payload,{trades:plan.trades,acknowledge_unallocated:get("extra").checked});
  let receipt;
  try{receipt=await command("position_adjustment",payload);}
  catch(e){
   if(!quick)throw e;
   // Resolve a lost response by reading the result, never by replaying the change.
   const response=await command("position_adjustment_status",{operation_id:pending});
    if(!response.found){pending=null;invalidate();get("summary").replaceChildren();throw e;}
   receipt=response.receipt;
  }
  await complete(receipt);
 }

 async function status(){
  const response=await command("position_adjustment_status",{operation_id:pending});
  if(response.found)return complete(response.receipt);
  pending=null;invalidate();error.textContent="未查到本次調整結果，請重查庫存。";
 }

 function open(s){
  if(busy)return;
  if(pending){
   if(!dialog.open)dialog.showModal();
   error.textContent="上一筆調整尚未確認結果，請先查詢調整結果。";sync();return;
  }
  target=s;context={owner:state.owner,generation:state.generation};
  applied=false;quick=!!state.inventory_reduction_supported;
  get("title").textContent="部位調整 · "+s.params.name+"（"+s.params.symbol+"）";
  get("summary").replaceChildren(el("p","本策略目前 "+(position(s.id)?.quantity??0)+" 股。","help"));
  get("external").hidden=true;get("refresh").hidden=false;form.hidden=false;
  entries.replaceChildren();get("external").replaceChildren();invalidate();
  if(!quick)addTrade();
  if(!dialog.open)dialog.showModal();
  dialog.scrollTop=0;sync();
  if(s.owner!=="live:"+state?.owner)error.textContent="請登入並選擇這組策略所屬帳戶，再開啟部位調整。";
  else run(()=>inspect());
 }

 form.addEventListener("submit",e=>{e.preventDefault();run(()=>inspect(true));});
 form.addEventListener("input",()=>{if(!busy)invalidate();});
 form.addEventListener("change",()=>{if(!busy)invalidate();});
 get("add").onclick=()=>addTrade().querySelector("select").focus();
 get("refresh").onclick=()=>run(()=>inspect());
 get("toggle").onclick=()=>run(async()=>{
  quick=!quick;get("summary").replaceChildren();
  if(!quick&&!entries.children.length)addTrade();
  await inspect();
 });
 get("edit").onclick=()=>{
  invalidate();entries.querySelector("select")?.focus();
  get("external").hidden=!get("external").childElementCount;
 };
 get("confirm").onclick=()=>run(confirm);
 get("status").onclick=()=>run(status);
 get("ack").onchange=get("extra").onchange=sync;
 get("help").onclick=()=>showHelp("adjustment");
 get("login").onclick=()=>{dialog.close();$("login-open").click();};
 get("close").onclick=get("back").onclick=()=>dialog.close();
 dialog.addEventListener("cancel",e=>{if(busy&&pending)e.preventDefault();});
 return {open,sync};
})();
function openPositionAdjustment(s){positionAdjustmentUI.open(s);}
function renderPositionAdjustmentState(){positionAdjustmentUI.sync();}
