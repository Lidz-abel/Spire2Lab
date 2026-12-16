"""Inspect recorded action divergence in predeclared R7 illustrative cases."""
import gzip,json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'artifacts/round7-review'
vocab=(ROOT/'runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt').read_text().split('\n')
report=json.loads((OUT/'review.json').read_text());result=[]
def describe_action(c):
    kinds=['NONE','END_TURN','PLAY_CARD','USE_POTION','DISCARD_POTION','SELECT_CARD','CONFIRM_SELECTION','PICK_CARD_REWARD','CARD_REWARD_ALT','PICK_BUNDLE','TAKE_REWARD','LEAVE','EVENT_OPTION','REST_OPTION','BUY','MAP_MOVE','PICK_RELIC','SKIP_RELIC','MINIGAME_CELL']
    def obj(o):
        if o is None:return None
        value={'key':vocab[o[1]],'metadata':o[3]}
        if o[0]==9 and isinstance(o[3],list) and o[3][1]:value['attached_content']=vocab[o[3][1]]
        return value
    return {'type':kinds[c[0]],'A':obj(c[1]),'B':obj(c[2])}
for case in report['example_cases']:
    seed=case['seed'];traces={}
    for label,folder in [('parent','parent-confirmation'),('candidate','selected-confirmation')]:
        path=next((ROOT/f'artifacts/eval-a10-round7-4090-{folder}/A10/replays').glob(f'*_{seed}.jsonl.gz'))
        with gzip.open(path,'rt') as f:meta=json.loads(next(f));rows=[json.loads(l) for l in f]
        traces[label]=rows
    item={'seed':seed,'category':case['category']}
    for i,(a,b) in enumerate(zip(traces['parent'],traces['candidate'])):
        obs=lambda x:{k:v for k,v in x.items() if k not in ('a','pr')}
        if obs(a)!=obs(b):
            item['first_recorded_state_divergence']=i;break
        if a['a']!=b['a']:
            item.update(first_differing_action_index=i,decision_kind=a['d'],global_state=a['g'],
                compressed_public_record_equal=True,parent_action=describe_action(a['c'][a['a']]),candidate_action=describe_action(b['c'][b['a']]),
                parent_top_probabilities=a['pr'],candidate_top_probabilities=b['pr'])
            break
    item['limitation']='Equal compressed record does not prove full engine-state equality; later outcome cannot identify this action as correct or incorrect.'
    result.append(item)
(OUT/'case-action-review.json').write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps(result,indent=2))
