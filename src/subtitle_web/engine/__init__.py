"""Narrow adapter layer around the ``subtranslate`` CLI package.

Domain behaviour (prompts, SRT handling, batching, validation, retries,
checkpoints, naming, coverage classification, track selection, cost
estimation) comes from the CLI. This package only adds what a long-running,
non-interactive web job needs: metering, cancellation, budget checks,
persistent progress, and storage-safe publication.
"""
