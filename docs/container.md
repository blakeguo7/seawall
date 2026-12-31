# One user's Seawall in a container

`seawall serve` runs an agent's commands with the server's own privileges. That is fine on your own machine and not when a stranger is at the other end. The files in `deploy/` close one user's Seawall in, so that whatever the agent or its user does stays in that one container.

```
you ──> gate ──> seawall ──> gate ──> the model, and the web
```

| Container | What it is |
| --- | --- |
| `seawall` | The HTTP service and the tools an agent needs: Python, Node.js, git, ripgrep, curl. |
| `gate` | The only way in and the only way out ([gate.py](../deploy/gate/gate.py)). In: it passes requests on, from this machine only. Out: it is a small proxy that never leads to an internal address. It also keeps the API key and adds it to the requests to the model. |

## Trying it

```bash
cd deploy
cp .env.example .env          # then fill in a server token, the model's address and your key
docker compose up -d --build --wait
```

`.env.example` has the settings for DeepSeek, Qwen, GLM, Claude and OpenAI.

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
| Processes | 256 (with gVisor 2048, of which it needs about two for each) | `pids_limit` |
| Tasks at once | 1 | `CMD` in the Dockerfile |
| Model calls per message | 100 | `CMD` in the Dockerfile |
| Events | deleted after 30 days | `CMD` in the Dockerfile |

## No questions asked

Sessions in the container may use the permission mode `full_auto`, in which the agent does not ask before each command. What holds it in is the container, not somebody who reads every command. Calls labelled `critical` are still refused in every mode. Take `--allow-full-auto` out of the `CMD` in the Dockerfile to leave only `default` and `plan`.

## The network

The container is on a network that leads nowhere: it has no route out, no address of the host, and no forwarding of name lookups. What it has is the address of `gate`, which offers two ways on.

**To the model.** Seawall sends its requests to the gate without a key. The gate adds the key and passes them on to the provider, for chat requests only: one path, which depends on the interface the provider speaks (`MODEL_API`). So the key is not in the container, and a command that the agent was talked into running can neither read it nor give it away.

**To the web.** How far this leads is `NETWORK` in `deploy/.env`:

| | `open` (default) | `list` |
| --- | --- | --- |
| Where to | every public host | the hosts in [allowlist.txt](../deploy/gate/allowlist.txt) and `EXTRA_HOSTS` |
| Ports | 443 and 80: no mail, no SSH | 443 only |
| The TLS greeting must name the same host | no | yes: sites on a shared CDN could otherwise be reached through a tunnel to a listed one |

Neither leads to an internal address: not to the server's own network, nor to `169.254.169.254`, where cloud machines hand out credentials. The gate looks the host up itself and connects to the address it has checked.

A refused connection gets `403` with the reason in the status line, so the agent can see why. Every connection is logged with its host: `docker compose logs gate`.

In a list, prefer whole host names. A leading dot opens every name below a domain, which is wrong wherever strangers can get one (storage buckets, site hosting).

## On a Linux server

[compose.server.yaml](../deploy/compose.server.yaml) adds two protections that Docker Desktop cannot give:

- **gVisor**, which gives the container a kernel of its own. Ordinary containers share the server's, and a hole in it is a way out. [Install `runsc`](https://gvisor.dev/docs/user_guide/install/) first.
- **Disk limits**: 5 GB for the user's files, 1 GB for Seawall's state (`SEAWALL_FILES_SIZE`, `SEAWALL_STATE_SIZE`). Docker can cap a volume only if `/var/lib/docker` is on XFS mounted with `pquota`; elsewhere it refuses to create the volume. Without this file **the disk is not limited**. Docker also forgets the limit when a volume gets the name of one that was deleted since Docker was started; restart Docker before you create such a volume again.

```bash
docker compose -f compose.yaml -f compose.server.yaml up -d --build --wait
```

Check it on your server before anyone uses it (next section).

## Checking it

```bash
python3 scripts/test_container_e2e.py                          # the real containers, with a scripted model
SEAWALL_E2E_SERVER=1 python3 scripts/test_container_e2e.py     # on a server: gVisor and disk limits as well
```

It builds the images, starts them under a name of its own, tries to get out in the ways listed above, replaces the container to see that nothing is lost, and removes everything it made. It needs Docker and an internet connection, and no API key. `tests/test_deploy` covers the proxy without Docker.

## What it does not do

- **It does not keep the user's files secret from the web.** On an open network, a web page that talks the agent into it (prompt injection) can have it send files from the workspace anywhere. Use `list` for work that must not leak; even then, npm and PyPI are places to publish to as well.
- **It cannot stop the agent from using up the user's tokens.** The key is out of reach, but the model is not. `--max-turns` bounds one message.
- **It does not judge what the agent does on the web.** Traffic leaves from your server's address, so complaints about misuse come to you. Know whom you let in.
- **The audit log is only as safe as the container.** Commands run as the same user as the service and can change files in `/state`.
- **It is one user.** Accounts, one container per person and starting and stopping them belong to the gateway, a project of its own (`seawall-gateway`).
