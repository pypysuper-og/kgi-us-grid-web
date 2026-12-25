"use strict";
// The workbench owns consent. The copied text contains only local tool discovery.
const GridAgent = (() => {
  if (location.pathname.startsWith("/showcase")) return null;
  const entry=button("AI",()=>open(),"ghost");
  entry.id="agent-open";
  entry.title="連接自己的 AI Agent";
  $("manual-open").before(entry);
  const dialog=el("dialog");
  dialog.id="agent-dialog";
  dialog.setAttribute("aria-labelledby","agent-title");
  // Static markup only. Strategy names, server results and instructions use textContent.
  dialog.innerHTML=
  '<div class="dialog-head"><h2 id="agent-title">連接自己的 AI</h2><span id="agent-help"></span><button type="button" id="agent-close" class="ghost">關閉視窗</button></div>'+
  '<div id="agent-state" role="status"></div><p id="agent-error" role="alert"></p>'+
  '<p id="agent-preview-time" hidden></p>'+
  '<button id="agent-queue" type="button" class="secondary" hidden></button>'+
  '<div id="agent-inbox" hidden></div>'+
  '<section id="agent-link" hidden>'+
  '<button class="primary" id="agent-copy">複製連線指引</button><span id="agent-feedback" role="status"></span>'+
  '<p>第一次貼給能在這台電腦執行命令的 Agent。接通後，回到對話告訴它要做什麼。記得入口就能直接用。</p>'+
  '<details id="agent-full"><summary>查看連線指引</summary><textarea id="agent-text" aria-label="連線指引" readonly rows="5"></textarea></details></section>'+
  '<div id="agent-form"><div class="agent-pair"><label>開放模式<select id="agent-mode"><option value="demo">離線展示</option><option value="paper">行情模擬</option><option value="live">正式交易</option></select></label>'+
  '<label>連線權限期限<select id="agent-minutes"><option value="0">至關閉 MCP</option><option value="15">15 分鐘</option><option value="60">60 分鐘</option></select></label></div>'+
  '<div class="agent-group-heading"><h3 id="agent-groups-title">權限群組 · 可複選</h3><button id="agent-read-only" class="ghost" type="button">僅保留網格查詢</button></div>'+
  '<p id="agent-group-hint"></p><div id="agent-groups" role="group" aria-labelledby="agent-groups-title"></div>'+
  '<div id="agent-monitor"></div><p id="agent-account-note" role="status" hidden></p>'+
  '<div class="agent-task-check"><label for="agent-task">檢查權限</label>'+
  '<select id="agent-task"><option value="research">獨立研究</option><option value="study_grids">研究既有網格</option>'+
  '<option value="merge">查核與整併</option><option value="start">啟動監控</option></select>'+
  '<span id="agent-task-note" role="status"></span><button type="button" class="ghost" id="agent-locate">查看缺項</button></div>'+
  '<details id="agent-options"><summary>逐項權限與網格範圍 <span id="agent-summary"></span></summary>'+
  '<div id="agent-caps"></div><div class="agent-pair"><label>商品代號（留空不限）<input id="agent-symbols" placeholder="多個以逗號分隔"></label>'+
  '<label>本次最多新增幾組<input id="agent-limit" type="number" min="0" max="15" step="1" value="1"></label></div>'+
  '<label class="agent-check"><input id="agent-all" type="checkbox" checked>此模式的全部網格與後續新增網格</label><div id="agent-grids" hidden></div>'+
  '<p>取消全選可指定既有網格。本次 Agent 新增的網格會自動納入。變更權限後舊提案失效，已啟動的監控會繼續。</p></details>'+
  '<p id="agent-privacy">僅限本機。這台電腦同一使用者的其他程式也可能使用此入口。外部 Agent 可能把開放的資料傳給它的模型服務。</p>'+
  '<p id="agent-risk" hidden>正式交易仍須在工作台核准。啟動監控後可能自動送出實單。請只連接受信任的 Agent，勿開放桌面代按或無限制操作權。</p></div>'+
  '<details id="agent-log"><summary>最近活動</summary><div id="agent-events"></div></details>'+
  '<div class="agent-actions"><button class="danger" id="agent-off" hidden>關閉 MCP</button><button class="primary" id="agent-start">啟動 MCP</button></div>';
  document.body.append(dialog);
  const review=el("dialog");
  review.id="agent-review-dialog";
  review.setAttribute("aria-labelledby","agent-review-title");
  review.innerHTML=
    '<header><div><div id="agent-review-count"></div><h2 id="agent-review-title">確認 AI 計畫</h2></div>'+
    '<button id="agent-later" type="button" class="ghost" autofocus>稍後處理</button></header>'+
    '<section id="agent-review"></section><p id="agent-review-error" role="alert"></p>'+
    '<div class="agent-decision"><button id="agent-reload" class="ghost" type="button" hidden>更新總計畫</button><div id="agent-choices"></div></div>';
  document.body.append(review);
  let current=[],shown=new Set();
  const keyOf=card=>[card.plan_id,card.status,card.stage,card.attempt,card.stage_at].join("/");
  const phases={owner_review:"待本人核准",live_settings:"待確認實單設定",ready_to_check:"待查核",
    checking:"對帳中",discrepancy:"有差異待處理",final_confirmation:"待最終確認",rechecking:"啟動前複查中"};
  const noticeKeys=new Set();
  function notice(card,kind){
    if(!GridProgress.foreground()||!card)return;
    const key=keyOf(card)+"/"+kind;
    if(noticeKeys.has(key))return;
    noticeKeys.add(key);
    post("notice",{plan_id:card.plan_id,stage_at:card.stage_at,kind,revision:data.revision}).catch(()=>noticeKeys.delete(key));
  }
  function sameReview(first,card){
    return first.status===card.status&&(!first.group?.length||first.group.includes(card.plan_id));
  }
  const mayShow=()=>!startIntent&&GridProgress.foreground()&&
    !document.querySelector("dialog[open]:not(#agent-dialog)")&&
    !document.activeElement?.matches("input:not([type=checkbox]),textarea,select,[contenteditable=true]");
  function defer(){
    for(const card of data?.cards||[])shown.add(keyOf(card));
    current=[];
    review.close();
  }
  $("agent-later").onclick=defer;
  review.addEventListener("cancel",e=>{e.preventDefault();if(!busy)defer();});
  $("agent-queue").onclick=()=>{if(!busy&&data?.cards.length)showPlan(data.cards[0]);};
  $("agent-reload").onclick=()=>{if(!busy&&current.length)showPlan(current[0]);};
  $("agent-help").append(helpButton("agent"));
  // Additional history is always a separate opt-in. A group can borrow query
  // permissions, but turning it off must leave the user's own grants intact.
  const linkedCaps=new Set();
  function groups(){
    const live=mode()==="live";
    return [
      ["read","查看網格","清單、設定與試算",["read"]],
      ["positions","持股與帳務","股數、成本、損益與成交",["positions","cost","history"]],
      ["lab","網格實驗室","執行研究、查看本次結果",["lab"],[],["lab_history"]],
      ["edit","網格與草稿","新增、修改、重設錨點與草稿增刪",["create","edit","reset","draft","delete_draft"]],
      ["handoff","部位交接與整併",live?"股數、成交、調減、補登與封存":"含股數、結束模擬與封存",
        ["handoff","archive",live?"adjust":"exit"],live?["positions","history"]:["positions"]],
      ["stop","停止與撤單","停止新單、申請撤銷未成交單",["stop","cancel"]],
      live?["live","申請啟動實單","啟動前須由本人在工作台確認",["live"]]:
        ["simulate","啟動模擬","允許 Agent 啟動模擬監控",["simulate"]]
    ];
  }
  const actions={create:"新增網格",edit:"修改網格",start:"啟動監控",stop:"停止新單",archive:"封存網格",restore:"還原網格",
    handoff:"交接部位",merge:"交接部位並封存來源",simulation_exit:"結束模擬並封存",reduce:"只調減股數",
    record_trades:"補登實際成交",delete_draft:"刪除草稿",save_draft:"儲存草稿"};
  const fields={name:"名稱",symbol:"商品",direction:"方向",start_price:"起始價",gap:"格距",gap_unit:"格距單位",
    lower_price:"下界",upper_price:"上界",quantity:"每筆股數",min_inventory:"至少保留",max_inventory:"最多持股",
    initial_inventory:"期初持股",initial_cost:"期初成本",max_order_value:"每筆金額上限",daily_buy_limit:"每日買入上限",
    end_date:"台灣停止日",currency:"結算",quote_max_age:"報價有效秒數",pause_buys_below_lower:"跌破下界停買"};
  let data=null,busy=false,lastEvent="",seenRevision=-1,refreshing=false;
  const post=(path,body={})=>request("/api/agent/"+path,{method:"POST",body:JSON.stringify(body)});
  const caps=()=>Array.from($("agent-caps").querySelectorAll("input:checked"),n=>n.value);
  const mode=()=>$("agent-mode").value;
  const all=()=>$("agent-all").checked;

  function setBusy(on){
    busy=on;
    $("agent-form").inert=on;
    $("agent-review").inert=on;
    $("agent-choices").inert=on;
    $("agent-reload").disabled=$("agent-later").disabled=on;
    $("agent-start").disabled=on;
    $("agent-copy").disabled=on;
  }
  function checkbox(value,label,checked,fn){
    const node=el("label",undefined,"agent-check"),input=el("input");
    input.type="checkbox";input.value=value;input.checked=checked;
    if(fn)input.addEventListener("change",fn);
    node.append(input,el("span",label));return node;
  }
  function gridOptions(ids){
    $("agent-all").checked=ids===null;
    $("agent-grids").hidden=all();
    $("agent-grids").replaceChildren();
    const owner=mode()==="demo"?"demo":mode()+":"+state?.owner;
    for(const s of state?.strategies||[]){
      if(s.mode===mode()&&s.owner===owner)$("agent-grids").append(checkbox(s.id,s.params.name+" · "+s.params.symbol+" · "+stateNames[s.status],ids?.includes(s.id)));
    }
    if(!$("agent-grids").children.length)$("agent-grids").append(el("p",mode()!=="demo"&&!state?.owner?
      "選定帳戶後可指定網格。現在取消全選，將不開放任何既有網格。":"尚無此模式的網格。"));
  }
  function checkTask(){
    const task=$("agent-task").value,required=data.task_caps[mode()][task];
    const chosen=caps(),missing=required.filter(k=>!chosen.includes(k));
    const label=$("agent-task-note"),locate=$("agent-locate");
    label.classList.toggle("missing",!!missing.length);
    label.textContent=missing.length?"尚缺 "+missing.map(k=>data.labels[k]).join("、"):
      (data.enabled?"權限已開放":"權限已選齊，啟動 MCP 後生效")+
      (!data.account_ready&&(mode()!=="demo"||task==="research"||task==="study_grids")?" · 執行前請登入選帳":
       task==="merge"||task==="start"&&mode()==="live"?" · 仍須本人確認":"");
    locate.hidden=!missing.length;
    locate.onclick=()=>{
      if(!missing.length)return;
      $("agent-options").open=true;
      $("agent-cap-"+missing[0]).focus();
    };
  }
  $("agent-task").onchange=checkTask;
  function summary(){
    const history=$("agent-cap-lab_history");
    history.disabled=!$("agent-cap-lab").checked;
    if(history.disabled)history.checked=false;
    const chosen=caps();
    let partial=false;
    for(const [key,,note,keys,needs=[]] of groups()){
      const group=$("agent-group-"+key);
      const selected=keys.filter(k=>chosen.includes(k)),n=selected.length;
      const linked=n>0&&selected.every(k=>linkedCaps.has(k));
      const missing=n?needs.filter(k=>!chosen.includes(k)):[];
      const pressed=n===keys.length&&!missing.length?"true":n?"mixed":"false";
      partial||=pressed==="mixed"&&!linked;
      group.setAttribute("aria-pressed",pressed);
      group.querySelector(".agent-mark").textContent=linked?"連動":pressed==="true"?"開":pressed==="mixed"?"部分":"關";
      group.querySelector("small").textContent=linked?(linkedCaps.has("history")?"交接已含股數與成交，點選加開成本":"交接已含股數，點選加開成本與成交"):
        missing.length?"尚缺 "+missing.map(k=>data.labels[k]).join("、"):
        key==="lab"&&history.checked?"本次及過往研究，含手動與 CSV":note;
    }
    $("agent-group-hint").textContent=(data.enabled?"點選後立即生效，舊提案會失效。":"點選方塊切換，按「啟動 MCP」後生效。")+
      (partial?"「部分」可點選全開，或展開微調。":"");
    $("agent-summary").textContent=chosen.length?"已選 "+chosen.length+" 項":"目前沒有開放功能";
    const hint=$("agent-account-note");
    const lab=chosen.includes("lab"),demo=mode()==="demo";
    hint.hidden=data.account_ready||(!lab&&demo)||!chosen.length;
    hint.textContent=demo?"可先開放實驗室。登入 SuperPy 並選定帳戶後才能研究，離線展示仍可使用。":
      "可先授權。登入 SuperPy 並選定帳戶後，本次權限會套用到該帳戶。";
    if(lab&&demo&&data.account_ready){
      hint.hidden=false;
      hint.textContent="離線展示可用教學資料和 CSV。取 SuperPy 日線請選「行情模擬」。";
    }
    checkTask();
    $("agent-risk").hidden=mode()!=="live";
    $("agent-start").textContent=data.enabled?"套用範圍與時間":"啟動 MCP";
  }
  function selectCaps(selected,linked=[]){
    linkedCaps.clear();
    for(const cap of linked)linkedCaps.add(cap);
    $("agent-caps").replaceChildren();
    $("agent-groups").replaceChildren();
    $("agent-monitor").replaceChildren();
    for(const [key,label,note,keys,needs=[],extra=[]] of groups()){
      const group=button(undefined,()=>changeCaps(keys,group.getAttribute("aria-pressed")!=="true",needs),"agent-group");
      group.id="agent-group-"+key;
      group.append(el("span",label,"agent-name"),el("span","","agent-mark"),el("small",note));
      $(key==="live"||key==="simulate"?"agent-monitor":"agent-groups").append(group);
      const section=el("fieldset");section.append(el("legend",label));
      for(const cap of [...keys,...extra]){
        const box=checkbox(cap,data.labels[cap],selected.includes(cap),()=>changeCaps([cap],box.firstChild.checked));
        box.firstChild.id="agent-cap-"+cap;
        section.append(box);
      }
      $("agent-caps").append(section);
    }
    summary();
  }
  async function changeCaps(keys,on,needs=null){
    $("agent-error").textContent="";
    const box=k=>$("agent-cap-"+k);
    for(const key of keys){
      linkedCaps.delete(key);
      box(key).checked=on;
    }
    if(on){
      for(const key of needs||[])if(!box(key).checked){
        linkedCaps.add(key);
        box(key).checked=true;
      }
    }else{
      const required=new Set();
      if(box("handoff").checked||box("exit")?.checked||box("adjust")?.checked)required.add("positions");
      if(box("adjust")?.checked)required.add("history");
      // Explicit fine-grained revocation takes priority over group prerequisites.
      if(needs)for(const key of keys)if(required.has(key)){
        linkedCaps.add(key);
        box(key).checked=true;
      }
      for(const key of linkedCaps)if(!required.has(key)){
        box(key).checked=false;
        linkedCaps.delete(key);
      }
    }
    summary();
    if(data.enabled)await save(false,true);
  }
  $("agent-read-only").onclick=async()=>{
    $("agent-error").textContent="";
    selectCaps(["read"]);
    if(data.enabled)await save(false,true);
  };
  $("agent-mode").onchange=()=>{$("agent-error").textContent="";selectCaps(["read"]);gridOptions(null);};
  $("agent-all").onchange=()=>{$("agent-grids").hidden=all();};
  $("agent-close").onclick=()=>dialog.close();

  const permissions=()=>({capabilities:caps(),linked_queries:[...linkedCaps]});
  function config(){
    const limit=$("agent-limit");
    if(!limit.value||!limit.checkValidity())throw Error("本次新增數量請填 0 到 15 的整數。");
    const symbols=[...new Set($("agent-symbols").value.toUpperCase().split(/[，,\s]+/).filter(Boolean))];
    return {mode:mode(),...permissions(),symbols,new_limit:Number(limit.value),minutes:Number($("agent-minutes").value),
      strategy_ids:all()?null:Array.from($("agent-grids").querySelectorAll("input:checked"),n=>n.value)};
  }
  function connection(s){
    if(!s.enabled)return "MCP 尚未開啟";
    return (s.last_seen?"最近接通 "+timeLabel(s.last_seen):"MCP 已就緒，等待 Agent")+
      (s.awaiting_account?" · 待登入選帳":"")+
      (s.remaining==null?" · 至關閉 MCP":" · 剩餘 "+Math.ceil(s.remaining/60)+" 分鐘");
  }
  function timing(s){
    const timer=$("agent-preview-time"),p=s.unsubmitted;
    timer.hidden=!p;
    timer.textContent=p?"未送審 "+p.count+" 份 · "+(p.count>1?"最早到期 ":"")+p.short_id+
      " · 預覽剩餘 "+(p.seconds||"不到 1")+" 秒。送審後，本人審閱不倒數，仍需有效授權。":"";
  }
  function display(s,reset=true){
    const readinessChanged=data?.account_ready!==s.account_ready;
    data=s;
    timing(s);
    $("agent-form").hidden=false;
    $("agent-start").disabled=busy;
    $("agent-state").textContent=connection(s);
    $("agent-link").hidden=$("agent-off").hidden=!s.enabled;
    $("agent-mode").disabled=s.enabled;
    $("agent-text").value=s.instruction;
    if(reset){
      $("agent-feedback").textContent="";
      const a=s.access||{mode:"demo",minutes:0,capabilities:["read"],symbols:[],new_limit:1,strategy_ids:null};
      $("agent-mode").value=a.mode;
      $("agent-minutes").value=a.minutes;
      $("agent-symbols").value=a.symbols.join(", ");
      $("agent-limit").value=a.new_limit;
      selectCaps(a.capabilities,a.linked_queries);gridOptions(a.strategy_ids);
    }else if(readinessChanged)summary();
    const logs=$("agent-events");
    logs.replaceChildren();
    for(const e of s.events){
      const type={denied:"拒絕存取",configured:"設定已套用",closed:"已關閉",pending:"送達工作台",displayed:"已顯示提示",opened:"已開啟審核",superseded:"新版已取代",live_check:"實單查核",deferred:"稍後確認",rejected:"本人拒絕",approved:e.final?"本人最終確認":"本人核准",apply:"開始處理",result:"處理結果",research:"研究"}[e.kind]||e.kind;
      logs.append(el("p",[timeLabel(e.at),type,e.plan_id?.slice(0,8),s.labels[e.capability]||actions[e.action]||(e.action==="batch"?"總計畫":""),phases[e.status]||e.status||e.reason].filter(Boolean).join(" · ")));
    }
    if(!s.events.length)logs.append(el("p","尚無操作。"));
    renderCards(s);
  }
  async function open(){
    if(!state||!token)return toast("工作台仍在準備，請稍後再試。");
    if(busy)return;
    $("agent-form").hidden=$("agent-link").hidden=$("agent-off").hidden=true;
    $("agent-mode").disabled=$("agent-start").disabled=true;
    $("agent-state").textContent="正在讀取權限…";
    $("agent-error").textContent="";
    $("agent-full").open=false;
    $("agent-options").open=false;
    $("agent-log").open=false;
    if(!dialog.open)dialog.showModal();
    dialog.scrollTop=0;
    await readView(true);
  }
  async function readView(reset){
    if(refreshing)return;
    refreshing=true;
    try{
      const s=await post("view");
      if(!busy&&(!data||s.revision>=data.revision))display(s,reset||$("agent-form").hidden||data?.revision!==s.revision);
    }catch(e){$("agent-error").textContent=e.message;}
    finally{refreshing=false;}
  }
  async function save(off=false,permissionsOnly=false){
    if(busy||!data)return;
    setBusy(true);$("agent-error").textContent="";
    try{
      const access=off?null:permissionsOnly?{...data.access,...permissions()}:config();
      const s=await post("config",{revision:data.revision,access});
      display(s,!permissionsOnly);
      if(off)toast("已關閉 MCP。既有監控和未成交單不受影響。");
      else $("agent-feedback").textContent="權限已生效";
      observe(s);
    }catch(e){
      $("agent-error").textContent=e.message;
      linkedCaps.clear();
      try{display(await post("view"));}catch{$("agent-link").hidden=true;}
    }finally{setBusy(false);}
  }
  $("agent-start").onclick=()=>save();
  $("agent-off").onclick=()=>save(true);
  $("agent-copy").onclick=async()=>{
    const area=$("agent-text"),snapshot=data;
    if(!data?.enabled||!area.value)return;
    let ok=false;
    try{await navigator.clipboard.writeText(area.value);ok=true;}catch{
      if(snapshot!==data||!dialog.open)return;
      $("agent-full").open=true;area.focus();area.select();
      try{ok=document.execCommand("copy");}catch{}
    }
    $("agent-feedback").textContent=ok?"已複製，請貼給 Agent":"已選取指引，請按 Ctrl+C";
  };

  function renderCards(s){
    const ids=new Set(s.cards.map(keyOf));
    shown=new Set([...shown].filter(id=>ids.has(id)));
    $("agent-queue").hidden=!s.pending;
    const first=s.cards[0],group=first?s.cards.filter(c=>sameReview(first,c)):[];
    $("agent-queue").textContent="檢視總計畫（"+group.reduce((n,c)=>n+c.items.length,0)+" 項）";
    const inbox=$("agent-inbox");inbox.hidden=!s.pending;inbox.replaceChildren();
    if(s.pending){
      inbox.append(el("p","審閱不倒數。處理後告訴 Agent，讓它查原計畫。"+(s.remaining==null?"":"本次另設連線權限期限。")));
      for(const card of s.cards){
        notice(card,"displayed");
        const names=card.items.map(i=>i.details.grid?.name||i.details.after?.name||actions[i.action]||"計畫");
        const label=[phases[card.stage],names.join("、"),card.items.length+" 項",card.plan_id.slice(0,8)].join(" · ");
        inbox.append(button(label,()=>{if(!busy)showPlan(card);},"ghost"));
      }
    }else noticeKeys.clear();
    if(review.open&&current.length&&current.every(c=>ids.has(keyOf(c)))){
      const extra=s.cards.filter(c=>sameReview(current[0],c)).length-current.length;
      $("agent-reload").hidden=extra===0;
      $("agent-reload").textContent="另有 "+extra+" 份新提案，更新總計畫";
      return;
    }
    if(review.open){review.close();current=[];}
    $("agent-choices").replaceChildren();
    $("agent-review").replaceChildren();
    const next=s.cards.find(c=>c.status==="pending"&&!shown.has(keyOf(c)));
    if(next&&mayShow())showPlan(next);
  }
  function targetName(d){
    const p=d.after||d.before;
    return [p?.symbol||d.grid?.symbol,p?.name||d.grid?.name||d.draft?.title].filter(Boolean).join(" · ");
  }
  function headline(item,live){
    const d=item.details,p=d.after||d.before;
    if(live)return "啟動實單監控";
    if(d.cancel)return "停止新單並嘗試撤單";
    let text=(d.pause_first?"暫停後":"")+actions[item.action];
    if(d.reset_anchor)text+="，重設基準為 "+d.anchor;
    if(d.start&&item.action!=="start")text+=d.mode==="live"?"，申請啟動實單":"並啟動模擬";
    if(!d.start&&["create","edit","restore"].includes(item.action))text+="，保持暫停";
    if(d.change?.source){
      const v=d.change;
      text+=" → "+v.target.name+" · ";
      text+=v.replace_duplicate?"更正重複期初，保留 "+v.target_after+" 股":
        v.source.quantity+" ＋ "+v.target.quantity+" → "+v.target_after+" 股";
      text+=" · 接管成本 "+(v.target_cost_after==null?"未知":"USD "+v.target_cost_after);
    }
    if(d.change?.before)text+=" "+d.change.before.quantity+" → "+d.change.after.quantity+" 股";
    if(item.action==="stop"&&!d.cancel)text+="，保留未成交單";
    if(item.action==="simulation_exit")text+="（"+d.quantity+" 股）";
    if(p&&(d.start||d.after))text+=" · 每筆 "+p.quantity+" 股";
    return text;
  }
  function overview(items,live){
    const parts=[],counts=new Map();
    for(const item of items){
      const key=item.action;
      if(!live&&key!=="start")counts.set(key,(counts.get(key)||0)+1);
    }
    for(const [key,count] of counts)parts.push(actions[key]+" "+count+" 項");
    const starts=items.filter(i=>i.details.start).length;
    if(starts)parts.push((items[0].details.mode==="live"?"實單監控":"模擬監控")+" "+starts+" 組");
    return parts.join("　·　");
  }
  function showPlan(first){
    if(GridProgress.working(first))return toast("工作台正在查核這批網格，請查看進度。");
    const cards=data.cards.filter(c=>sameReview(first,c)),revision=data.revision;
    const live=first.status==="awaiting_live_confirmation";
    const items=cards.flatMap(c=>c.items),count=items.length,mode=items[0].details.mode;
    current=cards;
    for(const card of cards)shown.add(keyOf(card));
    $("agent-review-error").textContent="";
    $("agent-reload").hidden=true;
    $("agent-review-count").textContent="AI 總計畫　·　"+modeNames[mode]+"　·　"+count+" 項";
    $("agent-review-title").textContent=live?"確認啟動實單監控":count===1?headline(items[0],false).split(" · ")[0]:"確認整份網格計畫";
    const list=$("agent-review");list.replaceChildren();
    list.append(el("p","審閱不倒數，仍需有效授權 · "+cards.map(c=>c.plan_id.slice(0,8)).join("、")+" · "+(phases[first.stage]||"待確認"),"agent-meta"));
    for(const c of cards)for(const old of c.replaces||[]){
      const replaced=el("details",undefined,"agent-replaced");
      replaced.append(el("summary","已取代舊提案 "+old.plan_id.slice(0,8)+"（"+old.items.length+" 項）。展開比對原提案"));
      for(const item of old.items)replaced.append(itemDetail(item));
      list.append(replaced);
    }
    const objectives=[...new Set(cards.map(c=>c.objective).filter(Boolean))];
    if(objectives.length)list.append(el("p","Agent 提議　"+objectives.join("、"),"agent-objective"));
    if(count>1)list.append(el("p",overview(items,live),"agent-overview"));
    if(state?.ledger?.version<8&&items.some(({action,details:d})=>
      ["create","edit"].includes(action)&&d.after&&
      ((d.after.startup_policy??"continue")!=="continue"||(d.after.startup_max_levels??1)!==1)))
      list.append(el("p","儲存這項啟動設定會升至第 8 版帳本，v0.1.21 無法讀取。需要備份時，先按「稍後處理」。","agent-warning"));
    if(mode==="live")list.append(el("p","正式帳戶 · "+(state?.selected?.account||"").slice(-4)+
      (items.some(i=>i.details.start)?"　監控須完成對帳與本人確認，啟動後可能立即送出實單。":"　請核對本次變更。"),"agent-warning"));
    const ack=items.filter(i=>i.details.acknowledgement);
    for(const i of ack)list.append(el("p",targetName(i.details)+"　"+i.details.acknowledgement,"agent-warning"));
    for(const item of items){
      const box=itemDetail(item);
      if(count===1){list.append(box);continue;}
      const row=el("details"),title=el("summary");
      row.className="agent-line";
      title.append(el("strong",targetName(item.details)),el("span",headline(item,live)));
      const startup=item.details.startup;
      if(startup&&item.details.start)title.append(el("small",StartupView.effect(startup.choices[startup.selected]),"agent-warning"));
      row.append(title,box);
      list.append(row);
    }
    if(count>1)list.append(el("p",live?"正式監控會整批查核，全部通過再由本人最後確認。":"展開可核對每組明細。變更依序執行，遇到問題即停止。正式監控另行整批確認。","agent-footnote"));
    const act=answer=>decide(cards,revision,answer,ack.length>0);
    const approve=button(live?"前往實單啟動確認":ack.length?"核對股數並核准整份計畫":"核准整份計畫",()=>act(true),"primary");
    const deny=button(live?"不再啟動":"拒絕整份",()=>act(false),"secondary");
    approve.classList.add("agent-approve");deny.classList.add("agent-deny");
    $("agent-choices").replaceChildren(deny,approve);
    if(!review.open)review.showModal();
    for(const card of cards)notice(card,"opened");
    $("agent-later").focus({preventScroll:true});
    list.scrollTop=0;
  }
  function itemDetail(card){
      const d=card.details,box=el("article"),grid=d.grid;
      if(d.pause_first)box.append(el("p","先停止新單再修改網格。","agent-warning"));
      box.append(el("p",[modeNames[d.mode],grid?.name||d.after?.name||d.draft?.title,grid?.symbol||d.after?.symbol,
        grid?"版本 "+grid.revision+" · "+grid.pending_count+" 筆在途":null,d.quantity==null?null:"持有 "+d.quantity+" 股"].filter(Boolean).join(" · "),"agent-target"));
      if(card.action==="archive")box.append(el("p","將移至封存區。保留委託、成交及帳本，還原後保持暫停。"));
      if(card.action==="restore")box.append(el("p","還原後保持暫停。需要監控時請另行啟動。"));
      if(card.action==="delete_draft")box.append(el("p","刪除此草稿後無法還原。現有網格與持股不受影響。","agent-warning"));
      if(d.mode!=="demo")box.append(el("p","工作台帳戶 · "+(state?.selected?.account||"").slice(-4)));
      if(d.after||d.start){
        const p=d.after||d.before,rows=[];
        for(const [k,label] of Object.entries(fields)){
          const names={both:"雙向",buy:"只買",sell:"只賣",amount:"固定金額",percent:"百分比",MUT:"外幣",TWD:"台幣"};
          const fmt=v=>v==null?"未設定":typeof v==="boolean"?(v?"是":"否"):["direction","gap_unit","currency"].includes(k)?names[v]||String(v):String(v);
          if(d.before&&d.after&&String(d.before[k])===String(d.after[k]))continue;
          rows.push([label,d.before?fmt(d.before[k]):"—",fmt(p[k])]);
        }
        const policy=StartupView.setting(p);
        if(!d.before||StartupView.setting(d.before)!==policy)
          rows.push(["啟動時已觸價",d.before?StartupView.setting(d.before):"—",policy]);
        if(rows.length)box.append(table(["項目","原設定","預計套用"],rows));
        if(d.start)box.append(el("p","每筆 "+p.quantity+" 股 · 最多持股 "+inventoryLimitLabel(p.max_inventory)+" · 每筆上限 "+limitLabel(p.max_order_value)+" · 每日買入 "+limitLabel(p.daily_buy_limit)));
      }
      if(d.startup)box.append(StartupView.panel(d.startup,{edit:card.action==="edit",mode:d.mode}));
      if(d.reset_anchor)box.append(el("p","重設基準為 "+d.anchor+" 美元。","agent-warning"));
      if(d.cancel!==undefined)box.append(el("p",d.cancel?"停止新單並嘗試撤銷在途委託。已成交部位保留，撤單以回報為準。":"停止新單，未成交單與持股都保留。"));
      if(d.change){
        const v=d.change;
        if(v.source){
          box.append(el("p",v.source.name+" "+v.source.quantity+" → 0 股　／　"+v.target.name+" "+v.target.quantity+" → "+v.target_after+" 股。承接成本 "+(v.target_cost_after??"未知")+"。"));
          if(v.replace_duplicate)box.append(el("p","將更正目標網格的重複期初登記。","agent-warning"));
          handoffDetails(box,v);
        }
        if(v.before)box.append(el("p","分配 "+v.before.quantity+" → "+v.after.quantity+" 股。調整後未分配 "+v.unallocated+" 股。只更新本機帳本，不買賣。"));
        if(v.trades)box.append(table(["時間","方向","股數","價格","費用","結算","參考"],v.trades.map(t=>[t.time,t.side,t.quantity,t.price,t.fee,t.settlement_currency,t.reference])));
        if(v.quantity_after===0)box.append(el("p","結束 "+v.quantity+" 股模擬部位並封存，不產生交易。"));
        if(v.broker_quantity!=null)box.append(el("p","核對庫存 "+v.broker_quantity+" 股。"));
        const details=el("details");details.append(el("summary","完整交接或調整內容"),el("pre",JSON.stringify(v,null,2)));box.append(details);
      }
      if(d.start){
        box.append(el("p",d.mode==="live"?"本人仍須完成實單設定、核對部位及確認啟動。監控後可能立即送出實單。":"套用後會對帳並啟動模擬監控。","agent-warning"));
        if(d.limits)box.append(el("p","預覽時共用每日買入 "+limitLabel(d.limits.daily_buy_limit)+" · 剩餘筆數 "+(d.limits.remaining??"未另設限制")));
      }
      return box;
  }
  function proceedLive(cards,body){
    const entries=cards.flatMap(c=>c.items);
    const rows=entries.map(({details:d})=>state.strategies.find(s=>s.id===d.strategy_id&&s.revision===d.revision&&s.mode==="live"&&s.status==="paused"));
    if(!rows.length||rows.some(s=>!s))throw Error("策略已變更，請重新預覽。");
    defer();dialog.close();
    return beginAgentStartFlow(rows,body);
  }
  async function resume(id){
    if(!GridProgress.canPresent()||startIntent)return;
    const s=await post("view"),g=GridProgress.find(s,id);
    if(!g||s.revision!==state.agent.revision||GridProgress.working(g))return refresh();
    if(!GridProgress.canPresent()||startIntent)return;
    const cards=g.group.map(k=>s.cards.find(c=>c.plan_id===k));
    if(cards.some(c=>!c))return refresh();
    return proceedLive(cards,{plan_id:id,additional_ids:g.group.slice(1),revision:s.revision,approve:true});
  }
  async function decide(cards,revision,approve,acknowledge){
    if(busy||cards!==current)return;
    const body={plan_id:cards[0].plan_id,additional_ids:cards.slice(1).map(c=>c.plan_id),revision,approve};
    if(approve&&acknowledge)body.acknowledge_unallocated=true;
    setBusy(true);$("agent-review-error").textContent="";
    try{
      if(approve&&cards[0].status==="awaiting_live_confirmation")return await proceedLive(cards,body);
      const done=beginActivity("agent_review",body);
      let r;
      try{
        r=await post("review",body);
        if(r.status==="processing")r=await waitForCommandResult(r.command_id);
      }finally{done();}
      if(r.code)throw Error((r.status==="partial"?"已部分執行，請核對工作台。":"")+r.message);
      if(r.status==="expired")throw Error("計畫已到期，請重新預覽。");
      await refresh();
      if(approve&&r.status==="awaiting_live_confirmation"){
        const s=await post("view");
        const waiting=s.cards.filter(c=>c.status==="awaiting_live_confirmation"&&cards.some(p=>p.plan_id===c.plan_id));
        if(revision!==s.revision||!waiting.length)throw Error("權限或計畫已變更，請核對工作台。");
        data=s;
        return await proceedLive(waiting,{plan_id:waiting[0].plan_id,additional_ids:waiting.slice(1).map(c=>c.plan_id),revision,approve:true});
      }
      if(approve&&r.status!=="completed")throw Error("尚未確認計畫完成，請核對工作台，勿重送。");
      toast(approve?"已套用整份計畫。":"已拒絕後續操作。");
    }catch(e){$("agent-review-error").textContent=e.message;toast(e.message);}
    finally{setBusy(false);await readView(false);}
  }
  async function liveCall(body,final){
    const done=final?beginActivity("agent_confirm",body):()=>{};
    try{
      let result=await post(final?"confirm-live":"check-live",body);
      if(result.status==="processing")result=await waitForCommandResult(result.command_id);
      if(result.status!=="completed"&&result.status!=="awaiting_live_confirmation")
        throw Error(result.message||"請先核對原計畫與監控狀態，勿重送。");
      return result;
    }finally{done();}
  }
  function observe(s){
    if(!s||s.revision<seenRevision)return;
    GridLabHost?.observe(s.research,s.lab_notice,s.lab_grid_offer);
    const e=s.last_event;
    if(e&&lastEvent&&lastEvent!==e.id){
      if(e.kind==="denied")toast(e.reason==="LOGIN_REQUIRED"?"Agent 需要您先登入 SuperPy 並選定帳戶。":
        e.capability&&data?.labels[e.capability]?"已拒絕 Agent：「"+data.labels[e.capability]+"」未開放。":"已拒絕 Agent 的操作，請至 AI 查看。");
      if(e.kind==="pending")toast("Agent 已送出計畫，請按 AI 檢查。");
    }
    const progress=GridProgress.observe(s);
    entry.textContent=progress&&s.pending?"AI · "+progress.split(" · ")[0]:s.pending?"AI · 待確認 "+s.pending:s.enabled?(s.last_seen?"AI · 已接通":"AI · 就緒"):"AI";
    entry.title=(s.pending?(phases[s.pending_stage]||"待確認")+" · ":"")+connection(s);
    entry.classList.toggle("agent-on",s.enabled);
    entry.classList.toggle("agent-wait",s.pending>0);
    const changed=seenRevision!==s.revision||lastEvent!==(e?.id||"")||data?.pending!==s.pending||data?.account_ready!==s.account_ready||data?.pending_stage!==s.pending_stage;
    lastEvent=e?.id||"";seenRevision=s.revision;
    if(!busy&&(dialog.open||review.open||s.pending)){
      if(!document.hidden)for(const card of data?.cards||[])notice(card,"displayed");
      $("agent-state").textContent=connection(s);
      if(dialog.open)timing(s);
      if(changed)readView(false);
      else if(!review.open&&s.pending&&mayShow()&&data?.cards.some(c=>!shown.has(keyOf(c))))renderCards(data);
    }
  }
  return {observe,resume,liveResult:body=>post("live-result",{...body,approve:false}),
    checkLive:body=>liveCall(body,false),confirmLive:body=>liveCall(body,true),
    deferLive:body=>post("defer-live",{...body,approve:false})};
})();
