"""A local stand-in for the Anthropic Messages API, for trying the chat with no key.

    python tests/stub_model.py [port]

Point the API at it with ANTHROPIC_BASE_URL=http://127.0.0.1:8099. It always streams
the same kind of answer: a fixed sentence that repeats the message it was sent.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StubModel(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path != "/v1/messages":
            self.send_error(404)
            return
        request = json.loads(body)
        question = request["messages"][-1]["content"]
        words = f"Stub model, no AI involved. You wrote: {question}".split(" ")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self._event(
            "message_start",
            message={
                "id": "msg_stub",
                "type": "message",
                "role": "assistant",
                "model": request["model"],
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        )
        self._event(
            "content_block_start", index=0, content_block={"type": "text", "text": ""}
        )
        for i, word in enumerate(words):
            text = word if i == 0 else f" {word}"
            self._event(
                "content_block_delta",
                index=0,
                delta={"type": "text_delta", "text": text},
            )
            time.sleep(0.02)
        self._event("content_block_stop", index=0)
        self._event(
            "message_delta",
            delta={"stop_reason": "end_turn", "stop_sequence": None},
            usage={"output_tokens": 0},
        )
        self._event("message_stop")

    def _event(self, name: str, **data) -> None:
        payload = json.dumps({"type": name, **data})
        self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())
        self.wfile.flush()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    print(f"Stub model on http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), StubModel).serve_forever()
