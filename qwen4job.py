"""Run qwen4 for a batch job: start a server of its own through the qwen4
launcher, wait until it has loaded, talk to it, and shut it down afterwards.

Shared by tagp.py (photo tagging) and tagsong.py (song tagging), so neither
depends on the other. Interactive chat doesn't use it: the desktop entry runs
the qwen4-chat script, and all three go through the same launcher.

    process = qwen4job.start("http://127.0.0.1:8090", ("--no-think",), log_path)
    reply = qwen4job.request("http://127.0.0.1:8090", "/health")
    qwen4job.stop(process)
"""
import ctypes
import http.client
import json
import os
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

launcher = os.path.expanduser("~/.local/bin/qwen4")

# The launcher exits with this when its memory check finds the model won't fit
# next to what's already running, rather than pushing the desktop into swap
memory_check_failed = 3

# Loading reads about 17 GB off the disk, at idle io priority under a timer,
# so it gets a good while before giving up on it
default_timeout = 600

# A refused or dropped connection: the server isn't there, or has gone
connection_errors = (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError)


class NotEnoughMemory(RuntimeError):
    """The launcher's memory check refused to start; the message says what was short."""


def request(host, path, body=None, timeout=300):
    """GET path from the server, or POST body as json; returns the json reply."""
    req = urllib.request.Request(
        host.rstrip("/") + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def answering(host):
    try:
        request(host, "/health", timeout=5)
        return True
    except connection_errors + (ValueError,):
        return False


def _die_with_parent():
    # Run in the child just before it becomes the launcher. The server ends up
    # in a scope of its own, outside this process's cgroup, so without this a
    # job that was killed would leave it behind holding the gpu
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def _shortfall(log_path):
    # The indented lines under "not enough memory" in the launcher's output,
    # such as "RAM: needs 6.4 GiB, 3.1 GiB free"
    try:
        with open(log_path) as log:
            lines = log.read().splitlines()
    except OSError:
        lines = []
    start = next((i for i, line in enumerate(lines) if "not enough memory" in line), None)
    details = []
    if start is not None:
        for line in lines[start + 1:]:
            if not line.startswith("  "):
                break
            line = line.strip()
            if not line.startswith("Close something"):  # advice meant for a terminal
                details.append(line)
    return "; ".join(details) or f"see {log_path}"


def start(host, launcher_args, log_path, timeout=default_timeout):
    """Start qwen4 on host's port and wait until it has loaded. Raises
    NotEnoughMemory if the launcher's memory check refuses, RuntimeError if it
    fails or doesn't load in time. Returns the process, for stop()."""
    if not os.access(launcher, os.X_OK):
        raise RuntimeError(f"there is no {launcher} to start qwen4 with")
    port = urllib.parse.urlsplit(host).port or 8080
    print(f"Starting qwen4 for this run, its output goes to {log_path}")
    with open(log_path, "w") as log:
        process = subprocess.Popen(
            [launcher, *launcher_args, "--port", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            # A session of its own, so a ctrl+c meant for the job only reaches
            # the server through stop()
            start_new_session=True,
            preexec_fn=_die_with_parent,
        )

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            if process.returncode == memory_check_failed:
                raise NotEnoughMemory(_shortfall(log_path))
            raise RuntimeError(f"qwen4 exited while loading, see {log_path}")
        try:
            if request(host, "/health").get("status") == "ok":
                return process
        except connection_errors + (ValueError,):
            # Refused until it is listening, then a 503 while the model loads
            pass
        time.sleep(2)

    stop(process)
    raise RuntimeError(f"qwen4 did not finish loading in {timeout} seconds")


def stop(process):
    # SIGINT to the whole group, just as ctrl+c would send it, so it reaches
    # llama.cpp, which shuts down cleanly on it, and not only the launcher,
    # which waits to drop the model from the page cache after it
    os.killpg(process.pid, signal.SIGINT)
    try:
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
