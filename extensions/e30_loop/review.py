"""Local-only candidate assembly. Never execute a proposed change, test or received command."""
from jobs import *
TRIAL=ROOT/'trials'
NEXT=WORK/'next'
MERGES=ROOT/'integrations'
def init_next():
    current=read(WORK/'BASE.json')
    if not NEXT.exists():
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            idx=index(PRODUCT)
            need(current['tree']==digest(idx),'Изменена базовая копия')
            tmpnext=Path(tmp)/'next';clone(PRODUCT,tmpnext,idx);tmpnext.rename(NEXT)
    return current
def jobid(name):
    from rolling import TICKET
    need(TICKET.fullmatch(name) or re.fullmatch(r'(?:(?:fix|counter|revise|oracle)-E[0-9]{2}|follow-E[0-9]{2}-[a-z]+)(?:-format)?',name) or name in {'old-'+p.replace('/','-') for p in IMPORTANT},'Имя кандидата')
    return name
def approved():
    r=read(STATE/'approved/preview.json')
    need(digest({k:v for k,v in r.items() if k!='token'})==r['token'],'Несовпадение описи')
    need(r['tree']==read(WORK/'BASE.json')['tree'] and r['kit']==verify(),'Другая ревизия')
    return r
def accounting_proof(r,sig,base):
    # No migration, HTTP or credential lookup. Only check this new campaign's counters.
    import sqlite3
    db=safe(STATE/'next.sqlite3')
    need(db.is_file(),'Отсутствует реестр нового этапа')
    query='''SELECT u.state,u.model,u.prompt_tokens,u.completion_tokens,a.patch_sha256,t.task_key,
             g.provider,g.base_commit,a.sent_at,a.response_at
             FROM provider_costs u JOIN attempts a ON a.attempt_id=u.attempt_id
             JOIN tasks t ON t.task_id=a.task_id JOIN runs g ON g.run_id=t.run_id
             WHERE u.attempt_id=? AND t.task_id=? AND g.run_id=? AND g.project_id='cadence-next' '''
    with contextlib.closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=8)) as c:
        row=c.execute(query,(r['attempt'],r['task_id'],r['hh_run'])).fetchone()
    need(row and row[0] in ('settled','reconciled') and row[1:8]==('deepseek-flash',r['usage']['prompt_tokens'],r['usage']['completion_tokens'],sig,r['id'],'deepseek',base) and row[8] and row[9],'Расхождение квитанции и учёта')
def proposal(name):
    jobid(name)
    d=safe(RUN/name);r=read(d/'receipt.json')
    token=approved()
    need(r['state']=='candidate' and r['id']==name and r['token']==token['token'] and r.get('usage') and r.get('http')==200 and r.get('sent_ns') and r.get('end_ns'),'Нет подтверждённой квитанции')
    e=r['e'];phase=r['phase']
    need(task_for(e,phase,r['reason'],int(name.endswith('-format')))[1]==name,'Несовпадение задания')
    p=read(d/'proposal.json')
    need(digest(p)==r['proposal_sha256'],'Изменён ответ')
    accounting_proof(r,digest(p),token['tree'])
    src={}
    for virtual in (view(e),other(e)):
        excerpt=STATE/'approved'/virtual
        need(hashfile(excerpt)==token['approved'][virtual],'Изменён фрагмент')
        src[virtual]=excerpt.read_bytes().decode('utf-8')
    if phase=='loop':
        from rolling import make_task
        ticket=read(d/'assignment.json')
        fields={key:ticket[key] for key in ('kind','scenario','expected')}
        vendor()
        need(ticket==make_task(ticket['parent'],ticket['anchor'],e,fields) and ticket['id']==name
             and digest(ticket)==r.get('plan_sha256'),'Подмена задания')
        need(ticket['kind'] not in ('oracle','boundary','mutation') or len(p['changes'])==1,'Только тест')
    changes(e,phase,p,src,PRODUCT,r['reason'])
    return r,p,src
def material(name):
    if name.startswith('old-'):
        pair=name[4:].replace('-','/');s=pair[-3:]
        d=read(WORK/'recovery.json')[pair]
        need(d['state']=='READY','Проверь READY.json')
        inv=read(FROZEN/'inventory.json')['files'];parts={}
        for n,(old,new) in d['changes'].items():
            rel(n)
            need(new and (n in ROLES[s]['files'] or (not old and re.fullmatch('tests/test_rc2_'+s.lower()+'(?:_[a-z0-9_]+)?\\.py',n))),'Вне области старого патча '+n)
            f=NEXT/n
            current=hashfile(f) if safe(f).exists() else None
            if current==new:continue
            need(old==current,'Пересечение старых правок '+n)
            ref='leads/'+pair+'/tree/'+n;b=safe(HIST/ref).read_bytes()
            need(new==sha(b)==inv.get(ref),'Не совпадает копия')
            ast.parse(b);parts[n]=b
        return parts,s,SIDS[(SIDS.index(s)+1)%7],digest(d),'legacy'
    r,p,src=proposal(name);e=r['e']
    parts=changes(e,r['phase'],p,src,NEXT,r['reason'])
    for n,b in parts.items():
        if n.startswith('tests/'):need(not safe(NEXT/n).exists(),'Тест уже есть, конфликт версий')
    return parts,JOBS[e]['lead'],JOBS[e]['reviewer'],r['proposal_sha256'],'deepseek'
def stage(name):
    jobid(name);d=TRIAL/name
    need(read(WORK/'BASE.json')['match'],'Сверь исходную ревизию, при расхождении действует HOLD')
    need(not safe(d).exists(),'Уже существует. Не перезаписываю пробу.')
    base=index(NEXT);parts,a,b,receipt,author=material(name)
    need(parts,'Всё уже перенесено или нет изменений')
    final={**base,**{n:sha(v) for n,v in parts.items()}}
    for n,v in parts.items():need(not LEAK.search(v),'Чувствительные данные')
    plan=dict(id=name,origin=author,receipt=receipt,base=digest(base),trial=digest(final),lead=a,other=b,changes={n:[base.get(n),final[n]] for n in parts})
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        tmp=Path(folder)/'trial';dest=tmp/'tree';clone(NEXT,dest,base)
        for n,v in parts.items():save(dest/n,v)
        need(digest(index(dest))==plan['trial'],'Расхождение готовой пробы')
        save(tmp/'review.diff',patch(NEXT,parts))
        save(tmp/'plan.json',plan)
        d.parent.mkdir(parents=True,exist_ok=True)
        tmp.rename(d)
    return {'plan_sha256':digest(plan),**plan}
def audit(next_root=NEXT,merge_root=MERGES):
    b=read(WORK/'BASE.json');base=index(PRODUCT)
    need(digest(base)==b['tree'],'Изменена исходная копия')
    count=Counter();seen=set();chain=[]
    if merge_root.is_dir():
        for d in sorted(merge_root.glob('M*')):
            need(safe(d/'done.json').is_file(),'Не завершена интеграция '+d.name+'. Не повторять автоматически.')
            rec=read(d/'done.json');name=jobid(rec['id'])
            need(name not in seen,'Повтор')
            seen.add(name)
            plan=read(d/'plan.json')
            need(plan['id']==name and rec['plan']==digest(plan) and rec['before']==digest(base),'Менялась опись')
            for n,(old,new) in plan['changes'].items():
                need(base.get(n)==old and hashfile(d/'files'/rel(n))==new,'Расхождение истории')
                base[n]=new
            need(digest(base)==rec['after'],'Неверная цепочка')
            for s in (plan['lead'],plan['other']):
                need(s in SIDS and hashfile(d/(s+'.md'))==rec['reviews'][s],'Расхождение заключения')
            count[plan['origin']]+=1
            if plan['origin']=='deepseek' and any(not n.startswith('tests/') for n in plan['changes']):count['ds_code']+=1
            chain.append(rec)
    current=index(next_root)
    diff=[n for n in set(base)|set(current) if current.get(n)!=base.get(n)]
    return dict(base=b['tree'],match=b['match'],tree=digest(current),unattributed=sorted(diff),counts=dict(count),merges=len(chain),chain_sha256=digest(chain))
def promote(name,token):
    d=safe(TRIAL/jobid(name));plan=read(d/'plan.json')
    need(plan['id']==name and digest(plan)==token,'Сверь хеш плана')
    a=audit();need(a['match'] and not a['unattributed'],'Есть незарегистрированные изменения')
    need(digest(index(d/'tree'))==plan['trial'],'Код пробы менялся. Проверь артефакты после тестов.')
    parts,lead,other,receipt,author=material(name)
    need((lead,other,receipt,author)==(plan['lead'],plan['other'],plan['receipt'],plan['origin']) and lead!=other,'Подмена ролей или квитанции')
    current=index(NEXT)
    need({n:[current.get(n),sha(v)] for n,v in parts.items()}==plan['changes'],'Конфликт. Перепроверь изменения на текущей ревизии.')
    reviews={}
    for s in (lead,other):
        report=safe(d/(s+'.md')).read_bytes()
        need(len(report)>180 and token.encode() in report and b'RESULT=PASS' in report and not LEAK.search(report),'Нужно заключение '+s+'.md с хешем, командой, результатом и RESULT=PASS')
        reviews[s]=report
    need(len(set(reviews.values()))==2,'Отчёты совпадают')
    sub=MERGES/('M%05d'%(a['merges']+1));safe(sub).mkdir(parents=True)
    save(sub/'plan.json',plan,new=True)
    for s,v in reviews.items():save(sub/(s+'.md'),v,new=True)
    for n,v in parts.items():
        save(sub/'files'/n,v,new=True)
        if current.get(n):save(sub/'backup'/n,safe(NEXT/n).read_bytes(),new=True)
    need(index(NEXT)==current,'Во время проверки изменялось дерево')
    for n,v in parts.items():save(NEXT/n,v)
    new=digest({**current,**{n:sha(v) for n,v in parts.items()}})
    need(digest(index(NEXT))==new,'Неполная интеграция. Смотри backup.')
    done=dict(id=name,plan=token,before=a['tree'],after=new,reviews={s:sha(v) for s,v in reviews.items()},at=now(),requires_full_regression=True,parallel_changes=a['tree']!=plan['base'])
    save(sub/'done.json',done,new=True)
    return done
def feedback(name,reason):
    need(reason in REASONS,'Допустимые коды '+', '.join(REASONS))
    r,_,_=proposal(name);e=r['e']
    live=read(STATE/'RUN.json')
    need(not STOP.exists() and live['status'] in ('RUNNING','PLANNING','WAIT_FEEDBACK','PLANNER_BACKOFF') and time.time()-live['ts']<30 and time.time()<read(STATE/'limit.json')['deadline'],'Нет активного согласованного сеанса')
    d=STATE/'feedback'/f'{e}-{reason}.json'
    save(d,dict(parent=name,reason=reason,receipt=r['proposal_sha256'],at=now()),new=True)
    return dict(queued=e,reason=reason)
def status():
    value=get(STATE/'RUN.json')
    if not value:return dict(status='OFFLINE',paid_driver_started=False)
    return {**{k:v for k,v in value.items() if k!='rows'},'age_s':round(time.time()-value['ts']),'new_stop':STOP.exists()}
def listing():
    lst=[]
    for f in sorted(safe(RUN).glob('*/receipt.json')):
        r=read(f)
        if r['state']=='candidate':
            lst.append({k:r.get(k) for k in ('id','lead','code_patch','proposal_sha256')})
    return lst
def export():
    result=audit();proof=source_check()
    need(proof['old_unchanged'] and result['match'] and not result['unattributed'],'HOLD, проверь сохранность и происхождение изменений')
    final=ROOT/'deliverables'
    files={}
    for n in ('HANDOFF_NEXT.md','RC2_REVIEW_NEXT.md','MORNING_NEXT.md','GATES.json'):
        p=safe(final/n)
        need(p.is_file() and result['tree'].encode() in p.read_bytes(),'Укажи новый хеш в '+n)
        files[n]=p.read_bytes()
    gates=read(final/'GATES.json')
    need(gates.get('tree')==result['tree'] and gates.get('verdict') in ('HOLD','REVIEW') and set(gates.get('checks',{}))==set(read(ROOT/'gates.json')),'Заполни все проверки, включая BLOCKED')
    for k,row in gates['checks'].items():
        need(row['status'] in ('PASS','FAIL','BLOCKED','NOT_RUN','PARTIAL') and row.get('evidence'),'Состояние и обоснование '+k)
    files['PLANNING.json']=raw(status().get('planner',{}))
    files['AUDIT.json']=raw(result);files['RECONCILE.json']=raw(read(WORK/'receipts.json')['counts'])
    files['SESSION.json']=raw(status())
    for d in sorted(MERGES.glob('M*')):
        for p in [d/'plan.json',d/'done.json',*d.glob('*.md')]:files[d.name+'/'+p.name]=safe(p).read_bytes()
        for n in read(d/'plan.json')['changes']:files['changed/'+rel(n)]=safe(NEXT/n).read_bytes()
    need(not any(LEAK.search(v) for v in files.values()),'Исключи чувствительные данные')
    files['SHA256SUMS.json']=raw({n:sha(v) for n,v in files.items()})
    out=safe(final/'RC2_REVIEW_NEXT.zip')
    with zipfile.ZipFile(out,'x',zipfile.ZIP_DEFLATED) as z:
        for n,b in files.items():z.writestr(n,b)
    with zipfile.ZipFile(out) as z:need(all(z.read(n)==v for n,v in files.items()),'Ошибка сверки')
    return dict(archive=out.name,sha256=hashfile(out),files=len(files),tree=result['tree'])

