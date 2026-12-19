"""A 3.X classifier is a published claim backed by a `core.yml` leg (#1042, 2026-12-07, item 2).

Per job (`test`, `e2e`) this reads the YAML and checks: classifier minors equal the
`python` axis; no matrix `include`/`exclude`; every setup-uv `python-version` is
`${{ matrix.python }}`; no `if:` on a pytest step; well-formed 3.X classifiers.
It does not observe the interpreter a leg runs or whether its failure gates
(#1260: https://github.com/theurian/theurian/issues/1260).
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from typing import Any, cast

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
CLASSIFIER = re.compile(r"Programming Language :: Python :: (3\.\d+)")


def _minor(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@pytest.mark.parametrize("job", ["test", "e2e"])
def test_classifier_minors_equal_the_core_workflow_matrix(job: str) -> None:
    project = tomllib.loads(
        (REPO_ROOT / "packages/theurian-core/pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    classified = {m[1] for c in project["classifiers"] if (m := CLASSIFIER.fullmatch(c))}
    workflow = cast(
        dict[str, Any],
        yaml.safe_load((REPO_ROOT / ".github/workflows/core.yml").read_text(encoding="utf-8")),
    )
    spec = workflow["jobs"][job]
    matrix = spec["strategy"]["matrix"]
    tested = {str(v) for v in matrix["python"]}
    steps = spec["steps"]
    setup = [s for s in steps if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")]
    pytest_steps = [s for s in steps if "pytest" in str(s.get("run", ""))]
    floor = _minor(str(project["requires-python"]).removeprefix(">="))

    claimed = [
        c for c in project["classifiers"] if c.startswith("Programming Language :: Python :: 3")
    ]
    bad = [c for c in claimed if not CLASSIFIER.fullmatch(c)]
    assert not bad, f"malformed classifier: {bad}"
    assert classified, "no Python classifiers found in packages/theurian-core/pyproject.toml"
    assert tested, f"core.yml job {job!r} has an empty python matrix"
    assert not classified - tested, f"{sorted(classified - tested)} not in the {job!r} matrix"
    assert not tested - classified, f"{sorted(tested - classified)} not in the classifiers"
    assert all(_minor(v) >= floor for v in classified), (
        f"classifier below requires-python {project['requires-python']}: {sorted(classified)}"
    )
    assert not {"include", "exclude"} & matrix.keys(), f"{job!r} matrix reshapes its legs"
    assert setup, f"{job!r} has no setup-uv step"
    assert all(s["with"]["python-version"].strip() == "${{ matrix.python }}" for s in setup)
    assert pytest_steps, f"{job!r} has no pytest step"
    assert not [s for s in pytest_steps if "if" in s], f"{job!r} gates a pytest step with if:"
