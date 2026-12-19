"""Offline contract and scheduler tests. Run after prepare, no live or simulated DeepSeek."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
sys.dont_write_bytecode=True
from review import *
import subprocess, unittest, tomllib,types
from panel import counts
def network_guard(event,args):
    if event in ('socket.connect','socket.getaddrinfo','socket.bind'):raise RuntimeError('No network during self-check')
sys.addaudithook(network_guard)
class Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        need((WORK/'BASE.json').is_file(),'Сначала next.py prepare')
        cls.tmp=tempfile.TemporaryDirectory(dir=ROOT)
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.path=Path(cls.tmp.name)
        cls.info,cls.files=catalog(cls.path/'packets')
        import dispatcher as d
        cls.d=d
    def test_inventory(self):
        self.assertEqual(self.info['tree'],digest(index(PRODUCT)))
        self.assertEqual(len(self.info['approved']),60)
        self.assertTrue(all(k.endswith('.py') and k.startswith(('code/','context/')) for k in self.info['approved']))
    def test_roles(self):
        cfg=tomllib.loads((ROOT/'.codex/config.toml').read_text('utf8'))
        self.assertEqual(cfg['agents']['max_concurrent_threads_per_session'],7)
        self.assertEqual(cfg['model'],'gpt-6.3-astra')
        self.assertEqual(sorted(e for r in ROLES.values() for e in r['workers']),EIDS)
        for k,r in ROLES.items():
            f=tomllib.loads((ROOT/'.codex/agents'/(r['name']+'.toml')).read_text('utf8'))
            self.assertEqual(f['model'],r['model'])
            for e in r['workers']:
                self.assertEqual(JOBS[e]['lead'],k);self.assertNotEqual(JOBS[e]['reviewer'],k)
    def test_all_contracts(self):
        from hybrid_harness.providers.context import ContextPolicy
        from hybrid_harness.contracts import validate
        for e in EIDS:
            for phase in PHASE:
                reason='positive' if phase=='follow' else ('b'*16 if phase=='loop' else '')
                t,k,target=task_for(e,phase,reason)
                s={**t,'schema_version':1,'idempotency_key':k,'test_profile':'review-only'}
                s.pop('independent_review')
                validate('task',s)
                policy=ContextPolicy(allowed=True,allowed_paths=list(self.files[e]),max_bytes=300000)
                packet,fields=policy.packet(t,self.files[e],feedback='Untrusted data, local structural check.\n'+json.dumps({'lines':'A\nB'}))
                self.assertEqual(len(fields),2)
                self.assertLess(len(json.dumps(packet,ensure_ascii=False).encode()),300000)
    def test_no_outside_paths(self):
        from hybrid_harness.errors import HarnessError
        from hybrid_harness.providers.context import ContextPolicy
        t=task_for('E01','fix')[0]
        with self.assertRaises(HarnessError):ContextPolicy(allowed=True,allowed_paths=[view('E01')]).packet(t,self.files['E01'])
        for n in ('../x','x/../y','C:/data','\\file','/abs','sub/.','a//b'):
            with self.assertRaises(Problem):rel(n)
    def test_scheduler(self):
        rows={}
        for expected in ('fix','counter','revise','oracle'):
            item=self.d.next_item('E02',rows,[])
            self.assertEqual(item,(expected,'',0))
            rows[task_for('E02',*item)[1]]={'state':'candidate'}
        self.assertIsNone(self.d.next_item('E02',rows,[]))
        self.assertEqual(self.d.next_item('E02',rows,['evidence']),('follow','evidence',0))
        self.assertEqual(self.d.next_item('E01',rows,[]),('fix','',0))
    def test_single_correction(self):
        rows={'fix-E01':{'state':'error','correctable':True}}
        self.assertEqual(self.d.next_item('E01',rows,[]),('fix','',1))
        rows['fix-E01-format']={'state':'error','correctable':True}
        self.assertEqual(self.d.next_item('E01',rows,[]),('counter','',0))
        rows['counter-E01']={'state':'sending'}
        with self.assertRaises(Problem):self.d.next_item('E01',rows,[])
    def test_harness_30_local_leases(self):
        # A local queue concurrency check only. No sent() call or generated provider response.
        store=self.d.Store(self.path/'local_checks.sqlite3')
        name='offline'
        store.register(name,str(self.path))
        limit=self.info['first_reserve_micros']
        ledger=self.d.Ledger(self.d.TARIFF,self.d.BudgetLimits(limit,limit,limit,'CNY',1,0))
        with store.transaction() as con:ledger.initialize(con)
        jobs=[]
        for e in EIDS:
            t,k,target=task_for(e,'fix')
            run=store.submit(name,{'idempotency_key':k,'tasks':[t]},self.info['tree'],workers=30)
            total=self.info['workers'][e]['initial_bound']
            def hold(c,j):ledger.reserve(c,j,input_tokens_upper=(total-8*t['max_output_tokens'])//2,max_output_tokens=t['max_output_tokens'],model=self.d.MODEL)
            got=store.claim(limit=30,lease_seconds=1200,reserve=hold,eligible=lambda c,x:x['run_id']==run['run_id'])
            self.assertIsNotNone(got)
            jobs.append(got['attempt_id'])
        self.assertEqual(len(set(jobs)),30)
        t,k,_=task_for('E01','counter')
        store.submit(name,{'idempotency_key':k,'tasks':[t]},self.info['tree'],workers=30)
        self.assertIsNone(store.claim(limit=30))
        with store.transaction() as c:self.assertEqual(self.d.money(c),dict(spent=0,reserved=limit,unknown=0))
    def test_accounting_rejects_unpaid(self):
        from unittest.mock import patch as change_path
        db=self.path/'empty'
        db.mkdir()
        store=self.d.Store(db/'next.sqlite3')
        ledger=self.d.Ledger(self.d.TARIFF,self.d.BudgetLimits(1,1,1,'CNY',1,0))
        with store.transaction() as con:ledger.initialize(con)
        with change_path('review.STATE',db):
            with self.assertRaises(Problem):accounting_proof({'attempt':'x','task_id':'y','hh_run':'z'},'0'*64,'0'*64)
    def test_local_harness_reserve_limit(self):
        from hybrid_harness.errors import HarnessError
        s=self.d.Store(self.path/'bounds.sqlite3')
        s.register('test',str(self.path))
        led=self.d.Ledger(self.d.TARIFF,self.d.BudgetLimits(1,1,1,'CNY',1,0))
        with s.transaction() as c:led.initialize(c)
        t,k,_=task_for('E02','oracle')
        s.submit('test',{'idempotency_key':k,'tasks':[t]},self.info['tree'],workers=30)
        def reserve(c,j):led.reserve(c,j,input_tokens_upper=100,max_output_tokens=8192,model=self.d.MODEL)
        self.assertIsNone(s.claim(limit=30,reserve=reserve))
        with s.transaction() as c:self.assertEqual(sum(self.d.money(c).values()),0)
    def test_structural_rules(self):
        root=self.path/'parse'
        e='E06';key=view(e)
        s='def original(x):\n    return x\n'
        save(root/JOBS[e]['target'],s)
        obj=dict(outcome='proposed',changes=[dict(operation='create',path=testname(e,'fix'),content='class T:\n    def test_case(self): assert 1\n'),dict(operation='replace',path=key,base_sha256=sha(s.encode()),old='return x',new='return x + 1')])
        self.assertEqual(len(changes(e,'fix',obj,{key:s},root)),2)
        for key2,bad in [('path','../x'),('old','missing'),('new','return !'),('base_sha256','0'*64)]:
            p=json.loads(json.dumps(obj));p['changes'][1][key2]=bad
            with self.assertRaises(Problem):changes(e,'fix',p,{key:s},root)
        self.assertEqual((root/JOBS[e]['target']).read_bytes(),s.encode())
    def test_ledger_math(self):
        x={str(i):dict(sent_ns=i*1000000000,end_ns=(i+2)*1000000000,http=200,usage={'n':1}) for i in range(30)}
        self.assertEqual(counts(x)['peak_200_usage'],2)
        for r in x.values():r.update(sent_ns=1,end_ns=2000000001)
        self.assertEqual(counts(x)['seconds_30_success'],2)
        x['0'].pop('usage')
        self.assertEqual(counts(x)['peak_200_usage'],29)
        self.assertEqual(counts(x)['peak_http'],30)
    def test_exclusions(self):
        p=self.path/'excludes';save(p/'ok.py','a=1');save(p/'.env.example','excluded');save(p/'foo.key','excluded');save(p/'.git/index','excluded');save(p/'token.txt','Bearer '+'x'*20)
        self.assertEqual(dict(walk(p,True)),{'ok.py':b'a=1'})
    def test_reconciliation(self):
        p=self.path/'rec';w=p/'runs/R01';rows={}
        for e in ('E01','E02','E03'):
            proposal=dict(id=e,wave='R01',request=e,base='base',structural_ok=e!='E02')
            sig=digest(proposal);save(w/e/'PROPOSAL.json',proposal)
            rows[e]=dict(state='review_pending' if e!='E02' else 'structural_reject',receipt=sig,request_sha256=e)
            if e=='E03':save(w/e/'DECISION.json',dict(receipt=sig,verdict='escalate'))
        save(w/'WIRE.json',dict(rows=rows,base='base'))
        self.assertEqual(reconcile(p)['counts'],dict(proposals=3,decisions=1,REVIEW=1,REJECT_UNDECIDED=1,DECIDED=1))
        save(w/'E01/PROPOSAL.json',{})
        self.assertEqual(reconcile(p)['counts']['INTEGRITY'],1)
    def test_actual_stdio(self):
        req=[{'jsonrpc':'2.0','id':i,'method':m,'params':p} for i,(m,p) in enumerate([('initialize',{'protocolVersion':'2025-11-25'}),('tools/list',{}),('tools/call',{'name':'next_status'}),('tools/call',{'name':'next_candidates','arguments':{'lead':'S01'}}),('tools/call',{'name':'start'})])]
        inp='\n'.join(json.dumps(x) for x in req)+'\n'
        r=subprocess.run([sys.executable,'-I','-S','-B','-X','utf8','e30_mcp.py'],input=inp.encode(),capture_output=True,timeout=18,check=True,cwd=ROOT)
        a=[json.loads(line)['result'] for line in r.stdout.splitlines()]
        self.assertEqual(len(a[1]['tools']),3)
        self.assertFalse(a[2]['isError'] or a[3]['isError']);self.assertTrue(a[4]['isError'])
if __name__=='__main__':unittest.main(verbosity=2)
