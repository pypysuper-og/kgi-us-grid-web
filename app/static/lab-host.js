"use strict";
const GridLabHost = (() => {
  if (location.pathname.startsWith("/showcase")) return null;

  let popup = null, running = null, attention = null;
  const entry = button("實驗室", () => {
    startIntent = {lab:true};
    return safe(continueStartFlow);
  }, "ghost");
  entry.id = "lab-open";
  entry.title = "在新視窗開啟美股網格實驗室";
  entry.setAttribute("aria-description", "新視窗");
  $("manual-open").before(entry);

  async function openLab() {
    if (window.gridDesktop?.openLab) {
      entry.disabled = true;
      try { await window.gridDesktop.openLab(); }
      catch { throw Error("實驗室視窗無法開啟，請稍後再試。"); }
      finally { entry.disabled = false; }
      return;
    }
    if (popup && !popup.closed) {
      popup.focus();
      return;
    }
    popup = window.open("/lab", "_blank", "popup,width=1320,height=880,resizable=yes,scrollbars=yes");
    if (popup) popup.opener = null;
    else if (!window.__GRID_DESKTOP__) throw Error("請允許工作台開啟彈出式視窗，再按「實驗室」。");
  }

  // Only service a study that the server has admitted. The lab window need not be open.
  const post = (path, body) => request("/api/lab/" + path, {method:"POST", body:JSON.stringify(body)});
  let receiving = false, received = null;
  const editorFree = () => !closed && !startIntent && !document.querySelector("dialog[open]");
  async function receiveGrid(key) {
    if (receiving || key === received || !editorFree()) return;
    const generation = state.generation;
    receiving = true;
    try {
      const draft = await post("grid/" + key, {});
      received = key;
      if (!editorFree() || state.generation !== generation || !state.agent?.lab_ready) {
        toast("工作台狀態已改變，請回實驗室重新帶入。");
        return;
      }
      // A selected, linked candidate can carry operating settings, never an opening balance.
      const retained = draft.review?.draft_operation?.params;
      openGridEditor(null, {
        fromLab:true,
        params: retained || {...draft.levels, name:draft.symbol+" 網格 "+draft.as_of, symbol:draft.symbol,
                 mode:"", quantity:"", currency:""},
        layout: {auto:true, intervals:draft.intervals, midpoint:false}
      });
      $("range-seed-note").textContent =
        "來自實驗室 · 估計日 "+draft.as_of+" · "+draft.intervals+" 格 · 固定價差 "+
        draft.levels.gap+" 美元。"+(retained?"已帶入接管方的設定，期初股數為 0。原網格與錨點沒有變更。":"請核對行情、執行模式、每格股數、幣別及停止日期。");
      scheduleLayout();
      fieldInput("mode").focus();
    } catch (e) {
      received = key;
      toast(e.message);
    } finally { receiving = false; }
  }
  async function observe(research, notice, offer) {
    if (offer) receiveGrid(offer);
    entry.textContent = notice ? "實驗室 · 新" : research ? "實驗室 · 運算中" : "實驗室";
    entry.title = notice ? "查看 Agent 送來的 " + notice.symbol + " 研究" : "在新視窗開啟美股網格實驗室";
    if (notice?.focus && attention !== notice.id) {
      attention = notice.id;
      if (window.gridDesktop?.openLab || (popup && !popup.closed)) safe(openLab);
    }
    if (running && running.id !== research?.id) {
      running.worker?.terminate();
      running = null;
    }
    if (!research || research.claimed || running) return;
    const job = running = {id:research.id, worker:null};
    const key = {research_id:job.id};
    const finish = async payload => {
      if (running !== job) return;
      job.worker?.terminate();
      try { await post("complete", {...key, ...payload}); }
      catch { /* The grant may have been revoked during the calculation. */ }
      finally { if (running === job) running = null; }
    };
    let input;
    try { input = await post("claim", key); }
    catch {
      if (running === job) running = null;
      return;
    }
    if (running !== job) return;
    try {
      const worker = job.worker = new Worker("/static/lab/worker.js");
      worker.onmessage = ({data}) => { if (!data.step) finish(data); };
      worker.onerror = () => finish({error:"工作台無法執行背景研究，請重新開啟工作台。"});
      worker.postMessage({...input, agent:true});
    } catch { await finish({error:"工作台無法啟動實驗室背景運算。"}); }
  }
  return {observe, openLab};
})();
