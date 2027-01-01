"""Closed, credential-free diagnostics shared by plan execution and its interfaces."""

from __future__ import annotations

import hashlib
from enum import Enum
from typing import Any

from gitferry.state_codec import canonical_json
from gitferry.state_store import OperationBlocked


class PreflightCheck(Enum):
    JOURNAL = "journal: reconcile the selected operation before requesting another check"
    SELECTION = "selection: review supported content and target selection"
    TRANSPORT_TRUST = "transport_trust: verify current local signer or exact legacy approval"
    STORAGE = "storage: check available package and workspace capacity"
    CONNECTION = "connection: check local credentials, CA and approved target identity"
    ADMINISTRATOR = "administrator: verify the separate technical administrator account"
    STRUCTURE = "structure: resolve organization, repository, team or membership prerequisites"
    AUTHOR_CREDENTIAL = "author_credential: provide the explicitly bound author's local token"
    AUTHOR_IDENTITY = "author_identity: verify the token belongs to the bound non-admin account"
    METADATA = (
        "metadata: inspect access, parent mapping, baseline and supported label prerequisites"
    )
    BUNDLE = "bundle: verify package integrity, repository identity and expected target refs"


class PreflightBlocked(OperationBlocked):
    def __init__(self, check: PreflightCheck, scope: str | None = None):
        # Only the closed catalog reaches durable diagnostics, never exception text.
        super().__init__(check.value)
        self.check = check
        self.scope = scope


def bounded_observation(values: dict[str, Any]) -> dict[str, Any]:
    """Record selected comparison facts or a digest when the observation is large."""
    encoded = canonical_json(values).encode()
    if len(encoded) <= 16 * 1024:
        return values
    return {"selected_fields_sha256": hashlib.sha256(encoded).hexdigest(), "size": len(encoded)}
