"""Offline checks for the included bootstrap. Standalone, no model credentials or network."""
from __future__ import annotations
import concurrent.futures as futures
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SRC=Path(__file__).resolve().parent
sys.path.append(str(SRC))
import bridge as b
import relay_provider as api

class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        old=b.ROOT,b.DATA
        def restore(): b.ROOT,b.DATA=old
        self.addCleanup(restore)
        b.ROOT=Path(self.temp.name).resolve()
        b.DATA=b.ROOT/'data'
        (b.ROOT/'monitor.tpl').write_bytes((SRC/'monitor.tpl').read_bytes())
        self.run_id=b.start_run('mock',30,50,1)

    def send(self,n=1):
        return b.call('submit_batch',dict(session=self.run_id,wave='W01',
          tasks=[dict(key=f'A{i}',goal='Write a small example') for i in range(n)]))['ids']

    def test_limit_and_barrier(self):
        ids=self.send(30)
        self.assertEqual(ids,self.send(30))
        jobs=b.claim(self.run_id,30)
        self.assertEqual(len(jobs),30)
        barrier=threading.Barrier(30,timeout=12)
        def work(t,key):
            barrier.wait()
            return api.mock(t)
        with futures.ThreadPoolExecutor(30) as p:
            fs=[p.submit(b.worker,self.run_id,t,None,work) for t in jobs]
            for f in fs:f.result()
        r=b.call("status",{})
        self.assertEqual((r["used"],r["peak"],r["counts"]["review"]),(30,30,30))

    def test_revision(self):
        self.send()
        for i in range(3):
            t=b.claim(self.run_id,1)[0]
            b.worker(self.run_id,t,None,api.mock)
            obj=b.call("results",dict(ids=[t['id']]))[0]
            review=dict(id=t['id'],sha256=obj['sha256'],verdict='revise',note="Fix boundaries")
            with self.assertRaises(b.Denied):b.call("review",dict(review,sha256="0"))
            if i<2:
                self.assertEqual(b.call("review",review),b.call("review",review))
            else:
                with self.assertRaises(b.Denied): b.call("review",review)
                self.assertEqual(b.call("review",dict(review,verdict='approve'))['state'],'approved')

    def test_abort(self):
        self.send()
        t=b.claim(self.run_id,1)[0]
        b.call('cancel_task',dict(id=t['id']))
        b.worker(self.run_id,t,None,lambda *_: self.fail('unexpected invocation'))
        self.assertEqual(b.call('results',dict(ids=[t['id']]))[0]['state'],'cancelled')
        b.finish(self.run_id,'stop')
        b.start_run('mock',2,5,1)
        with self.assertRaises(b.Denied):self.send()

    def test_crash_and_no_resend(self):
        self.send(2)
        b.claim(self.run_id,1)
        with b.tx() as s:s['info']['touched']-=30000
        other=b.start_run('mock',1,5,1)
        self.assertEqual(b.claim(other,1),[])
        self.assertEqual(len(b.call('results',dict(ids=['T0001','T0002']))),2)
        self.assertEqual(b.call('results',dict(ids=['T0001']))[0]['state'],'blocked')

    def test_policy_and_display(self):
        marker='sk-'+'K'*30
        for bad in (marker,'/home/admin/data','user@example.org','https://example.org','D:\\secrets'):
            with self.assertRaises(b.Denied):
                b.call('submit_batch',dict(session=self.run_id,wave='x',tasks=[dict(key='a',goal='a'),dict(key='b',goal=bad)]))
        self.assertEqual(b.call('status',{})['counts']['queued'],0)
        b.call('mark',dict(role='hh_mcp',wave='W01',state='done',note='</script><img src=x>'))
        html=(b.ROOT/'MONITOR.html').read_text(encoding="utf-8")
        self.assertNotIn(marker,html)
        self.assertNotIn('</script><img',html)
        self.assertEqual(html.count('</script>'),1)

    def test_provider_without_network(self):
        self.send()
        task=b.claim(self.run_id,1)[0]
        secret='FAKE_TEST_CREDENTIAL_X'
        with patch.object(api.http.client,'HTTPSConnection') as conn:
            reply=conn.return_value.getresponse.return_value
            reply.status=200
            reply.read.return_value=json.dumps({
                'model':api.MODEL,'usage':{'prompt_tokens':100,'completion_tokens':20,'prompt_cache_hit_tokens':50},
                'choices':[{'finish_reason':'stop','message':{'content':json.dumps(
                         {'summary':'Synthetic content','proposal':'Tests only'})}}]}).encode()
            value=api.ask(task,secret)
            self.assertEqual(value['micro'],262)
            self.assertEqual(conn.call_args.args[0],'api.deepseek.com')
            call=conn.return_value.request.call_args
            self.assertEqual(call.args,('POST','/chat/completions'))
            self.assertNotIn(secret.encode(),call.kwargs['body'])
            self.assertEqual(call.kwargs['headers']['Authorization'],'Bearer '+secret)
            reply.status=429
            with self.assertRaisesRegex(b.Denied,"HTTP 429"):api.ask(task,secret)
            self.assertEqual(conn.return_value.request.call_count,2)

    def test_bounded_claim_and_duplicate(self):
        self.send(3)
        with b.tx() as s:s['info']['limit']=2
        jobs=b.claim(self.run_id,9)
        self.assertEqual(len(jobs),2)
        self.assertEqual(b.claim(self.run_id,9),[])
        with self.assertRaises(b.Denied):
            b.call('submit_batch',dict(session=self.run_id,wave='X',tasks=[dict(key='A0',goal='new task')]))

if __name__=='__main__':unittest.main(verbosity=2)
