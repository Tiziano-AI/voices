"""A DGX Spark install has no MLX, mlx-audio, Transformers or Torch, and Voices still imports and runs there.

This Mac cannot install the Linux set, so each check runs Voices in a child interpreter in which every
distribution installed here that uv.lock does not give a Linux aarch64 install is absent: its top-level
modules are `None` in `sys.modules`, which makes `import` raise `ModuleNotFoundError` and `find_spec`
return `None`, as on a machine without it.
"""

import json
import re
import subprocess
import sys
from importlib.metadata import packages_distributions
from pathlib import Path

import pytest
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


def _run_on_spark(script: str, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-c", ABSENT_ON_SPARK + script, json.dumps(_absent_on_spark()), *arguments],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def test_linux_install_has_no_apple_or_engine_package_and_the_mac_keeps_its_engine():
    spark, mac = runtime_closure("spark"), runtime_closure("mac")
    assert not spark & APPLE_AND_ENGINE
    assert {"mlx", "mlx-audio", "mlx-metal", "transformers"} <= mac
    assert "torch" not in mac
    # Voices imports huggingface_hub itself; it must not arrive only through the Mac's MLX stack.
    assert "huggingface-hub" in spark
    absent = _absent_on_spark()
    assert {"mlx", "mlx_audio", "transformers", "torch", "scipy", "tokenizers", "sounddevice"} <= set(absent)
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


def test_doctor_does_not_crash_on_a_spark_home(tmp_path):
    """Doctor reports no Spark-specific readiness yet; here it must only run and name the service's packages."""
    library = tmp_path / "library"
    result = _run_on_spark(
        """
from types import SimpleNamespace
from voices import home
home.sys = SimpleNamespace(platform="linux")
home.platform = SimpleNamespace(machine=lambda: "aarch64")
from voices.cli_entrypoint import main
sys.argv = ["voices", "--json", "doctor", "--library", sys.argv[2]]
main()
""",
        str(library),
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert sorted(payload["runtime"]["packages"]) == ["huggingface-hub", "numpy", "pydantic"]
    assert payload["library"]["path"] == str(library.resolve())
    assert payload["library"]["voice_count"] == 0
