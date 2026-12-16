"""Validate real upstream configuration/model/curriculum without game rollouts."""
import dataclasses
import json
from pathlib import Path
import sys

runtime, configs, output = map(Path, sys.argv[1:])
sys.path.insert(0, str(runtime / "python"))

import numpy as np
import torch
from sts2env.env import DOTNET
from sts2env.gamever import GAME_VERSION
from sts2env.protocol import format_for
from sts2rl.catalog import Catalog
from sts2rl.config import TrainConfig
from sts2rl.curriculum import CombatCurriculum, CurriculumConfig
from sts2rl.model import ModelConfig, PolicyValueNet
from sts2rl.train import gae, gae_macro

torch.set_num_threads(4)
report = {"torch": torch.__version__, "numpy": np.__version__, "dotnet": str(DOTNET),
          "game_version": GAME_VERSION, "obs_format": format_for("IRONCLAD"),
          "game_rollouts": 0, "ppo_updates": 0, "gpus": [], "profiles": {}}
assert GAME_VERSION == "v0.114.0" and report["obs_format"] == 29
assert Path(DOTNET).is_file()
assert torch.cuda.is_available() and torch.cuda.device_count() >= 3
for index in range(torch.cuda.device_count()):
    try:
        result = (torch.ones(4, device=f"cuda:{index}") + 1).cpu().tolist()
        assert result == [2.0] * 4
        report["gpus"].append({"index": index, "name": torch.cuda.get_device_name(index), "arithmetic": "passed"})
    except RuntimeError as exc:
        report["gpus"].append({"index": index, "arithmetic": "failed", "error": str(exc)})
        if index < 3:  # learner, actors, evaluator; additional devices are optional
            raise
cat = Catalog()
for path in sorted(configs.glob("ironclad-*.json")):
    raw = json.loads(path.read_text())
    assert not (raw.keys() - {f.name for f in dataclasses.fields(TrainConfig)}), "未知训练配置字段"
    assert not (raw["model"].keys() - {f.name for f in dataclasses.fields(ModelConfig)}), "未知模型配置字段"
    cfg = TrainConfig.from_args(["--config", str(path)])
    assert cfg.character == "IRONCLAD" and cfg.engine == "csharp"
    assert abs(cfg.boss_fraction + cfg.act1_fraction + cfg.act2_fraction + cfg.act3_fraction + cfg.mix_fraction - 1) < 1e-8
    assert cfg.batch_steps % cfg.minibatch == 0
    assert cfg.distill_on is False and cfg.search_kl_coef == 0 and cfg.combat_anchor_coef == 0
    assert not cfg.search_collect_rooms
    torch.manual_seed(cfg.seed)
    model = PolicyValueNet(cfg.model).to(cfg.learner_device)
    assert all(torch.isfinite(p).all().item() for p in model.parameters())
    report["profiles"][path.stem] = {"parameters": sum(p.numel() for p in model.parameters()),
                                    "initialization": "finite", "batch_steps": cfg.batch_steps,
                                    "envs": cfg.actors * cfg.envs_per_actor}
    del model
    torch.cuda.empty_cache()
cur = CombatCurriculum(cat, CurriculumConfig.for_character("IRONCLAD"), seed=17)
specs = [cur.sample(0.5, boss_fraction=0.2) for _ in range(24)]
assert all(s["character"] == "IRONCLAD" and s["ascension"] == 10 for s in specs)
report["curriculum_specs_generated"] = len(specs)
report["vocab_size"] = cat.vocab_size
# Terminal versus segmented bootstrap must differ. This exercises actual upstream GAE.
values = np.zeros(3, dtype=np.float32)
rewards = np.array([0, 0, 1], dtype=np.float32)
a, r = gae(values, rewards, 1, 0.95)
np.testing.assert_allclose(a, [0.95 ** 2, 0.95, 1], rtol=1e-6)
ab, _ = gae(values, rewards, 1, 0.95, boot=2)
np.testing.assert_allclose(ab, a * 3, rtol=1e-6)
gae_macro(values, rewards, np.array([True, False, True]), 0.95, a, r)
np.testing.assert_allclose(a, [0.95, 0.95, 1], rtol=1e-6)
report["gae_terminal_segment_macro"] = "passed"
output.parent.mkdir(parents=True, exist_ok=True)
output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
print(json.dumps(report, ensure_ascii=False, indent=2))
