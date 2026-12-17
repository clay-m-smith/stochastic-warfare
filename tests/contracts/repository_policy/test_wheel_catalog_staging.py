"""The wheel hook must reject an ordinary catalog copy error before issuing identity."""

from pathlib import Path
import runpy
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from stochastic_warfare.build_identity import (
    BUILD_IDENTITY_RELATIVE_PATH,
    PYTHON_DISTRIBUTION_LAYOUT,
    load_verified_build_identity,
)
from stochastic_warfare.build_source import SOURCE_REVISION_FILENAME, write_sdist_input_manifest


HOOK = Path(__file__).resolve().parents[3] / "build_hooks.py"


@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize("copy_result", ["correct", "changed", "omitted", "extra"])
def test_wheel_hook_checks_its_staged_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_result: str,
) -> None:
    # Setuptools is a build-only requirement. Stand in only for its Python
    # package staging; run the actual hook, source resolver and identity writer.
    build_lib = tmp_path / "build/lib"

    class PackageBuild:
        def run(self) -> None:
            (build_lib / "api").mkdir(parents=True)

    hook = tmp_path / HOOK.name
    shutil.copyfile(HOOK, hook)
    monkeypatch.syspath_prepend(str(tmp_path))
    with patch.dict(sys.modules, {
        "setuptools.command.build_py": SimpleNamespace(build_py=PackageBuild),
        "setuptools.command.sdist": SimpleNamespace(sdist=object),
    }):
        command = runpy.run_path(str(hook))["CatalogBuildPy"]()
    command.build_lib = str(build_lib)

    source = tmp_path / "data/labels/sample.yaml"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"label: one\n")
    anchor = source.with_name("other.yaml")
    anchor.write_bytes(b"label: other\n")
    revision = "a" * 40  # Test-only extracted sdist inputs, not a product identity.
    (tmp_path / SOURCE_REVISION_FILENAME).write_text(revision + "\n", encoding="ascii")
    write_sdist_input_manifest(tmp_path, revision, [hook.name, "data/labels/sample.yaml", "data/labels/other.yaml"])
    monkeypatch.delenv("SOURCE_REVISION", raising=False)

    copy = shutil.copy2

    def copy_label(src: Path, dst: Path) -> None:
        if src == source and copy_result == "omitted":
            return
        copy(src, dst)
        if src == source and copy_result == "changed":
            dst.write_bytes(b"label: two\n")  # Same length; size alone is insufficient.
        if src == source and copy_result == "extra":
            copy(src, dst.with_name("extra.yaml"))

    monkeypatch.setattr(shutil, "copy2", copy_label)
    if copy_result == "correct":
        command.run()
        labels = build_lib / "stochastic_warfare/resources/data/labels"
        assert {p.name: p.read_bytes() for p in labels.iterdir()} == {
            source.name: source.read_bytes(),
            anchor.name: anchor.read_bytes(),
        }
        identity = load_verified_build_identity(build_lib)
        assert (identity.artifact_layout, identity.commit) == (PYTHON_DISTRIBUTION_LAYOUT, revision)
    else:
        with pytest.raises(RuntimeError, match="staged catalog"):
            command.run()
        assert not (build_lib / BUILD_IDENTITY_RELATIVE_PATH).exists()
    assert source.read_bytes() == b"label: one\n"
