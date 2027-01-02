# ADR 0033 — Local backup and staged restore

GitFerry must preserve local control and recovery evidence together across application replacement.
SQLite's backup API captures committed state including WAL data. A quiesced runtime and the local
writer lock bound the equivalent snapshot of referenced package files and confirmed archive bytes.
The backup inventory uses byte sizes and SHA-256 over exact files. It is an integrity contract for
operator-controlled local backups. Transport signing and local signer policy remain separate.

The restore command verifies a complete backup against its inventory and restored domain records in
a private sibling stage. It checks the stored schema against known migrations and upgrades the
clone before validating foreign keys. A fresh root is published atomically without replacing
existing state. The original deployed volumes remain the rollback boundary. GitFerry creates fresh
ownership markers for the new database and invalidates browser sessions.

The restored state volume includes an activation hold. Startup serves status and administration
with the background executor disabled. The operator validates deployment prerequisites and
explicitly activates the restored installation. External credentials, CA files, and signing key
files remain separate. Restored mappings, baselines, operation histories, and unresolved outcomes
retain their recorded meaning. Restore does not make an ambiguous remote operation safe to retry.
