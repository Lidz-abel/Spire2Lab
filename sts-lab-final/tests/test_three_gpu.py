"""CPU-only orchestration tests. Fake children never create engines or CUDA contexts."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import three_gpu as tri

TEMPLATE=Path(__file__).resolve().parents[1]/'configs/three-gpu-template.json'


def dump(path,value):
    path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(value)+'\n')


class Finished:
    def __init__(self,code=0):self.returncode=code
    def poll(self):return self.returncode


class ThreeGPU(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        (self.root/'artifacts').mkdir();parent=self.root/'frozen.pt';parent.write_bytes(b'parent')
        self.p=json.loads(TEMPLATE.read_text());self.p.update(status='ready',added_steps=8,milestones_added=[4],baseline_runs=2,milestone_runs=2,final_runs=2,confirmation_runs=2)
        self.p['parent']={'checkpoint':str(parent),'sha256':tri.sha(parent),'version':1,'total_steps':100}
        self.cfg={'batch_steps':1,'lr':.00015,'muon_lr':.0003,'fh_lr':.0001,'explore_probs':{},'combat_explore':{},'train_bonus_hp':0,'chain_problems':'','search_collect_rooms':'','solver_share':0}
        self.info={'sha256':tri.sha(parent),'version':1,'total_steps':100,'optimizer_steps':{},'config':self.cfg}
        self.plan=self.root/'proposal.json';dump(self.plan,self.p)
        self.patchers=[patch.object(tri,'ROOT',self.root),patch.object(tri,'check_parent',return_value=self.info),
                       patch.object(tri,'source_hashes',return_value={}),patch.object(tri,'engine_dll',return_value=parent)]
        for p in self.patchers:p.start();self.addCleanup(p.stop)

    def prepared(self,formal=False):
        s=tri.prepare('tri',self.plan,'smoke')
        if formal:
            s['mode']='formal';s['final_confirmation']={'state':'waiting_for_all_finals'}
            dest=self.root/'baseline';dest.mkdir();(dest/'checkpoint.pt').write_bytes(b'parent')
            job={'out':str(dest),'sha256':self.info['sha256'],'runs':2,'version':1,'total_steps':100,'seed_prefix':s['validation_prefix'],'engine_sha256':s['engine_sha256']}
            rows=[{'seed':f'{s["validation_prefix"]}{i:04d}','win':False,'asc':10,'character':'IRONCLAD','version':1,'stuck':False,'floor':30,'act':1} for i in range(2)]
            (dest/'runs_s0.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
            dump(dest/'eval-manifest.json',{'state':'completed','checkpoint_sha256':self.info['sha256'],'engine_sha256':s['engine_sha256'],'weights':'raw'})
            dump(dest/'audit.json',{'audit':'passed','job':job});s['baseline_audit']=str(dest/'audit.json')
            dump(self.root/'artifacts/tri/plan.json',s)
        dump(self.root/'artifacts/tri/status.json',s)
        return s

    def test_preview_has_three_exclusive_devices_and_no_launch(self):
        with patch.object(tri,'launch') as launch,patch.object(tri,'checkpoint_info') as load:
            r=tri.preview(json.loads(TEMPLATE.read_text()))
        self.assertEqual(r['environment_processes'],96);self.assertFalse(r['launchable']);launch.assert_not_called();load.assert_not_called()

    def test_draft_and_duplicate_devices_rejected(self):
        with self.assertRaisesRegex(ValueError,'Draft'):tri.validate_plan(json.loads(TEMPLATE.read_text()),True)
        self.p['arms'][2]['device']='cuda:1'
        with self.assertRaisesRegex(ValueError,'CUDA'):tri.validate_plan(self.p)

    def test_names_seeds_and_reserved_overrides_checked(self):
        for edit in [lambda p:p['arms'][0].update(name='parent'),lambda p:p['arms'][0].update(seed=-1),lambda p:p['arms'][0].update(overrides={'learner_device':'cuda:2'})]:
            p=copy.deepcopy(self.p);edit(p)
            with self.assertRaises(ValueError):tri.validate_plan(p)

    def test_prepare_maps_three_arms_and_retains_parent(self):
        s=self.prepared();self.assertEqual(len(s['arms']),3)
        for a in s['arms']:
            c=tri.read(a['config']);self.assertEqual(c['learner_device'],a['device']);self.assertEqual(c['total_steps'],108)
            self.assertEqual(c['save_every'],1);self.assertEqual(tri.sha(Path(a['run'])/'latest.pt'),self.info['sha256'])
        with self.assertRaisesRegex(ValueError,'Existing'):self.prepared()

    def test_formal_prepare_requires_passed_real_smoke(self):
        with self.assertRaisesRegex(ValueError,'Passed three-GPU smoke'):tri.prepare('formal',self.plan,'formal')
        self.assertFalse((self.root/'artifacts/formal').exists())

    def test_live_other_experiment_blocks_before_any_mutation(self):
        self.prepared();before=(self.root/'artifacts/tri/status.json').read_bytes()
        with patch.object(tri,'competing_processes',return_value=[{'pid':123}]),patch.object(tri,'launch') as launch:
            with self.assertRaisesRegex(ValueError,'Other GPU'):tri.run('tri')
        launch.assert_not_called();self.assertEqual(before,(self.root/'artifacts/tri/status.json').read_bytes())
        self.assertFalse(list(self.root.rglob('STOP_REQUEST')))

    def test_evaluation_waits_for_process_and_engine_release(self):
        s=self.prepared();children={a['name']:Finished(None) for a in s['arms']}
        with patch.object(tri,'engines_alive',return_value=0):self.assertIsNone(tri.free_device(s,children,None))
        children['candidate']=Finished()
        with patch.object(tri,'engines_alive',side_effect=lambda run:1 if str(run).endswith('candidate') else 0):
            self.assertIsNone(tri.free_device(s,children,None))
        with patch.object(tri,'engines_alive',return_value=0):
            self.assertEqual(tri.free_device(s,children,None),'cuda:1')
            self.assertIsNone(tri.free_device(s,children,(Finished(None),{'device':'cuda:1'})))

    def final_state(self,wins=(1,2,2)):
        s=self.prepared(True)
        for a,w in zip(s['arms'],wins):
            a.update(state='trained',final_checkpoint={'total_steps':108})
            tri.job_for(s,a['name'],'final',{'checkpoint':'frozen.pt','sha256':a['name'],'version':9,'total_steps':108},2,s['validation_prefix'],-1).update(state='completed',result={'wins':w})
        return s

    def test_three_way_selection_tie_and_idempotency(self):
        s=self.final_state();tri.choose_confirmation(s)
        self.assertEqual(s['final_confirmation']['selected_arm'],'candidate')
        self.assertEqual(len(s['evaluations']),5);tri.choose_confirmation(s);self.assertEqual(len(s['evaluations']),5)
        jobs=s['evaluations'][-2:];self.assertEqual([j['arm'] for j in jobs],['candidate','parent'])
        self.assertEqual(jobs[0]['seed_prefix'],jobs[1]['seed_prefix'])

    def test_selection_waits_for_third_final(self):
        s=self.final_state();s['evaluations'][-1]['state']='running';tri.choose_confirmation(s)
        self.assertEqual(s['final_confirmation']['state'],'waiting_for_all_finals')

    def test_zero_wins_skip_and_short_budget_reject(self):
        s=self.final_state((0,0,0));tri.choose_confirmation(s);self.assertEqual(s['final_confirmation']['state'],'skipped_zero_final_wins')
        s['final_confirmation']['state']='waiting_for_all_finals';s['arms'][2]['final_checkpoint']['total_steps']=107
        with self.assertRaisesRegex(ValueError,'Incomplete'):tri.choose_confirmation(s)

    def test_confirmation_rejects_duplicate_and_wrong_seed_membership(self):
        d=self.root/'eval';d.mkdir();(d/'checkpoint.pt').write_bytes(b'weights')
        dump(d/'eval-manifest.json',{'weights':'raw'})
        job={'out':str(d),'runs':2,'seed_prefix':'TEST_','sha256':tri.sha(d/'checkpoint.pt')}
        for seeds in [['TEST_0000','TEST_0000'],['TEST_0000','WRONG_0001']]:
            (d/'runs_s0.jsonl').write_text(''.join(json.dumps({'seed':s,'win':False})+'\n' for s in seeds))
            with self.assertRaises(ValueError):tri.outcomes(job)

    def simulate(self,fail=None,zero=False,expire=False):
        state=self.prepared(True)
        if expire:
            state['proposal'].update(train_hours=.01,eval_hours=.0001)
            dump(self.root/'artifacts/tri/plan.json',state);dump(self.root/'artifacts/tri/status.json',state)
        tick=[0];launches=[];registry={state['parent_checkpoint']:self.info};procs=[]
        def ckpt(path,verify=False):
            d=registry[str(path)];return {**d,'sha256':tri.sha(path)}
        def freeze(arm,phase,minimum=0):
            p=Path(arm['run'])/f'snapshot-{phase}.pt';p.write_bytes((arm['name']+phase).encode())
            registry[str(p)]={'version':9,'total_steps':108,'config':self.cfg}
            return {'checkpoint':str(p),'sha256':tri.sha(p),'version':9,'total_steps':108}
        class Proc:
            def __init__(self,end,code=0):self.end=end;self.code=code;self.returncode=None;self.pid=90000+len(procs);procs.append(self)
            def poll(self):
                if tick[0]>=self.end:self.returncode=self.code
                return self.returncode
            def wait(self,timeout=None):self.returncode=self.code;return self.code
        def launch(cmd,log,env=None):
            if 'train' in cmd:
                run=Path(cmd[cmd.index('--run-dir')+1]);a=next(a for a in state['arms'] if a['run']==str(run));i=state['arms'].index(a)
                launches.append(('train',a['device'],tick[0]));self.assertEqual(env['STSLAB_CURRICULUM_AUDIT'],'1')
                rows=[{'version':v,'total_steps':99+v,'time':1000+v,'sps':1,'nan_skipped':0,'stuck':0,'stale_steps':0} for v in range(2,10)]
                (run/'log.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows));(run/'latest.pt').write_bytes(a['name'].encode());registry[str(run/'latest.pt')]={'version':9,'total_steps':108,'config':self.cfg}
                return Proc(3+2*i,1 if fail==a['name'] else 0)
            device=cmd[cmd.index('--device')+1]
            # Every real evaluation launch must own a released GPU, while other learners may still run.
            own=next(i for i,a in enumerate(state['arms']) if a['device']==device);self.assertGreaterEqual(tick[0],3+2*own)
            launches.append(('eval',device,tick[0]));dest=Path(cmd[cmd.index('--out')+1]);dest.mkdir()
            source=Path(cmd[cmd.index('--ckpt')+1]);(dest/'checkpoint.pt').write_bytes(source.read_bytes());meta=registry[str(source)]
            n=int(cmd[cmd.index('--runs')+1]);prefix=cmd[cmd.index('--seed-prefix')+1]
            # Candidate is the predeclared winner; count is never read until process exit.
            victories=0 if zero else (2 if 'candidate-' in dest.name else 1)
            rows=[{'seed':f'{prefix}{i:04d}','win':i<victories,'asc':10,'character':'IRONCLAD','version':meta['version'],'stuck':False,'floor':50,'act':2} for i in range(n)]
            (dest/'runs_s0.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
            dump(dest/'eval-manifest.json',{'state':'completed','weights':'raw','checkpoint_sha256':tri.sha(source),'engine_sha256':state['engine_sha256']})
            return Proc(tick[0]+1)
        def verified(arm,smoke=False):return {'name':arm['name'],'updates':8,'curriculum':{'archive_verified':True}}
        with patch.object(tri,'ensure_idle'),patch.object(tri,'unchanged'),patch.object(tri,'engines_alive',return_value=0),patch.object(tri,'launch',side_effect=launch),patch.object(tri,'freeze',side_effect=freeze),patch.object(tri,'checkpoint_info',side_effect=ckpt),patch.object(tri,'verify_arm',side_effect=verified),patch.object(tri,'resource_evidence',return_value=(10,{'samples':3})),patch.object(tri.time,'time',side_effect=lambda:1000+tick[0]*5),patch.object(tri.time,'sleep',side_effect=lambda n:tick.__setitem__(0,tick[0]+1)),patch.object(tri.os,'killpg'):
            if fail or expire:
                with self.assertRaisesRegex(ValueError,'learner failed' if fail else 'Evaluation budget expired'):tri.run('tri')
                return tri.read(self.root/'artifacts/tri/status.json'),launches
            return tri.run('tri'),launches

    def test_full_mocked_lifecycle_three_trainers_delayed_evaluation_confirmation(self):
        r,events=self.simulate();self.assertEqual(r['audit'],'passed');self.assertEqual(r['confirmation']['state'],'completed')
        self.assertEqual(r['confirmation']['selected_arm'],'candidate');self.assertEqual(len(r['final_pairwise_comparisons']),3)
        self.assertEqual([e[0] for e in events[:3]],['train']*3)
        self.assertEqual(len([e for e in events if e[0]=='eval']),8) # 3 midpoint + 3 final + 2 confirmation
        self.assertEqual(len({(j['arm'],j['phase']) for j in r['evaluations']}),8)

    def test_full_mocked_zero_win_run_skips_confirmation(self):
        r,events=self.simulate(zero=True);self.assertEqual(r['confirmation']['state'],'skipped_zero_final_wins')
        self.assertEqual(len([e for e in events if e[0]=='eval']),6)

    def test_expired_budget_never_reports_completed(self):
        state,_=self.simulate(expire=True)
        self.assertEqual(state['state'],'needs_review')
        self.assertFalse((self.root/'artifacts/tri/audit.json').exists())
        self.assertTrue(any(j['state'] in ('aborted','cancelled') for j in state['evaluations']))

    def test_unknown_gpu_workload_is_not_shared(self):
        from types import SimpleNamespace
        with patch.object(tri,'competing_processes',return_value=[]),patch.object(tri.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout='12345\n')):
            with self.assertRaisesRegex(ValueError,'GPU compute processes'):tri.ensure_idle()

    def test_unavailable_physical_adapter_resolved_by_cuda_uuid(self):
        from types import SimpleNamespace as NS
        ids=['00000000-0000-4000-8000-000000000004','00000000-0000-4000-8000-000000000002','00000000-0000-4000-8000-000000000001']
        for output in ['', '12345\n', '[N/A]\n']:
            results=[NS(returncode=0,stdout='[N/A]\n'),NS(returncode=0,stdout=json.dumps(ids)),NS(returncode=0,stdout=output)]
            with patch.object(tri,'competing_processes',return_value=[]),patch.object(tri,'read',return_value={'python':'python'}),patch.object(tri.subprocess,'run',side_effect=results) as calls:
                if output:
                    with self.assertRaisesRegex(ValueError,'GPU compute processes or unknown status'):tri.ensure_idle()
                else:tri.ensure_idle()
                cmd=calls.call_args_list[-1].args[0]
                self.assertEqual(cmd[2],','.join('GPU-'+u for u in ids))

    def test_unavailable_gpu_probe_failure_blocks(self):
        from types import SimpleNamespace as NS
        with patch.object(tri,'competing_processes',return_value=[]),patch.object(tri,'read',return_value={'python':'python'}),patch.object(tri.subprocess,'run',side_effect=[NS(returncode=0,stdout='[N/A]\n'),NS(returncode=1,stdout='')]):
            with self.assertRaisesRegex(ValueError,'Cannot resolve'):tri.ensure_idle()

    def test_failed_learner_stops_only_owned_other_runs(self):
        state,_=self.simulate(fail='control');self.assertEqual(state['state'],'needs_review')
        stops=list(self.root.rglob('STOP_REQUEST'));self.assertEqual(len(stops),2)
        self.assertTrue(all('tri-' in str(p) for p in stops))

if __name__=='__main__':unittest.main()
