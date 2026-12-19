"""The Python minors Core claims to support are the minors CI runs (#1042).

Owner decision 2026-12-07, item 2: a `Programming Language :: Python :: 3.X`
classifier is a published claim, and its only evidence is a `core.yml` leg that
runs 3.X, so the classifiers equal the `python` list of the `test` and of the
`e2e` matrix, each job on its own.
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
    tested = {str(v) for v in workflow["jobs"][job]["strategy"]["matrix"]["python"]}
    floor = _minor(str(project["requires-python"]).removeprefix(">="))

    assert classified, "no Python classifiers found in packages/theurian-core/pyproject.toml"
    assert tested, f"core.yml job {job!r} has an empty python matrix"
    assert not classified - tested, f"{sorted(classified - tested)} not in the {job!r} matrix"
    assert not tested - classified, f"{sorted(tested - classified)} not in the classifiers"
    assert all(_minor(v) >= floor for v in classified), (
        f"classifier below requires-python {project['requires-python']}: {sorted(classified)}"
    )
