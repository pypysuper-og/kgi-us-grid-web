/* One running experiment, with separate readers for detail and report pages. */
function GridLabWorkspace() {
  "use strict";
  const $ = id => document.getElementById(id);
  const settings = (pane = "dataPane") => {
    for (const button of $("setupNav").children) {
      const id = button.getAttribute("aria-controls");
      button.setAttribute("aria-pressed", String(id === pane));
      $(id).hidden = id !== pane;
    }
    if (!$("control").open) $("control").showModal();
  };
  for (const button of $("setupNav").children)
    button.onclick = () => settings(button.getAttribute("aria-controls"));
  $("inputOpen").onclick = () => settings();
  $("setupClose").onclick = () => $("control").close();
  $("recordOpen").onclick = () => $("recordDialog").showModal();
  $("recordClose").onclick = () => $("recordDialog").close();
  $("close").onclick = () => $("modal").close();

  // Measure actual cell widths including the observation buttons. Repeat the
  // identifying column whenever a different set of metrics needs its own page.
  function columnGroups(table, host) {
    host.append(table);
    table.style.width = "max-content";
    const widths = Array.from(table.rows[0].cells, cell => cell.getBoundingClientRect().width);
    const groups = [[0]];
    let used = widths[0];
    for (let i = 1; i < widths.length; i++) {
      if (used + widths[i] > host.clientWidth - 2 && groups.at(-1).length > 1) {
        groups.push([0]);
        used = widths[0];
      }
      groups.at(-1).push(i);
      used += widths[i];
    }
    table.style.removeProperty("width");
    table.remove();
    return groups;
  }
  function subset(row, columns) {
    const copy = row.cloneNode(false);
    for (const i of columns) copy.append(row.cells[i].cloneNode(true));
    return copy;
  }

  // Use the same text, links and table cells as the print view. Only the
  // screen copy is paginated. Exports and printing always keep every row.
  function reader(host, pager) {
    const prev = pager.querySelector("[data-previous]");
    const next = pager.querySelector("[data-next]");
    const label = pager.querySelector("span");
    let source, pages = [], index = 0;
    function display(n) {
      index = Math.max(0, Math.min(n, pages.length - 1));
      host.replaceChildren(...(pages[index] || []));
      prev.disabled = index === 0;
      next.disabled = index >= pages.length - 1;
      label.textContent = "第 "+(index+1)+" / "+pages.length+" 頁";
    }
    prev.onclick = () => display(index-1);
    next.onclick = () => display(index+1);

    function layout() {
      if (!source || !host.clientWidth) return;
      pager.hidden = false;
      host.replaceChildren();
      pages = [];
      const overflow = () => host.scrollHeight > host.clientHeight + 1;
      function turn() {
        if (!host.childElementCount) return;
        pages.push([...host.children]);
        host.replaceChildren();
      }
      function add(el) {
        const last = host.lastElementChild;
        host.append(el);
        if (!last || !overflow()) return;
        el.remove();
        const heading = last.matches("h2,h3,.headRow") && !!last.previousElementSibling;
        if (heading) last.remove();
        turn();
        if (heading) host.append(last);
        host.append(el);
        if (heading && overflow()) {
          el.remove();
          turn();
          host.append(el);
        }
      }
      function addTable(table) {
        for (const cols of columnGroups(table, host)) {
          const chunk = () => {
            const copy = table.cloneNode(false);
            copy.createTHead().append(subset(table.rows[0], cols));
            const rows = copy.createTBody();
            host.append(copy);
            return rows;
          };
          let rows = chunk();
          for (const original of table.tBodies[0].rows) {
            const row = subset(original, cols);
            rows.append(row);
            if (!overflow()) continue;
            row.remove();
            if (!rows.childElementCount) rows.parentElement.remove();
            turn();
            rows = chunk();
            rows.append(row);
          }
        }
      }
      function append(el) {
        if (el.matches(".smallPlot,.paperFoot")) return;
        if (el.matches(".sheetBody,details")) {
          [...el.children].forEach(append);
        } else if (el.matches("summary")) {
          const heading = document.createElement("h3");
          heading.textContent = el.textContent;
          add(heading);
        } else if (el.matches(".scroll")) {
          addTable(el.querySelector("table"));
        } else if (el.matches("pre")) {
          for (const paragraph of el.textContent.trim().split(/\n\s*\n/)) {
            const text = document.createElement("pre");
            text.textContent = paragraph;
            add(text);
          }
        } else {
          add(el);
        }
      }
      [...source.cloneNode(true).children].forEach(append);
      turn();
      if (pager === $("modalPager")) pager.hidden = pages.length < 2;
      display(index);
    }
    function load(content) {
      source = content;
      index = 0;
      layout();
    }
    function clear() {
      source = null;
      pages = [];
      host.replaceChildren();
    }
    return {load, layout, clear};
  }
  const modalReader = reader($("dialogBody"), $("modalPager"));
  const reportReader = reader($("reportPage"), $("reportPager"));
  function read(title, content) {
    $("modalTitle").textContent = title;
    const root = document.createElement("div");
    if (typeof content === "string") root.innerHTML = content;
    else root.append(content);
    const heading = root.querySelector(".headRow h2, h3");
    if (heading?.textContent === title) heading.remove();
    if (!$("modal").open) $("modal").showModal();
    modalReader.load(root);
  }
  $("modal").addEventListener("close", modalReader.clear);
  function license() {
    const text = document.createElement("pre");
    text.textContent = $("fontLicense").textContent;
    read("字型授權", text);
  }
  const shortWindow = matchMedia("(max-height: 740px)");
  function placeRule() {
    const rule = $("research").querySelector(".ruleResult");
    if (!rule) return;
    if (shortWindow.matches) $("studyActions").prepend(rule);
    else $("stage").querySelector(".metrics").after(rule);
  }
  shortWindow.addEventListener("change", placeRule);
  function details() {
    const actions = $("studyActions");
    actions.replaceChildren();
    for (const item of $("stage").querySelectorAll("[data-detail]")) {
      item.remove();
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = item.dataset.detail;
      button.setAttribute("aria-haspopup", "dialog");
      button.onclick = () => read(item.dataset.detail, item.innerHTML);
      actions.append(button);
    }
    placeRule();
  }
  const sections = $("reportSheet");
  sections.onchange = () => reportReader.load($("printView").children[sections.selectedIndex]);
  function preview() {
    $("reportViewer").hidden = false;
    sections.replaceChildren(...Array.from($("printView").children, (sheet, i) =>
      new Option((i+1)+"　"+(sheet.querySelector(".paperHead h2")?.textContent.replace(/。$/, "") || "區間與概況"), i)));
    sections.onchange();
  }
  function leavePreview() {
    $("reportViewer").hidden = true;
    reportReader.clear();
  }
  let frame;
  function resize() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      if ($("modal").open) modalReader.layout();
      if (!$("reportViewer").hidden) reportReader.layout();
    });
  }
  window.addEventListener("resize", resize);
  document.fonts.ready.then(resize);
  return {settings, read, details, license, preview, leavePreview};
}
