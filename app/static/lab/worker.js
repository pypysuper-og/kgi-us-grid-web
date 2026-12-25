"use strict";
// Both the interactive lab and the workbench MCP host use this worker.
// It never receives a workbench token or an account. Only the fixed engine is loaded.
importScripts("/static/lab/engine.js");

const E = self.GridEngine;
async function digest(value) {
  if (!self.crypto?.subtle) return null;
  const bytes = new TextEncoder().encode(JSON.stringify(value));
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(hash)].map(x => x.toString(16).padStart(2, "0")).join("");
}

function inputRows(data) {
  if (data.rows) return data.rows;
  const {groups} = E.parseCSV(data.csv, data.symbol);
  if (data.source === "csv") {
    if (groups.size !== 1 || !groups.has(data.symbol)) throw Error("請提供單一標的日線，並核對代號。");
    return groups.get(data.symbol);
  }
  const apple = groups.get("AAPL");
  return data.source === "apple" ? apple : E.synthetic(apple, data.source);
}

self.onmessage = async ({data}) => {
  try {
    const {source, symbol} = data;
    const all = inputRows(data);
    const asOf = data.as_of ? all.findIndex(row => row.date === data.as_of) : all.length - 1;
    if (asOf < 0) throw Error("資料中沒有指定的估計日，請改用有日線的美東交易日。");
    const horizon = data.settings?.horizon ?? E.DEFAULTS.horizon;
    const rows = all.slice(0, asOf + 1 + horizon);
    const result = E.run({rows, asOf, settings:data.settings}, step => self.postMessage({step}));
    const settings = result.params;
    const synthetic = ["range", "trend", "shock"].includes(source);
    const session = synthetic ? "synthetic" : data.session || "unknown";
    const basis = synthetic ? "合成價格" : source === "apple" ? "歷史價，未含股息" :
      data.basis || "未確認，僅供探索";
    const market = {bar:"1d", timeZone:"America/New_York", dateConvention:"session date as provided", session};
    const fp = await digest(rows.slice(0, asOf + 1));
    const fullfp = await digest(rows);
    const studyId = fp ? await digest([result.version, symbol, source, market, basis, fp, settings]) : null;
    // The largest chart uses 125 prior days, the origin and up to 60 following days.
    // The fingerprints still identify the original full input and as-of prefix.
    const meta = {symbol, source, basis, market, fp, fullfp, studyId,
      rows:rows.slice(Math.max(0, asOf - 125)), dataStart:rows[0].date, provenance:null};
    if (data.agent) self.postMessage({result:{...result, ...meta}});
    else self.postMessage({result, meta});
  } catch (error) {
    self.postMessage({error:String(error.message || "日線運算失敗，請檢查設定。").slice(0, 300)});
  }
};
