"""Isolate actual _finish rewards; no rollout, serialization or optimizer update."""
import os
import queue
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch
from lab import ROOT, RUNTIME, write_json
from long_run import read, sha


def main():
    settings=read(ROOT/'artifacts/local-runtime.json')
    os.environ['STSLAB_DOTNET']=settings['dotnet'];os.environ['STS2_GAME_DIR']=settings['game_dir']
    sys.path.insert(0,str(RUNTIME/'python'))
    from sts2rl import actor
    from sts2rl.config import TrainConfig
    from sts2rl.model import ModelConfig
    cfg=read(ROOT/'configs/experiments/a10-round5-chain_curriculum.json');results=[]
    for reward in [2.,4.]:
        c=TrainConfig(**{**cfg,'victory_reward':reward,'model':ModelConfig(**cfg['model'])})
        for victory in [True,False]:
            t=actor.Trajectory(1,2281,{'seed':'DIAGNOSTIC_ONLY'})
            t.obs=[NS(hp=40)];t.rewards=[0.];t.hp_start=80;t.max_hp=80
            terminal=NS(victory=victory,stuck=False,hp=0,act=2,floor=50,done=True)
            q=queue.Queue()
            with patch.object(actor,'_steps',return_value={}):win=actor._finish(c,t,terminal,q,0)
            expected=reward+c.act3_boss2_reward if victory else 0.
            assert t.rewards==[expected] and win==victory
            results.append({'victory_reward':reward,'win':victory,'terminal_hp':0,'actual_terminal_reward':t.rewards[0]})
    report={'state':'passed','scope':'Synthetic isolated calls to actual actor._finish; serialization stubbed, no rollout or training',
            'actor_sha256':sha(RUNTIME/'python/sts2rl/actor.py'),'cases':results,
            'interpretation':'Full-run defeat has no terminal -1 penalty; lose_reward applies to combat practice. Proposed C terminal win bonus is 6.'}
    write_json(ROOT/'artifacts/round6-diagnosis/terminal-rewards.json',report)
    print(report)


if __name__=='__main__':main()
