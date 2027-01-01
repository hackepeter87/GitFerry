# Package storage and capacity checks

GitFerry uses the configured local package and work directories. Keep them on
persistent storage owned by the service account. Package bytes stay on disk and
the application checks demand per filesystem, including when both directories
share a filesystem. When upload staging is on a separate mount under the work
directory, the check uses that staging filesystem.

Managed uploads check space before accepting the body. The estimate includes
the incoming archive and its possible extracted copy. Stored ZIP entries have
no compression, so the declared archive size bounds the uncompressed file bytes.
Before extracting or resuming, GitFerry checks the remaining growth again.
The margin per checked filesystem is the larger of 256 MiB or 10% of the
estimated growth. The estimate uses logical bytes. Per-file block allocation,
directory overhead and inode availability still need separate checks. The existing writer lock serializes these checks with
application operations. Other processes can still consume filesystem space, so
a later write may fail with the original storage error.

A low-space response shows the affected stage, required bytes, available
bytes and the shortfall. After freeing or adding space, resume validation for
the same saved upload. A completed archive and its package evidence remain
available under the same local reference.

Before creating a downloadable export, GitFerry also checks the destination
filesystem for the captured payload, ZIP records and signature overhead. If
there is too little space, the export status reports `export-storage-insufficient`.
The captured data stays available, so retry can assemble the archive without
reading the source again. This check covers archive assembly after capture.

Source-capture quotas, retention for immutable packages and packages used for
recovery, and measured 30 GB acceptance are separate gates.
