# YURI

**A local-first desktop assistant for Windows.** Talk or type to manage tasks
and reminders, check your day, or chat with an Ollama model on your computer.
Tasks, timers, saved memories, and chat history are stored locally.

[Get started](#get-started-on-windows) · [Try a command](#try-a-command) · [Setup guide](docs/setup.md) · [What's missing](#whats-missing)

![YURI Chat on Windows showing a weekday reminder, a delivery estimate, and confirmation that one shipment's reminders are off](docs/screenshots/chat.png)

*YURI's Windows interface. Screenshots use sample data and mock email results.*

## What you can do

| Area | How it works |
| --- | --- |
| **Voice** | Say **Hey Yuri** to bring the running app forward, or choose **Talk** for push-to-talk. Speech recognition runs on the computer after a one-time Whisper model download. |
| **Chat and memory** | Continue or search previous chats, start a new conversation, and choose whether saved notes are included. **Local only** keeps model requests on your PC for the desktop session. |
| **Tasks and reminders** | Add and complete tasks, set one-time or repeating reminders, start a timer, and snooze the next alert. These commands work offline without a model. |
| **Today** | Review local tasks and reminders alongside optional weather, read-only meetings, unread mail, and shipment updates. |
| **Images and project tools** | Optional OpenAI image generation saves to an offline gallery. Optional Hermes reads files and proposes edits inside the checkout, with a visible diff and approval before writing. |

![YURI Today dashboard showing sample meetings, a shipped parcel, weather, an inbox preview, and a daily briefing](docs/screenshots/today.png)

<details>
<summary>See the Tasks and Reminders tab</summary>

![YURI Tasks tab with dated tasks, a weekday reminder, and a ten-minute snooze button](docs/screenshots/tasks.png)

</details>

## Get started on Windows

Use Windows 10 or 11 and Python 3.12 or later. Run these commands in PowerShell.

```powershell
git clone https://github.com/jishnucz/YURI.git
cd YURI
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m yuri.cli --desktop
```

For model chat, install and start Ollama, then run `ollama pull qwen3.5:4b`.
You can try YURI's offline commands before downloading a model. [Ollama for Windows](https://docs.ollama.com/windows)

To have YURI listen at sign-in, run
`.\.venv\Scripts\python.exe -m yuri.cli --install-startup`. It starts minimized.
Say **Hey Yuri** or press **Ctrl+Alt+Y** to restore it. **X** minimizes the
window while listening, and **Quit YURI** stops it. Windows must be awake
with your session signed in.

If voice or model chat fails, open **Connections → Run diagnostics**. The
Voice section also has separate microphone, wake-phrase and speaker tests.
[Detailed startup, voice, and optional service setup](docs/setup.md)

## Try a command

| Say or type | Result |
| --- | --- |
| `Add task review the report due tomorrow` | Adds a dated task. |
| `Show my tasks today` | Lists overdue and due-today tasks with IDs. |
| `Remind me to stretch every weekday at 9 AM` | Sets a reminder at a recurring local time. |
| `Snooze reminder 2 for 10 minutes` | Moves that alert while keeping its repeat schedule. |
| `Set a timer for 30 seconds` | Schedules an alert while YURI is running. |
| `Remember that I prefer morning meetings` | Saves an explicit memory. |
| `Are any packages coming today?` | Checks recent shipping email headers for an estimate. |
| `I received the Northwind Books package` | Stops delivery reminders for that shipment locally. |

Delivery commands require a mail connection. If you say “I received that
package” after discussing several shipments, YURI asks which one. Its delivery
estimates come from email headers. Try `help` in Chat for more commands.

## Where your data goes

- **On your PC.** The default database is `%LOCALAPPDATA%\Yuri\yuri.sqlite3`.
  YURI stores conversations, explicit memories, tasks, reminders, and delivery
  dismissals locally. Microphone recordings are processed for recognition and
  are not saved by YURI.
- **When you connect a provider.** Cloud chat can receive the current prompt,
  recent messages, and any included memories or relevant work records. Image
  generation sends the prompt and settings to OpenAI and may incur charges.
  Saved keys use Windows Credential Manager.
- **When you connect mail or calendar.** YURI uses read-only access. Mail alerts
  and shipment checks read headers. The Gmail app-password integration reads
  complete messages that match its `.ics` invite search to extract calendar
  attachments in memory. [Connection details](docs/setup.md#gmail-and-calendar)

## What's missing

| Gap | What it means today |
| --- | --- |
| **Windows installer and public releases** | Setup requires Python and a source checkout. There is no downloadable installer, updater, or signed Windows build. |
| **A project license** | The repository has no license file. The project owner still needs to choose one. |
| **GitHub test automation** | The Windows suite runs locally. GitHub does not yet run it automatically for each change. |
| **Backup, restore, and chat export** | Data is in SQLite, with no guided backup or export in the app. |
| **Document chat and sourced research** | Chat has no document or image attachments. Web search opens your browser. |
| **Hands-free voice across devices** | Wake recognition depends on the microphone and room. Use the voice tests to check your setup. The app cannot listen while Windows is asleep or after YURI exits. |

For daily use, the largest gaps are **a Windows installer** and **backup and
restore**. For anyone contributing changes, **a license** and **automatic
Windows checks** are the first repository gaps to address.

## Development

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q src
.\.venv\Scripts\python.exe -m pip check
```

Tests cover Windows desktop behavior, persistence, voice and reminder flows,
Hermes approvals, and mocked provider, mail, calendar, and image requests.
[Verification report](docs/verification.md) · [Product benchmark](docs/assistant-benchmark.md) · [Architecture walkthrough](docs/assistant-design.md)

When reporting a bug, include your Windows version, the steps to reproduce it,
and what you expected to happen. Keep credentials and private inbox details
out of the report. [Open a GitHub issue](https://github.com/jishnucz/YURI/issues/new)
