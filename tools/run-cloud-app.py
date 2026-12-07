"""隔離されたエンジンを HTML 操作試作に接続する。"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sys
from pathlib import Path
from tempfile import mkdtemp

from cloud_app import demo_app
from cloud_sync import SyncError
from sync_lab_storage import require


def request_fields(payload):
    require(isinstance(payload, dict) and isinstance(payload.get("action"), str), "invalid_request")
    action = payload["action"]
    schemas = {"toggle": {"scope"}, "online": {"value"}, "archives": {"scope"},
               "conflict": {"scope", "id"}, "preview": {"scope", "selection"},
               "start": {"scope", "mode"}, "stop": set()}
    require(action in schemas, "invalid_request")
    fields = set(payload) - {"action"}
    optional = {"selection", "token"} if action == "start" else set()
    require(schemas[action] <= fields <= schemas[action] | optional, "invalid_request")
    if "scope" in payload:
        require(isinstance(payload["scope"], str) and re.fullmatch(r"[0-9a-f]{64}", payload["scope"]),
                "invalid_request")
    if action == "online":
        require(type(payload["value"]) is bool, "invalid_request")
    if action == "conflict":
        require(isinstance(payload["id"], str) and re.fullmatch(r"[0-9a-f]{64}", payload["id"]),
                "invalid_request")
    if action == "start":
        require(isinstance(payload["mode"], str) and payload["mode"] in {"sync", "recover", "resolve", "restore"},
                "invalid_request")
        if payload["mode"] in {"resolve", "restore"}:
            require(isinstance(payload.get("token"), str) and re.fullmatch(r"[0-9a-f]{64}", payload["token"])
                    and isinstance(payload.get("selection"), dict)
                    and payload["selection"].get("kind") == payload["mode"], "invalid_request")
        else:
            require(payload.get("selection") is None and payload.get("token") is None, "invalid_request")
    if action == "preview" or payload.get("selection") is not None:
        value = payload["selection"]
        require(isinstance(value, dict) and all(isinstance(item, str) and 0 < len(item) <= 4096
                                                for item in value.values()), "invalid_request")
        if value.get("kind") == "resolve":
            require(set(value) == {"kind", "id", "choice"} and re.fullmatch(r"[0-9a-f]{64}", value["id"])
                    and value["choice"] in {"local", "remote", "defer"}, "invalid_request")
        else:
            require(value.get("kind") == "restore" and set(value) == {"kind", "origin", "name", "sha256"}
                    and re.fullmatch(r"[0-9a-f]{32}", value["origin"])
                    and re.fullmatch(r"[0-9a-f]{64}", value["sha256"]), "invalid_request")
    return action, payload.get("scope")


def handler_for(app, page):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def send_response_body(self, body, content_type, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, payload, status=200):
            self.send_response_body(json.dumps(payload, ensure_ascii=False).encode(),
                                    "application/json; charset=utf-8", status)

        def send_failure(self, error):
            if isinstance(error, SyncError):
                code = str(error)
                status = 400 if code == "invalid_request" else 409
            elif isinstance(error, (ValueError, UnicodeError)):
                code, status = "invalid_request", 400
            elif isinstance(error, OSError):
                code, status = "filesystem_error", 503
            else:
                code, status = "internal_error", 500
            self.send_json({"error": code}, status)

        def do_GET(self):
            try:
                if self.path == "/":
                    self.send_response_body(page, "text/html; charset=utf-8")
                elif self.path == "/api/state":
                    self.send_json(app.state())
                else:
                    self.send_json({"error": "not_found"}, 404)
            except Exception as error:
                self.send_failure(error)

        def do_POST(self):
            try:
                require(self.path == "/api/action" and self.headers.get_content_type() == "application/json"
                        and self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin"), "invalid_request")
                count = int(self.headers.get("Content-Length", "0"))
                require(0 < count <= 16384, "invalid_request")
                request = json.loads(self.rfile.read(count))
                action, scope = request_fields(request)
                if action == "toggle":
                    app.toggle(scope)
                    result = "ok"
                elif action == "online":
                    app.set_online(request["value"])
                    result = "ok"
                elif action == "archives":
                    result = app.archives(scope)
                elif action == "conflict":
                    result = app.conflict(scope, request["id"])
                elif action == "preview":
                    result = app.preview_action(scope, request["selection"])
                elif action == "start":
                    result = app.start(scope, request["mode"], request=request.get("selection"),
                                       token=request.get("token"))
                elif action == "stop":
                    result = app.request_stop()
                else:
                    raise SyncError("invalid_request")
                self.send_json({"result": result})
            except Exception as error:
                self.send_failure(error)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", required=True, type=Path)
    parser.add_argument("--port", default=3000, type=int)
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    page = (Path(__file__).resolve().parent.parent / "preview" / "index.html").read_bytes()
    root = Path(mkdtemp(prefix="cs-"))
    app = demo_app(root, args.rclone.resolve(strict=True))
    with ThreadingHTTPServer((args.bind, args.port), handler_for(app, page)) as server:
        print(f"Cloud Sync host: {server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stopped = app.shutdown(5)
            print(f"Cloud Sync 保全先: {root}", file=sys.stderr, flush=True)
            if not stopped:
                print("Cloud Sync: ワーカーの終了未確認。ゲートと未完了資料を維持します。",
                      file=sys.stderr, flush=True)
                return 2
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
