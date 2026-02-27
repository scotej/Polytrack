#!/usr/bin/env python3
"""Start a local HTTP server and open PolyTrack plus GA telemetry windows."""

import http.server
import os
import threading
import time
import webbrowser

# Use an ephemeral port by default to avoid stale localhost service-worker scope/caching issues.
PORT = 0


def main() -> None:
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    if not os.path.exists("index.html"):
        print("Error: index.html not found. Ensure this script is in the PolyTrack directory.")
        return
    if not os.path.exists("ga_telemetry.html"):
        print("Error: ga_telemetry.html not found. Ensure this script is in the PolyTrack directory.")
        return

    class QuietHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def end_headers(self):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            super().end_headers()

    try:
        with http.server.HTTPServer(("127.0.0.1", PORT), QuietHTTPRequestHandler) as httpd:
            actual_port = httpd.server_address[1]
            base_url = f"http://localhost:{actual_port}"
            cache_bust = int(time.time() * 1000)

            url = f"{base_url}/index.html?v={cache_bust}"
            telemetry_url = f"{base_url}/ga_telemetry.html?v={cache_bust}"

            print(f"Serving PolyTrack at {base_url}")
            print(f"Serving GA telemetry at {telemetry_url}")

            def open_windows() -> None:
                webbrowser.open(url, new=0)
                webbrowser.open(telemetry_url, new=1)

            threading.Timer(0.5, open_windows).start()
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                print("\nServer stopped.")
    except OSError as exc:
        print(f"Failed to start server on port {PORT}: {exc}")
        print("Port may already be in use. Please free the port or modify the PORT constant.")


if __name__ == "__main__":
    main()
