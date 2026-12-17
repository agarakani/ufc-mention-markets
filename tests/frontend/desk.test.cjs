const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {JSDOM} = require("jsdom");

function setup(t, payload) {
  const dom = new JSDOM('<main></main>', {url:"https://example.test/", runScripts:"outside-only"});
  const w = dom.window;
  t.after(() => w.close());
  w.UFC_MENTION_DASHBOARD_DATA = payload;
  for(const f of ["select", "live", "board", "desk", "model"]) {
    w.eval(fs.readFileSync(path.join(__dirname, "../../dashboard/src", f + ".js"), "utf8"));
  }
  w.MM.charts = {line: () => ({destroy(){}})};
  w.MM.motion = {reduced: () => true};
  return {mm:w.MM, host:w.document.querySelector("main")};
}

test("replay uses the last eligible frame, skips disqualified fights and changes phrase", t => {
  const a = {ticker:"A",event_ticker:"A-FIGHT",fighter_1:"A",fighter_2:"B",phrase:"A / B",ask:[.42,.86],model:[.5,.8],result:"yes"};
  const b = {...a, ticker:"B",phrase:"Train",result:"no"};
  const stamps = ["2026-01-01T07:00:00Z","2026-01-01T09:00:00Z"];
  const data = {
    tapes:[{event_date:"2026-01-01",card:"JAN",stamps,markets:[a,b,{...a,event_ticker:"VOID"}]}],
    settlement_history:{excluded_events:["VOID"]},
    forecast_report:{cards:[{date:"2026-01-01",snapshot:stamps[0]}],predictions:{A:{probability:.45,n:18,yes:4}}},
  };
  const {mm,host} = setup(t,data);
  mm.desk.mount(host);
  assert.equal(host.querySelectorAll("option").length,1);
  assert.match(host.textContent,/42¢/);
  assert.doesNotMatch(host.textContent,/86¢/);
  assert.match(host.textContent,/45%/);
  host.querySelector('[data-row="1"]').click();
  assert.match(host.querySelector("h3").textContent,/Train.*Unsaid/);
  data.forecast_report.cards[0].snapshot = null;
  mm.desk.mount(host);
  assert.equal(host.textContent,"");
});

test("market research can be shown without creating a paper signal", t => {
  const data = {kalshi_cards:[{card_id:"CARD",event_date:"2027-01-01",fights:[{event_ticker:"F",matchup:"A vs B"}]}],
    kalshi:[{ticker:"F-A",event_ticker:"F",market_status:"active",phrase:"A",research:{probability:.64,n:20,yes:14,cards:3,source:"history"}}],
    upcoming_events:[{date:"2027-02-02",name:"Next card"}]};
  const {mm,host} = setup(t,data);
  const live = mm.live.mount(host,{now:()=>Date.parse("2026-12-31T12:00:00Z"),autoStart:false});
  assert.match(host.querySelector(".live-price").textContent,/64%History only/);
  assert.doesNotMatch(host.querySelector(".live-call").textContent,/Meets entry/);
  host.querySelector('[data-pick="2027-02-02"]').click();
  live.update(data);
  assert.equal(host.querySelector(".event-card:not([hidden])").dataset.date,"2027-02-02");
  live.choose("2027-01-01","F","F-A");
  assert.match(host.querySelector(".live-audit-row:not([hidden])").textContent,/14 times in 20/);
  assert.equal(host.querySelector(".live-side").textContent,"None");
});

test("phrase history counts exact word groups and exposes each card", t => {
  const {mm,host} = setup(t,{settlement_history:{cards:{
    "2026-01-02":{fights:3, counts:{"Blood":[1,3]}},
    "2026-01-09":{fights:2, counts:{"Blood":[1,2],"Blood / Bloody":[2,2]}}
  }}});
  mm.model.mount(host);
  const read = () => host.querySelector(".history-read").textContent;
  assert.match(read(),/2 of 5/);
  host.querySelector("[data-bar]").click();
  assert.match(read(),/1 of 3/);
  const select = host.querySelector("select");
  select.value = "1";
  select.onchange();
  assert.match(read(),/2 of 2/);
});
