"""Protect death attribution for A10 double bosses and noncombat deaths."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from analyze_round2 import encounters


def fight(floor, name):
    return {'act':2,'floor':floor,'room':'Boss','encounter':name,'hp':80,'max_hp':100,
            'deck':30,'upgrades':5,'relics':10,'potions':2}


class Attribution(unittest.TestCase):
    def test_only_second_boss_lost_even_when_two_combats_share_floor(self):
        data=encounters([{'seed':'test','floor':49,'win':False,
                          'combats':[fight(49,'FIRST'),fight(49,'SECOND')]}])
        self.assertEqual(data['encounters']['act3:Boss#1']['wins'],1)
        self.assertEqual(data['encounters']['act3:Boss#2']['wins'],0)
        self.assertEqual(data['deaths'],{'act3:Boss':1})

    def test_event_death_does_not_turn_previous_combat_into_loss(self):
        data=encounters([{'seed':'test','floor':50,'win':False,'combats':[fight(49,'FIRST')]}])
        self.assertEqual(data['deaths'],{'noncombat':1})
        self.assertEqual(data['encounters']['act3:Boss']['wins'],1)


if __name__=='__main__':unittest.main()
