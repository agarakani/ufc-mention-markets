/* Inspect a recorded market at the same cutoff as the research comparison.
   Replays use saved quotes, never the post-fight closing price as a forecast. */
window.MM = window.MM || {};
MM.desk = (function () {
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
  const {prob, cents, stamp, lastName, dateShort} = MM.fmt;
  const label = f => lastName(f.fighter_1) + " vs " + lastName(f.fighter_2);
  const pct = value => prob(value) || "–";
  function cutoff(night) {
    const report = MM.select.data().forecast_report?.cards?.find(r => r.date === night.date);
    if (report && !report.snapshot) return -1;
    const t = Date.parse(report?.snapshot || night.date + "T12:00:00Z");
    return night.stamps.findLastIndex(at => Date.parse(at) <= t);
  }

  let dispose;
  function mount(host) {
    dispose?.();
    const data = MM.select.data();
    const excluded = new Set(data.settlement_history?.excluded_events || []);
    const fights = MM.select.nights().slice().reverse().flatMap(night =>
      night.fights.filter(f => !excluded.has(f.event_ticker) && f.markets.length && cutoff(night) >= 0)
        .map(fight => ({night, fight})));
    host.innerHTML = "";
    if (!fights.length) return;
    let selected = 0, word = 0, chart;
    const predictions = data.forecast_report?.predictions || {};
    host.innerHTML = `
      <div class="desk-heading"><h2 id="replayTitle">Market replay</h2>
        <label class="select-fight"><span class="visually-hidden">Recorded fight</span><select id="deskFight">
        ${fights.map(({night, fight}, i) => `<option value="${i}">${esc(label(fight))} · ${esc(dateShort(night.date,true))}</option>`).join("")}
        </select><svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true"><path d="M3 5l4 4 4-4" stroke="currentColor" stroke-width="1.5"/></svg></label></div>
      <div class="replay-grid">
        <div class="replay-list">
          <div class="replay-cols"><span>Phrase</span><span>Model</span><span>Buy YES</span><span>Result</span></div>
          <div id="deskWords" role="group" aria-label="Choose a recorded phrase"></div>
        </div>
        <div class="replay-panel" id="deskFocus"></div>
      </div>
      <div class="replay-foot"><p>Saved quotes up to noon UTC or the start of the card, whichever came first. Model shows the updated estimate where available.</p><a id="allReplay">Full replay →</a></div>`;
    const get = s => host.querySelector(s);
    function paintRows() {
      const {night, fight} = fights[selected];
      const i = cutoff(night);
      get("#allReplay").href = "#/n/" + night.card;
      get("#deskWords").innerHTML = fight.markets.map((m, j) => {
        const p = predictions[m.ticker]?.probability ?? m.model?.[i];
        const said = m.result === "yes", resolved = said || m.result === "no";
        return `<button type="button" data-row="${j}" aria-pressed="${j === word}" class="replay-cols">
          <span title="${esc(m.phrase)}">${esc(MM.board.splitPhrase(m.phrase).word)}</span>
          <span>${pct(p)}</span><span>${cents(m.ask?.[i]) || "–"}</span>
          <span class="${said ? "up" : ""}">${resolved ? said ? "Said" : "Unsaid" : "Pending"}</span></button>`;
      }).join("");
      get("#deskWords").scrollTop = 0;
      detail();
    }
    function detail() {
      const {night, fight} = fights[selected];
      const m = fight.markets[word], i = cutoff(night);
      const pred = predictions[m.ticker];
      const outcome = m.result === "yes" ? "Said" : m.result === "no" ? "Unsaid" : "Pending";
      const {word: first, alts} = MM.board.splitPhrase(m.phrase);
      get("#deskFocus").innerHTML = `
        <div class="phrase-header"><h3>“${esc(first)}” <span class="result-badge ${outcome === "Said" ? "up" : "ink-2"}">${outcome}</span></h3><a href="#/w/${esc(m.ticker)}">Details →</a></div>
        <p class="forms">${alts.length ? "Also counts " + esc(alts.join(", ")) : "Single phrase"} · ${esc(stamp(night.stamps[i]))}</p>
        <div class="price-key">
          <span>Kalshi YES <b>${cents(m.ask?.[i]) || "–"}</b></span>
          <span>Original model <b>${pct(m.model?.[i])}</b></span>
          ${pred ? `<span>Updated model <b>${pct(pred.probability)}</b></span>` : ""}
          ${pred ? `<span title="The updated model with a spread-weighted Kalshi midpoint">Consensus <b>${pct(pred.consensus)}</b></span>` : ""}
        </div>
        <div id="deskPlot"></div>
        <p class="replay-insight">${pred?.n ? `Commentators said a qualifying phrase in <b>${Number(pred.yes)} of ${Number(pred.n)}</b> earlier fights. The updated estimate combines that rate with the original fight forecast.` : "This recording shows the original forecast where available. It has no paired update for this phrase."} <a href="#/model">How it works →</a></p>`;
      plot();
    }
    function plot() {
      const {night, fight} = fights[selected];
      const m = fight.markets[word], i = cutoff(night);
      chart?.destroy();
      const target = get("#deskPlot");
      if (i < 1) { target.textContent = "Only one pre-fight snapshot."; return; }
      chart = MM.charts.line(target, {
        ariaLabel: "Kalshi YES ask and original model by saved snapshot for " + m.phrase,
        height: 175, length: i + 1, yTicks: [0,.25,.5,.75,1],
        xLabel: (k, hover) => {
          const full = stamp(night.stamps[k]);
          return hover || k === 0 ? full : full.split(", ").pop();
        },
        yFormat: v => String(Math.round(v * 100)),
        series: [
          { label: "YES ask (¢)", values: m.ask || [], color: "var(--desk-quote)", width: 2.4 },
          { label: "Original (%)", values: m.model || [], color: "var(--desk-original)", width: 2, dash: "5 4" },
        ],
      });
    }
    get("#deskFight").onchange = e => { selected = Number(e.target.value); word = 0; paintRows(); };
    get("#deskWords").onclick = e => {
      const btn = e.target.closest("[data-row]");
      if (!btn) return;
      word = Number(btn.dataset.row);
      get('[data-row][aria-pressed="true"]').setAttribute("aria-pressed", "false");
      btn.setAttribute("aria-pressed", "true");
      detail();
    };
    paintRows();
    const observer = window.ResizeObserver ? new ResizeObserver(() => { if (!host.hidden) plot(); }) : null;
    observer?.observe(get("#deskFocus"));
    dispose = () => { chart?.destroy(); observer?.disconnect(); };
  }
  return {mount, cutoff};
})();
