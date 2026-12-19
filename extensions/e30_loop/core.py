"""Independent continuation. No import or execution from the old working directory."""
from pathlib import Path
import contextlib, datetime as dt, json, os, re, sys, stat, time, hashlib, zipfile, shutil, tempfile, platform
from collections import Counter
ROOT=Path(__file__).resolve().parent
OLD=ROOT.parent/'Cadence_E30'
STATE=ROOT/'state'
FROZEN=ROOT/'archive'
WORK=ROOT/'work'
HIST=WORK/'history'
PRODUCT=WORK/'product'
RUN=ROOT/'runs'
STOP=ROOT/'STOP.txt'
ZONE=dt.timezone(dt.timedelta(hours=3))
EXPECTED=(ROOT/'BASELINE.sha256').read_text('ascii').strip()
EIDS=[f'E{i:02}' for i in range(1,31)]
SIDS=[f'S{i:02}' for i in range(1,8)]
class Problem(Exception): pass
def need(test,msg):
    if not test:raise Problem(msg)
def now():return dt.datetime.now(ZONE).isoformat(timespec='seconds')
def expiry():
    n=dt.datetime.now(ZONE)
    t=n.replace(hour=8,minute=0,second=0,microsecond=0)
    return (t if t>n else t+dt.timedelta(days=1)).timestamp()
def safe(p):
    p=Path(os.path.abspath(p))
    for base in [*reversed(p.parents),p]:
        try:s=base.lstat()
        except FileNotFoundError:continue
        need(not (stat.S_ISLNK(s.st_mode) or getattr(s,'st_file_attributes',0)&0x400),'Ссылка или junction вне допуска')
    return p
def rel(n):
    need(isinstance(n,str) and n and not any(k in n for k in ('\\',':','\x00')) and not any(x in ('.','..','') or x.endswith((' ','.')) for x in n.split('/')),'Путь вне допуска')
    return n
def sha(data):return hashlib.sha256(data).hexdigest()
def digest(x):return sha(json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
def hashfile(p):
    with safe(p).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def read(p):return json.loads(safe(p).read_bytes())
def get(p,default=None):return read(p) if safe(p).is_file() else ({} if default is None else default)
def raw(x):
    if isinstance(x,bytes):return x
    if isinstance(x,str):return x.encode()
    return (json.dumps(x,indent=2,sort_keys=True,ensure_ascii=False,allow_nan=False)+'\n').encode()
def save(p,x,*,new=False):
    p=safe(p); p.parent.mkdir(parents=True,exist_ok=True)
    data=raw(x)
    if new:
        with p.open('xb') as f:f.write(data)
        return
    with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as t:t.write(data)
    try:
        for i in range(10):
            try:os.replace(t.name,p);break
            except PermissionError:
                if i==9:raise
                time.sleep(.04)
    finally:Path(t.name).unlink(missing_ok=True)
@contextlib.contextmanager
def lock(name):
    safe(STATE).mkdir(exist_ok=True)
    with safe(STATE/(name+'.lck')).open('a+b') as f:
        if not f.tell():f.write(b'0');f.flush()
        f.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:raise Problem('Уже работает '+name+'. Второй процесс не запущен.') from None
        yield
def verify():
    m=read(ROOT/'KIT.json')
    for n,h in m.items():
        need(hashfile(ROOT/rel(n))==h,'Менялся файл комплекта '+n)
    return digest(m)
def vendor():
    ver='cp%d%d'%sys.version_info[:2]
    need(ver in ('cp312','cp313') and sys.platform in ('win32','linux') and sys.maxsize>2**32 and platform.machine().lower() in ('amd64','x86_64') and getattr(sys,'_is_gil_enabled',lambda:True)(),'Нужен обычный CPython 3.12 или 3.13 x64')
    arch='win_amd64' if os.name=='nt' else 'manylinux'
    target=safe(STATE/('libs-'+ver))
    if str(target) in sys.path:return
    with lock('libs'):
        expected=set()
        inv=read(ROOT/'vendor/hashes.json')
        wanted={n:h for n,h in inv.items() if n.endswith('-none-any.whl') or (ver+'-'+ver+'-' in n and arch in n)}
        need(len(wanted)==13,'Состав колёс')
        with tempfile.TemporaryDirectory(dir=STATE) as folder:
            new=Path(folder)/'libs'
            for n,h in wanted.items():
                wheel=ROOT/'vendor'/rel(n)
                need(hashfile(wheel)==h,'Повреждён wheel')
                with zipfile.ZipFile(wheel) as z:
                    for m in z.infolist():
                        if m.is_dir():continue
                        name=rel(m.filename)
                        need(name not in expected,'Конфликт файлов')
                        expected.add(name)
                        data=z.read(m)
                        if target.exists():need(safe(target/name).read_bytes()==data,'Изменены библиотеки')
                        else:save(new/name,data,new=True)
            if not target.exists():new.rename(target)
            need({x.relative_to(target).as_posix() for x in target.rglob('*') if safe(x).is_file()}==expected,'Другие библиотеки')
    sys.path.insert(0,str(target));sys.dont_write_bytecode=True
    import hybrid_harness as hh
    need(hh.__version__=='0.1.4rc1' and Path(hh.__file__).is_relative_to(target),'Неверный Hybrid Harness')

PRIVATE=re.compile(r'(?i)^(?:\.env.*|\.netrc|\.npmrc|\.pypirc|\.mcp\.json|auth(?:\..*)?|.*(?:credential|secret|password|api[_-]?key|access[_-]?token|bearer|private[_-]?key|id_rsa|id_ed25519).*|.*\.(?:key|pem|kdbx|pfx|p12|dpapi|jks))$')
LEAK=re.compile(rb'(?i)(?:\b(?:sk|ghp|gho|github_pat|xox[baprs])[-_][a-z0-9_-]{12,}|\bAKIA[A-Z0-9]{16}\b|-----BEGIN [\w ]*PRIVATE KEY-----|\bbearer\s+[a-z0-9._~-]{12,}|(?:api[_-]?key|password|access[_-]?token|secret)["\x27]?\s*[:=]\s*["\x27]?[a-zA-Z0-9._-]{12,})')
SKIP={'.git','.svn','.venv','.ssh','.aws','.pytest_cache','.mypy_cache','.ruff_cache','__pycache__','node_modules','.codex-home'}
def walk(root,archive=False,skip=None):
    def fail(e):raise e
    for d,dirs,names in os.walk(safe(root),onerror=fail,followlinks=False):
        for name in dirs[:]:
            if name.lower() in SKIP or PRIVATE.fullmatch(name) or (Path(d)==root/'.local' and name.startswith('libs-')):
                dirs.remove(name);continue
            safe(Path(d)/name)
        for name in sorted(names):
            p=Path(d)/name;n=rel(p.relative_to(root).as_posix())
            if PRIVATE.fullmatch(name) or p.suffix.lower() in {'.pyc','.pyo','.lck','.zip','.7z','.rar','.tar','.tgz'}:
                if skip is not None:skip['protected_name_or_container']+=1
                continue
            need(safe(p).is_file(),'Необычный тип файла')
            if archive:
                data=p.read_bytes()
                if LEAK.search(data):
                    if skip is not None:skip['sensitive_content']+=1
                    continue
                yield n,data
            else:yield n,p
def indexed(n):
    # File-selection rules of Cadence_E30 trees.index. Directory traversal above rejects links.
    parts=n.split('/');f=parts[-1]
    if any(x.startswith('.') for x in parts) or parts[0]=='reference' or set(parts[:-1])&{'__pycache__','node_modules','reports','runtime','progress','tmp','logs','jobs','build','dist','target','venv'}:return False
    if f.lower() in {'agents.md','agents.override.md','auth.json','credentials.json','config.toml','secrets.json'}:return False
    if n.startswith('work/') and not re.fullmatch('work/rc30/W005/V0[123]/input/(BOM.csv|pstxnet.dat)',n):return False
    if n.startswith('research/') and n!='research/llm/mcp_bridge.py':return False
    return Path(n).suffix.lower() in {'.py','.md','.json','.jsonl','.csv','.dat','.sch','.html','.js','.css','.txt','.svg','.tpl','.toml'}
def index(root):return {n:hashfile(p) for n,p in walk(root) if indexed(n)}
def clone(root,dest,files):
    safe(dest).mkdir(exist_ok=False,parents=True)
    for n,h in files.items():
        data=safe(root/rel(n)).read_bytes()
        need(sha(data)==h,'Изменение во время копирования')
        save(dest/n,data,new=True)
def freeze():
    need(safe(OLD).is_dir() and safe(OLD/'STOP.txt').is_file() and safe(OLD/'project/src').is_dir() and safe(OLD/'runs').is_dir(),'Рядом нужен остановленный Cadence_E30 с STOP.txt, project/src и runs')
    need(not FROZEN.exists(),'Снимок уже существует')
    print('Снимок остановленной Cadence_E30. Чтение и упаковка исходников, журналов и рабочих копий…',flush=True)
    files={}; skipped=Counter()
    with tempfile.TemporaryDirectory(dir=ROOT,prefix='capture-') as tmp:
        a=Path(tmp)/'archive';a.mkdir();zpath=a/'source.zip'
        with zipfile.ZipFile(zpath,'x',zipfile.ZIP_DEFLATED,compresslevel=3,allowZip64=True) as z:
            for n,b in walk(OLD,True,skipped):
                need(n not in files,'Дубликат пути')
                z.writestr(n,b);files[n]=sha(b)
                if len(files)%1000==0:print('В снимке файлов',len(files),flush=True)
        print('Сверяю ZIP и повторно читаю старую папку. Всего файлов',len(files),flush=True)
        with zipfile.ZipFile(zpath) as z:
            need(set(files)==set(z.namelist()) and all(sha(z.read(n))==h for n,h in files.items()),'Неверный снимок')
        need({n:sha(b) for n,b in walk(OLD,True)}==files,'Во время снимка источник изменился')
        source={n[8:]:h for n,h in files.items() if n.startswith('project/') and indexed(n[8:])}
        base=digest(source)
        save(a/'inventory.json',dict(created=now(),files=files,excluded=dict(skipped),tree=base,expected=EXPECTED,match=base==EXPECTED,archive_sha256=hashfile(zpath)),new=True)
        a.rename(FROZEN)
def load_snapshot():
    m=read(FROZEN/'inventory.json')
    need(hashfile(FROZEN/'source.zip')==m['archive_sha256'],'Повреждён снимок')
    return m
DOCS='HANDOFF_STOP.md AGENTS.md HANDOFF.md NIGHT_RU.md RECOVERY.md SESSION_LOG.md RC2_REVIEW.md MORNING.md TO_SHARE_RC2.json VALIDATION_PLAN.md KNOWN_ISSUES.md SUPERVISORS.md TEAM.md ORCHESTRATOR.md roles.json'.split()
IMPORTANT=('R01/S07','R02/S01','R02/S03')
def reconcile(history):
    out={};cnt=Counter()
    for w in sorted((history/'runs').glob('R*')):
        if not re.fullmatch('R[0-9]{2,4}',w.name):continue
        data=get(w/'WIRE.json')
        if data.get('lab'):continue
        rows=data.get('rows',{})
        for e in sorted(set(rows)|{p.name for p in w.iterdir() if p.is_dir() and p.name in EIDS}):
            if e not in EIDS:continue
            r=rows.get(e,{})
            pp=w/e/'PROPOSAL.json';dd=w/e/'DECISION.json'
            if not pp.is_file() and not dd.is_file() and not r.get('receipt'):continue
            p=get(pp);d=get(dd);sig=digest(p) if p else None
            if pp.is_file():cnt['proposals']+=1
            if d.get('verdict') in ('approve','escalate'):cnt['decisions']+=1
            if not sig or r.get('receipt')!=sig or p.get('id')!=e or p.get('wave')!=w.name or p.get('request')!=r.get('request_sha256') or p.get('base')!=data.get('base'):category='INTEGRITY'
            elif dd.is_file():
                category='DECIDED' if d.get('receipt')==sig and d.get('verdict') in ('approve','escalate') else 'INTEGRITY'
            elif r.get('state')=='review_pending' and p.get('structural_ok'):category='REVIEW'
            elif r.get('state')=='structural_reject':category='REJECT_UNDECIDED'
            else:category='OTHER'
            cnt[category]+=1;out[w.name+'/'+e]=dict(category=category,sha256=sig)
    return dict(counts=dict(cnt),items=out)
def prepare():
    if not FROZEN.exists():freeze()
    m=load_snapshot()
    if not WORK.exists():
        print('Восстанавливаю копии, историю и незавершённые работы…',flush=True)
        with tempfile.TemporaryDirectory(dir=ROOT,prefix='load-') as tmp:
            root=Path(tmp)/'work'; hist=root/'history'
            with zipfile.ZipFile(FROZEN/'source.zip') as z:
                for n,h in m['files'].items():
                    rel(n)
                    if n.startswith('project/') and indexed(n[8:]):p=root/'product'/n[8:]
                    elif n in DOCS:p=hist/'docs'/(n+'.txt')
                    elif n.startswith(('runs/','leads/','.local/architect/','.local/integration/','baseline/')) and Path(n).name.lower() not in ('agents.md','agents.override.md') and '.codex' not in n.split('/'):p=hist/n
                    else:continue
                    data=z.read(n);need(sha(data)==h,'Расхождение снимка')
                    save(p,data,new=True)
            need(digest(index(root/'product'))==m['tree'],'Расхождение рабочей копии')
            save(root/'receipts.json',reconcile(hist))
            diffs={}
            for pair in IMPORTANT:
                stage,s=pair.split('/')
                ready=get(hist/'leads'/stage/'READY.json');old=ready.get('files',{})
                place=hist/'leads'/pair
                if not (place/'tree').is_dir():diffs[pair]={'state':'MISSING'};continue
                cur=index(place/'tree')
                ok=bool(old) and digest(old)==ready.get('base')
                diffs[pair]=dict(state='READY' if ok else 'NO_VERIFIED_BASE',result=(place/'RESULT.md').is_file(),changes={n:[old.get(n),cur.get(n)] for n in sorted(set(old)|set(cur)) if old.get(n)!=cur.get(n)} if ok else {})
            save(root/'recovery.json',diffs)
            save(root/'BASE.json',dict(archive=m['archive_sha256'],tree=m['tree'],match=m['match'],missing_docs=[n for n in DOCS if n not in m['files']]))
            root.rename(WORK)
    b=read(WORK/'BASE.json');need(b['archive']==m['archive_sha256'] and b['tree']==m['tree'] and b['match']==(m['tree']==EXPECTED),'Рабочая копия от другой сессии')
    return {**b,'receipts':read(WORK/'receipts.json')['counts'],'copies':{k:v['state'] for k,v in read(WORK/'recovery.json').items()}}
def source_check():
    m=load_snapshot()
    return {**{'archive_sha256':m['archive_sha256'],'initial':m['tree'],'current':digest(index(PRODUCT))},'old_unchanged':{n:sha(b) for n,b in walk(OLD,True)}==m['files'] and (OLD/'STOP.txt').is_file()}

