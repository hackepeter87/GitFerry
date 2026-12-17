# ADR 0030: Bind metadata and Git returns to the same forward package

## Status

Proposed for 0.5.0

## Context

The Git return in [ADR 0029](0029-controlled-git-ref-return.md) and the portable issue/comment
manifests already establish stable local identities. A combined return needs one local review
and one execution graph. Applying a Git package and a metadata manifest independently would
allow a write from one package to proceed before checking whether the other package describes
the same repositories or forward transfer.

## Decision

- Application-package v6 carries the v5 Git comparison and an embedded v2 metadata return
  manifest. Keep Git-only v5 and the earlier forward package contracts unchanged. Both return
  references must resolve to the original local forward package and its exact embedded manifest.
- Compare observed B content against the B import confirmed from the write journal. Build a
  desired A update from the immutable A baseline plus the fields actually changed on B. A
  later live read cannot substitute for a missing import observation. Omission does not delete.
- Use the original local replica for existing objects. A newly captured B origin can create
  an A replica only in a selected and mapped repository, with the intended parent and an
  approved local binding for the author. Each changed comment includes the parent issue's
  instance-scoped replica facts, even if the parent content did not change. Check the
  comment's native parent index against those facts before local admission, then verify the
  live parent on A. Standalone v2 returns can still omit unchanged parents when their
  mappings are already known. A package claim cannot establish local authority.
- Prepare and preflight Git and metadata together. Order the operations by dependencies in the
  reviewed plan, persist confirmed operations in the existing journal, and halt on unknown
  results. Repackaging a confirmed Git change can reuse its original journal evidence without
  rebinding the bundle bytes to that operation.

## Consequences

The current implementation slice covers issue and normal-comment changes and selected repository
label definitions. Label updates compare the B capture with the verified journal observation of
the original forward package. On admission, A derives the label baseline from its retained
forward package and checks its local mapping. A B-native label has a distinct origin and uses
the existing create operation. Reusing an old label name requires a dependency on the mapped
label rename that frees it. Issue-label assignments compare stable label origins. An explicit
assignment checks the mapped issue's native identity and its original label membership on A.
Issue content updates precede assignment changes and renames of their original labels. A
rename with unchanged membership verifies the relation without issuing an assignment PUT.
Release definitions use the same verified import comparison and carry an explicit local
author decision. On return, release operations check the selected Git tag object from the
reviewed plan. Updating release text preserves that tag object even after its original branch
advances. Original and native creation times remain separate. New issue or comment attachments
and release assets carry exact bytes, file digests and stable parent origins. Existing assets
must match their confirmed import bytes and parent on B. Asset preflight rechecks the mapped
native parent on A before any upload, and reconciliation requires exact bytes on that parent.
The 0.5.0 acceptance requires real release and asset return evidence. Gitea preflight reads
can race an external writer before a later request.
