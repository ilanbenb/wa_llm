"""A local stand-in for the services the app calls: WhatsApp, Anthropic and Voyage."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BOT_NUMBER = "15550000000"
OWNER_JID = "15551111111@s.whatsapp.net"
SYNCED_GROUP_JID = "120363000000000001@g.us"
SYNCED_GROUP_NAME = "Group from WhatsApp"
TOPIC_SUBJECT = "Choosing a database"
TOPIC_SUMMARY = "The group compared databases and picked Postgres."
LLM_TEXT = "Text written by the stand-in for the LLM"


class StubServices(ThreadingHTTPServer):
    """Answers the app's requests on a free local port and remembers them."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.llm_prompts: list[str] = []
        self.sent_messages: list[tuple[str, str]] = []

    def respond(self, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
        match path:
            case "/app/devices":
                device = {
                    "name": "stub",
                    "device": "00000000-0000-0000-0000-000000000000",
                    "jid": f"{BOT_NUMBER}@s.whatsapp.net",
                }
                return _whatsapp([device])
            case "/user/my/groups":
                group = {
                    "JID": SYNCED_GROUP_JID,
                    "Name": SYNCED_GROUP_NAME,
                    "OwnerJID": OWNER_JID,
                    "OwnerPN": OWNER_JID,
                }
                return _whatsapp({"data": [group]})
            case "/send/message":
                self.sent_messages.append((body["phone"], body["message"]))
                message_id = f"sent-{len(self.sent_messages)}"
                return _whatsapp({"message_id": message_id, "status": "sent"})
            case "/embeddings":
                return _voyage(body)
            case "/v1/messages":
                self.llm_prompts.append(json.dumps(body["messages"]))
                return _anthropic(body)
        return None


class _Handler(BaseHTTPRequestHandler):
    server: StubServices

    def do_GET(self) -> None:
        self._answer({})

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        self._answer(json.loads(self.rfile.read(length)))

    def _answer(self, body: dict[str, Any]) -> None:
        path = self.path.partition("?")[0]
        answer = self.server.respond(path, body)
        data = json.dumps(answer or {"error": f"no stand-in for {path}"}).encode()
        self.send_response(200 if answer else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output short."""


def _whatsapp(results: Any) -> dict[str, Any]:
    return {"code": "SUCCESS", "message": "ok", "results": results}


def _voyage(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {"object": "embedding", "embedding": [0.1] * 1024, "index": index}
            for index in range(len(body["input"]))
        ],
        "model": body["model"],
        "usage": {"total_tokens": 1},
    }


def _anthropic(body: dict[str, Any]) -> dict[str, Any]:
    content: dict[str, Any] = {"type": "text", "text": LLM_TEXT}
    if tools := body.get("tools"):
        # The app asks for structured output: an intent, or a list of topics.
        fields = tools[0]["input_schema"]["properties"]
        topic = {"subject": TOPIC_SUBJECT, "summary": TOPIC_SUMMARY}
        content = {
            "type": "tool_use",
            "id": "tool-1",
            "name": tools[0]["name"],
            "input": {"intent": "ask_question"}
            if "intent" in fields
            else {field: [topic] for field in fields},
        }
    return {
        "id": "message-1",
        "type": "message",
        "role": "assistant",
        "model": body["model"],
        "content": [content],
        "stop_reason": "tool_use" if tools else "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
