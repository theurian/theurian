"""Specification handling.

The design keeps a specification's native structure -- YAML, JSON, OpenAPI --
and represents it as a text projection for lexical search. ``spec.getCoverage``
would ask which declared outcomes have verifying tests, which requires the
outcomes to still exist as data (ADR-0010, FR-T1). None of that ships: a
``Specification`` that ``migrate apply`` registers carries an empty ``structured``,
``spec.getCoverage`` is Planned, and the projection ingest builds in memory is
not indexed or stored.
"""
