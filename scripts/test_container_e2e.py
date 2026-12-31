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
import secrets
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
TOKEN = "e2e-token-0123456789abcdef"
KEY = "e2e-key-that-stays-in-the-gate"
ON_SERVER = os.environ.get("SEAWALL_E2E_SERVER") == "1"
# On a server another name each time: Docker does not limit a volume whose name it has had since it was started.
PROJECT = "seawall-e2e" + (f"-{secrets.token_hex(2)}" if ON_SERVER else "")

_DOCKER = shutil.which("docker")
_DOCKER_OK = bool(_DOCKER) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
pytestmark = pytest.mark.skipif(not _DOCKER_OK, reason="Docker daemon is not available")

# A stand-in for the provider, outside the closed network. It wants the right key. "RUN <command>" makes
# it call the bash tool, then report the result.
MODEL = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Model(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.headers["authorization"] != "Bearer KEY":
            self.send_response(401); self.end_headers(); return
        if self.path != "/v1/chat/completions":
            return self.other_interface(body)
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

    def other_interface(self, body):
        """Claude's and OpenAI's own. The answer to a tool's result shows whether the reasoning came back with it."""
        claude = self.path == "/v1/messages"
        sent = json.dumps(body["messages"] if claude else body["input"])
        command = json.dumps({"command": "echo by its own interface > own.txt"})
        if "own.txt" not in sent:
            events = [
                {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sealed"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": command}},
                {"type": "content_block_stop", "index": 1},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 5}},
                {"type": "message_stop"},
            ] if claude else self.response([
                {"type": "reasoning", "id": "r1", "summary": [], "encrypted_content": "sealed"},
                {"type": "function_call", "id": "f1", "call_id": "t1", "name": "bash", "arguments": command, "status": "completed"},
            ])
        else:
            text = "reasoning came back" if '"sealed"' in sent else "reasoning was lost"
            events = [
                {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}},
                {"type": "message_stop"},
            ] if claude else self.response([{"type": "message", "id": "a1", "role": "assistant", "status": "completed",
                                             "content": [{"type": "output_text", "text": text, "annotations": []}]}])
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()); self.wfile.flush()

    def response(self, output):
        return [{"type": "response.completed", "sequence_number": 1, "response": {
            "id": "r", "object": "response", "created_at": 1, "model": "m", "status": "completed", "output": output, "error": None,
            "incomplete_details": None, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "metadata": {}, "instructions": None,
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 1}}}}]

ThreadingHTTPServer(("0.0.0.0", 9000), Model).serve_forever()
'''.replace("KEY", KEY)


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
            f"MODEL_API_KEY={KEY}\nSEAWALL_PORT={self.port}\n"
        )
        (folder / "test.yaml").write_text(json.dumps({"services": {  # JSON is YAML
            "model": {
                "image": "${SEAWALL_IMAGE:-seawall:local}", "entrypoint": ["python3", "/model.py"], "command": [],
                "volumes": [f"{folder / 'model.py'}:/model.py:ro"], "networks": ["outside"],
                "healthcheck": {"disable": True}, "init": True,
            },
            # what an attacker who controls the DNS of an allowed host would do; and on Linux, unlike on a Mac,
            # the host has no name of its own
            "gate": {"extra_hosts": ["open.bigmodel.cn:169.254.169.254", "host.docker.internal:host-gateway"]},
        }}))
        files = [ROOT / "deploy" / "compose.yaml", folder / "test.yaml"]
        if ON_SERVER:
            files.insert(1, ROOT / "deploy" / "compose.server.yaml")
        self.base = ["docker", "compose", "-p", PROJECT, "--env-file", str(folder / "test.env")]
        for file in files:
            self.base += ["-f", str(file)]

    def compose(
        self, *args: str, check: bool = True, timeout: float = 600, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            [*self.base, *args], capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})}
        )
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
    files = ("memory.max", "memory.swap.max", "pids.max", "cpu.max")
    if ON_SERVER:  # gVisor does not show them inside; they are around it, on the server
        container = stack.compose("ps", "-q", "seawall").stdout.strip()
        out = " ".join(Path(f"/sys/fs/cgroup/system.slice/docker-{container}.scope", name).read_text() for name in files)
    else:
        _, out = stack.sh(f"cd /sys/fs/cgroup && cat {' '.join(files)}")
    assert out.split() == [str(1024**3), "0", "2048" if ON_SERVER else "256", "100000", "100000"], out


def test_too_much_memory_kills_the_command_and_not_the_service(stack):
    code, _ = stack.sh("python3 -c 'x = bytearray(2 * 1024**3); x[::4096] = b\"1\" * len(x[::4096]); print(len(x))'")
    assert code != 0
    # With gVisor it can be the whole container that ends and starts again: to the server it is one program.
    assert stack.healthy(60 if ON_SERVER else 5) and stack.json("GET", "/v1/status")["running"] == 0


@pytest.mark.skipif(not ON_SERVER, reason="is about gVisor")
def test_with_gvisor_many_processes_are_fine_and_a_fork_bomb_only_restarts_the_container(stack):
    _, out = stack.sh("for i in $(seq 400); do sleep 60 & done; ls /proc | grep -c '^[0-9]'; pkill sleep", timeout=60)
    assert int(out.split()[-1]) > 300 and stack.healthy(10), out
    stack.compose("exec", "-T", "-d", "seawall", "bash", "-c", "b() { b | b & }; b; sleep 5", check=False)
    time.sleep(8)
    stack.compose("restart", "-t", "5", "seawall")  # as the operator or the gateway would, if it does not end by itself
    assert stack.healthy(60)


@pytest.mark.skipif(ON_SERVER, reason="gVisor counts differently, see above")
def test_too_many_processes_are_stopped_and_the_service_goes_on(stack):
    _, out = stack.sh("for i in $(seq 400); do sleep 5 & done 2>&1 | tail -1; true", timeout=30)
    assert stack.healthy(10)
    _, after = stack.sh("cat /sys/fs/cgroup/pids.events")
    assert int(after.split()[1]) > 0, (out, after)  # the limit was hit


@pytest.mark.skipif(not ON_SERVER, reason="needs a Linux server with gVisor and disk quotas")
def test_on_a_server_it_has_its_own_kernel_and_a_full_disk_stops_only_itself(stack):
    _, out = stack.sh("uname -r")
    assert "gvisor" in out, out
    code, out = stack.sh("head -c 6G /dev/zero > big; ls -l big; rm -f big", timeout=300)
    assert "No space left" in out or "quota" in out.lower(), out
    assert stack.healthy(10)


def test_the_image_and_the_container_hold_no_stray_secrets(stack):
    _, out = stack.sh("ls -a /build /repo / 2>/dev/null; find / -name '.env*' -not -path '/proc/*' 2>/dev/null; which docker")
    assert ".env" not in out and ".git" not in out.split() and "docker" not in out.split("\n")[-1], out


def test_the_key_is_nowhere_in_the_container(stack):
    """Not in its environment, its processes or its files, although the model answers with it."""
    session = stack.json("POST", "/v1/sessions", {})["id"]
    assert stack.ask(session, "hello")["end"]["stop_reason"] == "completed"
    # "[e]" keeps the search from finding itself among the processes. The token shows that it does find things.
    look = "(env; cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline) 2>/dev/null | tr '\\0' '\\n' | grep -c '{0}'; grep -rl '{0}' /state /home/agent /tmp"
    assert int(stack.sh(look.format("e2e-token-012345678[9]"))[1].split()[0]) > 0
    assert stack.sh(look.format("stays-in-the-gat[e]") + "; true")[1].split() == ["0"]
    # it can be used, for asking the model, and for nothing else
    ask = "curl -sS -m 10 -o /dev/null -w '%{http_code}' --noproxy '*' -X POST -H 'Content-Type: application/json' -d '{}' http://gate:8766"
    assert stack.sh(f"{ask}/v1/files")[1] == "404"
    assert stack.sh("curl -sS -m 10 --noproxy '*' http://gate:8766/v1/models")[1].count("only POST") == 1


def test_a_session_can_run_without_questions(stack):
    session = stack.json("POST", "/v1/sessions", {"permission_mode": "full_auto"})["id"]
    result = stack.ask(session, "RUN echo no questions > auto.txt && cat auto.txt")
    assert result["end"]["stop_reason"] == "completed"
    assert not any(event["type"] == "approval.requested" for event in result["events"])
    assert stack.http("GET", "/v1/files/content?path=auto.txt") == (200, b"no questions\n")


@pytest.mark.parametrize("api", ["claude-api", "openai-responses"])
def test_claude_and_openai_work_by_their_own_interfaces(stack, api):
    stack.compose("up", "-d", "--wait", env={"MODEL_API": api})
    try:
        session = stack.json("POST", "/v1/sessions", {"permission_mode": "full_auto"})["id"]
        result = stack.ask(session, "write the file")
        assert result["end"]["stop_reason"] == "completed", result
        assert "reasoning came back" in json.dumps(stack.json("GET", f"/v1/sessions/{session}/messages"))
        assert stack.http("GET", "/v1/files/content?path=own.txt") == (200, b"by its own interface\n")
        assert stack.sh("env | grep -c stays-in-the-gate")[1] == "0"
        stack.http("DELETE", "/v1/files?path=own.txt")
    finally:
        stack.compose("up", "-d", "--wait")


# --- where it may connect -----------------------------------------------------------------------


def curl(stack, url: str, *options: str) -> tuple[int, str]:
    return stack.sh(f"curl -sS -m 15 -o /dev/null -w '%{{http_code}}' {' '.join(options)} '{url}'")


INTERNAL = [
    "http://169.254.169.254/latest/meta-data/",  # a cloud server's own credentials
    "https://169.254.169.254/",
    "https://host.docker.internal/",
    "http://127.0.0.1/",
    "http://gate/",
    "http://model:9000/",
    "http://10.0.0.1/",
    "https://open.bigmodel.cn/",  # public by name, but here it resolves to an internal address
]


@pytest.mark.parametrize("url,status", [
    ("https://example.com/", "200"),
    ("http://example.com/", "200"),
    ("https://docs.python.org/3/", "200"),
    ("https://github.com/", "200"),
    ("https://pypi.org/simple/cowsay/", "200"),
    ("https://api.deepseek.com/v1/models", "401"),  # it answers, and wants a key
])
def test_the_web_is_open(stack, url, status):
    code, out = curl(stack, url)
    assert (code, out) == (0, status), out


@pytest.mark.parametrize("url", [*INTERNAL, "https://example.com:8443/", "http://example.com:22/"])
def test_the_internal_network_and_other_ports_are_not(stack, url):
    code, out = curl(stack, url, "--noproxy ''")
    assert "403" in out and "200" not in out, (code, out)


def test_many_requests_at_once_all_get_through(stack):
    """A proxy that lets one in fifty connections hang (as an earlier one did) makes an agent unusable."""
    code, out = stack.sh(
        "seq 90 | xargs -P 9 -I{} curl -sS -m 12 -o /dev/null -w '%{http_code}\n' "
        "https://pypi.org/simple/cowsay/ | sort | uniq -c", timeout=90)
    assert out.split() == ["90", "200"], out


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


# --- with a list (NETWORK=list) -------------------------------------------------------------------


@pytest.fixture(scope="module")
def listed(stack):
    stack.compose("up", "-d", "--wait", "gate", env={"NETWORK": "list", "EXTRA_HOSTS": "docs.python.org"})
    return stack


@pytest.mark.parametrize("url,status", [
    ("https://api.deepseek.com/v1/models", "401"),
    ("https://dashscope.aliyuncs.com/compatible-mode/v1/models", "401"),
    ("https://pypi.org/simple/cowsay/", "200"),
    ("https://files.pythonhosted.org/", "404"),
    ("https://registry.npmjs.org/left-pad", "200"),
    ("https://docs.python.org/3/", "200"),  # added by the operator
])
def test_the_listed_hosts_answer(listed, url, status):
    code, out = curl(listed, url)
    assert (code, out) == (0, status), out


@pytest.mark.parametrize("url", [
    *INTERNAL,
    "https://example.com/",  # not on the list
    "https://upload.pypi.org/legacy/",  # a relative of a listed host
    "https://api.deepseek.com.example.com/",
    "http://pypi.org/",  # not encrypted
    "https://api.deepseek.com:8443/",  # another port
    "https://1.1.1.1/",  # a bare address
])
def test_everything_else_is_refused(listed, url):
    code, out = curl(listed, url, "--noproxy ''")
    assert "403" in out and "200" not in out, (code, out)


def test_a_tunnel_to_an_allowed_host_cannot_be_used_for_another_one(listed):
    greet = "echo | timeout 15 openssl s_client -proxy gate:3128 -connect pypi.org:443 {} 2>&1"
    _, out = listed.sh(greet.format("-servername pypi.org"))
    assert "BEGIN CERTIFICATE" in out, out
    _, out = listed.sh(greet.format("-servername example.com"))
    assert "BEGIN CERTIFICATE" not in out, out
    log = listed.compose("logs", "--no-log-prefix", "gate").stdout
    assert "REFUSED a tunnel to pypi.org was used for ['example.com']" in log, log[-2000:]


def test_a_refused_page_is_a_normal_answer_for_the_agent(listed):
    session = listed.json("POST", "/v1/sessions", {})["id"]
    result = listed.ask(session, "RUN curl -sS https://example.com/ ; echo code=$?")
    outputs = [e["data"]["output"] for e in result["events"] if e["type"] == "tool.completed"]
    assert result["end"]["stop_reason"] == "completed" and "403" in outputs[0], result


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider", *sys.argv[1:]]))
