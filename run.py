"""Start the Agentic Leave Management POC.

    python run.py              -> http://127.0.0.1:8000
    python run.py --port 9000
    python run.py --reset      -> reload demo data from data/seed before starting

On hosting platforms such as Render, the PORT environment variable is picked up
automatically and the server listens on all interfaces (0.0.0.0).
"""
import argparse
import os
import sys
import threading
import webbrowser

if sys.version_info < (3, 7):
    sys.exit("Python 3.7 or newer is required.")

from leave_poc import db
from leave_poc.server import make_server


def main():
    ap = argparse.ArgumentParser(description="Agentic Leave Management POC")
    hosted = bool(os.environ.get("PORT"))
    ap.add_argument("--host", default="0.0.0.0" if hosted else "127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8000))
    ap.add_argument("--reset", action="store_true", help="reload demo data from data/seed")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if args.reset:
        db.initialise(reset=True)
    httpd = make_server(args.host, args.port)
    url = "http://%s:%d" % ("127.0.0.1" if args.host in ("0.0.0.0", "") else args.host, args.port)
    print("\n  Agentic Leave Management POC running at %s (listening on %s:%d)" % (url, args.host, args.port))
    print("  SQLite DB : %s" % db.db_path())
    print("  Flat file : %s" % db.flat_file_path())
    print("  Press Ctrl+C to stop.\n")
    if os.environ.get("APP_PASSWORD"):
        print("  Password protection is ON (APP_PASSWORD is set).\n")
    if not args.no_browser and not hosted:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        httpd.server_close()


if __name__ == "__main__":
    main()
