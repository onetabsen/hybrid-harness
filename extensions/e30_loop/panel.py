from core import *
from html import escape
def counts(rows):
    live=Counter();events=[];good=[]
    for r in rows.values():
        a,b=r.get('sent_ns'),r.get('end_ns')
        if a:
            live['sent']+=1
            if not b:live['in_flight']+=1
            window=[(a,1)]+([(b,-1)] if b else [])
            events.extend(window)
            if r.get('http')==200 and r.get('usage') and b:good.extend(window)
        if r.get('http')==200:live['http200']+=1
        if r.get('usage'):live['with_usage']+=1
        if r.get('state') in ('candidate','rejected','error','blocked'):live[r['state']]+=1
        if r.get('state')=='candidate':live['code_and_test' if r.get('code_patch') else 'test_only']+=1
    def aggregate(xs):
        cur=peak=prev=0;area=full=0
        for t,k in sorted(xs):
            area+=cur*(t-prev)
            if cur==30:full+=t-prev
            cur+=k;peak=max(peak,cur);prev=t
        return peak,round(full/1e9,3),round(area/max(1,prev-min(xs)[0]),2) if xs else 0
    peak,_,_=aggregate(events)
    proven,seconds,avg=aggregate(good)
    return {**{k:live[k] for k in ('sent','http200','with_usage','in_flight','candidate','code_and_test','test_only','error','blocked','rejected')},'peak_http':peak,'peak_200_usage':proven,'seconds_30_success':seconds,'mean_completed_http':avg}
def render(d):
    m=d['metrics'];a=d['account'];fmt=lambda x:f"{x/1e6:.4f}"
    cells=[('Сейчас HTTP',f"{m['in_flight']} / 30"),('Пик с usage',m['peak_200_usage']),('Вместе 30, с',m['seconds_30_success']),('Среднее за окно',m['mean_completed_http']),('Код + тест',m['code_and_test']),('Только тест',m['test_only']),('Ошибки',m['error']),('Отклонено',m['rejected'])]
    planner=d['planner']
    cells+= [('Задач от Codex',planner['issued']),('Ответов по ним',d['after_seed']),('В очереди',planner['ready']),
             ('На разбор',planner['waiting_analysis']),('Codex CLI',planner['active']),('Повторы сняты',planner['suppressed'])]
    tiles=''.join(f'<div>{k}<b>{v}</b></div>' for k,v in cells)
    txt=lambda s:escape(str(s))
    def tr(k,r):
        return '<tr>'+''.join('<td>'+txt(t)+'</td>' for t in (r.get('slot',''),k,r.get('parent','—'),r.get('phase',''),r.get('state',''),r.get('http','—'),r.get('code',''),r.get('usage',{}).get('prompt_tokens',''),r.get('usage',{}).get('completion_tokens',''),r.get('stamp','')[-14:-6]))+'</tr>'
    body=''.join(tr(k,r) for k,r in sorted(d['rows'].items(),key=lambda x:x[1].get('start_ns',0),reverse=True))
    s=f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta http-equiv="refresh" content="5">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Cadence · DeepSeek CC30</title>
<style>body{{margin:0;background:#f3f6fa;color:#122d42;font:15px system-ui}}header{{padding:22px 4%;background:#102b40;color:white}}main{{margin:1% 4%}}h1{{font-size:23px;margin:6px 0}}small{{color:#8ce4d0;letter-spacing:1px}}section{{display:grid;grid-template-columns:repeat(auto-fit,minmax(143px,1fr));gap:10px}}section div{{background:white;padding:13px;border-radius:10px}}b{{display:block;font-size:25px;margin-top:8px;color:#086861}}p{{line-height:1.55}}table{{border-collapse:collapse;font:13px ui-monospace,Consolas,monospace;width:100%;background:white}}th,td{{padding:8px;text-align:left;border-bottom:1px solid #e0e7eb}}th{{background:#c9e8e4;position:sticky;top:0}}tr:hover{{background:#e8f4ff}}#age{{color:#ffcb98}}article{{overflow:auto;max-height:58vh}}</style>
<header><small>CADENCE / E30 LOOP · HARNESS 0.1.4rc1 · DEEPSEEK FLASH</small>
<h1>{txt(d['status'])} · {txt(d['stamp'])} <span id="age"></span></h1>
Оценка {fmt(a['spent'])} / {fmt(d['cap'])} CNY · резерв {fmt(a['reserved'])} · неясно {fmt(a['unknown'])} · до {txt(d['until'])}</header>
<main><section>{tiles}</section><p>Тел запросов передано {m['sent']} · HTTP 200 получено {m['http200']} · c usage {m['with_usage']} · пик HTTP {m['peak_http']} · лимит клиента {d['slots']} · свободно {d['waiting']} из 30 слотов</p>
<p>Планировщик {txt(planner['planner_model'])} · планов {planner['batches']} · разобрано {planner['analyzed']} · прошлых квитанций {d['carried']} · последний план {txt(planner['last_plan'] or '—')}<br>
Ошибки планировщика {planner['failures']} · {txt(planner['last_error'] or 'нет активной ошибки')} · следующая попытка через {planner['retry_in_s']} с · пауза API {d['cooldown_s']} с</p>
<p>Пик с usage измерен по завершённым HTTP 200. Обработка модели на серверах не наблюдается. После проверки используй next.py audit для числа интеграций.</p>
<article><table><thead><tr>{''.join('<th>'+x+'</th>' for x in ('Слот','Задание','По результату','Этап','Статус','HTTP','Причина','Вход','Выход','МСК'))}</tr></thead><tbody>{body}</tbody></table></article></main>
<script>if(Date.now()/1000-{d['ts']}>25)document.getElementById('age').textContent=' · Старый снимок, проверь процесс'</script></html>"""
    save(ROOT/'MONITOR_NEXT.html',s)

