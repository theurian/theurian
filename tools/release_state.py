"""List the release-state prose a release cut may have made false (#1118).

``uv run --frozen python tools/release_state.py <repo-root>``

Prints ``key<N>\\t<path>:<line>: <text>`` per hit and always exits 0: it is a
reading list for the release-prep PR, not a gate. Keys:

1. every tracked text file: ``unreleased``, minus Keep-a-Changelog headings
2. wrap-tolerant release-state phrases, plus version literals derived from
   ``packages/theurian-core/pyproject.toml`` and the previous ``core-v*`` tag
3. "Core" qualified by a release state
4. release-state words in the newest dated Core CHANGELOG section and the
   plugin CHANGELOG's ``[Unreleased]`` body

Recorded decision (WatchDog): this file and its test are skipped by path in
every key, because they carry the keys' own grammar (14 hits at 539f912b).
Two fixed paths, not an allowlist; it must not grow. Key 4 reads only the two
CHANGELOGs, so the exclusion cannot touch it.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

SELF = ("tools/release_state.py", "tests/unit/tools/test_release_state.py")
CORE_CHANGELOG = "packages/theurian-core/CHANGELOG.md"
PLUGIN_CHANGELOG = "plugins/claude-code/CHANGELOG.md"
SKIP_LINE = "key2\t(no core-v* tag: version-literal sub-keys skipped)"

KEY2_STATIC = (
    r"not\s+yet\s+(?:been\s+)?(?:released|shipped|tagged|published)"
    r"|yet\s+to\s+(?:be\s+)?(?:released|ship|shipped|tagged|published)"
    r"|(?:the\s+)?next\s+(?:core|release|minor|patch|cut)\b"
    r"|upcoming|forthcoming"
    r"|latest\s+(?:core|release|published|tagged)"
    r"|current\s+(?:core\s+)?release"
    r"|(?:will|to)\s+(?:ship|be\s+released|be\s+tagged|land\s+in)"
    r"|(?:core|theurian)\s+(?:on\s+)?main\b"
    r"|main[- ]only|unreleased\s+core|as\s+unreleased"
    r"|newest\s+(?:core|release)"
)
KEY3 = (
    r"\b(?:released|current|development|dev|in-development|this|today.s|main.s|shipped)\s+core\b"
    r"|\bcore\s+(?:on|at)\s+main\b"
    r"|\b(?:no|every|any|the latest|the last)\s+(?:core\s+)?release\s+"
    r"(?:prints|has|carries|ships|includes|does)\b"
)
KEY4 = re.compile(
    r"\b(?:released?|yet|next|will|main|shipped|tag(?:ged)?|cut|after|before|from\s+Core)\b",
    re.I,
)
DATED = re.compile(r"^## \[\d+\.\d+\.\d+\] - \d{4}-\d{2}-\d{2}\s*$")


_SELF_SPEC = tuple(f":!{p}" for p in SELF)


def _git(root: str, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", root, *args],  # noqa: S607 - resolved via PATH
        capture_output=True,
        text=True,
        check=False,
    ).stdout


def _hits(key: str, lines: list[str]) -> list[str]:
    return [f"{key}\t{line}" for line in lines if line]


def key1(root: str) -> list[str]:
    out = _git(
        root, "grep", "-n", "-I", "-i", "-w", "unreleased", "--", ".", *_SELF_SPEC
    ).splitlines()
    kept = [ln for ln in out if not re.search(r":## \[Unreleased\]$|:\[Unreleased\]: ", ln)]
    return _hits("key1", kept)


def key3(root: str) -> list[str]:
    out = _git(
        root, "grep", "-n", "-I", "-i", "-P", KEY3,
        "--", ".", ":!*.theurian/knowledge*", ":!tests/fixtures/*", *_SELF_SPEC,
    ).splitlines()  # fmt: skip
    return _hits("key3", [ln for ln in out if not ln.startswith("docs/work-logs/")])


def _derived(root: str) -> str | None:
    tag = _git(root, "describe", "--tags", "--abbrev=0", "--match", "core-v*").strip()
    try:
        data = tomllib.loads(
            (Path(root) / "packages/theurian-core/pyproject.toml").read_text("utf-8")
        )
        cur = str(data["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None
    if not tag:
        return None
    prev = re.escape(tag.removeprefix("core-v"))
    minor = re.escape(".".join(cur.split(".")[:2]))
    return (
        rf"(?:until|once|when|before)\s+(?:core\s+)?{minor}(?:\.0)?\b"
        rf"|{re.escape(cur)}[.-]?(?:dev|rc|a|b)\d*"
        rf"|released\s+{prev}|{prev}\s+is\s+the|after\s+(?:core\s+)?{prev}"
    )


def key2(root: str) -> list[str]:
    derived = _derived(root)
    pattern = KEY2_STATIC if derived is None else f"{KEY2_STATIC}|{derived}"
    rx = re.compile(rf"(?<![\w-])({pattern})", re.I)
    out = [] if derived else [SKIP_LINE]
    for raw in _git(root, "ls-files", "-z").split("\0"):
        if raw in SELF:
            continue
        try:
            data = (Path(root) / raw).read_bytes() if raw else b"\0"
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", "replace")
        for m in rx.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            start = text.rfind("\n", 0, m.start()) + 1
            end = text.find("\n", m.end())
            end = len(text) if end < 0 else end
            out.append(f"key2\t{raw}:{line}: {re.sub(r'\s+', ' ', text[start:end])[:160]}")
    return out


def _section(lines: list[str], is_start: re.Pattern[str]) -> range:
    begin = next((i + 1 for i, ln in enumerate(lines) if is_start.match(ln)), None)
    if begin is None:
        return range(0)
    end = next((i for i in range(begin, len(lines)) if lines[i].startswith("## [")), len(lines))
    return range(begin, end)


def key4(root: str) -> list[str]:
    out = []
    for path, start in (
        (CORE_CHANGELOG, DATED),
        (PLUGIN_CHANGELOG, re.compile(r"^## \[Unreleased\]\s*$")),
    ):
        try:
            lines = (Path(root) / path).read_text("utf-8").splitlines()
        except OSError:
            continue
        out += [
            f"key4\t{path}:{i + 1}: {lines[i].strip()[:160]}"
            for i in _section(lines, start)
            if KEY4.search(lines[i])
        ]
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:  # noqa: PLR2004 - argv[0] plus the repo root
        print(__doc__)
        return 0
    root = argv[1]
    for fn in (key1, key2, key3, key4):
        for line in fn(root):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
