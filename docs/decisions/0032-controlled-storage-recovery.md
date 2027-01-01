# ADR 0032: Storage admission and archive retention

Transfer bytes use managed local storage. Capacity checks combine expected
allocation, filesystem reserves and an optional cap on occupied transfer
filesystem bytes. Checks group demands by filesystem and run under the
existing local writer lock. The filesystem remains responsible for a hard limit
and for writes from other processes.

Uploads keep the confirmed archive digest and its matching bytes. Resume
repairs the narrow archive-publication window before a retry can replace a
staging part. Newly enrolled uploads recover only their recorded, private
extraction workspace. Legacy and unproven paths are preserved for review by
the storage operator.

Retain the verified extracted package, detached proof and local admission
receipt. A deliberate retention action can release an older redundant ZIP
only after checking its ownership, exact bytes and the retained evidence. Pending
plans for the package and unresolved operations protect recovery. Persist the
release intent before unlinking the verified copy. After interruption the same
action can complete the receipt. An archive release grants no permission to
change the package or its authority.

Existing SQLite receipts keep their identities. The migration adds the
release journal without changing package descriptors, manifests or signer
proofs. See the [operator guide](../storage.md) for sizing and cleanup.
