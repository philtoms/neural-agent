"""Projects: the person's own folders the agent can work in (under /home/dev/ai;
see PROJECTS in agent.py), each with a conversation of its own.

The chat picks one with /project (Telegram: a picker, or /project <name>; the
terminal: `agentctl project <name>`) and stays there until it switches back:
that's the channel's current project, kept in the settings table. Every event
the channel puts in the inbox from then on carries it, and the worker runs it
in that folder. Only the runner sees the folders, so it answers what exists.
"""
import json
import socket

from harness import agent


def ask_runner(payload):
    """One question to the runner over its socket (see runner.py), one JSON
    line back."""
    host, port = agent.RUNNER.split(":")
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(json.dumps(payload).encode() + b"\n")
        line = b""
        while not line.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            line += chunk
    return json.loads(line) if line else {}


def list_projects():
    """The project folders, by name. None reachable: an empty list."""
    try:
        return ask_runner({"projects": None}).get("projects", [])
    except (OSError, ValueError):
        return []


def resolve_project(name):
    """(name or None, problem or None): is `name` a project? The problem says
    why not, in a form that can go to the person as is.'' (or "general") is
    the agent's own workspace."""
    name = name.strip().strip("/")
    if not name or name.lower() == "general":
        return "", None
    try:
        reply = ask_runner({"projects": name})
    except (OSError, ValueError) as error:
        return None, f"I can't reach the runner to check that ({error})."
    if reply.get("resolved"):
        return name, None
    return None, reply.get("error") or f"No project '{name}' here"


def project_key(channel, chat_id=""):
    return f"project:{channel}:{chat_id}"


def current_project(db, channel, chat_id=""):
    """The project this chat is switched to ('' = the agent's own workspace)."""
    row = db.execute("SELECT value FROM settings WHERE key = ?",
                     (project_key(channel, chat_id),)).fetchone()
    return row["value"] if row else ""


def set_project(db, channel, chat_id, name):
    db.execute("""INSERT INTO settings (key, value) VALUES (?, ?)
                  ON CONFLICT (key) DO UPDATE SET value = excluded.value""",
               (project_key(channel, chat_id), name))


def describe(name):
    """How a project is named in messages to the person."""
    return name or "General"
