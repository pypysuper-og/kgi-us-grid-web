"use strict";
const GridIntraday=(()=>{
  const id=k=>document.getElementById("intraday"+k);
  const node=(tag,text)=>{const n=document.createElement(tag);if(text!=null)n.textContent=text;return n;};
  const dialog=id("Dialog"),result=id("Results"),select=id("Grid"),rows=id("Rows");
  const fields={},labels={anchor:"原錨點",inventory:"起始持股",quantity:"每筆股數",reference:"情境行情（選填）",
    lower_price:"下界 USD",upper_price:"上界 USD",gap:"固定格距 USD",start_price:"起始價 USD"};
  let serial=0;
  function invalidate(){
    ++serial;result.replaceChildren();id("Error").textContent="";
    id("Run").textContent=rows.value.trim()?"試算並逐筆核對":"試算啟動情境";
    id("Run").disabled=false;
  }
  for(const [key,title] of Object.entries(labels)){
    const label=node("label",title),field=node("input");
    field.name=key;field.type="number";field.autocomplete="off";
    field.step=key==="inventory"||key==="quantity"?"1":key==="reference"?"any":"0.01";
    field.min=key==="inventory"?"0":"0.000001";field.addEventListener("input",invalidate);
    if(key==="reference")field.placeholder="留空用有效行情";
    fields[key]=field;label.append(field);id("Fields").append(label);
  }
  function replay(view){
    const wrap=node("div"),table=node("table"),head=node("thead"),body=node("tbody"),line=node("tr");
    for(const text of ["時間","原錨點","觸發行情","方向","限價 → 錨點","成交價","持股"])line.append(node("th",text));
    head.append(line);table.append(head,body);wrap.className="intraday-table";wrap.append(table);
    for(const r of view.steps){
      const tr=node("tr");
      for(const v of [r.time,r.anchor,r.trigger,r.side==="buy"?"買進":"賣出",r.limit,r.fill,r.inventory])tr.append(node("td",v));
      body.append(tr);
    }
    const receipt=node("section");receipt.className="intraday-receipt";
    receipt.append(node("h3","盤中逐筆回放 · 已核對 "+view.steps.length+" 筆全成"),
      node("p","最終錨點 "+view.anchor+"　下一買點 "+(view.next_buy??"—")+"　賣點 "+(view.next_sell??"—")+"　持股 "+view.inventory+" 股"),
      node("p","委託限價合計 USD "+view.limit_total+"　成交合計 USD "+view.fill_total+"（未計費用）"),
      node("small","依貼入資料核對舊有成交。買進 USD "+view.buy_value+" · 賣出 USD "+view.sell_value+"。不寫入帳本。"));
    if(view.blocked){const problem=node("p","第 "+view.blocked.index+" 筆停止核對 · "+view.blocked.reason+"。合計只含已核對的部分。");problem.setAttribute("role","alert");receipt.append(problem);}
    receipt.append(wrap);return receipt;
  }
  function present(view){
    result.replaceChildren();
    if(view.replay)result.append(replay(view.replay));
    if(view.current){
      result.append(node("h3","目前網格 · "+view.symbol),StartupView.panel(view.current,{compact:true}));
    }
    result.append(node("h3","情境比較 · 固定行情"),StartupView.panel(view.comparison,{edit:true,mode:"lab"}));
  }
  async function loadGrid(refresh=false){
    if(!refresh)rows.value="";
    invalidate();
    if(!refresh)for(const f of Object.values(fields))f.value="";
    id("Refresh").disabled=!select.value;
    if(!select.value){id("Basis").textContent="手動情境採雙向交易。情境行情留白時，使用回放第一筆觸發價。";return;}
    const task=serial;
    id("Basis").textContent="讀取已選帳戶的網格與庫存…";
    try{
      const view=await GridLabArchive.api("startup",{strategy_id:select.value});
      if(task!==serial||!dialog.open)return;
      for(const [k,v] of Object.entries(view.values))fields[k].value=v;
      id("Basis").textContent="已帶入 "+view.symbol+" 第 "+view.revision+" 版。調整上方欄位只改情境。若貼入逐筆紀錄，留空行情採回放首筆，否則使用工作台有效行情。";
      if(rows.value.trim()||fields.reference.value)await run();
      else present(view);
    }catch(e){if(task===serial){id("Basis").textContent="尚未取得網格，請重新帶入。";id("Error").textContent=e.message;}}
  }
  async function run(){
    const task=++serial;id("Run").disabled=true;id("Error").textContent="";
    const request={replay:rows.value};
    if(select.value)request.strategy_id=select.value;
    for(const [k,f] of Object.entries(fields)){
      if(f.value!=="")request[k]=k==="quantity"||k==="inventory"?Number(f.value):f.value;
      else if(k!=="reference"){id("Error").textContent="請填寫"+labels[k];id("Run").disabled=false;f.focus();return;}
    }
    try{
      const view=await GridLabArchive.api("startup",request);
      if(task!==serial||!dialog.open)return;
      present(view);result.scrollIntoView({block:"start"});
    }catch(e){if(task===serial){result.replaceChildren();id("Error").textContent=e.message;}}
    finally{if(task===serial)id("Run").disabled=false;}
  }
  async function open(){
    dialog.showModal();
    if(select.options.length>1||Object.values(fields).some(f=>f.value))return;
    await loadGrid();
    try{
      const {grids}=await GridLabArchive.api("grids");
      if(!dialog.open)return;
      for(const row of grids)select.add(new Option(row.name+" · "+row.symbol+" · "+row.inventory+" 股",row.strategy_id));
    }catch(e){id("Error").textContent=e.message;}
  }
  select.onchange=()=>loadGrid();id("Refresh").onclick=()=>loadGrid(true);
  id("Open").onclick=open;id("Close").onclick=()=>dialog.close();
  id("Run").onclick=run;rows.oninput=invalidate;
  dialog.addEventListener("close",()=>{++serial;id("Run").disabled=false;});
  return {open};
})();
