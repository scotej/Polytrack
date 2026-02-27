#!/usr/bin/env python3
"""Start a local HTTP server and open PolyTrack in the browser."""

import http.server
import os
import threading
import webbrowser

PORT = 8000


def main() -> None:
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    if not os.path.exists("index.html"):
        print("Error: index.html not found. Ensure this script is in the PolyTrack directory.")
        return

    class QuietHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    try:
        with http.server.HTTPServer(("127.0.0.1", PORT), QuietHTTPRequestHandler) as httpd:
            url = f"http://localhost:{PORT}"
            print(f"Serving PolyTrack at {url}")
            threading.Timer(0.5, webbrowser.open, args=[url]).start()
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                print("\nServer stopped.")
    except OSError as exc:
        print(f"Failed to start server on port {PORT}: {exc}")
        print("Port may already be in use. Please free the port or modify the PORT constant.")


if __name__ == "__main__":
    main()
