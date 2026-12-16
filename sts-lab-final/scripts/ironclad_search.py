"""Bounded public-information search shared by evaluation and the policy bridge.

The caller owns the real game and supplies its direct policy probabilities.
Only an action prefix and a public fingerprint cross into the search process.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

from lab import RUNTIME, STATE, require_engine
from long_run import sha


BUDGET_MS = {"fast": 0, "balanced": 2000, "deep": 5000}
SIMULATIONS = {"fast": 0, "balanced": 16, "deep": 32}
PUBLIC_RESET = {
    "op": "reset", "mode": "run", "character": "IRONCLAD", "ascension": 10,
    "obs_format": 29, "route_summary": True, "loop_cut": True, "stall_turns": 20,
    "privileged": False, "oracle": False, "future_content": False,
}
SKIPPED = {"direct", "forced", "out_of_scope", "confident"}


def configure_runtime():
    settings = json.loads(STATE.read_text())
    require_engine(settings)
    os.environ.update(STSLAB_DOTNET=settings["dotnet"], STS2_GAME_DIR=settings["game_dir"])
    for path in (RUNTIME / "python", RUNTIME / "tools", RUNTIME / "tools/future"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def public_digest(obs):
    """Include every model-visible tensor and the ordered legal action list."""
    if obs.header[0] != 29 or obs.tok_priv.any() or np.isin(obs.tok_ints[:, 0], [17, 20]).any():
        raise ValueError("expected a public v29 observation")
    header = obs.header.copy()
    # Process-specific win, step and vocabulary diagnostics are not model inputs.
    header[12:15] = 0
    digest = hashlib.sha256(header.tobytes())
    for array in (obs.tok_ints, obs.tok_feats, obs.tok_priv, obs.cand_ints, obs.cand_feats):
        digest.update(array.tobytes())
    return digest.hexdigest()


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("search deadline")
    return seconds


class SearchSession:
    """One serial caller, one replaceable Linux process group for all rollouts."""

    def __init__(self, checkpoint: Path, device="cpu", threads=2, workers=4, *,
                 rooms=("Boss", "Elite"), acts=(0, 1, 2), macro=True, expected_sha256=None):
        configure_runtime()
        self.rooms = {r.lower() for r in rooms}
        self.acts = set(acts)
        self.macro = macro
        if not 1 <= workers <= 32 or threads < 1:
            raise ValueError("expected 1–32 workers and a positive thread count")
        checkpoint = Path(checkpoint).resolve(strict=True)
        self.checkpoint_sha256 = expected_sha256 or sha(checkpoint)
        # The supervisor owns logs even if a timed-out worker needs SIGKILL.
        self.workspace = tempfile.TemporaryDirectory(prefix="stslab-search-")
        self.args = [str(checkpoint), str(device), str(threads), str(workers),
                     self.checkpoint_sha256, self.workspace.name]
        self.process = None
        self.channel = None
        self.closed = False
        self.lock = threading.Lock()
        try:
            self._start()
            self._ready(time.monotonic() + 90)
        except BaseException:
            self.close()
            raise

    def _start(self):
        # A message is one bounded packet. A partial response cannot block a
        # second read or be mistaken for the answer to a later decision.
        self.channel, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        self.ready = False
        with child:
            command = [sys.executable, "-B", str(Path(__file__).with_name("search_worker.py")),
                       str(child.fileno()), *self.args]
            try:
                self.process = subprocess.Popen(command, pass_fds=(child.fileno(),),
                                                start_new_session=True, stdout=subprocess.DEVNULL)
            except BaseException:
                self.channel.close()
                raise

    def _receive(self, deadline):
        self.channel.settimeout(remaining(deadline))
        packet = self.channel.recv(65536)
        if not packet:
            raise ConnectionError("search worker exited")
        return json.loads(packet)

    def _ready(self, deadline):
        response = self._receive(deadline)
        if not response.get("ready"):
            raise RuntimeError(response.get("error", "worker startup failed"))
        self.ready = True

    def _stop(self, graceful=False):
        if self.channel is not None:
            self.channel.close()
        if self.process is not None:
            process, self.process = self.process, None
            if graceful:
                try:
                    # EOF lets the worker shut down and reap all its engines.
                    process.wait(timeout=3)
                    return
                except subprocess.TimeoutExpired:
                    pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            # Reaping a stalled simulator must never delay returning an action.
            threading.Thread(target=process.wait, daemon=True).start()

    def close(self):
        with self.lock:
            self.closed = True
            self._stop(graceful=True)
            self.workspace.cleanup()

    def _query(self, message, deadline):
        if not self.lock.acquire(blocking=False):
            return {"reason": "unavailable"}
        try:
            if self.closed:
                return {"reason": "unavailable"}
            if self.process is None:
                self._start()
            if not self.ready:
                # A recovering worker warms up between decisions.
                import select
                if not select.select([self.channel], [], [], 0)[0]:
                    return {"reason": "unavailable"}
                self._ready(deadline)
            self.channel.settimeout(remaining(deadline))
            self.channel.sendall(json.dumps(message, allow_nan=False).encode())
            result = self._receive(deadline)
            remaining(deadline)
            if result.get("reason") == "error":
                self._stop()
            return result
        except TimeoutError:
            self._stop()
            return {"reason": "timeout"}
        except (OSError, ValueError, RuntimeError):
            self._stop()
            return {"reason": "error"}
        finally:
            self.lock.release()

    def choose(self, obs, seed: str, history: list[int], tier: str, probs, *, deadline=None):
        """Return a legal index for this frame only. Deadlines use monotonic seconds."""
        from sts2rl.headless_search import room_of

        start = time.monotonic()
        if tier not in BUDGET_MS:
            raise ValueError("unknown thinking tier")
        p = np.asarray(probs, dtype=float)
        if (obs.done or obs.stuck or not obs.num_actions or p.shape != (obs.num_actions,)
                or not np.isfinite(p).all() or (p < 0).any() or not np.isclose(p.sum(), 1.0, atol=1e-5)):
            raise ValueError("expected a valid policy distribution for a live decision")
        greedy = int(p.argmax())

        def finish(reason, action=greedy, simulations=0):
            return dict(action=action, reason=reason, simulations=simulations, changed=action != greedy,
                        elapsed_ms=round(1000 * (time.monotonic() - start), 3))

        if tier == "fast":
            return finish("direct")
        if obs.num_actions == 1:
            return finish("forced")
        if obs.in_combat:
            if obs.act not in self.acts or room_of(obs) not in self.rooms:
                return finish("out_of_scope")
        elif not self.macro:
            return finish("out_of_scope")
        if p[greedy] >= .9 or np.count_nonzero(p >= .02) < 2:
            return finish("confident")
        limit = start + BUDGET_MS[tier] / 1000
        if deadline is not None:
            limit = min(limit, deadline)
        # Leave a little time to return the already computed direct decision.
        limit -= 0.015
        if time.monotonic() >= limit:
            return finish("timeout")
        if (not isinstance(seed, str) or not 1 <= len(seed) <= 128
                or not isinstance(history, list) or len(history) > 6000
                or any(type(i) is not int or not 0 <= i < 4096 for i in history)):
            return finish("unavailable")
        request = dict(seed=seed, history=history, digest=public_digest(obs), probs=p.tolist(),
                       simulations=SIMULATIONS[tier])
        answer = self._query(request, limit)
        if answer["reason"] != "searched":
            return finish(answer["reason"])
        action = answer["action"]
        if type(action) is not int or not 0 <= action < obs.num_actions:
            return finish("error")
        return finish("searched", action, answer["simulations"])
