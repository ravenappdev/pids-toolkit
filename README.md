# pids-toolkit

Offline toolkit for a pipeline intrusion detection proof of concept: record a
controller's live signal read-only, decode it, line it up against alarm records,
and train and time a genuine-versus-nuisance model, all on one air-gapped
Windows desktop.

Status: empty. The existing toolkit is to be imported here, then repackaged as
one portable folder with a single `pids` command.

## Rules

- No site data, recordings, samples, screenshots or customer documents in this
  repository, ever. Code and synthetic fixtures only.
- Read-only towards the plant network. Nothing in here writes to, configures or
  acknowledges anything on it.
- Every shipped file is pinned by version and SHA-256.
