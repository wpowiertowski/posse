"""Signed writing history for Ghost posts.

Every Ghost save POSSE receives is recorded as a salted fingerprint (no text)
in a per-post hash chain signed with an Ed25519 key. See docs/WRITING_PROOF.md.
"""

from writing_proof.proof import (
    FORMAT,
    PUBLISHED_ENTRY_FIELDS,
    ProofSigner,
    canonical_content,
    chain_fingerprint,
    fingerprint,
    load_signer,
    parse_time,
    public_jwk,
    record_save,
    salted_digest,
    summarize,
    verify_entries,
)

__all__ = [
    "FORMAT",
    "PUBLISHED_ENTRY_FIELDS",
    "ProofSigner",
    "canonical_content",
    "chain_fingerprint",
    "fingerprint",
    "load_signer",
    "parse_time",
    "public_jwk",
    "record_save",
    "salted_digest",
    "summarize",
    "verify_entries",
]
