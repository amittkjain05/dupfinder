# Security design and review

## Threat model in one paragraph

DupFinder runs on a home PC. The web UI and database run in Docker; a Python agent runs on
each Windows PC and is the only part that touches files. The things worth protecting are
your files (the agent can move and delete them) and the list of file names in the database.
By default nothing listens on the network: the server is bound to `127.0.0.1`.

## Authentication

| Who | How |
|---|---|
| Browser | One admin password, stored only as a PBKDF2-SHA256 hash (600,000 iterations). Login sets a signed, HttpOnly, SameSite=Lax cookie valid for 30 days. 10 wrong passwords in 5 minutes pause logins. |
| Agent on this PC | `AGENT_TOKEN` from `.env` (256-bit random), compared in constant time. |
| Agents on other PCs | Their own token, obtained with a single-use 6-character pairing code that expires after 10 minutes. Stored hashed (SHA-256) and revocable in the web UI. |

## Web protections

- Every state-changing form and JSON request checks that `Origin`/`Referer` matches the host (CSRF).
- Jinja auto-escaping everywhere; data passed to page scripts uses `tojson`, and scripts build
  the DOM with `textContent`, so file and folder names can't inject HTML.
- Headers: `Content-Security-Policy` (self only, `frame-ancestors 'none'`), `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, and `Cache-Control: no-store` on pages.
- The login redirect (`next=`) only accepts local paths.

## File safety on the agent

- The agent only touches drives connected to its own PC; USB drives are verified by their
  marker ID, not by drive letter.
- Every path from the server is checked to stay **inside the drive root**, and trash
  operations (restore, permanent delete) only work **inside `.dupfinder/trash/`**. The server
  also refuses trash paths outside that folder. So a compromised paired PC can't make another
  PC's agent move or delete arbitrary files.
- Before a copy is moved to the trash, both it and the copy you keep are re-hashed (BLAKE3).
- Symlinks and junctions are never followed.

## Containers

| Setting | server | db |
|---|---|---|
| Base image | `python:3.13-alpine`, security updates applied at build | `postgres:16-alpine`, security updates applied, `gosu` removed |
| User | `dupfinder` (uid 10001) | `postgres` (uid 70) |
| Linux capabilities | none (`cap_drop: ALL`) | none (`cap_drop: ALL`) |
| `no-new-privileges` | yes | yes |
| Root filesystem | read-only (`/tmp` is a small tmpfs) | read-only (data volume and tmpfs for socket and `/tmp`) |
| pip / setuptools in image | removed | n/a |
| Network | `127.0.0.1:8080` only, unless `-AllowNetwork` | internal network only: no published port, no internet |
| Process limit | 200 | 200 |

Check it yourself:

```powershell
docker compose exec server id          # uid=10001(dupfinder)
docker compose exec db id              # uid=70(postgres)
docker inspect dupfinder-server-1 --format "{{.HostConfig.CapDrop}} {{.HostConfig.ReadonlyRootfs}}"
```

## Automated checks (GitHub Actions, every push)

- `pip-audit`: known vulnerabilities in the server and agent dependencies
- `bandit`: risky Python code patterns
- Trivy: HIGH and CRITICAL vulnerabilities with an available fix in both images (the build fails on any)
- A check that both containers run as non-root with zero effective capabilities
- Dependabot opens weekly pull requests for dependency, base image and Actions updates

## Review done before the first public release (December 2026)

| Finding | Severity | Fix |
|---|---|---|
| A paired PC (or anything holding an agent token) could report a trash path outside the trash folder; a later *Restore* or *Empty trash* would then move or delete that file on another PC. | High | Agent confines all server paths to the drive and trash operations to `.dupfinder/trash/`; server validates trash paths. Tests added. |
| Login redirect accepted `/\evil.example`, which browsers treat as another site (open redirect). | Medium | Backslashes, control characters and hosts are rejected. Test added. |
| Folder selection was embedded in a page script with `| safe` instead of `tojson`. | Low | Switched to `tojson`. |
| No clickjacking or content-security headers. | Low | Security headers middleware added. |
| Login form had no CSRF/origin check. | Low | Same-origin check added. |
| Base images contained fixable OS CVEs; the official postgres image ships an outdated `gosu`. | Medium | Alpine bases with updates applied at build, pip and gosu removed. |

Dependency audit (`pip-audit`) found no known vulnerabilities; `bandit` reported only false
positives (help texts containing the word "token").

Known limitations: traffic between PCs is plain HTTP (use `-AllowNetwork` only on your own
private Wi-Fi); there is one admin account; logging out clears the cookie in that browser but
doesn't revoke cookies copied elsewhere (changing the password does).
