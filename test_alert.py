import unittest,tempfile
from pathlib import Path
from types import SimpleNamespace
import requests
import alert
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name); self.l={'messages':{},'issues':{}}
    def tearDown(self): self.tmp.cleanup()
    def obs(self,v): alert.observe('EU',lambda:{'a':{'mrl':v}},self.l,self.root)
    def test_baseline_change_reversal(self):
        self.obs('1'); self.assertEqual(len(self.l['messages']),0)
        self.obs('2'); self.obs('2'); self.obs('1'); self.obs('2'); self.assertEqual(len(self.l['messages']),3)
    def test_failure_retains(self):
        self.obs('1'); p=self.root/'EU.json.gz'; old=p.read_bytes()
        for _ in range(2): alert.observe('EU',lambda:{},self.l,self.root)
        self.assertEqual(p.read_bytes(),old); self.assertEqual(len(self.l['messages']),1)
    def test_delivery(self):
        self.obs('1'); self.obs('2'); calls=[]
        def post(*a,**k): calls.append(1); return SimpleNamespace(status_code=200)
        for _ in range(2): alert.deliver(self.l,lambda:None,post,'https://example.org')
        self.assertEqual(len(calls),1)
    def test_timeout(self):
        self.obs('1'); self.obs('2')
        def post(*a,**k): raise requests.Timeout()
        self.assertEqual(alert.deliver(self.l,lambda:None,post,'https://example.org')['uncertain'],1)
    def test_rate_limit(self):
        self.obs('1'); self.obs('2')
        self.assertEqual(alert.deliver(self.l,lambda:None,lambda *a,**k:SimpleNamespace(status_code=429),'https://example.org')['pending'],1)
    def test_checkpoint_failure(self):
        self.obs('1'); self.obs('2')
        def fail(): raise RuntimeError('git failed')
        with self.assertRaises(RuntimeError): alert.deliver(self.l,fail,lambda *a,**k:self.fail('sent without checkpoint'),'https://example.org')
    def test_eu_group(self):
        r=dict(pesticide_residue_id=1,product_code='001',pesticide_residue_name='Example',product_name='Rice',mrl_value='0.10',applicability=1,applicability_text='Applicable')
        g,c=alert.eu.group_eu([r,r]); self.assertEqual(next(iter(g.values()))['mrl'],'0.1'); self.assertEqual(c['duplicate_rows'],1)
if __name__=='__main__': unittest.main()
