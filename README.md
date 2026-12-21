# TV Renamer

TV Renamer renames Automatic Ripping Machine (ARM) MakeMKV title files like `Movie_t01.mkv` into
Jellyfin-style episodes, but only after you approve the plan. It watches your ARM TV inbox, measures
each title with `ffprobe`, matches titles to episodes from TVMaze or a local `metadata.json`, and moves
files without ever overwriting an existing one.

The default stack is **one container**: a supervisor runs the web UI and the background worker together.
Everything is also available as two containers if you want the web process to keep read-only media
mounts; see `compose.split.yaml`.

- Full technical definition and handover notes: [agents.md](agents.md)
- Security policy and deployment duties: [SECURITY.md](SECURITY.md)
- Threat model and advisory status: [THREAT_MODEL.md](THREAT_MODEL.md)
- License: [MIT](LICENSE)

## Requirements

- A Linux Docker host with the Compose v2 plugin
- An ARM TV inbox and a Jellyfin TV library
- A state directory on local storage with hard-link support (not NFS or SMB)
- A LAN-only deployment: TV Renamer has no per-user accounts, so keep it off the public internet

## Setup

```sh
docker network create --ipv6 tv-renamer
git clone https://github.com/erikellsinger/tv-renamer.git
cd tv-renamer
cp .env.example .env
chmod 600 .env
```

Edit `.env`:

| Variable | What to put there |
| --- | --- |
| `INCOMING_HOST_PATH` | Host path of the ARM TV inbox |
| `LIBRARY_HOST_PATH` | Host path of the Jellyfin TV library |
| `STATE_HOST_PATH` | Host directory for SQLite, keys, plans, and cache |
| `RENAMER_USER`, `RENAMER_PASSWORD` | Basic-auth credentials (still required on a LAN) |
| `OUTPUT_MODE` | `library` (default) or `in_place` |

If the GHCR package is private (new packages start private), log in once before pulling:

```sh
echo "<your-github-token>" | docker login ghcr.io -u <your-github-user> --password-stdin
```

```sh
docker compose pull
docker compose up -d
docker compose ps
```

The app is published on host port `8080` (`RENAMER_PORT` to change it), so you can browse to
`http://<host-ip>:8080` from the LAN. Two flags matter for that:

- **Plain HTTP needs `RENAMER_SECURE_COOKIES=0`.** With the default of `1` the browser receives a
  `Secure` session cookie, withholds it over `http`, and every form submission fails with 400.
- **No proxy means `RENAMER_PROXY_FIX=0`.** The default trusts one proxy hop.

Prefer TLS? Point a reverse proxy at `tv-renamer-web:8080` on the `tv-renamer` network, set
`RENAMER_PROXY_FIX` to the real hop count, and either drop the `ports:` entry or bind it to
`127.0.0.1:8080:8080`. Either way, do not forward the port from your router.

To build locally instead of pulling:

```sh
docker compose up -d --build
```

Want the web process to keep read-only media mounts? Use the split stack:

```sh
docker compose -f compose.split.yaml up -d
```

## Use it

1. ARM drops a folder of titles into the inbox. After the settle window the worker builds a plan and the
   job shows up as `ready`.
2. Open the job, check the show, season, confidence, warnings, and file list. Fix an episode number while
   the job is `ready` if the match is close but wrong. The plan takes the show year and season from the
   folder path (`Show (Year)/Season NN`) and from TVMaze metadata, and warns when it has to guess season 1.
3. Approve. The worker moves the files; nothing is overwritten, and leftovers are reported, not deleted.
4. Run a Jellyfin library scan — TV Renamer never calls the Jellyfin API.
5. If something is wrong, Undo restores the original paths for that run.

Conflicts are handled with `skip` (default) or `suffix` (`Show S01E01 - Title (1).mkv`), set in Settings.

## Operate it

- **Update:** `docker compose pull && docker compose up -d`. Images rebuild weekly from the rolling base.
- **Back up:** incoming media, the Jellyfin library, and `STATE_HOST_PATH`, independently.
- **Health:** `docker compose ps`, `/healthz` (reports web status and worker heartbeat age), and
  `docker compose logs -f`.
- **Stuck or failed:** look for `cleanup_failed`, `ambiguous`, or `interrupted` rows on the job page.
  They mean the filesystem disagrees with the journal and want a human; do not delete files to clear them.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| Every page returns 503 | `RENAMER_USER` or `RENAMER_PASSWORD` missing |
| 401 loop behind the proxy | Proxy overriding `Authorization`, or wrong credentials |
| Forms fail with 400 on plain HTTP | `RENAMER_SECURE_COOKIES=1` with no TLS; set it to `0` |
| Container unhealthy | `/healthz` or the worker heartbeat failed; check logs for which |
| `docker compose pull` gives 401 | Private GHCR package, run `docker login ghcr.io` |
| Job stuck in `probing` | Matcher still running (up to `matcher_timeout`), or ffprobe hanging |
| Files not moving | Job not approved, or every target already exists (conflict policy `skip`) |
| Nothing appears at all | Inbox path wrong, or titles do not match `_tNN.mkv|mp4|m4v|ts` |

## Development

```sh
python3 -m pip install -r requirements.txt
python3 -m compileall -q app tests
python3 -m unittest discover -s tests   # 261 tests, fake ffprobe, no Docker needed
sh -n docker-entrypoint.sh
```

Architecture, invariants, and what still needs verification are in [agents.md](agents.md).
