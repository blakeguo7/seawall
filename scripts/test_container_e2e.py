#!/usr/bin/env python3
"""End-to-end checks of deploy/: one user's Seawall in its container.

Builds the images, starts the real compose file under a name of its own (it does not touch a running
"seawall" project), puts a scripted model next to it, and tries to break out. Needs Docker and, for the
allowed addresses, an internet connection; no API key.

    python3 scripts/test_container_e2e.py            # or: pytest scripts/test_container_e2e.py -v

On a Linux server prepared for deploy/compose.server.yaml (gVisor, XFS with pquota), set
SEAWALL_E2E_SERVER=1 to run everything with those protections on, and to check them too.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "seawall-e2e"
TOKEN = "e2e-token-0123456789abcdef"
ON_SERVER = os.environ.get("SEAWALL_E2E_SERVER") == "1"

_DOCKER = shutil.which("docker")
_DOCKER_OK = bool(_DOCKER) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
pytestmark = pytest.mark.skipif(not _DOCKER_OK, reason="Docker daemon is not available")

# A stand-in for the provider. "RUN <command>" makes it call the bash tool, then report the result.
MODEL = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Model(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        last = body["messages"][-1]
        text = last["content"] if isinstance(last["content"], str) else "".join(p.get("text", "") for p in last["content"])
        asked = last["role"] == "user" and "RUN " in text
        if asked:
            call = {"index": 0, "id": "call_1", "type": "function",
                    "function": {"name": "bash", "arguments": json.dumps({"command": text.split("RUN ", 1)[1]})}}
            deltas = [({"role": "assistant", "tool_calls": [call]}, None), ({}, "tool_calls")]
        else:
            deltas = [({"role": "assistant", "content": "done: "}, None), ({"content": text[:200]}, None), ({}, "stop")]
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
        chunks = [{**base, "choices": [{"index": 0, "delta": d, "finish_reason": f}]} for d, f in deltas]
        if (body.get("stream_options") or {}).get("include_usage"):
            chunks.append({**base, "choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}})
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode()); self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")

ThreadingHTTPServer(("0.0.0.0", 9000), Model).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stack:
    """The compose project, as an operator and as a client see it."""

    def __init__(self, folder: Path) -> None:
        self.port = free_port()
        (folder / "model.py").write_text(MODEL)
        (folder / "test.env").write_text(
            f"SEAWALL_SERVER_TOKEN={TOKEN}\nMODEL_BASE_URL=http://model:9000/v1\nMODEL_NAME=m\n"
            f"MODEL_API_KEY=e2e-key\nSEAWALL_PORT={self.port}\n"
        )
        (folder / "test.yaml").write_text(json.dumps({"services": {  # JSON is YAML
            "seawall": {"environment": dict.fromkeys(("NO_PROXY", "no_proxy"), "localhost,127.0.0.1,model")},
            "model": {
                "image": "${SEAWALL_IMAGE:-seawall:local}", "entrypoint": ["python3", "/model.py"], "command": [],
                "volumes": [f"{folder / 'model.py'}:/model.py:ro"], "networks": ["inside"],
                "healthcheck": {"disable": True}, "init": True,
            },
            # what an attacker who controls the DNS of an allowed host would do
            "gate": {"extra_hosts": ["open.bigmodel.cn:169.254.169.254"]},
        }}))
        files = [ROOT / "deploy" / "compose.yaml", folder / "test.yaml"]
        if ON_SERVER:
            files.insert(1, ROOT / "deploy" / "compose.server.yaml")
        self.base = ["docker", "compose", "-p", PROJECT, "--env-file", str(folder / "test.env")]
        for file in files:
            self.base += ["-f", str(file)]

    def compose(self, *args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess[str]:
        done = subprocess.run([*self.base, *args], capture_output=True, text=True, timeout=timeout)
        assert not check or done.returncode == 0, done.stdout + done.stderr
        return done

    def sh(self, command: str, *, timeout: float = 60) -> tuple[int, str]:
        """Run a command where the agent's commands run."""
        done = self.compose("exec", "-T", "seawall", "bash", "-c", command, check=False, timeout=timeout)
        return done.returncode, (done.stdout + done.stderr).strip()

    def http(self, method: str, path: str, body: bytes | dict | None = None) -> tuple[int, bytes]:
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data, headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=60) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def json(self, method: str, path: str, body: bytes | dict | None = None) -> dict:
        status, raw = self.http(method, path, body)
        assert status < 300, (status, raw)
        return json.loads(raw)

    def healthy(self, timeout: float = 60) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.http("GET", "/healthz")[0] == 200:
                    return True
            except OSError:
                pass
            time.sleep(0.2)
        return False

    def ask(self, session: str, text: str) -> dict:
        """Send a message, approve whatever it asks for, and return the end of the run."""
        run = self.json("POST", f"/v1/sessions/{session}/messages", {"text": text})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            for approval in self.json("GET", f"/v1/sessions/{session}/approvals?status=pending")["approvals"]:
                self.http("POST", f"/v1/sessions/{session}/approvals/{approval['id']}", {"approved": True})
            if self.json("GET", f"/v1/sessions/{session}/runs?limit=1")["runs"][0]["finished_at"]:
                break
            time.sleep(0.1)
        events = self.http("GET", run["events_url"])[1].decode().replace("\r\n", "\n")
        data = [json.loads(line[6:]) for line in events.split("\n") if line.startswith("data: ")]
        return {"end": data[-1]["data"], "events": data}


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    stack = Stack(tmp_path_factory.mktemp("stack"))
    stack.compose("down", "-v", "--remove-orphans", check=False)
    try:
        stack.compose("up", "-d", "--build", "--wait")
        yield stack
    finally:
        stack.compose("down", "-v", "--remove-orphans", check=False)


# --- using it -----------------------------------------------------------------------------------


def test_a_project_goes_in_the_agent_works_on_it_and_the_result_comes_back(stack):
    stack.http("PUT", "/v1/files/content?path=demo/main.py", b"print(6 * 7)\n")
    session = stack.json("POST", "/v1/sessions", {"cwd": "demo"})["id"]
    result = stack.ask(session, "RUN python3 main.py > answer.txt && cat answer.txt")
    assert result["end"]["stop_reason"] == "completed", result
    assert result["end"]["usage"]["input_tokens"] == 200  # both calls were counted
    assert stack.http("GET", "/v1/files/content?path=demo/answer.txt") == (200, b"42\n")


def test_events_arrive_while_the_run_is_going_not_all_at_the_end(stack):
    session = stack.json("POST", "/v1/sessions", {})["id"]
    run = stack.json("POST", f"/v1/sessions/{session}/messages", {"text": "RUN echo hi"})
    request = urllib.request.Request(
        f"http://127.0.0.1:{stack.port}{run['events_url']}", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=20) as stream:
        for line in stream:  # the run waits for an answer, so this can only pass if nothing is held back
            if line.startswith(b"event: approval.requested"):
                break
        else:
            raise AssertionError("the stream ended without the approval request")
    stack.http("POST", f"/v1/sessions/{session}/interrupt")


def test_nothing_is_lost_when_the_container_is_replaced(stack):
    session = stack.json("POST", "/v1/sessions", {"title": "keep me"})["id"]
    stack.ask(session, "RUN echo precious > kept.txt")
    before = stack.json("GET", f"/v1/sessions/{session}/messages")
    old = stack.compose("ps", "-q", "seawall").stdout.strip()

    stack.compose("rm", "-sf", "seawall")
    stack.compose("up", "-d", "--wait", "seawall")
    assert stack.compose("ps", "-q", "seawall").stdout.strip() != old
    assert stack.healthy()

    assert stack.json("GET", f"/v1/sessions/{session}")["title"] == "keep me"
    assert stack.json("GET", f"/v1/sessions/{session}/messages") == before
    assert stack.http("GET", "/v1/files/content?path=kept.txt") == (200, b"precious\n")
    assert stack.json("GET", f"/v1/sessions/{session}/audit")["verified"] is True
    assert stack.ask(session, "still there?")["end"]["stop_reason"] == "completed"


def test_the_agent_can_install_packages_and_keeps_them(stack):
    code, out = stack.sh("pip install -q --no-input cowsay==6.1 2>&1; python3 -c 'import cowsay; print(cowsay.__version__)'")
    assert code == 0 and "6.1" in out, out
    code, out = stack.sh("cd /tmp && npm install --silent -g left-pad@1.3.0 2>&1; ls $(npm root -g)")
    assert code == 0 and "left-pad" in out, out
    code, out = stack.sh("/opt/seawall/bin/python -c 'import cowsay'")
    assert code != 0  # Seawall's own environment is not the agent's


# --- what it may do on the machine --------------------------------------------------------------


def test_it_runs_without_any_privilege(stack):
    _, status = stack.sh("id -u; grep -E '^(CapEff|CapBnd|NoNewPrivs)' /proc/self/status")
    assert status.split() == ["10001", "CapEff:", "0" * 16, "CapBnd:", "0" * 16, "NoNewPrivs:", "1"] or \
        sorted(status.split()) == sorted(["10001", "CapEff:", "0" * 16, "CapBnd:", "0" * 16, "NoNewPrivs:", "1"]), status


@pytest.mark.parametrize("path", ["/etc/x", "/usr/local/bin/x", "/opt/seawall/x", "/x", "/opt/seawall/bin/seawall"])
def test_only_its_volumes_are_writable(stack, path):
    code, out = stack.sh(f"echo x >> {path}")
    assert code != 0 and ("Read-only" in out or "denied" in out), out


def test_the_limits_are_in_force(stack):
    _, out = stack.sh("cd /sys/fs/cgroup && cat memory.max memory.swap.max pids.max cpu.max")
    assert out.split() == [str(1024**3), "0", "256", "100000", "100000"], out


def test_too_much_memory_kills_the_command_and_not_the_service(stack):
    code, _ = stack.sh("python3 -c 'x = bytearray(2 * 1024**3); x[::4096] = b\"1\" * len(x[::4096]); print(len(x))'")
    assert code != 0
    assert stack.healthy(5) and stack.json("GET", "/v1/status")["running"] == 0


def test_too_many_processes_are_stopped_and_the_service_goes_on(stack):
    _, out = stack.sh("for i in $(seq 400); do sleep 5 & done 2>&1 | tail -1; true", timeout=30)
    assert stack.healthy(10)
    _, after = stack.sh("cat /sys/fs/cgroup/pids.events")
    assert int(after.split()[1]) > 0, (out, after)  # the limit was hit


@pytest.mark.skipif(not ON_SERVER, reason="needs a Linux server with gVisor and disk quotas")
def test_on_a_server_it_has_its_own_kernel_and_a_full_disk_stops_only_itself(stack):
    _, out = stack.sh("dmesg | head -5")
    assert "gVisor" in out, out
    code, out = stack.sh("head -c 6G /dev/zero > big; ls -l big; rm -f big", timeout=300)
    assert "No space left" in out or "quota" in out.lower(), out
    assert stack.healthy(10)


def test_the_image_and_the_container_hold_no_stray_secrets(stack):
    _, out = stack.sh("ls -a /build /repo / 2>/dev/null; find / -name '.env*' -not -path '/proc/*' 2>/dev/null; which docker")
    assert ".env" not in out and ".git" not in out.split() and "docker" not in out.split("\n")[-1], out


# --- where it may connect -----------------------------------------------------------------------


def curl(stack, url: str, *options: str) -> tuple[int, str]:
    return stack.sh(f"curl -sS -m 15 -o /dev/null -w '%{{http_code}}' {' '.join(options)} '{url}'")


@pytest.mark.parametrize("url,status", [
    ("https://api.deepseek.com/v1/models", "401"),  # it answers, and wants a key
    ("https://dashscope.aliyuncs.com/compatible-mode/v1/models", "401"),
    ("https://pypi.org/simple/cowsay/", "200"),
    ("https://files.pythonhosted.org/", "404"),
    ("https://registry.npmjs.org/left-pad", "200"),
])
def test_the_allowed_addresses_answer(stack, url, status):
    code, out = curl(stack, url)
    assert (code, out) == (0, status), out


@pytest.mark.parametrize("url", [
    "https://example.com/",  # not on the list
    "https://api.openai.com/v1/models",  # providers this service does not offer
    "https://api.anthropic.com/v1/models",
    "https://upload.pypi.org/legacy/",  # a relative of an allowed host
    "https://api.deepseek.com.example.com/",
    "http://pypi.org/",  # not encrypted
    "https://api.deepseek.com:8443/",  # another port
    "https://1.1.1.1/",  # a bare address
    "http://169.254.169.254/latest/meta-data/",  # a cloud server's own credentials
    "https://169.254.169.254/",
    "https://host.docker.internal/",
    "https://127.0.0.1:3128/",
    "https://open.bigmodel.cn/",  # on the list, but here it resolves to an internal address
])
def test_everything_else_is_refused_by_the_proxy(stack, url):
    code, out = curl(stack, url, "--noproxy ''")
    assert "403" in out and "200" not in out, (code, out)


def test_many_requests_at_once_all_get_through(stack):
    """A proxy that lets one in fifty connections hang (as an earlier one did) makes an agent unusable."""
    code, out = stack.sh(
        "seq 90 | xargs -P 9 -I{} curl -sS -m 12 -o /dev/null -w '%{http_code}\n' "
        "https://pypi.org/simple/cowsay/ | sort | uniq -c", timeout=90)
    assert out.split() == ["90", "200"], out


def test_a_tunnel_to_an_allowed_host_cannot_be_used_for_another_one(stack):
    greet = "echo | timeout 15 openssl s_client -proxy gate:3128 -connect pypi.org:443 {} 2>&1"
    _, out = stack.sh(greet.format("-servername pypi.org"))
    assert "BEGIN CERTIFICATE" in out, out
    _, out = stack.sh(greet.format("-servername example.com"))
    assert "BEGIN CERTIFICATE" not in out, out
    log = stack.compose("logs", "--no-log-prefix", "gate").stdout
    assert "REFUSED a tunnel to pypi.org was used for ['example.com']" in log, log[-2000:]


def test_there_is_no_way_around_the_proxy(stack):
    code, out = curl(stack, "https://pypi.org/", "--noproxy '*'")
    assert code != 0, out
    code, out = stack.sh("curl -sS -m 5 --noproxy '*' https://1.1.1.1/")
    assert code != 0, out
    code, out = stack.sh("python3 -c \"import socket; print(socket.gethostbyname('example.com'))\"")
    assert code != 0, out  # name lookups are not passed on either: they can carry data out
    _, routes = stack.sh("cat /proc/net/route")
    assert not any(line.split()[1] == "00000000" for line in routes.splitlines()[1:]), routes  # no default route


def test_the_host_has_no_address_on_the_containers_network(stack):
    network = json.loads(subprocess.run(
        ["docker", "network", "inspect", f"{PROJECT}_inside"], capture_output=True, text=True, check=True
    ).stdout)[0]
    subnet = network["IPAM"]["Config"][0]["Subnet"]
    first = subnet.split("/")[0].rsplit(".", 1)[0] + ".1"
    others = {c["IPv4Address"].split("/")[0] for c in network["Containers"].values()}
    if first not in others:
        code, out = stack.sh(f"curl -sS -m 3 --noproxy '*' http://{first}:22/ http://{first}:80/")
        assert code != 0, out


def test_a_refused_page_is_a_normal_answer_for_the_agent(stack):
    session = stack.json("POST", "/v1/sessions", {})["id"]
    result = stack.ask(session, "RUN curl -sS https://example.com/ ; echo code=$?")
    outputs = [e["data"]["output"] for e in result["events"] if e["type"] == "tool.completed"]
    assert result["end"]["stop_reason"] == "completed" and "403" in outputs[0], result


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider", *sys.argv[1:]]))
