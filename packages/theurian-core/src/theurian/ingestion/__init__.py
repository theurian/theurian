"""Ingestion: discovering and reading sources.

Ingestion runs on demand, from ``theurian ingest``: it walks the knowledge and
specification sources under the project's knowledge directory, skips a file
whose hash matches the one its manifest recorded, and hands the bytes of the
rest to the right parser. Nothing watches the project. Content-hash comparison
is the early exit -- touching a file without changing it costs one hash, not a
reparse.

A parser failure fails one document, not the run. A malformed YAML file among
two hundred must not make the other 199 unavailable.
"""
