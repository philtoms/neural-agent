import threading
import time
from datetime import datetime

from harness.db import connect
from harness.agent import run_agent
from harness.commit import commit
from harness.dream import dream
from harness.history import backup as backup_history, log, log_sent

db = connect(threads=True)  # a connection per thread behind one name (see db.py): the chat runs use it too

# Sources that are a person chatting. Their pending messages get batched;
# everything else (timers) runs one event at a time.
USER_SOURCES = ("cli", "telegram")
marks = ",".join("?" * len(USER_SOURCES))

# Control commands (handled here, not by the agent) that must not be batched
# into a run. /new ends the conversation; /dream and /commit are the agent's
# own housekeeping, in its workspace whatever project they are typed in.
COMMANDS = ("/new", "/dream", "/commit")

# Session policy for the chat: resume if the last run was recent, else start fresh.
IDLE_LIMIT_MINUTES = 60   # the prompt cache lives ~1h, so resuming within it is cheap


def chat_key(project):
    """The sessions-table key of a chat: one conversation per project the
    person talks in ('' = the main chat, in the agent's own workspace)."""
    return f"chat:{project}" if project else "chat"


def joinable(project):
    """SQL and params for the user messages that may join the run of a chat in
    `project` (batching or steering): pending, from a person, in the same
    project, and not past a pending /new, which must split the conversation.
    (/project is the channels' job: it never runs.)"""
    sql = f"""status = 'pending' AND source IN ({marks}) AND project = ?
    AND trim(text) NOT IN ({",".join("?" * len(COMMANDS))})
    AND substr(trim(text), 1, 8) != '/project'
    AND id < (SELECT coalesce(min(id), 1e18) FROM events
              WHERE status = 'pending' AND trim(text) = '/new' AND project = ?)"""
    return sql, (*USER_SOURCES, project, *COMMANDS, project)


def pick_session(project):
    """Return (session_id or None, reason) for the next run of this project's chat."""
    row = db.execute("""
        SELECT session_id,
               (julianday('now') - julianday(updated_at)) * 24 * 60 AS idle_minutes
        FROM sessions WHERE key = ?
    """, (chat_key(project),)).fetchone()
    if row is None:
        return None, "new (no conversation yet)"
    idle = int(row["idle_minutes"])
    if idle < IDLE_LIMIT_MINUTES:
        return row["session_id"], f"resume ({idle} min since last run)"
    return None, f"new (idle {idle} min)"


def recent_chat(before_id, project, pairs=3):
    """The last few exchanges of this project's chat (since its last /new): what
    the person said and what the agent answered, without any tool calls. A new
    session gets them, so "and the second one?" still makes sense after a break."""
    rows = db.execute(f"""
        SELECT text, reply FROM events
        WHERE source IN ({marks}) AND project = ? AND status = 'done' AND id < ?
          AND trim(text) NOT IN ({",".join("?" * len(COMMANDS))})
          AND id > (SELECT coalesce(max(id), 0) FROM events WHERE trim(text) = '/new' AND project = ?)
        ORDER BY id DESC LIMIT 10""", (*USER_SOURCES, project, before_id, *COMMANDS, project)).fetchall()
    exchanges = []  # messages answered together (batching) share one reply
    for row in reversed(rows):
        if exchanges and exchanges[-1][1] == row["reply"]:
            exchanges[-1][0].append(row["text"])
        else:
            exchanges.append(([row["text"]], row["reply"]))
    return "\n\n".join(f"Person: {' / '.join(texts)}\nYou: {reply[:1500]}"
                        for texts, reply in exchanges[-pairs:])


def unseen_notice(project):
    """A short note for a chat about messages that reached the person without
    it: sent by timers in its project, or by its side session while it was
    busy. First lines only; the agent reads the rest in history/ if the person
    refers to one. Goes in the new user message, so the cached prefix is kept.
    Returns (note, outbox ids)."""
    rows = db.execute("SELECT id, text, created_at FROM outbox WHERE in_chat = 0 AND project = ? ORDER BY id",
                      (project,)).fetchall()
    if not rows:
        return "", []
    lines = [f"- {datetime.fromisoformat(r['created_at'] + '+00:00').astimezone():%H:%M}: "
             f"{' '.join(r['text'].split())[:80]}" for r in rows]
    return ("[Since your last turn, these messages reached the person without you: from scheduled "
            "jobs, or from a side session that answered while you were busy (first line only). "
            "Full text, and what they asked, is in history/. If they refer to one, read it there "
            "before answering.]\n" + "\n".join(lines) + "\n\n", [r["id"] for r in rows])


def reply_to(events, text, deliver=True):
    """Mark events done and put the reply in the outbox, addressed to the channel
    the message came from (and saying which project it's about, if any).
    Channel processes (channels/) deliver it."""
    db.executemany("UPDATE events SET status = 'done', reply = ? WHERE id = ?",
                   [(text, e["id"]) for e in events])
    if deliver and events[0]["source"] in USER_SOURCES:
        db.execute("INSERT INTO outbox (channel, text, project) VALUES (?, ?, ?)",
                   (events[0]["source"], text, events[0]["project"]))


def mark_timer_messages(event, outbox_before):
    """After a timer run: whatever it sent (timers never run alongside a chat
    run, so every new outbox row is its) gets logged and flagged for the chat."""
    if event["source"] != "timer":
        return
    sent = db.execute("UPDATE outbox SET in_chat = 0 WHERE id > ? RETURNING text",
                      (outbox_before,)).fetchall()
    for row in sent:
        log_sent(event["text"], row["text"])


def claim_joinable(events, note=""):
    """Steering: claim the messages that arrived meanwhile for this chat (its
    project), for the running turn."""
    sql, params = joinable(events[0]["project"])
    new = db.execute(f"UPDATE events SET status = 'processing' WHERE {sql} RETURNING *", params).fetchall()
    for e in new:
        print(f"worker: #{e['id']} pending -> processing   {e['text']!r}  (steered into the running turn{note})")
    events.extend(new)
    return [e["text"] for e in new]


# The chat runs in progress, by project ('' = the main chat), if any. A run's
# turn can outlive its reply: work the agent started (a task subagent) may
# still be running. In that state ('draining') that chat can't hear new
# messages, so a side session (a fork of it) answers them meanwhile. Another
# project's chat runs alongside, in a conversation of its own.
busy = {}


def run_turn(event, events, prompt):
    """One run of the agent for these events. A chat runs this in a thread."""
    chat = event["source"] in USER_SOURCES
    project = event["project"]  # '' = the agent's own workspace
    run = busy.get(project)     # the chat run's record, if the loop made one for this chat

    # A chat continues one conversation, per project. A timer gets a fresh
    # session: its prompt was written to stand on its own, and it shouldn't
    # derail the chat.
    if chat:
        session_id, why = pick_session(project)
        history = recent_chat(events[0]["id"], project) if session_id is None else ""
        if history:  # a fresh session, but not a fresh conversation
            prompt = (f"[Earlier in this chat, for context. It's already answered.]\n\n{history}\n\n"
                      f"[New message]\n\n{prompt}")
            why += f", with the last {history.count('Person: ')} exchanges"
        notice, noticed = unseen_notice(project)
        if notice:
            prompt = notice + ("" if history else "[New message]\n\n") + prompt
            why += f", with a notice of {len(noticed)} unseen message(s)"
    else:
        session_id, why = None, "new (timer runs get their own session)"
        noticed = []
    outbox_before = db.execute("SELECT coalesce(max(id), 0) FROM outbox").fetchone()[0]
    print(f"        session: {why}, model: {event['model'] or 'fast'}" + (f"  [{project}]" if project else ""))

    def on_event(e):
        # Each finished turn reaches the person right away, not when pi exits.
        if e["type"] == "result" and chat and run:
            run["session_id"] = e["session_id"]
            if not e.get("is_error") and e.get("result"):
                row = db.execute("INSERT INTO outbox (channel, text, project) VALUES (?, ?, ?) RETURNING id",
                                 (event["source"], e["result"], project)).fetchone()
                run["outbox_ids"].add(row["id"])
            run["draining"] = True  # stdin closes now: new messages go to a side session

    try:
        # The chat is one fast-model session (it hands heavy work to the task
        # subagent itself); a timer runs on the model it was set with.
        result = run_agent(prompt, session_id, (lambda: claim_joinable(events)) if chat else (lambda: []),
                           model=event["model"] or "fast", on_event=on_event, project=project)
    except Exception as error:
        mark_timer_messages(event, outbox_before)
        db.executemany("UPDATE events SET status = 'failed', reply = ? WHERE id = ?",
                       [(str(error), e["id"]) for e in events])
        print(f"worker: {' '.join(f'#{e[0]}' for e in events)} processing -> failed    {error}")
        # The person is otherwise left staring at silence: tell them the turn
        # died, on the channel it came from.
        if chat:
            text = ("That didn't go through — the model never answered.\n"
                    f"({str(error)[:200]})")
            db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)",
                       (event["source"], text))
        return
    mark_timer_messages(event, outbox_before)
    reply = result["text"]
    ids = " ".join(f"#{e['id']}" for e in events)
    where = event["source"] + (f" · {project}" if project else "")  # for the conversation log

    if chat:
        if noticed:  # the chat has been told about them now
            db.execute(f"UPDATE outbox SET in_chat = 1 WHERE id IN ({','.join('?' * len(noticed))})", noticed)
        db.execute("""
            INSERT INTO sessions (key, session_id) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET session_id = excluded.session_id,
                                            updated_at = CURRENT_TIMESTAMP
        """, (chat_key(project), result["session_id"]))
    # The chat's replies are already in the outbox (on_event). A timer run's
    # final text stays here: it only reaches the person through send_message.
    reply_to(events, reply, deliver=False)
    if chat:  # the conversation log (history.py)
        log(where, "\n".join(e["text"] for e in events), reply)
    elif event["source"] == "site":  # something the person did on a page: the chat should know
        log("site", event["text"], reply)
    print(f"worker: {ids} processing -> done      reply={reply!r}")
    print(f"        tokens in={result['input_tokens']} out={result['output_tokens']} "
          f"context={result['context_tokens']} cost=${result['cost_usd']:.4f}")


SIDE_NOTE = """[You're a side session: a copy of the chat, answering while the main session \
is busy with a long task (it can't hear messages until that finishes). Keep it \
brief. Don't hand new work to the task subagent or start long tasks here: if \
they want something big, say you'll take it once the current task is done. To \
see what the background task is doing right now, run: progress {session_id}]

"""


def side_turn(events):
    """Answer user messages while their chat's run is draining: fork its session
    (the fork leaves the original untouched) and reply from the copy.
    What the person got is flagged, so the chat hears of it on its next turn."""
    project = events[0]["project"]
    run = busy[project]
    texts = [e["text"] for e in events]
    prompt = texts[0] if len(texts) == 1 else (
        "The user sent several messages. Answer them together:\n" + "\n".join(f"- {t}" for t in texts))
    print(f"worker: {' '.join(f'#{e[0]}' for e in events)} pending -> processing   {prompt!r}")
    print(f"        session: side (fork of {run['session_id']}, which is busy with a background task)")
    outbox_before = db.execute("SELECT coalesce(max(id), 0) FROM outbox").fetchone()[0]
    try:
        result = run_agent(SIDE_NOTE.format(session_id=run["session_id"]) + prompt, None,
                           lambda: claim_joinable(events, ", side session"),
                           extra=["--fork", run["session_id"]], project=project)
    except Exception as error:
        db.executemany("UPDATE events SET status = 'failed', reply = ? WHERE id = ?",
                       [(str(error), e["id"]) for e in events])
        print(f"worker: side session failed    {error}")
        return
    reply_to(events, result["text"])
    # Everything it sent (its send_messages and the reply), not the chat run's own.
    sent = db.execute("SELECT id FROM outbox WHERE id > ?", (outbox_before,)).fetchall()
    ids = [r["id"] for r in sent if r["id"] not in run["outbox_ids"]]
    db.execute(f"UPDATE outbox SET in_chat = 0 WHERE id IN ({','.join('?' * len(ids))})", ids)
    log(f"{events[0]['source']} · side session, while a background task ran" + (f" · {project}" if project else ""),
        "\n".join(e["text"] for e in events), result["text"])
    print(f"worker: side session done      reply={result['text']!r}  cost=${result['cost_usd']:.4f}")


# Crash recovery: anything a dead worker left 'processing' goes back in the queue.
recovered = db.execute("UPDATE events SET status = 'pending' WHERE status = 'processing'").rowcount
if recovered:
    print(f"worker: recovered {recovered} event(s) left processing by a previous run")

print("worker: waiting for events...")

while True:
    for project, run in list(busy.items()):
        if not run["thread"].is_alive():
            del busy[project]

    # The oldest pending event decides what happens next.
    event = db.execute("SELECT * FROM events WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
    if event is None:
        time.sleep(1)
        continue
    project = event["project"]
    if event["source"] in USER_SOURCES and project in busy:
        if not busy[project]["draining"]:
            time.sleep(1)  # that chat is working; its turn picks up its messages itself
            continue
        # Draining: answer this chat's pending messages from a side session.
        # Its commands (/new...) and everything that isn't a chat (timers...)
        # wait until the run is over, as before; a message for another chat
        # runs alongside (below), when it is next in line.
        sql, params = joinable(project)
        events = db.execute(f"UPDATE events SET status = 'processing' WHERE {sql} RETURNING *", params).fetchall()
        if events:
            side_turn(sorted(events, key=lambda e: e["id"]))
        else:
            time.sleep(1)
        continue
    if event["source"] not in USER_SOURCES and busy:
        time.sleep(1)  # timers and the like never run alongside a chat: what they send couldn't be told apart
        continue

    # Claim the oldest pending event (pending -> processing) in one statement.
    event = db.execute("""
        UPDATE events SET status = 'processing'
        WHERE id = (SELECT id FROM events WHERE status = 'pending' ORDER BY id LIMIT 1)
        RETURNING *
    """).fetchone()

    if event is None:
        time.sleep(1)
        continue
    project = event["project"]
    # /new: forget this project's chat session. The next message there starts a fresh one.
    if event["text"].strip() == "/new":
        db.execute("DELETE FROM sessions WHERE key = ?", (chat_key(project),))
        reply_to([event], "Started a new conversation.")
        print(f"worker: #{event['id']} /new -> chat session cleared" + (f" for {project}" if project else ""))
        continue

    # /project is the channels' job: Telegram shows a picker (/project), the
    # terminal has `agentctl project`. One that got here anyway (agentctl say
    # "/project x") gets the directions.
    if event["text"].strip().startswith("/project"):
        reply_to([event], "Switch projects in Telegram with /project (it shows the list) or /project <name>; "
                          "from the terminal: agentctl project <name>.")
        print(f"worker: #{event['id']} /project -> directions")
        continue

    # /dream: review recent conversations and update memory (see dream.py).
    # From chat, the summary comes back as the reply; from the nightly
    # schedule it stays in the events table.
    if event["text"].strip() == "/dream":
        print(f"worker: #{event['id']} /dream -> dreaming")
        try:
            result = dream()
        except Exception as error:
            db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
            print(f"worker: #{event['id']} dream failed    {error}")
            continue
        reply_to([event], result["text"])
        print(f"worker: #{event['id']} dream done      {result['text']!r}  cost=${result['cost_usd']:.4f}")
        continue

    # /commit: if agent/ changed, a fresh agent reviews and commits; then we
    # push it to GitHub (see commit.py), and the conversation log (history.py).
    if event["text"].strip() == "/commit":
        try:
            result, backup = commit()
            chat_log = backup_history()
        except Exception as error:
            db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
            print(f"worker: #{event['id']} commit failed    {error}")
            continue
        text = result["text"] if result else "Nothing to commit."
        reply_to([event], f"{text}\nBackup: {backup}\nChat log: {chat_log}")
        print(f"worker: #{event['id']} /commit -> {text!r}  backup: {backup}  chat log: {chat_log}")
        continue

    # Batching: if it's a user message, also claim every other pending user
    # message of that chat, so "hi" / "one more thing" / "actually..." become one run.
    events = [event]
    if event["source"] in USER_SOURCES:
        sql, params = joinable(project)
        events += db.execute(f"UPDATE events SET status = 'processing' WHERE {sql} RETURNING *", params).fetchall()
    events.sort(key=lambda e: e["id"])

    if len(events) == 1:
        prompt = event["text"]
    else:
        prompt = "The user sent several messages. Answer them together:\n" + "\n".join(
            f"- {e['text']}" for e in events)
    print(f"worker: {' '.join(f'#{e[0]}' for e in events)} pending -> processing   {prompt!r}"
          + (f"  [{project}]" if project else ""))

    if event["source"] in USER_SOURCES:
        # In a thread, so a side session can answer while this one drains, and
        # so the other projects' chats run alongside.
        busy[project] = {"draining": False, "session_id": None, "outbox_ids": set(),
                         "thread": threading.Thread(target=run_turn, args=(event, events, prompt), daemon=True)}
        busy[project]["thread"].start()
    else:
        run_turn(event, events, prompt)
