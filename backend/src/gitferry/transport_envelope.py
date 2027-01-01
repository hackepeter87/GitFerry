"""Signed, portable transport envelopes for immutable file inventories."""

from __future__ import annotations

import hashlib
import json
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict, cast

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from jsonschema import Draft202012Validator, FormatChecker

from gitferry.application_package import PackageError, package_path
from gitferry.state_codec import canonical_json
from gitferry.transport import _no_duplicate_keys

ENVELOPE_NAME = "envelope.json"
SIGNATURE_NAME = "envelope.ed25519"
MAX_ENVELOPE_BYTES = 1024 * 1024
MAX_INVENTORY_FILES = 4096
SIGNATURE_BYTES = 64
_DOMAIN = b"gitferry:transport-envelope:v1\x00"
_PURPOSES = frozenset({"provision", "return"})


class EnvelopeContext(TypedDict):
    package_id: str
    schema_version: int
    created_at: str


@dataclass(frozen=True)
class VerifiedEnvelope:
    files: dict[str, tuple[int, str]]
    key_id: str
    purpose: str
    package: EnvelopeContext


def key_id(public_key: Ed25519PublicKey) -> str:
    """Return the stable SHA-256 identifier of a raw Ed25519 public key."""
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return hashlib.sha256(raw).hexdigest()


def validate_inventory_names(
    names: Iterable[str], *, limit: int = MAX_INVENTORY_FILES
) -> tuple[str, ...]:
    """Validate portable member names and reject aliases and file-prefix conflicts."""
    values = tuple(names)
    if len(values) > limit:
        raise PackageError("transport inventory contains too many files")
    folded: dict[str, str] = {}
    component_paths: dict[str, str] = {}
    for name in values:
        if not isinstance(name, str):
            raise PackageError("transport inventory names must be strings")
        package_path(name)
        if unicodedata.normalize("NFC", name) != name:
            raise PackageError("transport inventory path is not NFC normalized")
        folded_name = name.casefold()
        if folded_name in folded:
            raise PackageError("duplicate transport inventory path")
        folded[folded_name] = name
        parts = name.split("/")
        for end in range(1, len(parts) + 1):
            prefix = "/".join(parts[:end])
            folded_prefix = prefix.casefold()
            previous = component_paths.setdefault(folded_prefix, prefix)
            if previous != prefix:
                raise PackageError("case-folding transport inventory path collision")
    ordered = tuple(sorted(values))
    for name in ordered:
        parts = name.split("/")
        if any("/".join(parts[:end]).casefold() in folded for end in range(1, len(parts))):
            raise PackageError("transport inventory file and directory paths collide")
    return ordered


def _inventory(files: Mapping[str, tuple[int, str]]) -> tuple[list[dict[str, Any]], str]:
    names = validate_inventory_names(files)
    entries: list[dict[str, Any]] = []
    for name in names:
        item = files[name]
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or type(item[0]) is not int
            or item[0] < 0
            or not isinstance(item[1], str)
            or len(item[1]) != 64
            or any(character not in "0123456789abcdef" for character in item[1])
        ):
            raise PackageError("invalid transport inventory size or digest")
        entries.append({"name": name, "size": item[0], "sha256": item[1]})
    digest = hashlib.sha256(canonical_json({"files": entries}).encode("utf-8")).hexdigest()
    return entries, digest


def _schema() -> dict[str, Any]:
    relative = Path("schemas/v1/transport-envelope.schema.json")
    for root in (Path(__file__).resolve().parents[3], Path(sys.prefix) / "share/gitferry"):
        path = root / relative
        if not path.is_file():
            continue
        try:
            return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("GitFerry transport envelope schema is invalid") from exc
    raise RuntimeError("GitFerry transport envelope schema is unavailable")


def _parse(document: bytes) -> dict[str, Any]:
    if not isinstance(document, bytes) or len(document) > MAX_ENVELOPE_BYTES:
        raise PackageError("transport envelope exceeds its byte limit")
    try:
        value = json.loads(document.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise PackageError("invalid transport envelope JSON") from exc
    if not isinstance(value, dict):
        raise PackageError("transport envelope must be a JSON object")
    if not Draft202012Validator(_schema(), format_checker=FormatChecker()).is_valid(value):
        raise PackageError("transport envelope has an invalid format or version")
    return value


def create_envelope(
    files: Mapping[str, tuple[int, str]],
    key: Ed25519PrivateKey,
    *,
    purpose: str,
    package: EnvelopeContext,
) -> tuple[bytes, bytes]:
    """Serialize and sign a bounded inventory using a detached signature."""
    if purpose not in _PURPOSES:
        raise PackageError("unsupported transport envelope purpose")
    entries, inventory_sha256 = _inventory(files)
    document = {
        "format": "gitferry.transport-envelope",
        "schema_version": 1,
        "algorithm": "Ed25519",
        "package": package,
        "purpose": purpose,
        "key_id": key_id(key.public_key()),
        "inventory_sha256": inventory_sha256,
        "files": entries,
    }
    raw = (canonical_json(document) + "\n").encode("utf-8")
    _parse(raw)
    return raw, key.sign(_DOMAIN + raw)


def verify_envelope(
    document: bytes,
    signature: bytes,
    lookup: Callable[[str, str], Ed25519PublicKey],
    *,
    purpose: str,
) -> VerifiedEnvelope:
    """Verify exact stored bytes and reconcile their inventory and trusted key."""
    if purpose not in _PURPOSES:
        raise PackageError("unsupported transport envelope purpose")
    if not isinstance(signature, bytes) or len(signature) != SIGNATURE_BYTES:
        raise PackageError("invalid transport envelope signature length")
    value = _parse(document)
    if value["purpose"] != purpose:
        raise PackageError("transport envelope purpose differs")
    try:
        public_key = lookup(value["key_id"], purpose)
        if not isinstance(public_key, Ed25519PublicKey) or key_id(public_key) != value["key_id"]:
            raise PackageError("transport envelope key identity differs")
        public_key.verify(signature, _DOMAIN + document)
    except PackageError:
        raise
    except Exception as exc:
        raise PackageError("transport envelope signature verification failed") from exc
    files: dict[str, tuple[int, str]] = {}
    for entry in value["files"]:
        files[entry["name"]] = (entry["size"], entry["sha256"])
    entries, inventory_sha256 = _inventory(files)
    if entries != value["files"] or inventory_sha256 != value["inventory_sha256"]:
        raise PackageError("transport envelope inventory digest differs")
    return VerifiedEnvelope(
        files=files, key_id=value["key_id"], purpose=purpose, package=value["package"]
    )
