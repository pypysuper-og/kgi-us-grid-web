/* Grid Lab research core. No DOM, storage, accounts or network. Both browser and worker load this file. */
(function (root) {
'use strict';
const VERSION='1.1.0', DAY=86400000, NSET=[4,6,8,12,16,24,32,48,64];
const DEFAULTS=Object.freeze({lookback:252,horizon:20,paths:5000,block:5,seed:314159,coverage:90,band:'path',
  model:'bootstrap',grid:'both',capital:10000,bps:5,minFee:0,drawdown:15,probability:10,maxFull:25});
const SCHEMA={date:['date','day','日期','交易日期','交易日','年月日','datetime','時間'],
  symbol:['symbol','ticker','id','股票代號','股票代碼','證券代號','標的','代號','商品代號'],
  o:['open','o','開盤','開盤價','開'],h:['high','h','最高','最高價','高'],
  l:['low','l','最低','最低價','低'],c:['close','c','收盤','收盤價','收'],
  v:['volume','vol','v','成交量','成交量(股)','成交股數','交易量']};
const req=(b,m)=>{if(!b)throw new Error(m)};
function symbol(s){
  s=String(s??'').trim().toUpperCase();
  req(/^[A-Z0-9][A-Z0-9.-]{0,14}$/.test(s),'請輸入 1 至 15 字元的標的代號，可使用英數、句點及連字號。');
  return s;
}
function dateValue(s){
  const m=/^(\d{4})[-\/]?(\d{2})[-\/]?(\d{2})$/.exec(s);
  if(!m)return null;
  const time=Date.UTC(+m[1],+m[2]-1,+m[3]);
  const d=new Date(time);
  if(+m[1]<1900||d.getUTCFullYear()!==+m[1]||d.getUTCMonth()+1!==+m[2]||d.getUTCDate()!==+m[3]||d.getUTCDay()%6===0)return null;
  return d.toISOString().slice(0,10);
}
function fieldNumber(s){
  s=String(s).trim();
  if(/^\d{1,3}(,\d{3})+(\.\d+)?$/.test(s))s=s.replaceAll(',','');
  return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(s)?Number(s):NaN;
}
function lineFields(line,sep,n){
  const out=[];let field='',quoted=false,done=false;
  for(let i=0;i<line.length;i++){
    const ch=line[i];
    if(quoted){
      if(ch==='"'){
        if(line[i+1]==='"'){field+='"';i++}else{quoted=false;done=true}
      }else field+=ch;
    }else if(ch===sep){out.push(field.trim());field='';done=false}
    else if(ch==='"'&&!field.trim()&&!done){field='';quoted=true}
    else if(ch==='"'||(done&&ch.trim()))throw new Error('CSV 第 '+n+' 列的引號格式不正確。');
    else field+=ch;
    req(out.length<=100&&field.length<=500,'CSV 欄位過多或內容過長，請只保留日 K 所需欄位。');
  }
  req(!quoted,'CSV 第 '+n+' 列的引號未成對。');
  out.push(field.trim());return out;
}
function parseCSV(raw,defaultSymbol=''){
  req(typeof raw==='string'&&raw.length<=8*1024*1024,'CSV 限 8 MB 以內。');
  const lines=raw.replace(/^\uFEFF/,'').trim().split(/\r\n?|\n/);
  req(lines.length>1&&lines.length<=100001,'CSV 需要標題與日線資料，最多 100,000 列。');
  const sep=['\t',';',','].sort((a,b)=>lines[0].split(b).length-lines[0].split(a).length)[0];
  const fields=lineFields(lines[0],sep,1).map(s=>s.toLowerCase().replace(/\s+/g,'').replaceAll('（','(').replaceAll('）',')'));
  const cols={};
  for(const [k,names] of Object.entries(SCHEMA)){
    const idx=fields.map((x,i)=>names.includes(x)?i:-1).filter(i=>i>=0);
    req(idx.length<=1,'CSV 有重複的 '+names[0]+' 欄位。');
    if(idx.length)cols[k]=idx[0];
    else req(k==='v'||k==='symbol','缺少 '+names[0]+' 欄位。請使用範例 CSV 的日期及開高低收欄名。');
  }
  const groups=new Map();
  let unnamed=false;
  for(let i=1;i<lines.length;i++){
    if(!lines[i].trim())continue;
    const f=lineFields(lines[i],sep,i+1), err='CSV 第 '+(i+1)+' 列';
    req(f.length===fields.length,err+' 的欄位數與標題不同，千分位數字請用雙引號包住。');
    const row={date:dateValue(f[cols.date])};
    req(row.date,err+' 的日期不合規。請提供交易日 YYYY-MM-DD、YYYY/MM/DD 或 YYYYMMDD 的美股日線。');
    if(cols.symbol===undefined)unnamed=true;
    const key=symbol(unnamed?defaultSymbol:f[cols.symbol]);
    for(const k of ['o','h','l','c']){
      row[k]=fieldNumber(f[cols[k]]);
      req(row[k]>0&&row[k]<=1e7,err+' 的價格需為正數，請檢查空值、格式與價格單位。');
    }
    req(row.h>=Math.max(row.c,row.o)&&row.l<=Math.min(row.c,row.o),err+' 的開收盤價超出最高最低範圍。');
    row.v=cols.v===undefined||f[cols.v]===''?null:fieldNumber(f[cols.v]);
    req(row.v===null||(Number.isFinite(row.v)&&row.v>=0),err+' 的成交量不正確。');
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(row);
  }
  for(const [key,rows] of groups){
    rows.sort((a,b)=>a.date<b.date?-1:a.date>b.date?1:0);
    for(let j=1;j<rows.length;j++)req(rows[j].date!==rows[j-1].date,key+' 的 '+rows[j].date+' 有重複資料。每個交易日限一筆。');
  }
  req(groups.size,'找不到日線資料。');
  return {groups,unnamed};
}
// ATR(14) needs 14 price changes plus the preceding close. Only count rows
// through the estimate date, even when later prices exist for a blind check.
const LOOKBACKS=[252,126,63,42,21,14];
function resolveLookback(count,requested='auto'){
  const best=LOOKBACKS.find(days=>days<count);
  req(best,'截至估計日只有 '+count+' 筆日線，計算 14 日波動至少需要 15 筆。請選較晚的估計日或等待更多日線。');
  if(requested==='auto')return best;
  req(LOOKBACKS.includes(requested)||requested===504,'請選擇有效的回看期。');
  req(count>requested,'截至估計日只有 '+count+' 筆，回看 '+requested+' 日至少需要 '+(requested+1)+' 筆。可改用自動（'+best+' 日）。');
  return requested;
}
function settings(input={}){
  const optional=['fixed_quantity','initial_inventory','portfolio','capital_source'];
  for(const key of Object.keys(input))req(Object.hasOwn(DEFAULTS,key)||optional.includes(key),'不支援的參數 '+key);
  const p={...DEFAULTS,...input};
  for(const [k,values] of Object.entries({model:['bootstrap','garch'],grid:['both','linear','log'],
    band:['path','center','equal','terminal'],lookback:[...LOOKBACKS,504],horizon:[5,10,20,40,60],
    paths:[1000,2000,5000,10000,20000],coverage:[80,90,95,99]}))
    req(values.includes(p[k]),'研究設定 '+k+' 超出可選範圍。');
  for(const [k,lo,hi,int] of [['capital',1,1e9],['bps',0,500],['minFee',0,1000],['drawdown',.1,100],['maxFull',0,100],['probability',0,100],['block',1,63,1],['seed',1,4294967295,1]])
    req(Number.isFinite(p[k])&&p[k]>=lo&&p[k]<=hi&&(!int||Number.isInteger(p[k])),'請確認 '+k+' 在 '+lo+' 到 '+hi+' 之間。');
  for(const [key,min,max] of [['fixed_quantity',1,1000000],['initial_inventory',0,150000000]]){
    if(Object.hasOwn(p,key))req(Number.isInteger(p[key])&&p[key]>=min&&p[key]<=max,'請核對整股設定 '+key);
  }
  if(p.portfolio){
    const {grids,target_id}=p.portfolio,first=grids?.[0]?.settings;
    req(Array.isArray(grids)&&grids.length>0&&grids.length<=15&&new Set(grids.map(g=>g.strategy_id)).size===grids.length&&
      (!target_id||grids.some(g=>g.strategy_id===target_id))&&
      grids.every(g=>Number.isInteger(g.inventory)&&g.inventory>=0&&g.settings.quantity===p.fixed_quantity&&
        ['currency','mode','direction'].every(k=>first[k]===g.settings[k]))&&
      grids.reduce((total,g)=>total+g.inventory,0)===p.initial_inventory,'網格資料與研究設定不符，請重新帶入。');
  }
  return p;
}
function rng(seed){
  let s=seed>>>0;
  return ()=>{
    s=(s+0x6D2B79F5)>>>0;
    let t=Math.imul(s^(s>>>15),s|1);
    t^=t+Math.imul(t^(t>>>7),t|61);
    return ((t^(t>>>14))>>>0)/4294967296;
  };
}
function synthetic(dates,kind){
  req(['range','trend','shock'].includes(kind),'未定義的教學情境。');
  let p=100, rand=rng(241204);
  const normal=()=>Math.sqrt(-2*Math.log(1-rand()))*Math.cos(2*Math.PI*rand());
  return dates.map((d,i)=>{
    const o=p*Math.exp(.004*normal())*((kind==='shock'&&i===dates.length-13)?.72:1);
    const c=o*Math.exp(.014*normal()+(kind==='trend'?.0022:kind==='range'?.18*Math.log(100/o):0));
    p=c;
    return {date:d.date,o,h:Math.max(o,c)*(1+.011*rand()),l:Math.min(o,c)*(1-.011*rand()),c,v:null};
  });
}
const mean=a=>a.reduce((s,x)=>s+x,0)/a.length;
const sd=a=>{const m=mean(a);return Math.sqrt(a.reduce((s,x)=>s+(x-m)**2,0)/a.length)};
function quant(sorted,p){
  const k=(sorted.length-1)*p,i=Math.floor(k);
  return sorted[i]+(k-i)*(sorted[Math.min(i+1,sorted.length-1)]-sorted[i]);
}
const sorted=a=>Float64Array.from(a).sort();
function quality(rows){
  const gaps=[],jumps=[];let missing=0,zero=0;
  for(let i=0;i<rows.length;i++){
    const x=rows[i];
    if(x.v==null)missing++;else if(x.v===0)zero++;
    if(!i)continue;
    const y=rows[i-1],days=(Date.parse(x.date)-Date.parse(y.date))/DAY;
    if(days>4)gaps.push({date:x.date,days});
    if(Math.max(x.h/y.c,y.c/x.l)>=1.5)jumps.push(x.date);
  }
  return {gaps,jumps,missing,zero};
}
function ar(prices){
  const n=prices.length-1,x=prices.slice(0,n),y=prices.slice(1),xm=mean(x),ym=mean(y);
  let xx=0,xy=0;
  for(let i=0;i<n;i++){xx+=(x[i]-xm)**2;xy+=(x[i]-xm)*(y[i]-ym)}
  if(xx<1e-14)return null;
  const b=xy/xx;
  let rss=0;
  for(let i=0;i<n;i++)rss+=(y[i]-ym-b*(x[i]-xm))**2;
  if(rss<1e-18)return null;
  const se=Math.sqrt(rss/(n-2)/xx);
  return {b,stat:(b-1)/se,life:b>0&&b<1?Math.log(.5)/Math.log(b):null,s:b>0&&b<1?Math.sqrt(rss/n/(1-b*b)):null};
}
// One-cell OU threshold, for comparison only. Simpson integration of exp(x²/2).
function ouSpacing(s,fee){
  if(!(s>0&&fee>0))return null;
  const c=fee/s;
  if(c>=8)return null;
  const f=d=>{
    const top=d/2,h=top/48;
    let sum=1+Math.exp(top*top/2);
    for(let i=1;i<48;i++)sum+=(i%2?4:2)*Math.exp((i*h)**2/2);
    return 2*h*sum/3-(d-c)*Math.exp(d*d/8);
  };
  if(f(8)>0)return null;
  let a=c,b=8;
  for(let i=0;i<40;i++){const m=(a+b)/2;if(f(m)>0)a=m;else b=m}
  return s*(a+b)/2;
}
function fitGarch(values){
  const mu=mean(values),target=sd(values)**2;
  if(target<1e-12)return null;
  let best=null;
  for(const a of [.02,.05,.08,.12,.18,.24]){
    for(const b of [.3,.55,.7,.8,.86,.9,.94,.97]){
      if(a+b>=.999)continue;
      const omega=(1-a-b)*target;
      let v=target,score=0;
      const vol=[];
      for(const r of values){
        vol.push(Math.sqrt(v));
        score+=Math.log(v)+(r-mu)**2/v;
        v=omega+a*(r-mu)**2+b*v;
      }
      if(!best||score<best.score)best={a,b,omega,mu,score,vol,next:v,target};
    }
  }
  return best;
}
function describe(rows,p){
  req(rows.length===p.lookback+1,'估計期需要 '+(p.lookback+1)+' 筆連續資料。');
  const last=rows.at(-1).c,obs=rows.slice(1).map((v,i)=>{
    const prev=rows[i].c;
    return [v.o/prev,v.h/prev,v.l/prev,v.c/prev];
  });
  const logR=obs.map(a=>Math.log(a[3])),logP=rows.map(a=>Math.log(a.c));
  const atr=mean(rows.slice(-14).map((r,i)=>Math.max(r.h,rows.at(i-15).c)-Math.min(r.l,rows.at(i-15).c)));
  const mid=Math.floor(logP.length/2),full=ar(logP),first=ar(logP.slice(0,mid+1)),second=ar(logP.slice(mid));
  // A conservative screen, not a unit-root test or proof of stationarity.
  const usable=!!(full?.life&&first?.life&&second?.life&&full.stat< -3&&full.life<=p.horizon/2&&
    Math.max(first.life,second.life)/Math.min(first.life,second.life)<3);
  const ou={fit:full,usable,lifeA:first?.life??null,lifeB:second?.life??null,
    width:usable?ouSpacing(full.s,2*p.bps/10000):null};
  return {last,obs,atr,ou,annual:sd(logR)*Math.sqrt(252),meanLog:mean(logR),change:last/rows[0].c-1,
    gap:mean(obs.map(x=>Math.abs(x[0]-1))),range:mean(obs.map(x=>x[1]-x[2])),
    garch:p.model==='garch'?fitGarch(logR):null};
}
function simulate(desc,p,seed,detail=true){
  const {last,obs,garch}=desc,n=p.paths,h=p.horizon;
  req(p.model!=='garch'||garch,'這段報酬變化太小，無法估計 GARCH，請切換為區塊重抽樣。');
  const rand=rng(seed),prices=new Float64Array(n*h*2),mins=new Float64Array(n),maxs=new Float64Array(n);
  const ends=new Float64Array(n),abs=new Float64Array(n);
  const curves=detail?Array.from({length:h},()=>new Float64Array(n)):null;
  let first=null;
  for(let k=0;k<n;k++){
    let prev=last,lo=Infinity,hi=0,idx=0,v=garch?.next;
    for(let t=0;t<h;t++){
      idx=t===0||garch||rand()<1/p.block?Math.floor(rand()*obs.length):(idx+1)%obs.length;
      let [o,H,L,c]=obs[idx];
      if(garch){
        const factor=Math.sqrt(v)/garch.vol[idx];
        const change=(Math.log(c)-garch.mu)*factor;
        const drift=garch.mu*(1-factor);
        o=Math.exp(Math.log(o)*factor+drift);
        c=Math.exp(garch.mu+change);
        H=Math.max(o,c,Math.exp(Math.log(H)*factor+drift));
        L=Math.min(o,c,Math.exp(Math.log(L)*factor+drift));
        v=garch.omega+garch.a*change*change+garch.b*v;
      }
      const j=2*(k*h+t);
      prices[j]=prev*o;
      lo=Math.min(lo,prev*L);hi=Math.max(hi,prev*H);
      prev*=c;
      prices[j+1]=prev;
      if(curves)curves[t][k]=prev;
    }
    req(lo>0&&hi<last*1e5&&lo>last/1e5,'產生了極端不穩定路徑，請縮短期間或改用區塊重抽樣。');
    mins[k]=lo;maxs[k]=hi;ends[k]=prev;abs[k]=Math.max(last-lo,hi-last);
    if(k===0&&detail)first=Array.from(prices.subarray(0,h*2));
  }
  const a=(1-p.coverage/100)/2;
  const low=quant(sorted(mins),a),high=quant(sorted(maxs),1-a);
  const w=quant(abs.sort(),1-2*a),half=(high-low)/2;
  ends.sort();
  const bands={path:[low,high],center:[last-w,last+w],equal:[last-half,last+half],
    terminal:[quant(ends,a),quant(ends,1-a)]};
  const stats={};
  for(const [name,[l,u]] of Object.entries(bands)){
    let dn=0,up=0,out=0;
    for(let i=0;i<n;i++){
      const d=mins[i]<l,r=maxs[i]>u;
      dn+=d;up+=r;out+=d||r;
    }
    stats[name]={l,u,dn:dn/n,up:up/n,hit:1-out/n};
  }
  const fan=curves?.map(q=>{q.sort();return [a,.25,.5,.75,1-a].map(t=>quant(q,t))});
  return {prices,bands:stats,fan,first};
}

function fees(notional,p){
  return notional>0?Math.max(notional*p.bps/10000,p.minFee):0;
}
function startingShares(base,p){
  return p.initial_inventory??Math.floor(p.capital*.5/base);
}
function targetSettings(p){
  if(!p.portfolio)return null;
  const {grids,target_id}=p.portfolio;
  return grids.find(g=>g.strategy_id===target_id)?.settings??{direction:grids[0].settings.direction};
}
function setup(base,band,n,kind,p){
  const {l,u}=band, id=kind+'-'+n;
  const initial=startingShares(base,p),q=p.fixed_quantity??Math.floor(p.capital/base/n);
  const cash0=p.capital-initial*base;
  const no=reason=>({id,n,kind,reason,initial,q,cash0,ok:false});
  if(!(l>0&&l<base&&u>base))return no('區間沒有包住起始價或下界非正');
  const levels=Array.from({length:n+1},(_,i)=>Math.round((kind==='linear'?l+(u-l)*i/n:l*Math.pow(u/l,i/n))*100)/100);
  if(levels[0]<=0||levels[0]>=base||levels[n]<=base)return no('美分精度不足或起始價在區間外');
  if(!q)return no('每格不足一股');
  let j=0,minNet=Infinity,minStep=Infinity,maxStep=0;
  for(let i=0;i<n;i++){
    const a=levels[i],b=levels[i+1];
    if(b<=a)return no('取到美分後格線重疊');
    if(base>=(a+b)/2)j=i+1;
    minStep=Math.min(minStep,b-a);maxStep=Math.max(maxStep,b-a);
    minNet=Math.min(minNet,(b-a)*q-fees(a*q,p)-fees(b*q,p));
  }
  if(minNet<=1e-8)return no('最小格差不足以抵付來回成本');
  if(!initial&&p.initial_inventory==null&&!p.fixed_quantity)return no('起始持股不足');
  if(!j||j===n)return no('起始價太靠近邊界');
  if(cash0< -1e-8)return no('模擬總資產不足以涵蓋起始持股市值');
  if(p.fixed_quantity){
    const limits=targetSettings(p);
    if(initial<(limits?.min_inventory??0)||initial>(limits?.max_inventory??Infinity))
      return no('起始股數不符合接管網格持股界線');
    const buy=levels[j-1]*q;
    if(limits?.direction!=='sell'&&cash0+1e-8<buy+fees(buy,p))return no('可用現金不足以買入一格固定股數及費用');
    if(limits?.direction==='sell'&&initial-q<(limits.min_inventory??0))return no('起始持股不足以賣出一格固定股數');
  }
  const budget=levels.slice(0,j).reduce((s,z)=>s+q*z+fees(q*z,p),0);
  return {id,n,kind,levels,j,initial,q,minNet,minStep,maxStep,budget,cash0:Math.max(0,cash0)};
}
// Replay the original layout from its actual anchor over the same paths and
// total inventory. It is a comparison, never part of the candidate ranking.
function originalGrid(grid,prices,base,p,baseline){
  const s=grid.settings,anchor=Number(s.anchor),low=Number(s.lower_price),high=Number(s.upper_price);
  const step=Number(s.gap)*(s.gap_unit==='percent'?Number(s.start_price)/100:1);
  const meta={strategy_id:grid.strategy_id,inventory:grid.inventory,anchor,step,q:s.quantity,
    initial:p.initial_inventory,cash0:p.capital-p.initial_inventory*base};
  if(!(step>0&&anchor>=low&&anchor<=high))return {...meta,reason:'原錨點不在有效格線範圍'};
  if(meta.initial<s.min_inventory||meta.initial>(s.max_inventory??Infinity))
    return {...meta,reason:'合計持股不符合此網格的持股界線'};
  const j=Math.floor((anchor-low)/step+1e-7),n=j+Math.floor((high-anchor)/step+1e-7);
  if(!n)return {...meta,reason:'原錨點上下沒有可用格線'};
  const stats=aggregate(prices,{...meta,j,n,original:s},p,base);
  return {...meta,stats,excess:stats.avg-baseline.avg};
}
// Orders are generated at the close; adjacent crossings are batched at the following open.
// Open and close pairs are the only fill inputs. High/low data never invent an intraday trade.
function replay(oc,offset,h,spec,p,base,detail=false){
  const cap=p.capital;
  const fixed=!!p.fixed_quantity,limits=spec.original??targetSettings(p);
  const level=i=>spec.original?Math.round((spec.anchor+(i-spec.j)*spec.step)*100)/100:spec.levels[i];
  let cash=spec.cash0,qty=spec.initial,ref=spec.j;
  let value=cap,peak=cap,dd=0,paid=0,activity=0,buy=0,sell=0,short=0,tight=0,empty=0,maxExp=0;
  const nav=detail?[cap]:null,orders=detail?[]:null;
  // Average book cost starts at the study's closing mark. Buy fees enter basis, sale fees reduce proceeds.
  let basis=qty*base,realized=0;
  for(let t=0;t<h;t++){
    const ix=offset+t*2,o=oc[ix],c=oc[ix+1];
    if(t&&spec.q){
      const mark=oc[ix-1],from=ref;
      if(fixed){
        // A single daily decision can fill one complete lot or none. An
        // unfilled signal never moves the reference to the next level.
        if(ref<spec.n&&mark>=level(ref+1)&&limits?.direction!=='buy')ref++;
        else if(ref>0&&mark<=level(ref-1)&&limits?.direction!=='sell'&&
                (!limits?.pause_buys_below_lower||mark>=level(0)))ref--;
      }else{
        while(ref<spec.n&&mark>=spec.levels[ref+1])ref++;
        while(ref>0&&mark<=spec.levels[ref-1])ref--;
      }
      if(from!==ref){
        const wanted=(from-ref)*spec.q;
        const affordable=Math.max(0,Math.floor(Math.min(cash/(1+p.bps/1e4),cash-p.minFee)/o+1e-10));
        let trade=wanted>0?Math.min(affordable,wanted):-Math.min(-wanted,qty);
        if(fixed&&(trade!==wanted||qty+trade<(limits?.min_inventory??0)||qty+trade>(limits?.max_inventory??Infinity)||
            Math.abs(trade)*o>Number(limits?.max_order_value??Infinity)||trade*o>Number(limits?.daily_buy_limit??Infinity)))trade=0;
        let fee=fees(Math.abs(trade)*o,p);
        if(trade<0&&fee>=Math.abs(trade)*o){trade=0;fee=0}
        if(trade!==wanted)short++;
        if(trade){
          if(detail){
            if(trade>0)basis+=trade*o+fee;
            else{
              const removed=basis*(-trade)/qty;
              basis=qty===-trade?0:basis-removed;
              realized+=(-trade)*o-fee-removed;
            }
          }
          paid+=fee;activity+=Math.abs(trade)*o;
          cash-=trade*o+fee;qty+=trade;
          req(cash>=-1e-5&&qty>=0,'資金或庫存檢核未通過，停止此次研究。');
          cash=Math.max(0,cash);
          if(trade>0)buy++;else sell++;
        }
        if(fixed&&!trade)ref=from;
        if(detail)orders.push({day:t+1,signal:mark,open:o,from,to:ref,wanted,trade,fee,cash,qty});
      }
    }
    value=cash+qty*c;
    peak=Math.max(peak,value);dd=Math.max(dd,1-value/peak);
    maxExp=Math.max(maxExp,qty*c/value);
    tight|=Number(spec.q>0&&cash<spec.q*c+fees(spec.q*c,p));
    empty|=Number(qty===0);
    if(detail)nav.push(value);
  }
  const r={ret:value/cap-1,dd,paid,activity:activity/cap,trades:buy+sell,buy,sell,short,tight,empty,maxExp};
  if(detail){
    const stock=qty*oc[offset+h*2-1];
    Object.assign(r,{nav,orders,cash,qty,value,stock,startShares:spec.initial,
      basis,realized,unrealized:stock-basis});
  }
  return r;
}
function staticSpec(base,p,fraction){
  const initial=fraction===.5?startingShares(base,p):Math.floor(p.capital*fraction/base);
  return {initial,q:0,cash0:Math.max(0,p.capital-initial*base)};
}
function aggregate(prices,spec,p,base,collect=false){
  const h=p.horizon,n=prices.length/(2*h),returns=new Float64Array(n),drawdowns=new Float64Array(n);
  let total=0,tight=0,loss=0,ddBreak=0,paid=0,activity=0,trades=0,short=0,zero=0,maxExp=0,below=0;
  const initial=startingShares(base,p);
  let deltaMean=0,deltaSS=0;
  for(let i=0;i<n;i++){
    const off=i*2*h,r=replay(prices,off,h,spec,p,base);
    returns[i]=r.ret;drawdowns[i]=r.dd;total+=r.ret;
    ddBreak+=r.dd>p.drawdown/100;loss+=r.ret< -1e-10;
    tight+=r.tight;zero+=r.empty;short+=r.short>0;
    paid+=r.paid;activity+=r.activity;trades+=r.trades;maxExp+=r.maxExp;
    const passive=initial*(prices[off+2*h-1]-base)/p.capital;
    below+=r.ret<passive-1e-10;
    // Paired differences, before sorting. Sampling variation conditional on the fitted model only.
    const delta=r.ret-passive,d=delta-deltaMean;
    deltaMean+=d/(i+1);
    deltaSS+=d*(delta-deltaMean);
  }
  returns.sort();drawdowns.sort();
  const count=Math.max(1,Math.ceil(.05*n));
  let sum=0;
  for(let i=0;i<count;i++)sum-=returns[i];
  const out={avg:total/n,median:quant(returns,.5),p05:returns[Math.floor((n-1)*.05)],p95:quant(returns,.95),
    es:sum/count,var95:-quant(returns,.05),loss:loss/n,tight:tight/n,zero:zero/n,short:short/n,ddBreak:ddBreak/n,
    dd95:quant(drawdowns,.95),trades:trades/n,paid:paid/n,activity:activity/n,peakExposure:maxExp/n,below:below/n};
  out.excessSE=n>1?Math.sqrt(Math.max(0,deltaSS)/(n*(n-1))):null;
  if(collect)out.quantiles=Array.from({length:101},(_,i)=>quant(returns,i/100));
  return out;
}
function decide(candidates,baseline,p){
  const feasible=candidates.filter(r=>!r.reason);
  for(const c of feasible){
    c.excess=c.stats.avg-baseline.avg;
    c.fail=[];
    if(c.stats.ddBreak*100>p.probability+1e-9)c.fail.push('回撤超標機率');
    if(c.stats.tight*100>p.maxFull+1e-9)c.fail.push('資金吃緊機率');
    c.ok=c.fail.length===0;
    const check=(actual,limit,upper)=>({actual,limit,comparison:upper?'at_most':'above',
      margin:upper?limit-actual:actual-limit,pass:upper?actual<=limit+1e-11:actual>limit+1e-10});
    c.gates={drawdown_probability:check(c.stats.ddBreak,p.probability/100,true),
      cash_tight:check(c.stats.tight,p.maxFull/100,true),positive_return:check(c.stats.avg,0,false),
      beat_passive:check(c.stats.avg,baseline.avg,false)};
  }
  const eligible=feasible.filter(c=>c.ok);
  for(const c of eligible){
    c.front=!eligible.some(d=>d!==c&&d.stats.avg>=c.stats.avg&&d.stats.es<=c.stats.es&&
      (d.stats.avg>c.stats.avg||d.stats.es<c.stats.es));
  }
  const sortedByMean=[...feasible].sort((a,b)=>Number(b.ok)-Number(a.ok)||b.stats.avg-a.stats.avg||a.stats.es-b.stats.es||a.n-b.n);
  const best=sortedByMean[0]||null;
  const pick=best?.ok&&best.excess>1e-10&&best.stats.avg>1e-10?best:null;
  const status=!best?'infeasible':!best.ok?'risk':!pick?'baseline':'candidate';
  const reasons=best?Object.keys(best.gates).filter(k=>!best.gates[k].pass):[...new Set(candidates.map(c=>c.reason))];
  const assessment={evaluated:best?.id??null,reasons,gates:best?.gates??{},action:pick?'review_only':'keep_position'};
  return {pick:pick?.id??null,focus:best?.id??null,status,assessment,front:eligible.filter(c=>c.front).map(c=>c.id),
    list:[...sortedByMean,...candidates.filter(r=>r.reason)]};
}
// Descriptive only. Use the already evaluated grid and the exact same simulated
// paths as decide(). Neither the displayed grid nor later prices enter the count.
function gridFit(prices,spec,p,base){
  if(!spec||spec.reason)return {score:null,reason:'infeasible'};
  if(['buy','sell'].includes(targetSettings(p)?.direction))return {score:null,reason:'one_way'};
  const width=2*p.horizon,total=prices.length/width;
  req(Number.isInteger(total)&&total>0,'缺少完整模擬路徑。');
  const fit={candidate:spec.id,total,twoWay:0,positive:0,ahead:0,withinDrawdown:0,passed:0};
  for(let offset=0;offset<prices.length;offset+=width){
    const path=replay(prices,offset,p.horizon,spec,p,base);
    if(!path.buy||!path.sell)continue;
    fit.twoWay++;
    if(path.ret<=1e-10)continue;
    fit.positive++;
    const passive=spec.initial*(prices[offset+width-1]-base)/p.capital;
    if(path.ret-passive<=1e-10)continue;
    fit.ahead++;
    if(path.dd>p.drawdown/100)continue;
    fit.withinDrawdown++;
    if(!path.tight)fit.passed++;
  }
  fit.score=Math.round(100*fit.passed/total);
  return fit;
}
function experiment(rows,p,detail=true){
  const d=describe(rows,p),base=d.last;
  const initial=startingShares(base,p),marked=initial*base;
  req(marked<=p.capital+1e-8,'模擬總資產不足。'+initial+' 股按收盤價計算已需 '+marked.toFixed(2)+' 美元，請核對資金。未變更股數。');
  const seed=(p.seed^Number(rows.at(-1).date.replaceAll('-','')))>>>0;
  const sim=simulate(d,p,seed,detail);
  const baseline=aggregate(sim.prices,staticSpec(base,p,.5),p,base);
  const candidates=[];
  for(const kind of (p.grid==='both'?['linear','log']:[p.grid])){
    for(const n of NSET){
      const c=setup(base,sim.bands[p.band],n,kind,p);
      if(!c.reason)c.stats=aggregate(sim.prices,c,p,base,detail);
      candidates.push(c);
    }
  }
  const selection=decide(candidates,baseline,p);
  if(detail){
    const assessed=candidates.find(c=>c.id===selection.assessment.evaluated);
    selection.suitability=gridFit(sim.prices,assessed,p,base);
    selection.allocation={initial,marked,cash:Math.max(0,p.capital-marked),capital:p.capital,
      capital_source:p.capital_source??'simulation',fixed_quantity:p.fixed_quantity??null,
      inventory_source:p.portfolio?'ledger':p.initial_inventory!=null?'specified':'half_capital',
      currency:'USD',settlement:p.portfolio?.grids[0].settings.currency??null,bps:p.bps,minFee:p.minFee};
    if(p.portfolio)selection.originals=p.portfolio.grids.map(g=>originalGrid(g,sim.prices,base,p,baseline));
    delete d.obs;
    if(d.garch)delete d.garch.vol;
    const doubled={...p,bps:p.bps*2,minFee:p.minFee*2};
    for(const c of candidates)if(!c.reason){
      c.double=aggregate(sim.prices,c,doubled,base);
      c.stress=stress(base,c,p);
    }
  }
  return {base,seed,bands:sim.bands,fan:sim.fan,first:sim.first,baseline,
    hold:detail?aggregate(sim.prices,staticSpec(base,p,1),p,base):undefined,
    desc:detail?d:undefined,...selection};
}
function stress(base,spec,p){
  return ['gap','slide','run','swing'].map(name=>{
    const a=[];let prev=base;
    for(let j=1;j<=p.horizon;j++){
      const f=j/p.horizon;
      const k=name==='gap'?.8:name==='slide'?1-.3*f:name==='run'?1+.3*f:1+.08*Math.sin(4*Math.PI*f);
      const close=base*k;
      a.push(name==='gap'&&j===1?close:prev,close);prev=close;
    }
    const lab=replay(a,0,p.horizon,spec,p,base,true);
    const passive=replay(a,0,p.horizon,staticSpec(base,p,.5),p,base);
    return {name,ret:lab.ret,dd:lab.dd,tight:lab.tight,qty:lab.qty,passive:passive.ret};
  });
}
function realize(future,x,p,detail=false){
  const a=Float64Array.from(future.flatMap(v=>[v.o,v.c]));
  const lo=Math.min(...future.map(r=>r.l)),hi=Math.max(...future.map(r=>r.h));
  const actual={};
  for(const k of Object.keys(x.bands)){
    const b=x.bands[k];
    actual[k]={hit:lo>=b.l&&hi<=b.u,down:lo<b.l,up:hi>b.u};
    if(detail){
      const out=future.find(v=>v.l<b.l||v.h>b.u);
      actual[k].firstExit=out?{date:out.date,down:out.l<b.l,up:out.h>b.u}:null;
    }
  }
  const outcome=spec=>replay(a,0,future.length,spec,p,x.base,detail);
  const passive=outcome(staticSpec(x.base,p,.5));
  const hold=outcome(staticSpec(x.base,p,1));
  const runs={};
  for(const c of x.list)if(!c.reason)runs[c.id]=outcome(c);
  const result=x.pick?runs[x.pick]:passive;
  return {lo,hi,actual,passive,hold,runs,result,excess:result.ret-passive.ret};
}
function validateSeries(rows){
  req(Array.isArray(rows)&&rows.length>0,'請提供日線資料。');
  for(let i=0;i<rows.length;i++){
    const x=rows[i];
    req(x&&typeof x.date==='string'&&dateValue(x.date)===x.date&&(!i||x.date>rows[i-1].date),'日期需要逐日遞增，不能重複。');
    req([x.o,x.h,x.l,x.c].every(v=>Number.isFinite(v)&&v>0&&v<=1e7)&&x.h>=Math.max(x.o,x.c)&&x.l<=Math.min(x.o,x.c),'價格欄位無效，請檢查開高低收。');
  }
}
function verifyWindow(rows){
  const diag=quality(rows);
  req(!diag.jumps.length,'在 '+diag.jumps[0]+' 觀察到極端價格斷點。請檢查股票分割或價格調整方式，確認資料前暫停估計。');
  req(!diag.gaps.some(g=>g.days>8),'資料中有超過 8 個日曆日的斷層，無法可靠當成相鄰交易日。請補齊資料或調整估計期間。');
  return diag;
}
function run(input,progress=()=>{}){
  const rows=input.rows,i=input.asOf??(rows.length-1);
  validateSeries(rows);
  req(Number.isInteger(i)&&i>=0&&i<rows.length,'請確認估計日有日線。');
  const requested=input.settings?.lookback??'auto';
  const p=settings({...input.settings,lookback:resolveLookback(i+1,requested)});
  const slice=rows.slice(i-p.lookback,i+1);
  const diag=verifyWindow(slice);
  diag.lookback={requested,available:i+1,days:p.lookback,short:p.lookback<252};
  progress({value:5,label:'檢查資料與波動'});
  const now=experiment(slice,p,true);
  progress({value:37,label:'已完成路徑與格數比較'});
  const future=rows.slice(i+1,i+1+p.horizon);
  let check=null,checkError=null;
  if(future.length===p.horizon){
    try{verifyWindow([rows[i],...future]);check=realize(future,now,p,true)}
    catch(e){checkError=e.message}
  }
  const all=Math.min(12,Math.floor((i-p.lookback)/p.horizon));
  const folds=[],skips=[];
  // Keep the path count and selection rule identical for every historical origin.
  for(let j=all;j>0;j--){
    const k=i-j*p.horizon;
    const history=rows.slice(k-p.lookback,k+1),next=rows.slice(k+1,k+p.horizon+1);
    const info={date:rows[k].date,end:next.at(-1).date};
    try{
      verifyWindow(history);
      const prev=experiment(history,p,false);
      verifyWindow([rows[k],...next]);
      const result=realize(next,prev,p);
      const scores={};
      for(const [id,r] of Object.entries(result.runs))scores[id]={ret:r.ret,dd:r.dd};
      folds.push({...info,seed:prev.seed,selection:prev.pick,status:prev.status,bands:prev.bands,
        actual:result.actual,lo:result.lo,hi:result.hi,ret:result.result.ret,dd:result.result.dd,
        baseline:result.passive.ret,hold:result.hold.ret,excess:result.excess,scores});
    }catch(e){skips.push({...info,message:e.message})}
    progress({value:37+Math.round(61*(all-j+1)/all),label:'依時間順序驗證 '+(all-j+1)+' / '+all+' 期'});
  }
  const summary=folds.length?{n:folds.length,taken:folds.filter(r=>r.selection).length,wins:folds.filter(r=>r.excess>1e-10).length,
    avg:mean(folds.map(r=>r.ret)),baseline:mean(folds.map(r=>r.baseline)),hold:mean(folds.map(r=>r.hold)),
    excess:mean(folds.map(r=>r.excess)),worst:Math.max(...folds.map(r=>r.dd)),
    hits:Object.fromEntries(Object.keys(now.bands).map(k=>[k,folds.filter(r=>r.actual[k].hit).length]))}:null;
  progress({value:100,label:'完成研究'});
  return {version:VERSION,params:p,start:slice[0].date,date:slice.at(-1).date,index:i,diag,now,check,checkError,
    checkEnd:check?future.at(-1).date:null,folds,skips,summary};
}
root.GridEngine=Object.freeze({VERSION,NSET,DEFAULTS,symbol,parseCSV,resolveLookback,settings,rng,synthetic,quality,describe,fitGarch,ouSpacing,simulate,setup,staticSpec,replay,aggregate,decide,gridFit,experiment,realize,run});
})(globalThis);
