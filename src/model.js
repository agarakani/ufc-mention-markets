/* The model: how the pre-fight numbers held up against the market and a base rate. */
window.MM = window.MM || {};

MM.model = (function () {
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);

  const VARIANT_LABEL = {
    v1: "Fighter history and stats",
    "v1+calib": "Fighter history, recalibrated",
    "v1+group": "Fighter history, per-phrase bias",
    v2: "Fighter history and event tier",
    "v2+calib": "Event tier, recalibrated",
    "v2+group": "Event tier, per-phrase bias",
  };

  function comparison(h) {
    if (![h.model_log_loss, h.base_log_loss, h.market_log_loss].every(isNum) || !h.markets) {
      return "No pre-fight comparison available yet. It needs saved predictions, prices, and settled outcomes for the same markets.";
    }
    const versus = (score) => h.model_log_loss < score ? "beats" : h.model_log_loss > score ? "trails" : "matches";
    const nights = isNum(h.cards) ? ` on ${MM.fmt.plural(h.cards, "night")}` : "";
    const wins = isNum(h.cards_model_won) && isNum(h.cards) ? ` It had the lower score on ${h.cards_model_won} of ${h.cards} nights.` : "";
    return `Lower log loss is better. Over ${h.markets} settled markets${nights}, the model ${versus(h.base_log_loss)} the base rate and ${versus(h.market_log_loss)} the market.${wins}`;
  }

  function historyExplorer(container, source) {
    const days = Object.entries(source?.cards || {}).sort(([a], [b]) => a.localeCompare(b));
    const totals = new Map();
    let contracts = 0, fights = 0;
    for (const [date, card] of days) {
      fights += card.fights || 0;
      for (const [phrase, [yes, n]] of Object.entries(card.counts || {})) {
        if (!isNum(n) || !isNum(yes) || n < 1) continue;
        const group = totals.get(phrase) || {phrase, yes:0, n:0, dates:[]};
        group.yes += yes;
        group.n += n;
        group.dates.push({date, yes, n});
        totals.set(phrase, group);
        contracts += n;
      }
    }
    if (!totals.size) return;
    const groups = [...totals.values()].sort((a,b) => b.n - a.n || b.yes - a.yes);
    const box = container.querySelector("#phrases");
    box.hidden = false;
    box.innerHTML = `<div class="desk-heading"><h2>Phrase history</h2>
      <select aria-label="Phrase and accepted variants">${groups.map((g,i) => `<option value="${i}">${esc(g.phrase)}</option>`).join("")}</select></div>
      <p>${contracts.toLocaleString("en-US")} settled contracts · ${fights} qualifying fights · ${days.length} dates from ${esc(MM.fmt.dateShort(days[0][0],true))} to ${esc(MM.fmt.dateShort(days.at(-1)[0],true))}</p>
      <div aria-live="polite" class="history-read"></div><div class="history-bars"></div>
      <p>Each bar shows the share of qualifying fights that settled YES on that date. Select a bar to see the count. Historical rates pool different matchups.</p>`;
    const select = box.querySelector("select");
    const read = box.querySelector(".history-read");
    const bars = box.querySelector(".history-bars");
    function update() {
      const g = groups[+select.value];
      const describe = d => `<b>${MM.fmt.pct(d.yes / d.n)}</b> ${d.yes} of ${d.n} fights · ${d.date ? esc(MM.fmt.dateShort(d.date,true)) : "All dates"}`;
      read.innerHTML = describe(g);
      bars.innerHTML = g.dates.map((d,i) => `<button type="button" data-bar="${i}" aria-pressed="false" aria-label="${esc(d.date)}, ${d.yes} of ${d.n} fights"><i style="height:${100*d.yes/d.n}%"></i></button>`).join("");
      bars.onclick = e => {
        const b = e.target.closest("[data-bar]");
        if (!b) return;
        const active = b.getAttribute("aria-pressed") !== "true";
        bars.querySelectorAll("button").forEach(el => el.setAttribute("aria-pressed", String(active && el === b)));
        read.innerHTML = describe(active ? g.dates[+b.dataset.bar] : g);
      };
    }
    select.onchange = update;
    update();
  }

  function paired(report) {
    const r = report?.overall;
    if (!r?.n) return "";
    const cards = (report.cards || []).filter(c => c.n);
    const wins = cards.filter(c => c.blend.log_loss < c.original.log_loss).length;
    const fmt = n => isNum(n) ? n.toFixed(4) : "–";
    const names = { original: "Original fight model", blend: "Updated model", market: "Kalshi midpoint", consensus: "Model + market" };
    const keys = Object.keys(names);
    const best = k => Math.min(...keys.map(key => r[key][k]).filter(isNum));
    const score = (key, metric) => `<td class="num ${r[key][metric] === best(metric) ? "up" : ""}">${fmt(r[key][metric])}</td>`;
    const f = report.fallback;
    return `<section class="method-box">
      <div class="method-intro"><h2>How accurate was it?</h2>
        <p>Across ${Number(r.n)} comparable markets, the update improved log loss on ${wins} of ${cards.length} cards. That’s a small sample. Markets in the same fight share the same commentary.</p></div>
      <div class="table-wrap"><table class="table score-table"><thead><tr><th>Forecast</th><th class="num">Log loss</th><th class="num">Brier score</th></tr></thead>
      <tbody>${keys.map(key => `<tr><td>${names[key]}</td>${score(key,"log_loss")}${score(key,"brier")}</tr>`).join("")}</tbody></table></div>
      <p>Lower scores are better. Log loss penalizes confident misses. Brier score measures average squared error. Green marks the lowest score in each column.</p>
      <details><summary>See each card and the scoring rules</summary>
        <div class="table-wrap"><table class="table score-table"><thead><tr><th>Card</th><th class="num">Markets</th>${keys.map(k => `<th class="num">${names[k]}</th>`).join("")}</tr></thead>
        <tbody>${cards.map(c => `<tr><td>${esc(MM.fmt.dateShort(c.date,true))}</td><td class="num">${Number(c.n)}</td>${keys.map(k => `<td class="num">${fmt(c[k].log_loss)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
        <p>Each row shows log loss using the last saved pre-fight frame by noon UTC. All four methods use the same qualifying markets with both quotes and a forecast. The recording stores rounded prices at sampled times. This retrospective test excludes nonqualifying fights.</p>
        ${f?.n ? `<p>Separately, the history-only estimate covered ${Number(f.n)} of ${Number(f.eligible)} settlements across ${Number(f.cards)} scored dates. Its log loss was ${fmt(f.history.log_loss)}, compared with ${fmt(f.base.log_loss)} for the overall rate on earlier cards.</p>` : ""}
        <a class="desk-link" href="https://github.com/agarakani/ufc-mention-markets/blob/main/docs/forecast.md">Formulas and reproducible results ↗</a>
      </details></section>`;
  }

  function mount(container) {
    const m = MM.select.model();
    const h = m.headToHead;
    const cal = m.calibration;
    const gate = m.gate;
    const variants = Object.entries(gate.variant_means || {}).sort((a, b) => (a[1] ?? Infinity) - (b[1] ?? Infinity));
    const chosen = gate.chosen_variant;
    const holdout = (gate.holdout_cards || []).map((d) => MM.fmt.dateShort(d)).join(", ");
    const counts = m.groups.map((g) => g.scored_fights).filter(isNum);
    const lowCount = counts.length ? Math.min(...counts) : null;
    const highCount = counts.length ? Math.max(...counts) : null;
    const scoredFights = lowCount === null ? "Count unavailable" : lowCount === highCount ? lowCount.toLocaleString("en-US") : `${lowCount.toLocaleString("en-US")} to ${highCount.toLocaleString("en-US")}`;
    const folds = isNum(m.prediction.folds) ? `${m.prediction.folds} folds` : "fold count unavailable";
    const chosenLabel = VARIANT_LABEL[chosen] || chosen;
    const gateNote = chosen && isNum((gate.variant_means || {})[chosen]) ? `Selected: ${esc(chosenLabel)}. The table shows each candidate's score on the held-out nights.` : "No model selection recorded yet.";

    container.innerHTML = `
      <header class="section-head" data-reveal>
        <h1 class="section-title" id="modelTitle">How the model works</h1>
        <p class="section-sub">Will a UFC commentator say “knockout” during this fight? Each forecast estimates the chance of hearing a qualifying phrase at least once during the contract’s scoring window.</p>
      </header>
      <div class="method-steps">
        <article><span class="method-kicker">01 / Match</span><h2>Read the rules</h2><p>Each contract lists the words that count. A market for “choke” can also include “choked” and “chokehold” if the rules specify them.</p></article>
        <article><span class="method-kicker">02 / Estimate</span><h2>Model the matchup</h2><p>A logistic regression learns from ${isNum(m.transcripts) ? m.transcripts.toLocaleString("en-US") : "historical"} fight transcripts, fighter histories and available event details. The update adds earlier results for the same phrase.</p></article>
        <article><span class="method-kicker">03 / Compare</span><h2>Check the market</h2><p>The independent estimate uses no prices. A separate consensus gives Kalshi less weight when the spread is wide. Without a fight forecast, the site can show a history-only rate.</p></article>
      </div>
      ${paired(MM.select.data().forecast_report)}
      <section class="method-box" id="phrases" hidden></section>
      <h2 class="original-title">Original model diagnostics</h2>
      <p class="section-sub">The original report used the fuller price log through noon UTC, including single quotes when a midpoint was missing. It covers a different set of markets from the paired replay.</p>
      <div class="h2h" data-reveal-group>
        <div class="h2h-item" data-reveal>
          <p class="h2h-label">Model</p>
          <p class="h2h-value" data-count="${isNum(h.model_log_loss) ? h.model_log_loss : ""}">${isNum(h.model_log_loss) ? MM.fmt.num3(h.model_log_loss) : "Unavailable"}</p>
          <p class="h2h-sub">log loss${isNum(h.model_auc) ? ` · AUC ${h.model_auc.toFixed(2)}` : ""}</p>
        </div>
        <div class="h2h-item" data-reveal>
          <p class="h2h-label">Kalshi, bid-ask midpoint</p>
          <p class="h2h-value" data-count="${isNum(h.market_log_loss) ? h.market_log_loss : ""}">${isNum(h.market_log_loss) ? MM.fmt.num3(h.market_log_loss) : "Unavailable"}</p>
          <p class="h2h-sub">log loss${isNum(h.market_auc) ? ` · AUC ${h.market_auc.toFixed(2)}` : ""}</p>
        </div>
        <div class="h2h-item" data-reveal>
          <p class="h2h-label">Base rate</p>
          <p class="h2h-value" data-count="${isNum(h.base_log_loss) ? h.base_log_loss : ""}">${isNum(h.base_log_loss) ? MM.fmt.num3(h.base_log_loss) : "Unavailable"}</p>
          <p class="h2h-sub">log loss${isNum(h.markets) ? ` · same ${h.markets} markets` : ""}</p>
        </div>
      </div>
      <p class="h2h-read" data-reveal>${comparison(h)}</p>

      <div class="model-grid">
        <figure class="figure" data-reveal>
          <figcaption class="figure-title">Calibration <span class="figure-sub">how often the phrase was said against its predicted chance${isNum(cal.markets) ? `, ${cal.markets} markets` : ""}${isNum(cal.ece) ? ` · ECE ${(cal.ece * 100).toFixed(1)} pts` : ""}</span></figcaption>
          <div class="figure-body" id="modelReliability"></div>
        </figure>
        <figure class="figure" data-reveal>
          <figcaption class="figure-title">Ranking power by phrase <span class="figure-sub">AUC on ${scoredFights} historical fights per phrase, ${folds}</span></figcaption>
          <div class="figure-body" id="modelGroups"></div>
        </figure>
      </div>

      <figure class="figure figure-table" data-reveal>
        <figcaption class="figure-title">Model selection <span class="figure-sub">${holdout ? `tested on ${holdout}; ` : ""}the lowest held-out log loss ships</span></figcaption>
        <table class="table gate-table">
          <thead><tr><th scope="col">Candidate</th><th scope="col" class="num">Held-out log loss</th><th scope="col">Decision</th></tr></thead>
          <tbody>
            ${variants.map(([key, val]) => `
              <tr class="${key === chosen ? "is-chosen" : ""}">
                <td>${esc(VARIANT_LABEL[key] || key)} <span class="mono ink-3">${esc(key)}</span></td>
                <td class="num">${MM.fmt.num3(val) || "Unavailable"}</td>
                <td>${!isNum(val) ? "Incomplete" : key === chosen ? "Selected" : val > (gate.variant_means || {})[chosen] ? "Higher log loss" : "Not selected"}</td>
              </tr>`).join("") || '<tr><td colspan="3">No model comparison available yet.</td></tr>'}
          </tbody>
        </table>
        <p class="figure-note">${gateNote}${isNum(m.walkforward.labels_count) ? ` ${m.walkforward.labels_count} settled outcomes recorded${m.coverage.recording_since ? " since " + MM.fmt.dateShort(m.coverage.recording_since) : ""}.` : ""}</p>
      </figure>`;

    historyExplorer(container, MM.select.data().settlement_history);
    const paint = () => {
      const reliabilityChart = container.querySelector("#modelReliability");
      const groupChart = container.querySelector("#modelGroups");
      if (!(cal.bins || []).length) reliabilityChart.innerHTML = '<p class="figure-note">No calibration results available yet.</p>';
      else MM.charts.reliability(reliabilityChart, {
        bins: cal.bins || [],
        color: "var(--series-model)",
        size: Math.min(360, (container.querySelector("#modelReliability").clientWidth || 360)),
      });
      if (!m.groups.length) groupChart.innerHTML = '<p class="figure-note">No phrase test results available yet.</p>';
      else MM.charts.bars(groupChart, {
        ariaLabel: "AUC by phrase group",
        horizontal: true,
        labelWidth: 170,
        valueWidth: 56,
        items: m.groups.map((g) => ({ label: MM.board.splitPhrase(g.phrase).word, sub: `${g.positives} said of ${g.scored_fights}${g.beats_base ? "" : " · below base rate"}`, value: g.auc, color: g.beats_base ? "var(--series-model)" : "var(--ink-3)" })),
        format: (v) => (isNum(v) ? v.toFixed(2) : ""),
      });
      container.querySelectorAll(".h2h-value[data-count]:not([data-painted])").forEach((el) => {
        el.dataset.painted = "1";
        const raw = el.getAttribute("data-count");
        if (!raw) return;
        const to = Number(raw);
        if (Number.isFinite(to)) MM.motion.countUp(el, to, { from: 0, duration: 900, format: (v) => v.toFixed(3) });
      });
    };
    if ("IntersectionObserver" in window && !MM.motion.reduced()) {
      const io = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) { io.disconnect(); paint(); } }, { threshold: 0.12 });
      io.observe(container);
    } else paint();

    let timer = 0;
    const onResize = () => { clearTimeout(timer); timer = setTimeout(paint, 160); };
    window.addEventListener("resize", onResize);
    return { destroy() { window.removeEventListener("resize", onResize); } };
  }

  return { mount };
})();
