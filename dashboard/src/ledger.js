/* The record: every paper contract, sortable, filterable, each one a door to its word. */
window.MM = window.MM || {};

MM.ledger = (function () {
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);

  const COLUMNS = [
    { key: "event_date", label: "Night", sort: (t) => t.event_date + t.entered_at },
    { key: "fight", label: "Fight", sort: (t) => MM.fmt.lastName(t.fighter_1) },
    { key: "phrase", label: "Word", sort: (t) => t.phrase },
    { key: "side", label: "Side", sort: (t) => t.side },
    { key: "price", label: "Entry", num: true, sort: (t) => t.price ?? -1 },
    { key: "model_probability", label: "Our chance", num: true, sort: (t) => t.model_probability ?? -1 },
    { key: "edge", label: "Edge", num: true, sort: (t) => t.edge ?? -1 },
    { key: "result", label: "Result", sort: (t) => (t.won ? 1 : 0) },
    { key: "pnl", label: "P&L", num: true, sort: (t) => t.pnl ?? 0 },
  ];

  function mount(container, options) {
    const opts = Object.assign({ onOpen: () => {} }, options || {});
    const all = MM.select.trades();
    const nights = MM.select.nights();
    const state = { night: "", side: "", result: "", sortKey: "event_date", dir: -1 };

    container.innerHTML = `
      <header class="section-head" data-reveal>
        <h2 class="section-title" id="recordTitle">Historical test entries</h2>
        <p class="section-sub">The earlier backtest, kept separate from the live paper log. Open a row for saved prices, model estimates, and outcome.</p>
      </header>
      <div class="ledger-bar" data-reveal>
        <div class="seg" role="group" aria-label="Night">
          <button type="button" class="seg-btn is-active" data-filter="night" data-value="">All nights</button>
          ${nights.slice().reverse().map((n) => `<button type="button" class="seg-btn" data-filter="night" data-value="${esc(n.date)}">${esc(n.label)}</button>`).join("")}
        </div>
        <div class="seg" role="group" aria-label="Result">
          <button type="button" class="seg-btn is-active" data-filter="result" data-value="">All results</button>
          <button type="button" class="seg-btn" data-filter="result" data-value="won">Won</button>
          <button type="button" class="seg-btn" data-filter="result" data-value="lost">Lost</button>
        </div>
        <p class="ledger-count" id="ledgerCount" aria-live="polite"></p>
      </div>
      <div class="table-wrap">
        <table class="table ledger">
          <thead><tr>${COLUMNS.map((c) => `<th scope="col" class="${c.num ? "num" : ""}"><button type="button" class="th-btn" data-sort="${c.key}">${c.label}<span class="th-arrow" aria-hidden="true"></span></button></th>`).join("")}</tr></thead>
          <tbody id="ledgerBody"></tbody>
        </table>
      </div>`;

    const body = container.querySelector("#ledgerBody");
    const count = container.querySelector("#ledgerCount");

    function rows() {
      let list = all.filter((t) => (!state.night || t.event_date === state.night) && (!state.result || (["yes", "no"].includes(t.result) && (state.result === "won") === Boolean(t.won))));
      const col = COLUMNS.find((c) => c.key === state.sortKey) || COLUMNS[0];
      list = list.slice().sort((a, b) => {
        const va = col.sort(a), vb = col.sort(b);
        if (va < vb) return -1 * state.dir;
        if (va > vb) return 1 * state.dir;
        return 0;
      });
      return list;
    }

    function paint() {
      const list = rows();
      const pnl = list.reduce((s, t) => s + (isNum(t.pnl) ? t.pnl : 0), 0);
      const won = list.filter((t) => t.won).length;
      count.innerHTML = `${MM.fmt.plural(list.length, "contract")} · ${won} won · <span class="${pnl >= 0 ? "up" : "down"}">${MM.fmt.money(pnl, { sign: true })}</span>`;
      body.innerHTML = list.map((t, i) => `
        <tr class="ledger-row" data-ticker="${esc(t.ticker)}" tabindex="0" style="--i:${Math.min(i, 30)}">
          <td><span class="ledger-date">${MM.fmt.dateShort(t.event_date)}</span> <span class="ink-3 ledger-time">${MM.fmt.stamp(t.entered_at)}</span></td>
          <td><span class="corner corner-red corner-sm" aria-hidden="true"></span>${esc(MM.fmt.lastName(t.fighter_1))} <span class="ink-3">vs</span> <span class="corner corner-blue corner-sm" aria-hidden="true"></span>${esc(MM.fmt.lastName(t.fighter_2))}</td>
          <td class="ledger-word">${esc(MM.board.splitPhrase(t.phrase).word)}</td>
          <td>${t.side === "yes" ? "Yes" : "No"}</td>
          <td class="num">${MM.fmt.cents(t.price)}</td>
          <td class="num">${MM.fmt.prob(t.model_probability)}</td>
          <td class="num">${MM.fmt.points(t.edge)}</td>
          <td>${["yes", "no"].includes(t.result) ? `<span class="result ${t.won ? "up" : "down"}">${t.won ? "Won" : "Lost"}</span> <span class="ink-3">${t.result === "yes" ? "said" : "not said"}</span>` : "<span class=\"ink-3\">Pending</span>"}</td>
          <td class="num ${isNum(t.pnl) ? (t.pnl >= 0 ? "up" : "down") : ""}">${isNum(t.pnl) ? MM.fmt.money(t.pnl, { sign: true }) : "Pending"}</td>
        </tr>`).join("") || `<tr><td colspan="${COLUMNS.length}"><p class="figure-note">${state.result ? "No contracts match these filters." : state.night ? "No paper trades recorded for this night." : "No paper trades recorded yet."}</p></td></tr>`;
      container.querySelectorAll(".th-btn").forEach((btn) => {
        const th = btn.closest("th");
        const active = btn.getAttribute("data-sort") === state.sortKey;
        th.setAttribute("aria-sort", active ? (state.dir > 0 ? "ascending" : "descending") : "none");
        btn.classList.toggle("is-active", active);
        btn.classList.toggle("is-desc", active && state.dir < 0);
      });
    }

    const onClick = (ev) => {
      const filter = ev.target.closest("[data-filter]");
      if (filter) {
        state[filter.getAttribute("data-filter")] = filter.getAttribute("data-value");
        filter.parentElement.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("is-active", b === filter));
        paint();
        return;
      }
      const sort = ev.target.closest("[data-sort]");
      if (sort) {
        const key = sort.getAttribute("data-sort");
        if (state.sortKey === key) state.dir *= -1; else { state.sortKey = key; state.dir = key === "event_date" ? -1 : 1; }
        paint();
        return;
      }
      const row = ev.target.closest(".ledger-row");
      if (row) opts.onOpen(row.getAttribute("data-ticker"));
    };
    const onKey = (ev) => {
      if ((ev.key === "Enter" || ev.key === " ") && ev.target.classList.contains("ledger-row")) { ev.preventDefault(); opts.onOpen(ev.target.getAttribute("data-ticker")); }
    };
    container.addEventListener("click", onClick);
    container.addEventListener("keydown", onKey);
    paint();
    return { destroy() { container.removeEventListener("click", onClick); container.removeEventListener("keydown", onKey); } };
  }

  function renderPaper(container, data) {
    const previous = new Map(Array.from(container.querySelectorAll('details'), el => [el.dataset.paperCard, el.open]));
    const focus = container.contains(document.activeElement) ? document.activeElement.closest('[data-paper-card]')?.dataset.paperCard : null;
    const rows = (data.tracking_positions || []).filter(row => row.paper_action === 'trade');
    const cards = new Map();
    rows.forEach(row => { const key = row.card || 'Unlabeled card'; if (!cards.has(key)) cards.set(key, []); cards.get(key).push(row); });
    const amount = value => isNum(value) ? MM.fmt.money(value, { sign: true }) : 'Pending';
    const resolved = rows.filter(r => ["yes", "no"].includes(r.outcome) && isNum(r.paper_pnl));
    const net = resolved.reduce((sum, r) => sum + r.paper_pnl, 0);
    const won = resolved.filter(r => r.outcome === String(r.paper_side).toLowerCase()).length;
    const summary = rows.length ? `<div class="paper-summary">
      <div>Settled P&amp;L <b class="${net < 0 ? "down" : net > 0 ? "up" : ""}">${resolved.length ? amount(net) : "Pending"}</b></div>
      <div>Entries <b>${rows.length}</b></div><div>Wins <b>${won} / ${resolved.length}</b></div>
      <div>Pending <b>${rows.length - resolved.length}</b></div></div>` : "";
    container.innerHTML = `<header class="section-head"><h1 class="section-title" id="paperRecordTitle">Paper log</h1><p class="section-sub">Saved entries from the collector. Entry prices and quantities stay fixed. Kalshi settles each market. All results use simulated fills before fees.</p></header>${summary}
      ${rows.length ? Array.from(cards, ([key, entries]) => {
        const date = key.match(/^ufc_card_(\d{4}-\d{2}-\d{2})$/)?.[1];
        const title = date ? "UFC · " + MM.fmt.dateShort(date, true) : (data.tracking_cards || []).find(card => card.card === key)?.label || key.replace(/_/g, ' ');
        const settled = entries.filter(row => ['yes', 'no'].includes(row.outcome) && isNum(row.paper_pnl));
        const pnl = settled.length ? settled.reduce((total, row) => total + row.paper_pnl, 0) : null;
        return `<details class="paper-card" data-paper-card="${esc(key)}" ${previous.get(key) ? 'open' : ''}><summary><span>${esc(title)}</span><span>${entries.length} entries · ${settled.length} settled · ${amount(pnl)}</span></summary><div class="live-market-wrap"><table class="live-markets"><caption class="visually-hidden">Paper entries for ${esc(title)}</caption><thead><tr><th scope="col">Fight / phrase</th><th scope="col">Side</th><th scope="col">Entry price</th><th scope="col">Contracts</th><th scope="col">Entered</th><th scope="col">Result</th><th scope="col">P/L</th></tr></thead><tbody>${entries.map(row => {
          const time = Date.parse(row.entered_at || row.tracked_at || '');
          const result = ['yes', 'no'].includes(row.outcome) ? `Resolved ${row.outcome.toUpperCase()}` : row.resolution_status === 'pending' ? 'Awaiting settlement' : 'Open';
          return `<tr><td>${esc(row.matchup || row.event_title || '')}<br><strong>${esc(row.phrase)}</strong></td><td>${esc((row.paper_side || '').toUpperCase())}</td><td>${isNum(row.paper_price) ? `${Math.round(row.paper_price * 100)}¢` : 'Unavailable'}</td><td>${isNum(row.paper_contracts) ? row.paper_contracts : 'Unavailable'}</td><td>${Number.isFinite(time) ? esc(new Date(time).toLocaleString()) : 'Not recorded'}</td><td>${result}</td><td>${amount(['yes', 'no'].includes(row.outcome) ? row.paper_pnl : null)}</td></tr>`;
        }).join('')}</tbody></table></div></details>`;
      }).join('') : '<p class="live-empty">No live paper entries have been recorded yet.</p>'}`;
    if (focus) Array.from(container.querySelectorAll('[data-paper-card]')).find(el => el.dataset.paperCard === focus)?.querySelector('summary').focus({ preventScroll: true });
  }

  return { mount, renderPaper };
})();
