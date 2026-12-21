# TV Renamer

TV Renamer renames Automatic Ripping Machine (ARM) MakeMKV title files like `Movie_t01.mkv` into
Jellyfin-style episodes, but only after you approve the plan. It watches your ARM TV inbox, measures
each title with `ffprobe`, matches titles to episodes from TVMaze or a local `metadata.json`, and moves
files without ever overwriting an existing one.

- Full technical definition and handover notes: [agents.md](agents.md)
- Security policy and deployment duties: [SECURITY.md](SECURITY.md)
- Threat model and advisory status: [THREAT_MODEL.md](THREAT_MODEL.md)
- License: [MIT](LICENSE)

## Requirements

- A Linux Docker host with the Compose v2 plugin
- An ARM TV inbox and a Jellyfin TV library
- A state directory on local storage with hard-link support (not NFS or SMB)
- A TLS reverse proxy; the app itself publishes no port

## Setup

```sh
docker network create --ipv6 tv-renamer
git clone https://github.com/erikellsinger/tv-renamer.git
cd tv-renamer
cp .env.example .env
chmod 600 .env
```

Edit `.env` and set:

| Variable | What to put there |
| --- | --- |
| `INCOMING_HOST_PATH` | Host path of the ARM TV inbox |
| `LIBRARY_HOST_PATH` | Host path of the Jellyfin TV library |
| `STATE_HOST_PATH` | Host directory for SQLite, keys, plans, and cache |
| `RENAMER_USER`, `RENAMER_PASSWORD` | Long unique Basic-auth credentials |

Keep `.env` root-owned, mode 0600, outside version control. Without both credentials the app returns
503 on every page except `/healthz` by design.

If the GHCR package is private (new packages start private), log in once before pulling:

```sh
echo "<your-github-token>" | docker login ghcr.io -u <your-github-user> --password-stdin
```

```sh
docker compose pull
docker compose up -d
docker compose ps
```

Point your TLS proxy at `tv-renamer-web:8080` on the `tv-renamer` network, force HTTPS, and log in with
the credentials above. With Nginx Proxy Manager, make sure it preserves the `Authorization` header and
that you do not stack a second Basic-auth layer.

## Use it

1. ARM drops a folder of titles into the inbox. After the settle window the worker builds a plan and the
   job shows up as `ready`.
2. Open the job, check the show, season, confidence, warnings, and file list. Fix an episode number while
   the job is `ready` if the match is close but wrong.
3. Approve. The worker moves the files; nothing is overwritten, and leftovers are reported, not deleted.
4. Run a Jellyfin library scan — TV Renamer never calls the Jellyfin API.
5. If something is wrong, Undo restores the original paths for that run.

Conflicts are handled with `skip` (default) or `suffix` (`Show S01E01 - Title (1).mkv`); both are set in
Settings. In-place renaming and the TrueNAS example are covered by `compose.in-place.yaml` and
`compose.truenas.example.yaml`.

## Operate it

- **Update:** `docker compose pull && docker compose up -d`. Images rebuild weekly from the rolling base.
- **Back up:** incoming media, the Jellyfin library, and `STATE_HOST_PATH`, independently.
- **Health:** `docker compose ps`, plus `/healthz` (reports worker heartbeat age) and the container logs
  (`docker compose logs -f worker`).
- **Stuck or failed:** look for `cleanup_failed`, `ambiguous`, or `interrupted` rows on the job page.
  They mean the filesystem disagrees with the journal and want a human; do not delete files to clear them.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| Every page returns 503 | `RENAMER_USER` or `RENAMER_PASSWORD` missing |
| 401 loop behind the proxy | Proxy overriding `Authorization`, or wrong credentials |
| Worker container unhealthy | No heartbeat within matcher timeout + scan intervals; check logs |
| Job stuck in `probing` | Matcher still running (up to `matcher_timeout`), or ffprobe hanging |
| Files not moving | Job not approved, or every target already exists (conflict policy `skip`) |
| Nothing appears at all | Inbox path wrong, or titles do not match `_tNN.mkv|mp4|m4v|ts` |

## Development

```sh
python3 -m pip install -r requirements.txt
python3 -m compileall -q app tests
python3 -m unittest discover -s tests   # 212 tests, fake ffprobe, no Docker needed
sh -n docker-entrypoint.sh
```

Details on architecture, invariants, and what still needs verification are in [agents.md](agents.md).
