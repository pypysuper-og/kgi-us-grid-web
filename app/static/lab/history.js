"use strict";

// This view has no MCP credentials. A manual study never goes through the agent transport.
const GridLabArchive = (() => {
  const $ = id => document.getElementById(id);
  const dialog = $("historyDialog");
  const sources={superpy:'SuperPy 美股日線',apple:'AAPL 歷史教學資料',csv:'本機 CSV',range:'合成 · 震盪',trend:'合成 · 上漲',shock:'合成 · 跳空'};
  function theme(dark){
    document.documentElement.classList.toggle('dark',dark);
    $('theme').setAttribute('aria-label',dark?'切換淺色主題':'切換深色主題');
    $('theme').innerHTML=`<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">${dark?'<circle cx="12" cy="12" r="4"/><path d="M12 1v4m0 14v4M1 12h4m14 0h4M4 4l3 3m10 10l3 3M4 20l3-3M17 7l3-3"/>':'<path d="M21 14A9.4 9.4 0 0 1 10 3 9.3 9.3 0 1 0 21 14Z"/>'}</svg>`;
  }
  theme(true);
  $('theme').onclick=()=>theme(!document.documentElement.classList.contains('dark'));
  const clock = new Intl.DateTimeFormat("zh-TW", {year:"numeric", month:"2-digit", day:"2-digit",
    hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});
  const stamp = value => clock.format(new Date(value));
  const label = item => item.origin === "manual" ? "手動" : "AI Agent";
  let session, lastSave, incoming, opening = false, study, locked = false;
  const generation = document.querySelector('meta[name="grid-lab-generation"]').content;
  const loaded = new Set();
  async function loadStudy() {
    // Keep the chart code, engine, worker and sample off the session-picker path.
    for (const name of ["engine", "workspace", "lab"]) {
      if (loaded.has(name)) continue;
      await new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = "/static/lab/"+name+".js";
        script.onload = resolve;
        script.onerror = () => { script.remove(); reject(Error("研究程式未能載入，請確認連線後再試。")); };
        document.head.append(script);
      });
      loaded.add(name);
    }
    study = GridLabStudy;
    return study;
  }
  function lock() {
    if (locked) return;
    locked = true;
    study?.dispose();
    clearTimeout(searchTimer);
    ++revision;
    for (const node of document.querySelectorAll("dialog[open]")) node.close();
    document.body.className = "locked";
    $("sessionLock").hidden = false;
  }
  let searchTimer, pollTimer, page = 0, cursors = [null], revision = 0;
  let dismissed;

  async function api(path, body = {}, timeout = 10000) {
    if (locked) throw Error("請先回工作台登入 SuperPy。");
    try {
      session ??= fetch("/api/session", {cache:"no-store"}).then(r => r.json())
        .catch(e => { session = null; throw e; });
      const {token} = await session;
      const r = await fetch("/api/lab/"+path, {method:"POST", headers:{"Content-Type":"application/json",
        "X-Grid-Token":token, "X-Lab-Generation":generation},
        body:JSON.stringify(body), signal:AbortSignal.timeout(timeout)});
      if (r.status === 401) lock();
      const data = await r.json();
      if (!r.ok) throw Error(typeof data.detail === "string" ? data.detail : "工作台無法處理這份研究。");
      return data;
    } catch (e) {
      if (e instanceof TypeError || e instanceof SyntaxError || e.name === "TimeoutError")
        throw Error("無法連接工作台，請確認程式仍在執行。");
      throw e;
    }
  }

  async function write(payload) {
    $("saveAgain").hidden = true;
    $("saveState").textContent = "正在儲存這次研究…";
    try {
      const saved = await api("save", payload);
      if (lastSave !== payload) return;
      lastSave = null;
      $("saveState").textContent = "已存入本機研究紀錄";
      study.saved(payload.research_id, saved.expiry, saved.merge_note);
      if (!dialog.hidden) list(true);
    } catch (e) {
      if (lastSave !== payload) return;
      $("saveState").textContent = "未確認存檔。"+e.message+" 也可以先匯出報表。";
      $("saveAgain").hidden = false;
    }
  }
  function save(result) {
    lastSave = {research_id:crypto.randomUUID().replaceAll("-",""),result};
    write(lastSave);
    return lastSave.research_id;
  }
  $("saveAgain").onclick = () => { if (lastSave) write(lastSave); };

  const available = () => !locked && !study?.busy() && !document.body.classList.contains("reportOpen") &&
    !document.querySelector("dialog[open]");
  function showNotice(item) {
    incoming = item;
    $("delivery").hidden = !item;
    if (item) $("deliveryText").textContent = "Agent 送來 "+item.symbol+" 的研究 · 估計日 "+item.date;
  }
  async function seen(item) {
    if (!item) return;
    dismissed = item.id;
    if (incoming?.id === item.id) showNotice(null);
    try { await api("seen", {research_id:item.id}); } catch { /* The archived study is still available. */ }
  }
  function showWorkspace() {
    clearTimeout(searchTimer);
    ++revision;
    dialog.hidden = true;
    document.body.classList.remove("library");
    $("historyClose").hidden = false;
  }
  async function enter(id, requested, example = false) {
    const feedback = dialog.hidden ? $("deliveryText") : $("historyState");
    if (opening || locked) return;
    if (!available()) {
      feedback.textContent = "請先完成或取消目前的運算，再切換研究。";
      return;
    }
    opening = true;
    dialog.setAttribute("aria-busy","true");
    try {
      const [module, item] = await Promise.all([loadStudy(), id && api("study", {research_id:id})]);
      if (!available()) return;
      showWorkspace();
      if (!id) { await module.create(example); return; }
      module.present(item, requested);
      $("historyOpen").focus({preventScroll:true});
      if (requested?.research_id === id) await seen(requested);
      else if (incoming?.research_id === id) await seen(incoming);
    } catch (e) {
      feedback.textContent = e.message;
    } finally {
      opening = false;
      dialog.removeAttribute("aria-busy");
    }
  }
  $("newStudy").onclick = () => enter();
  $("exampleStudy").onclick = () => enter(null, null, true);

  function add(tag, text, cls = "") {
    const node = document.createElement(tag);
    node.className = cls;
    node.textContent = text;
    return node;
  }
  function row(item) {
    const button = add("button", "", "pastStudy");
    button.type = "button";
    button.dataset.origin = item.origin;
    const title = add("span", "", "studyLabel");
    title.append(add("strong",item.symbol),add("span", label(item), "author"));
    const details = add("span", "", "studyDescription");
    details.append(add("b","估計日 "+item.as_of+" · "+item.horizon+" 日"),
      add("small", sources[item.source]+" · "+(item.model === "garch" ? "GARCH" : "區塊重抽樣")+
        " · "+item.paths.toLocaleString("en-US")+" 條路徑"));
    const time = add("span","","studyTime");
    time.append(add("time",stamp(item.created)),add("small",item.study_id.slice(0,12)));
    button.append(title,details,time,add("span","›","arrow"));
    button.onclick = () => enter(item.research_id, incoming?.research_id === item.research_id ? incoming : null);
    return button;
  }
  const perPage = () => {
    const rows = $("historyRows");
    const height = parseFloat(getComputedStyle(rows).getPropertyValue("--row-height"));
    return Math.max(1, Math.min(30, Math.floor(rows.clientHeight / height)));
  };
  let limit, resizeTimer;
  const observer = new ResizeObserver(() => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (!dialog.hidden && !locked && limit !== perPage()) list(true);
    }, 120);
  });
  observer.observe($("historyRows"));
  async function list(reset = false) {
    if (dialog.hidden || locked) return;
    if (reset) { limit = perPage(); page = 0; cursors = [null]; }
    const seq = ++revision;
    $("historyPrevious").disabled = $("historyNext").disabled = true;
    $("historyState").textContent = "讀取本機紀錄…";
    $("historyEmpty").hidden = true;
    $("historyRows").replaceChildren();
    try {
      const response = await api("history", {origin:$("historyOrigin").value || null,
        search:$("historySearch").value.trim(),before:cursors[page],limit});
      if (revision !== seq) return;
      const items = response.studies;
      $("historyRows").replaceChildren(...items.map(row));
      const filtered = $("historySearch").value || $("historyOrigin").value;
      $("historyEmpty").hidden = Boolean(items.length || filtered);
      $("historyState").textContent = items.length ? "依完成時間排序，點選即可回看當時的結果。" :
        filtered ? "找不到符合條件的研究，請調整代號、日期或來源。" : "手動與 AI Agent 完成的研究都會儲存在本機。";
      cursors[page+1] = response.next;
      $("historyPage").textContent = "第 "+(page+1)+" 頁";
      $("historyPrevious").disabled = !page;
      $("historyNext").disabled = !response.next;
    } catch (e) {
      if (revision !== seq) return;
      $("historyState").textContent = e.message;
      $("historyPrevious").disabled = !page;
    }
  }
  function openList() {
    if (locked || !dialog.hidden) return;
    $("recordDialog").close();
    document.body.classList.add("library");
    dialog.hidden = false;
    $("historyTitle").focus({preventScroll:true});
    list(limit !== perPage());
  }
  $("historyOpen").onclick = $("recordOther").onclick = openList;
  $("historyClose").onclick = () => { if (!opening) { showWorkspace(); $("historyOpen").focus(); } };
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !dialog.hidden && !$("historyClose").hidden &&
        !document.querySelector("dialog[open]") && event.target !== $("historySearch")) $("historyClose").click();
  });
  $("historyPrevious").onclick = () => { if (page > 0) { --page; list(); } };
  $("historyNext").onclick = () => { if (cursors[page+1]) { ++page; list(); } };
  $("historySearch").oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => list(true), 180);
  };
  $("historyOrigin").onchange = () => list(true);
  $("deliveryLater").onclick = () => seen(incoming);
  $("deliveryOpen").onclick = () => { if (incoming) enter(incoming.research_id, incoming); };

  async function poll() {
    try {
      if (locked) {
        const response = await fetch("/api/lab/ready", {cache:"no-store"});
        if (response.ok) { location.reload(); return; }
      } else {
        const notice = await api("notice");
        if (!notice || dismissed === notice.id) {
          if (incoming) showNotice(null);
        } else if (incoming?.id !== notice.id) {
          showNotice(notice);
          if (!dialog.hidden && !page) list(true);
        }
      }
    } catch { /* Transient connection loss is retried by the next notice check. */ }
    pollTimer = setTimeout(poll, document.hidden ? 6000 : 2000);
  }
  window.addEventListener("pagehide", () => clearTimeout(pollTimer));
  list(true);
  poll();
  return {save, stamp, sources, api, openList};
})();
