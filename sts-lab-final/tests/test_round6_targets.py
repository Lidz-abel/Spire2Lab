import copy
import importlib.util
import json
from pathlib import Path
import random
import unittest
import numpy as np

path=Path(__file__).resolve().parents[1]/'patches/round6/target_audit.py'
spec=importlib.util.spec_from_file_location('target_audit',path);mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)


class Targets(unittest.TestCase):
    def test_only_selected_indices_and_groups(self):
        y=np.array([-99.,-3.,1.,9.,100.]);m=np.array([0,0,1,1,0]);mac=np.array([0,0,1,0,0],bool)
        r=mod.summarize_targets(y,np.array([3,1,2]),m,mac,-2.5,8)
        self.assertEqual(r['groups']['all']['n'],3);self.assertEqual(r['groups']['all']['min'],-3)
        self.assertEqual(r['groups']['all']['max'],9);self.assertEqual(r['groups']['run']['n'],2)
        self.assertEqual(r['groups']['all']['outside_fraction'],2/3)
        self.assertEqual(r['groups']['practice_macro']['n'],0)
        json.dumps(r,allow_nan=False)

    def test_nonfinite_values_reported_and_json_safe(self):
        r=mod.summarize_targets(np.array([np.nan,np.inf,-np.inf]),np.arange(3),np.ones(3),np.ones(3),-2.5,8)
        self.assertEqual(r['groups']['all']['nonfinite'],3);self.assertIsNone(r['groups']['all']['max'])
        json.dumps(r,allow_nan=False)

    def test_empty_support_boundaries_and_invalid_indices(self):
        y=np.array([-2.5,8.]);m=np.ones(2);b=np.zeros(2,bool)
        self.assertEqual(mod.summarize_targets(y,np.arange(2),m,b,-2.5,8)['groups']['all']['outside_fraction'],0)
        self.assertEqual(mod.summarize_targets(y,np.array([],dtype=int),m,b,-2.5,8)['groups']['all']['n'],0)
        for idx in [np.array([0,0]),np.array([-1]),np.array([2]),np.array([0.5])]:
            with self.assertRaises(ValueError):mod.summarize_targets(y,idx,m,b,-2.5,8)

    def test_fixed_batch_optimizer_and_rng_parity(self):
        import torch
        torch.set_num_threads(2);torch.manual_seed(606);np.random.seed(606);random.seed(606)
        x=torch.randn(32,4);y=np.linspace(-3,9,32,dtype=np.float32);use=np.arange(0,32,2)
        modes=np.arange(32)%2;macro=np.arange(32)%3==0
        originals=[a.copy() for a in (y,use,modes,macro)]
        net=torch.nn.Linear(4,1);other=copy.deepcopy(net)
        a=torch.optim.Adam(net.parameters(),lr=.00015);b=torch.optim.Adam(other.parameters(),lr=.00015)
        rng=(random.getstate(),np.random.get_state(),torch.get_rng_state().clone())
        mod.summarize_targets(y,use,modes,macro,-2.5,8)
        self.assertEqual(random.getstate(),rng[0]);self.assertTrue(np.array_equal(np.random.get_state()[1],rng[1][1]))
        self.assertTrue(torch.equal(torch.get_rng_state(),rng[2]))
        for aa,bb in zip((y,use,modes,macro),originals):self.assertTrue(np.array_equal(aa,bb))
        for model,opt in [(net,a),(other,b)]:
            opt.zero_grad();loss=(model(x[use]).flatten()-torch.from_numpy(y[use])).square().mean();loss.backward();opt.step()
        for p,q in zip(net.parameters(),other.parameters()):
            self.assertTrue(torch.equal(p,q));self.assertTrue(torch.equal(p.grad,q.grad))
        for k,v in a.state_dict()['state'].items():
            for name,t in v.items():self.assertTrue(torch.equal(t,b.state_dict()['state'][k][name]))


if __name__=='__main__':unittest.main()
