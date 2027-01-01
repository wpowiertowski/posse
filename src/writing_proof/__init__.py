"""Signed writing history for Ghost posts.

Every Ghost save POSSE receives is recorded as a fingerprint (no text) in a
per-post hash chain signed with an Ed25519 key. See docs/WRITING_PROOF.md.
"""

from writing_proof.proof import (
    FORMAT,
    ProofSigner,
    content_fingerprint,
    load_signer,
    record_save,
    verify_entries,
)

__all__ = [
    "FORMAT",
    "ProofSigner",
    "content_fingerprint",
    "load_signer",
    "record_save",
    "verify_entries",
]
