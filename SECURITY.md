# Security policy

## Supported versions

TV Renamer is a personal-use, single-maintainer project. Security fixes land on `main` and in the
rolling `latest` image. There are no maintained release branches; run the newest image and rebuild
weekly.

## Reporting a vulnerability

Report vulnerabilities privately through the repository's **Security → Advisories → Report a
vulnerability** flow on GitHub. Do not open a public issue for a suspected vulnerability, and do not
include live credentials, personal media paths, or customer data in a report.

Please include:

- The affected component (`web`, `worker`, `matcher`, container build, or deployment files).
- The version, image digest, or commit you tested.
- Reproduction steps or a proof of concept that does not touch other people's systems.
- Whether the issue requires authentication, local access, or specially crafted media.

Expect an initial acknowledgement within about a week. There is no bug bounty.

## Scope

In scope:

- `app/` code, templates, and the container build in this repository.
- Authentication, CSRF, session, and header behavior of the web service.
- No-overwrite move, copy, undo, and recovery logic.
- Secret handling in the Dockerfile, entrypoint, Compose files, and CI.

Out of scope:

- Automatic Ripping Machine, Jellyfin, Nginx Proxy Manager, TrueNAS, TVMaze, and ffmpeg/ffprobe
  themselves. Report those upstream.
- Anything reachable only by someone who already has root on the Docker host.
- Missing features that are documented non-goals, such as multi-tenancy, malware scanning, or
  per-user accounts.

## Deployment duties

Running TV Renamer safely is largely a deployment responsibility:

- **Authenticate.** Set `RENAMER_USER` and `RENAMER_PASSWORD` to long unique values. Only set
  `RENAMER_ALLOW_UNAUTHENTICATED=1` on a network you fully trust. With no credentials configured,
  every route except `/healthz` returns 503 by design.
- **Keep it on the LAN.** This is a single-tenant, no-accounts service with no rate limiting. It publishes
  host port `8080` for LAN access; do not port-forward it to the internet. Terminate TLS at a reverse
  proxy if the LAN is not fully trusted, and do not stack two Basic-auth layers unless the first preserves
  the original `Authorization` header.
- **Know what plain HTTP costs.** Over `http`, Basic credentials and session cookies are readable on the
  LAN. You must also set `RENAMER_SECURE_COOKIES=0` or the browser withholds the session cookie and form
  submissions fail; doing so is a deliberate acceptance of that exposure.
- **Pick a topology knowingly.** The default single container mounts media read-write for both the web
  and worker processes, so a compromised web process can write media. Run `compose.split.yaml` if you want
  the web process to keep read-only media mounts.
- **Keep secrets out of the repository and out of bind mounts.** Secrets live in root-owned mode-0600
  env files outside version control and outside every container directory. `SECRET_KEY` may stay
  blank; TV Renamer then keeps a stable mode-0600 key in the state directory.
- **Back up independently.** Keep separate backups of incoming media, the Jellyfin library, and the
  state directory. The state directory holds the queue, journals, exclusions, the key, and the
  metadata cache.
- **Use local state storage.** SQLite in WAL mode and atomic moves need local storage with hard-link
  support. Do not put the state directory on NFS or SMB.
- **Rebuild and recheck.** Rebuild weekly so the rolling base image and dependencies move forward, and
  recheck the advisories listed in [THREAT_MODEL.md](THREAT_MODEL.md) before publishing an image.
- **Do not mount the Docker socket.** The stack needs no Docker API access.
- **Watch the journals.** Investigate `cleanup_failed`, `ambiguous`, and `interrupted` action rows and
  stale worker heartbeats instead of deleting files to make them disappear.

## Known limitations

- No built-in account system, per-user authorization, or request rate limiting. Use network controls.
- No malware scanning of media. Media arrives from your own ARM pipeline.
- ffmpeg/ffprobe parse untrusted media in native code; timeouts and resource limits reduce
  availability impact, not memory-safety risk.
- A compromised `web` process can edit the shared SQLite queue and ask the worker to perform approved
  operations.
- Single tenant only.

## Disclosure

Fixes are published on `main` with an explanatory commit and, where relevant, a note in
`THREAT_MODEL.md`. Credit is given in the commit or advisory unless you ask otherwise.
