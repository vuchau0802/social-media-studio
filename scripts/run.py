import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Event

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _start_process(name: str, command: list[str]):
    options = {"cwd": PROJECT_ROOT}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(command, **options)
    print(f"{name} started with process ID {process.pid}.", flush=True)
    return process


def _stop_processes(processes):
    for process in processes:
        if process.poll() is not None:
            continue
        try:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        except OSError as error:
            print(
                f"Could not signal process {process.pid}: {type(error).__name__}.",
                flush=True,
            )

    deadline = time.monotonic() + 30
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            print(f"Process {process.pid} exceeded the shutdown grace period.", flush=True)
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=5)


def run_application(port: int, stop_event: Event) -> int:
    api = None
    worker = None
    worker_command = [sys.executable, "-m", "app.worker"]
    backoff = 1.0
    restart_at = 0.0
    worker_started = 0.0

    try:
        api = _start_process("API", [
            sys.executable, "-m", "uvicorn", "main:app",
            "--host", "127.0.0.1", "--port", str(port),
            "--no-access-log", "--no-proxy-headers",
        ])
        print("Press Ctrl+C to stop the application.", flush=True)

        while not stop_event.is_set():
            api_exit = api.poll()
            if api_exit is not None:
                print(f"API exited with code {api_exit}.", flush=True)
                return api_exit or 1

            now = time.monotonic()
            if worker is not None and worker.poll() is not None:
                if now - worker_started >= 30:
                    backoff = 1.0
                print(
                    f"Worker exited with code {worker.returncode}. "
                    f"Restarting in {backoff:g} seconds.", flush=True,
                )
                worker = None
                restart_at = now + backoff
                backoff = min(30.0, backoff * 2)

            if worker is None and now >= restart_at:
                try:
                    worker = _start_process("Worker", worker_command)
                    worker_started = time.monotonic()
                except OSError as error:
                    print(f"Worker startup failed: {type(error).__name__}.", flush=True)
                    restart_at = now + backoff
                    backoff = min(30.0, backoff * 2)

            stop_event.wait(0.2)
        return 0
    except OSError as error:
        print(f"Application startup failed: {type(error).__name__}.", flush=True)
        return 1
    finally:
        print("Stopping the application...", flush=True)
        _stop_processes([process for process in (worker, api) if process is not None])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")

    stop_event = Event()

    def request_stop(signum, frame):
        stop_event.set()

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    for stop_signal in signals:
        signal.signal(stop_signal, request_stop)
    return run_application(args.port, stop_event)


if __name__ == "__main__":
    raise SystemExit(main())
