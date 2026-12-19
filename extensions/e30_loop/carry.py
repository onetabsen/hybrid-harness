"""Read the previous Next folder only if there really was a paid session there."""
from core import *
import sqlite3

PREV=ROOT.parent/'E30_Next'


def previous(root=PREV):
    if not safe(root).is_dir():
        return False
    return any(safe(root/x).exists() for x in ('state/limit.json','state/next.sqlite3','runs'))


def closed(root):
    status=read(root/'state/RUN.json')
    need(safe(root/'STOP.txt').is_file() and status.get('status') in {
        'DEADLINE','OWNER_STOP','STOPPED','RATE_LIMITED','session_limit','budget_exceeded','OUTPUT_FAILURE'
    } and status.get('metrics',{}).get('in_flight')==0,
    'Предыдущий E30_Next не закрыт. В старой папке запусти STOP_NEXT.cmd и дождись OWNER_STOP. Не запускай второй процесс.')
    db=safe(root/'state/next.sqlite3')
    need(db.is_file() and not safe(root/'state/next.sqlite3-wal').exists(),'Проверь завершение старой БД')
    with contextlib.closing(sqlite3.connect(db.as_uri()+'?mode=ro&immutable=1',uri=True)) as c:
        sql="""SELECT t.task_key,u.state,u.prompt_tokens,u.completion_tokens,a.patch_sha256
            FROM provider_costs u JOIN attempts a ON a.attempt_id=u.attempt_id
            JOIN tasks t ON t.task_id=a.task_id JOIN runs g ON g.run_id=t.run_id
            WHERE g.provider='deepseek'"""
        results=c.execute(sql).fetchall()
    need(all(r[1] in ('settled','reconciled','released') for r in results),'Неясные списания в E30_Next')
    return {r[0]:r[1:] for r in results}


def transfer(report, root=PREV):
    """Reuse paid receipts; never trust arbitrary text in sibling directories."""
    from rolling import evidence
    if not previous(root):
        return {}
    money=closed(root)
    manifest=read(root/'state/approved/preview.json')
    need(manifest['approved']==report['approved'] and manifest['tree']==report['tree'],
         'Другой контекст E30_Next. Автоматический повтор отключён.')
    entries={}
    for path in sorted(safe(root/'runs').iterdir()):
        k=path.name
        need(re.fullmatch(r'(?:(?:fix|counter|revise|oracle)-E[0-9]{2}|follow-E[0-9]{2}-[a-z]+)(?:-format)?',k),
             'Неизвестный старый номер')
        r=read(path/'receipt.json')
        need(k==r['id'] and manifest['token']==r['token'],'Несовпадение прежней квитанции')
        if k not in money:
            need(r['state']=='blocked' and not r.get('sent_ns'),'Нет записи об оплате')
            continue
        state,prompt,completion,sig=money[k]
        if state=='released':
            continue
        need(r.get('http')==200 and r.get('usage',{}).get('prompt_tokens')==prompt
             and r['usage']['completion_tokens']==completion,'Расхождение прежнего usage')
        need(r.get('phase') in ('fix','counter','revise','oracle','follow') and r.get('state') in ('candidate','rejected','error')
             and re.fullmatch(r'[a-z_0-9]{1,60}',r.get('code','')),'Неверный статус старой задачи')
        obj=None
        if sig:
            obj=read(path/'proposal.json')
            need(digest(obj)==sig==r['proposal_sha256'],'Подмена предложения')
        entries[k]=evidence(r,obj)
    need(set(entries)=={k for k,v in money.items() if v[0]!='released'},'Не хватает старых квитанций')
    return entries


def carry_integrations(root=PREV):
    """Preserve prior merged files, independently verify chain; never update the source."""
    from review import audit, NEXT, MERGES
    if not previous(root):
        return
    closed(root)
    if safe(MERGES).exists():
        need(not audit()['unattributed'],'Прервана интеграция, проверь опись')
        return
    need(read(root/'work/BASE.json')['tree']==digest(index(PRODUCT)),'Другая начальная ревизия')
    old=root/'work/next'
    need(safe(old).is_dir(),'Нет исходного кандидата')
    history=root/'integrations'
    if not safe(history).is_dir():
        need(index(old)==index(PRODUCT),'Изменения без журнала в E30_Next')
        return
    need(not NEXT.exists(),'Уже создана рабочая копия. Автоматически не заменяю.')
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        tmp=Path(folder)
        clone(old,tmp/'next',index(old))
        m=tmp/'integrations'
        m.mkdir()
        for n,b in walk(history,True):
            save(m/n,b,new=True)
        a=audit(next_root=tmp/'next',merge_root=m)
        need(a['match'] and not a['unattributed'],'Неполная цепочка изменений E30_Next')
        (tmp/'next').rename(NEXT)
        m.rename(MERGES)
        save(WORK/'inherited.json',a,new=True)

