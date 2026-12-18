"""Which ``index_metadata`` columns are read back, per column (ADR-0024 decision 2, #426).

ADR-0024 decision 2 records that a purge copies the published build with
``Connection.backup``, so the new file's ``index_metadata`` inherits the parent's
``index_build_id`` and ``built_at`` until ``_restamp`` overwrites them. The
decision used to say **nothing in ``src/`` reads either back**, which made a copy
that kept the parent's identity "latent rather than broken". #426 split that claim
per column, because one half stopped being true:

- **``index_build_id`` is read back.** ``SqliteIndexStore.add_nodes`` selects it
  out of the file it is writing into, to stamp each summary node with the build it
  belongs to rather than take an argument that could disagree with the file. The
  behaviour half of that is
  ``tests/integration/test_index_build_id_read_back.py``.
- **``built_at`` is written and never read.** For that column the original
  reasoning stands, and this module is what holds it.

**A never-claim needs a scan that can also say yes.** A search for an absence
reports success when it searches nothing, and this one has a second way to be
vacuous: ``metadata()`` does ``SELECT *``, so every column is *fetched* on that
path and the claim is about **consumption**, not about fetching. The scan is
therefore controlled against the shipped source rather than only against synthetic
input: the same pass that reports zero consumers for ``built_at`` must report
consumers for ``index_build_id``, for ``index_schema_version`` and for
``embedding_model``, and must find the ``SELECT *`` the decision's own sentence
rests on. Those are three real positives and a real premise from one scan; a
broken extractor cannot produce them.

**What this scan sees.** Two shapes, over every ``*.py`` in the *imported*
``theurian`` package:

1. **A SQL projection.** A string constant containing ``SELECT <projection> FROM
   index_metadata`` where the projection names the column. ``*`` is recorded as a
   star select and is deliberately **not** a consumer -- that is the distinction
   the decision turns on.
2. **A mapping access naming the key.** ``row["built_at"]``,
   ``metadata().get("built_at")``, ``block.pop("built_at", None)`` -- a string
   constant equal to a column name in subscript or ``get``/``pop`` position,
   whatever the object is. Deliberately over-approximate: an unrelated mapping
   with a colliding key would be a false RED, which costs a read, where a false
   green costs the claim.

**What it cannot see.** Every entry below has a case in
:data:`PROJECTION_CASES` or :data:`KEYED_CASES` asserting the miss, which is what
makes this list checked rather than remembered: a change that closed one of them
turns its case RED and the entry has to move out of this list in the same commit.
The one exception is the last, which is a scope bound rather than a shape and has
nothing to assert against.

Python-side, where a value fetched by ``metadata()``'s ``SELECT *`` is consumed:

- A row consumed **without the key ever being written down** -- ``for column,
  value in store.metadata().items()``, or ``dict(row)`` handed to something
  positional. This is the nearest miss, because ``metadata()`` returns exactly
  such a mapping.
- A key **assembled or indirected at runtime**: ``row["built" + "_at"]``, or a
  column name held in a variable or a tuple.
- **Attribute access** -- ``row.built_at``. ``sqlite3.Row`` offers no attribute
  access and nothing maps this row onto a dataclass today, so the shape does not
  exist in the tree; if one lands, this scan is blind to it.

SQL-side, where the column is named in the statement itself. The schema-qualified,
join-or-CTE and string-formatting entries were found by round-one review; the
delimited-name, outside-the-projection and no-projection entries by round two,
which is the reason this list is now built from cases rather than from what the
last reader remembered:

- A **schema-qualified table**: ``FROM main.index_metadata``. The projection
  pattern requires the bare table name directly after ``FROM``.
- ``index_metadata`` reached through a **join or a CTE** rather than named by the
  ``FROM`` the projection belongs to -- ``WITH m AS (SELECT * FROM
  index_metadata) SELECT built_at FROM m``, or ``FROM nodes JOIN index_metadata
  im`` with ``im.built_at`` in the projection. The inner ``SELECT *`` is still
  seen; the outer ``built_at`` is not.
- A statement **assembled by string formatting**: an f-string reaches this as its
  literal fragments, and ``"SELECT {} FROM index_metadata".format(...)`` reaches
  it with a placeholder where the column goes. Neither constant carries the
  finished statement.
- A **delimited table name**: ``FROM "index_metadata"`` or ``FROM
  [index_metadata]``. SQLite accepts both and the pattern requires the bare name.
- The column consumed **outside the projection** -- ``WHERE built_at > ?``,
  ``ORDER BY built_at``, ``GROUP BY built_at``, ``HAVING max(built_at) < ?``.
  Each of those reads the column as surely as selecting it does; the scan only
  resolves what sits between ``SELECT`` and ``FROM``.
- A statement **with no projection at all**: ``DELETE FROM index_metadata WHERE
  built_at < ?`` keys a delete on the column and matches nothing here.
- Anything outside the imported package: ``tools/``, ``plugins/`` and the tests
  themselves are not scanned, the same bound ``test_config_key_call_sites.py`` and
  ``test_network_call_sites.py`` each record for their own.

**The last two families are left open on purpose, and this is the record of that
decision.** Reading the clause tail after ``FROM index_metadata`` would catch
them, and it is a different scan rather than a wider one: a column in a ``WHERE``
is a *filter*, a column in a ``DELETE`` is a *key*, and neither is the "consumes
the value" that ADR-0024 decision 2's second bullet is about. Deciding which of
those counts is a decision the decision itself has not taken, so the shapes are
pinned as misses instead, where the next reader can see both the gap and the
question.

**What the scan does see that is easy to mistake for a miss.** A scalar subquery
in a non-projection position -- ``UPDATE nodes SET x = (SELECT built_at FROM
index_metadata)`` -- **is** reported as a consumer, because the inner ``SELECT``
matches on its own terms, and that is the right answer: the value leaves the
table. Its case is in :data:`PROJECTION_CASES` with the writes.

It is a floor on the review a new consumer gets, not a proof that one cannot
exist.

**The column population is derived from the DDL**, not transcribed: the
``index_metadata`` ``CREATE TABLE`` in ``index_schema.py`` is parsed, so a column
added to the table is a column this module is about from the moment it exists. A
hand-written list would leave a new column unwatched while every test here stayed
green -- the ``_swept_modules`` finding in ``test_adr_0018_claims.py``, in the
shape a schema takes.

Pure in the sense the other structural tests are: it parses the shipped ``.py``
files as text and opens no database, no socket, and no temporary directory.
"""

from __future__ import annotations

import ast
import pathlib
import re
from collections.abc import Iterator, Sequence
from typing import Final

import pytest

import theurian
from theurian.infrastructure.sqlite.index_schema import INDEX_DDL

pytestmark = pytest.mark.unit

#: The package as *imported*, not a path relative to this file -- the reckoning
#: ``test_config_key_call_sites.py``, ``test_gate_call_sites.py`` and
#: ``test_network_call_sites.py`` all use, and for the same reason: a hand-built
#: relative path can drift from the installed package and would then scan a
#: directory with no consumer in it whatever the source did.
SRC: Final = pathlib.Path(theurian.__file__).resolve().parent

#: ``parents[4]`` is ``.../tests/unit/`` → ``tests`` → ``theurian-core`` →
#: ``packages`` → repo root.
REPO_ROOT: Final = pathlib.Path(__file__).resolve().parents[4]

ADR_0024: Final = REPO_ROOT / "docs" / "adr" / "0024-a-purge-is-a-build.md"

#: The ``index_metadata`` table's body in :data:`INDEX_DDL`.
#:
#: Non-greedy up to ``);``, which is what makes the inner ``CHECK (id = 1)``
#: harmless: its closing parenthesis is followed by a comma, not a semicolon.
_METADATA_TABLE: Final = re.compile(
    r"CREATE\s+TABLE\s+index_metadata\s*\((?P<body>.*?)\)\s*;",
    re.IGNORECASE | re.DOTALL,
)

#: Words that open a table constraint rather than a column. Without this a
#: ``PRIMARY KEY (a, b)`` line would be read as a column named ``primary``.
_CONSTRAINT_KEYWORDS: Final = frozenset(
    {"primary", "foreign", "unique", "check", "constraint", "key"}
)

#: A projection over ``index_metadata``, **bounded to a single statement and to a
#: single ``SELECT``**. ``DOTALL`` because a SQL string in this codebase is
#: routinely written across implicitly concatenated literals, which the parser
#: folds into one constant that may carry newlines.
#:
#: The tempered body -- no ``;``, and no ``SELECT`` or ``FROM`` inside the
#: projection -- is what keeps a *second* statement in the same constant from
#: being read into the first one's projection. With a plain ``.*?`` under
#: ``DOTALL``, ``"SELECT built_at FROM nodes UNION SELECT * FROM index_metadata"``
#: reports ``built_at`` as a column selected out of ``index_metadata``, which it
#: is not: the span from the first ``SELECT`` runs through ``FROM nodes UNION
#: SELECT *`` to the second ``FROM index_metadata``. That is the same
#: swallow-the-span defect the per-constant application below records, one level
#: down, and it is a false *consumer* -- the direction that makes
#: :func:`test_no_shipped_module_consumes_index_metadata_built_at` RED for a
#: reason that is not true.
_SELECT_FROM_METADATA: Final = re.compile(
    r"\bSELECT\b(?P<projection>(?:(?!\b(?:SELECT|FROM)\b)[^;])*?)\bFROM\s+index_metadata\b",
    re.IGNORECASE | re.DOTALL,
)

#: ``DISTINCT``/``ALL`` opens a projection and is not a column. Stripped from the
#: whole projection rather than per item, because that is where SQL puts it.
_LEADING_QUANTIFIER: Final = re.compile(r"^\s*(?:DISTINCT|ALL)\b", re.IGNORECASE)

#: An explicit alias and everything after it. ``SELECT built_at AS made`` names
#: ``built_at``; ``made`` is what the caller calls it, not a column of the table.
_ALIAS_TAIL: Final = re.compile(r"\bAS\b.*$", re.IGNORECASE | re.DOTALL)

#: A possibly table-qualified SQL name.
_IDENTIFIER: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")

#: Mapping accessors that take the key as their first positional argument.
_KEYED_ACCESSORS: Final = frozenset({"get", "pop", "setdefault"})


def _index_metadata_columns() -> tuple[str, ...]:
    """The ``index_metadata`` columns, parsed out of the shipped DDL.

    Read from :data:`INDEX_DDL` rather than transcribed, so that the population
    this module reasons about is the table the product actually creates. A
    transcribed list stays green when a column is added, renamed or dropped, which
    is precisely when ADR-0024 decision 2's per-column claim needs re-deriving.
    """
    match = _METADATA_TABLE.search(INDEX_DDL)
    assert match is not None, "INDEX_DDL no longer creates an `index_metadata` table"

    columns: list[str] = []
    for line in match.group("body").splitlines():
        stripped = line.strip().rstrip(",")
        if not stripped or stripped.startswith("--"):
            continue
        name = stripped.split()[0]
        if name.lower() in _CONSTRAINT_KEYWORDS or not name.isidentifier():
            continue
        columns.append(name)
    return tuple(columns)


def _projection_columns(item: str) -> Iterator[str]:
    """The column names one comma-separated projection item refers to.

    Four shapes, and each is a case in :data:`PROJECTION_CASES`:

    * ``*`` (or ``t.*``) yields ``*``, never the columns it stands for. A star
      select fetches every column and consumes none, which is the distinction the
      decision turns on.
    * A bare or table-qualified name yields its last dotted component, so
      ``index_metadata.built_at`` reads as ``built_at``.
    * An alias is dropped rather than reported: ``built_at AS made`` yields
      ``built_at``, and a bare alias (``built_at made``) does the same, because
      only the *first* name of a plain item is taken.
    * A function application yields every name it encloses and not the function:
      ``COUNT(built_at)`` is a consumer of ``built_at``, and it read as the
      literal string ``COUNT(built_at)`` until round one. ``COUNT(*)`` yields
      nothing, which is right -- a row count reads no column.

    An identifier immediately followed by ``(`` is the function, not a column, so
    an aggregate this code has never heard of still gives up its argument.
    """
    expression = _ALIAS_TAIL.sub("", item).strip()
    if expression == "*" or expression.endswith(".*"):
        yield "*"
        return

    names = [
        match
        for match in _IDENTIFIER.finditer(expression)
        if not expression[match.end() :].lstrip().startswith("(")
    ]
    if not names:
        return
    for match in names if "(" in expression else names[:1]:
        yield match.group().split(".")[-1]


def _projection_names(source: str) -> Iterator[str]:
    """Every column a ``SELECT ... FROM index_metadata`` in ``source`` names.

    Per-item resolution is :func:`_projection_columns`; this is the part that
    decides *which* text is a projection at all.

    **Applied to one string constant at a time, never to the module text**, and
    that is the difference between a scan and a coincidence. Run over raw source
    with ``DOTALL``, the pattern matches from *any* ``SELECT`` in the file to the
    next ``FROM index_metadata`` however many hundred lines later, and reads
    every column name in between as a projection. Measured: deleting
    ``add_nodes``'s real ``SELECT index_build_id`` left this reporting
    ``index_build_id`` as consumed anyway, because the span from a later
    ``SELECT`` to ``metadata()``'s ``SELECT *`` swallowed the ``INSERT INTO
    nodes`` column list. The control that is supposed to prove the scan can see
    would then have been satisfied by the accident rather than by the reader.

    **And never across a statement boundary inside one constant**, which is the
    same defect at the next scale down and is what :data:`_SELECT_FROM_METADATA`
    now forbids: one constant holding ``SELECT ... FROM nodes; SELECT * FROM
    index_metadata``, or the two arms of a ``UNION``, used to have the first
    statement's projection read into the second statement's table.

    Implicit concatenation is folded by the parser into a single constant, so a
    SQL string written across five adjacent literals arrives here whole. An
    f-string or a ``.format`` call does not, and a query assembled that way is
    outside what this reads -- recorded in the module docstring with the rest.
    """
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        for match in _SELECT_FROM_METADATA.finditer(node.value):
            projection = _LEADING_QUANTIFIER.sub("", match.group("projection"))
            for item in projection.split(","):
                yield from _projection_columns(item)


def _keyed_names(source: str) -> Iterator[str]:
    """Every string constant ``source`` uses as a mapping key.

    Subscripts (``row["built_at"]``) and the keyed accessors
    (``metadata().get("built_at")``) are the two shapes a column read out of
    :meth:`~theurian.infrastructure.sqlite.index_store.SqliteIndexStore.metadata`
    can take today. The object is not inspected -- a scan that tried to prove the
    receiver was an index-metadata mapping would need type inference, and would
    fail open on exactly the indirection a real consumer introduces.
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            if isinstance(node.slice.value, str):
                yield node.slice.value
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _KEYED_ACCESSORS
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            yield node.args[0].value


def _consumers(columns: frozenset[str]) -> dict[str, set[str]]:
    """Every module that names one of ``columns`` as a projection or a mapping key.

    Keyed by column so a failure names the column and the modules, not a count.
    ``*`` rides along under its own key, which is why the parameter is a set of
    names rather than the tuple from the DDL.
    """
    found: dict[str, set[str]] = {column: set() for column in columns}
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        module = path.relative_to(SRC).as_posix()
        for name in (*_projection_names(source), *_keyed_names(source)):
            if name in found:
                found[name].add(module)
    return found


def _metadata_call_modules() -> set[str]:
    """Every module calling a no-argument ``.metadata()``.

    ADR-0024 decision 2 says ``metadata()`` has *two* callers and that neither
    reads ``built_at``. The second half is what :func:`_consumers` holds; this is
    the first. It matches by name and cannot tell an index store's ``metadata()``
    from any other object's, which over-approximates in the RED direction.
    """
    modules: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "metadata"
                and not node.args
                and not node.keywords
            ):
                modules.add(path.relative_to(SRC).as_posix())
    return modules


# -- The scanner, which the absence pin below is worthless without ------------

#: One case per shape the scan claims to see, and per shape it claims to let past.
#:
#: The negatives carry the load. ``SELECT *`` is the one that decides the claim's
#: meaning: the value *is* fetched there, and reading that as a consumer would
#: make ADR-0024's per-column split unstateable. The ``INSERT``/``UPDATE`` cases
#: are the writes the column has -- ``create``'s INSERT and ``_restamp``'s UPDATE
#: both name ``built_at`` -- and a scan that counted a write as a read would be
#: RED on a clean tree with no honest way back to green.
PROJECTION_CASES: Final[tuple[tuple[str, frozenset[str]], ...]] = (
    ('"SELECT built_at FROM index_metadata WHERE id = 1"', frozenset({"built_at"})),
    (
        '"SELECT index_build_id, built_at FROM index_metadata"',
        frozenset({"index_build_id", "built_at"}),
    ),
    ('"select index_metadata.built_at from index_metadata"', frozenset({"built_at"})),
    ('"SELECT built_at AS made FROM index_metadata"', frozenset({"built_at"})),
    ('"SELECT * FROM index_metadata WHERE id = 1"', frozenset({"*"})),
    # -- writes, which name the column and do not read it --------------------
    (
        '"INSERT INTO index_metadata (id, built_at) VALUES (1, ?)"',
        frozenset(),
    ),
    ('"UPDATE index_metadata SET built_at = ? WHERE id = 1"', frozenset()),
    # A write to another table whose value comes *out of* this one is a read of
    # this one, and the inner SELECT is matched on its own terms.
    (
        '"UPDATE nodes SET stamped_at = (SELECT built_at FROM index_metadata)"',
        frozenset({"built_at"}),
    ),
    # -- another table's column of the same name -----------------------------
    ('"SELECT built_at FROM findings_metadata WHERE id = 1"', frozenset()),
    # -- projections that are not a bare column name -------------------------
    # Each of these was read wrong until round one. `DISTINCT` and `COUNT(...)`
    # came back as the literal tokens `DISTINCT built_at` and `COUNT(built_at)`,
    # so a real consumer written either way was invisible to the pin below.
    ('"SELECT DISTINCT built_at FROM index_metadata"', frozenset({"built_at"})),
    ('"SELECT COUNT(built_at) FROM index_metadata"', frozenset({"built_at"})),
    (
        '"SELECT MAX(index_metadata.built_at) AS newest FROM index_metadata"',
        frozenset({"built_at"}),
    ),
    # A row count reads no column, so it is not a consumer of one.
    ('"SELECT COUNT(*) FROM index_metadata WHERE id = 1"', frozenset({})),
    # -- a second statement in the same constant -----------------------------
    # Both of these reported `built_at` before the statement-boundary guard: the
    # span from the first `SELECT` ran through `FROM nodes` to the *second*
    # `FROM index_metadata`, so a column selected out of another table read as a
    # column selected out of this one. That is a false consumer, which reddens
    # the absence pin for a reason that is not true.
    (
        '"SELECT built_at FROM nodes UNION SELECT * FROM index_metadata"',
        frozenset({"*"}),
    ),
    (
        '"SELECT built_at FROM nodes; SELECT * FROM index_metadata WHERE id = 1"',
        frozenset({"*"}),
    ),
    # -- recorded blind spots, asserted rather than only described -----------
    # The module docstring lists what this cannot see; these cases pin the SQL
    # half of that list so it stays checked. A schema-qualified table name, a
    # table reached through a CTE, and a table reached through a JOIN alias all
    # leave `FROM index_metadata` unmatched by the projection that consumes the
    # column, so a consumer written any of those ways passes. The CTE case still
    # reports the inner `SELECT *`, which is why its expectation is `*` and not
    # the empty set.
    ('"SELECT built_at FROM main.index_metadata WHERE id = 1"', frozenset()),
    (
        '"WITH m AS (SELECT * FROM index_metadata) SELECT built_at FROM m"',
        frozenset({"*"}),
    ),
    ('"SELECT im.built_at FROM nodes JOIN index_metadata im ON 1 = 1"', frozenset()),
    # A delimited table name. SQLite accepts both spellings; the pattern demands
    # the bare identifier straight after `FROM`, so either hides the projection.
    ("'SELECT built_at FROM \"index_metadata\" WHERE id = 1'", frozenset()),
    ('"SELECT built_at FROM [index_metadata] WHERE id = 1"', frozenset()),
    # -- the column consumed outside the projection --------------------------
    # Round two. Each of these reads `built_at` as surely as selecting it does,
    # and the scan resolves only what sits between `SELECT` and `FROM`, so each
    # reports the projected column and misses the consumed one. Closing this
    # would mean reading the clause tail, which is a different question -- see
    # the module docstring, which records the decision rather than the gap alone.
    ('"SELECT id FROM index_metadata WHERE built_at > ?"', frozenset({"id"})),
    ('"SELECT id FROM index_metadata ORDER BY built_at DESC"', frozenset({"id"})),
    (
        '"SELECT COUNT(*) FROM index_metadata GROUP BY built_at HAVING COUNT(*) > 1"',
        frozenset(),
    ),
    # A statement with no projection at all, keyed on the column.
    ('"DELETE FROM index_metadata WHERE built_at < ?"', frozenset()),
    # -- a statement the constant never carries whole ------------------------
    # An f-string reaches the AST as its literal fragments, neither of which holds
    # a `SELECT ... FROM index_metadata`; `.format` reaches it with a placeholder
    # where the column name goes, and a placeholder is not an identifier.
    ('sql = f"SELECT {column} FROM index_metadata WHERE id = 1"', frozenset()),
    ('sql = "SELECT {} FROM index_metadata".format(column)', frozenset()),
    # -- two statements, and the span between them ---------------------------
    # The regression this case exists for, measured rather than imagined: with
    # the pattern applied to module text instead of to one string constant at a
    # time, `DOTALL` let the first `SELECT` reach the *later* `FROM
    # index_metadata` and read everything in between as a projection. Deleting
    # `add_nodes`'s real `SELECT index_build_id` then left the scan still
    # reporting `index_build_id` as consumed, out of an unrelated INSERT column
    # list -- a control satisfied by the accident rather than by the reader.
    (
        'a = c.execute("SELECT node_id FROM nodes")\n'
        "built_at = None\n"
        'b = c.execute("INSERT INTO nodes (index_build_id) VALUES (?)")\n'
        'd = c.execute("SELECT * FROM index_metadata WHERE id = 1")\n',
        frozenset({"*"}),
    ),
)

#: One case per mapping-key shape, and per shape that is not one.
KEYED_CASES: Final[tuple[tuple[str, frozenset[str]], ...]] = (
    ('made = row["built_at"]', frozenset({"built_at"})),
    ('made = store.metadata().get("built_at")', frozenset({"built_at"})),
    ('made = block.pop("built_at", None)', frozenset({"built_at"})),
    # -- shapes that name no key --------------------------------------------
    ("made = row[0]", frozenset()),
    ("made = row[column]", frozenset()),
    ("made = store.metadata().get(column)", frozenset()),
    ('"""`built_at` records when that was made."""', frozenset()),
    # -- the recorded Python-side blind spots, asserted rather than described -
    # The nearest miss of all: `metadata()` returns a mapping, and a consumer
    # that walks it never writes the key down. Round two added the other two --
    # a key built at runtime reaches the AST as a `BinOp` rather than a constant,
    # and attribute access names no key at all.
    ("for column, value in store.metadata().items(): pass", frozenset()),
    ('made = row["built" + "_at"]', frozenset()),
    ("made = row.built_at", frozenset()),
)


@pytest.mark.parametrize(
    ("source", "expected"),
    PROJECTION_CASES,
    ids=[case[0][:60] for case in PROJECTION_CASES],
)
def test_the_projection_scan_reads_a_select_and_not_a_write(
    source: str, expected: frozenset[str]
) -> None:
    """RED means the SQL half stopped resolving, so the absence pin passes over nothing.

    A pin whose expected result is the empty set cannot tell a clean tree from a
    dead extractor. Every shape the scan claims to catch is asserted here, and
    every shape it claims to let past is asserted to yield nothing -- most of all
    ``SELECT *``, which is what the column claim is *about*: the value is fetched
    on that path and consumed by nobody, and a scan that could not say so would
    make ADR-0024 decision 2's per-column split impossible to state.
    """
    found = set(_projection_names(source))

    assert found == set(expected), (
        f"the projection scan read {source} as {sorted(found)}, expected "
        f"{sorted(expected)}. The scanner is broken, not the product: fix "
        f"`_projection_names` before trusting a green result from "
        f"`test_no_shipped_module_consumes_index_metadata_built_at`."
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    KEYED_CASES,
    ids=[case[0][:60] for case in KEYED_CASES],
)
def test_the_mapping_key_scan_reads_a_named_key_and_not_an_indirect_one(
    source: str, expected: frozenset[str]
) -> None:
    """RED means the Python half stopped resolving, so the absence pin passes over nothing.

    The negatives are the recorded blind spots made explicit rather than merely
    described: ``row[column]`` and ``metadata().get(column)`` yield nothing here
    **on purpose**, and that is the shape a future consumer of ``built_at`` could
    take without this module noticing. Asserting it is what keeps the module
    docstring's limits honest instead of aspirational.
    """
    found = set(_keyed_names(source))

    assert found == set(expected), (
        f"the mapping-key scan read {source!r} as {sorted(found)}, expected "
        f"{sorted(expected)}. The scanner is broken, not the product: fix "
        f"`_keyed_names` before trusting a green result from "
        f"`test_no_shipped_module_consumes_index_metadata_built_at`."
    )


# -- The fact: which columns have a consumer ---------------------------------


def test_the_index_metadata_columns_are_derived_from_the_shipped_ddl() -> None:
    """The population control, asserted before the search that rests on it.

    ADR-0024 decision 2 is a claim about two named columns of one table. If the
    DDL parse returns nothing -- a renamed table, a reformatted ``CREATE TABLE``,
    a move to a builder that no longer emits SQL text -- then every column-keyed
    assertion below iterates over an empty set and reports "no consumer found"
    about a table it never located.

    The three named columns are required because the decision, the ``metadata()``
    contract and this module's own controls each rest on one of them: ``built_at``
    is the claim, ``index_build_id`` is the inverse claim, and
    ``embedding_model`` is the live control proving the mapping-key half resolves
    against real source.
    """
    columns = _index_metadata_columns()

    assert columns, "no `index_metadata` columns were parsed out of INDEX_DDL"
    for required in ("built_at", "index_build_id", "embedding_model"):
        assert required in columns, (
            f"`index_metadata` no longer declares `{required}`, which ADR-0024 "
            f"decision 2 reasons about by name: {list(columns)}"
        )


def test_no_shipped_module_consumes_index_metadata_built_at() -> None:
    """RED means ``built_at`` gained a consumer -- and ADR-0024 decision 2 must say so.

    The claim: ``built_at`` is written by ``create`` and by ``_restamp`` and read
    by nothing, so a purge copy that kept the parent's timestamp until the restamp
    lands is latent rather than broken. The moment something consumes it, the
    decision's second bullet is false and the copy's inherited timestamp is a fact
    some caller can act on.

    **The same pass carries its own controls, from the shipped source.** A scan
    that resolved nothing would report this absence identically, so the assertions
    below require the scan to *find* the consumers the decision names --
    ``index_build_id`` (``add_nodes``), ``index_schema_version``
    (``schema_version``), ``embedding_model`` (``metadata().get`` in
    ``retrieval_service`` and ``withdrawal_purge``) -- and to find the ``SELECT *``
    that makes "fetched but not consumed" the right description of ``built_at``.
    Those controls run first, for the ordering reason
    ``test_adr_0018_claims.py`` records: a premise checked inside the loop it
    guards asserts nothing when the loop is empty.

    What this cannot see is in the module docstring and is not small: a ``SELECT
    *`` row consumed without naming the key would pass.
    """
    columns = frozenset(_index_metadata_columns())
    consumers = _consumers(columns | {"*"})

    named = {"built_at", "index_build_id", "index_schema_version", "embedding_model"}
    assert named <= consumers.keys(), (
        f"`index_metadata` no longer declares {sorted(named - consumers.keys())}, which "
        f"this pin and ADR-0024 decision 2 both reason about by name. Renaming or "
        f"dropping a column the decision cites is a documentation change: see "
        f"`test_the_index_metadata_columns_are_derived_from_the_shipped_ddl`"
    )

    assert consumers["*"], (
        "no `SELECT * FROM index_metadata` remains in the shipped package, so the "
        "SQL half of this scan matched nothing -- and ADR-0024 decision 2's "
        "`metadata() does SELECT *, so the value is fetched` no longer describes "
        "the code"
    )
    for control in ("index_build_id", "index_schema_version", "embedding_model"):
        assert consumers[control], (
            f"the scan found no consumer of `{control}`, which the shipped source "
            f"does have. The scanner is broken, not the product: a pass that "
            f"resolves nothing reports `built_at` as unconsumed for the wrong reason"
        )

    assert not consumers["built_at"], (
        f"`index_metadata.built_at` now has a consumer: "
        f"{sorted(consumers['built_at'])}.\n\n"
        f"ADR-0024 decision 2's second bullet says it is written and never read, "
        f"which is what makes a purge copy's inherited timestamp latent rather than "
        f"broken. A consumer makes that false: `Connection.backup` carries the "
        f"parent's `built_at` into the new file and `index_purge._restamp` is what "
        f"overwrites it, so whatever reads the column has to be correct across that "
        f"window. Correct the decision in the same change that adds the reader."
    )


def test_the_metadata_reader_still_has_the_two_callers_the_decision_names() -> None:
    """RED means a third caller of ``metadata()`` appeared, or one of the two left.

    ADR-0024 decision 2 bounds its ``built_at`` claim with a count: "``metadata()``
    does ``SELECT *``, so the value is fetched, but neither of its two callers
    (``retrieval_service.py``, ``withdrawal_purge.py``) reads that key". The
    per-column scan above holds "does not read the key"; this holds "two callers",
    which is the half a reader checks the sentence against.

    Matched by method name, so it cannot tell an index store's ``metadata()`` from
    any other object's -- an over-approximation in the RED direction, which costs
    a read rather than the claim.
    """
    callers = _metadata_call_modules()

    assert callers == {"application/retrieval_service.py", "application/withdrawal_purge.py"}, (
        f"the no-argument `.metadata()` call sites in the shipped package are "
        f"{sorted(callers)}, not the two ADR-0024 decision 2 names. A new caller "
        f"must be checked against the `built_at` claim and the sentence corrected "
        f"in the same change; a missing one means the sentence describes code that "
        f"is gone."
    )


# -- The prose: what ADR-0024 decision 2 says about each column ---------------

#: Leading Markdown blockquote markers, however deeply nested. Stripped before
#: block detection, so the dated correction note reads as one paragraph rather
#: than as eleven single-line ones -- the same reason
#: ``test_raptor_config_claims.py`` strips them.
_BLOCKQUOTE_MARKERS: Final = re.compile(r"^(?:[ \t]*>)+[ \t]?")

#: A line that begins a new block rather than continuing the one above it,
#: applied after the markers are stripped. Copied from ``test_setup_claims.py``,
#: whose docstring records why a scan that stops at every newline and a scan that
#: ignores newlines are both wrong.
_BLOCK_START: Final = re.compile(r"[ \t]*(?:#{1,6}\s|[-*+]\s|\d+\.\s|\||```|---\s*$)")

#: The dated correction note, keyed on the issue that owns it. Its whole job is to
#: quote the retracted sentence, so a scan that read the quotation would report
#: the amendment that fixed the defect as the defect -- the trap
#: ``test_adr_0018_claims.py`` records for ``_decision_point_two``.
_CORRECTION_NOTE: Final = re.compile(r"\bissues/426\b", re.IGNORECASE)

#: An HTML comment, removed before a positive pin reads Decision point 2 --
#: **closed or not**.
#:
#: Markdown renders nothing inside one, so a decision whose sentences live in a
#: comment is a silent decision that a substring pin over raw text still passes.
#: The second alternative is round two's E2: a ``<!--`` that is never closed opens
#: an HTML block running to the next line carrying ``-->`` or, if there is none,
#: to the end of the document. Measured on ADR-0024 with such a marker inserted
#: above decision 2 -- with a pattern demanding the closing delimiter,
#: :func:`_decision_two` still found its region and the suite passed over a
#: decision the page did not show. The closed form is tried first, so a real
#: comment ends at its own ``-->``, and
#: :func:`test_adr_0024_carries_no_html_comment_today` holds the claim that this
#: pattern is a no-op on the shipped document. ``test_raptor_config_claims.py``
#: takes the same closure and carries the rest of the measurement.
_HTML_COMMENT: Final = re.compile(r"<!--.*?-->|<!--.*", re.DOTALL)

#: Bold markers, removed before :data:`_QUOTED_RETRACTION` looks for italic
#: spans: ``**bold**`` would otherwise read as an italic span, and a live
#: reassertion written in bold inside a note would be excised with the
#: quotations.
_BOLD: Final = re.compile(r"\*\*")

#: A single emphasis marker, removed from every paragraph after the excision so
#: that an italicised word is scanned as the word. ``\breads\b\s+`` does not
#: match ``*reads*``, and ``\breads\b\s+(?:either|both|them)`` does not match
#: ``reads *either*``, so a live reassertion italicised anywhere across its own
#: verb or object was invisible whatever the exclusion did (round two).
#:
#: **Scannability is all it buys, and in particular it does not close E1.** The
#: strip runs *after* :data:`_QUOTED_RETRACTION` — :func:`_scanned` is where the
#: order is — so the excision reads every asterisk the paragraph carries,
#: ``SELECT *`` included. :data:`_CODE_SPAN` is what closes E1, and moving this
#: strip ahead of the excision instead would make ADR-0008's italic quotation read
#: as a live reassertion, because a quotation whose markers are already gone is
#: one the excision can no longer find. ``test_raptor_config_claims.py`` carries
#: the measurement; its twin of this comment claimed the opposite from
#: ``5d97f93`` until round three, which is H-1.
_EMPHASIS: Final = re.compile(r"\*")

#: An inline code span, matched by its own backtick fence.
#:
#: **The asterisks inside one are neutralised before :data:`_QUOTED_RETRACTION`
#: runs**, which is round three's H-1 remedy. CommonMark cannot open emphasis from
#: inside a code span, so the ``*`` of ``SELECT *`` is a character and never a
#: delimiter — while the excision's italic alternative ``\*[^*]+\*`` read the
#: asterisks of two such spans as one italic run and threw away the live
#: reassertion between them, whenever a retraction verb sat within forty
#: characters of the first. That matters most here of all, because ``SELECT *`` is
#: the phrase ADR-0024 decision 2 is written around: two of them in one paragraph
#: is the ordinary case, not a contrived one, and the decision writes them in code
#: markup, which is where this remedy reaches.
#:
#: The fence is back-referenced rather than fixed at one backtick, so a span
#: written with a double fence is still one span.
#:
#: **The pairing is an approximation and an unbalanced backtick breaks it both
#: ways** — measured in ``test_raptor_config_claims.py``, which carries the
#: probes, and the dangerous direction is the first:
#:
#: * a stray backtick can pair with a real span's *opening* one, leaving that
#:   span's asterisk exposed and the verb-led E1 hidden again — a **false green**,
#:   which is this remedy failing to reach a shape rather than breaking one it
#:   used to reach, since before it every asterisk was exposed;
#: * or it can pair across a real italic marker and delete it, leaving a quotation
#:   unexcised and reported — a false RED, the same direction as
#:   :data:`FALSE_RED_RESIDUE_CASES`.
#:
#: :func:`test_every_block_the_exclusion_runs_on_pairs_its_backticks` is what
#: bounds the first on the shipped decision.
_CODE_SPAN: Final = re.compile(r"(?P<fence>`+).+?(?P=fence)", re.DOTALL)

#: The verbs a dated note uses to introduce the sentence it retracts. ``read``
#: and ``reads`` are absent for the reason :data:`_QUOTED_RETRACTION` records.
_RETRACTION_LEAD: Final = (
    r"said|says|say|stated|states|quoted|quotes|carried|carries|asserted|asserts"
    r"|claimed|claims|wrote"
)

#: A quoted span a retraction verb introduces inside a dated correction note.
#:
#: The exclusion this feeds used to skip the whole note paragraph, which bought a
#: blind spot the size of the note: round-one mutation A7 put a *live*
#: reassertion inside ADR-0024's correction note and nothing saw it, while the
#: same sentence one paragraph away was caught. Excising *every* quoted span
#: closed A7 and bought a smaller blind spot of the same kind -- round two's E1
#: put a live reassertion between the asterisks of two ``SELECT *`` spans and the
#: full-suite mutation run reported it SURVIVED, in a document whose own decision
#: is *about* ``SELECT *``.
#:
#: So the excision is scoped to a quotation a retraction verb introduces. ADR-0024's
#: note quotes in double quotes after ``said`` and ADR-0008's decision-10 note in
#: italics after ``said``, so both stay excised; a quoted span with no retraction
#: verb in front of it is the note talking.
#:
#: **Verb-scoping did not close E1; it made E1 need a verb, and round three
#: measured that.** *The note says ``metadata()`` does ``SELECT *``, and nothing
#: in ``src/`` reads either back today* was hidden on ``ee9b5c4`` in exactly the
#: way the round-two probe was. :data:`_CODE_SPAN` is what closes it, by
#: neutralising the asterisks inside inline code spans before this pattern reads
#: them; :data:`NOTE_EXCLUSION_CASES` carries both verb-led shapes.
#:
#: ``read``/``reads`` are excluded from the lead because they are the verb of the
#: claim itself, and admitting them would excise the object of *nothing reads
#: "index_build_id"*. **What that costs is a class of false REDs, not the one
#: shape this comment used to name**, measured in
#: :data:`FALSE_RED_RESIDUE_CASES`: a lead verb outside
#: :data:`_RETRACTION_LEAD`, a lead verb further than forty characters from its
#: quotation, and the second quotation after one verb — ``re.sub`` resumes past
#: the first match. A fourth member runs the other way, the excision *creating* a
#: span the paragraph does not contain, and is pinned by
#: :func:`test_the_excision_can_bring_a_denial_within_reach_of_the_verb`. The same
#: construction and the same measurements are in ``test_raptor_config_claims.py``.
_QUOTED_RETRACTION: Final = re.compile(
    rf"(?P<lead>\b(?:{_RETRACTION_LEAD})\b[^\n]{{0,40}}?)" r"(?:\*[^*]+\*|\"[^\"]+\"|“[^”]+”)"
)

#: The retracted claim: that *both* columns are unread.
#:
#: ``reads`` is required with an "either/both/them" object, which is the shape the
#: sentence took ("Nothing in ``src/`` reads either back today"). The corrected
#: text says "neither of its two callers ... reads that key" a few lines below,
#: about ``built_at`` alone and about ``metadata()``'s callers rather than about
#: the columns; requiring the plural object is what separates the two.
_READS_NEITHER_COLUMN: Final = re.compile(
    r"\b(?:nothing|nobody|no code|no module)\b[^\n]{0,40}?"
    r"\breads\b\s+(?:either|both|them)\b",
    re.IGNORECASE,
)

#: The per-column claim in the direction that is now false: that
#: ``index_build_id`` has no reader. This is the sentence the integration test's
#: docstring carried until #426, and the one a future edit is most likely to
#: restore from memory.
#: The delimiter in front of the column name is any of a backtick, a double
#: quote, a single quote and a curly opening quote rather than a backtick alone,
#: for the reason ``test_raptor_config_claims.py`` measured on its own path
#: pattern: a sentence that writes the name in quotes rather than in code markup
#: read as acceptable wording, and the verb-scoped excision now leaves that
#: sentence in place for this pattern to meet.
_INDEX_BUILD_ID_UNREAD: Final = re.compile(
    r"\b(?:nothing|nobody|no code|no module)\b[^\n]{0,60}?"
    r"\breads\b\s+(?:the\s+)?[\"'`“]?(?:index_metadata\.)?index_build_id",
    re.IGNORECASE,
)

#: Sentences ADR-0024 decision 2 has to keep, whitespace-collapsed.
#:
#: Four, because the split is an argument with four moving parts: which column is
#: read, by what, which column is not, and the premise that makes "not read" the
#: right description of a column a ``SELECT *`` fetches on every call. Drop the
#: last one and the second bullet reads as though ``built_at`` never leaves the
#: database, which is not what the code does.
DECISION_TWO_SENTENCES: Final = (
    "**`index_build_id` is read back.**",
    "`SqliteIndexStore.add_nodes` selects it out of this file's own `index_metadata`",
    "**`built_at` is written and never read**",
    "`metadata()` does `SELECT *`, so the value is fetched",
)

#: One case per form the retraction scans claim to catch, and per form they claim
#: to let past. Without these, both absence pins below could go green against a
#: pattern that matches nothing -- and every negative here is transcribed from the
#: corrected ADR, so a scan that misread one would be RED on a clean tree.
RETRACTION_CASES: Final[tuple[tuple[str, bool], ...]] = (
    ("Nothing in `src/` reads either back today", True),
    ("nothing in `src/` reads both back", True),
    ("Nothing in `src/` reads `index_metadata.index_build_id` back today", True),
    ("no module reads index_build_id", True),
    # -- the corrected wording, which must keep passing ----------------------
    ("Neither column is *served* -- `mcp/search.py` publishes `indexBuildId`", False),
    ("**`built_at` is written and never read**", False),
    (
        "`metadata()` does `SELECT *`, so the value is fetched, but neither of its two "
        "callers (`retrieval_service.py`, `withdrawal_purge.py`) reads that key",
        False,
    ),
    ("**`index_build_id` is read back.**", False),
    ("No SELECT of it anywhere", False),
)

#: The opening every case in :data:`NOTE_EXCLUSION_CASES` shares: the link form
#: :data:`_CORRECTION_NOTE` keys on, so each case is scanned as a note.
_NOTE_OPENING: Final = (
    "Corrected in the #199 unit-A follow-up (https://github.com/theurian/theurian/issues/426)."
)

#: One case per shape a live reassertion inside the correction note can take, and
#: per shape the note actually quotes in, as ``(what the shape is, the note, is it
#: an assertion the scan must report)``.
#:
#: The positives are the measured misses of the blanket rule this replaced: A7's
#: plain sentence was the only one it caught. The E1 case is the one that matters
#: most here, because ``SELECT *`` is the phrase this decision is written around
#: -- two of them in one paragraph is not a contrived input, and everything
#: between their asterisks was excised as an italic span.
#:
#: **The last two positives are round three's, and they are E1 with a verb in
#: front of it.** Scoping the excision to a retraction verb did not close E1; it
#: made E1 need a verb, and both of these were hidden on ``ee9b5c4`` -- here and
#: in ``test_raptor_config_claims.py``, which is why the two modules gained the
#: rows together. :data:`_CODE_SPAN` holds them, not :data:`_RETRACTION_LEAD`, so
#: a widening of either mechanism is caught here.
#:
#: The negatives are transcribed from the shipped note's quoting style, plus the
#: italic style ADR-0008's decision-10 note uses, so a rule covering only one of
#: the two would be RED against one of the documents on a clean tree.
NOTE_EXCLUSION_CASES: Final[tuple[tuple[str, str, bool], ...]] = (
    (
        "a plain live reassertion (round-one A7)",
        f"{_NOTE_OPENING} Nothing in `src/` reads either back today, so this is latent "
        "rather than broken.",
        True,
    ),
    (
        "a live reassertion italicised on its object",
        f"{_NOTE_OPENING} Nothing in `src/` reads *either* back today.",
        True,
    ),
    (
        "a live reassertion bracketed by two `SELECT *` asterisks (E1)",
        f"{_NOTE_OPENING} `metadata()` does `SELECT *`, and nothing in `src/` reads "
        "either back today, so `SELECT *` is the only fetch.",
        True,
    ),
    (
        "a live reassertion about the column, in bold",
        f"{_NOTE_OPENING} **Nothing in `src/` reads `index_build_id`** back today.",
        True,
    ),
    (
        "a live reassertion whose column name is in double quotes",
        f'{_NOTE_OPENING} Nothing in `src/` reads "index_build_id" back today.',
        True,
    ),
    (
        "a verb-led E1: `says` in front of two `SELECT *` spans",
        f"{_NOTE_OPENING} The note says `metadata()` does `SELECT *`, and nothing in "
        "`src/` reads either back today, which is why `SELECT *` is the only fetch.",
        True,
    ),
    (
        "a verb-led E1: `carries` in front of a `*.db` glob and a `SELECT *`",
        f"{_NOTE_OPENING} The decision carries `*.db` fixtures, and nothing in `src/` "
        "reads either back today, so `SELECT *` is the only fetch.",
        True,
    ),
    # -- the notes' own quoting styles, which must stay hidden ---------------
    (
        "the double-quoted quotation ADR-0024's note carries",
        f'{_NOTE_OPENING} This paragraph said "nothing in `src/` reads either back '
        'today". That was true of both columns.',
        False,
    ),
    (
        "the italic style ADR-0008's decision-10 note quotes in",
        f"{_NOTE_OPENING} This paragraph said *nothing in `src/` reads either back "
        "today*. That was true of both columns.",
        False,
    ),
    (
        "the same quotation in curly quotes",
        f"{_NOTE_OPENING} This paragraph said “nothing in `src/` reads either back "
        "today”. That was true of both columns.",
        False,
    ),
)

#: The false-RED residue of the verb-scoped excision, as ``(what the shape is, the
#: note)``. Every one of them is **reported**, and every one is a note quoting
#: rather than asserting.
#:
#: **This is the class :data:`_QUOTED_RETRACTION` used to record as a single
#: shape**, which is round three's M-2. The excision reaches a quotation only when
#: a listed verb sits within forty characters in front of it, and each row below
#: is one way that fails to hold while the note is still quoting.
#:
#: These are deliberately **not** :data:`NOTE_EXCLUSION_CASES` rows. That table
#: asks *is this an assertion the scan must report?*, and the honest answer for
#: all three is no, while the scan says yes; filing them there would record a known
#: false RED as intended behaviour.
#:
#: **A member that stops being reported is RED, and that is the good direction.**
#: It means the excision now reaches a shape it did not, which widens what a
#: correction note may hide; delete the row and name the mechanism that closed it
#: in the same commit.
FALSE_RED_RESIDUE_CASES: Final[tuple[tuple[str, str], ...]] = (
    (
        "a lead verb outside `_RETRACTION_LEAD` -- `read`, excluded on purpose",
        f'{_NOTE_OPENING} The paragraph read "nothing in `src/` reads either back '
        'today" before `add_nodes` started selecting the column.',
    ),
    (
        "a lead verb further than forty characters from its quotation",
        f"{_NOTE_OPENING} The paragraph said, in the sentence decision 2 has held "
        'since Milestone 6, "nothing in `src/` reads either back today".',
    ),
    (
        "the second quotation after one verb -- `re.sub` resumes past the first",
        f'{_NOTE_OPENING} The paragraph said "the copy is latent rather than broken" '
        'and "nothing in `src/` reads either back today".',
    ),
)


def _collapsed(text: str) -> str:
    """Runs of whitespace flattened to single spaces, case preserved.

    Case is kept because the pinned sentences carry identifiers -- ``built_at``,
    ``SqliteIndexStore.add_nodes``, ``SELECT *`` -- that a lowercasing collapse
    would render as spellings the source does not use. The patterns that need to
    ignore case say so with :data:`re.IGNORECASE`.
    """
    return " ".join(text.split())


def _without_code_span_emphasis(text: str) -> str:
    """``text`` with the asterisks inside inline code spans removed.

    CommonMark cannot open emphasis from inside a code span, so ``SELECT *``
    contributes a character and never a delimiter. :data:`_QUOTED_RETRACTION` has
    no such rule and read the asterisks of two such spans as one italic run, which
    is round three's H-1; :data:`_CODE_SPAN` records the measurement.
    """
    return _CODE_SPAN.sub(lambda span: _EMPHASIS.sub("", span.group()), text)


def _without_quotations(text: str) -> str:
    """``text`` with the quoted spans a retraction verb introduces replaced by a space.

    Applied to a dated correction note before the note is scanned, so that the
    retracted sentence the note quotes is invisible while anything the note
    *asserts* is not. Two neutralisations run first, each stopping
    :data:`_QUOTED_RETRACTION` from reading an emphasis span where CommonMark
    renders none: :func:`_without_code_span_emphasis` for the ``*`` of ``SELECT
    *``, then :data:`_BOLD` for the reason :data:`_BOLD` records. The lead verb is
    kept, so only the quotation leaves.
    """
    return _QUOTED_RETRACTION.sub(
        lambda match: f"{match.group('lead')} ",
        _BOLD.sub("", _without_code_span_emphasis(text)),
    )


def _scanned(paragraph: str) -> str:
    """``paragraph`` as the retraction patterns read it.

    One function so the exclusion test and the negative pin exercise the same
    path: a note has its retraction-led quotations excised, every paragraph has
    its emphasis markers removed, and what is left is what the patterns see.
    """
    excised = _without_quotations(paragraph) if _CORRECTION_NOTE.search(paragraph) else paragraph
    return _EMPHASIS.sub("", excised)


def _retraction_claims(paragraphs: Sequence[str]) -> list[str]:
    """Every paragraph of ``paragraphs`` that reads as the retracted merged claim.

    Whole paragraphs rather than sentences, unlike
    ``test_raptor_config_claims.py``: the two patterns here carry their own
    bounded gaps and Decision point 2 is five paragraphs, so there is no sentence
    split to get the order of. What excision can still do is bring a denial and a
    verb within the gap of each other, which is the same family one step smaller
    and is why the exclusion is verb-scoped rather than blanket.

    **That residual is measured, not merely stated** -- it is the fourth member of
    the false-RED class, running the opposite way to the three in
    :data:`FALSE_RED_RESIDUE_CASES`, and
    :func:`test_the_excision_can_bring_a_denial_within_reach_of_the_verb` prints
    both sides of it. Until round three it was a sentence here with nothing
    holding it, which is the shape this module refuses everywhere else.
    """
    return [
        scanned
        for paragraph in paragraphs
        if (scanned := _scanned(paragraph))
        and (_READS_NEITHER_COLUMN.search(scanned) or _INDEX_BUILD_ID_UNREAD.search(scanned))
    ]


def _paragraphs(text: str) -> list[str]:
    """The document's paragraphs, blockquote markers stripped and soft wraps joined."""
    blocks: list[list[str]] = [[]]
    for raw in text.splitlines():
        line = _BLOCKQUOTE_MARKERS.sub("", raw)
        if not line.strip() or _BLOCK_START.match(line):
            blocks.append([])
        blocks[-1].append(line)

    return [collapsed for block in blocks if (collapsed := _collapsed(" ".join(block)))]


def _decision_two(text: str) -> list[str]:
    """ADR-0024 Decision point 2 and its bullets, as a list of collapsed paragraphs.

    Bounded by structure rather than by line numbers: it starts at the numbered
    item that says a purge build is derived from the previous build, and ends at
    the next heading or numbered item, so an amendment added inside the decision
    extends the region rather than escaping it.

    Asserted findable exactly once. A decision that cannot be located is not a
    decision whose wording passed -- it is a scan with nothing to read, which the
    pins below would report as compliance.

    HTML comments are removed first. A decision commented out renders as nothing
    while a substring pin over the raw text stays green -- round-one mutation A6,
    against ``raptor.md``, and the shape is not specific to that file. ADR-0024
    carries no ``<!-- -->`` today, so this is a no-op on the shipped document and
    a closed door on the mutation. ``test_raptor_config_claims.py`` takes the same
    closure for its two regions.
    """
    paragraphs = _paragraphs(_HTML_COMMENT.sub(" ", text))
    starts = [
        index
        for index, paragraph in enumerate(paragraphs)
        if paragraph.startswith("2.") and "A purge build is derived" in paragraph
    ]

    assert len(starts) == 1, (
        f"ADR-0024 Decision point 2 is not findable as exactly one numbered paragraph "
        f"(found {len(starts)}); the pins below would read the wrong region"
    )

    start = starts[0]
    end = next(
        (
            index
            for index in range(start + 1, len(paragraphs))
            if paragraphs[index].startswith("#") or re.match(r"\d+\.\s", paragraphs[index])
        ),
        len(paragraphs),
    )
    return paragraphs[start:end]


@pytest.mark.parametrize(
    ("sentence", "is_retracted"),
    RETRACTION_CASES,
    ids=[case[0][:60] for case in RETRACTION_CASES],
)
def test_the_retraction_scans_see_the_old_wording_and_not_the_split_one(
    sentence: str, is_retracted: bool
) -> None:
    """RED means a retraction scan stopped discriminating, so the pin below asserts nothing.

    Both patterns have an empty expected result against the shipped document, so
    neither can tell a corrected ADR from a dead regex. The pair that matters is
    "nothing ... reads either back" against "neither of its two callers ... reads
    that key": both are denials next to ``reads``, and what separates them is the
    object the verb takes. A looser rule reads the corrected sentence as the
    retracted one and goes RED on the fix.
    """
    collapsed = _collapsed(sentence)
    found = bool(
        _READS_NEITHER_COLUMN.search(collapsed) or _INDEX_BUILD_ID_UNREAD.search(collapsed)
    )

    assert found is is_retracted, (
        f"the retraction scans read {sentence!r} as "
        f"{'the retracted claim' if found else 'acceptable wording'}, expected the "
        f"opposite. The scanner is broken, not the document: fix the patterns before "
        f"trusting a green result from "
        f"`test_adr_0024_does_not_reassert_that_neither_metadata_column_is_read`."
    )


@pytest.mark.parametrize(
    ("shape", "note", "is_a_live_assertion"),
    NOTE_EXCLUSION_CASES,
    ids=[case[0] for case in NOTE_EXCLUSION_CASES],
)
def test_the_correction_note_exclusion_hides_a_quotation_and_not_an_assertion(
    shape: str, note: str, is_a_live_assertion: bool
) -> None:
    """RED means the note exclusion is hiding what a note asserts, not what it quotes.

    Round-one mutation A7: a live reassertion placed inside the correction note
    was invisible, while the identical sentence one paragraph away was caught.
    Excising the note's quoted spans closed that, and round two measured that a
    blanket quotation rule reopened it in narrower shapes -- E1 in particular,
    where the reassertion's only cover was the asterisks of two ``SELECT *``
    spans, in a decision whose own subject is ``SELECT *``. That mutation SURVIVED
    a full-suite run.

    **Two mechanisms hold these rows, and round three is why they are named
    separately.** Verb-scoping is what shows the round-two shapes; it did not
    close E1, it only made E1 need a verb, and the two verb-led rows were hidden
    on ``ee9b5c4`` for that reason. :data:`_CODE_SPAN` closes them, by
    neutralising the asterisks inside inline code spans before the excision reads
    them. Stripping every emphasis marker first instead would make the ADR-0008
    negative below RED -- measured in ``test_raptor_config_claims.py``, which
    takes the same construction.

    Asserted against synthetic notes rather than against the shipped ADR: the
    shipped ADR has no live reassertion in it, so an exclusion that had stopped
    excluding anything would look identical there. The negatives are the shipped
    notes' own quoting styles, so a rule that stopped covering one would be RED on
    a clean tree with no wording that made it green again.
    """
    claims = _retraction_claims([note])

    assert bool(claims) is is_a_live_assertion, (
        f"a correction note with {shape} was read as "
        f"{'a live reassertion' if claims else 'a quotation'}, expected the opposite.\n\n"
        f"  note    : {note}\n"
        f"  scanned : {_scanned(note)}\n\n"
        f"If a positive stopped firing, `_QUOTED_RETRACTION` widened or `_CODE_SPAN` "
        f"stopped reaching an asterisk, and a reassertion inside a note is invisible "
        f"again (round-one A7, round-two E1, round-three's verb-led E1). If a negative "
        f"started firing, the exclusion no longer covers a shape a shipped note uses and "
        f"`test_adr_0024_does_not_reassert_that_neither_metadata_column_is_read` is RED "
        f"on a clean tree."
    )


@pytest.mark.parametrize(
    ("shape", "note"),
    FALSE_RED_RESIDUE_CASES,
    ids=[case[0] for case in FALSE_RED_RESIDUE_CASES],
)
def test_the_verb_scoped_excision_still_reports_its_recorded_false_reds(
    shape: str, note: str
) -> None:
    """RED means a recorded false RED closed, and the record has to name what closed it.

    :data:`FALSE_RED_RESIDUE_CASES` is the class :data:`_QUOTED_RETRACTION`
    records as the price of scoping the excision to a retraction verb. It was
    recorded as a single shape from ``5d97f93`` until round three, and it is
    three, each a different way for a listed verb to fail to sit within forty
    characters in front of a quotation that is still a quotation.

    Asserted in the *reporting* direction, which is the one that can move
    silently. Each note here quotes rather than asserts, so a scan that reported
    nothing would look like the module working; what the assertion holds is that
    the cost is still being paid where the record says it is.
    """
    claims = _retraction_claims([note])

    assert claims, (
        f"the recorded false RED for {shape} is no longer reported.\n\n"
        f"  note    : {note}\n"
        f"  scanned : {_scanned(note)}\n\n"
        f"That is the good direction and it is still RED: something widened the "
        f"excision -- `_RETRACTION_LEAD`, the forty-character window, or the way "
        f"`re.sub` resumes past a match -- so a correction note can now hide a shape it "
        f"could not before. Check that the widening does not also hide a live "
        f"reassertion (`NOTE_EXCLUSION_CASES` is the control), then delete this row and "
        f"name the mechanism in `_QUOTED_RETRACTION`'s residue paragraph."
    )


def test_every_block_the_exclusion_runs_on_pairs_its_backticks() -> None:
    """RED means the correction note gained a backtick that pairs the wrong way.

    :data:`_CODE_SPAN` closes the verb-led E1 by neutralising the asterisks inside
    inline code spans, and it locates those spans by pairing backticks. An
    *unbalanced* backtick pairs a stray one with a real span's opening backtick,
    leaving that span's asterisk exposed to :data:`_QUOTED_RETRACTION` again --
    the false-**green** direction, which is why it gets a tripwire rather than a
    note. ``test_raptor_config_claims.py`` carries the probe and the measurement.

    Scoped to the blocks the exclusion actually runs on, which here means the
    :data:`_CORRECTION_NOTE` paragraph inside Decision point 2 -- the whole reach
    of the neutralisation in this module.
    :func:`test_adr_0024_does_not_reassert_that_neither_metadata_column_is_read`
    holds that there is exactly one, so this cannot pass by finding none.

    An even count is a tripwire and not a parse: it catches the stray backtick,
    which is the shape that opens the hole.
    """
    notes = [
        paragraph
        for paragraph in _decision_two(ADR_0024.read_text(encoding="utf-8"))
        if _CORRECTION_NOTE.search(paragraph)
    ]

    unbalanced = [note for note in notes if note.count("`") % 2]

    assert not unbalanced, (
        "the `_CORRECTION_NOTE` block in ADR-0024 Decision point 2 carries an odd "
        "number of backticks, so `_CODE_SPAN` pairs them differently from the way a "
        "reader does -- a real `SELECT *` span's asterisk can be left exposed and a "
        "verb-led reassertion hidden with it (round three's H-1, reopened):\n"
        + "\n".join(f"  {note[:160]}" for note in unbalanced)
        + "\n\nBalance the backticks in the note, or say here why the pairing is still "
        "the one a reader sees."
    )


def test_the_excision_can_bring_a_denial_within_reach_of_the_verb() -> None:
    """RED means the residue :func:`_retraction_claims` records is not the one in the code.

    The fourth member of the false-RED class and the only one that runs the other
    way: the three in :data:`FALSE_RED_RESIDUE_CASES` are quotations the excision
    fails to *remove*, and this is a span the excision *creates*.
    :data:`_READS_NEITHER_COLUMN` allows forty characters between the denial and
    the verb, and taking a quotation out from between them can close a gap that
    was wider than that -- so a paragraph saying nothing of the kind is reported
    as the retracted claim.

    Both sides are asserted, because only the pair is the finding: the raw
    paragraph must *not* match, and the scanned one must. Asserting the second
    alone would pass against a pattern that matched the raw text too, which is a
    different defect wearing the same result.

    ``test_raptor_config_claims.py`` carries this module's twin of this residue --
    an excised quotation joining two sentences across the seam it carried -- and
    the same reasoning: the direction refused hides a live reassertion, and the
    direction taken costs a read.
    """
    note = (
        "Corrected in the #199 unit-A follow-up "
        "(https://github.com/theurian/theurian/issues/426). Nothing the paragraph "
        'said "about `built_at`, which `Connection.backup` copies and `_restamp` '
        'overwrites," reads either back today.'
    )

    scanned = _scanned(note)

    assert not _READS_NEITHER_COLUMN.search(note), (
        f"the raw paragraph already reads as the retracted claim, so this case no "
        f"longer demonstrates the excision creating the span -- the denial and the "
        f"verb are within `_READS_NEITHER_COLUMN`'s gap before anything is removed: "
        f"{note!r}"
    )
    assert _retraction_claims([note]) == [scanned], (
        f"the excision no longer brings the denial within reach of the verb, so "
        f"`_retraction_claims`'s docstring records a residue the code does not have.\n\n"
        f"  raw     : {note}\n"
        f"  scanned : {scanned}\n\n"
        f"That is the good direction and it is still RED: state what closed it -- the "
        f"gap, the substitution's replacement, or the exclusion's scope -- and check "
        f"the same change did not hide a live reassertion."
    )


def test_decision_two_does_not_read_a_bullet_that_lives_in_an_html_comment() -> None:
    """RED means round-one mutation A6 is open on ADR-0024.

    Markdown renders nothing inside ``<!-- -->``, so a bullet moved into a comment
    leaves the decision silent while a substring match over the raw text still
    finds it. :func:`_decision_two` strips comments first; ADR-0024 carries none,
    so without a synthetic document that strip is the identity on every shipped
    input and deleting it changes no test in the suite -- which is what round two
    measured.
    """
    document = (
        "2. **A purge build is derived from the previous build.**\n\n"
        "   - **`index_build_id` is read back.**\n\n"
        "<!-- - **`built_at` is written and never read**, and this renders as nothing. -->\n"
    )

    decision = " ".join(_decision_two(document))

    assert "**`index_build_id` is read back.**" in decision, (
        f"the rendered bullet was lost along with the comment: {decision!r}"
    )
    assert "written and never read" not in decision, (
        f"a bullet inside an HTML comment was read as part of the decision, so a record "
        f"that renders as nothing would satisfy the positive pin: {decision!r}"
    )


def test_decision_two_commented_out_with_an_unclosed_marker_is_not_findable() -> None:
    """RED means E2 is open: a ``<!--`` with no ``-->`` hides the decision and nothing says so.

    An unclosed ``<!--`` opens an HTML block that runs to the end of the document
    when no later line carries ``-->``. ADR-0024 carries no ``-->`` at all, so the
    whole file after such a marker renders as nothing -- and a pattern that
    demanded the closing delimiter matched nothing, left :func:`_decision_two`
    finding its region, and let the full suite pass over an invisible decision.

    The reader is asserted to *refuse* rather than to return an empty region: an
    empty region would make the positive pin fail with "the sentence is gone",
    which reads as a wording change rather than as a document that renders as
    nothing.
    """
    document = (
        "<!-- everything from here is an unclosed HTML block\n\n"
        "2. **A purge build is derived from the previous build.**\n\n"
        "   - **`index_build_id` is read back.**\n"
    )

    with pytest.raises(AssertionError, match="not findable"):
        _decision_two(document)


def test_adr_0024_carries_no_html_comment_today() -> None:
    """RED means ADR-0024 gained an HTML comment, and someone has to look at it.

    :func:`_decision_two` records that the comment strip is a no-op on the shipped
    document and a closed door on mutation A6. This is what makes that a
    measurement rather than a recollection. It catches a comment appearing; it
    catches a widening of the pattern only when the widening starts matching
    something ADR-0024 contains, which ``test_raptor_config_claims.py`` measured
    on its own surfaces and records there.

    A deliberate comment is not a defect. The remedy is to check that no sentence
    in :data:`DECISION_TWO_SENTENCES` has moved into it -- Markdown renders
    nothing there -- and then to record it.
    """
    text = ADR_0024.read_text(encoding="utf-8")

    assert _HTML_COMMENT.sub(" ", text) == text, (
        "ADR-0024 now carries an HTML comment. Check first that no sentence in "
        "`DECISION_TWO_SENTENCES` has moved into it (round-one mutation A6); if the "
        "comment is deliberate and holds none of them, record it here."
    )


def test_adr_0024_decision_two_splits_the_unread_claim_per_column() -> None:
    """RED means the per-column split is gone -- deleted, or softened back to one claim.

    The positive half. It is not the negative one restated: a rewrite that drops
    the bullets entirely asserts nothing false and would pass
    :func:`test_adr_0024_does_not_reassert_that_neither_metadata_column_is_read`
    while leaving the decision silent about a column that *is* read back on the
    purge path it governs.

    The ``SELECT *`` sentence is required with the rest, because it is what makes
    "written and never read" a statement about consumption rather than about
    fetching. Without it the second bullet invites the reading that ``built_at``
    never leaves the file, which is false on every ``metadata()`` call.
    """
    decision = " ".join(_decision_two(ADR_0024.read_text(encoding="utf-8")))

    for sentence in DECISION_TWO_SENTENCES:
        assert sentence in decision, (
            f"ADR-0024 Decision point 2 no longer states {sentence!r}.\n\n"
            f"#426 split this decision's `nothing in `src/` reads either back` claim "
            f"per column: `index_build_id` is read back by `add_nodes`, `built_at` is "
            f"not. `test_no_shipped_module_consumes_index_metadata_built_at` and "
            f"`tests/integration/test_index_build_id_read_back.py` hold the two halves "
            f"against the source. If the code has changed, correct the decision in the "
            f"same change; if it has not, restore the sentence."
        )


def test_adr_0024_does_not_reassert_that_neither_metadata_column_is_read() -> None:
    """RED means the merged claim is back, in one of the two forms it took.

    The negative half, and it catches what the positive one cannot: a decision that
    keeps both bullets and reasserts "nothing reads either back" somewhere else in
    the same point, which is how the paragraph read for a milestone after
    ``add_nodes`` started selecting the column out of the file it writes into.

    Scoped to Decision point 2, with the dated correction note's
    **retraction-led quotations** excised rather than the note skipped. The note
    quotes the retracted sentence in order to retract it, so a scan that read the
    quotation would report the fix as the defect; skipping the paragraph closed
    that at the cost of a blind spot the size of the note, which round-one
    mutation A7 walked straight into, and excising every quoted span left a
    smaller one that round two's E1 walked into in turn. ADR-0024's corpus twin,
    ``.theurian/knowledge/architecture/a-purge-is-a-build.<ulid>.md``, has a
    **seed** revision, ``01M0D5H5660KXHS75NEM4BMR1X``, that still asserts the
    retracted sentence: it is superseded but stays tracked, and
    ``test_dogfood_corpus_governance.py::test_every_pinned_body_is_byte_identical_to_its_source_anchor_commit``
    holds it byte-identical to its source anchor commit. That is why this is not
    a repo-wide walk either way.

    The note count below is the exclusion's own control, and Decision point 2 is
    the only region this module scans, so counting inside it is counting
    everywhere the exclusion can reach. A note appearing elsewhere in ADR-0024
    changes nothing here; one appearing *in* this decision, or the shipped one
    losing its link, moves what is scanned with quotations hidden.
    """
    paragraphs = _decision_two(ADR_0024.read_text(encoding="utf-8"))

    notes = [paragraph for paragraph in paragraphs if _CORRECTION_NOTE.search(paragraph)]
    assert len(notes) == 1, (
        f"ADR-0024 Decision point 2 carries {len(notes)} paragraphs naming issue #426, "
        f"expected exactly one -- the dated correction note recording what the "
        f"paragraph said and why the conclusion survives being split per column. The "
        f"excision below is defined by that note, so it cannot be checked without it"
    )

    claims = _retraction_claims(paragraphs)

    assert not claims, (
        "ADR-0024 Decision point 2 asserts again that nothing in `src/` reads the "
        "metadata columns back, which is false of `index_build_id`: "
        "`SqliteIndexStore.add_nodes` selects it out of the file it is writing "
        f"into.\n\n{claims}\n\n"
        "Split the claim per column rather than deleting it -- `built_at` is still "
        "written and never read, and `test_no_shipped_module_consumes_index_metadata_built_at` "
        "is what holds that half."
    )
