"""Synthetic translation provider for the isolated hub lifecycle smokes."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            system = payload["messages"][0]["content"]
            user = payload["messages"][-1]["content"]
            if "cwa-translate-segments/v1" in system:
                envelope = json.loads(user)
                content = json.dumps({
                    "protocol": "cwa-translate-segments/v1",
                    "translations": [
                        {"id": segment["id"], "text": "translated:" + segment["text"]}
                        for segment in envelope["segments"]
                    ],
                })
            else:
                content = "translated:" + user
            body = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):
        pass

if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
