"""Normalization: deterministic text projection of structured data (ADR-0020).

A mechanical transformation. It never summarises, never infers, and never calls
a model -- a projection must be reproducible from the parsed data it renders.

Structured sources stay structured. Extracting text only is what makes coverage
and drift detection impossible later, and impossible to add back without
reprocessing everything (ADR-0010).
"""
