# Set up your own always-on agent

You'll end up with a personal AI assistant that you message on Telegram. It
runs all the time on your computer or on a small server, remembers what you tell it,
can build private web pages for you, and backs itself up to your GitHub.
Only you can reach it.

It takes about 20 minutes. You don't need to know how to code: you'll copy a
few commands and paste a few keys.

## Before you start: the accounts

| | What for | Cost |
|---|---|---|
| **z.ai** | the brain (an API key for GLM) | pay per use, pennies |
| **Telegram** on your phone | how you talk to it | free |
| **Tailscale** | so its pages open only on your devices | free |
| **GitHub** | backups (optional, can be done later) | free |
| **A server** (only if it should run when your computer is off) | see Option B | a few dollars a month |

Install Tailscale on your phone and your laptop now, and sign in on both with
the same account: https://tailscale.com/download

## Option A: run it on your computer

Works on macOS, Linux and Windows.

1. **Install podman** (rootless — no daemon, no admin rights needed after install):

   - macOS: install [Podman Desktop](https://podman-desktop.io), or run
     `brew install podman podman-compose` and then `podman machine init && podman machine start`.
   - Linux (Ubuntu/Debian): `sudo apt install -y podman podman-compose`
   - Linux (Fedora): `sudo dnf install -y podman podman-compose`
2. **Open a terminal.** macOS: the Terminal app. Linux: your usual terminal.
   Windows: install WSL once (in PowerShell: `wsl --install`, then restart),
   open **Ubuntu** from the Start menu, and run everything below in Ubuntu
   (podman runs inside WSL, like any Linux app).
3. **Install it.** Paste:

       curl -fsSL https://raw.githubusercontent.com/philtoms/neural-agent/main/install.sh | bash

   This downloads it to `~/neural-agent` and runs setup, which asks a few
   questions. (If it says `git` isn't installed: on macOS, run
   `xcode-select --install`; on Linux or WSL, run `sudo apt install -y git`.)
   Prefer clicking to typing? Afterwards run `cd ~/neural-agent && ./setup --web`
   and open http://localhost:8090. Same steps.
4. **To update later,** run the same command again. It gets the latest code
   and restarts the agent; your settings and its memory stay as they are.
   Or just tell your agent "update": it can check what's new, update itself,
   and messages you when it's back. (`bin/update` in the folder does the same.)

The agent runs while your computer is awake and podman is running (on macOS,
while the podman machine is up).

## Option B: run it on a server (always on)

1. **Rent a server.** Any cloud provider that offers Linux servers (often
   called a VPS) works. Pick **Ubuntu 24.04**, at least **2 GB of RAM**, and a
   location close to you. Note the server's IP address and how to log in as
   `root` (with your SSH key, or the password the provider gives you).
2. **Log in** from your laptop's terminal. The `-L` part makes setup's web page
   and the GitHub step open in your laptop's browser:

       ssh -L 8090:localhost:8090 root@<SERVER-IP>

3. **Install podman and download the agent** (all of it rootless — no root
   needed after this):

       sudo apt install -y podman podman-compose   # Fedora: sudo dnf install -y podman podman-compose
       sudo loginctl enable-linger $USER           # keep your agent running after you log out
       git clone https://github.com/philtoms/neural-agent.git
       cd neural-agent

4. **Run setup:**

       ./setup

   (or `./setup --web` and open http://localhost:8090 on your laptop).

## What setup asks you

Each answer is checked right away, so a typo can't slip through.

1. **Model keys.** Paste your z.ai API key (create one at https://z.ai, API
   Keys). Setup checks it with a tiny model call. Optionally add a Tavily key
   (https://tavily.com, for web search) and any OpenAI-compatible providers —
   a base URL and key each (the two examples, devu and gufu, are wired to the
   heavy and mini roles by default; see "The models" below to change that).
2. **Telegram.** On Telegram, open **@BotFather**, send `/newbot`, choose a
   name and a username ending in `bot`. Paste the token it gives you. Then
   send your new bot a message ("hi"): setup spots it, and from then on your
   agent answers only you.
3. **Timezone.** Already guessed, just confirm (e.g. `America/New_York`).
4. **Tailscale.** In the Tailscale admin console:
   - DNS page (https://login.tailscale.com/admin/dns): turn on **MagicDNS**
     and **HTTPS Certificates**.
   - Keys page (https://login.tailscale.com/admin/settings/keys): **Generate
     auth key** with the default settings, and paste it. Tailscale shows the
     key only once, so copy the whole thing (it starts with `tskey-auth-`)
     before closing that window.
5. **GitHub backups** (optional, you can skip and run `./setup` again later):
   - Create two **private, empty** repos (don't tick "Add a README"):
     `agent-workspace` (the agent's files) and `agent-history` (your
     conversations). Setup's page has links that fill in the form for you.
   - Click **Create GitHub App** on setup's page. GitHub shows the app with
     everything filled in: click **Create GitHub App**.
   - GitHub asks where to install it: choose **Only select repositories**
     and pick exactly those two repos. Click **Install**.

   The app can read and write code in those two repos only. It can't see
   your other repos, create or delete repos, or rewrite history.

When setup finishes, it prints your agent's private links:

    ✓ Your agent is running.
      Chat:        your Telegram bot (say hi!)
      Your pages:  https://agent.<your-tailnet>.ts.net
      Secrets:     https://agent.<your-tailnet>.ts.net:8443

## First things to try

- Say **hi** to your bot. You'll see 👀, then an answer.
- "Remind me to call mom in 10 minutes."
- "Every morning at 8, send me the weather where I live."
- "Make me a page comparing three budget laptops." You get a link, and
  the page has a chat button for questions and changes.
- Send it a photo or a PDF with a question.
- Anything that acts as you outside (pushing code, deploying) asks first, with
  Approve and Deny buttons.

## Good to know

- **The models:** the agent speaks in roles — `fast` (everyday chat), `heavy`
  (the `task` subagent, research, coding) and `mini` (small scheduled jobs).
  Which model each role means is yours to set in `.env`; nothing is tied to a
  provider:

      MODEL_HEAVY=zai/glm-4.7        # heavy work on zai instead of devu
      MODEL_FAST=devu/<model-id>     # everyday chat on your own endpoint

  Any provider works: zai (built in, your key already works), or your own
  OpenAI-compatible endpoints — any `<NAME>_BASE_URL` + `<NAME>_API_KEY` pair
  you put in `.env` registers as the provider `<name>` (DEVU_BASE_URL →
  `devu`), serving whichever models you point roles at. Extra providers also
  need two lines in `compose.yaml`'s runner environment (the devu/gufu lines
  show the pattern), then `bin/restart`.
- **Change anything:** run `./setup` again. It keeps what's set unless you
  replace it.
- **Stop / start:** `podman compose down` / `podman compose up -d` (in the
  `neural-agent` folder).
- **Something's off:** `podman compose logs -f worker` shows what the agent is
  doing; `podman compose logs telegram` shows the chat side.
- **Give it an API key** (say, to read your Fly logs): it asks you, with a link
  to your secrets page.
- **In Tailscale's admin console**, find the device called `agent` and choose
  **Disable key expiry**, or it gets logged out after six months.
- **Cut off GitHub:** on GitHub, Settings, Applications, uninstall the app.
