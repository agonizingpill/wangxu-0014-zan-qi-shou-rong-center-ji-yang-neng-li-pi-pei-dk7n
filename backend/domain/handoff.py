"""Convenience alias for the shift-handoff batch engine.

The canonical implementation lives in :mod:`domain.handoff_batch`; this module
re-exports its public API so callers can use either name.  The database-backed
service is :mod:`domain.handoff_store` and the HTTP surface is
:mod:`domain.handoff_routes`.
"""
from domain.handoff_batch import (
    DEFAULT_PARAMS,
    SCHEMA_VERSION,
    ENGINE_VERSION,
    TOLERANCE,
    BatchInterrupted,
    HandoffInputError,
    AllocationState,
    reconcile,
    resume_batch,
    run_batch,
    manifest_to_csv,
    dump_manifest,
    atomic_write_json,
    load_json_file,
    normalize_inputs,
    merge_params,
    input_fingerprint,
    default_batch_id,
    hard_reasons,
    eligible_homes,
    build_models,
    pair_probability,
)

__all__ = [
    "DEFAULT_PARAMS", "SCHEMA_VERSION", "ENGINE_VERSION", "TOLERANCE",
    "BatchInterrupted", "HandoffInputError", "AllocationState",
    "reconcile", "resume_batch", "run_batch", "manifest_to_csv",
    "dump_manifest", "atomic_write_json", "load_json_file",
    "normalize_inputs", "merge_params", "input_fingerprint",
    "default_batch_id", "hard_reasons", "eligible_homes",
    "build_models", "pair_probability",
]
