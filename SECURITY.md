# Security policy

## Supported version

Only the latest fixed release (and recent maintained releases listed in
`docs/install.md`) is supported. Do not deploy from moving branches or accept
real customer data until the release has passed clean Ubuntu installation,
HTTPS/access, backup/restore, sensitive-data scan, and checksum verification.

BizHub's security boundary is single-company, single-instance: one isolated
ERPNext ledger and runtime per company. Multi-user accounts and role-based
access control (RBAC) are enforced by ERPNext's native users, roles, role packs
(such as owner/administrator, finance, order-entry, and read-only), and
field-level `permlevel` locks (including `permlevel=1` protection on cost and
gross-profit fields). External AI assistants and built-in workers use separate
ERPNext accounts/API tokens or loopback-only OAuth2 authorization and inherit
only their assigned ERPNext role boundaries. BizHub does not claim SSO, MFA,
multi-tenancy, or a hardened public application port: bind to loopback or an
explicit private address behind HTTPS or Cloudflare Tunnel access control.

## Reporting a vulnerability

Use this repository's private GitHub Security Advisory reporting flow. Do not
open a public issue containing exploit details, customer data, credentials,
logs, database files, or private infrastructure information.

If a secret was exposed, revoke or rotate it immediately before waiting for a
code fix. A repository signature or digest proves source provenance; it does
not grant permission to install software or access customer systems.

Never place administrator passwords, secret-key files, tunnel credentials,
private keys, customer databases, or backup contents in Git, plans, MCP tool
arguments, command-line arguments, logs, or chat. Use the target TTY and a
host-local password file with restrictive permissions.

The MCP server accepts no arbitrary URL or shell command. Its instance origin
comes only from host configuration, and every formal business mutation still
requires a server-issued preview token and returns readback.
