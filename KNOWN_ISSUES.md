# Known issues

Both rough edges found during review (2026-10-25) are gone since 0.2.0. They are kept here
so they are not rediscovered from scratch.

## 1. Port probing could step outside the declared port window

Resolved. Ports are no longer derived from a hash: an instance is keyed by
`(project path, context)` and takes the first free port inside
`[port_base, port_base + port_range)`, so it never leaves the window.

## 2. A freed lower port could shadow an existing warm instance

Resolved. A session looks its instance up in the registry by `(project path, context)`
before it takes a port, so a freed port cannot hide a warm instance. Entries written by the
old scheme are adopted under the new key on first use, so an upgrade does not start a second
Serena next to a warm one.
