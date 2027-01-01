from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from gitferry.application_package import PackageError
from gitferry.transport_envelope import (
    SIGNATURE_BYTES,
    create_envelope,
    key_id,
    validate_inventory_names,
    verify_envelope,
)

_CONTEXT = {
    "package_id": "test-inventory",
    "schema_version": 1,
    "created_at": "2027-01-01T10:00:00Z",
}


def test_envelope_round_trip_and_fixed_signature_vector() -> None:
    private = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    files = {"payload/data.bin": (3, "a" * 64), "manifest.json": (0, "0" * 64)}
    document, signature = create_envelope(files, private, purpose="provision", package=_CONTEXT)

    assert len(signature) == SIGNATURE_BYTES
    assert key_id(private.public_key()) == (
        "56475aa75463474c0285df5dbf2bcab73da651358839e9b77481b2eab107708c"
    )
    # Fixed output cross-checked against OpenSSL pkeyutl -sign -rawin.
    assert signature.hex() == (
        "842f5ef859087d04e0a874f7fc8be810ac96f3bf6179b5b5c6027141a8846ee30"
        "6f0c6cff3dd66372ebab273ef299b7b2f257f326232a58ae5cf988cf805c402"
    )
    assert verify_envelope(
        document, signature, lambda identity, _: private.public_key(), purpose="provision"
    ).files == dict(sorted(files.items()))


def test_signature_covers_the_exact_stored_bytes() -> None:
    private = Ed25519PrivateKey.generate()
    document, signature = create_envelope(
        {"payload": (1, "f" * 64)}, private, purpose="return", package=_CONTEXT
    )

    with pytest.raises(PackageError):
        verify_envelope(
            document + b" ", signature, lambda *_: private.public_key(), purpose="return"
        )


def test_wrong_key_purpose_and_version_are_rejected() -> None:
    private = Ed25519PrivateKey.generate()
    document, signature = create_envelope({}, private, purpose="return", package=_CONTEXT)
    with pytest.raises(PackageError):
        verify_envelope(
            document,
            signature,
            lambda *_: Ed25519PrivateKey.generate().public_key(),
            purpose="return",
        )
    with pytest.raises(PackageError):
        verify_envelope(document, signature, lambda *_: private.public_key(), purpose="provision")

    changed = json.loads(document)
    changed["schema_version"] = 2
    invalid = json.dumps(changed).encode()
    with pytest.raises(PackageError):
        verify_envelope(invalid, signature, lambda *_: private.public_key(), purpose="return")


@pytest.mark.parametrize(
    "names",
    [
        ["../escape"],
        ["/absolute"],
        ["folder\\file"],
        ["café.txt", "cafe\u0301.txt"],
        ["Payload/data", "payload/other"],
        ["entry", "entry/child"],
    ],
)
def test_unsafe_or_colliding_inventory_names_are_rejected(names: list[str]) -> None:
    with pytest.raises(PackageError):
        validate_inventory_names(names)


def test_inventory_names_are_canonical_and_sorted() -> None:
    assert validate_inventory_names(["z/item", "a/item"]) == ("a/item", "z/item")
