import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from audit_round6_stages import check_events


class StageSemantics(unittest.TestCase):
    def events(self):
        r={'observed':True,'hp':20,'max_hp':80,'potions':0}
        return [{'event':'opened','audit_version':'round6-curriculum-audit-v2'},
                {'event':'begin','episode_id':'a','category':'run'},
                {'event':'stage','episode_id':'a','category':'run','stage':'first','resources':r},
                {'event':'stage','episode_id':'a','category':'run','stage':'second','resources':r},
                {'event':'end','episode_id':'a','category':'run','stages':{'first':r,'second':r},'win':True}]
    def test_complete_victory(self):
        self.assertEqual(check_events(self.events())['observed'],{'run:first':1,'run:second':1})
    def test_original_missing_second_cannot_pass(self):
        es=self.events();del es[3];del es[-1]['stages']['second']
        with self.assertRaises(AssertionError):check_events(es)
    def test_duplicate_entry_rejected(self):
        es=self.events();es.insert(3,copy.deepcopy(es[2]))
        with self.assertRaises(AssertionError):check_events(es)
    def test_terminal_unknown_not_zero_hp(self):
        es=self.events();r={'observed':False,'hp':None,'max_hp':None,'potions':None}
        es[3].update(event='stage_unobserved',resources=r);es[-1]['stages']['second']=r
        self.assertEqual(check_events(es)['unobserved'],{'run:second':1})
        r['hp']=0
        with self.assertRaises(AssertionError):check_events(es)
    def test_end_must_match_entries(self):
        es=self.events();es[-1]['stages']={}
        with self.assertRaises(AssertionError):check_events(es)
    def test_old_schema_rejected(self):
        es=self.events();del es[0]['audit_version']
        with self.assertRaises(AssertionError):check_events(es)


if __name__=='__main__':unittest.main()
