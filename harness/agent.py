"""The only engine-specific code: the agent runs on pi (pi.dev), driven in RPC
mode. To use something else, rewrite run_agent(): run a prompt, optionally
resume a session, return text + session id. (Steering is optional: an engine
that can't do it just never sends mid-turn messages.)"""
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parents[1]           # the repo
AGENT_HOME = ROOT / "data" / "agent-home"   # the agent's own $HOME
PI_DIR = AGENT_HOME / ".pi" / "agent"       # pi's config: settings, mcp.json, sessions
WORKSPACE = ROOT / "agent"                  # where the agent works
MEMORY = WORKSPACE / "memory"               # its memory across sessions (see agent/AGENTS.md)
# The workspace is a git repo, but its history lives here, outside agent/
# (agent/ itself sits inside this project's repo). GIT_DIR points git at it.
WORKSPACE_GIT = ROOT / "data" / "workspace.git"
# The person's own projects: the folders under /home/dev/ai, mounted into the
# runner's container. A chat can switch to one (/project on Telegram, `agentctl
# project` on the terminal): its pi sessions then run in that folder, with its
# AGENTS.md and .pi/, in a conversation of its own. '' means the workspace itself.
PROJECTS = Path(os.environ.get("PROJECTS_DIR", ROOT / "workspace" / "ai"))

# The agent runs in its own container (runner.py); the harness reaches it over
# a socket. Our MCP server is a separate service the agent calls over HTTP.
RUNNER = os.environ.get("RUNNER", "127.0.0.1:9000")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8001/mcp")

# Model roles: what each job runs on. A role is just a name — which provider
# and model it means is yours to set, not a rule: MODEL_HEAVY=zai/glm-4.7 in
# .env runs the heavy role on zai. Same for MODEL_FAST / MODEL_MINI. An
# explicit "provider/id" also works anywhere a role is accepted. Custom
# OpenAI-compatible providers register themselves from <NAME>_BASE_URL /
# <NAME>_API_KEY pairs (see prepare_home). Old timers may still say
# 'sonnet'/'opus': mapped below.
DEFAULT_MODELS = {"fast": "zai/glm-5.3-flash",
                  "heavy": "devu/halogen-qwen3.8-27b",
                  "mini": "gufu/Inkling-2-Mini"}
LEGACY_MODELS = {"sonnet": "fast", "opus": "heavy"}

# Only the built-in and extension tools the agent needs. The harness's MCP
# tools (send_message, timers, approve) are declared on top of these: since pi
# 1.7.0, an allowlist without an mcp__ entry keeps MCP tools callable but never
# declares them to the model, whatever their exposure, so the server is named.
TOOLS = "read,bash,edit,write,grep,find,ls,web_fetch,web_search,task,mcp__harness__*"

# Added on top of pi's own system prompt. Only the last message of a turn
# reaches the person (see `result`); everything before it stays internal.
APPEND_SYSTEM_PROMPT = """\
You are a personal assistant that the person can reach at any time. You are not \
running all the time: a harness wakes you up for each incoming message or event, \
you handle it in one turn, and then you stop until the next one. The person talks \
to you through a chat app, and they only see the final message of each turn. \
Anything you write before or between tool calls is never shown to them. So make \
your final message a complete answer on its own: what you did, what you found, \
or what you need from them. Write it like a chat message, not a report.

You also have a send_message tool that messages the person immediately, while \
you're still working. Use it for one short heads-up before work that will take \
more than a minute, like web research, building a site or a multi-step task \
("On it, this will take a few minutes."). Skip it for quick answers. Don't \
narrate your steps with it, and don't repeat your final message, which they get \
anyway.

You can wake yourself up later with set_followup: for reminders, or to check \
back on something ("see if the build finished in 20 minutes"). For anything \
that repeats ("every morning", "each Monday") use create_schedule. When a timer \
fires, a fresh session of you gets its prompt. In that turn nobody is waiting \
for your final message and it is never delivered: if the person should hear \
something, say it with send_message. If there is nothing worth telling them, \
stay quiet.

You run on a harness the person installed (github.com/philtoms/neural-agent). \
For anything about updating yourself (the app, the harness, the agent): a new \
version, what it brings, or doing the update, use the updating skill.

Some actions need the person's approval: they get asked, and your tool call \
waits for their answer. If they say no, don't try to get the same thing done \
another way. Tell them what you couldn't do.

You run on a fast model. Hand heavy work (research, coding, building sites or \
complex HTML, multi-step plans) to the `task` tool: a fresh subagent on a \
stronger model that does the work and reports back. Do the same whenever the \
person asks for the stronger model. It doesn't see this chat: brief it fully \
(the goal, what the person said, links, constraints). Before you hand off, send \
a short heads-up with send_message. When it's done, pass its result on. Answer \
everything else yourself. Timers can use a different model too: set \
model="heavy" (or "mini") on set_followup or create_schedule when the job \
needs it."""


def project_folder(name):
    """A project's folder: an existing folder under PROJECTS, by its name
    relative to it ('astro-react'). Anything else is a ValueError saying so.
    Runs in the runner: the only place that sees the folders."""
    name = (name or "").strip().strip("/")
    folder = _under_projects((PROJECTS / name).resolve()) if name and ".." not in Path(name).parts else None
    if folder is None:
        raise ValueError("That's not a project name")
    if not folder.is_dir():
        raise ValueError(f"No project '{name}' here")
    return folder


def _under_projects(folder):
    """The folder, if it is inside PROJECTS (symlinks resolved); else None."""
    try:
        return folder if PROJECTS.resolve() in folder.parents else None
    except OSError:  # e.g. a symlink loop
        return None


def project_names():
    """The folders directly under PROJECTS that are projects, by name: what
    /project lists (the same rule as project_folder)."""
    try:
        found = []
        for p in sorted(PROJECTS.iterdir()):
            if p.name.startswith("."):
                continue
            if (folder := _under_projects(p.resolve())) and folder.is_dir():
                found.append(p.name)
        return found
    except OSError:  # not mounted here
        return []


def project_prompt(project):
    """Added to the system prompt of a session that runs in a project: where
    things are, now that the workspace isn't the working directory."""
    return f"""\
You're working in one of the person's projects, "{project}" (this folder). \
It has its own conversation, apart from your main chat: you see nothing of \
that chat and it sees nothing of this, except through the conversation log. \
The project's own rules apply here: its AGENTS.md, its .pi/ skills and \
extensions, and its git repository (plain git works on it; never rewrite its \
history). Your memory of the person is the same everywhere: it's in {MEMORY} \
(the instructions and the index are already in your context, the notes are in \
{MEMORY}/notes). The conversation log is in {WORKSPACE}/history, files the \
person sends land in {WORKSPACE}/uploads, and the tools you installed in \
~/.local/bin are the same. You can't make sites from here. Replies go to \
Telegram as plain text: no Markdown or HTML, links bare."""


def read_env_file(*names):
    """Read KEY=value (or export KEY=value) lines from .env / .envrc."""
    values = {}
    for name in names:
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("'\"")
    return values


def read_config():
    return {**read_env_file(".env", ".envrc"), **{k: v for k, v in os.environ.items() if v}}


def resolve_model(name, config=None):
    """A role ('fast', 'heavy', 'mini') -> a provider/id for pi's --model.
    Legacy role names from old timers still resolve. Anything else (an explicit
    'provider/id') passes through."""
    name = LEGACY_MODELS.get(name, name)
    config = config or read_config()
    for role, default in DEFAULT_MODELS.items():
        if name == role:
            return config.get(f"MODEL_{role.upper()}", default)
    return name


def agent_env(project=""):
    """A clean environment: nothing from your shell leaks in, and HOME points at
    the agent's own home, so pi ignores your own extensions, skills and settings.
    project: the folder this session works in ('' = the workspace itself)."""
    config = read_config()
    if not config.get("ZAI_API_KEY"):
        raise RuntimeError("No ZAI_API_KEY. Run ./setup to add your model keys")
    env = {
        # Tools the agent installs go in its own home (a volume), so they
        # survive restarts and image rebuilds without touching the Dockerfile.
        "PATH": f"{AGENT_HOME}/.local/bin:{AGENT_HOME}/.fly/bin:{os.environ['PATH']}",
        "NPM_CONFIG_PREFIX": f"{AGENT_HOME}/.local",   # npm install -g lands there too
        "HOME": str(AGENT_HOME),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "TZ": os.environ.get("TZ", "UTC"),          # the person's timezone, for "at 6pm"
        "ZAI_API_KEY": config["ZAI_API_KEY"],        # the everyday model's login
        "PI_SKIP_VERSION_CHECK": "1",                # don't phone home for pi updates
        # Where the approvals extension finds our MCP server (approve et al).
        "MCP_URL": MCP_URL,
        # Where the agent's sites are reachable (the sites skill prints links with it).
        "SITES_URL": config.get("SITES_URL", "http://127.0.0.1:8080"),
        # The secrets page, for links when the agent needs a key (secrets skill).
        "SECRETS_URL": config.get("SECRETS_URL", "http://127.0.0.1:8081"),
        # Which project this session works in, and where the workspace and its
        # memory are (for the extensions in agent/.pi): the harness MCP server
        # is told the project, so timers set here fire here (harness.ts); memory
        # follows the person into every project (memory.ts); the task subagent
        # loads the workspace's extensions when it runs elsewhere (task.ts).
        "HARNESS_PROJECT": project,
        "HARNESS_WORKSPACE": str(WORKSPACE),
        "MEMORY_DIR": str(MEMORY),
    }
    if not project:
        # Plain `git` in agent/ uses the workspace repo. (No GitHub login: the
        # harness pushes the backup, see commit.py.) In a project, git is the
        # project's own.
        env["GIT_DIR"] = str(WORKSPACE_GIT)
        env["GIT_WORK_TREE"] = str(WORKSPACE)
    # Optional keys and overrides: present only if the person set them. Every
    # API key and base URL you configured (any provider, Tavily included) and
    # every MODEL_* override flows through — pi reads the keys at request time,
    # and the task extension resolves MODEL_* itself.
    for key, value in config.items():
        if key.endswith("_API_KEY") or key.endswith("_BASE_URL") or key.startswith("MODEL_"):
            env[key] = value
    return env


def git(*args):
    """Run git on the workspace repo (from the harness side, not as the agent)."""
    env = {**os.environ, "GIT_DIR": str(WORKSPACE_GIT), "GIT_WORK_TREE": str(WORKSPACE)}
    return subprocess.run(["git", *args], env=env, capture_output=True, text=True)


def prepare_repo():
    """Create the workspace repo the first time."""
    if not (WORKSPACE_GIT / "HEAD").exists():
        git("init", "-q", "-b", "main")
        git("config", "user.name", "agent")
        git("config", "user.email", "agent@localhost")
    # Never commit things that look like secrets, whatever the agent writes.
    # history/ is the conversation log, which has its own repo (history.py), and
    # uploads/ holds files you sent: often big, often private, so not backed up.
    (WORKSPACE_GIT / "info" / "exclude").write_text(".env*\n*.key\nsecrets/\nhistory/\nuploads/\n")


def merge_json(path, update):
    """Set some keys of a json file, keep the rest (the agent may have edited it)."""
    data = json.loads(path.read_text()) if path.exists() else {}
    data.update(update)
    path.write_text(json.dumps(data, indent=2))


def prepare_home():
    """Runs in the runner before each turn: the agent's home, pi's config, memory."""
    AGENT_HOME.mkdir(parents=True, exist_ok=True)
    PI_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)
    prepare_repo()
    # The workspace is the agent's own, so its project resources (the .pi
    # extensions and skills shipped in agent/) load without a dialog.
    merge_json(PI_DIR / "settings.json", {"defaultProjectTrust": "always"})
    # Our MCP server (mcp_server.py), reached over HTTP: send_message, timers,
    # approve, is registered per session by the harness extension (agent/.pi/
    # extensions/harness.ts), which also tells it the project. An older harness
    # wrote it here instead, and a file entry wins over the extension's: out.
    mcp = PI_DIR / "mcp.json"
    if mcp.exists():
        servers = json.loads(mcp.read_text()).get("mcpServers", {})
        if "harness" in servers:
            del servers["harness"]
            merge_json(mcp, {"mcpServers": servers})
    # Extra model providers, straight from .env: any <NAME>_BASE_URL with its
    # <NAME>_API_KEY becomes an OpenAI-compatible provider in pi (DEVU_BASE_URL
    # -> the provider "devu"). Roles are detached from providers: a provider is
    # registered with exactly the models some role points at it, so
    # MODEL_HEAVY=zai/glm-4.7 simply leaves devu out. zai itself is built into
    # pi (its key is already in the environment), so it's never registered here.
    config = read_config()
    providers = {}
    for key, base in sorted(config.items()):
        if not key.endswith("_BASE_URL") or key.startswith("ZAI_"):
            continue
        name = key[:-len("_BASE_URL")].lower()
        if not config.get(f"{name.upper()}_API_KEY"):
            continue
        models = []
        for role in DEFAULT_MODELS:
            model = resolve_model(role, config)
            if model.startswith(f"{name}/"):
                model = model.split("/", 1)[1]
                if model not in models:
                    models.append(model)
        if not models:
            continue   # configured, but no role points at it
        providers[name] = {
            "baseUrl": base, "api": "openai-completions",
            "apiKey": f"${{{name.upper()}_API_KEY}}",
            "models": [{"id": m, "name": m, "reasoning": False, "input": ["text"],
                        "contextWindow": 128000, "maxTokens": 16384,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}
                       for m in models]}
    # A zai endpoint override, for GLM Coding Plan keys: those only work on
    # the coding endpoint (https://api.z.ai/api/coding/paas/v4), not the
    # general one — on the general endpoint the same key 429s with 'insufficient
    # balance'. When ZAI_BASE_URL is set, give pi a matching provider entry
    # with the models roles point at zai (same shape a desktop `pi` writes).
    if config.get("ZAI_BASE_URL"):
        models = []
        for role in DEFAULT_MODELS:
            model = resolve_model(role, config)
            if model.startswith("zai/"):
                model = model.split("/", 1)[1]
                if model not in [m["id"] for m in models]:
                    models.append({"id": model, "name": model,
                                   "contextWindow": 1000000, "maxTokens": 131072,
                                   "reasoning": True})
        if models:
            providers["zai"] = {"baseUrl": config["ZAI_BASE_URL"], "models": models}
    # Always rewritten whole: providers here are harness-owned, so removing a
    # provider or its last role from .env drops it on the next turn. Other
    # top-level keys (if any) survive the merge.
    merge_json(PI_DIR / "models.json", {"providers": providers})
    # Start with empty memory files the first time; the agent fills them in.
    (MEMORY / "notes").mkdir(parents=True, exist_ok=True)
    for name, heading in [("instructions.md", "# Standing orders"), ("index.md", "# Memory index")]:
        if not (MEMORY / name).exists():
            (MEMORY / name).write_text(heading + "\n")


def pi_command(model="fast", tools=TOOLS, system=APPEND_SYSTEM_PROMPT, project="", harness=True,
               extra=(), session_id=None):
    """pi's arguments for one run (see run_agent)."""
    command = ["--mode", "rpc", "--model", resolve_model(model),
               "--tools", tools, "--append-system-prompt", system]
    if not harness:
        # Site chats: no harness MCP tools, and the approvals extension only
        # enforces outright denies (no one is around to answer an ask).
        command.append("--no-mcp")
    if project:
        # A project's folder has its own .pi, not ours: load the workspace's
        # extensions (web tools, approvals, memory, the subagent, the harness
        # MCP server) and the skills that apply everywhere explicitly. The
        # project's own extensions and skills load from its .pi as usual.
        # (task.ts does the same for the subagent.)
        for extension in sorted((WORKSPACE / ".pi" / "extensions").glob("*.ts")):
            command += ["-e", str(extension)]
        command += ["--skill", str(WORKSPACE / ".pi" / "skills" / "secrets"),
                    "--skill", str(WORKSPACE / ".pi" / "skills" / "updating"),
                    "--append-system-prompt", project_prompt(project)]
    command += list(extra)
    # pi resumes the session with this id in the working directory, or creates it.
    if session_id:
        command += ["--session-id", session_id]
    return command


def run_agent(prompt, session_id=None, more_messages=lambda: [], model="fast",
              tools=TOOLS, system=APPEND_SYSTEM_PROMPT, harness=True, extra=(),
              env=None, on_event=None, project=""):
    """Run one turn on `model` (a role or provider/id). session_id=None starts
    a new session, otherwise resumes it (keep one model per session). The run
    is in the workspace, or in the project folder `project` (a name under
    PROJECTS; the runner checks it). Sessions are per working directory, so a
    project's conversation is its own whatever session id is passed.
    For site chats (web/sites.py): harness=False leaves out our MCP tools and
    approval asks, extra adds CLI arguments, env sets process variables, and
    on_event sees every pi record live (plus synthesized result events).

    Steering: while the turn runs we call more_messages() about once a second.
    Any texts it returns are queued into the running turn, and the model reads
    them at its next step, so the user can redirect a turn that's in progress."""
    command = pi_command(model, tools, system, project, harness, extra, session_id)
    overrides = {}
    if not harness:
        overrides["PI_HARNESS_APPROVALS"] = "off"
    # pi runs in the runner container. We send the arguments (and any process
    # variables) as one JSON line, and from then on the socket is pi's stdin
    # (to it) and stdout (from it).
    host, port = RUNNER.split(":")
    sock = socket.create_connection((host, int(port)))
    stdin, stdout = sock.makefile("w"), sock.makefile("r")
    stdin.write(json.dumps({"args": command, "env": overrides | (env or {}), "project": project}) + "\n")
    stdin.flush()

    records = queue.Queue()
    def read_stdout():
        for line in iter(stdout.readline, ""):
            records.put(line)
        records.put(None)  # process exited
    threading.Thread(target=read_stdout, daemon=True).start()

    state = {"session_id": session_id, "streaming": False, "text": "", "closed": False, "error": None,
             "tool_open": 0}
    totals = {"input": 0, "output": 0, "cost": 0.0}
    context_tokens = 0  # size of the conversation at the latest model call
    results = []
    sent = {}  # request id -> its payload (to tell a steered prompt from a plain one)

    request_id = 0
    def request(payload):
        nonlocal request_id
        request_id += 1
        rid = f"req-{request_id}"
        sent[rid] = payload
        stdin.write(json.dumps({"id": rid, **payload}) + "\n")
        stdin.flush()
        return rid

    def send(text):
        """One user message. Mid-turn it joins the running turn (steering);
        otherwise it starts the next run of the same session."""
        nonlocal prompt_id
        if state["streaming"]:
            prompt_id = request({"type": "prompt", "message": text, "streamingBehavior": "steer"})
        else:
            prompt_id = request({"type": "prompt", "message": text})

    # A stalled model looks like silence: the connection died and pi never
    # noticed, so no records come and nothing errors. Alive is any record —
    # or any session file growing (a task subagent streams into its own file
    # while the main turn waits on the tool). After 5 quiet minutes: kill.
    last_record = time.time()
    last_heartbeat = time.time()

    def quiet_seconds():
        newest = last_record
        try:
            for file in (PI_DIR / "sessions").glob("*/*.jsonl"):
                modified = file.stat().st_mtime
                if modified > newest:
                    newest = modified
        except OSError:
            pass  # no sessions yet (very first turn): the records tell enough
        return time.time() - newest

    get_state_id = request({"type": "get_state"})
    prompt_id = None
    send(prompt)
    last_check = time.time()
    # 30 minutes: enough for a long task handed to the subagent (the task tool).
    deadline = time.time() + 1800
    while True:
        if time.time() > deadline:
            # Hang up, and the runner kills pi. shutdown() first: close() alone
            # waits for the makefile() streams, so the runner never notices.
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()
            raise RuntimeError("agent timed out")
        # Steer on the clock, not when the event queue happens to be empty:
        # pi streams deltas, so the queue can stay busy for minutes.
        if time.time() - last_check >= 1:
            last_check = time.time()
            quiet = quiet_seconds()
            # A running tool (the task subagent can work for many minutes)
            # keeps the turn silent by design: its pi subprocess streams into
            # nothing we can see. Only kill the quiet turn when no tool is open.
            if quiet > 300 and not state["tool_open"]:
                sock.shutdown(socket.SHUT_RDWR)
                sock.close()
                raise RuntimeError("the model went quiet for 5 minutes mid-turn "
                                   "(a stream died and pi never noticed); the turn was killed")
            if quiet > 60 and time.time() - last_heartbeat >= 60:
                last_heartbeat = time.time()
                print(f"worker: turn alive but quiet {int(quiet)}s"
                      + (f" ({state.get('tool_name')} running)" if state["tool_open"] else "")
                      + " (no records, no session writes)")
            if prompt_id and not state["closed"]:
                for text in more_messages():
                    send(text)
        try:
            line = records.get(timeout=0.2)
        except queue.Empty:
            continue
        if line is None:
            break
        last_record = time.time()
        record = json.loads(line)
        if record.get("type") == "error":  # the runner couldn't start pi (no such project)
            sock.close()
            raise RuntimeError(record.get("error") or "the runner refused the run")
        if on_event:
            on_event(record)
        kind = record.get("type")
        if kind == "tool_execution_start":
            state["tool_open"] += 1
            state["tool_name"] = record.get("toolName") or "tool"
        elif kind == "tool_execution_end":
            state["tool_open"] = max(0, state["tool_open"] - 1)
            if not state["tool_open"]:
                state["tool_name"] = None
        if kind == "response":
            if record.get("id") == get_state_id and record.get("success"):
                state["session_id"] = record.get("data", {}).get("sessionId") or state["session_id"]
            elif record.get("id") == prompt_id:
                prompt_id = None
                if not record.get("success"):
                    # A steer sent just as pi settled is rejected: send it as a
                    # fresh prompt instead (the session is the same either way).
                    if sent.get(record["id"], {}).get("streamingBehavior") == "steer":
                        prompt_id = request({"type": "prompt", "message": sent[record["id"]]["message"]})
                        continue
                    raise RuntimeError(record.get("error") or "pi rejected the prompt")
                # 'queued' means it joined an already running turn.
                state["streaming"] = record.get("data", {}).get("disposition") in ("started", "queued")
        elif kind == "message_end":
            message = record.get("message") or {}
            if message.get("role") == "assistant":
                usage = message.get("usage") or {}
                totals["input"] += usage.get("input", 0)
                totals["output"] += usage.get("output", 0)
                totals["cost"] += (usage.get("cost") or {}).get("total") or 0
                context_tokens = (usage.get("input", 0) + usage.get("cacheRead", 0)
                                  + usage.get("cacheWrite", 0) + usage.get("output", 0))
                text = "".join(block.get("text", "") for block in message.get("content", [])
                               if isinstance(block, dict) and block.get("type") == "text")
                if text:
                    state["text"] = text
                if message.get("stopReason") == "error":
                    state["error"] = message.get("errorMessage") or "the model call failed"
        elif kind == "auto_retry_end" and record.get("success") is False:
            state["error"] = record.get("finalError") or state["error"]
        elif kind == "agent_end":
            # One run of the agent finished: its final message is a reply.
            if state["text"] and on_event:
                on_event({"type": "result", "result": state["text"],
                          "session_id": state["session_id"], "is_error": bool(state["error"])})
            if state["text"]:
                results.append(state["text"])
            state["text"] = ""
        elif kind == "agent_settled":
            state["streaming"] = False
            # The turn is over (steered messages settled too): closing stdin
            # tells pi to exit.
            if not state["closed"]:
                stdin.write(json.dumps({"type": "close_stdin"}) + "\n")
                stdin.flush()
                state["closed"] = True

    sock.close()
    if state["error"]:
        raise RuntimeError(state["error"])
    if not results:
        raise RuntimeError("agent exited without a result")
    return {
        "text": "\n\n".join(results),
        "session_id": state["session_id"],
        "cost_usd": totals["cost"],
        "input_tokens": totals["input"],
        "output_tokens": totals["output"],
        "context_tokens": context_tokens,
    }


if __name__ == "__main__":
    print(run_agent(" ".join(sys.argv[1:]) or input("Enter your prompt> ")))
