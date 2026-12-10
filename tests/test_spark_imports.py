"""A DGX Spark install has no MLX, mlx-audio, Transformers or Torch, and Voices still imports and runs there.

This Mac cannot install the Linux set, so each check runs Voices in a child interpreter in which every
distribution installed here that uv.lock does not give a Linux aarch64 install is absent: its top-level
modules are `None` in `sys.modules`, which makes `import` raise `ModuleNotFoundError` and `find_spec`
return `None`, as on a machine without it.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from importlib.metadata import packages_distributions
from pathlib import Path

import pytest
from fakes.engine_installer import installed_engine
from helpers import runtime_closure

APPLE_AND_ENGINE = frozenset({"mlx", "mlx-audio", "mlx-metal", "transformers", "torch"})

ABSENT_ON_SPARK = r"""
import json, sys
absent = json.loads(sys.argv[1])
early = sorted(name for name in sys.modules if name.partition(".")[0] in absent)
if early:
    raise SystemExit(f"already imported before the Spark install was emulated: {early}")
for name in absent:
    sys.modules[name] = None
"""


def _canonical(distribution: str) -> str:
    return re.sub(r"[-_.]+", "-", distribution).lower()


def _absent_on_spark() -> list[str]:
    """Top-level modules this Mac has that a Spark install does not, plus Torch, which neither has."""
    installed = runtime_closure("spark") | {"voices"}
    absent = {"torch"}
    for module, distributions in packages_distributions().items():
        if module.isidentifier() and not any(_canonical(name) in installed for name in distributions):
            absent.add(module)
    return sorted(absent)


def _run_on_spark(
    script: str, *arguments: str, cwd: Path | None = None, home: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``script`` as on a DGX Spark install; ``home`` replaces ``HOME``, so nothing of this user's is read."""
    env = None if home is None else {**os.environ, "HOME": str(home)}
    if env is not None:
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("VOICES_LIBRARY", None)
    return subprocess.run(
        [sys.executable, "-I", "-c", ABSENT_ON_SPARK + script, json.dumps(_absent_on_spark()), *arguments],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        env=env,
    )


def test_linux_install_has_no_apple_or_engine_package_and_the_mac_keeps_its_engine():
    spark, mac = runtime_closure("spark"), runtime_closure("mac")
    assert not spark & APPLE_AND_ENGINE
    assert {"mlx", "mlx-audio", "mlx-metal", "transformers"} <= mac
    assert "torch" not in mac
    # Voices imports huggingface_hub itself; it must not arrive only through the Mac's MLX stack.
    assert "huggingface-hub" in spark
    mac_only = {"mlx", "mlx_audio", "transformers", "torch", "scipy", "tokenizers", "sounddevice"}
    absent = _absent_on_spark()
    if sys.platform == "darwin":
        assert mac_only <= set(absent)
    else:
        assert "torch" in absent
        assert all(importlib.util.find_spec(module) is None for module in mac_only)
    assert not {"voices", "numpy", "pydantic", "huggingface_hub", "fastapi", "typer"} & set(absent)


def test_every_voices_module_imports_without_the_mac_only_packages():
    result = _run_on_spark(
        """
import importlib
from pathlib import Path
import voices
root = Path(voices.__file__).parent
names = sorted(
    ".".join(("voices", *path.relative_to(root).with_suffix("").parts)).removesuffix(".__init__")
    for path in root.rglob("*.py")
    if "__pycache__" not in path.parts
)
failures = {}
for name in names:
    try:
        importlib.import_module(name)
    except Exception as error:
        failures[name] = f"{type(error).__name__}: {error}"
print(json.dumps({"modules": names, "failures": failures}))
"""
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["failures"] == {}
    source = Path(__file__).resolve().parent.parent / "src" / "voices"
    assert len(report["modules"]) == len([path for path in source.rglob("*.py") if "__pycache__" not in path.parts])
    owners = {"voices.home", "voices.cli", "voices.edge.app", "voices.adapter.mlx_qwen", "voices.workflow.design_voice"}
    assert owners <= set(report["modules"])


@pytest.mark.parametrize("arguments", [["--help"], ["--json", "--help"]])
def test_cli_help_runs_without_the_mac_only_packages(arguments):
    result = _run_on_spark(
        "from voices.cli_entrypoint import main\nsys.argv = ['voices', *sys.argv[2:]]\nmain()\n", *arguments
    )
    assert result.returncode == 0, result.stderr
    assert "Usage:" in result.stdout
    assert result.stderr == ""


def test_doctor_on_a_spark_home_reports_the_service_without_the_gpu_host_or_torch(tmp_path):
    """On the Spark, doctor runs without Torch or the Mac's packages and asks no GPU host: no ``serve.py`` exists
    here, and systemd and the listener are stand-ins, so nothing of this Mac's user is read."""
    library, home_dir = tmp_path / "library", tmp_path / "home"
    home_dir.mkdir()
    result = _run_on_spark(
        """
from types import SimpleNamespace
from voices import home
home.sys = SimpleNamespace(platform="linux")
home.platform = SimpleNamespace(machine=lambda: "aarch64")
from voices.spark import service_status, systemctl
from voices.spark.client import Listener
systemctl.run_systemctl = lambda arguments: systemctl.Ran(None, "", "systemctl is not installed here")
service_status.probe = lambda port: Listener(f"http://127.0.0.1:{port}", False, None, None)
service_status.lingering = lambda: None
from voices.cli_entrypoint import main
sys.argv = ["voices", "--json", "doctor", "--library", sys.argv[2]]
main()
""",
        str(library),
        cwd=tmp_path,
        home=home_dir,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["home"] == "spark"
    assert sorted(payload["runtime"]["packages"]) == ["huggingface-hub", "numpy", "pydantic"]
    assert payload["library"]["path"] == str(library.resolve())
    assert payload["library"]["voice_count"] == 0
    assert payload["models"]["hub"] == str(home_dir / ".local/share/dgx/models/hub")
    assert {pin["present"] for pin in payload["models"]["checkpoints"].values()} == {False}
    engine = payload["engine"]
    assert (engine["state"], engine["packages"], engine["interpreter"]) == ("missing", None, None)
    assert engine["path"] == str(home_dir / ".local/share/voices/engines/f-5151-d72545d4dfa8")
    assert (engine["requires_python"], engine["lock_sha256"][:12]) == ("3.14.9", "d72545d4dfa8")
    service = payload["service"]
    assert (service["state"], service["systemd_problem"]) == ("unknown", "systemd cannot be asked about "
                                                                        "voices.service: systemctl is not installed "
                                                                        "here.")  # fmt: skip
    assert service["grant"] == {"recorded": False, "grant": None, "recorded_at": None, "service_pid": None,
                                "problem": None}  # fmt: skip
    assert "compute" not in payload
    assert any(refusal.startswith("The speech engine is not installed: ") and "`voices engine install --wheelhouse "
               in refusal for refusal in payload["refusals"])  # fmt: skip
    assert not (home_dir / ".local/state").exists()  # Doctor creates nothing.


SPARK_HOME = """
from types import SimpleNamespace
from voices import home
home.sys = SimpleNamespace(platform="linux")
home.platform = SimpleNamespace(machine=lambda: "aarch64")
"""


def test_voices_serve_anywhere_but_as_its_units_main_process_is_refused_with_78_and_touches_nothing(tmp_path):
    """The real command, entry point and exit path, run from a terminal: this machine has no cgroup2 mount where
    the unit's place would be, so the service refuses before it takes its lock or makes its state folder."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    script = SPARK_HOME + "from voices.cli_entrypoint import main\nsys.argv = ['voices', 'serve']\nmain()\n"
    result = _run_on_spark(script, cwd=tmp_path, home=home_dir)
    assert result.returncode == 78, result.stderr
    lines = result.stderr.splitlines()
    assert lines[0].startswith("settling: ") and lines[1].startswith("refused: `voices serve` runs on the DGX Spark")
    assert "Start the service with `voices service start`." in result.stderr
    assert os.listdir(home_dir) == []


def test_the_whole_start_runs_without_torch_or_the_macs_packages(tmp_path):
    """Every step up to a listening Studio, on a home with every place in order and no GPU host asked."""
    installed_engine(tmp_path / "engine")
    result = _run_on_spark(
        SPARK_HOME
        + """
import os
import threading
from pathlib import Path
from fastapi.testclient import TestClient
from voices.catalog import SPARK
from voices.spark.places import SparkPlaces
from voices.spark.custody.systemd import UnitFacts
from voices.spark.lane_setup import ENGINES, MAIN
from voices.spark.service import ServiceParts, run_service
tmp = Path(sys.argv[2])
sys.path.append(sys.argv[3])
from custody_tree import Tree
from fakes import hub
tree = Tree(tmp / "tree")
tree.cgroup("service", os.getpid())
tree.process("self", "service")
for pin in SPARK.pins.values():
    hub.whole(tmp / "hub", pin)
(tmp / "web").mkdir()
(tmp / "web/index.html").write_text("<!doctype html>")
places = SparkPlaces(
    library=tmp / "library", outputs=tmp / "outputs", state=tmp / "state", engine=tmp / "engine", hub=tmp / "hub",
    serve_py=tmp / "serve.py", slot_python=Path(sys.executable), notice=tmp / "notice.json", worker_main=MAIN,
    worker_engines=ENGINES, web_dist=tmp / "web",
)
seen, said = [], []
def listen(app, port, stop, serving, stopping):
    with TestClient(app, base_url=f"http://127.0.0.1:{port}") as client:
        serving()
        seen.append(client.get("/api/service").json()["home"])
        seen.append(client.get("/api/ui-config").json()["base_model_id"])
    return True
parts = ServiceParts(
    say=lambda stage, text: said.append(stage), listen=listen, notify=lambda state: True, kernel=tree.kernel,
    environ={"SYSTEMD_EXEC_PID": str(os.getpid()), "INVOCATION_ID": "f" * 32},
    facts=lambda: UnitFacts(os.getpid(), None, "f" * 32), which=lambda name: "/usr/bin/ffmpeg",
)
code = run_service(places, parts, threading.Event())
print(json.dumps({"code": code, "seen": seen, "said": said}))
""",
        str(tmp_path),
        str(Path(__file__).parent),
        home=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "code": 0,
        "seen": ["spark", "Qwen/Qwen3-TTS-12Hz-1.7B-Base"],
        "said": ["settling", "starting", "serving", "stopping"],
    }
