#!/usr/bin/env python3
"""Start a local HTTP server and open PolyTrack in the browser."""

import http.server
import os
import threading
import webbrowser

PORT = 8000


def main() -> None:
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    handler = http.server.SimpleHTTPRequestHandler
    handler.log_message = lambda *args: None  # suppress request logs

    with http.server.HTTPServer(("127.0.0.1", PORT), handler) as httpd:
        url = f"http://localhost:{PORT}"
        print(f"Serving PolyTrack at {url}")
        threading.Timer(0.5, webbrowser.open, args=[url]).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")


if __name__ == "__main__":
    main()
