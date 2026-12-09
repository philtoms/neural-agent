"""The runner: the only place the agent (pi) runs. In its own container it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends pi's arguments (and any process variables) as one
JSON line, and from then on the connection is pi's stdin and stdout.
{"type": "close_stdin"} closes pi's stdin (the turn is over); hanging up
cancels it, tools and all.

    uv run python -m harness.runner
"""
import json
import os
import signal
import socket
import socketserver
import subprocess
import threading

from harness.agent import WORKSPACE, agent_env, prepare_home, project_folder, project_names
from harness.backends import supervise

HOST = os.environ.get("RUNNER_HOST", "127.0.0.1")  # 0.0.0.0 in its container (compose network only)


def projects(name):
    """Answered without starting pi: this is the only service that sees the
    person's project folders, so it says what there is (name None: the list)
    and where one is (its path, or why not)."""
    reply = {"projects": project_names()}
    if name:
        try:
            reply["resolved"] = str(project_folder(name))
        except ValueError as error:
            reply["error"] = str(error)
    return reply


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline())
        if "projects" in request:  # a question, not a run: which project folders exist
            self.wfile.write(json.dumps(projects(request["projects"])).encode() + b"\n")
            return
        args, overrides = request.get("args", []), request.get("env", {})
        project = request.get("project", "")  # '' = the workspace itself
        try:
            cwd = project_folder(project) if project else WORKSPACE
        except ValueError as error:
            self.wfile.write(json.dumps({"type": "error", "error": str(error)}).encode() + b"\n")
            return
        prepare_home()
        env = {**agent_env(project), **overrides}
        pi = subprocess.Popen(["pi", *args], cwd=cwd, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              start_new_session=True)  # its own group, so we can kill its tools too
        print(f"runner: pi started (pid {pi.pid})" + (f" in project {project}" if project else ""))

        def to_pi():  # worker -> pi
            for line in self.rfile:
                if json.loads(line).get("type") == "close_stdin":
                    pi.stdin.close()
                else:
                    pi.stdin.write(line)
                    pi.stdin.flush()
            # The worker hung up. If pi is still going, that's a cancel
            # (timeout): kill it and anything it started, even if it's silent.
            if pi.poll() is None:
                os.killpg(pi.pid, signal.SIGKILL)
        threading.Thread(target=to_pi, daemon=True).start()

        try:
            for line in pi.stdout:  # pi -> worker
                self.wfile.write(line)
        finally:
            pi.kill()  # the worker hung up (timeout) or pi finished: make sure it's gone
            print(f"runner: pi finished (exit {pi.wait()})")
            try:  # hang up now: to_pi still holds the socket, so closing alone won't
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the worker already did


supervise()  # the sites' own servers (see backends.py)
socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()
