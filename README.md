# YURI

YURI is a local-first Windows desktop assistant. It opens in **Chat**, keeps
conversations, explicit memories, tasks and reminders in SQLite, and uses Ollama
for local chat. Built-in commands and local records remain available when a
model or internet connection is missing. Hermes, cloud chat, OpenAI Images,
Gmail and calendar connections are optional.

## Run on Windows

Use Windows 10 or 11 and Python 3.12 or later. From the YURI checkout:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m yuri.cli --desktop
```

For local chat, start Ollama and install the default model with
`ollama pull qwen3.5:4b`. YURI uses `http://127.0.0.1:11434` and warms the
model after startup. `YURI_MODEL`, `OLLAMA_BASE_URL` (loopback HTTP), and
`YURI_GPU_LAYERS` customize the connection and GPU use. With
`YURI_GPU_LAYERS=0`, Ollama chooses its own GPU settings.

Use `.\.venv\Scripts\pythonw.exe -m yuri.gui` to launch without a terminal.
`--install-shortcut` creates a desktop shortcut and `--install-startup`
registers YURI to start minimized at Windows sign-in. The same CLI accepts `--startup-status`
and `--remove-startup`. A second launch raises the existing window.
`--doctor` or **Connections → Run diagnostics** checks the local setup.
It reports whether cloud chat is configured without sending a model request.
Desktop logs are under `%LOCALAPPDATA%\Yuri\yuri.log`.

## Chat and daily work

- **Chat** restores the latest saved conversation. **Search history**
  (Ctrl+F) searches saved messages and opens a matching conversation.
  **New conversation** (Ctrl+N) starts with fresh conversation context.
  **Include saved memories** controls which turns add explicit memory notes to
  the model context. Within a turn the model still sees recent messages in the
  selected conversation. **Local only** skips cloud model routing for typed and
  spoken turns in the desktop session. Chat shows the backend and model that
  answered, including provider fallback. **Cancel reply** or Esc stops the reply
  in YURI. Ollama and cloud requests may take longer to finish at the provider.
- **Today** shows local task and reminder counts, the briefing, weather and,
  when connected, meetings, deliveries and unread mail. **Tasks** adds and
  completes tasks and reminders. Dates use the computer's local time.
- **Memory** lets you review, add, edit and delete notes that you explicitly
  save. Conversation history is stored separately.
- **Connections** manages optional services and voice diagnostics. Alt+1
  through Alt+6 jump between the desktop pages.

Try these by voice or in Chat:

| Say or type | What YURI does |
| --- | --- |
| `Add task review the report due tomorrow` | Saves a task. Due dates can be today, tomorrow or YYYY-MM-DD. |
| `Show my tasks today` | Lists overdue and due-today tasks with their IDs. |
| `Complete task 3` | Completes that task. IDs one through twenty can also be spoken as words. |
| `Remind me to stretch tomorrow at nine a.m.` | Schedules a reminder at a local time. |
| `Remind me to stretch every weekday at 9 AM` | Sets a repeating reminder. Use every day, every weekday, or a named day of the week. |
| `Snooze reminder 2 for 10 minutes` | Moves the next alert ten minutes from now. A repeating reminder keeps its usual schedule afterward. |
| `Set a timer for 30 seconds` | Schedules a desktop alert while YURI is open. |
| `Show my reminders` | Lists reminders with IDs you can use in commands such as `complete reminder 2`. |
| `Remember that I prefer morning meetings` | Saves an explicit memory. |
| `Are any packages coming today?` | Checks recent shipping email headers for a current delivery estimate. |
| `I received the Woven Whale package` | Stops YURI's reminders for the matching shipment. |

The Tasks tab also offers repeat and snooze controls. Completing a repeating
reminder stops its future alerts. When YURI reopens after a missed occurrence,
it gives one alert per due reminder and moves the next repeat forward.
You can also snooze a reminder while a terminal voice session reads its
startup briefing. The reminder stays pending at the new time.

`daily briefing`, `status report`, `next meeting` and `help` also work.
After a delivery check, you can say “I received that package.” YURI asks for
the shop or item if several shipments match. It saves the dismissal on this
computer and skips the same notices and recognized order references in its
delivery updates. Gmail stays read-only. A shipping notice without an estimate
does not establish an arrival date.
The assistant has built-in commands for
opening allowlisted apps and browser links, volume, weather, RSS news and
Wikipedia. `search for <topic>` opens a browser search.

The default database is `%LOCALAPPDATA%\Yuri\yuri.sqlite3`. Existing data is
opened in place. Set `YURI_DB_PATH` to choose a different database and
`YURI_CONTEXT_MESSAGES` to change how many prior messages go into a reply.
`.env.example` lists environment settings. Set them in PowerShell or in your
Windows environment before launching YURI.

### Voice

When opened normally, the desktop app gives a spoken briefing, then listens
for **Hey Yuri**. At sign-in it starts listening from the taskbar. Closing the
window with **X** while listening minimizes it. Say **Hey Yuri** to bring it
forward. Use **Quit YURI** to exit the app and stop the listener. Wake listening
requires Windows to be awake and your session to be signed in. Use **Talk** for
push-to-talk. YURI pauses wake listening while Talk owns
the microphone and resumes after the spoken reply. **Stop listening** turns
off wake listening for the session, and **Stop speech** interrupts playback.
Ctrl+Alt+Y summons the window. Set `YURI_START_LISTENING=off` to start without
the spoken briefing or hands-free listening.

Desktop and terminal recognition default to Whisper on the computer after a one-time
model download. Use `YURI_WHISPER_MODEL=small.en` for another English model,
or `YURI_SPEECH_ENGINE=windows` for Windows speech recognition. YURI uses
installed Windows speech voices and does not save microphone recordings.
`YURI_SPEECH_VOICE`, `YURI_SPEECH_RATE`, and `YURI_WAKE_PHRASE` customize
speech and activation. The default Whisper wake phrase supports a command in
the same breath, such as “Hey Yuri, show my tasks.” The Windows recognizer
listens for the wake phrase and the command in separate steps.

Under **Connections → Voice**, **Test microphone** displays the words it
recognized. **Test wake phrase** shows whether the configured wake phrase
matched and, with Whisper, the command it heard in the same breath. Both tests
keep commands out of chat and take no actions. **Test speaker** plays a
sample that you can interrupt with **Stop speech** or Esc. **Run diagnostics**
checks the recognizer with a synthetic audio
fixture. Whisper uses the input device's native rate and
resamples the utterance locally. Run `python -m sounddevice` to list devices
and set `YURI_MIC_DEVICE` to a device number or name to override the default.

Run `.\.venv\Scripts\python.exe -m yuri.cli` for terminal chat, or add
`--voice` or `--push-to-talk` for terminal voice. The CLI has `/new`,
`/remember`, `/memories`, `/search`, `/edit`, `/forget`, `/tasks`,
and `/reminders` commands.

### Optional Hermes Agent

1. Install Hermes Agent for Windows. YURI uses the installed launcher under
   `%LOCALAPPDATA%\hermes\bin` and the Hermes Runs API. The integration is
   tested against Hermes Agent **v0.23.6**.
2. Start Ollama and make `qwen3.5-4b-hermes` available locally. This is the
   name of the model configured for this checkout. If your model has a
   different name, set `YURI_HERMES_MODEL` to its installed name. It needs
   tool calling and at least **65,536** context tokens. Run `ollama show
   <model>` to check its declared capabilities and context length.
3. In **Chat**, turn on **Use Hermes**, then try “Read pyproject.toml and tell
   me the package name.” Hermes initializes on demand. The first launch can
   take a few minutes while the Windows launcher prepares its isolated
   runtime. Chat shows startup, connection, activity and completion.

If the default Hermes model name is missing, you can create it from
`qwen3.5:4b`. Save the following as a Modelfile and run
`ollama create qwen3.5-4b-hermes -f <path-to-Modelfile>`.

```text
FROM qwen3.5:4b
PARAMETER num_ctx 65536
```

[Ollama Modelfile reference](https://docs.ollama.com/modelfile)

YURI runs an authenticated loopback gateway with its own Hermes home next to
the database. Its available project tools list visible source directories, read
UTF-8 source files, and propose exact-text replacements in existing files
inside this checkout. YURI shows the path and diff before applying each edit.
Declining or cancelling prevents the pending edit. If an approved edit already
completed when you cancel, Chat names the affected files. Terminal sessions
have no edit approval dialog and decline edit proposals.
The `open hermes` command opens the separate Hermes terminal.

Built-in commands still run directly in YURI. If Hermes fails before responding
or using project tools, YURI tries local Ollama and shows the reason in Chat.
If a project task is already underway, YURI reports the failure so you can
review its activity before retrying. Use **Cancel reply** or Esc to request a
server-side stop. Chat shows that the request is pending until Hermes reports
its final run state or YURI checks that its own gateway process has stopped.
If YURI cannot confirm shutdown, it reports that explicitly. Closing YURI
cleans up the gateway process it launched.
Startup and connection diagnostics are in the managed Hermes folder's
`gateway.log`, normally `%LOCALAPPDATA%\Yuri\yuri.hermes\gateway.log`.

[Hermes API Server documentation](https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server)

### Optional OpenAI Images

Open **Images → OpenAI settings** and save an OpenAI API key in Windows
Credential Manager, or set `OPENAI_API_KEY` before starting YURI. The
environment key takes precedence. Image credentials are independent of chat
credentials. Your API project needs image model access and may require billing
and organization verification.

Enter a prompt, choose a model and aspect ratio, and select **Generate with
OpenAI**. YURI sends the image prompt and generation settings to OpenAI.
Generation requires internet access and may incur API charges. The default is
`gpt-image-2.6-sunburst`. Set `YURI_IMAGE_MODEL` for a different OpenAI GPT
Image model. Actual model availability depends on your API project.

The returned PNG appears as a preview. **Save to gallery** writes a copy to
the current gallery folder. By default that is the **Images** folder next to
the database. Set `YURI_IMAGE_DIR` for another default or use the gallery's
**Folder…** button to remember a folder. Select a saved item to preview it
again. Saves run in the background and preserve existing files if names
collide. The preview stays available to retry after a folder or write error.
The gallery works offline.

[OpenAI image generation guide](https://developers.openai.com/api/docs/guides/image-generation) · [Images API reference](https://developers.openai.com/api/reference/resources/images/methods/generate)

### Optional cloud chat

To use a separate chat API, choose a provider and save a key under
**Connections**. YURI stores it in Windows Credential Manager. While online,
the provider receives the current conversation context and any included saved
memories. Questions about local tasks or reminders can include those records too.
Local Ollama is the fallback. **Local only** affects the current desktop session's
model routing. It leaves chat history on disk. If you turn it off, earlier messages
in the same thread can be included in a later cloud turn. Start a new conversation
before switching a private thread to cloud. Built-in actions that explicitly use
the web, Images, and connected mail and calendar services use separate controls.
**Remove key** clears the saved chat API setting.

Ollama cloud routing is off by default. Set `YURI_CLOUD_MODEL` to a specific
cloud model or `auto` to use the first installed Ollama cloud model when
online. Set it to `off` to turn off Ollama cloud routing.

### Optional Gmail and calendar

Set these up in **Connections**. YURI reads event details and mail headers.
It requests only read-only OAuth scopes and opens Gmail IMAP mailboxes
read-only. Unread alerts fetch headers. The Gmail app-password connection also
reads complete messages matched by its `.ics` invite search to extract attachments
in memory. Those full messages are discarded after parsing.

- **Gmail** uses your Gmail address and a Google app password. Turn on Google
  2-Step Verification, create an app password, then use **Connect mail**.
- **Calendar** accepts a private iCal link from Google Calendar or a compatible
  calendar service. Paste it into the calendar field and select **Connect
  calendar**. Private links and app passwords are kept in Windows Credential
  Manager.
- **Google OAuth** requires a Google Cloud project with the Gmail and Calendar
  APIs enabled and a **Desktop app** OAuth client. If the OAuth consent screen
  is in Testing, add your Google account as a test user. Keep the downloaded
  client JSON outside the repository and select it with **Connect with OAuth**.
  For the CLI, set `YURI_GOOGLE_CLIENT_FILE` to its path and run
  `yuri --connect-google`. **Remove OAuth** or `yuri --disconnect-google`
  clears the stored OAuth credentials.

When online, YURI periodically checks connections and can announce upcoming
meetings, delivery updates or important unread mail. Meeting links open only
over HTTPS when you explicitly request `join meeting`. Weather uses wttr.in
and an IP-based location by default. Set `YURI_WEATHER_LOCATION` to pin a city.

## Verification

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q src
```

Tests cover local persistence, built-in and voice flows, Gmail and Calendar
read paths, Hermes project permissions and cancellation, and image API
responses and local gallery saves. A live OpenAI request requires your own API
project and uses its quota.

See the [baseline and retest report](docs/verification.md) for the focused
reproductions, comparison sources and manual Windows checks.

## Open-source design references

[Product benchmark and implementation audit](docs/assistant-benchmark.md) compares
six current projects, records evidence in YURI's code and tests, and explains
the product choices in the desktop, Hermes and image updates.

[Source walkthrough and reproducible experiments](docs/assistant-design.md) traces
the voice pipeline, offline command recognition, and repeating reminders in
the reference projects and YURI.

- **Hassil** compiles sentence templates with alternatives and named slots,
  then returns a recognized intent and typed values. An isolated trial
  matched both “complete task fourteen” and “finish task 7” while declining an
  undeclared verb. YURI applies the same separation of phrasing, values and
  actions to local task IDs and reminder dates with its own Python rules. [Hassil recognizer](https://github.com/OHF-Voice/hassil/blob/6328b4449416/hassil/recognize.py)
- **openWakeWord** scores fixed-size audio windows, with optional persistence
  thresholds and debounce. An isolated trial loaded the bundled ONNX model and
  checked its silence response. YURI adopted buffered capture and a trigger
  that requires multiple speech frames, while using Whisper for the
  configurable wake phrase. [openWakeWord capture and scoring](https://github.com/dscripka/openWakeWord/blob/368c03716d1e/openwakeword/model.py)
- **Leon** separates the speech provider from downstream command handling. Its
  ASR provider parses a WAVE file and forwards the recognized text as a
  distinct event. YURI applies that separation by offering a microphone
  transcript preview before command dispatch, and an independent end-to-end
  speech and local-command diagnostic. [Leon speech provider](https://github.com/leon-ai/leon/blob/1ad2149b6cd9/server/src/core/asr/asr-provider.ts)
