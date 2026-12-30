"""Private server helper for the macOS launcher. No HTTP shutdown endpoint."""
import errno
import http.client
import os
from pathlib import Path
import sys
import threading
import time

if __name__ == "__main__" and sys.flags.isolated:
    resources = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(resources / "app"))
    sys.path.append(str(resources / "Packages"))
    if sys.platform == "darwin":
        import platform
        if int(platform.mac_ver()[0].split(".")[0]) >= 14:
            sys.path.append(str(resources / "Speech"))
    os.environ["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"

import server


def request_stop():
    # Exclude new submissions while checking existing requests and the job gate.
    if not server._request_lock.acquire(blocking=False):
        return "REQUEST"
    try:
        if server._requests:
            return "REQUEST"
        if not server.PROCESSING_LOCK.safe_to_stop(server._workers):
            return "WORKING"
        server._stopping = True
        return "STOP"
    finally:
        server._request_lock.release()


def serve(commands, notify, port):
    try:
        httpd = server.ThreadingHTTPServer((server.HOST, port), server.Handler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        notify("CONFLICT")
        return
    with httpd:
        server.prepare_session()
        thread = threading.Thread(target=httpd.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection(*httpd.server_address, timeout=15)
            try:
                conn.request("GET", "/settings")
                response = conn.getresponse()
                if response.status != 200 or not response.read():
                    raise RuntimeError("Settings did not load")
            finally:
                conn.close()
            notify("READY")
            for line in commands:
                if line.strip() == "QUIT":
                    result = request_stop()
                    if result == "STOP":
                        return
                    notify(result)
            # If the Dock app disappeared, let outstanding work settle.
            while request_stop() != "STOP":
                time.sleep(0.5)
        finally:
            httpd.shutdown()
            thread.join()


if __name__ == "__main__":
    # Keep worker output and subprocesses off the launcher's control pipe.
    with os.fdopen(os.dup(0)) as commands, os.fdopen(os.dup(1), "w", buffering=1) as events:
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        os.dup2(2, 1)
        def notify(message):
            try:
                print(message, file=events)
            except BrokenPipeError:
                pass
        serve(commands, notify, server.PORT)
