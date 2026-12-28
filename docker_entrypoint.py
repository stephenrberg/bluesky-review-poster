import os
import signal
import subprocess
import sys
import time


def main():
    stopping = False
    children = []

    def request_shutdown(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    try:
        if os.getenv("ENABLE_PREVIEW_UI", "").strip().lower() in ("1", "true", "yes", "on"):
            children.append(("Preview UI", subprocess.Popen([
                sys.executable, "-u", "-m", "uvicorn", "preview_ui:app",
                "--host", "0.0.0.0", "--port", "8000",
            ])))
        children.append(("Review poster", subprocess.Popen([sys.executable, "-u", "app.py"])))

        while not stopping:
            for name, process in children:
                status = process.poll()
                if status is not None:
                    print(f"{name} exited with status {status}; stopping container.", flush=True)
                    return 1
            time.sleep(0.2)
        return 0
    finally:
        for _, process in children:
            if process.poll() is None:
                process.terminate()
        for _, process in children:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    sys.exit(main())
