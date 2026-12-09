"""The source digest describes installed bytes, not a Git checkout or path."""

import shutil
import sys
from importlib.metadata import PackageNotFoundError, version

from helpers import runtime_closure

from voices import runtime_identity
from voices.home import current_home


def test_source_digest_is_location_independent_and_ignores_generated_content(tmp_path):
    source = tmp_path / "checkout" / "voices"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("VERSION = 1\n")
    (source / "adapter").mkdir()
    (source / "adapter" / "runtime.py").write_text("def run(): return 1\n")
    installed = tmp_path / "different-location" / "site-packages" / "voices"
    shutil.copytree(source, installed)
    (installed / "__pycache__").mkdir()
    (installed / "__pycache__" / "ignored.py").write_text("not source")
    (installed / "reference.wav").write_bytes(b"audio bytes")
    (installed / "web_dist").mkdir()
    (installed / "web_dist" / "ignored.py").write_text("generated web asset")
    assert runtime_identity.source_sha256(source) == runtime_identity.source_sha256(installed)
    (installed / "adapter" / "runtime.py").write_text("def run(): return 2\n")
    assert runtime_identity.source_sha256(source) != runtime_identity.source_sha256(installed)


def test_source_digest_includes_relative_file_names(tmp_path):
    source = tmp_path / "voices"
    source.mkdir()
    path = source / "one.py"
    path.write_text("same bytes")
    first = runtime_identity.source_sha256(source)
    path.rename(source / "two.py")
    assert runtime_identity.source_sha256(source) != first


def test_runtime_identity_reports_current_interpreter_and_selected_packages():
    identity = runtime_identity.get_runtime_identity()
    selected = runtime_identity.SELECTED_RUNTIME_PACKAGES[current_home()]
    assert identity.executable == sys.executable
    assert identity.voices_version == version("voices")
    assert identity.packages == {name: version(name) for name in selected}
    assert identity.package_scope == "selected-runtime-dependencies"
    assert identity.source_sha256 == runtime_identity.get_runtime_identity().source_sha256


def test_mac_identity_keeps_its_engine_packages_and_spark_service_names_only_packages_it_installs():
    """The Mac set is unchanged by the second home; the Spark service never claims MLX or Transformers."""
    selected = runtime_identity.SELECTED_RUNTIME_PACKAGES
    assert selected["mac"] == (
        "huggingface-hub",
        "miniaudio",
        "mlx",
        "mlx-audio",
        "mlx-metal",
        "numpy",
        "pydantic",
        "scipy",
        "tokenizers",
        "transformers",
    )
    assert selected["spark"] == ("huggingface-hub", "numpy", "pydantic")
    assert set(selected["spark"]) <= runtime_closure("spark")


def test_spark_identity_reads_only_the_spark_set(monkeypatch):
    observed: list[str] = []

    def installed_version(name: str) -> str:
        observed.append(name)
        if name in {"mlx", "mlx-audio", "mlx-metal", "transformers", "torch"}:
            raise PackageNotFoundError(name)
        return version(name)

    monkeypatch.setattr(runtime_identity, "current_home", lambda: "spark")
    monkeypatch.setattr(runtime_identity, "version", installed_version)
    identity = runtime_identity.get_runtime_identity()
    assert sorted(identity.packages) == ["huggingface-hub", "numpy", "pydantic"]
    assert observed == ["voices", "huggingface-hub", "numpy", "pydantic"]
