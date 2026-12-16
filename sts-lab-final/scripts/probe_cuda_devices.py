"""Read-only CUDA readiness check; nvidia-smi visibility is not compute health.

Run with the intended Python interpreter and explicit GPU UUID arguments.
Each device is tested in a fresh process before testing the combined mask.
No resets, environment installation, or changes to other workloads occur.
"""
import argparse
import datetime
import json
import os
import socket
import subprocess
import sys


DRIVER_PROBE = '''
import ctypes, json
cuda = ctypes.CDLL("libcuda.so.1")
code = cuda.cuInit(0)
error = ctypes.c_char_p()
cuda.cuGetErrorString(code, ctypes.byref(error))
print(json.dumps({"cuInit": code, "error": error.value.decode() if error.value else None}))
raise SystemExit(0 if code == 0 else 1)
'''

COMPUTE_PROBE = '''
import json, torch
torch.cuda.init()
devices = []
for i in range(torch.cuda.device_count()):
    x = torch.ones((64, 64), device=f"cuda:{i}", dtype=torch.bfloat16)
    y = x @ x
    torch.cuda.synchronize(i)
    assert y[0, 0].item() == 64
    devices.append({"logical_index": i, "name": torch.cuda.get_device_name(i), "bf16_matmul": "passed"})
assert len(devices) == int(__import__("os").environ["STSLAB_EXPECTED_DEVICES"])
print(json.dumps({"torch": torch.__version__, "cuda": torch.version.cuda, "devices": devices}))
'''


def capture(args, env=None):
    try:
        p = subprocess.run(args, env=env, text=True, capture_output=True, timeout=45)
        return {"returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr}
    except subprocess.TimeoutExpired:
        return {"returncode": None, "error": "timeout after 45 seconds"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("uuids", nargs="+")
    args = parser.parse_args()
    if len(set(args.uuids)) != len(args.uuids) or any(not u.startswith("GPU-") for u in args.uuids):
        parser.error("Supply distinct GPU UUIDs")
    report = {"time_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "hostname": socket.gethostname(), "python": sys.executable,
              "requested_uuids": args.uuids, "individual_driver_checks": []}
    report["inventory"] = capture(["nvidia-smi", "--query-gpu=index,uuid,driver_version,memory.used,utilization.gpu", "--format=csv"])
    report["compute_processes"] = capture(["nvidia-smi", "--query-compute-apps=pid,gpu_uuid,used_memory", "--format=csv"])
    for uuid in args.uuids:
        env = dict(os.environ, CUDA_VISIBLE_DEVICES=uuid, CUDA_DEVICE_ORDER="PCI_BUS_ID")
        report["individual_driver_checks"].append({"uuid": uuid, **capture([sys.executable, "-c", DRIVER_PROBE], env)})
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=",".join(args.uuids), CUDA_DEVICE_ORDER="PCI_BUS_ID",
               STSLAB_EXPECTED_DEVICES=str(len(args.uuids)))
    report["combined_compute_check"] = capture([sys.executable, "-c", COMPUTE_PROBE], env)
    report["compute_ready"] = all(r["returncode"] == 0 for r in report["individual_driver_checks"]) and report["combined_compute_check"]["returncode"] == 0
    print(json.dumps(report, indent=2))
    return 0 if report["compute_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
