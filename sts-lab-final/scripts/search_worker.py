"""Isolated adapter around AlphaDefect's v0.114.0 full-run information-set tree."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
import sys
import traceback

import numpy as np

from ironclad_search import PUBLIC_RESET, configure_runtime, public_digest
from long_run import sha


def decision_salt(history):
    # The replay digest is for equality only. Even a stable sort of the
    # unknown draw pile may keep the original tie order of two modified cards.
    prefix = json.dumps(history, separators=(",", ":")).encode("ascii")
    return int.from_bytes(hashlib.sha256(prefix).digest()[:4], "big")


def action_keys(obs, semantic_keys):
    if not obs.in_combat:
        return [(i, 0) for i in range(obs.num_actions)]
    # Preserve distinct candidate and referenced-entity features for modified
    # copies. The tree library drops only the final duplicate counter.
    result = []
    for i, key in enumerate(semantic_keys(obs)):
        features = [obs.cand_feats[i].tobytes()]
        for ref in obs.cand_ints[i, 1:3]:
            features.append(obs.tok_feats[ref].tobytes() if ref >= 0 else b"")
        result.append((*key[:-1], tuple(features), key[-1]))
    return result


def world_request(seed, candidate, macro):
    """Use common random numbers across candidates, including reward RNG."""
    request = dict(op="restore", slot=0, first=int(candidate), reseed=seed,
                   rewards=True, keep_top=True, auto_single=True)
    if macro:
        # Rebuild the unseen room sets, map events, shops and later acts too.
        # Server.Tail applies branch, then reseed, then the first action once.
        request["branch"] = seed
    return request


def build_runner(checkpoint, device, threads, workers, workdir):
    configure_runtime()
    import torch
    import run_search
    import sim_pimc
    from sts2rl.headless_search import room_of
    from sts2env.protocol import parse

    torch.set_num_threads(threads)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    args = run_search.parse(["--ckpt", str(checkpoint), "--device", device,
                             "--character", "IRONCLAD", "--procs", str(workers),
                             "--out", workdir, "--seeds", "unused"])
    args.k_shard = 0
    args.keep_top = True

    class ActionKeys:
        # The upstream combat key merges equivalent copies of a card. Outside
        # combat, two map nodes of the same kind can lead to different paths.
        check_items = staticmethod(sim_pimc.check_items)

        @staticmethod
        def cand_keys(obs):
            return action_keys(obs, sim_pimc.cand_keys)

    class PublicRunner(run_search.RunTreeRunner):
        prefix = None

        def _world_reqs(self, j, w, base, hist):
            # Each worker already has a verified immutable snapshot in slot 0.
            return [world_request(int(w["seed"]) & 0xffffffff, w["cand"], self.ctx.get("macro"))]

        def restore_root(self, seed, history, digest):
            previous = self.prefix
            self.prefix = None
            if previous and previous[0] == seed and history[:len(previous[1])] == previous[1]:
                request = dict(op="restore", slot=0, replay=history[len(previous[1]):], snapshot=0)
            else:
                request = dict(PUBLIC_RESET, seed=seed, replay=history, snapshot=0)
            for worker in self.workers:
                worker.send(request)
            frames = [parse(worker.recv()) for worker in self.workers]
            if any(frame.done or frame.stuck or public_digest(frame) != digest for frame in frames):
                return None
            self.prefix = (seed, history)
            return frames[0]

        def decide(self, seed, history, digest, probs, simulations):
            root = self.restore_root(seed, history, digest)
            if root is None:
                return {"reason": "mismatch"}
            if len(probs) != root.num_actions:
                raise ValueError("root action count changed")
            self.a.sims = simulations
            self.acc = {}
            self.ctx = dict(macro=not root.in_combat, floor0=root.floor,
                            boss3_first=(root.in_combat and root.act == 2 and
                                         room_of(root) == "boss" and int(root.header[24]) == 0))
            result = self.search({}, history, root, np.asarray(probs), decision_salt(history))
            if result.get("err"):
                return {"reason": "error"}
            if not result["sims"]:
                return {"reason": "insufficient"}
            keys = [key[:-1] for key in self.X.cand_keys(root)]
            action = result["best"]
            if keys[action] == keys[result["greedy"]]:
                action = result["greedy"]
            return dict(action=action, reason="searched", simulations=result["sims"])

    runner = PublicRunner(args)
    runner.X = ActionKeys
    if runner.ms_scale != 1.0:
        raise ValueError("this adapter requires the full milestone reward schedule")
    return runner


def main():
    _, descriptor, checkpoint, device, threads, workers, expected_sha256, directory = sys.argv
    with socket.socket(fileno=int(descriptor)) as channel:
        try:
            if sha(checkpoint) != expected_sha256:
                raise ValueError("search checkpoint differs from direct policy")
            runner = build_runner(Path(checkpoint), device, int(threads), int(workers), directory)
            if sha(checkpoint) != expected_sha256:
                runner.close()
                raise ValueError("search checkpoint changed during load")
        except Exception as exc:
            channel.sendall(json.dumps({"error": str(exc)}).encode())
            raise
        try:
            channel.sendall(b'{"ready":true}')
            while packet := channel.recv(200_000):
                try:
                    result = runner.decide(**json.loads(packet))
                except Exception:
                    # A failed pipe or interrupted replay may leave unread
                    # engine replies. Never reuse those simulators.
                    traceback.print_exc()
                    channel.sendall(b'{"reason":"error"}')
                    return
                channel.sendall(json.dumps(result).encode())
        finally:
            runner.close()


if __name__ == "__main__":
    main()
