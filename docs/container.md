# One user's Seawall in a container

`seawall serve` runs an agent's commands with the server's own privileges. That is fine on your own machine and not when a stranger is at the other end. The files in `deploy/` close one user's Seawall in, so that whatever the agent or its user does stays in that one container.

```
you ──> gate ──> seawall ──> gate ──> DeepSeek, Qwen, GLM, PyPI, npm
```

| Container | What it is |
| --- | --- |
| `seawall` | The HTTP service and the tools an agent needs: Python, Node.js, git, ripgrep, curl. |
| `gate` | The only way in and the only way out ([gate.py](../deploy/gate/gate.py)). In: it passes requests on, from this machine only. Out: it is a small proxy that knows a short list of hosts. |

## Trying it

```bash
cd deploy
cp .env.example .env          # then fill in a server token, the model's address and your key
docker compose up -d --build --wait
```

`.env.example` has the settings for DeepSeek, Qwen and GLM.

It answers on `http://127.0.0.1:8765` like any `seawall serve` (see [server.md](server.md)). `docker compose logs -f` follows it, `docker compose down` stops it and keeps the data. `docker compose down -v` **also deletes the data**.

## What stays and what goes

| Place | Contents | Kept when the container is replaced |
| --- | --- | --- |
| `/home/agent` (volume `files`) | the workspace, and packages the agent installs | yes |
| `/state` (volume `state`) | conversations, events, audit log, settings | yes |
| `/tmp` (memory, 256 MB) | temporary files | no |
| everything else | the image, read-only | it is the image |

The two volumes are separate so that a user who fills one with files does not stop the service from saving its own state.

## What holds it in

| Limit | Value | Where to change it |
| --- | --- | --- |
| User | `agent` (10001), no Linux capabilities, cannot gain privileges | |
| Root file system | read-only; Seawall's own Python environment belongs to root | |
| CPU | 1 | `SEAWALL_CPUS` |
| Memory | 1 GB, no swap. A command that needs more is killed; the service goes on | `SEAWALL_MEMORY` |
| Processes | 256 | `pids_limit` |
| Tasks at once | 1 | `CMD` in the Dockerfile |
| Model calls per message | 100 | `CMD` in the Dockerfile |
| Events | deleted after 30 days | `CMD` in the Dockerfile |

## The network

The container is on a network that leads nowhere: it has no route out, no address of the host, and no forwarding of name lookups (a lookup can carry data out). What it has is the address of `gate`, which lets a connection through only if

1. it is HTTPS on port 443;
2. the host is in [allowlist.txt](../deploy/gate/allowlist.txt);
3. the host does not resolve to an internal address, such as the server's own network or `169.254.169.254`, where cloud machines hand out credentials;
4. the TLS greeting names that same host. Sites on a shared CDN could otherwise be reached through a tunnel to an allowed one.

To allow another host, add it to `allowlist.txt` and run `docker compose up -d --build gate`, or name it in the gate's environment variable `GATE_EXTRA_HOSTS`. Prefer whole host names. A leading dot opens every name below a domain, which is wrong wherever strangers can get one (storage buckets, site hosting).

A refused connection gets `403` with the reason in the status line, so the agent can see why. Every connection is logged with its host: `docker compose logs gate`.

The `web_search` tool does not work with this list, and `web_fetch` works for the listed hosts only.

## On a Linux server

[compose.server.yaml](../deploy/compose.server.yaml) adds two protections that Docker Desktop cannot give:

- **gVisor**, which gives the container a kernel of its own. Ordinary containers share the server's, and a hole in it is a way out. [Install `runsc`](https://gvisor.dev/docs/user_guide/install/) first.
- **Disk limits**: 5 GB for the user's files, 1 GB for Seawall's state (`SEAWALL_FILES_SIZE`, `SEAWALL_STATE_SIZE`). Docker can cap a volume only if `/var/lib/docker` is on XFS mounted with `pquota`; elsewhere it refuses to create the volume. Without this file **the disk is not limited**.

```bash
docker compose -f compose.yaml -f compose.server.yaml up -d --build --wait
```

This file has not been run on a server yet. Check it there before anyone uses it (next section).

## Checking it

```bash
python3 scripts/test_container_e2e.py                          # the real containers, with a scripted model
SEAWALL_E2E_SERVER=1 python3 scripts/test_container_e2e.py     # on a server: gVisor and disk limits as well
```

It builds the images, starts them under a name of its own, tries to get out in the ways listed above, replaces the container to see that nothing is lost, and removes everything it made. It needs Docker and an internet connection, and no API key. `tests/test_deploy` covers the proxy without Docker.

## What it does not do

- **It does not hide the user's key from the user's agent.** The key and the server token are in the container's environment, and a command can print them. Each user brings their own key and has a container of their own, so nobody sees another's; and the list of hosts leaves few places to send it.
- **It cannot see what is sent to an allowed host.** npm and PyPI are also places to publish to, so someone who gets the agent to run their code could send data out through them. Take them off the list if that matters more than installing packages.
- **The audit log is only as safe as the container.** Commands run as the same user as the service and can change files in `/state`.
- **It is one user.** Accounts, one container per person and starting and stopping them belong to the gateway, a project of its own (`seawall-gateway`).
