<h1 align="center">JARVIS Code</h1>

<p align="center">A free AI coding agent for Windows. It plans, writes and tests code with free models.</p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" /></a>
  <img alt="Platform: Windows" src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-informational?style=flat-square" />
  <img alt="Models: free" src="https://img.shields.io/badge/models-free-success?style=flat-square" />
</p>

<p align="center">
  <a href="README.md">English</a> |
  <a href="README.ru.md">Русский</a>
</p>

You say what you need in plain words. JARVIS Code splits it into small tasks, each with its own acceptance test, has free models write the code, checks the result itself, and asks you before anything lands in your main branch. It works like Claude Code, without a paid subscription.

```text
you:          Make a program that renames photos by the date they were taken
JARVIS Code:  Here is a plan of three tasks, each with a test. Go?
you:          Yes
              …a few minutes later…
JARVIS Code:  Done, all checks passed. Accept?
```

---

### Installation

Open **PowerShell** (press the Windows key, type `PowerShell`, press Enter), paste this line and press Enter:

```powershell
irm https://raw.githubusercontent.com/librevlad/jarvis-code/main/install.ps1 | iex
```

1. Windows asks "Do you want to allow this app to make changes?" — click **Yes**. A second window opens and installs everything by itself in 5–15 minutes: Git, Python 3.13, OpenCode and JARVIS Code.
2. At the end a browser opens: sign in to **OpenCode Zen** and confirm the code shown in the window. This gives you the free models on your own account. You can skip it; the models then work with a smaller daily limit.
3. Done: a **JARVIS Code** shortcut appears on your desktop.

> [!TIP]
> The installer adds `C:\JARVIS\worker\bin` to your user `PATH`, so the `jarvis-code` command works in any **new** terminal window.

Requirements: Windows 10 or 11, an internet connection, about 1 GB of disk space, and an account to sign in to the OpenCode website (the site shows which ones it accepts). Nothing else needs to be installed beforehand.

To **update**, run the same line again: your projects and settings stay. To **uninstall**, delete the `JARVIS Code` shortcut and the `C:\JARVIS` folder; if the computer joined a network (see below), also delete the `\JARVIS\worker` task in Task Scheduler. Your projects in `C:\work` and notes in `Documents\JARVIS` stay until you delete them.

#### Installation directory

Everything goes to `C:\JARVIS\worker`:

| Folder | What is inside |
| --- | --- |
| `kit\<version>` | JARVIS Code itself |
| `agent` | OpenCode |
| `agent-data\jarvis-code` | your task queue, journals and OpenCode sign-in |
| `bin` | the `jarvis-code` command |

### Usage

Double-click the **JARVIS Code** shortcut, or type `jarvis-code` in a project folder. A chat window opens. Its prompts are in Russian; write to it in Russian or English.

- **New project.** Write: *Create a new project photo-dates: a program that renames photos in a folder by the date they were taken.* The project name must be Latin letters, digits, `-`, `_` or `.`. JARVIS Code creates `C:\work\photo-dates` and shows a plan. Answer *yes* and the work runs in the background; you can close the window.
- **Existing project.** Open a terminal in the folder (it must be a git repository) and type `jarvis-code`, then ask: *connect this folder*.
- **Progress.** Ask *what is the status?*
- **Accepting work.** Finished tasks wait on a separate integration branch. Say *accept* and they go to your main branch. Nothing lands there without your word.

The same from the command line:

```powershell
jarvis-code                                  # the chat window in the current folder
jarvis-code new photo-dates "rename photos by date"
jarvis-code init my-app                      # an existing git repository in the current folder
jarvis-code do my-app "add a --dry-run flag" # request -> plan (add --yes to approve and start)
jarvis-code status my-app
jarvis-code accept my-app                    # accepted work -> main branch
```

### How it works

```text
you ──► chat window (OpenCode, agent "jarvis")
          │ request
          ▼
       planner ──► small tasks, each with an acceptance test
          │
          ▼
       executors (free models), each in its own copy of the code
          │
          ▼
       checks: tests, task boundaries, secrets, a second opinion
          │
          ▼
       accepted ──► integration branch ──► "accept" ──► main branch
```

- **The program decides what is done, not a model.** A task is accepted only if its tests really passed and it stayed within its files.
- **Mistakes become checks.** A repeated executor mistake turns into a new check or rule; this is how JARVIS Code improves itself. More than half of the commits in this repository (`jc: принято …`) were written by free models and accepted by its own checks.
- **The work runs in the background** and survives closing the window.

### Free models and limits

JARVIS Code uses the free models of [OpenCode Zen](https://opencode.ai/zen), such as Big Pickle and DeepSeek Flash, and switches to the next model when one is unavailable.

- Free models have a **daily limit**. "Free usage limit reached" means it is used up for today. Tasks are not lost; they wait. When the limit is back, write *continue the work*.
- **Privacy:** your code and requests go to the model providers, and free models may keep requests. Do not give JARVIS Code passwords, keys or code that must stay private. See the terms on the OpenCode Zen site.

### JARVIS Network: several computers, one queue

Other computers can take tasks of your projects with their own free models. Every computer that joins also gets **its own full JARVIS Code** for its owner's projects.

- **Master** — the computer that leads: it keeps the queue, hands out tasks and accepts the results. Its checks run there.
- **Worker** — a computer that joined by invitation. It gets only the files a task needs, runs the executor with its own OpenCode Zen account, and sends back a patch.

Computers talk through [Tailscale](https://tailscale.com). A master is set up by hand today: the autopilot keeps its network service running (see [jarvis_code/README.md](jarvis_code/README.md)). Joining is one line.

**1. Invite a computer** (on the master):

```powershell
# a computer in your own Tailscale network
jarvis-code network invite "Home PC" --owner family --projects my-app

# a colleague outside your Tailscale network: first, in the Tailscale admin console,
# Machines -> this computer -> Share -> copy the link
jarvis-code network invite "Alex" --owner colleague --projects my-app --share https://login.tailscale.com/admin/invite/...
```

This creates two files in `<JC_HOME>\agent-data\jarvis-code\network\invites\`. The `.cmd` file is the installer: double-click it. The `.txt` file holds the same invitation as one PowerShell line, short enough for one chat message. You can also ask in the chat window: *invite Alex's computer to the network for my-app*.

**2. Join** (on the other computer): paste the line into PowerShell, or double-click the `.cmd`. It installs JARVIS Code if needed and signs in to Tailscale. If the master is outside your Tailscale network, it opens the share link to accept. It then asks once: *take part in the network?*

- Already have JARVIS Code? Use the same line: your projects stay, the network is added.
- Invited to several networks? Accept each invitation. The first network you joined is asked for tasks first.

**3. Manage** (on the master):

```powershell
jarvis-code network status          # who is online, their models, CPU and RAM
jarvis-code network revoke alex     # the key stops working at once
```

**Rules on a worker:**

- **Its owner comes first.** While a project of its own is running, the computer takes no network tasks.
- **Pause in one click:** the "JARVIS — пауза или работа" (pause or work) desktop shortcut.
- **Separate tools:** executors of network tasks run below normal priority and get no tools of the local JARVIS Code.
- **Nothing private is shared.** The master sends only the project files a task needs: no memory, keys or other projects. The worker's own projects never leave it.

### Documentation

- [jarvis_code/README.md](jarvis_code/README.md) — how it works, the autopilot, the control loop and the network, in Russian.
- [docs/RFC-JARVIS-Code.md](docs/RFC-JARVIS-Code.md) — the design and decisions, in Russian.

### Development

The code is the `jarvis_code` package; it needs only the Python 3.13 standard library. Its working environment (OpenCode, the task database, journals, keys) lives apart from the code, in the folder set by `JC_HOME`.

```powershell
python -m pytest jarvis_code/tests tests/acceptance -q -n 8
```

Red tests in `tests/acceptance` are acceptance tests of tasks that are not done yet. Issues and pull requests are welcome.

### License

[MIT](LICENSE)
