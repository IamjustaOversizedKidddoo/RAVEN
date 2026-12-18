import sys, os
from pathlib import Path
ROOT = Path(r"D:\REVENANT")
sys.path.insert(0, str(ROOT / "control-plane"))
sys.path.insert(0, str(ROOT))
import revenant  # triggers _load_env_file()
from adapters.base import resolve_runner
print("env REVENANT_RUNNER   =", os.environ.get("REVENANT_RUNNER"))
print("env REVENANT_WSL_DISTRO =", os.environ.get("REVENANT_WSL_DISTRO"))
print("resolve_runner()      =", resolve_runner())
from adapters.recon.httpx_adapter import HTTPXAdapter
from adapters.web.katana_adapter import KatanaAdapter
from adapters.web.nuclei_adapter import NucleiAdapter
from adapters.web.gowitness_adapter import GowitnessAdapter
from adapters.web.ffuf_adapter import FfufAdapter
for A in (HTTPXAdapter, KatanaAdapter, NucleiAdapter, GowitnessAdapter, FfufAdapter):
    try:
        a = A()
        print(f"  {A.__name__:18s} runner={a.runner:6s} distro={a.wsl_distro:12s} is_wsl_mode={a.is_wsl_mode} installed={a.is_installed()}")
    except Exception as e:
        print(f"  {A.__name__:18s} ERROR {type(e).__name__}: {e}")
