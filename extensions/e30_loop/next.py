"""Cadence E30 Loop entry point. Default command is read-only status."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
sys.dont_write_bytecode=True
from review import *
import argparse,asyncio
from planner_cli import PlannerError
def local():
    with lock('prepare'):
        result=prepare()
        from carry import carry_integrations
        carry_integrations()
        init_next()
        for d in ('reviews','deliverables'):safe(ROOT/d).mkdir(exist_ok=True)
        return result
def main(argv):
    a=argparse.ArgumentParser(description='Cadence E30 Loop')
    sub=a.add_subparsers(dest='command')
    for cmd in ('doctor','update','prepare','preview','start','status','list','audit','check-source','export','stop','verify'):sub.add_parser(cmd)
    for cmd in ('stage','promote','feedback'):
        p=sub.add_parser(cmd);p.add_argument('name')
        if cmd=='promote':p.add_argument('plan_sha256')
        if cmd=='feedback':p.add_argument('reason',choices=list(REASONS))
    args=a.parse_args(argv);c=args.command
    if c=='stop':
        if not STOP.exists():save(STOP,now()+'\n',new=True)
        return {'stop':'Сигнал только для E30_Loop. Уже отправленные запросы могут завершиться и тарифицироваться.'}
    if c in ('status',None):return status()
    if c=='list':return listing()
    kit=verify()
    if c in ('doctor','update'):
        import planner_cli
        vendor()
        import hybrid_harness
        from hybrid_harness import service
        import tomllib
        need(hybrid_harness.__version__=='0.1.4rc1' and Path(service.__file__).resolve().is_relative_to(STATE),
             'Неверная версия или каталог установки Harness')
        config=tomllib.loads((ROOT/'.codex/config.toml').read_text('utf8'))
        need(config['agents']['max_concurrent_threads_per_session']==7 and
             [e for e in sorted(k for s in ROLES.values() for k in s['workers'])]==EIDS,
             'Неверная карта ролей')
        need(re.fullmatch('[a-f0-9]{64}',EXPECTED),'Нет проверяемой ревизии')
        planner_cli.preflight()
        return dict(version=hybrid_harness.__version__,installed_in=Path(service.__file__).relative_to(ROOT).parts[:2],
                    cli='available',planner=planner_cli.MODEL,parallel_planners=planner_cli.PLANNERS,
                    analysis_batch=planner_cli.BATCH,ready_target=planner_cli.PREFETCH,mode='rolling',
                    max_deepseek=len(EIDS),supervisors=len(ROLES),deadline='08:00 МСК',paid_requests=0)
    if c=='verify':return {'kit':kit}
    if c in ('prepare','preview','start'):
        base=local();print(json.dumps(base,ensure_ascii=False,indent=2),flush=True)
        if c=='prepare':return
        if c=='start':
            need(base['match'] and base['tree']==EXPECTED and digest(index(PRODUCT))==EXPECTED,'HOLD. Хеш дерева отличается от HANDOFF_STOP. Старая папка сохранена. Запросов нет.')
            need(not STOP.exists(),'STOP.txt новой сессии установлен')
            need(source_check()['old_unchanged'],'Исходный каталог менялся после создания снимка. Платный старт заблокирован.')
        with lock('dispatcher'):
            print('Формирую 30 пакетов. Сетевых вызовов на этом шаге нет.',flush=True)
            report,files=catalog(STATE/'approved')
            from carry import transfer
            seeds=transfer(report)
            if seeds:save(STATE/'approved'/'carried.json',seeds)
            msg=dict(carried=len(seeds),e_workers=len(files),preview=report['token'],first_reserve_cny=report['first_reserve_micros']/1e6)
            if c=='preview':return msg
            from dispatcher import live
            print(msg,flush=True)
            return asyncio.run(live(report,files,seeds))
    if c=='feedback':return feedback(args.name,args.reason)
    if c=='check-source':
        need(safe(OLD).is_dir(),'Нет исходной папки')
        return source_check()
    with lock('integration'):
        if c=='stage':return stage(args.name)
        if c=='promote':return promote(args.name,args.plan_sha256)
        if c=='audit':return audit()
        if c=='export':return export()
if __name__=='__main__':
    try:
        result=main(sys.argv[1:])
        if result is not None:print(json.dumps(result,ensure_ascii=False,indent=2))
    except PlannerError as ex:
        sys.exit(str(ex)+' · Проверь codex exec --help и codex login status. См. README_RU.md.')
    except Problem as ex:sys.exit(str(ex))
    except KeyboardInterrupt:sys.exit('Прервано. Проверь резерв и незавершённые запросы. Не перезапускай вслепую.')
    except Exception as ex:
        code=getattr(ex,'code','')
        print('Остановка',type(ex).__name__,code if re.fullmatch('[a-zA-Z0-9_]{1,60}',str(code)) else '',file=sys.stderr)
        if isinstance(ex,OSError) and ex.filename:
            try:print('Путь',Path(ex.filename).relative_to(ROOT),file=sys.stderr)
            except ValueError:pass
        sys.exit(1)
