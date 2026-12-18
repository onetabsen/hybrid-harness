<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-___SCRIPT_SHA256___'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Hybrid Harness · Монитор</title><style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#162e44;font:14px/1.45 'Segoe UI',Arial,sans-serif}main,.wrap{margin:auto;max-width:1550px;padding:0 3%}header{color:#fff;background:#10273d;padding:22px 0 42px}header b{font-size:13px;font-weight:650;letter-spacing:1.55px;color:#76e5cb}h1{font-size:27px;margin:9px 0 6px;font-weight:600}h2{font-size:17px;margin:0}header span{color:#b7c8d6}p{margin:6px 0}strong{font-weight:600}.row,nav,.tools{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.row{justify-content:space-between}.end{text-align:right}#clock{font-size:32px;font-variant-numeric:tabular-nums}main{margin-top:-22px}.tile,.panel,.strip{background:white;border:1px solid #dfe6ea;border-radius:10px;padding:15px 17px}.panel{margin-top:14px;min-width:0}.stats{display:grid;grid-template-columns:repeat(6,1fr);gap:10px}.tile strong{display:block;font-size:26px;margin:2px 0}.sub,.tile,small{color:#566a7c;font-size:13px}.tile strong{color:#142f48}.strip{padding:10px 15px;display:flex;gap:10px;justify-content:space-between;margin-top:12px;flex-wrap:wrap}.pill{font-weight:600;font-size:12px;padding:4px 8px;border-radius:5px;display:inline-block;background:#e8eef5;color:#46617d}.ok{background:#e2f6ef;color:#166652}.open{background:#ffeeca;color:#825324}.bad{background:#ffe7e6;color:#9e3037}.bar{height:7px;display:flex;margin-top:14px;border-radius:8px;overflow:hidden;background:#e6edf2}.bar i{display:block;background:#008576}.bar .open{background:#e9a43c}.bar .bad{background:#dc555b}nav{gap:4px;margin-top:14px;border-bottom:1px solid #cfdce6}button,input,select{cursor:pointer;background:transparent;color:inherit;font:inherit;border:none;border-radius:5px;padding:8px 11px}nav button{padding:10px 13px;border-radius:0;border-bottom:3px solid transparent}button.on{border-color:#008578;color:#00665f;font-weight:650}button:hover,tr[data-id]:hover{background:#e8f4f3}input,select{border:1px solid #cad7df;background:white}input{cursor:text;max-width:100%;flex:1;min-width:150px}.cols{display:grid;grid-template-columns:1.6fr 1fr;gap:14px}.scroll{overflow:auto;max-height:450px;margin-top:12px}table{width:100%;text-align:left;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}th,td{padding:9px 7px;border-bottom:1px solid #e8eff4}th{position:sticky;top:0;background:white;color:#577188;font-weight:500;white-space:nowrap}tr[data-id]{cursor:pointer}.sel{background:#edf7f6;box-shadow:inset 3px 0 #089283}td button{padding:0;font:600 13px Consolas,monospace}pre{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.55;font:14px/1.55 'Segoe UI',Arial,sans-serif;margin:12px 0;max-height:68vh;overflow:auto}#detail pre{max-height:370px}.bartext{font-size:13px}.note{margin:13px auto 20px;line-height:1.6}#pause{border:1px solid #cddce4;padding:4px 12px}.tokens{font-family:Consolas,monospace;font-size:13px;overflow-wrap:anywhere}#g{overflow-wrap:anywhere}footer{margin-top:18px;padding-bottom:24px}.pool{display:flex;gap:3px;flex-wrap:wrap;margin:8px 0 0}.pool button{font:12px Consolas,monospace;padding:6px 9px;border:1px solid #dbe6e8}.pool button:hover{border-color:#0e736f}
@media(max-width:1100px){.stats{grid-template-columns:repeat(3,1fr)}.cols{grid-template-columns:1fr}}@media(max-width:620px){.stats{grid-template-columns:repeat(2,1fr)}.end{text-align:left}.tile{padding:10px}h1{font-size:22px}}

body{min-width:315px} .stats{grid-template-columns:repeat(6,minmax(0,1fr))}.tile{font-variant-numeric:tabular-nums}.tile strong{font-size:25px}
.pill.review,.pool .review{background:#e5efff;color:#285d9c}.bar .review{background:#73a3df}.pool button{padding:7px 10px}.pool{gap:5px}
.strip{align-items:center}.cols{grid-template-columns:minmax(0,1.55fr) minmax(0,1fr)}
#detail{overflow-wrap:anywhere}#detail p{margin:8px 0}.tools{gap:7px}th,td{font-size:13px}.scroll{max-height:460px}#roles{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
#roles button{display:inline-flex;flex:1;align-items:center;justify-content:center;gap:6px;min-width:104px;white-space:nowrap;font-size:12px;font-weight:600;border:1px solid #dfe6ea;padding:7px 6px}
#roles button[aria-pressed=true]{border-color:#008576;box-shadow:0 0 0 1px #008576}
button:focus-visible,select:focus-visible,input:focus-visible{outline:2px solid #007769}
.tiny{font-size:11px;text-transform:uppercase;letter-spacing:1px;font-weight:600;color:#526b81}.muted{color:#60778b}
#notice{color:#9df2de}#mode{font-size:11px;background:#22435f;padding:5px 8px;border-radius:4px;margin-left:10px;letter-spacing:1px}
#detail pre{font-size:13px;background:#f5f8fa;border-radius:6px;padding:12px 14px;max-height:270px}
#summary{padding-top:2px}.mono{font:12px Consolas,monospace;overflow-wrap:anywhere}.subnote{margin:10px 0;padding:9px 12px;border-left:3px solid #008576;background:#edf7f6}
.tile strong.sum{font-size:clamp(13px,1.3vw,19px);overflow-wrap:anywhere}.sum span{display:block}#time,#ttl,#headline{overflow-wrap:anywhere}.scope{min-width:0}.scroll{border-radius:4px}td{overflow-wrap:anywhere}#wave{max-width:min(42vw,270px)}
@media(max-width:1130px){.stats{grid-template-columns:repeat(3,minmax(0,1fr))}.cols{grid-template-columns:1fr}}
@media(max-width:650px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.tile{font-size:12px;padding:9px}.tile strong{font-size:21px}.panel{padding:12px}.tools{gap:5px}input{width:100%}nav button{padding:9px;font-size:13px}.strip{justify-content:flex-start}.cols{gap:0}header b{font-size:12px}#clock{font-size:25px}#mode{display:inline-block}#roles button{min-width:125px}}
</style></head>
<body><header><div class="wrap row"><div class="scope"><b>HYBRID HARNESS　/　CODEX + DEEPSEEK</b><span id="mode"></span><h1 id="headline"></h1><span id="time"></span></div><div class="end"><b id="clockTitle"></b><div id="clock"></div></div></div></header>
<main><div class="stats" id="stats"></div><div class="strip" id="meta"></div>
<noscript><p class="panel">Включите JavaScript для просмотра вкладок и показателей локального снимка.</p></noscript>
<div class="panel"><div class="row"><h2 id="ttl"></h2><span class="sub" id="legend"></span></div><div id="pool" class="pool"></div><div id="bars" class="bar"></div><div class="row"><p class="bartext" id="g"></p><small id="fresh"></small></div><div id="roles"></div></div>
<nav id="menu"></nav><div id="tab"></div>
<footer class="sub"><div class="row"><span id="profile"></span><button id="pause"></button></div><p>Роли Codex отмечают ход работы сами. Пики имитатора и HTTP рассчитаны по пересечению интервалов успешных вызовов. Пауза экрана не останавливает задачи.</p></footer></main>
<script type="application/json" id="snapshot">___SNAP___</script>
<script>
"use strict";

const $ = id => document.getElementById(id);
const S = JSON.parse($("snapshot").textContent);
const I = S.info;
const key = "hybrid-monitor " + location.pathname + " ";
const memory = new Map(), durable = new Set(["tab", "sel", "wave", "st"]);
const tabs = ["Задания", "История", "Проверки", "Передача", "Утро", "План", "Инструкция"];
const roles = [
  ["A0", "Координатор"], ["hh_core", "Очередь"], ["hh_provider", "Провайдер"], ["hh_mcp", "MCP"],
  ["hh_git", "Git"], ["hh_qa", "QA"], ["hh_ui", "Монитор"]
];
const states = new Map(Object.entries({
  idle: "Готов к запуску", queued: "Очередь", running: "В работе", validating: "Проверки",
  review_pending: "На ревью", accepted: "Принято", failed: "Ошибка", blocked: "Заблокировано",
  revision_requested: "Доработка", superseded: "Заменена", expired: "Аренда истекла",
  rejected: "Отклонено", cancelled: "Отменено", partial: "Частичный результат", done: "Готово",
  plan: "Без отметки"
}));
const colors = new Map(Object.entries({
  accepted: "ok", done: "ok", running: "open", validating: "open", review_pending: "review",
  revision_requested: "review", blocked: "bad", failed: "bad", rejected: "bad"
}));
const value = x => x ?? "—";
const stateName = x => states.get(x) ?? value(x);
const color = x => colors.get(x) ?? "plan";
const ms = seconds => seconds < 1e11 ? seconds * 1000 : seconds;
const fmt = t => t ? new Date(ms(t)).toLocaleTimeString("ru-RU", {timeZone: "Europe/Moscow"}) : "—";
const stamp = t => new Date(ms(t)).toLocaleString("ru-RU", {timeZone: "Europe/Moscow"});
const duration = (start, end) => {
  if (!start) return "—";
  const seconds = Math.max(0, Math.floor((ms(end ?? S.at) - ms(start)) / 1000));
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map(x => String(x).padStart(2, "0")).join(":");
};
function money(amount, currency) {
  if (amount == null) return "—";
  const micros = BigInt(amount), absolute = micros < 0n ? -micros : micros;
  const integer = (absolute / 1000000n).toLocaleString("ru-RU");
  const fraction = String(absolute % 1000000n).padStart(6, "0").replace(/0+$/, "");
  return `${micros < 0n ? "−" : ""}${integer}${fraction ? "," + fraction : ""} ${currency}`;
}

function node(tag, text = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  return element;
}
function save(name, value) {
  value = String(value);
  memory.set(name, value);
  try { sessionStorage.setItem(key + name, value); } catch {}
  if (durable.has(name)) {
    try { localStorage.setItem(key + name, value); } catch {}
  }
}
function load(name, fallback = "") {
  if (memory.has(name)) return memory.get(name);
  let value;
  try { value = sessionStorage.getItem(key + name); } catch {}
  if (value == null && durable.has(name)) {
    try { value = localStorage.getItem(key + name); } catch {}
  }
  return value ?? fallback;
}
function text(id, value) { $(id).textContent = value; }
function pill(state) { return node("span", stateName(state), "pill " + color(state)); }
function button(label, handler, className = "") {
  const b = node("button", label, className);
  b.type = "button";
  b.onclick = handler;
  return b;
}
function table(titles) {
  const t = node("table"), header = t.createTHead().insertRow();
  titles.forEach(title => header.append(node("th", title)));
  return [t, t.createTBody()];
}
function row(tbody, values) {
  const tr = tbody.insertRow();
  values.forEach(item => {
    const td = tr.insertCell();
    if (item instanceof Node) td.append(item);
    else td.textContent = value(item);
  });
  return tr;
}
function filter(id, label, options) {
  const control = node("select");
  control.id = id;
  control.setAttribute("aria-label", label);
  options.forEach(([key, title]) => {
    const option = node("option", title);
    option.value = key;
    control.append(option);
  });
  return control;
}

const J = [...S.jobs].sort((a, b) => (b.started_at ?? 0) - (a.started_at ?? 0) ||
  Number(b.current) - Number(a.current) || (b.generation ?? 0) - (a.generation ?? 0));
const R = roles.map(([id, label]) => {
  const mark = S.roles[id];
  return {...mark, id, label, unmarked: !mark, run_id: mark?.w, started_at: mark?.start, finished_at: mark?.end};
});
const marked = R.filter(role => !role.unmarked);
const all = [...J, ...marked];
const normalizeProvider = provider => provider === "deepseek" ? "live" : provider;
const providers = [...new Set(S.runs.map(run => normalizeProvider(run.provider)).filter(Boolean))];
const mode = providers.length > 1 ? "mixed" : providers[0] || normalizeProvider(I.mode || I.provider) || "local";
const focusRun = I.run_id || S.runs.at(-1)?.run_id;
const current = J.filter(job => job.current);
const group = focusRun ? current.filter(j => j.run_id === focusRun) : current;
const groups = [...new Set([...S.runs.map(run => run.run_id), ...all.map(v => v.run_id)].filter(Boolean))];
const totals = Object.entries(S.cost.totals_by_currency);
const count = name => S.counts[name] ?? current.filter(job => job.state === name).length;
const groupCount = name => group.filter(job => job.state === name).length;
const modeName = new Map([["mock", "ИМИТАТОР"], ["live", "DEEPSEEK API"],
  ["local", "ЛОКАЛЬНО"], ["mixed", "СМЕШАННЫЙ РЕЖИМ"]]);
const workerName = new Map([["mock", "Имитатор"], ["deepseek", "DeepSeek API"], ["live", "DeepSeek API"]]);
const worker = job => job.label || job.role || workerName.get(job.provider) || job.provider;
const title = job => job.task_key || job.id;
const selection = job => (job.label ? "role:" : "job:") + job.id;
const scopeState = I.status || (S.planned ? null : "idle");

text("mode", S.example ? "ДЕМО · СНИМОК" : modeName.get(mode) || "ЛОКАЛЬНО");
text("headline", [I.project_id, scopeState ? stateName(scopeState) : ""].filter(Boolean).join(" · ") || "Очередь задач");
text("time", `МСК　 Снимок ${stamp(S.at)}${I.run_id ? "　 /　 Запуск " + I.run_id : ""}`);
text("clockTitle", "МОСКВА");
function clock() {
  const now = Date.now();
  text("clock", fmt(now));
  const stale = I.online && now - ms(S.at) > 18000;
  const snapshotState = S.example ? "Учебный снимок" : !I.online ? "Сохранённый снимок" :
    stale ? "Снимок устарел" : "Обновляется";
  text("fresh", `${snapshotState} · ${fmt(S.at)} МСК`);
  $("fresh").className = stale ? "pill bad" : "";
}
clock();
setInterval(clock, 1000);

const sol = marked.filter(role => role.id !== "A0");
const settled = totals.filter(([, sum]) => sum.settled_micros != null)
  .map(([currency, sum]) => money(sum.settled_micros, currency));
const tiles = [
  ["Роли Sol", sol.length ? sol.filter(role => role.state === "running").length : "—", `отметились ${sol.length} из 6`],
  ["Имитатор", value(I.mock_active), `в работе · пик ${value(I.mock_peak)} · вызовов ${value(I.mock_calls)}`],
  ["HTTP DeepSeek", value(I.http_active), `в работе · пик ${value(I.http_peak)} · вызовов ${value(I.http_calls)}`],
  ["Ждут ревью", count("review_pending"), `проверок ${count("validating")} · доработок ${value(I.revisions)}`],
  ["Принято", `${count("accepted")} / ${S.planned}`, `запущено ${S.launched} · ошибок ${count("failed")}`],
  ["Учтено DeepSeek", settled.length ? settled : "—", settled.length ? "расчёт и сверенные списания" :
    I.http_calls === 0 ? "платных вызовов нет" : "начисления неизвестны", "sum"]
];
tiles.forEach(([label, amount, description, className]) => {
  const tile = node("div", label, "tile");
  const amounts = node("strong", Array.isArray(amount) ? "" : amount, className);
  if (Array.isArray(amount)) amounts.append(...amount.map(sum => node("span", sum)));
  tile.append(amounts, node("span", description));
  $("stats").append(tile);
});

const runLimit = S.runs.find(run => run.run_id === focusRun)?.workers ?? (I.run_id ? I.workers : undefined);
if (scopeState) $("meta").append(pill(scopeState));
$("meta").append(
  node("span", `Запуски　${S.runs.length}　·　Попытки　${J.filter(job => job.attempt_id).length}`),
  node("span", `Занятые слоты　${value(I.active)}　·　Пик ${value(I.peak)}`),
  node("span", `Активные проверки　${value(I.validations_active)}`)
);
if (I.worker_limit != null) $("meta").append(node("span", `Лимит диспетчера　${I.worker_limit}`));
for (const [currency, sum] of totals) {
  $("meta").append(node("span", `${currency} · резерв ${money(sum.reserved_micros, currency)} · ` +
    `неизвестно ${money(sum.unresolved_micros, currency)} · ` +
    `оценка ${money(sum.estimated_micros, currency)} · сверено ${money(sum.confirmed_micros, currency)} · ` +
    `вход / кэш / выход ${value(sum.prompt_tokens)} / ${value(sum.cache_hit_tokens)} / ${value(sum.completion_tokens)}`));
}
if (S.cost.budget_currency && S.cost.daily_limit_micros != null) {
  const currency = S.cost.budget_currency;
  $("meta").append(node("span", `Доступно ${money(S.cost.available_micros, currency)} ` +
    `из ${money(S.cost.daily_limit_micros, currency)}`));
}
if (S.cost.threshold_percent) {
  const alert = node("strong", `Порог бюджета ${S.cost.threshold_percent}% с учётом резервов`);
  alert.setAttribute("role", "alert");
  $("meta").append(alert);
}
if (S.cost.resets_at) $("meta").append(node("span", `Сброс бюджета (МСК)　${S.cost.resets_at}`));

text("ttl", focusRun ? `${I.run_id ? "Запуск" : "Последний запуск"} ${focusRun}` : "Очередь задач");
text("legend", `В очереди ${groupCount("queued")}　·　В работе ${groupCount("running")}　·　` +
  `Ревью ${groupCount("review_pending")}　·　Заблокировано ${groupCount("blocked")}` +
  (runLimit == null ? "" : `　·　Лимит запуска ${runLimit}`));
group.slice().reverse().forEach(job => {
  const b = button(title(job), () => go(job), color(job.state));
  b.title = `${job.id} · ${stateName(job.state)}`;
  $("pool").append(b);
});
for (const state of ["accepted", "review_pending", "revision_requested", "validating", "running", "blocked", "failed"]) {
  const segment = node("i", "", color(state));
  segment.style.width = `${100 * groupCount(state) / (group.length || 1)}%`;
  $("bars").append(segment);
}
text("g", "Зелёный — принято　·　Голубой — ревью и доработки　·　Жёлтый — в работе　·　Красный — проверить");
text("profile", "Hybrid Harness　·　Локальный HTML　·　Активность и расходы Codex за пределами отметок недоступны");
R.forEach((role, index) => {
  const b = button(`${index ? "S" + index : "A0"}　${role.label}`, () => go(role), color(role.state));
  b.title = stateName(role.state || "plan");
  b.dataset.role = role.id;
  $("roles").append(b);
});

function show(index) {
  if (!Number.isInteger(index) || index < 0 || index >= tabs.length) index = 0;
  save("tab", index);
  $("menu").replaceChildren(...tabs.map((label, n) => {
    const b = button(label, () => show(n), n === index ? "on" : "");
    b.setAttribute("aria-pressed", String(n === index));
    return b;
  }));
  if (index === 0) {
    const cards = node("div", "", "cols");
    const section = node("section", "", "panel"), detail = node("section", "", "panel");
    const tools = node("div", "", "tools"), rows = node("div", "", "scroll");
    const query = node("input"), num = node("small");
    query.id = "q";
    query.placeholder = "Роль, номер или текст";
    query.setAttribute("aria-label", "Поиск");
    num.id = "num";
    rows.id = "rows";
    detail.id = "detail";
    tools.append(filter("wave", "Запуск", [["", "Все запуски"], ...groups.map(v => [v, v])]),
      filter("st", "Состояние", [["", "Все статусы"], ...states]), query, num);
    section.append(tools, rows);
    cards.append(section, detail);
    $("tab").replaceChildren(cards);
    for (const id of ["wave", "st", "q"]) {
      const input = $(id);
      input.value = load(id);
      if (input.tagName === "SELECT" && input.selectedIndex < 0) input.selectedIndex = 0;
      input.oninput = () => { save(id, input.value); fill(); };
    }
    fill();
    return;
  }
  const panel = node("section", "", "panel");
  panel.append(node("h2", tabs[index]));
  if (index === 1) {
    const [history, body] = table(["МСК", "Запуск", "Задача", "Событие", "Состояние / причина"]);
    [...S.hist].sort((a, b) => (b.cursor ?? 0) - (a.cursor ?? 0) || (b.created_at ?? 0) - (a.created_at ?? 0))
      .forEach(e => row(body, [fmt(e.created_at), e.run_id, e.task_id, e.type, e.detail]));
    const scroll = node("div", "", "scroll");
    scroll.append(history);
    panel.append(S.hist.length ? scroll : node("p", "Пока нет событий."));
  } else if (index === 6) {
    panel.append(node("p", "Команды hybridctl и MCP ставят задачи в одну локальную очередь. " +
      "Диспетчер сохраняет попытки, результаты проверок и ревью для точного хеша патча."),
    node("p", "Обновите HTML через hybridctl monitor --project ID. Ctrl+C завершает текстовое наблюдение."));
  } else {
    const doc = S.docs[["", "", "checks", "handoff", "morning", "plan"][index]];
    const checked = index === 2 ? J.filter(job => job.checks.length || job.passed != null) : [];
    if (doc) panel.append(node("pre", doc));
    if (checked.length) {
      const [checks, body] = table(["Попытка", "Проверки"]);
      checked.forEach(job => row(body, [button(title(job), () => go(job)), checkText(job)]));
      panel.append(checks);
    }
    if (!doc && !checked.length) panel.append(node("p", "Пока нет записей."));
  }
  $("tab").replaceChildren(panel);
}

function go(job) {
  for (const name of ["q", "wave", "st"]) save(name, "");
  save("sel", selection(job));
  show(0);
}
function fill() {
  const run = $("wave").value, state = $("st").value, query = $("q").value.toLocaleLowerCase().trim();
  const matches = all.filter(v => (!run || run === v.run_id) && (!state || state === v.state) &&
    [v.id, v.task_id, v.run_id, v.task_key, worker(v), v.summary, v.note, v.reason, v.model, v.last_event?.type]
      .join(" ").toLocaleLowerCase().includes(query));
  text("num", `${matches.length} / ${all.length}`);
  const [results, body] = table(["Задача", "Роль", "Состояние", "Попытка", "Старт", "Конец", "Интервал", "Последнее событие"]);
  for (const job of matches) {
    const b = button(title(job), event => { event.stopPropagation(); choose(job); });
    const tr = row(body, [b, worker(job), pill(job.state), job.generation || "—",
      fmt(job.started_at), fmt(job.finished_at), duration(job.started_at, job.finished_at), job.last_event?.type]);
    tr.dataset.id = job.id;
    tr.dataset.selection = selection(job);
    tr.onclick = () => choose(job);
  }
  $("rows").replaceChildren(results);
  const preferred = load("sel");
  const unmarked = !run && !state && !query && R.find(role => role.unmarked && selection(role) === preferred);
  if (!preferred && matches.length) save("sel", selection(matches[0]));
  pick(unmarked || matches.find(job => selection(job) === preferred) || matches[0]);
}
function choose(job) {
  save("sel", selection(job));
  pick(job);
}
function highlight(job) {
  document.querySelectorAll("tr[data-id]").forEach(tr => tr.classList.toggle("sel", !!job && tr.dataset.selection === selection(job)));
  document.querySelectorAll("#roles button").forEach(b => b.setAttribute("aria-pressed", String(!!job?.label && b.dataset.role === job.id)));
}
function checkText(job) {
  const checks = job.checks.map(check => [check.name || check.profile || check.test_profile,
    check.status || (check.passed == null ? null : check.passed ? "пройдена" : "ошибка"),
    check.detail || check.reason || check.code]
    .filter(Boolean).join(" · ")).filter(Boolean);
  return checks.join("\n") || (job.passed == null ? "" : job.passed ? "Проверки пройдены" : "Проверки не пройдены");
}
function pick(job) {
  const detail = $("detail");
  highlight(job);
  if (!job) {
    detail.replaceChildren(node("h2", all.length ? "Совпадений нет" : "Готово к работе"),
      node("p", all.length ? "Измените фильтры." : "Здесь появятся задания и результаты проверок.", "sub"));
    return;
  }
  if (job.unmarked) {
    detail.replaceChildren(node("h2", job.label), node("p", "Отметок для этой роли пока нет."));
    return;
  }
  const heading = node("div", "", "row");
  heading.append(node("h2", title(job)), pill(job.state));
  detail.replaceChildren(heading, node("p", [worker(job), job.generation ? `попытка ${job.generation}` : "",
    job.run_id].filter(Boolean).join(" · ")), node("p", job.id, "mono"));
  if (job.summary) detail.append(node("div", job.summary, "subnote"));
  if (job.note || job.reason) detail.append(node("p", job.note || job.reason));
  if (job.last_event) detail.append(node("p", [fmt(job.last_event.created_at), job.last_event.type, job.last_event.detail]
    .filter(Boolean).join(" · ")));
  if (job.model) detail.append(node("p", `Модель　${job.model}`));
  if (Object.keys(job.usage || {}).length) {
    detail.append(node("p", `Токены (вход / кэш / выход)　${value(job.usage.prompt_tokens)} / ` +
      `${value(job.usage.prompt_cache_hit_tokens)} / ${value(job.usage.completion_tokens)}`, "sub"));
  }
  const charge = job.charge;
  if (charge?.currency) {
    const captions = new Map([["reconciled", "Сверено"], ["settled", "Расчётное списание"],
      ["reserved", "Резерв"], ["sent", "Резерв · отправлено"], ["unknown", "Требует сверки"], ["released", "Резерв снят"]]);
    const amount = charge.amount_micros ?? charge.reserved_micros ?? charge.unresolved_micros;
    const caption = captions.get(charge.state) ?? "Стоимость неизвестна";
    detail.append(node("p", amount == null ? caption : `${caption}　${money(amount, charge.currency)}`, "sub"));
  }
  const checks = job.checks ? checkText(job) : "";
  if (checks) detail.append(node("pre", checks));
  if (job.verdict || job.source) detail.append(node("p", `Ревью　${value(job.verdict)} · ${value(job.source)}`));
  if (job.patch_sha256) detail.append(node("div", `SHA-256　${job.patch_sha256}`, "mono muted"));
}

show(Number(load("tab", 0)));
let paused = load("pause") === "yes";
function syncPause() {
  text("pause", paused ? "Возобновить обновление" : "Пауза экрана");
  $("pause").setAttribute("aria-pressed", String(paused));
  save("pause", paused ? "yes" : "no");
}
$("pause").onclick = () => { paused = !paused; syncPause(); };
syncPause();
$("pause").hidden = S.example;
if (!S.example) setInterval(() => {
  if (paused || ["INPUT", "SELECT"].includes(document.activeElement?.tagName) || getSelection()?.toString()) return;
  document.querySelectorAll(".scroll,pre").forEach((el, n) => save("scroll" + n, el.scrollTop));
  save("y", scrollY);
  location.reload();
}, 6500);
document.querySelectorAll(".scroll,pre").forEach((el, n) => { el.scrollTop = Number(load("scroll" + n, 0)); });
scrollTo(0, Number(load("y", 0)));
</script></body></html>
