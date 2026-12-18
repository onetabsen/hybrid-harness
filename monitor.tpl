<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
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
@media(max-width:1130px){.stats{grid-template-columns:repeat(3,minmax(0,1fr))}.cols{grid-template-columns:1fr}}
@media(max-width:650px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.tile{font-size:12px;padding:9px}.tile strong{font-size:21px}.panel{padding:12px}.tools{gap:5px}input{width:100%}nav button{padding:9px;font-size:13px}.strip{justify-content:flex-start}.cols{gap:0}header b{font-size:12px}#clock{font-size:25px}#mode{display:inline-block}#roles button{min-width:125px}}
</style></head>
<body><header><div class="wrap row"><div><b>HYBRID HARNESS　/　CODEX + DEEPSEEK</b><span id="mode"></span><h1 id="headline"></h1><span id="time"></span></div><div class="end"><b id="clockTitle"></b><div id="clock"></div></div></div></header>
<main><div class="stats" id="stats"></div><div class="strip" id="meta"></div>
<div class="panel"><div class="row"><h2 id="ttl"></h2><span class="sub" id="legend"></span></div><div id="pool" class="pool"></div><div id="bars" class="bar"></div><div class="row"><p class="bartext" id="g"></p><small id="fresh"></small></div><div id="roles"></div></div>
<nav id="menu"></nav><div id="tab"></div>
<footer class="sub"><div class="row"><span id="profile"></span><button id="pause"></button></div><p>Роли Codex отмечают ход работы сами. Пик рассчитан по пересечению интервалов подтверждённых ответов. Утверждение предложения не означает, что код прошёл тесты. Пауза экрана не останавливает задачи.</p></footer></main>
<script>
"use strict";
const S=___SNAP___,I=S.info,$=id=>document.getElementById(id),txt=(id,s)=>$(id).textContent=s;
const e=x=>String(x??"—").replace(/[<>"&']/g,c=>"&#"+c.charCodeAt(0)+";"),fmt=t=>t?new Date(t).toLocaleTimeString("ru-RU",{timeZone:"Europe/Moscow"}):"—",dur=ms=>{const n=Math.max(0,Math.floor(ms/1000));return [Math.floor(n/3600),Math.floor(n/60)%60,n%60].map(k=>String(k).padStart(2,"0")).join(":")};
const KEY="hh2 "+location.pathname+" ",get=(k,d="")=>{try{return sessionStorage.getItem(KEY+k)??d}catch{return d}},set=(k,v)=>{try{sessionStorage.setItem(KEY+k,String(v))}catch{}};
const J=[...S.jobs].reverse(),R=Object.values(S.roles),A=J.filter(x=>x.session==I.session);
const names={queued:"Очередь",running:"В работе",review:"На ревью",approved:"Принято",rejected:"Отклонено",blocked:"Проверить",revised:"Доработка",cancelled:"Отмена",done:"Готово",plan:"Без отметки"};
const color=x=>({approved:"ok",done:"ok",blocked:"bad",rejected:"bad",running:"open",review:"review",revised:"review"}[x]||"plan");
const tok=(c,t)=>'<span class="pill '+c+'">'+e(t)+'</span>',tag=x=>tok(color(x),names[x]),count=(a,s)=>a.filter(x=>x.state===s).length;
const waves=[...new Set([...J,...R].map(x=>x.w))],w=A[0]?.w||R.sort((a,b)=>b.seen-a.seen)[0]?.w, W=A.filter(x=>x.w===w);
const control=[["A0","Координатор"],["hh_core","Очередь"],["hh_provider","Провайдер"],["hh_mcp","MCP"],["hh_git","Git"],["hh_qa","QA"],["hh_ui","Монитор"]];
const demo=S.example||I.mode==="mock",live=I.mode==="live",on=I.online&&I.ready,money=x=>(x/1e6).toFixed(4).replace(".",",")+" ¥";
txt("mode",S.example?"ДЕМО · СНИМОК":demo?"ИМИТАТОР":live?"DEEPSEEK API":"ЛОКАЛЬНО");
txt("headline",S.example?"Две волны · тестовый прогон":on?"Идёт сеанс · "+(w||"ожидание"):I.online?"Сигнал диспетчера устарел":I.mode==="local"?(R.length?"Работа Codex":"Готов к запуску"):"Сеанс завершён");
txt("time","МСК　 Старт "+fmt(I.started)+(I.until?"　 /　 Срок "+fmt(I.until):"")+"　 /　 Снимок "+fmt(S.at));
txt("clockTitle",on?"ДО СРОКА · МСК":S.example?"ДЛИТЕЛЬНОСТЬ":"МОСКВА");
function clock(){
 const t=Date.now(),stale=I.online&&(t-I.touched>18000||t>I.until);
 txt("clock",on?dur(I.until-t):S.example?dur(I.touched-I.started):fmt(t));
 txt("fresh",S.example?"Фиксированный снимок":stale?"Проверьте диспетчер":"Снимок "+fmt(S.at)+" МСК");
 if(stale){$("fresh").className="pill bad";txt("headline","Нет свежего сигнала диспетчера");txt("activeVal","—")}
}
const sol=R.filter(r=>r.id!=="A0");
$("stats").innerHTML=[
 ["Роли Sol",sol.length?count(sol,"running")+" / 6":"— / 6",S.example?"учебные отметки":"по отметкам ролей"],
 [live?"Запросы DeepSeek":demo?"Задачи имитатора":"Запросы DeepSeek",I.limit?count(A,"running")+" / "+I.limit:"—",I.limit?"занято / лимит":"исполнитель выключен"],
 ["Пик пересечений",I.peak||"—",demo?"на имитаторе":"по завершённым вызовам"],
 ["Ждут ревью",count(A,"review"),"в текущей сессии"],
 ["Принято",count(A,"approved")+" / "+A.length,"из всех попыток"],
 ["Расход DeepSeek",live?money(I.micro_estimate):"0 ¥",live?I.unknown?"неполный · "+I.unknown+" без суммы":"оценка по usage":"без платных запросов"]
].map(([n,v,h],i)=>'<div class="tile">'+e(n)+'<strong '+(i===1?'id="activeVal"':'')+'>'+e(v)+'</strong>'+e(h)+'</div>').join("");
clock();setInterval(clock,1000);
$("meta").innerHTML=tok(S.example?"review":on?"ok":I.online?"bad":"plan",S.example?"Учебные данные":I.reason)+
 '<span>Волн　<b>'+new Set(A.map(j=>j.w)).size+'</b></span><span>Попытки　<b>'+I.used+' / '+(I.cap||"—")+'</b></span><span>Вход / выход　<b>'+
 A.reduce((s,j)=>s+(j.pin||0),0)+' / '+A.reduce((s,j)=>s+(j.out||0),0)+'</b></span><span class="tokens">'+e(I.session)+'</span>';
txt("ttl",W.length?"Волна "+w+"　·　"+count(W,"approved")+" / "+W.length:"Очередь задач");
txt("legend","В очереди "+count(W,"queued")+"　·　В работе "+count(W,"running")+"　·　Ревью "+count(W,"review")+"　·　Проверить "+count(W,"blocked"));
[...W].reverse().forEach(x=>{let b=document.createElement("button");b.className=color(x.state);b.textContent=x.id;b.title=x.key+" · "+names[x.state];b.onclick=()=>go(x.id);$("pool").append(b)});
$("bars").innerHTML=["approved","review","running","blocked","rejected"].map(s=>'<i class="'+color(s)+'" style="width:'+100*count(W,s)/(W.length||1)+'%"></i>').join("");
txt("g",S.example?"Учебные отметки ролей. Внешние модели не вызывались.":!I.limit?"Ожидание отметок Codex. Подключение DeepSeek выполняется отдельно.":"Зелёный — принято　·　Голубой — ревью　·　Жёлтый — в работе　·　Красный — проверить");
txt("profile","Hybrid Relay 0.2　·　"+(live?"DeepSeek Flash через API":"Без внешних вызовов DeepSeek")+"　·　"+(S.example?"демонстрация":"локальный файл"));
const all=[...J,...R];
control.forEach(([id,label],k)=>{let b=document.createElement("button"),v=S.roles[id];b.className=color(v?.state);b.textContent=(k?"S"+k:"A0")+"　"+label;b.title=names[v?.state||"plan"];b.dataset.role=id;b.onclick=()=>{if(v)go(id);else{show(0);$("detail").innerHTML='<h2>'+e(label)+'</h2><p>Отметок для этой роли пока нет.</p>'}};$("roles").append(b)});
const tabs=["Задания","История","Проверки","Передача","Утро","План","Инструкция"];
function show(i){
 if(!Number.isInteger(i)||i<0||i>=tabs.length)i=0;
 set("tab",i);$("menu").replaceChildren();
 tabs.forEach((s,j)=>{let b=document.createElement("button");b.textContent=s;b.className=i===j?"on":"";b.onclick=()=>show(j);$("menu").append(b)});
 if(i===0){
 $("tab").innerHTML='<div class="cols"><section class="panel"><div class="tools"><select id="wave" aria-label="Волна"><option value="">Все волны</option>'+waves.map(v=>'<option>'+e(v)+'</option>').join("")+'</select><select id="st" aria-label="Состояние"><option value="">Все статусы</option>'+Object.entries(names).map(([v,n])=>'<option value="'+v+'">'+n+'</option>').join("")+'</select><input id="q" placeholder="Роль, номер или текст" aria-label="Поиск"><small id="num"></small></div><div id="rows" class="scroll"></div></section><section id="detail" class="panel"></section></div>';
 ["wave","st","q"].forEach(k=>{$(k).value=get(k);$(k).oninput=()=>{set(k,$(k).value);fill()}});fill();return}
 let text="";
 if(i===1) text='<div class="scroll"><table><thead><tr><th>МСК</th><th>Источник</th><th>Событие</th></tr></thead><tbody>'+[...S.hist].reverse().map(v=>'<tr><td>'+fmt(v.at)+'</td><td>'+e(v.name)+'</td><td>'+e(v.text)+'</td></tr>').join("")+'</tbody></table></div>';
 else if(i===6) text='<h2>Как работает обмен</h2><p>Codex ставит карточки через MCP. Диспетчер обрабатывает их и возвращает предложения для ревью. Исправления привязаны к хешу предыдущего ответа.</p><p>Откройте BRIDGE_RU.md для запуска, ограничений и остановки. Расход рассчитывается по заявленным верхним ставкам. Без usage сумма остаётся неизвестной.</p>';
 else text='<h2>'+tabs[i]+'</h2><pre>'+e(S.docs[["","","checks","handoff","morning","plan"][i]]||"Пока нет записей.")+'</pre>';
 $("tab").innerHTML='<section class="panel">'+text+'</section>';
}
function go(k){["q","wave","st"].forEach(n=>set(n,""));set("sel",k);show(0)}
function fill(){
 const rows=all.filter(v=>(!$("wave").value||$("wave").value===v.w)&&(!$("st").value||v.state===$("st").value)&&[v.id,v.w,v.key,v.role,v.goal,v.summary,v.note,v.proposal].join(" ").toLowerCase().includes($("q").value.toLowerCase()));
 txt("num",rows.length+" / "+all.length);
 $("rows").innerHTML='<table><thead><tr><th>Задача</th><th>Роль</th><th>Состояние</th><th>Старт</th><th>Конец</th><th>Интервал</th></tr></thead><tbody>'+rows.map((v,k)=>'<tr data-id="'+e(v.id)+'"><td><button>'+e(v.w+'/'+v.id)+'</button></td><td>'+e(v.role)+'</td><td>'+tag(v.state)+'</td><td>'+fmt(v.start)+'</td><td>'+fmt(v.end)+'</td><td>'+(v.start?dur((v.end||S.at)-v.start):"—")+'</td></tr>').join("")+'</tbody></table>';
 document.querySelectorAll("tr[data-id]").forEach((el,k)=>el.onclick=()=>pick(rows[k]));
 pick(rows.find(v=>v.id===get("sel"))||rows[0]);
}
function pick(v){
 if(!v){$("detail").innerHTML='<h2>'+(all.length?"Совпадений нет":"Готово к работе")+'</h2><p class="sub">'+(all.length?"Измените фильтры.":"Откройте hybrid-harness в Codex и отправьте стартовую фразу. Здесь появятся задачи и ответы.")+'</p>';return}
 set("sel",v.id);
 document.querySelectorAll("tr[data-id]").forEach(x=>x.classList.toggle("sel",x.dataset.id===v.id));
 document.querySelectorAll("#roles button").forEach(x=>x.setAttribute("aria-pressed",x.dataset.role===v.id));
 $("detail").innerHTML='<div class="row"><h2>'+e(v.w+'/'+v.id)+'</h2>'+tag(v.state)+'</div><p>'+e(v.role)+(v.attempt?" · попытка "+v.attempt:"")+'　<span class="mono">'+e(v.key||"")+'</span></p>'+
 (v.goal?'<div class="subnote">'+e(v.goal)+'</div>':"")+
 (v.summary?'<p>'+e(v.summary)+'</p>':"")+(v.proposal?'<pre>'+e(v.proposal)+'</pre>':"")+
 (v.note?'<p>'+e(v.note)+'</p>':"")+
 (v.model?'<p class="sub">'+e(v.model)+' · '+v.pin+' / '+v.out+' токенов · '+money(v.micro)+'</p>':"")+
 (v.sha256?'<div class="mono muted">SHA-256　'+e(v.sha256)+'</div>':"")+(v.next?'<p>Следующая попытка '+e(v.next)+'</p>':"");
}
show(Number(get("tab","0")));let paused=get("pause")==="yes";
function sync(){txt("pause",paused?"Возобновить обновление":"Пауза экрана");set("pause",paused?"yes":"no")}
$("pause").onclick=()=>{paused=!paused;sync()};sync();
if(S.example)$("pause").hidden=true;
else setInterval(()=>{if(!paused&&!["INPUT","SELECT"].includes(document.activeElement.tagName)&&!getSelection().toString()){
 [...document.querySelectorAll(".scroll,pre")].forEach((x,n)=>set("scroll"+n,x.scrollTop));set('y',scrollY);location.reload()}},6500);
[...document.querySelectorAll(".scroll,pre")].forEach((x,n)=>x.scrollTop=Number(get("scroll"+n,0)));scrollTo(0,Number(get("y",0)))
</script></body></html>
