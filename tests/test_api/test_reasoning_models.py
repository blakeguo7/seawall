"""Claude and OpenAI's current models, through the real client libraries and a scripted server.

They return their reasoning sealed and want it back with the results of the tools they called.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from seawall.api.anthropic_client import AnthropicApiClient
from seawall.api.client import ApiMessageCompleteEvent, ApiMessageRequest, ApiTextDeltaEvent
from seawall.api.errors import AuthenticationFailure, RequestFailure
from seawall.api.responses_client import OpenAIResponsesClient
from seawall.engine.messages import ConversationMessage, ImageBlock, TextBlock, ToolResultBlock, ToolUseBlock

TOOLS = [{"name": "bash", "description": "Run it", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]


class Server:
    """Answers each request with the next list of server-sent events, or with an error status."""

    def __init__(self) -> None:
        self.answers: list[list[dict] | int] = []
        self.requests: list[dict] = []
        self.heads: list[str] = []

    async def serve(self, reader, writer) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        length = next(int(line.split(":")[1]) for line in head.split("\r\n") if line.lower().startswith("content-length:"))
        self.heads.append(head)
        self.requests.append(json.loads(await reader.readexactly(length)))
        answer = self.answers.pop(0)
        if isinstance(answer, int):
            body, status, kind = b'{"error": {"type": "x", "message": "no"}}', answer, "application/json"
        else:
            body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in answer).encode()
            status, kind = 200, "text/event-stream"
        writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()


@pytest.fixture
async def server():
    scripted = Server()
    listening = await asyncio.start_server(scripted.serve, "127.0.0.1", 0)
    scripted.url = f"http://127.0.0.1:{listening.sockets[0].getsockname()[1]}/v1"
    yield scripted
    listening.close()


async def ask(client, model: str, messages: list[ConversationMessage], **more) -> tuple[str, ApiMessageCompleteEvent]:
    streamed, end = "", None
    async for event in client.stream_message(ApiMessageRequest(model=model, messages=messages, system_prompt="Be brief", tools=TOOLS, **more)):
        if isinstance(event, ApiTextDeltaEvent):
            streamed += event.text
        elif isinstance(event, ApiMessageCompleteEvent):
            end = event
    return streamed, end


def user(text: str) -> ConversationMessage:
    return ConversationMessage.from_user_text(text)


def result(call_id: str, output: str) -> ConversationMessage:
    return ConversationMessage(role="user", content=[ToolResultBlock(tool_use_id=call_id, content=output)])


# --- Claude -------------------------------------------------------------------------------------

CLAUDE = "claude-opus-5-6"
THOUGHT = {"type": "thinking", "thinking": "", "signature": "sealed-1"}
CALL = {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {"command": "ls"}}


def claude_says(blocks: list[dict], stop: str, **usage: int) -> list[dict]:
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": CLAUDE, "content": [], "stop_reason": None,
               "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1, **usage}}
    events: list[dict] = [{"type": "message_start", "message": message}]
    for index, block in enumerate(blocks):
        empty, deltas = {
            "text": lambda b: ({"type": "text", "text": ""}, [{"type": "text_delta", "text": b["text"]}]),
            "thinking": lambda b: ({"type": "thinking", "thinking": "", "signature": ""}, [{"type": "signature_delta", "signature": b["signature"]}]),
            "tool_use": lambda b: ({**b, "input": {}}, [{"type": "input_json_delta", "partial_json": json.dumps(b["input"])}]),
        }[block["type"]](block)
        events.append({"type": "content_block_start", "index": index, "content_block": empty})
        events += [{"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas]
        events.append({"type": "content_block_stop", "index": index})
    return [*events, {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 7}},
            {"type": "message_stop"}]


async def test_claude_gets_its_reasoning_back_with_the_result_of_the_tool(server):
    server.answers = [claude_says([THOUGHT, CALL], "tool_use", cache_creation_input_tokens=90),
                      claude_says([{"type": "text", "text": "Two files."}], "end_turn", cache_read_input_tokens=90)]
    client = AnthropicApiClient(api_key="k", base_url=server.url)
    messages = [user("What is here?")]
    _, first = await ask(client, CLAUDE, messages)
    assert first.message.content == [ToolUseBlock(id="toolu_1", name="bash", input={"command": "ls"})]
    assert (first.usage.input_tokens, first.usage.cache_creation_input_tokens, first.usage.output_tokens) == (10, 90, 7)

    messages += [first.message, result("toolu_1", "a b")]
    streamed, second = await ask(client, CLAUDE, messages)
    assert streamed == second.message.text == "Two files." and second.usage.cache_read_input_tokens == 90
    assert "POST /v1/messages " in server.heads[1] and "authorization: bearer k" in server.heads[1].lower()
    sent = server.requests[1]
    assert sent["messages"][1] == {"role": "assistant", "content": [THOUGHT, CALL]}
    assert sent["messages"][0] == server.requests[0]["messages"][0]
    assert sent["cache_control"] == {"type": "ephemeral"}


@pytest.mark.parametrize("edit", ["an earlier message", "the system prompt", "the answer", "the model", "a restart"])
async def test_reasoning_whose_past_has_changed_stays_behind(server, edit):
    """Providers check it, and refuse a request in which it no longer belongs to what comes before."""
    server.answers = [claude_says([THOUGHT, CALL], "tool_use"), claude_says([{"type": "text", "text": "ok"}], "end_turn")]
    client = AnthropicApiClient(api_key="k", base_url=server.url)
    messages, model, plain = [user("What is here?")], CLAUDE, dict(CALL)
    _, first = await ask(client, CLAUDE, messages)
    messages += [first.message, result("toolu_1", "a b")]
    if edit == "an earlier message":
        messages[0] = user("[shortened]")
    elif edit == "the system prompt":
        server.requests.clear()
        async for _ in client.stream_message(ApiMessageRequest(model=model, messages=messages, system_prompt="Other", tools=TOOLS)):
            pass
        assert server.requests[0]["messages"][1]["content"] == [plain]
        return
    elif edit == "the answer":
        messages[1].content[0].input = plain["input"] = {"command": "pwd"}
    elif edit == "the model":
        model = "claude-haiku-5-5"
    else:
        messages = [ConversationMessage.model_validate_json(message.model_dump_json()) for message in messages]
    await ask(client, model, messages)
    assert server.requests[1]["messages"][1] == {"role": "assistant", "content": [plain]}


async def test_a_model_that_is_not_claude_is_not_asked_to_cache(server):
    """Other providers offer the same interface and may not know the field."""
    server.answers = [claude_says([{"type": "text", "text": "hi"}], "end_turn")]
    await ask(AnthropicApiClient(api_key="k", base_url=server.url), "deepseek-chat", [user("hi")])
    assert "cache_control" not in server.requests[0]


@pytest.mark.parametrize("blocks,stop,message", [
    ([{"type": "text", "text": "Well, "}], "refusal", "declined"),
    ([THOUGHT, CALL], "max_tokens", "cut off after 50 output tokens"),
    ([THOUGHT], "max_tokens", "cut off"),
])
async def test_an_answer_that_must_not_be_used_is_an_error(server, blocks, stop, message):
    server.answers = [claude_says(blocks, stop)]
    with pytest.raises(RequestFailure, match=message):
        await ask(AnthropicApiClient(api_key="k", base_url=server.url), CLAUDE, [user("hi")], max_tokens=50)


async def test_text_that_was_cut_off_is_still_an_answer(server):
    server.answers = [claude_says([{"type": "text", "text": "Once upon"}], "max_tokens")]
    _, end = await ask(AnthropicApiClient(api_key="k", base_url=server.url), CLAUDE, [user("hi")])
    assert end.message.text == "Once upon"


# --- OpenAI -------------------------------------------------------------------------------------

GPT = "gpt-6.2-sol"
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "sealed-2"}
FUNCTION_CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "bash", "arguments": '{"command": "ls"}', "status": "completed"}


def said(text: str) -> dict:
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def gpt_says(output: list[dict], status: str = "completed", **more) -> list[dict]:
    response = {
        "id": "resp_1", "object": "response", "created_at": 1, "model": GPT, "status": status, "output": output, "error": None,
        "incomplete_details": None, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "metadata": {}, "instructions": None,
        "usage": {"input_tokens": 100, "output_tokens": 7, "total_tokens": 107, "output_tokens_details": {"reasoning_tokens": 5},
                  "input_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 30}}, **more,
    }
    deltas = [{"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0, "logprobs": [],
               "delta": part["text"], "sequence_number": 1} for item in output if item["type"] == "message" for part in item["content"]]
    return [*deltas, {"type": f"response.{status}", "response": response, "sequence_number": 2}]


async def test_openai_gets_its_reasoning_back_and_keeps_no_copy(server):
    server.answers = [gpt_says([REASONING, FUNCTION_CALL]), gpt_says([said("Two files.")])]
    client = OpenAIResponsesClient("k", base_url=server.url)
    messages = [user("What is here?")]
    _, first = await ask(client, GPT, messages)
    assert first.message.content == [ToolUseBlock(id="call_1", name="bash", input={"command": "ls"})]
    assert (first.usage.input_tokens, first.usage.cache_read_input_tokens, first.usage.cache_creation_input_tokens) == (10, 60, 30)

    streamed, second = await ask(client, GPT, [*messages, first.message, result("call_1", "a b")])
    assert streamed == second.message.text == "Two files."
    assert "POST /v1/responses " in server.heads[1] and "authorization: bearer k" in server.heads[1].lower()
    sent = server.requests[1]
    assert sent["input"] == [{"role": "user", "content": [{"type": "input_text", "text": "What is here?"}]}, REASONING, FUNCTION_CALL,
                             {"type": "function_call_output", "call_id": "call_1", "output": "a b"}]
    assert sent["store"] is False and sent["instructions"] == "Be brief" and sent["max_output_tokens"] == 4096
    assert sent["tools"] == [{"type": "function", "name": "bash", "description": "Run it", "parameters": TOOLS[0]["input_schema"], "strict": False}]


async def test_a_conversation_from_elsewhere_is_sent_in_plain_items(server):
    """After a restart, or when the user has changed the provider."""
    server.answers = [gpt_says([said("ok")])]
    await ask(OpenAIResponsesClient("k", base_url=server.url), GPT, [
        ConversationMessage(role="user", content=[TextBlock(text="Look"), ImageBlock(media_type="image/png", data="YWJj")]),
        ConversationMessage(role="assistant", content=[TextBlock(text="I will"), ToolUseBlock(id="toolu_9", name="bash", input={"command": "ls"})]),
        ConversationMessage(role="user", content=[ToolResultBlock(tool_use_id="toolu_9", content="a"), TextBlock(text="And?")]),
    ])
    assert server.requests[0]["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "Look"}, {"type": "input_image", "image_url": "data:image/png;base64,YWJj"}]},
        {"role": "assistant", "content": "I will"},
        {"type": "function_call", "call_id": "toolu_9", "name": "bash", "arguments": '{"command": "ls"}'},
        {"type": "function_call_output", "call_id": "toolu_9", "output": "a"},
        {"role": "user", "content": [{"type": "input_text", "text": "And?"}]},
    ]


@pytest.mark.parametrize("answer,message", [
    (gpt_says([REASONING], "incomplete", incomplete_details={"reason": "max_output_tokens"}), "cut off"),
    (gpt_says([{**FUNCTION_CALL, "arguments": '{"comm', "status": "incomplete"}], "incomplete", incomplete_details={"reason": "max_output_tokens"}), "cut off"),
    (gpt_says([said("Well")], "incomplete", incomplete_details={"reason": "content_filter"}), "declined"),
    (gpt_says([], "failed", error={"code": "server_error", "message": "try later"}), "server_error: try later"),
    ([{"type": "error", "code": "server_error", "message": "broken", "param": None, "sequence_number": 1}], "broken"),
    (gpt_says([said("Hel")])[:-1], "ended early"),
])
async def test_an_openai_answer_that_did_not_work_out_is_an_error(server, answer, message):
    server.answers = [answer]
    with pytest.raises(RequestFailure, match=message):
        await ask(OpenAIResponsesClient("k", base_url=server.url), GPT, [user("hi")])


@pytest.mark.parametrize("make,model", [(AnthropicApiClient, CLAUDE), (OpenAIResponsesClient, GPT)])
async def test_a_refused_key_is_reported_as_such(server, make, model):
    server.answers = [401]
    with pytest.raises(AuthenticationFailure, match="401"):
        await ask(make("bad", base_url=server.url), model, [user("hi")])
