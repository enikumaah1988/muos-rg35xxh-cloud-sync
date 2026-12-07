"""隔離されたエンジンを HTML 操作試作に接続する。"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from cloud_app import demo_app
from cloud_sync import SyncError
from sync_lab_storage import require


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

        def do_GET(self):
            if self.path == "/":
                self.send_response_body(page, "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self.send_json(app.state())
            else:
                self.send_error(404)

        def do_POST(self):
            try:
                require(self.path == "/api/action" and self.headers.get_content_type() == "application/json"
                        and self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin"), "invalid_request")
                count = int(self.headers["Content-Length"])
                require(0 < count <= 16384, "invalid_request")
                request = json.loads(self.rfile.read(count))
                action, scope = request["action"], request.get("scope")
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
                    app.cancel.set()
                    result = "interruption_requested"
                else:
                    raise SyncError("invalid_request")
                self.send_json({"result": result})
            except (SyncError, OSError, KeyError, ValueError, TypeError) as error:
                status = 409 if isinstance(error, SyncError) and str(error) == "busy" else 400
                self.send_json({"error": str(error) if isinstance(error, SyncError) else "invalid_request"}, status)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", required=True, type=Path)
    parser.add_argument("--port", default=3000, type=int)
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    page = (Path(__file__).resolve().parent.parent / "preview" / "index.html").read_bytes()
    with TemporaryDirectory(prefix="cs-") as temporary:
        app = demo_app(Path(temporary), args.rclone.resolve(strict=True))
        with ThreadingHTTPServer((args.bind, args.port), handler_for(app, page)) as server:
            print(f"Cloud Sync host: {server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                app.cancel.set()
                if app.worker:
                    app.worker.join()


if __name__ == "__main__":
    main()
