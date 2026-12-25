const GridLabStudy=(()=>{
'use strict';
const E=globalThis.GridEngine,$=id=>document.getElementById(id);
const cn=new Intl.NumberFormat('zh-TW',{maximumFractionDigits:0});
const num=(n,k=2)=>n==null||!Number.isFinite(n)?'—':n.toLocaleString('en-US',{minimumFractionDigits:k,maximumFractionDigits:k});
const money=n=>'$'+num(n), pct=(x,k=2)=>x==null?'—':num(100*x,k)+'%',sign=(x,k=2)=>(x>0?'+':'')+pct(x,k);
const symbolMap={apple:'AAPL',range:'LAB-R',trend:'LAB-T',shock:'LAB-J'};
const dataNames=GridLabArchive.sources;
const bases={unknown:'未確認，僅供探索',raw:'未調整，已核對分割',split:'開高低收同步調整分割',total:'已含股息調整，無法還原歷史成交價'};
const sessions={unknown:'時段未確認',regular:'一般交易時段',extended:'含延長時段',synthetic:'合成日線'};
const bands={path:'期間高低點',center:'最大絕對偏離',equal:'同寬置中',terminal:'期末收盤'};
const gridName=k=>k==='linear'?'等差':'等比';
const cname=id=>id?gridName(id.split('-')[0])+' '+id.split('-')[1]+' 格':'維持原部位';
const modName=p=>p.model==='bootstrap'?'區塊重抽樣':'GARCH(1,1)';
const verdict={candidate:'有候選通過模擬條件',infeasible:'沒有可執行的格數',risk:'沒有組合符合風險預算',baseline:'未勝過比較基準'};
const titles=['市場特性','價格路徑','網格區間','格距與成本','參數比較','歷史驗證'];
const names=['震盪和跳空有什麼差別？','價格可能走到哪裡？','途中會離開區間嗎？','一次來回夠付成本嗎？','多切幾格，效果會更好嗎？','換一段未見的行情，結果如何？'];
const refs={
 superpy:['SuperPy · 美股日線資料表','https://superpy.kgieworld.com.tw/kgipythonapi/guide/us/getData'],
 data:['Plotly · AAPL 教學資料','https://plotly.com/python/candlestick-charts/'],
 atr:['Fidelity · ATR','https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/atr'],
 block:['arch · 區塊重抽樣','https://arch.readthedocs.io/en/latest/bootstrap/timeseries-bootstraps.html'],
 garch:['arch · 波動率模型','https://arch.readthedocs.io/en/latest/univariate/univariate_volatility_modeling.html'],
 ou:['Bertram · 首次到達時間','https://www.sciencedirect.com/science/article/abs/pii/S0378437110001019'],
 ou2:['Hudson & Thames · OU 門檻','https://hudsonthames.org/optimal-trading-thresholds-for-the-o-u-process/'],
 grid:['Yeh 等人 · 彈性網格研究','https://www.mdpi.com/2079-9292/11/19/3259'],
 multi:['Optuna · 多目標比較原理','https://optuna.readthedocs.io/en/stable/tutorial/20_recipes/002_multi_objective.html'],
 paired:['NIST · 配對觀測','https://www.itl.nist.gov/div898/handbook/prc/section3/prc311.htm'],
 test:['Bailey 等人 · 回測過度擬合','https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf']
};
const links=keys=>`<div class="refs">${keys.map(k=>`<a href="${refs[k][1]}" target="_blank" rel="noopener noreferrer">${refs[k][0]} ↗</a>`).join('')}</div>`;
const archive=GridLabArchive;
let sample,apple;
async function exampleRows(){
  if(!apple){
    const response=await fetch('/static/lab/AAPL.csv');
    if(!response.ok)throw Error('教學資料未能載入，請確認工作台連線。');
    sample=await response.text();
    apple=E.parseCSV(sample).groups.get('AAPL');
  }
  return apple;
}
const ui=GridLabWorkspace();
let dataset=[],source='superpy',ticker='',fileData=null,fileTicket=0;
let report=null,currentPage=2,showActual=false,focusId=null,hoverDay=0,task=null,job=0,dirty=false,focusOverlay=false,firstPath=false;
let redraw=null,chartModel=null;
const form=$('setup');
const fixedKeys=Object.keys(E.DEFAULTS);
let gridRows=[],portfolio=null,gridRead=0,freeSizing=null;
const gridMode={live:'正式交易',paper:'行情模擬',demo:'離線展示'};
function releaseSizing(){
  portfolio=null;
  $('fixedQuantity').readOnly=$('initialInventory').readOnly=false;
  if(freeSizing){
    [$('fixedQuantity').value,$('initialInventory').value,$('grid').value]=freeSizing;
    freeSizing=null;
  }
  $('targetLabel').hidden=true;
  $('researchTarget').replaceChildren();
}
function clearGrids(){
  gridRead++;gridRows=[];releaseSizing();
  $('researchGrids').replaceChildren();$('researchGrids').hidden=$('clearGrids').hidden=true;
  $('readGrids').disabled=false;$('readGrids').textContent='唯讀帶入既有網格';
  $('gridSelection').textContent='只加總不同批的持股，請排除重複登記。';
}
function selectGrids(){
  const list=gridRows.filter(g=>g.box.checked);
  const first=list[0]?.grid,old=$('researchTarget').value;
  const matches=g=>!first||g.symbol===first.symbol&&['mode','quantity','direction','currency'].every(k=>g.settings[k]===first.settings[k]);
  for(const {box,grid} of gridRows)box.disabled=!matches(grid);
  if(!first){
    releaseSizing();$('gridSelection').textContent='請選擇要帶入的網格。未選取時保留自由試算。';return;
  }
  freeSizing??=[$('fixedQuantity').value,$('initialInventory').value,$('grid').value];
  const target=$('researchTarget');
  target.replaceChildren(new Option('只比較，未指定接管方',''));
  for(const {grid,name} of list)target.add(new Option(name,grid.strategy_id));
  target.value=list.length===1?first.strategy_id:list.length>1&&portfolio?.grids.length>1&&list.some(r=>r.grid.strategy_id===old)?old:'';
  $('targetLabel').hidden=list.length<2;
  portfolio={grids:list.map(r=>r.grid),target_id:target.value||null};
  const total=list.reduce((n,r)=>n+r.grid.inventory,0);
  $('fixedQuantity').value=first.settings.quantity;$('initialInventory').value=total;
  $('fixedQuantity').readOnly=$('initialInventory').readOnly=true;
  $('grid').value='linear';
  if(source==='superpy'&&$('dailySymbol').value!==first.symbol){
    $('dailySymbol').value=first.symbol;invalidateDaily();
  }
  $('gridSelection').textContent=first.symbol+' · '+list.length+' 組，合計 '+total+' 股，每次 '+first.settings.quantity+
    ' 股，結算 '+first.settings.currency+'。使用帶入當下的帳本快照，請確認持股未重複。僅可加選同模式、代號、結算、方向與每次股數的網格。';
}
$('readGrids').onclick=async()=>{
  const id=++gridRead;
  $('readGrids').disabled=true;
  try{
    const {grids}=await archive.api('grids');
    if(id!==gridRead)return;
    clearGrids();changed();
    $('researchGrids').hidden=$('clearGrids').hidden=!grids.length;
    $('readGrids').textContent='重新讀取網格';
    $('gridSelection').textContent=grids.length?'選擇一組或多組獨立部位。重新讀取會清除已選網格。':'目前沒有可帶入的未封存網格。';
    for(const grid of grids){
      const {name}=grid;
      const label=document.createElement('label'),box=document.createElement('input');
      box.type='checkbox';box.value=grid.strategy_id;box.onchange=selectGrids;
      label.append(box,document.createTextNode([name,grid.symbol,gridMode[grid.settings.mode],grid.status==='paused'?'暫停':'監控中',
        grid.inventory+' 股','每次 '+grid.settings.quantity+' 股',grid.settings.currency,'錨點 '+grid.settings.anchor].join(' · ')));
      gridRows.push({box,grid,name});$('researchGrids').append(label);
    }
  }catch(e){if(id===gridRead)$('gridSelection').textContent=e.message}
  finally{if(id===gridRead)$('readGrids').disabled=false}
};
$('clearGrids').onclick=()=>{clearGrids();changed()};
$('researchTarget').onchange=()=>{if(portfolio)portfolio.target_id=$('researchTarget').value||null};
const help=`<h3>從一份資料開始</h3>
<p>在工作台登入 SuperPy 並選定帳戶後，按「實驗室」。從「研究紀錄」回看一筆已完成的研究，或按「新增研究」。預設使用 SuperPy 美股日線，輸入代號後按「取得並試算」。也可切換到 AAPL 教學樣本、合成情境或本機 CSV。按「實驗設定」可調整期間、模型與風險。</p>
<p>「自動」依估計日以前可用的收盤資料，從 252、126、63、42、21、14 日中選最長可用的回看期。短樣本容易受個別行情影響。若另選固定回看期，資料不足時會提示，不會變更您的選擇。</p>
<p>未收盤的當日資料會排除。請查看資料截止日，核對缺漏、交易時段和股息分割。更改條件可用已取得的日線重算，再按取價才會更新資料。</p>
<h3>先做一個有答案的實驗</h3><p>按「選一段已知結果的行情」即可用較早的估計日執行。看過區間後，按「揭曉後續行情」檢查哪一天出界。更改估計日或設定時，畫面會保留上一份結果，直到新一次運算完成。</p>
<h3>先看網格適合度</h3><p>結果上方的分數以估計日和本次設定為準。按「分數怎麼算」查看每一步剩下幾條路徑、計算假設和參考資料。分數與是否通過風險門檻分開顯示，不能當成啟動指令。</p>
<h3>比較手上的網格</h3><p>在「持股與股數」輸入每次股數與起始持股，或唯讀帶入同標的的獨立部位。在「資金與風險」填模擬總資產。日線研究以估計日收盤換算持股市值，不會改帳或送單。</p>
<h3>啟動試算與逐筆回放</h3><p>帶入網格或手動輸入原錨點與格距，對照保留、重設和貼近行情時的格數與股數。貼上同日依序全成的紀錄，可逐筆核對觸發行情、委託限價、成交價與持股。全成後由委託限價推進錨點。這裡只讀取畫面上的網格與行情，與日線研究分開，不會寫入交易帳本。</p>
<h3>如何比較格數</h3><p>在「參數比較」切換觀察格數，按「風險解讀」核對門檻與差距，按「同路徑比較」查看原設定與候選。選中的組合只用來觀察，不改變研究規則。第六步會逐期重新估計與選擇。</p>
<h3>回看研究</h3><p>「研究紀錄」可以搜尋手動或 Agent 做過的實驗。點選一筆即可回看當時的設定、圖表和驗證結果。按「回到我的實驗」可繼續原本的操作。Agent 送來新研究時，若正在操作，可自行選擇查看或稍後。</p>
<h3>帶回工作台建草稿</h3><p>完成研究或開啟研究紀錄後，在右上角按「帶回工作台建草稿」。先核對格線、固定價差、起始價和換算差異，再按「在工作台開啟草稿」。這一步不會儲存策略、啟動監控或送單。合成情境沒有可帶回的美股代號。若帶入多組網格但未選出新格線，仍可按「檢視格線與整併」核對原設定。</p><p>等比格線會轉成等差，工作台不會沿用研究中的模擬部位。帶入既有網格時，只有入選且已指定保留網格的組合能建立草稿，保留模式、每次股數和幣別，期初帳不複製。自由試算後請自行選擇這些設定，再核對停止日及風控。</p><h3>研究的邊界</h3><p>每天收盤判斷，次日開盤一次調整。限整股、沒有融資放空。高低價只判斷是否出界。這無法模擬盤中多次成交。成本與風險預設值只供教學，請依想研究的假設調整。</p><p>股票分割、股息、稅、利息、延遲、部分成交和即時流動性不在此模型中。查詢時工作台會將代號傳給 SuperPy。完成的研究會自動存到本機，包括設定、結果與圖表所需的日線。帶入既有網格時，研究與匯出的報表也會包含設定與持股快照。不保存整份 CSV 檔。只有另開「查看過往研究」權限，Agent 才能查詢先前的研究結果。需要保留結果，請開啟「研究報表」，可儲存獨立網頁、列印 PDF 或匯出 JSON。點開參考資料才會由瀏覽器前往外部網站。</p>`;
const format=`<p>使用 UTF-8 編碼的日線 CSV，每個標的每個美股交易日限一筆，最多 8 MB、100,000 列。支援逗號、分號、Tab 和帶引號的數值。</p>
<h3>欄位範例</h3><p><code>Date,Symbol,Open,High,Low,Close,Volume<br>2025-01-02,DEMO,100,103,98,102,18000</code></p>
<p>也可用 日期、股票代號、開盤價、最高價、最低價、收盤價、成交量。日期可用 YYYY-MM-DD、YYYY/MM/DD 或 YYYYMMDD。若無代號欄，請在匯入後輸入代號。成交量可留空。</p>
<p>使用同一價格口徑。美股日期依美東交易日解讀。整份檔案請採用相同交易時段，不要把調整後收盤價與未調整的開高低價放在一起。時段和價格口徑由匯入者標記，不會自動重算。請事先核對股息、分割與短日。程式不會推測缺漏的價格。</p>
<p>自動回看至少需 15 筆日線，最長取 252 日。若要驗證後續 20 日，估計日後還需 20 筆日線。</p>`;
$('guide').onclick=()=>ui.read('怎麼用 Grid Lab',help+'<button type="button" id="license">檢視字型授權</button>');
$('format').onclick=()=>ui.read('CSV 匯入說明',format);
function download(name,body,type){
  const url=URL.createObjectURL(new Blob([body],{type}));
  const a=document.createElement('a');a.href=url;a.download=name;document.body.append(a);a.click();a.remove();
  setTimeout(()=>URL.revokeObjectURL(url),5000);
}
$('template').onclick=async()=>{
  try{await exampleRows();download('Grid-Lab-AAPL.csv','\uFEFF'+sample,'text/csv;charset=utf-8')}
  catch(e){err(e.message)}
};
function status(t){$('status').textContent=t}
function err(t=''){
  $('fitLookback').hidden=true;
  $('error').hidden=!t;$('error').textContent=t;
  if(t){if(!$('control').open)ui.settings();status('');if(!report){$('busy').innerHTML='<h2>尚未產生研究結果</h2><p>請確認設定與資料後再執行。</p>'}}
}
function changed(){
  if(!task){
    dirty=true;$('stale').hidden=!report;
    if(report){$('export').disabled=true;renderFit();syncGridAction()}
  }
}
function requestedDays(){
  return $('lookback').value==='auto'?'auto':Number($('lookback').value);
}
function checkGridSymbol(symbol){
  if(portfolio&&(portfolio.grids[0].symbol!==symbol||['range','trend','shock'].includes(source)))
    throw Error('帶入的網格與研究標的不同。請在「持股與股數」取消帶入，或改用相同標的日線。');
}
function readSettings(symbol){
  const p=Object.fromEntries(fixedKeys.map(k=>[k,$(k).hasAttribute('data-num')?Number($(k).value):$(k).value]));
  if($('fixedQuantity').value!=='')p.fixed_quantity=Number($('fixedQuantity').value);
  if($('initialInventory').value!=='')p.initial_inventory=Number($('initialInventory').value);
  if(portfolio){
    checkGridSymbol(symbol);
    p.portfolio=portfolio;
  }
  if(p.fixed_quantity!=null||p.initial_inventory!=null)p.capital_source=$('capital').value===$('capital').defaultValue?'default':'specified';
  const requested=requestedDays();
  p.lookback=E.resolveLookback(Number($('asOf').value)+1,requested);
  return {...E.settings(p),lookback:requested};
}
function checkPeriod(){
  const value=$('asOf').value,requested=requestedDays(),count=dataset.length;
  $('past').disabled=count<=Number($('horizon').value)+(requested==='auto'?14:requested);
  $('run').disabled=true;
  $('lookback').options[0].textContent='自動 · 最長 252 日';
  err();
  if(!count)return;
  const available=value===''?count:Number(value)+1;
  try{
    const days=E.resolveLookback(available,requested);
    if(requested==='auto')$('lookback').options[0].textContent='自動 · 本次 '+days+' 日';
    status((requested==='auto'?'自動回看 ':'固定回看 ')+days+' 日'+(days<252?' · 短樣本，估計較易受個別行情影響':''));
    $('run').disabled=!!task;
  }catch(e){
    err(e.message);
    $('fitLookback').hidden=available<15||requested==='auto';
  }
}
function refreshDates(reset=false){
  const prev=reset?null:$('asOf').value;
  const count=dataset.length,frag=document.createDocumentFragment();
  $('asOf').replaceChildren();
  $('asOf').disabled=count<15;
  if(count<15)$('asOf').add(new Option(count?'至少需要 15 筆日線':'取得資料後自動選取',''));
  if(!count){
    $('fileMeta').textContent=source==='csv'?'請選擇有權使用的本機日線檔案。':'';
  }else{
    $('fileMeta').innerHTML=`${count.toLocaleString('en-US')} 筆日線 · <span class="periodRange"><time>${dataset[0].date}</time> 到 <time>${dataset.at(-1).date}</time></span>`;
    for(let i=count-1;i>=14;i--)frag.append(new Option(dataset[i].date+(i===count-1?'  最新一筆':''),String(i)));
    $('asOf').append(frag);
    if(prev!==null&&prev!==''&&Number(prev)>=14&&Number(prev)<count)$('asOf').value=prev;
  }
  checkPeriod();
}
$('fitLookback').onclick=()=>{$('lookback').value='auto';changed();checkPeriod()};
$('asOf').onchange=checkPeriod;
function selectFileSymbol(){
  if(!fileData)return;
  ticker=$('pick').value;
  dataset=fileData.groups.get(ticker)||[];
  refreshDates(true);
}
async function sourceChanged(){
  const ticket=++fileTicket;fileData=null;dailyInfo=null;
  source=$('source').value;
  $('dailyBox').hidden=source!=='superpy';
  $('dailySymbol').value=portfolio?.grids[0].symbol||'';setDailyIdle();
  if(source==='superpy')$('dailySymbol').focus();
  $('fileBox').hidden=source!=='csv';$('file').value='';$('basis').value='unknown';$('session').value='unknown';
  $('ticker').value='';$('ticker').required=false;$('noSymbol').hidden=true;$('multi').hidden=true;
  $('pick').replaceChildren();err();
  ticker=symbolMap[source]||'';
  dataset=[];changed();status('');refreshDates(true);
  if(source==='csv'||source==='superpy')return;
  try{
    const rows=await exampleRows();
    if(ticket!==fileTicket)return;
    dataset=source==='apple'?rows:E.synthetic(rows,source);
    refreshDates(true);
  }catch(e){if(ticket===fileTicket)err(e.message)}
}
let dailyInfo=null;
function setDailyIdle(){
  $('fetchDaily').disabled=false;
  $('fetchDaily').textContent='取得並試算';
  $('dailyNote').textContent='沿用工作台已選帳戶，只取得已收盤的美股日線。';
}
function invalidateDaily(){
  fileTicket++;ticker='';dataset=[];dailyInfo=null;
  setDailyIdle();err();refreshDates(true);changed();status('');
}
async function getDaily(){
  if(task||source!=='superpy'||$('fetchDaily').disabled)return;
  invalidateDaily();
  const ticket=fileTicket;
  try{
    const symbol=E.symbol($('dailySymbol').value);
    checkGridSymbol(symbol);
    $('dailySymbol').value=symbol;
    $('fetchDaily').disabled=true;
    $('fetchDaily').textContent='查詢中…';
    $('dailyNote').textContent='正在向 SuperPy 查詢 '+symbol+'，可切換來源取消採用本次結果。';
    const result=await archive.api('daily',{symbol},30000);
    if(ticket!==fileTicket)return;
    if(result.symbol!==symbol||!result.rows?.length)throw Error('查詢結果不符合指定代號或缺少日線。');
    ticker=symbol;dataset=result.rows;dailyInfo=result.provenance;
    setDailyIdle();
    $('dailyNote').textContent=ticker+' · '+dailyInfo.warnings.join(' ');
    refreshDates(true);
    if(!$('run').disabled)form.requestSubmit();
  }catch(e){
    if(ticket!==fileTicket)return;
    setDailyIdle();
    err(e instanceof TypeError||e instanceof SyntaxError||e.name==='TimeoutError'
      ?'工作台暫時無法回應，請確認工作台仍在執行並已連線。':e.message);
  }
}
$('dailySymbol').oninput=invalidateDaily;
$('dailySymbol').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();getDaily()}};
$('fetchDaily').onclick=getDaily;
$('source').onchange=sourceChanged;
$('file').onchange=async()=>{
  const file=$('file').files[0],ticket=++fileTicket;
  fileData=null;dataset=[];$('ticker').value='';$('ticker').required=false;$('pick').replaceChildren();
  $('noSymbol').hidden=true;$('multi').hidden=true;
  $('basis').value='unknown';$('session').value='unknown';refreshDates(true);err();changed();
  if(!file)return;
  try{
    if(file.size>8*1024*1024)throw Error('檔案超過 8 MB，請縮小內容。');
    const bytes=await file.arrayBuffer();
    if(ticket!==fileTicket)return;
    const raw=new TextDecoder('utf-8',{fatal:true}).decode(bytes);
    fileData=E.parseCSV(raw,'NO-ID');
    const symbols=[...fileData.groups.keys()].sort();
    for(const s of symbols)$('pick').add(new Option(s,s));
    $('multi').hidden=fileData.unnamed;$('noSymbol').hidden=!fileData.unnamed;
    $('ticker').required=fileData.unnamed;
    selectFileSymbol();
  }catch(e){
    $('file').value='';
    err(e instanceof TypeError?'請將資料另存為 UTF-8 CSV 再匯入。':e.message);
  }
};
$('pick').onchange=selectFileSymbol;
$('lookback').onchange=checkPeriod;
$('horizon').onchange=checkPeriod;
$('model').onchange=()=>{$('blockLabel').hidden=$('model').value!=='bootstrap';$('block').disabled=$('blockLabel').hidden};
$('past').onclick=()=>{
  const h=+$('horizon').value,lb=requestedDays();
  const demo=source==='apple'&&(lb==='auto'||lb===252)&&h===20;
  const i=demo?312:dataset.length-1-h;
  $('asOf').value=String(i);changed();checkPeriod();currentPage=2;form.requestSubmit();
};
$('reset').onclick=()=>{
  if(task)return;
  clearGrids();$('fixedQuantity').value=$('initialInventory').value='';
  for(const [k,v] of Object.entries(E.DEFAULTS))$(k).value=v;
  $('lookback').value='auto';$('model').onchange();changed();refreshDates(true);
};
form.addEventListener('input',changed);
form.addEventListener('change',changed);
form.addEventListener('invalid',event=>{
  ui.settings(event.target.closest('section').id);
},true);
function setBusy(value){
  $('inputs').disabled=value;
  $('run').disabled=value||!$('asOf').value||Number($('asOf').value)<(requestedDays()==='auto'?14:requestedDays());
  $('reset').disabled=value;$('cancel').hidden=!value;
  $('run').textContent=value?'運算中…':'開始實驗';$('progress').hidden=!value;
  $('export').disabled=value||!report||dirty;
  syncGridAction(value);
  $('workspace').setAttribute('aria-busy',String(value));
}
function finish(){
  if(task)task.worker.terminate();
  job++;task=null;setBusy(false);
}
$('cancel').onclick=()=>{
  finish();status('已取消，未採用未完成的結果。');
  if(!report)$('busy').innerHTML='<h2>已取消實驗</h2><p>可以調整資料、期間和路徑數，再按「開始實驗」。</p>';
};
function run(){
  if(task||savedExperiment)return;
  err();
  try{
    if(!dataset.length)throw Error(source==='superpy'?'請先向 SuperPy 取得日線。':'請先選擇日線檔案。');
    const key=source==='csv'&&fileData?.unnamed?E.symbol($('ticker').value):ticker;
    const p=readSettings(key),i=Number($('asOf').value);
    const frozen=dataset.slice(0,i+1+p.horizon);
    const w=new Worker('/static/lab/worker.js'),id=++job;
    task={worker:w};
    setBusy(true);$('progress').value=0;
    status('準備實驗 · '+key);
    if(!report)$('busy').innerHTML='<h2>正在研究 '+key+'</h2><p>以相同價格路徑比較不同格數，並依時間順序驗證。可以隨時取消。</p>';
    w.onerror=e=>{if(job!==id)return;finish();err('背景運算未能執行，請確認工作台仍在執行。')};
    w.onmessage=ev=>{
      if(job!==id)return;
      const {step,result,error}=ev.data;
      if(step){$('progress').value=step.value;status(step.label);return}
      if(error){finish();err(error);return}
      const {symbol,...meta}=ev.data.meta;
      report={result,ticker:symbol,...meta,provenance:dailyInfo};
      focusId=result.now.focus;showActual=false;hoverDay=p.horizon;firstPath=false;focusOverlay=false;
      dirty=false;finish();$('stale').hidden=true;$('busy').hidden=true;$('research').hidden=false;
      status('已完成 · '+result.date+' · '+(result.diag.lookback.requested==='auto'?'自動':'')+
        '回看 '+result.params.lookback+' 日 · '+num(p.paths,0)+' 條路徑');
      $('control').close();render();
      report.key=archive.save({...result,...ev.data.meta,provenance:dailyInfo});
    };
    w.postMessage({rows:frozen,as_of:frozen[i].date,settings:p,source,symbol:key,
      ...(source==='csv'?{basis:bases[$('basis').value],session:$('session').value}:{})});
  }catch(e){if(task)finish();err(e.message)}
}
form.onsubmit=e=>{e.preventDefault();run()};
function metrics(items){
  return `<dl class="metrics" style="--count:${items.length}">${items.map(([k,v,d,t=''])=>`<div><dt>${k}</dt><dd class="${t}">${v}</dd>${d?'<small>'+d+'</small>':''}</div>`).join('')}</dl>`;
}
function table(head,body,cls=''){
  return `<div class="scroll"><table class="${cls}"><thead><tr>${head.map(v=>'<th scope="col">'+v+'</th>').join('')}</tr></thead><tbody>${body.map(row=>`<tr class="${row.cls||''}">${(row.cells||row).map(t=>'<td>'+t+'</td>').join('')}</tr>`).join('')}</tbody></table></div>`;
}
function insight(title,txt,warn=false){return `<div class="insight ${warn?'warning':''}"><b>${title}</b><p>${txt}</p></div>`}
function header(title,sub='',tools=''){
  return `<div class="headRow"><div><h2>${title}</h2>${sub?'<div class="subtle tagline">'+sub+'</div>':''}</div><div class="toolbar">${tools}</div></div>`;
}
function explain(content,keys){
  return `<section data-detail="方法與來源">${content}${links(keys)}</section>`;
}
function iconLegend(items){
  return `<div class="legend">${items.map(([name,c,shape=''])=>`<span><i aria-hidden="true" class="${shape}" style="--color:var(--${c})"></i>${name}</span>`).join('')}</div>`;
}
const tip=(label,k,flag)=>`<label class="toggle"><input type="checkbox" data-opt="${k}" ${flag?'checked':''}>${label}</label>`;
function focus(){return report.result.now.list.find(c=>!c.reason&&c.id===focusId)}
function focusSelect(){
  const options=report.result.now.list.filter(c=>!c.reason).map(c=>`<option value="${c.id}" ${c.id===focusId?'selected':''}>${cname(c.id)}${c.id===report.result.now.pick?' · 模擬入選':''}</option>`).join('');
  return options?`<select aria-label="觀察格數" data-change="focus">${options}</select>`:'';
}
const shortDate=d=>d.slice(5).replace('-','/');
const svgText=(x,y,str,anchor='start',cl='')=>`<text x="${x}" y="${y}" text-anchor="${anchor}" class="${cl}">${str}</text>`;
const line=(x1,y1,x2,y2,color,w=1,dash='')=>`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="var(--${color})" stroke-width="${w}" ${dash?'stroke-dasharray="'+dash+'"':''}/>`;
const dot=(x,y,c,r=3)=>`<circle cx="${x}" cy="${y}" r="${r}" fill="var(--${c})"/>`;
function shape(points,cl,w=2){
  if(!points.length)return '';
  const coords=points.map(([x,y])=>numRaw(x)+','+numRaw(y)).join(' ');
  return w?`<polyline fill="none" stroke="var(--${cl})" stroke-width="${w}" stroke-linecap="round" stroke-linejoin="round" points="${coords}"/>`:`<polygon points="${coords}" fill="var(--${cl})"/>`;
}
const numRaw=v=>Math.round(v*100)/100;
function svgOpen(width,height,label){
  return `<svg class="chart" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="${label}">`;
}
function svgEnd(){return '</svg>'}
function ruler(min,max,top,bot){
  const margin=Math.max((max-min)*.1,max*.002,.005);
  const lo=min-margin,hi=max+margin;
  return v=>bot-(v-lo)/(hi-lo)*(bot-top);
}
function forecastSvg(W,page,printing=false,H=W<490?260:305){
  const {result:r,rows}=report,{now:x,params:p}=r, h=p.horizon;
  const chartIndex=Math.min(r.index,125);
  const past=rows.slice(Math.max(0,chartIndex-(page===0?Math.min(p.lookback,125):Math.min(40,Math.max(12,h*1.15)|0))),chartIndex+1);
  const ys=past.map(v=>v.c),m=ys.length-1,hist=page===0,b=x.bands[p.band],useFan=page===1||page===2;
  const future=!hist&&showActual&&r.check?rows.slice(chartIndex+1,chartIndex+1+h):[];
  const grid=page===3||(page===2&&focusOverlay)?focus():null;
  const top=16,bottom=H-31,left=5,right=W-(x.base>10000?88:65),join=hist?right:left+(right-left)*(W>600?.43:.33);
  const px=j=>j<=0?join+(join-left)*j/m:join+(right-join)*j/h;
  let extent=[...ys,...future.flatMap(q=>[q.l,q.h])];
  if(!hist)extent.push(b.l,b.u);
  if(useFan)extent.push(...x.fan.flatMap(z=>[z[0],z[4]]));
  const sample=useFan&&firstPath&&!printing?x.first?.filter((v,i)=>i%2):null;
  if(sample)extent.push(...sample);
  if(hist)extent.push(...past.flatMap(q=>[q.l,q.h]));
  const y=ruler(Math.min(...extent),Math.max(...extent),top,bottom);
  let svg=svgOpen(W,H,hist?'估計日前的歷史收盤與日高低':'歷史收盤、未來模擬與區間');
  const annotations=[];
  if(!hist){
    svg+=`<rect x="${join}" y="${top}" width="${right-join}" height="${bottom-top}" fill="var(--fog)"/>`;
    if(page!==1)svg+=`<rect x="${join}" y="${y(b.u)}" width="${right-join}" height="${y(b.l)-y(b.u)}" fill="var(--mint)"/>`;
  }
  for(let i=0;i<=5;i++){
    const yy=top+(bottom-top)*i/5;
    svg+=line(left,yy,right,yy,'grid');
  }
  if(!hist){
    const coords=j=>[[join,y(x.base)],...x.fan.map((a,t)=>[px(t+1),y(a[j])])];
    if(useFan){
      svg+=shape([...coords(0),...coords(4).reverse()],'sky',0);
      svg+=`<g opacity=".18">${shape([...coords(1),...coords(3).reverse()],'blue',0)}</g>`;
      svg+=shape(coords(2),'blue',1.8);
      if(sample)svg+=shape([[join,y(x.base)],...sample.map((v,i)=>[px(i+1),y(v)])],'violet',1.5);
    }
    if(grid){
      for(let k=1;k<grid.levels.length-1;k++){
        const yy=y(grid.levels[k]);
        svg+=`<g opacity=".42">${line(join,yy,right,yy,'green',.85,'4 3')}</g>`;
      }
    }
    if(page!==1){
      for(const v of [b.l,b.u]){
        svg+=line(join,y(v),right,y(v),'green',1.45,'6 3');
        annotations.push([y(v),v,'green']);
      }
    }
    svg+=line(join,top,join,bottom,'weak',1,'3 4');
    if(future.length){
      const pts=[[join,y(x.base)]];
      future.forEach((q,t)=>{
        const xx=px(t+1);
        svg+=line(xx,y(q.h),xx,y(q.l),'gold',1.4);
        if(q.l<b.l)svg+=dot(xx,y(q.l),'red',3.2);
        if(q.h>b.u)svg+=dot(xx,y(q.h),'red',3.2);
        pts.push([xx,y(q.c)]);
      });
      svg+=shape(pts,'gold',1.8);
    }
    svg+=svgText(join,bottom+21,W<410?'估計日':shortDate(r.date)+' 估計','middle');
    for(const day of (W>=570?[Math.ceil(h/2),h]:[h]))svg+=svgText(px(day),bottom+21,'+'+day+' 日',day===h?'end':'middle');
  }else{
    const stride=Math.ceil(past.length/Math.max(1,Math.floor(W/4)));
    past.forEach((v,i)=>{if(i%stride===0)svg+=line(px(i-m),y(v.h),px(i-m),y(v.l),'edge',1.25)});
    svg+=svgText(right,bottom+21,shortDate(r.date),'end');
    if(W>450)svg+=svgText(px(-Math.floor(m/2)),bottom+21,shortDate(past[Math.ceil(m/2)].date),'middle');
  }
  svg+=svgText(left,bottom+21,shortDate(past[0].date));
  svg+=shape(ys.map((v,j)=>[px(j-m),y(v)]),'ink',1.95);
  svg+=dot(join,y(x.base),'ink',3.6);
  if(!annotations.some(a=>Math.abs(a[0]-y(x.base))<17))annotations.push([y(x.base),x.base,'ink']);
  for(let i=0;i<=5;i++){
    const yy=top+(bottom-top)*i/5;
    if(!annotations.some(a=>Math.abs(a[0]-yy)<20)){
      const val=(yy-y(0))/(y(1)-y(0));
      annotations.push([yy,val,'muted']);
    }
  }
  for(const [yy,v,c] of annotations){
    svg+=`<text x="${W-2}" y="${yy+4}" style="fill:var(--${c});font-weight:${c==='muted'?400:650}" text-anchor="end">${num(v,Math.abs(v)>9999?0:2)}</text>`;
  }
  if(!hist&&!printing){
    svg+=line(px(hoverDay),top,px(hoverDay),bottom,'weak',1,'2 4').replace('<line','<line id="cursor"');
    svg+=`<rect class="plot" x="${join}" y="${top}" width="${right-join}" height="${bottom-top}" fill="transparent"/>`;
  }
  if(!printing)chartModel={join,right,W,h};
  return svg+svgEnd();
}
function chartPlaceholder(id='priceChart'){return `<figure id="${id}"></figure>`}
function updateDay(n){
  const {params:p,now:x,check,index}=report.result;
  hoverDay=Math.min(p.horizon,Math.max(1,n));
  if(!$('cursor')||!$('day'))return;
  const xx=chartModel.join+(chartModel.right-chartModel.join)*hoverDay/p.horizon;
  $('cursor').setAttribute('x1',xx);$('cursor').setAttribute('x2',xx);$('day').value=hoverDay;
  const q=x.fan[hoverDay-1];
  const actual=showActual&&check?report.rows[Math.min(index,125)+hoverDay]:null;
  const hint=currentPage===3?'':`中位數 ${money(q[2])} · 收盤帶 ${num(q[0])} – ${num(q[4])}`;
  $('dayValue').textContent=`第 ${hoverDay} 日　${hint}${actual?'　'+actual.date+' 實際收盤 '+money(actual.c):''}`;
}
function priceChart(page){
  const {result:r}=report,{params:p,check}=r;
  const items=[['歷史收盤','ink']];
  if(page===0)items.push(['日高低','edge']);
  else{
    if(page!==1)items.push(['估計上下界','green','dash']);
    if(page!==3)items.push([p.coverage+'% 逐日收盤帶','sky','fill'],['中位數','blue']);
    if(page!==3&&firstPath)items.push(['第 1 條模擬','violet']);
    if((page===3||focusOverlay&&page===2)&&focus())items.push([cname(focusId),'green','dash']);
    if(check&&showActual)items.push(['後續行情','gold'],['越界極值','red','dot']);
  }
  const slider=page===1||page===2;
  return iconLegend(items)+chartPlaceholder()+(slider?`<div class="viewer"><output id="dayValue"></output><input id="day" type="range" min="1" max="${p.horizon}" value="${hoverDay}" aria-label="查看第幾天的模擬價格"></div>`:'');
}
function plot(){
  const fig=$('priceChart');
  if(fig&&fig.clientWidth>0){
    fig.innerHTML=forecastSvg(fig.clientWidth,currentPage,currentPage===3,fig.clientHeight);
    const el=fig.querySelector('.plot');
    if(el){
      el.addEventListener('pointermove',e=>{
        if(e.pointerType!=='mouse')return;
        const rect=el.getBoundingClientRect();
        updateDay(Math.round((e.clientX-rect.left)/rect.width*chartModel.h));
      });
    }
    if($('day')){$('day').oninput=()=>updateDay(+$('day').value);updateDay(hoverDay)}
  }
  if($('pareto'))plotFront();
  if($('periodGraph'))plotPeriods();
}
const observer=new ResizeObserver(()=>{cancelAnimationFrame(redraw);redraw=requestAnimationFrame(plot)});
observer.observe($('workspace'));
function reveal(){
  const r=report.result;
  if(r.check)return `<button type="button" class="primary" data-action="reveal">${showActual?'隱藏後續行情':'揭曉後續行情'}</button>`;
  return '';
}
function firstExitText(check,p){
  const first=check.actual[p.band].firstExit;
  return first?'首次出界在 '+first.date+'，'+(first.down&&first.up?'同日兩側都越界，日線無法分辨先後':first.down?'當日最低價跌破下界':'當日最高價超過上界')+'。':'全程未出界。';
}
function samplingText(c){
  const se=c.stats.excessSE,delta=c.excess;
  const bp=value=>num(value*10000,2)+' bp';
  return `相對原部位平均差 ${bp(delta)}，同一路徑配對估計的標準誤為 ${bp(se)}。${Math.abs(delta)<=2*se?'差距在兩個標準誤內，換一批模擬路徑就可能改變結論。':''}這僅衡量抽樣誤差，未計入模型偏誤及多組擇優的影響。`;
}
function navGraph(W,c){
  const {result:r}=report,{check:ck,params:p}=r;
  const series=[
    ...(c?[{key:'green',values:ck.runs[c.id].nav}]:[]),
    {key:'ink',values:ck.passive.nav},{key:'blue',values:ck.hold.nav}
  ];
  if(r.now.pick&&r.now.pick!==c?.id)series.push({key:'violet',values:ck.result.nav});
  const points=series.flatMap(z=>z.values).map(v=>v/p.capital-1);
  const height=W<490?188:185,top=14,bot=height-28,right=W-5,left=63;
  const m=Math.max(.0001,...points.map(Math.abs));
  const lo=Math.min(-.03*m,...points),hi=Math.max(.03*m,...points);
  const x=t=>left+(right-left)*t/p.horizon,y=v=>bot-(bot-top)*(v-lo)/(hi-lo);
  let svg=svgOpen(W,height,'估計日到驗證期末，各方案的累計報酬');
  for(const v of [hi,(hi+lo)/2,lo]){
    svg+=line(left,y(v),right,y(v),'grid')+svgText(left-6,y(v)+4,pct(v,1),'end');
  }
  svg+=line(left,y(0),right,y(0),'weak',1,'3 3');
  for(const z of series.slice().reverse()){
    const a=z.values.map((v,i)=>[x(i),y(v/p.capital-1)]);
    svg+=shape(a,z.key,z.key==='green'?2.3:1.65)+dot(right,a.at(-1)[1],z.key,2.6);
  }
  svg+=svgText(left,bot+20,shortDate(r.date)+' 估計');
  svg+=svgText(right,bot+20,shortDate(r.checkEnd),'end');
  return svg+svgEnd();
}
function responsiveFigure(make){
  return `<figure class="fullPlot">${make(810)}</figure><figure class="smallPlot">${make(345)}</figure>`;
}
function pnlBreakdown(c){
  const {result:r}=report,{check:ck}=r,z=c?ck.runs[c.id]:ck.passive;
  const delta=(n)=>Math.abs(n)<.005?'$0.00':(n<0?'−':'+')+money(Math.abs(n));
  const names=[[c?cname(c.id):'原部位','green'],['原部位','ink'],['買進持有','blue']];
  if(!c)names.shift();
  if(r.now.pick&&r.now.pick!==c?.id)names.push([cname(r.now.pick)+'（當時規則）','violet']);
  return `<h3>這段期間的累計報酬</h3>${iconLegend(names)}${responsiveFigure(w=>navGraph(w,c))}
    <p class="note">${c?cname(c.id):'原部位'} 從 ${z.startShares} 股變為 ${z.qty} 股。以估計日收盤價為期初成本，買入費用併入平均成本，賣出費用自收入扣除。已實現損益 ${delta(z.realized)}，未實現損益 ${delta(z.unrealized)}，合計 ${delta(z.value-r.params.capital)}。</p>`;
}
function futureNote(){
  const r=report.result,p=r.params;
  if(r.checkError)return insight('後續資料未通過檢查',r.checkError,true);
  if(!r.check&&savedExperiment)return insight('後續行情不足','這份紀錄沒有完整的後續驗證期間。');
  if(!r.check){
    const minDays=r.diag.lookback?.requested==='auto'?14:p.lookback;
    return `<div class="note">本期後續行情不足 ${p.horizon} 日。${dataset.length>minDays+p.horizon?'<button class="link" data-action="past">用過去一段練習</button>':'請縮短期間或匯入更長的歷史資料。'}</div>`;
  }
  if(!showActual)return insight('先猜猜看',`估計日後的 ${p.horizon} 個交易日裡，股價會不會離開這段區間？先做判斷，再揭曉走勢。`);
  const check=r.check,hit=check.actual[p.band];
  return insight(hit.hit?'全程在區間內':hit.up&&hit.down?'上下界都曾突破':hit.up?'突破上界':'跌破下界',
    `驗證至 ${r.checkEnd}，期間最低 ${money(check.lo)}，最高 ${money(check.hi)}。${firstExitText(check,p)}`,!hit.hit);
}
function market(){
  const {result:r,rows}=report,x=r.now,d=x.desc,ou=d.ou,p=r.params;
  const problems=[];
  if(r.diag.gaps.length)problems.push(`有 ${r.diag.gaps.length} 處相隔超過 4 個日曆日，請核對休市或缺漏。`);
  if(r.diag.zero)problems.push(`成交量為零的資料有 ${r.diag.zero} 筆。`);
  if(report.basis.startsWith('未確認'))problems.push('價格是否經過分割或股息調整仍未確認。');
  if(report.provenance)problems.push(...report.provenance.warnings.slice(1));
  if(['csv','superpy'].includes(report.source)&&report.market.session==='unknown')problems.push('請確認每筆開高低收涵蓋的時段一致。');
  const fit=ou.fit;
  const more=`<dl class="summaryList"><dt>估計資料</dt><dd>${r.start} 至 ${r.date} · ${p.lookback+1} 筆收盤，${p.lookback} 筆變動</dd>
  <dt>價格口徑</dt><dd>${report.basis}</dd>
  <dt>資料來源</dt><dd>${dataNames[report.source]} · 美東交易日 · ${sessions[report.market.session]} · 美元</dd>
  <dt>成交量</dt><dd>${r.diag.missing?'缺 '+r.diag.missing+' 筆，模型不使用成交量':'欄位齊全'}，未模擬流動性</dd>
  <dt>平均日內高低差</dt><dd>${pct(d.range)}（相對前收）</dd>
  <dt>每日平均對數報酬</dt><dd>${sign(d.meanLog,3)}</dd>
  <dt>回歸半衰期</dt><dd>${fit?.life?num(fit.life,1)+' 日':'無可用估計'} · 前半 ${num(ou.lifeA,1)} / 後半 ${num(ou.lifeB,1)} 日</dd>
  <dt>研究編號</dt><dd>${report.studyId?.slice(0,16)||'未取得'}</dd>
  <dt>資料指紋 SHA-256</dt><dd class="subtle">${report.fp||'此瀏覽器未提供指紋功能'}</dd></dl>`;
  return `<section class="slab">${header(names[0],`日線 · 顯示最近 ${Math.min(p.lookback,125)+1} 筆，統計使用全部回看期`)}
  ${metrics([['回看報酬',sign(d.change),'單純價格變化'],['年化波動率',pct(d.annual),'對數報酬 × √252'],['14 日 ATR',money(d.atr),pct(d.atr/x.base)+' 的起始價'],['平均隔夜跳空',pct(d.gap),'開盤對前收的絕對差']])}
  ${priceChart(0)}
  ${insight(ou.usable?'可比較均值回歸':'暫不採用 OU 門檻',ou.usable?'整段和兩個半段都估得回歸速度，可在格距頁比較理論門檻。這項篩選仍有模型誤差。':'回歸速度或穩定性不足。高波動可能來自單邊移動，未必能反覆穿越同一組格線。',!ou.usable)}
  </section>
  <section data-detail="資料檢查${problems.length?' · 待核對':''}"><h3>資料檢查與估計範圍</h3>${more}
  ${problems.length?insight('請先核對',problems.join(' '),true):'<p class="note">已檢查日期、價格範圍、重複與長時間斷層。沒有串接交易所行事曆，無法識別每一筆缺漏。</p>'}</section>
  ${explain(`<p>真實波幅取當日高低差、最高與前收差、最低與前收差的絕對值中最大的一項。此處用最近 14 筆真實波幅的簡單平均估 ATR。年化波動率為每日對數報酬的母體標準差乘上 √252。</p>
  <p>以對數價格擬合含截距的 AR(1)。若 0 &lt; β &lt; 1，半衰期為 ln(0.5) / ln(β)。本次 β = ${num(fit?.b,4)}，相對單根的 t 值為 ${num(fit?.stat,2)}。本教學篩選要求 t 值小於 −3，半衰期不超過模擬期間的一半，兩個半段皆可估計且較長者小於較短者三倍。這只是經驗條件，未進行正式的單根檢定。</p>`,['atr','ou2',...(report.source==='apple'?['data']:report.source==='superpy'?['superpy']:[])])}`;
}
function paths(){
  const {params:p,now:x}=report.result,g=x.desc.garch;
  const rows=x.fan.map((day,i)=>[(i+1)+' 日',...day.map(v=>money(v))]);
  const last=x.fan.at(-1);
  const pathToggle=Array.isArray(x.first)&&x.first.length===2*p.horizon
    ?tip('顯示第一條模擬','path',firstPath):'<span class="hint">這份紀錄未保留單一路徑</span>';
  return `<section class="slab">${header(names[1],modName(p)+' · '+cn.format(p.paths)+' 條路徑',pathToggle+reveal())}
  ${metrics([['起始收盤',money(x.base)],['期末下緣',money(last[0]),'第 '+num((100-p.coverage)/2,1)+' 百分位'],['期末中位數',money(last[2]),sign(last[2]/x.base-1)],['期末上緣',money(last[4]),'第 '+num(50+p.coverage/2,1)+' 百分位']])}
  ${priceChart(1)}${futureNote()}
  </section>
  <section data-detail="每日分布"><h3>每日收盤價分布（美元）</h3>
  ${table(['交易日','下緣','第 25 百分位','中位數','第 75 百分位','上緣'],rows)}
  ${insight('注意時間尺度','藍色淺帶逐日計算，深帶為第 25 至 75 百分位。一條路徑即使最後回到帶內，也可能在中途穿出。')}
  </section>
  ${explain(`<p>${g?`GARCH(1,1) 用最近報酬擬合波動聚集。固定長期變異數，從一組 α、β 候選中以高斯準概似比較。α = ${num(g.a)}、β = ${num(g.b)}，下一日估計波動率 ${pct(Math.sqrt(g.next))}。每次抽同一筆標準化的開高低收對數變動，以條件波動率還原。這是教學近似，沒有估計盤中的逐筆路徑。`:`將每天的開、高、低、收一起除以前一日收盤。從歷史資料隨機選一筆，每天以 1/${p.block} 的機率重新抽起點，否則沿著原序往前，底端接回開頭。整組抽樣保留部分波動群聚與跳空關係。`}</p>
  <p>各組格數共用同一批路徑。亂數種子 ${p.seed} 與估計日組合成本期種子 ${x.seed}，便於重現。歷史資料沒出現的極端市況要另用壓力情境檢查。</p>`,['block','garch'])}`;
}
function interval(){
  const r=report.result,{now:x,params:p,summary:s}=r,b=x.bands[p.band];
  const body=Object.entries(x.bands).map(([k,z])=>({cls:p.band===k?'selected':'',cells:[
    (k===p.band?'✓ ':'')+bands[k],money(z.l),money(z.u),pct((z.u-z.l)/x.base,1),pct(z.hit,1),s?s.hits[k]+' / '+s.n:'—',
    ...(r.check&&showActual?[r.check.actual[k].hit?'涵蓋':'越界']:[])
  ]}));
  return `<section class="slab">${header(names[2],bands[p.band]+' · '+p.horizon+' 個交易日 · 美元',(focus()?tip('疊上格線','grid',focusOverlay):'')+reveal())}
    ${metrics([['估計下界',money(b.l),sign(b.l/x.base-1),'accent'],['估計上界',money(b.u),sign(b.u/x.base-1),'accent'],
      ['模擬全程涵蓋率',pct(b.hit,1),'目標 '+p.coverage+'% · 非勝率'],
      ['過去全程未越界',s?s.hits[p.band]+' / '+s.n+' 期':'—',s?'不重疊的歷史區間':'缺完整驗證期']])}
    <div class="ruleResult"><div><b>格數篩選　${x.pick?cname(x.pick):verdict[x.status]}</b>${x.pick?'':'　<small>維持原部位</small>'}</div><button class="link" data-page="4">查看 ${x.list.length} 組比較 →</button></div>
    ${priceChart(2)}
    ${futureNote()}
<section data-detail="出界方向">${insight('出界方向',`下破 ${pct(b.dn)}，上破 ${pct(b.up)}。其中 ${pct(Math.max(0,b.up+b.dn+b.hit-1))} 的路徑兩側都到過區間外。${b.l<=0?'此區間下界非正，無法建立價格網格。':''}`)}</section>
  </section>
  <section data-detail="四種區間估法">${header('四種區間估法','同一份行情與模擬，改變上下界的定義')}
  ${table(['區間方法','下界','上界','總寬 / 起始價','全程涵蓋','歷史未越界',...(r.check&&showActual?['本期']:[])],body)}
  <p class="note">總寬越大越容易涵蓋。用「同寬置中」和「期間高低點」比較，可以單獨觀察移動中心有沒有幫助。要套用到格數實驗，請更改設定的「網格區間」再執行。</p></section>
  ${explain(`<p>本次目標為 ${p.coverage}%。期間法在每條路徑找出最低與最高，再取最低價的第 ${num((100-p.coverage)/2,1)} 百分位和最高價的第 ${num((100+p.coverage)/2,1)} 百分位。逐一檢查整段日高低，才得到模擬全程涵蓋率。</p>
  <p>最大偏離法取每條路徑離起始價最遠的絕對美元距離，再用目標分位數作半寬。同寬置中法沿用期間法的總寬。期末法只使用最後一天的收盤分布。這四種比較為本實驗設計，區間與績效需分開驗證。</p>`,['block','test'])}`;
}
function noGrid(x){
  return insight('維持原部位','這組資料與設定沒有可測的格數。請檢查資金、價格範圍、費率與完整格距。'+[...new Set(x.list.map(c=>c.reason).filter(Boolean))].join('、')+'。',true);
}
function spacing(){
  const r=report.result,{now:x,params:p}=r,d=x.desc,c=focus(),ou=d.ou;
  const b=x.bands[p.band],width=b.u-b.l;
  const body=[.5,.75,1,1.5,2].map(k=>[num(k,2)+' × ATR',money(k*d.atr),d.atr>0?num(width/(k*d.atr),1)+' 格':'—']);
  return `<section class="slab">${header(names[3],p.fixed_quantity?'收盤判斷，次日開盤最多調整一格':'收盤產生訊號，下一交易日開盤合併調整',focusSelect()+reveal())}
  ${!c?noGrid(x):`${metrics([['每格股數',c.q+' 股',gridName(c.kind)+' · '+c.n+' 格'],['最小格距',money(c.minStep),'最大 '+money(c.maxStep)],['最小來回淨差',money(c.minNet),'每格 '+c.q+' 股合計'],['起始現金',money(c.cash0),'另持 '+c.initial+' 股']])}
  ${priceChart(3)}
  ${insight('連續下跌試算',`假設從參考格逐格買到底，按每格價格成交並各付一筆費用，約需 ${money(c.budget)}。${c.budget>c.cash0?'高於期初現金，可能無法買足。':'未超過期初現金。'} 實際日線模型依次日開盤價調整。`,c.budget>c.cash0)}
  <section data-detail="格線與成本"><h3>${c.levels.length} 條格線與成本</h3>
  ${table(['由下往上','價格','與上一線價差','整格來回淨差'],c.levels.map((z,j)=>{
    const prev=c.levels[j-1],fee=v=>Math.max(p.minFee,c.q*v*p.bps/10000);
    return {cls:j===c.j?'selected':'',cells:[j+(j===c.j?' · 起始參考':''),money(z),j?money(z-prev):'—',j?money((z-prev)*c.q-fee(z)-fee(prev)):'—']};
  }))}</section>`}
  </section>
  <section data-detail="波動與格距"><h3>用波動尺度換算格距</h3>
  ${table(['假設倍數','目標間距','以總寬反推等差格數'],body)}
  <p class="note">格數保留小數供比較。參數實驗另以固定整數集合搜尋，會再次檢查股數、格線精度和最低成本。</p>
  ${insight('OU 理論比較',ou.width&&p.minFee===0?`估計的一格對數門檻相當於 ${pct(Math.expm1(ou.width))}，在起始價附近約 ${money(x.base*Math.expm1(ou.width))}。僅為假設均值回歸下的單一來回，未拿來直接決定多格倉位。`:!ou.usable?'本段價格尚未通過回歸速度與穩定性篩選，略過理論格距。':'門檻模型只適用於正的比例成本且無最低費用。若沒有穩定數值解，也不顯示估計。')}
  </section>
  ${explain(`<p>等差價位按 (上界 − 下界) / 格數累加，等比價位按 (上界 / 下界) 的 1/N 次方遞增。兩端包含在內，一共 N + 1 條線。價位取到 0.01 美元，起始參考放在離收盤最近的一條線。</p>
  <p>${p.fixed_quantity?'每次固定 '+p.fixed_quantity+' 股，現金或持股不足一整筆時不成交，保留原參考格。':'每格股數為資金除以起始價和格數後無條件捨去。'}扣掉兩邊費用仍有正價差只是基本條件。隔夜跳空可能讓次日開盤的實際成交更差。</p>
  <p>OU 門檻以標準化來回淨差除以平均首次來回時間的比例項，數值求解使其最大的對稱門檻。它依賴均值回歸、連續觀察和固定比例費用，本日線回測並不保證這些條件成立。</p>`,['atr','ou','ou2'])}`;
}
const gateLabels={drawdown_probability:'回撤超標機率',cash_tight:'資金吃緊機率',positive_return:'平均報酬須為正',beat_passive:'平均報酬須勝過不交易'};
function gateTable(c){
  if(!c.gates)return '';
  return '<h3>'+cname(c.id)+' · 採用門檻</h3>'+table(['條件','實際值','門檻','餘裕（百分點）','結果'],
    Object.entries(c.gates).map(([key,g])=>[gateLabels[key],pct(g.actual,4),(g.comparison==='above'?'高於 ':'至多 ')+pct(g.limit,4),
      num(g.margin*100,4),g.pass?'通過':'未通過']))+
    '<p class="note">餘裕為負代表距離門檻仍有差距。前緣只表示報酬與尾端風險的取捨，仍須同時勝過不交易與現金。</p>';
}
function allocationText(x){
  const a=x.allocation;
  if(!a)return '';
  return (a.inventory_source==='ledger'?'帳本合計':a.inventory_source==='specified'?'指定持股':'模擬起始')+' '+a.initial+
    ' 股，市值 '+money(a.marked)+'。'+(a.capital_source==='default'?'預設':'設定')+'模擬總資產 '+money(a.capital)+'，可用現金 '+money(a.cash)+
    '，均為美元。'+(a.fixed_quantity?'每次固定 '+a.fixed_quantity+' 股。':'每格股數依資金換算。')+'結算 '+(a.settlement||'未指定')+
    '。單邊 '+a.bps+' bp，每筆最低 '+money(a.minFee)+'。未查券商餘額或換匯。';
}
function originalName(p,i){
  return '原網格 '+(i+1)+' · '+p.portfolio.grids[i].name;
}
function originalTable(x,p){
  if(!x.originals?.length)return '';
  const rows=x.originals.map((o,i)=>{
    const grid=p.portfolio.grids[i],s=grid.settings,expiry=x.expiry?.grids[i];
    return [originalName(p,i)+(grid.strategy_id===p.portfolio.target_id?' · 保留':''),o.inventory,s.lower_price+' – '+s.upper_price,
      money(o.anchor),money(o.step),s.end_date,expiry?.exceeds==null?'未確認':expiry.exceeds?'超過停止日':'期間內',o.reason||sign(o.stats.avg)];
  });
  return '<h3>原設定對照</h3>'+table(['來源','原股數','美元區間','錨點','格距','停止日','研究期末','平均報酬'],rows)+
    '<p class="note">每組原設定各以相同的合計持股、現金、費用和路徑重算，結果不相加。研究期間最後收盤換算台灣日期為 '+
    (x.expiry?.last_close_tw||'未確認')+'。不自動展延，也不因此縮短研究。原網格用原錨點，候選用最接近收盤的格線。</p>';
}
function verdictText(x){
  if(!x.pick&&x.assessment?.evaluated&&x.assessment.reasons.length)
    return cname(x.assessment.evaluated)+' 未通過「'+x.assessment.reasons.map(k=>gateLabels[k]).join('、')+'」。維持原部位，未修改網格。';
  const valid=x.list.filter(c=>!c.reason),ok=valid.filter(c=>c.ok);
  return x.pick?`${cname(x.pick)} 在符合風險條件的候選中，平均模擬報酬最高且為正，也高於原部位。仍需用未來資料驗證。`:
    !valid.length?'缺少可執行的完整格距與股數，本次保留原部位。':
    !ok.length?'所有可測組合都超過至少一項風險限制，保留原部位。':'通過風險條件的候選，平均報酬未能同時超過原部位與零報酬現金。本次保留原部位。';
}
function fitReason(x){
  const reason=x.suitability?.reason;
  if(reason==='infeasible')return '沒有可執行的組合';
  if(reason==='one_way')return '單向網格不適用';
  return '此筆研究沒有計分資料';
}
function renderFit(){
  const x=report.result.now,f=x.suitability,scored=Number.isInteger(f?.score);
  $('fitLabel').textContent=dirty?'上次網格適合度':'網格適合度';
  $('fitValue').textContent=scored?f.score:'—';
  $('fitScale').hidden=!scored;
  $('fitStatus').textContent=scored?cname(f.candidate)+' · '+({
    candidate:'模擬入選',risk:'風險未過',baseline:'未過報酬門檻'
  }[x.status]||'僅供比較'):fitReason(x);
  $('fitOpen').hidden=false;
}
function fitSummary(x){
  const f=x.suitability;
  if(!Number.isInteger(f?.score))return '網格適合度未計分。'+fitReason(x)+'。';
  return `網格適合度 ${f.score} / 100　·　${cname(f.candidate)} 有 ${num(f.passed,0)} / ${num(f.total,0)} 條路徑符合全部條件。`;
}
function fitDetails(r){
  const x=r.now,p=r.params,f=x.suitability,scored=Number.isInteger(f?.score);
  const model=p.model==='bootstrap'?'block':'garch';
  let body='';
  if(scored){
    const checks=[
      ['買進與賣出都成交',f.twoWay],
      ['扣成本後獲利',f.positive],
      ['優於不交易',f.ahead],
      ['回撤不超過 '+p.drawdown+'%',f.withinDrawdown],
      ['每天都夠再買一格',f.passed]
    ];
    let most=0,why='';
    const steps=checks.map(([label,n],i)=>{
      const previous=i?checks[i-1][1]:f.total;
      if(previous-n>most){most=previous-n;why=label}
      const ratio='<span class="fitBar" aria-hidden="true" style="--share:'+100*n/f.total+'%"></span>'+
        '<span class="fitRatio">'+pct(n/f.total,1)+'</span>';
      return [label,num(n,0),ratio,num(previous-n,0)];
    });
    const highlight=most?'排除最多的是「'+why+'」，共 '+num(most,0)+' 條。':'本次模擬的所有路徑都通過檢查。';
    body=`<div class="fitFormula"><strong>${f.score} / 100</strong><span>${num(f.passed,0)} ÷ ${num(f.total,0)} × 100 ＝ ${parseFloat((100*f.passed/f.total).toFixed(3))}，四捨五入</span></div>
      <p><b>${report.ticker} · ${r.date} · ${cname(f.candidate)}</b>　${modName(p)}，模擬 ${p.horizon} 個交易日。分母為全部路徑，逐步篩選。</p>
      ${table(['依序檢查','剩餘','占全部','本步排除'],steps,'fitTable')}
      <p><b>${highlight}</b> 每一列只檢查上一列留下的路徑。</p>`;
  }else{
    const help=f?.reason==='one_way'?'這項指標要同時觀察買進和賣出。單向研究仍可查詢原本的風險與報酬。':
      f?.reason==='infeasible'?'請到「參數比較」查看股數、格距或成本限制。沒有可評估的組合，不能用零分代替。':
      '這份紀錄缺少逐條達標統計，單看各項平均值無法補算。請用相同的估計日、來源與設定重新試算。';
    body=`<h3>未計分 · ${fitReason(x)}</h3><p>${help}</p>
      <p>適合度＝同時有雙向成交、扣成本後獲利、優於不交易、回撤未超標且資金充足的路徑條數 ÷ 全部模擬路徑條數 × 100。</p>`;
  }
  return (dirty?'<p class="printWarning">新設定尚未套用，這是上次完成的研究。</p>':'')+body+`
    <p>分數越高，符合這組雙向網格條件的路徑越多。這不能預測獲利機率，也不會啟動網格。</p>
    <p><b>參考資料</b>　下列來源介紹個別方法。五項條件和計分公式由實驗室設計。</p>
    ${links([model,'paired','grid','test'])}
    <h3>這次怎麼選組？</h3>
    <p>${verdictText(x)}切換觀察格數或揭曉後續行情都不會改分。選組與評分用同一批模擬，請再核對「歷史驗證」。</p>
    <h3>計算假設</h3>
    <p>期初 ${num(p.capital,2)} 美元，單邊成本 ${p.bps} 個基點（${pct(p.bps/10000,3)}），每筆最低 ${money(p.minFee)}。收盤判斷、次日開盤模擬成交。買進、賣出都至少成交一次，且期末現金加持股市值須高於期初，也要高於保留原持股不交易的結果。</p>
    <p>回撤是每日總資產相對先前高點的最大跌幅。每天收盤還要有足夠現金，按收盤價再買一格並支付費用。</p>
    <p>另外檢查整組模擬的風險預算。回撤超標比例上限為 ${p.probability}%，資金吃緊比例上限為 ${p.maxFull}%。即使分數高，未通過原有門檻仍維持原部位。</p>
    <p>${modName(p)}用來產生價格路徑。配對比較讓每條路徑都用相同的期初持股與價格，分別計算交易和不交易的結果。網格研究可供比較策略設計，回測過度擬合的研究則說明反覆挑選參數的限制。</p>`;
}
$('fitOpen').onclick=()=>{if(report)ui.read('網格適合度怎麼算？',fitDetails(report.result))};
function matrix(x){
  const feasible=x.list.filter(c=>!c.reason);
  const max=Math.max(1e-6,...feasible.map(c=>Math.abs(c.excess)));
  const kinds=['linear','log'].filter(k=>x.list.find(c=>c.kind===k));
  const arr=kinds.map(k=>[gridName(k),...E.NSET.map(n=>{
    const c=x.list.find(c=>c.kind===k&&c.n===n);
    if(c.reason)return '<button type="button" disabled aria-label="'+c.reason+'">—</button>';
    return `<button type="button" data-focus="${c.id}" aria-pressed="${c.id===focusId}" class="${c.excess>=0?'up':'down'}" style="--power:${Math.round(6+18*Math.abs(c.excess)/max)}%" aria-label="${cname(c.id)} 平均超額報酬 ${sign(c.excess)}">${sign(c.excess)}${c.ok?'':' *'}</button>`;
  })]);
  return table(['格數',...E.NSET.map(n=>n+' 格')],arr,'matrix');
}
function plotFront(){
  const fig=$('pareto'),W=fig.clientWidth;if(!W)return;
  const H=fig.clientHeight,X=62,R=W-17,T=15,B=H-47;
  const x=report.result.now,cs=x.list.filter(c=>!c.reason);
  if(!cs.length){fig.innerHTML='';return}
  const pts=[...cs.map(c=>c.stats),x.baseline,x.hold];
  const left=Math.min(...pts.map(a=>a.es)),right=Math.max(...pts.map(a=>a.es));
  const spread=Math.max(.001,right-left),low=left-spread*.1,high=right+spread*.1;
  const px=v=>X+(v-low)/(high-low)*(R-X);
  const min=Math.min(...pts.map(a=>a.avg)),max=Math.max(...pts.map(a=>a.avg));
  const y=ruler(min*100,max*100,T,B),py=v=>y(v*100);
  let html=svgOpen(W,H,'橫軸為最差百分之五路徑平均損失，縱軸為平均報酬');
  for(let i=0;i<=4;i++){
    const yy=T+(B-T)*i/4,lab=(yy-y(0))/(y(1)-y(0));
    html+=line(X,yy,R,yy,'grid')+svgText(X-6,yy+4,num(lab,2)+'%','end');
  }
  for(let i=0;i<=2;i++){
    const v=left+(right-left)*i/2;
    if(right===left&&i!==1)continue;
    html+=svgText(px(v),B+18,pct(v,1),i===0?'start':i===2?'end':'middle');
  }
  html+=svgText((R+X)/2,H-4,'最差 5% 平均損失 →','middle');
  html+=line(X,py(x.baseline.avg),R,py(x.baseline.avg),'weak',1,'4 3');
  const front=cs.filter(c=>c.front).sort((a,b)=>a.stats.es-b.stats.es);
  html+=shape(front.map(c=>[px(c.stats.es),py(c.stats.avg)]),'green',1.6);
  for(const c of cs){
    const u=px(c.stats.es),v=py(c.stats.avg);
    html+=`<g><title>${cname(c.id)}　平均報酬 ${pct(c.stats.avg)}　最差 5% 平均損失 ${pct(c.stats.es)}</title>`;
    if(c.ok)html+=dot(u,v,c.front?'green':'blue',c.front?4.5:3.5);
    else html+=line(u-3,v-3,u+3,v+3,'red',1.7)+line(u+3,v-3,u-3,v+3,'red',1.7);
    if(c.id===focusId)html+=`<circle cx="${u}" cy="${v}" r="8" fill="none" stroke="var(--ink)" stroke-width="1.6"/>`;
    html+='</g>';
  }
  for(const [r,c] of [[x.baseline,'weak'],[x.hold,'violet']]){
    html+=`<rect x="${px(r.es)-4}" y="${py(r.avg)-4}" width="8" height="8" fill="var(--${c})"/>`;
  }
  fig.innerHTML=html+svgEnd();
}
const scoreCells=s=>[sign(s.avg),pct(s.es),pct(s.dd95),pct(s.ddBreak,1),pct(s.tight,1),num(s.trades,1),money(s.paid)];
function scoreTable(x,interactive=true){
  const cs=x.list.filter(c=>!c.reason);
  const title=['方案','平均報酬','ES 95%','回撤 P95','回撤超標','資金吃緊','平均筆數','平均成本','判斷'];
  const baseRows=[['原部位',...scoreCells(x.baseline),'基準'],['買進持有',...scoreCells(x.hold),'基準'],['現金','0.00%','0.00%','0.00%','0.0%','—','0.0','$0.00','基準']];
  for(const row of baseRows.slice(0,2))row[5]='—';
  if(interactive)for(const [i,o] of (x.originals||[]).entries())if(o.stats)baseRows.push([originalName(report.result.params,i),...scoreCells(o.stats),'對照']);
  return table(title,baseRows.concat(cs.map(c=>({cls:c.id===focusId?'selected':'',cells:[
    interactive?`<button class="link" data-focus="${c.id}">${cname(c.id)}</button>`:cname(c.id),...scoreCells(c.stats),
    c.id===x.pick?'入選':c.ok?(c.front?'前緣':'符合'):'超標'
  ]}))));
}
function stressTable(c){
  const label={gap:'首日跳空 −20% 後持平',slide:'單邊跌 30%',run:'單邊漲 30%',swing:'振幅 ±8%，兩次來回'};
  return table(['固定情境','網格報酬','原部位','最大回撤','期末股數'],c.stress.map(z=>[label[z.name],sign(z.ret),sign(z.passive),pct(z.dd),cn.format(z.qty)]));
}
function compare(){
  const r=report.result,{now:x,params:p}=r,c=focus();
  const no=x.list.filter(v=>v.reason);
  return `<section class="slab">${header(names[4],`${x.list.length} 組設定 · ${x.list.filter(v=>v.ok).length} 組符合風險預算 · ${p.horizon} 日`,focusSelect())}
  ${c?`${metrics([['觀察組合',cname(c.id),c.ok?'符合風險預算':'超出風險預算'],['平均報酬',sign(c.stats.avg),'超額 '+sign(c.excess)],['最差 5% 平均損失',pct(c.stats.es),'VaR 95%　'+pct(c.stats.var95)],['出現虧損',pct(c.stats.loss,1),'輸原部位 '+pct(c.stats.below,1)]])}
  ${iconLegend([['前緣','green','dot'],['其他合格組','blue','dot'],['× 超標','red','dot'],['原部位','weak','dash'],['買進持有','violet','dot']])}
  ${chartPlaceholder('pareto')}
  ${insight(verdict[x.status],verdictText(x),!x.pick)}
<section data-detail="風險解讀">
  ${gateTable(c)}
  <h3>平均報酬與尾端風險</h3>
  <p class="note">${samplingText(c)}</p>
  <p class="note">縱軸為平均報酬。圈選點為目前觀察組合。往左代表最差 5% 路徑的平均損失較小，往上代表平均報酬較高。</p>
  ${c.ok?'':insight('超過限制',c.fail.join('、')+' 超過設定值。僅列示以供比較。',true)}
</section>`:noGrid(x)}
<section data-detail="格數熱圖">
  <h3 style="margin-top:18px">平均報酬減去原部位報酬</h3>
  ${matrix(x)}
  <p class="note">點選格數檢視風險。* 表示超過風險預算，— 表示無法執行。選擇觀察列不會改動入選結果。</p>
</section>
  </section>
  <section data-detail="同路徑比較">${header('同路徑比較',`回撤超過 ${num(p.drawdown,1)}% 的機率上限 ${num(p.probability,1)}% · 資金吃緊機率上限 ${num(p.maxFull,1)}%`)}
    <p class="note">${allocationText(x)}</p>
    ${originalTable(x,p)}
    ${scoreTable(x)}
    <p class="note">ES 95% 為最差 5% 路徑的平均損失，回撤 P95 是最大回撤的第 95 百分位。虧損以正數顯示，若尾端仍有收益，損失可為負。</p>
    ${no.length?`<details open><summary>無法建立的組合（${no.length}）</summary>${table(['組合','原因'],no.map(z=>[cname(z.id),z.reason]))}</details>`:''}
  </section>
  ${c?`<section data-detail="壓力測試">${header('壓力測試 · '+cname(c.id),'固定假設，沒有對應的發生機率')}
    ${stressTable(c)}
    ${metrics([['一般成本',sign(c.stats.avg),'模擬平均報酬'],['雙倍成本',sign(c.double.avg),'同一組格線'],['現金不夠一格',pct(c.stats.tight,1),'任一日收盤'],['無法足額調整',pct(c.stats.short,1),'現金或庫存限制']])}
    <p class="note">跳空情境從第一天開盤立即下跌，其他情境從前收開盤，於模擬期內線性漲跌或依正弦路徑震盪。雙倍成本會把比例和最低費用同時加倍。</p>
  </section>`:''}
  ${explain(`<p>每一期計算期末現金加剩餘股數乘上收盤價，除以期初資產後減 1。原部位以${p.initial_inventory==null?'近半數資金持股':p.initial_inventory+' 股起算'}，全期不交易。買進持有在期初以可用資金買足整股。各基準不扣建立或最終清算費用。</p>
    <p>先淘汰格線、股數及來回淨差不合格的組合，再要求回撤超標和現金不足的機率均在預算內。若另一組平均報酬不低、尾端損失不高且至少一項嚴格改善，原組合就不在前緣。依模擬平均報酬選擇，必須同時高於原部位與現金，否則維持原部位。</p>
    <p>配對標準誤先在每條路徑算「網格報酬減原部位報酬」，再將差值的樣本標準差除以路徑數的平方根。1 bp 等於 0.01 個百分點。兩個標準誤只做提示，不參與排名。</p>
    <p>固定候選集合採全部枚舉，沒有以測試期結果挑選模型。多目標工具僅供原理延伸。本次比較不保證全域最優或未來盈利。</p>`,['grid','paired','multi','test'])}`;
}
function plotPeriods(){
  const fig=$('periodGraph'),W=fig.clientWidth;if(!W)return;
  const fs=report.result.folds,H=fig.clientHeight,M=58,B=H-37,T=9;
  const peak=Math.max(.0001,...fs.map(f=>Math.abs(f.excess)));
  const y=v=>(B+T)/2-(B-T)*v/peak/2;
  const step=(W-M-8)/fs.length,w=Math.min(42,step*.65);
  let html=svgOpen(W,H,'依時間排序，網格規則相對原部位的每期超額報酬');
  for(const v of [-peak,0,peak]){
    html+=line(M,y(v),W-4,y(v),v?'line':'weak')+svgText(M-4,y(v)+4,pct(v,2),'end');
  }
  fs.forEach((f,i)=>{
    const x=M+step*(i+.5);
    html+=`<rect x="${x-w/2}" y="${Math.min(y(0),y(f.excess))}" width="${w}" height="${Math.max(1.6,Math.abs(y(f.excess)-y(0)))}" fill="var(--${!f.selection?'weak':f.excess>=0?'green':'red'})"><title>${f.date}　${sign(f.excess,3)}</title></rect>`;
    if(step>=49||i%Math.ceil(47/step)===0)html+=svgText(x,H-12,step>=49?shortDate(f.date):'#'+(i+1),'middle');
  });
  fig.innerHTML=html+svgEnd();
}
const ruleLabel=fold=>fold.selection?cname(fold.selection):fold.status==='risk'?'原部位 · 風險':fold.status==='infeasible'?'原部位 · 不可行':'原部位 · 無優勢';
function historyTable(r){
  return table(['估計日','驗證至','採用方案','網格規則','原部位','買進持有','超額報酬','最大回撤','估計區間'],r.folds.map(f=>[f.date,f.end,ruleLabel(f),sign(f.ret),sign(f.baseline),sign(f.hold),sign(f.excess,3),pct(f.dd),f.actual[r.params.band].hit?'涵蓋':'越界']));
}
function actualDetail(){
  const {result:r,rows}=report,c=focus();
  if(!r.check||!showActual)return '';
  const ck=r.check,z=c?ck.runs[c.id]:ck.passive;
  const plain=a=>[sign(a.ret),pct(a.dd),money(a.paid),money(a.cash),money(a.stock),money(a.value)];
  return `<h3 style="margin-top:16px">估計日後 ${r.params.horizon} 日 · ${c?cname(c.id):'原部位'}</h3>
  ${table(['方案','期末報酬','最大回撤','成本','期末現金','庫存市值','期末總值'],[
    ['當時規則',...plain(ck.result)],['原部位',...plain(ck.passive)],['買進持有',...plain(ck.hold)],
    ...(c&&r.now.pick!==c.id?[[cname(c.id)+'（觀察）',...plain(z)]]:[])
  ])}
  ${pnlBreakdown(c)}
  ${c?`<details open><summary>${cname(c.id)} 的歷史訊號與調整</summary>
  ${z.orders.length?table(['開盤日期','前收','開盤','預計股數','實際股數','費用','剩餘股數','現金'],z.orders.map(o=>[rows[Math.min(r.index,125)+o.day].date,money(o.signal),money(o.open),o.wanted,o.trade,money(o.fee),o.qty,money(o.cash)])):'<p>這一段沒有完整跨格後可在次日執行的調整。</p>'}
  <p class="note">正數為買入，負數為賣出。若可用現金或股數不夠，調整量會縮小，未執行的部分不重送。參考格依訊號移動。</p></details>`:''}`;
}
function history(){
  const r=report.result,{params:p,summary:s}=r;
  const candidate=focus();
  const matched=candidate?r.folds.filter(f=>f.scores[candidate.id]):[];
  return `<section class="slab">${header(names[5],`每期重新估計 · 前 ${p.lookback} 日選參數，後 ${p.horizon} 日驗證`,focusSelect()+reveal())}
   ${s?`${metrics([['完整驗證期',s.n+' 期','期間不重疊'],['選出網格',s.taken+' 期','勝過原部位 '+s.wins+' 期'],['平均超額報酬',sign(s.excess,3),'每期算術平均',s.excess>0?'pos':s.excess<0?'neg':''],['最差單期回撤',pct(s.worst),'按收盤淨值']])}
   ${chartPlaceholder('periodGraph')}
   <section data-detail="逐期結果">${insight(s.excess<=0?'未見平均優勢':'樣本平均超過原部位',`規則每期平均 ${sign(s.avg)}，原部位 ${sign(s.baseline)}，買進持有 ${sign(s.hold)}。各期獨立重設資金，沒有把多期結果連乘。`,s.excess<=0)}
   ${historyTable(r)}<p class="note">「原部位」代表該期沒有符合條件的網格，採用原先持股。選擇只看估計日以前的模擬，圖表顯示每一期減去原部位的報酬。</p>
   ${matched.length?`<p class="note">若固定觀察 ${cname(candidate.id)}，可建立的 ${matched.length} 期平均報酬為 ${sign(matched.reduce((s,f)=>s+f.scores[candidate.id].ret,0)/matched.length)}。此項事後比較未納入選模。</p>`:''}</section>`:
    insight('資料不足',`至少需要 ${p.lookback+p.horizon+1} 筆乾淨日線才能完整走完一期。請增加歷史資料、改用較晚的估計日或縮短回看期。`,true)}
   ${r.skips.length?`<section data-detail="跳過的驗證期">${r.skips.map(f=>'<p>'+f.date+'　'+f.message+'</p>').join('')}</section>`:''}
    ${futureNote()}
    ${showActual&&r.check?'<section data-detail="本期損益與訊號">'+actualDetail()+'</section>':''}</section>
  ${explain(`<p>從所選估計日往前取最多 12 個不重疊的驗證期間。每一輪只看當時已知的資料，重新擬合、模擬、篩選及選擇。測試期間使用次日開盤調整，最後一天收盤的訊號沒有後續開盤可用，因此不再交易。</p>
    <p>歷史模擬採連續日線，沒有使用最高與最低價推測成交。樣本少、趨勢轉換、手續費和反覆試參數都可能改變結果。若根據這些結果改進方法，還需獨立保留另一段未見資料。</p>`,['test','grid'])}`;
}
function render(){
  if(!report)return;
  const r=report.result,p=r.params;
  syncGridAction();
  renderFit();
  $('identity').innerHTML=`<h2><span class="subject">${report.ticker}</span><span class="studyName"> 網格研究</span><span class="period">。</span></h2>
    <div class="meta"><span><b>${money(r.now.base)}</b></span><span>估計日 ${r.date}</span><span>回看 ${p.lookback} 日${p.lookback<252?'（短樣本）':''} · ${p.horizon} 日實驗</span><span>${modName(p)} · ${report.source==='apple'?'歷史教學樣本':dataNames[report.source]}</span></div>`;
  $('steps').innerHTML=titles.map((t,k)=>`<button data-page="${k}" aria-pressed="${k===currentPage}"><span>0${k+1}</span>${t}</button>`).join('');
  $('stage').innerHTML=[market,paths,interval,spacing,compare,history][currentPage]();
  ui.details();
  observer.disconnect();
  observer.observe($('stage').querySelector('figure')||$('workspace'));
  plot();
}
function redrawKeep(el){
  const selector=el.dataset.change||el.dataset.focus?'[data-change="focus"]':el.dataset.opt?'[data-opt="'+el.dataset.opt+'"]':'[data-action="reveal"]';
  render();
  $('stage').querySelector(selector)?.focus({preventScroll:true});
}
$('workspace').onclick=$('dialogBody').onclick=e=>{
  const el=e.target.closest('button');
  if(!el)return;
  if(el.id==='license')return ui.license();
  if(!report)return;
  if(el.dataset.page!==undefined){
    currentPage=+el.dataset.page;render();
    $('steps').children[currentPage].focus({preventScroll:true});
  }else if(el.dataset.action==='reveal'){showActual=!showActual;redrawKeep(el)}
  else if(el.dataset.action==='past'){
    if(dirty||task){ui.settings();status('請先完成目前的設定。');return}
    $('past').click();
  }else if(el.dataset.focus){
    $('modal').close();
    focusId=el.dataset.focus;
    redrawKeep(el);
  }
};
$('workspace').onchange=e=>{
  const el=e.target;
  if(el.dataset.change==='focus')focusId=el.value;
  else if(el.dataset.opt==='grid')focusOverlay=el.checked;
  else if(el.dataset.opt==='path')firstPath=el.checked;
  else return;
  redrawKeep(el);
};
function record(){
  const {rows,result:r,fullfp,fp,key,saved,...data}=report;
  const {check,checkEnd,checkError,...prior}=r;
  return {schema:'grid-lab/research-1',...data,asOfHash:fp,observed:focusId,
    view:{gridOverlay:focusOverlay,illustrativePath:firstPath,showActual:Boolean(showActual&&check)},
    unit:'USD, returns and probabilities expressed as decimals, fees in basis points and dollars',
    assumptions:['daily close signal; next open execution','whole shares, no margin or short selling','initial holdings marked at start; no terminal liquidation','no dividend cash, tax or interest credited'],
    result:prior,...(showActual&&check?{revealed:{check,checkEnd,fullfp}}:{}),references:refs,
    notice:'僅供學術研究、教學示範與交流，不構成投資建議。歷史與模擬結果不代表未來績效。'};
}
function printReport(){
  if(!report){$('printView').innerHTML='<p>實驗尚未完成，沒有可列印的結果。</p>';return}
  const r=report.result,{now:x,params:p,summary:s}=r,c=focus(),b=x.bands[p.band];
  const lab=document.querySelector('.brand .mark').outerHTML;
  const next=Boolean(showActual&&r.check);
  const appendix=next?5:4,assessed=x.list.find(item=>item.id===x.assessment?.evaluated);
  const foot=i=>`<div class="paperFoot"><span>Grid Lab　/　${report.ticker}　/　${r.date}</span><b>0${i}</b></div>`;
  const lineTitle=(t,i)=>`<div class="paperHead"><h2>${t}<span class="period">。</span></h2><span>${report.ticker}　 /　 0${i}</span></div>`;
  const caution=`<p class="legal">${record().notice}</p>`;
  const disclaimer=`<p class="explain">${allocationText(x)}收盤決策、次日開盤調整。各期以相同設定重新計算，期末按收盤價計入持股。未計建立及最終清算費用、稅、利息與額外股息現金流。無法判定盤中成交順序。</p>`;
  $('printView').innerHTML=`<section class="sheet">
  <div class="paperCover">
   <div><div class="brand">${lab}<b>美股網格實驗室</b><em>Grid Lab</em></div>
    <h1>${report.ticker} 網格研究<span class="period">。</span></h1>
    <p>${r.date}　 /　 ${p.horizon} 個交易日　 /　 美元</p>
   </div>
  </div>
  <div class="sheetBody">
    ${dirty||task?'<p class="printWarning">以下為上次完成的實驗。新設定尚未套用。</p>':''}
    <p class="subtle">${dataNames[report.source]} · ${report.basis} · ${sessions[report.market.session]} · 估計資料 ${r.start} 至 ${r.date}</p>
    <p><b>${fitSummary(x)}</b> 雙向成交、費後獲利、勝過不交易、回撤未超標且現金充足才計入。此為模擬符合比例，不能當成獲利機率。</p>
    ${metrics([['估計下界',money(b.l)],['估計上界',money(b.u)],['全程涵蓋率',pct(b.hit,1)],['歷史未出界',s?s.hits[p.band]+' / '+s.n+' 期':'無資料']])}
    <h2>${x.pick?cname(x.pick)+' 通過模擬條件':verdict[x.status]}<span class="period">。</span></h2><p>${verdictText(x)}</p>
    ${responsiveFigure(w=>forecastSvg(w,2,true))}
    <p class="subtle">實線為已知收盤，藍帶為每日收盤分布，橘色虛線為網格上下界。${focusOverlay&&c?'細虛線為觀察組合的格線。':''}${next?'金線為後續實際收盤，紅點為超出區間的日高或日低。':''}</p>
    ${table(['區間估法','下界','上界','模擬全程涵蓋','歷史未出界'],Object.entries(x.bands).map(([k,z])=>({cls:k===p.band?'selected':'',cells:[bands[k],money(z.l),money(z.u),pct(z.hit),s?s.hits[k]+' / '+s.n:'無資料']})))}
    <p class="explain">${modName(p)} · 目標涵蓋率 ${p.coverage}% · ${num(p.paths,0)} 條路徑 · 回看 ${p.lookback} 日 · 亂數種子 ${p.seed}${p.model==='bootstrap'?' · 平均區塊 '+p.block+' 日':''}。模擬涵蓋率不代表獲利機率。</p>
    ${caution}${foot(1)}
  </div></section>
  <section class="sheet"><div class="sheetBody">
    ${lineTitle('參數與風險比較',2)}
    <p>模擬資金 ${money(p.capital)}。單邊 ${p.bps} bp，每單最低 ${money(p.minFee)}。回撤高於 ${p.drawdown}% 的機率上限為 ${p.probability}%，資金吃緊機率上限為 ${p.maxFull}%。</p>
    ${scoreTable(x,false)}
    <p class="explain">ES 95% 是最差 5% 情境的平均損失。P95 是第 95 百分位。前緣表示沒有其他合格組合可以在不犧牲平均報酬的情況下降低 ES，或在不增加 ES 的情況下提高報酬。共 ${x.list.filter(t=>t.reason).length} 組未能建立。</p>
    ${c?`<h3>另外觀察　/　${cname(c.id)} · 每格 ${c.q} 股</h3>
      <p>最小格距 ${money(c.minStep)}，扣除兩邊成本後最小整格淨差 ${money(c.minNet)}。單邊成本加倍後的平均報酬為 ${sign(c.double.avg)}。表內橘底為觀察組合。規則的選擇仍以首頁為準。</p>
      ${stressTable(c)}<p class="explain">${samplingText(c)}</p>`:noGrid(x)}
    ${foot(2)}
  </div></section>
  <section class="sheet"><div class="sheetBody">
    ${lineTitle('歷史驗證',3)}
    ${s?`<p>以當時可取得的資料重跑，每期選擇只依估計日和之前的資料完成。若無合格優勢，維持原部位。</p>
    ${metrics([['規則平均報酬',sign(s.avg)],['原部位平均報酬',sign(s.baseline)],['平均超額報酬',sign(s.excess,3)],['採用網格',s.taken+' / '+s.n+' 期']])}
    ${historyTable(r)}`:'<p>沒有足夠資料完成逐期驗證。</p>'}
    ${r.skips.length?'<p>有 '+r.skips.length+' 期未通過資料或模型檢核，未計入結果。</p>':''}
    ${disclaimer}
    <h3>研究依據</h3>
    <p>先依可用資金、格距與成本排除無法執行的組合，再檢核回撤與現金不足機率。選擇平均模擬報酬最高且同時勝過原部位和現金的候選。測試結果若已用於調參，應另留未見資料驗證。</p>
    ${links(['block','garch','atr','grid','ou2','paired','test',...(report.source==='apple'?['data']:report.source==='superpy'?['superpy']:[])])}
    <p class="explain checksum">Grid Lab ${r.version}　·　研究編號 ${report.studyId?.slice(0,16)||'未取得'}　·　美東交易日<br>估計日及之前資料 SHA-256　${report.fp||'未取得'}</p>
    ${caution}${foot(3)}
  </div></section>
  ${next?`<section class="sheet"><div class="sheetBody">
    ${lineTitle('揭曉後續走勢',4)}<p>${r.date} 收盤估計，驗證至 ${r.checkEnd}。期間最低 ${money(r.check.lo)}，最高 ${money(r.check.hi)}。${firstExitText(r.check,p)}</p>
    ${actualDetail()}
    ${disclaimer}${caution}${foot(4)}
  </div></section>`:''}
  ${x.originals?.length?`<section class="sheet"><div class="sheetBody">
    ${lineTitle('原設定與採用門檻',appendix)}
    <p>${allocationText(x)}</p>
    ${originalTable(x,p)}
    ${assessed?gateTable(assessed):noGrid(x)}
    <p>${verdictText(x)} 研究區間只供比較，未修改原網格或啟動監控。</p>
    ${caution}${foot(appendix)}
  </div></section>`:''}`;
}

function exportDialog(){
  if(!report||task||dirty)return;
  printReport();
  document.body.classList.add('reportOpen');
  $('reportBar').hidden=false;
  ui.preview();$('back').focus({preventScroll:true});
}
function closeReport(){
  if(!document.body.classList.contains('reportOpen'))return;
  document.body.classList.remove('reportOpen');
  $('reportBar').hidden=true;
  ui.leavePreview();$('printView').replaceChildren();
  $('export').focus({preventScroll:true});plot();
}
function reportFile(ext){
  const suffix=showActual&&report.result.check?'revealed':'estimate';
  return ['Grid-Lab',report.ticker,report.result.date,report.studyId?.slice(0,12),focusId||'baseline',suffix].filter(Boolean).join('-')+'.'+ext;
}
function saveStatic(){
  const page=document.documentElement.cloneNode(false);
  page.lang='zh-Hant-TW';
  const head=document.head.cloneNode(true);
  head.querySelectorAll('script,meta[name="grid-lab-generation"]').forEach(node=>node.remove());
  head.querySelector('title').textContent=report.ticker+' · '+report.result.date+(showActual&&report.result.check?' 含揭曉':' 估計')+' ｜ Grid Lab 網格研究';
  const policy=head.querySelector('meta[http-equiv="Content-Security-Policy"]');
  policy.content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'";
  const body=document.createElement('body');body.className='reportOpen standalone';
  const view=$('printView').cloneNode(true);
  for(const d of view.querySelectorAll('details'))d.open=true;
  body.append(view);
  const license=document.createElement('details');
  license.className='license';
  license.innerHTML='<summary>字型授權</summary><pre></pre>';
  license.querySelector('pre').textContent=$('fontLicense').textContent;
  body.append(license);page.append(head,body);
  download(reportFile('html'),'<!doctype html>\n'+page.outerHTML,'text/html;charset=utf-8');
}
$('savePage').onclick=saveStatic;
$('json').onclick=()=>download(reportFile('json'),JSON.stringify(record(),null,2),'application/json');
$('print').onclick=()=>window.print();
$('back').onclick=closeReport;
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeReport()});
$('export').onclick=exportDialog;
window.addEventListener('beforeprint',printReport);
window.addEventListener('afterprint',()=>{if(!document.body.classList.contains('reportOpen')){$('printView').replaceChildren();plot()}});
// A saved snapshot and a candidate ID are the only inputs. The server computes
// the same cent-precision layout for the preview and the workbench editor.
function syncGridAction(busy=!!task){
  const button=$('gridOpen'),portfolio=report?.result.params.portfolio;
  const synthetic=['range','trend','shock'].includes(report?.source);
  const multi=portfolio?.grids.length>1;
  const reviewOnly=portfolio&&(!report.result.now.pick||!portfolio.target_id);
  const reviewLabel=multi?'檢視格線與整併':'檢視格線差異';
  $('gridAction').textContent=synthetic?'合成情境無法帶回':reviewOnly?reviewLabel:'帶回工作台建草稿';
  $('gridTitle').textContent=multi||reviewOnly?reviewLabel:'預覽工作台草稿';
  button.disabled=busy||dirty||!report?.saved||synthetic;
  button.title=synthetic?'合成情境沒有對應的美股代號，請改用美股日線。':
    busy?'請等研究完成。':dirty?'請重新試算後再帶回。':!report?.saved?'研究完成並存入紀錄後即可預覽。':
    reviewOnly?'先檢視格線。須有入選組合並指定保留的網格才能帶回草稿。':
    '先預覽區間、起始價和固定價差。帶回草稿不會啟動監控或送單。';
}
let gridRevision=0, sendingGrid=false;
const gridChoice=()=>({research_id:report.key,candidate:$('gridCandidate').value});
async function previewGrid(){
  const revision=++gridRevision,choice=gridChoice();
  $('gridStartup').hidden=true;
  $('gridStartup').replaceChildren();
  $('gridSend').disabled=true;
  $('gridFacts').hidden=true;
  const merge=$('gridMergeNote');
  merge.textContent=report.mergeNote||'';
  merge.hidden=!merge.textContent;
  if(!choice.candidate){
    $('gridWarning').textContent=$('gridCandidate').disabled?'沒有可建立格線的組合。':
      report.result.now.pick?'請選擇要檢視的格線。':
      report.result.params.portfolio?'本次未選出新格線。可以選一組查看差異，不會建立草稿。':
      '本次未選出新格線。請自行選一組檢視後再決定是否帶入。';
    return;
  }
  $('gridWarning').textContent='正在核對工作台的價差與格線…';
  try{
    const draft=await archive.api('grid',choice);
    if(revision!==gridRevision)return;
    const {original,levels}=draft;
    const facts=$('gridFacts');
    facts.replaceChildren();
    for(const [label,value] of [
      ['研究區間',original.lower_price+' – '+original.upper_price+' 美元'],
      ['工作台區間',levels.lower_price+' – '+levels.upper_price+' 美元'],
      ['固定價差',levels.gap+' 美元 × '+draft.intervals+' 格'],
      ['起始價',levels.start_price+' 美元（估計日收盤 '+original.close+'）']
    ]){
      const term=document.createElement('dt'),detail=document.createElement('dd');
      term.textContent=label;detail.textContent=value;facts.append(term,detail);
    }
    facts.hidden=false;
    const notes=[];
    if(draft.startup){
      const section=$('gridStartup');
      section.hidden=false;
      const note=document.createElement('p');
      note.textContent='對照目前目標網格的錨點和分配股數。只比較新格線，不套用原持股或修改策略。';
      section.append(note,StartupView.panel(draft.startup.comparison,{edit:true,mode:"lab"}));
    }else if(draft.startup_unavailable)notes.push(draft.startup_unavailable);
    if(draft.review){
      const v=draft.review,s=v.retained;
      if(s){
        for(const [label,value] of [
          ['預計保留的網格',v.target_name],
          ['保留設定',gridMode[s.mode]+' · '+({both:'雙向',buy:'只買',sell:'只賣'})[s.direction]+' · '+s.currency+' · 每次 '+s.quantity+' 股'],
          ['原區間與格距',s.lower_price+' – '+s.upper_price+' · '+s.gap+(s.gap_unit==='percent'?'%':' 美元')],
          ['原錨點與停止日',s.anchor+' · '+s.end_date+'（不重設、不展延）'],
          ['原啟動跨格方式',StartupView.setting(s)],
          ['研究起始持股',v.inventory+' 股，不寫入新網格的期初帳']
        ]){
          const dt=document.createElement('dt'),dd=document.createElement('dd');
          dt.textContent=label;dd.textContent=value;facts.append(dt,dd);
        }
      }
      if(v.expiry?.grids.some(g=>g.exceeds))notes.push('研究期間超過部分原網格停止日。');
      if(v.anchor_differs)notes.push('換算起始價與原錨點不同。');
      notes.push(...v.blockers);
      if(!v.draft_operation)notes.push('只供對照，未帶入既有網格設定。');
    }
    if(!draft.passed_risk)notes.push('這組未通過研究的風險條件。');
    else if(!draft.selected)notes.push('這是觀察組合，未獲本次篩選採用。');
    if(draft.candidate.startsWith('log-'))notes.push('工作台只支援固定價差，等比將轉為等差。');
    if(+draft.max_difference)notes.push('對齊美分後，與原格線最多相差 '+draft.max_difference+' 美元。');
    notes.push('起始價取最接近收盤的內側格線。');
    $('gridWarning').textContent=notes.join('');
    $('gridSend').disabled=!!draft.review&&!draft.review.draft_operation;
  }catch(e){if(revision===gridRevision)$('gridWarning').textContent=e.message}
}
$('gridOpen').onclick=()=>{
  if($('gridOpen').disabled||!report?.saved||task||dirty)return;
  $('gridSend').textContent='在工作台開啟草稿';
  const {now,date}=report.result,select=$('gridCandidate');
  $('gridSymbol').textContent=report.ticker+' · '+dataNames[report.source];
  $('gridDate').textContent='估計日 '+date+' · 歷史資料，請核對最新行情';
  const valid=now.list.filter(c=>!c.reason);
  select.replaceChildren(new Option('請選擇格線',''));
  for(const c of valid)select.add(new Option(cname(c.id)+(c.id===now.pick?' · 篩選採用':''),c.id));
  select.disabled=!valid.length;
  select.value=now.pick?(focusId||now.pick):'';
  $('gridDialog').showModal();
  previewGrid();
};
$('gridCandidate').onchange=previewGrid;
$('gridClose').onclick=()=>$('gridDialog').close();
$('gridDialog').oncancel=e=>{if(sendingGrid)e.preventDefault()};
$('gridSend').onclick=async()=>{
  if(sendingGrid||$('gridSend').disabled||!$('gridCandidate').value)return;
  sendingGrid=true;
  $('gridClose').disabled=$('gridSend').disabled=$('gridCandidate').disabled=true;
  try{
    await archive.api('grid',{...gridChoice(),action:'send'});
    $('gridSend').textContent='已送到工作台';
    $('gridWarning').textContent='已送到工作台，請切回核對草稿。若已有其他表單正在編輯，請在 90 秒內完成或關閉，接著會開啟新增網格。';
  }catch(e){
    $('gridWarning').textContent=e.message;
    $('gridSend').disabled=$('gridCandidate').disabled=false;
  }finally{sendingGrid=false;$('gridClose').disabled=false}
};
window.addEventListener('pagehide',()=>{if(task)finish()});
let savedExperiment=null;
async function create(example=false){
  savedExperiment=null;report=null;focusId=null;currentPage=2;
  observer.disconnect();
  $('recordPanel').hidden=true;$('experimentTools').hidden=false;
  $('identity').innerHTML='<h2>新增研究<span class="period">。</span></h2><div class="meta">選擇標的與資料來源</div>';
  $('research').hidden=true;$('fitOpen').hidden=true;$('busy').hidden=false;$('export').disabled=true;syncGridAction();
  $('busy').innerHTML='<h2>準備研究</h2><p>在「實驗設定」選擇資料來源與標的。</p>';
  $('saveState').textContent='';$('saveAgain').hidden=true;
  clearGrids();form.reset();$('model').onchange();$('source').value=example?'apple':'superpy';
  ui.settings();
  await sourceChanged();
  if(example&&source==='apple'&&dataset.length&&$('control').open)$('past').click();
}
$('control').addEventListener('close',()=>{
  if(!report&&!task){
    ++fileTicket;setDailyIdle();archive.openList();$('historyClose').hidden=true;
  }
});
function showRecord(study,request){
  if(!savedExperiment)savedExperiment={report,currentPage,showActual,focusId,hoverDay,dirty,focusOverlay,firstPath};
  const {symbol,source,basis,market,studyId,fp,fullfp,rows,dataStart,provenance,...result}=study.result;
  report={result,ticker:symbol,source,basis,market,studyId,fp,fullfp,rows,dataStart,provenance,
          key:study.research_id,saved:true,mergeNote:study.merge_note};
  const p=result.params;
  currentPage=['market','paths','interval','spacing','comparison','history'].indexOf(request?.page||'interval');
  if(currentPage<0)currentPage=2;
  showActual=false;dirty=false;firstPath=false;focusOverlay=false;hoverDay=p.horizon;
  focusId=request?.candidate||result.now.focus;
  $('experimentTools').hidden=true;$('recordPanel').hidden=false;
  $('research').hidden=false;$('busy').hidden=true;$('stale').hidden=true;$('export').disabled=false;
  $('returnExperiment').textContent=savedExperiment.report?'回到我的實驗':'回到研究清單';
  $('recordTitle').textContent=study.origin==='agent'?'AI Agent 研究':'手動研究';
  $('recordTime').textContent=archive.stamp(study.created)+' 完成';
  $('recordFacts').replaceChildren();
  for(const [name,value] of [
    ['資料來源',dataNames[source]],['估計日',result.date],['模型',modName(p)],
    ['回看與模擬',p.lookback+' 日 ／ '+p.horizon+' 日'],['路徑數',num(p.paths,0)],
    ['區間方法',bands[p.band]+' · '+p.coverage+'%'],['格線',p.grid==='both'?'等差與等比':gridName(p.grid)],
    ['模擬總資產',money(p.capital)],['成本',p.bps+' bp · 最低 '+money(p.minFee)],
    ...(result.now.allocation?[['起始持股',result.now.allocation.initial+' 股'],['每次股數',p.fixed_quantity??'依格數換算']]:[]),
    ['回撤警戒',p.drawdown+'%'],['超標機率上限',p.probability+'%'],['資金吃緊上限',p.maxFull+'%'],
    ...(p.model==='bootstrap'?[['平均區塊',p.block+' 日']]:[]),
    ['亂數種子',p.seed],['研究編號',studyId.slice(0,16)]
  ]){
    const dt=document.createElement('dt'),dd=document.createElement('dd');
    dt.textContent=name;dd.textContent=value;$('recordFacts').append(dt,dd);
  }
  $('recordNote').textContent='這是當時的研究結果，未重新取價。'+(provenance?.warnings?.join(' ')||'');
  render();
}
$('returnExperiment').onclick=()=>{
  const saved=savedExperiment;
  if(!saved)return;
  if(!saved.report){archive.openList();return}
  ({report,currentPage,showActual,focusId,hoverDay,dirty,focusOverlay,firstPath}=saved);
  savedExperiment=null;
  $('recordPanel').hidden=true;$('experimentTools').hidden=false;
  $('busy').hidden=!!report;$('research').hidden=!report;$('stale').hidden=!dirty||!report;
  $('export').disabled=dirty||!report;
  if(report)render();else syncGridAction();
};
return {
  saved(key,expiry,mergeNote){
    for(const item of [report,savedExperiment?.report])if(item?.key===key){
      item.saved=true;
      item.mergeNote=mergeNote;
      if(expiry)item.result.now.expiry=expiry;
    }
    if(expiry&&report?.key===key&&currentPage===4)render();
    syncGridAction();
  },
  create,present:showRecord,busy:()=>!!task||$('fetchDaily').disabled,
  dispose(){++fileTicket;if(task)finish();observer.disconnect()}
};
})();
