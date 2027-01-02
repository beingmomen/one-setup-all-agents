"""Inspect CLI instruction discovery with a loopback model fixture."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from project_scope_probe import Fixture, put  # noqa: E402


class DummyModel(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.requests.append((self.path.split("?", 1)[0], json.loads(body)))
        request = self.requests[-1][1]
        model = request.get("model", "fixture")
        if "count_tokens" in self.path:
            self.reply("application/json", b'{"input_tokens": 1}')
        elif self.path.startswith("/v1/messages"):
            usage = {"input_tokens": 1, "output_tokens": 1}
            result = {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": usage,
            }
            if not request.get("stream"):
                self.reply("application/json", json.dumps(result).encode())
                return
            result.update(content=[], stop_reason=None)
            events = [
                {"type": "message_start", "message": result},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "done"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": usage,
                },
                {"type": "message_stop"},
            ]
            out = "".join(
                "event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events
            )
            self.reply("text/event-stream", out.encode())
        elif self.path == "/v1/chat/completions":
            base = {
                "id": "chatcmpl-fixture",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
            }
            chunks = [
                {
                    **base,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "done"},
                            "finish_reason": None,
                        }
                    ],
                },
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            out = (
                "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            )
            self.reply("text/event-stream", out.encode())
        else:
            self.send_error(404)

    def reply(self, content_type, data):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude")
    parser.add_argument("--opencode")
    parser.add_argument("--scratch-dir", type=Path)
    args = parser.parse_args()
    if not (args.claude or args.opencode):
        parser.error("provide --claude or --opencode")
    with ThreadingHTTPServer(("127.0.0.1", 0), DummyModel) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        for name in ("claude", "opencode"):
            executable = getattr(args, name)
            if executable is None:
                continue
            with tempfile.TemporaryDirectory(
                prefix="project-instructions-", dir=args.scratch_dir
            ) as tmp:
                f = Fixture(Path(tmp).resolve())
                checkout = f.repo("checkout")
                if name == "claude":
                    del f.env["CLAUDE_CONFIG_DIR"]
                    f.env.update(
                        {
                            "ANTHROPIC_BASE_URL": base_url,
                            "ANTHROPIC_AUTH_TOKEN": "fixture",
                            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                            "DISABLE_TELEMETRY": "1",
                        }
                    )
                    put(f.home / ".claude" / "CLAUDE.md", "INSTR_GLOBAL_MARKER\n")
                    put(checkout / "CLAUDE.md", "INSTR_PROJECT_MARKER\n")
                    put(checkout / "CLAUDE.local.md", "INSTR_LOCAL_MARKER\n")
                    argv = ["--print", "--model", "claude-sonnet-4-6", "Reply with done."]
                    variants = ("with-local", "without-local")
                else:
                    f.env.update(
                        {"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"}
                    )
                    config = {
                        "provider": {
                            "fixture": {
                                "npm": "@ai-sdk/openai-compatible",
                                "name": "Fixture",
                                "options": {"baseURL": base_url + "/v1", "apiKey": "fixture"},
                                "models": {"demo": {"name": "Demo"}},
                            }
                        },
                        "model": "fixture/demo",
                    }
                    put(f.home / "config" / "opencode" / "opencode.json", json.dumps(config))
                    put(f.home / "config" / "opencode" / "AGENTS.md", "INSTR_GLOBAL_MARKER\n")
                    put(checkout / "AGENTS.md", "INSTR_PROJECT_MARKER\n")
                    put(checkout / "CLAUDE.md", "INSTR_FALLBACK_MARKER\n")
                    argv = ["--pure", "run", "--model", "fixture/demo", "Reply with done."]
                    variants = ("with-agents", "without-agents")
                for variant in variants:
                    if variant == "without-local":
                        (checkout / "CLAUDE.local.md").unlink()
                    if variant == "without-agents":
                        (checkout / "AGENTS.md").unlink()
                    DummyModel.requests.clear()
                    try:
                        done = subprocess.run(
                            [executable, *argv],
                            cwd=checkout,
                            env=f.env,
                            capture_output=True,
                            text=True,
                            timeout=45,
                        )
                    except subprocess.TimeoutExpired:
                        print(name, variant, "timed out")
                        continue
                    model_messages = [
                        json.dumps(b)
                        for url, b in DummyModel.requests
                        if url in ("/v1/messages", "/v1/chat/completions")
                    ]
                    seen = {
                        k: any(f"INSTR_{k}_MARKER" in msg for msg in model_messages)
                        for k in ("GLOBAL", "PROJECT", "LOCAL", "FALLBACK")
                    }
                    print(
                        name,
                        variant,
                        done.returncode,
                        len(model_messages),
                        seen,
                        done.stderr.splitlines()[-1:] if done.returncode else [],
                    )
        server.shutdown()


if __name__ == "__main__":
    main()
