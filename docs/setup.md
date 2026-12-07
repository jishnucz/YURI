# Setup and configuration

Start with the [Windows quick start](../README.md#get-started-on-windows).
YURI runs from a Python checkout. Enable the optional services you want to use.

## Windows startup and troubleshooting

Run these commands from the checkout with the project's virtual environment installed.

| Command | Effect |
| --- | --- |
| `.\.venv\Scripts\pythonw.exe -m yuri.gui` | Opens YURI without a terminal. |
| `.\.venv\Scripts\python.exe -m yuri.cli --install-shortcut` | Adds a desktop shortcut. |
| `.\.venv\Scripts\python.exe -m yuri.cli --install-startup` | Starts YURI minimized after Windows sign-in. |
| `.\.venv\Scripts\python.exe -m yuri.cli --startup-status` | Shows the current sign-in registration. |
| `.\.venv\Scripts\python.exe -m yuri.cli --remove-startup` | Removes the sign-in registration. |
| `.\.venv\Scripts\python.exe -m yuri.cli --doctor` | Reports setup status and exercises the local speech pipeline with a test recording. |

A second normal launch raises the existing window. While wake listening is
on, closing the window with **X** minimizes it. **Quit YURI** exits and stops
the listener. Hands-free access requires an awake Windows computer, a signed-in
session, and a running YURI instance. **Ctrl+Alt+Y** restores the window when
YURI is running. Desktop logs are in `%LOCALAPPDATA%\Yuri\yuri.log`.

In **Connections → Voice**, **Test microphone** displays a transcript and
**Test wake phrase** shows whether the phrase matched. Neither test runs a
command. **Test speaker** plays a sample you can interrupt with **Stop speech**
or **Esc**. **Run diagnostics** also reports whether cloud chat is configured
without generating a cloud reply. When Google is connected, its diagnostic may
check read-only mail and calendar access.

## Environment settings

Set environment variables in PowerShell or in the Windows environment before
launching YURI. [Example settings](../.env.example)

| Area | Settings |
| --- | --- |
| Local Ollama | `OLLAMA_BASE_URL` defaults to `http://127.0.0.1:11434` and accepts only loopback HTTP. `YURI_MODEL` defaults to `qwen3.5:4b`. `YURI_GPU_LAYERS=0` lets Ollama choose its GPU settings. |
| Local storage | `YURI_DB_PATH` defaults to `%LOCALAPPDATA%\Yuri\yuri.sqlite3`. YURI opens existing records in place. `YURI_CONTEXT_MESSAGES` controls the number of prior messages sent with a reply. |
| Wake listening | Set `YURI_START_LISTENING=off` to skip hands-free listening and the launch briefing. `YURI_WAKE_PHRASE` changes the default **Hey Yuri**. |
| Transcription | Whisper runs on the computer after its first model download. `YURI_WHISPER_MODEL=small.en` selects another English model. `YURI_SPEECH_ENGINE=windows` uses Windows Speech. Whisper handles wake and command in one utterance. Windows Speech listens for them separately. |
| Microphone and playback | `YURI_MIC_DEVICE` selects a Whisper input by device number or name. Run `.\.venv\Scripts\python.exe -m sounddevice` to list inputs. `YURI_SPEECH_VOICE`, `YURI_SPEECH_LANGUAGE`, and `YURI_SPEECH_RATE` configure Windows speech. |
| Weather | `YURI_WEATHER_LOCATION` pins a city. The default uses IP-based location through wttr.in. |

Use **Talk** to record on demand. Wake listening pauses while Talk owns the
microphone and resumes after the spoken reply. **Stop listening** turns off
hands-free activation for the session. YURI does not save microphone recordings.

## Cloud chat

Choose a provider and model under **Connections**, then save a key. YURI
stores it in Windows Credential Manager. A cloud turn can send the current
prompt, recent messages, included memory notes, and relevant tasks or reminders
to that provider. **Local only** keeps model requests local for the desktop
session. If you later enable cloud chat, the same conversation's recent
messages can go to the provider. Start a separate conversation for cloud chat
when you want to keep a private thread local.

YURI can fall back to a local Ollama model if a cloud request fails before a
reply starts. **Remove key** clears the saved chat API setting. Ollama Cloud
routing is off by default. Set `YURI_CLOUD_MODEL` to a cloud model name or `auto`
to pick the first installed cloud model. Set it to `off` to disable that route.

## Gmail and calendar

Set up the connection under **Connections**. YURI uses read-only Google OAuth
scopes and opens Gmail IMAP mailboxes read-only. Mail alerts and shipment checks
use headers. The Gmail app-password connection downloads whole messages matched
by its `.ics` invite search to extract calendar attachments in memory and
discards the raw messages after parsing.

- **Gmail app password** uses your Gmail address and a Google app password.
  Enable Google 2-Step Verification, create an app password, and choose
  **Connect mail**.
- **Calendar link** accepts a private iCal URL from Google Calendar or a
  compatible service. Paste it into the calendar field and choose **Connect
  calendar**. Private links and app passwords are kept in Windows Credential
  Manager.
- **Google OAuth** requires a Cloud project with the Gmail and Calendar APIs
  enabled and a **Desktop app** OAuth client. When the consent screen is in
  Testing, add your account as a test user. Keep the client JSON outside the
  repository. Choose **Connect with OAuth**, or set `YURI_GOOGLE_CLIENT_FILE`
  and run `yuri --connect-google`. Use **Remove OAuth** or
  `yuri --disconnect-google` to clear the saved authorization.

YURI may announce an upcoming meeting, shipment update, or important unread
mail while connected. `join meeting` opens an HTTPS call link when you ask.
To stop a shipment's delivery reminders, say “I received the Northwind Books
package” using the actual shop or item name. YURI saves the dismissal locally
and matches known message IDs or order references. A new email with no matching
identifier can appear as another shipment.

## Hermes Agent

1. Install Hermes Agent for Windows. YURI looks for the launcher at
   `%LOCALAPPDATA%\hermes\bin` and has been tested with Hermes Agent v0.23.6.
2. Start Ollama and install a local model with tool support and at least
   65,536 context tokens. Run `ollama show <model>` to inspect its capabilities.
   YURI defaults to `qwen3.5-4b-hermes`. Set `YURI_HERMES_MODEL` to override it.
3. In **Chat**, enable **Use Hermes** and try “Read pyproject.toml and tell me
   the package name.” The managed gateway starts on demand. The first launch
   can take a few minutes while Hermes prepares its isolated runtime.

If the default Hermes model is missing, save this as a `Modelfile`, then run
`ollama create qwen3.5-4b-hermes -f <path-to-Modelfile>`. [Ollama Modelfile reference](https://docs.ollama.com/modelfile)

```text
FROM qwen3.5:4b
PARAMETER num_ctx 65536
```

YURI starts an authenticated loopback gateway. Its project tools list visible
source directories, read UTF-8 files, and propose exact-text replacements in
existing files inside the checkout. The desktop shows the path and diff and
requires approval before a write. Terminal mode declines edit proposals. The
`open hermes` command opens the separate Hermes terminal.

Built-in commands still run in YURI. If the gateway fails before producing
reply text or using project tools, Chat explains the error and tries local
Ollama. **Cancel reply** or **Esc** requests a server-side stop. Chat reports
the outcome and names any files that changed before cancellation. **Quit YURI**
cleans up its managed gateway. The log is normally under
`%LOCALAPPDATA%\Yuri\yuri.hermes\gateway.log`.
[Hermes v0.23.6 API Server docs](https://github.com/NousResearch/hermes-agent/blob/v0.23.6/website/docs/user-guide/features/api-server.md)

## OpenAI Images

Under **Images → OpenAI settings**, save a separate image API key in Windows
Credential Manager. If `OPENAI_API_KEY` is set in the environment, it takes
precedence. Generation requires internet access, an API project with model
access, and may incur charges. The model defaults to `gpt-image-2.6-sunburst`.
Set `YURI_IMAGE_MODEL` to change it.

Enter a prompt, choose a model and aspect ratio, and select **Generate with
OpenAI**. YURI sends the prompt and generation settings to OpenAI. Select
**Save to gallery** to keep the PNG. The gallery defaults to the `Images`
folder next to the database. Set `YURI_IMAGE_DIR` or use **Folder…** to change
it. Saved images can be viewed offline. [OpenAI image generation guide](https://developers.openai.com/api/docs/guides/image-generation) · [Images API reference](https://developers.openai.com/api/reference/resources/images/methods/generate)

## Terminal usage

Run `.\.venv\Scripts\python.exe -m yuri.cli` for text chat. Add `--voice` for
hands-free mode or `--push-to-talk` to record on demand. CLI commands include
`/new`, `/search`, `/remember`, `/memories`, `/edit`, `/forget`, `/tasks`, and
`/reminders`.

## Backups, restore, and chat export

Open **Connections → Local data**. **Back up data** writes a SQLite snapshot
of conversations, memories, tasks, reminders, and delivery dismissals. It can be
used while YURI is running. **Restore backup** verifies the source and writes
it to a new file. **Export current chat** writes the selected conversation as
plain text. Choose unused filenames for all three operations.

You can also use these commands from the checkout. Terminal chat export saves
the latest conversation. Backup and export use the database selected by
`YURI_DB_PATH` or the Windows default if it is unset.

```powershell
.\.venv\Scripts\python.exe -m yuri.cli --backup-db .\yuri-backup.sqlite3
.\.venv\Scripts\python.exe -m yuri.cli --restore-db .\yuri-backup.sqlite3 .\yuri-restored.sqlite3
.\.venv\Scripts\python.exe -m yuri.cli --export-chat .\yuri-chat.txt
```

To open the restored records, select **Quit YURI** in any running desktop
instance. Then start it with the restored path in this PowerShell session.

```powershell
$env:YURI_DB_PATH = (Resolve-Path -LiteralPath '.\yuri-restored.sqlite3').Path
.\.venv\Scripts\python.exe -m yuri.cli --desktop
```

Copy the backup file to the new PC if you are moving your data. Credentials in
Windows Credential Manager, generated images, logs, and companion settings files
are outside the SQLite backup. The backup and export contain readable private
data, so choose where you keep them accordingly.
