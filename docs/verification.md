# YURI baseline, comparison and retest

Windows verification on December 7, 2026 (India Standard Time). The baseline
was `f77bb01`. The initial suite, focused checks and live local checks ran before
the external comparison or any code edits. Service doubles supplied cloud chat,
OpenAI Images, Gmail and Calendar responses. All database and project writes
used temporary fixtures. The startup and shortcut checks read the existing
Windows configuration.

## Commands and checklist

Run from the checkout in PowerShell. The first four commands apply to any
Windows checkout with the project's virtual environment installed. The two
temporary scripts reproduce this run on the verification computer.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q src
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m yuri.cli --startup-status
git diff --check

$fixtureDirectory = Join-Path $env:TEMP 'YuriOrderedVerification'
.\.venv\Scripts\python.exe (Join-Path $fixtureDirectory 'checks.py')
$gatewayPath = (Get-Content -Encoding UTF8 -Raw (Join-Path $fixtureDirectory 'managed-profile.txt')).Trim()
.\.venv\Scripts\python.exe (Join-Path $fixtureDirectory 'hermes.py') $gatewayPath
```

The alternate Windows Speech check generated WAVs using
`make_speech_fixture(wav, "Hey Yuri", settings)` and
`make_speech_fixture(wav, "What time is it?", settings)`. It called
`WindowsSpeech.recognize_file(wav, wake_phrase="Hey Yuri")` for the first and
`WindowsSpeech.recognize_file(wav)` for the second. The shortcut check opened
the existing `YURI.lnk` with `WScript.Shell.CreateShortcut` without saving and
checked that its target existed and its arguments were `-m yuri.gui`.

| Check | Method and observed evidence | Baseline | Retest |
| --- | --- | --- | --- |
| Project checks | Full `unittest` discovery, `compileall`, `pip check` and `git diff --check`. | **Passed**. 128 tests. | **Passed**. 131 tests. |
| Startup, SQLite and existing records | `test_an_existing_database_keeps_one_shot_data_and_ids` reopens a legacy fixture. `checks.py` uses a temporary SQLite database and a real local Ollama reply, then reopens the database and verifies the message, task and memory. | **Passed** | **Passed** |
| Chat, search, memory and cancellation | The Windows Tk smoke test exercises conversation creation, stored history, editing controls, cancellation and minimum window size. Store and assistant tests cover search, explicit memory and local-only routing. | **Passed** | **Passed** |
| Tasks, repeats, snooze, timers and alerts | The work-command and reminder schedule tests cover typed commands, timer persistence, due ordering, repeats after downtime and concurrent alert claims. `checks.py` additionally snoozed an overdue one-shot reminder during the startup briefing. The old briefing marked its ID delivered, so no row was pending at its new time. | **Failed**. Focused snooze check. | **Passed**. The unchanged reminder was acknowledged and the snoozed occurrence was claimed exactly once at the new time. |
| Local Ollama, offline behavior and provider failures | `checks.py` sent a synthetic prompt only to Ollama on loopback. Assistant and skill tests exercised offline commands, cloud aliases, cloud backup selection and provider outage with mocks. | **Passed** | **Passed** |
| Voice recognition and playback controls | `checks.py` read actual microphone frames and passed Windows-synthesized audio through Whisper, which ran the time command. The separate Windows Speech check recognized both generated phrases. The desktop and voice suites cover microphone ownership, wake previews and speech interruption. `checks.py` also held `Test speaker` open using a fake speaker and called the actual Stop speech method. | **Failed**. Stop speech never invoked the active preview's stop. Both recognizers passed. | **Passed**. The active preview received Stop. The Tk smoke test also verifies Esc and preserves the stopped status. |
| Hermes startup, permissions, edits, cancellation and cleanup | `hermes.py` launched a dedicated local gateway against a temporary project, read its fixture through the project tool, stopped a second admitted run and closed the owned process. `test_hermes.py` and the Windows smoke test cover missing launcher, bad model, timeouts, tool boundaries, approval and decline. | **Passed** | **Passed** |
| Image settings, errors, preview and local saving | `test_images.py` and the Windows smoke test exercised the request contract, missing key, quota and malformed responses with fixtures, plus rendering and saving a PNG locally. | **Passed** | **Passed** |
| Gmail and Calendar | `test_google.py`, `test_quick.py` and `test_monitor.py` checked scopes, read-only IMAP, headers, invites, rejected credentials and mock events. | **Passed** | **Passed** |
| Windows startup options | Read `--startup-status` and inspected the existing shortcut target. Registry writes and removal were exercised by fixtures in `test_startup.py`. | **Passed** | **Passed** |
| Diagnostics with a configured cloud provider | `checks.py` installed a mock provider and ran normal `run_checks`. The baseline called `stream_chat` with a synthetic prompt. The mock recorded the call, with zero external requests. | **Failed** | **Passed**. Report says the provider is configured and the mock recorded no completion calls. |
| Human speech, audible speaker output and actual sign-in | Requires speaking the wake phrase into the microphone, listening to the speaker preview and signing in again. The automated checks verified device input, transcription of synthesized fixtures and the startup target. | **Blocked** | **Blocked** |
| Live cloud credentials or billable generation | Deliberately excluded from the run. The request and failure paths above use fixtures. | **Not applicable** | **Not applicable** |

## Comparison

Checked December 7, 2026. GitHub metadata marked all six repositories active
and non-archived. Release dates are publication dates in UTC. The comparison
cites observed upstream features and uses them as design references. Each
recommendation is specific to a reproduced YURI failure.

| Project | Maintenance and license evidence |
| --- | --- |
| Home Assistant | [2026.12.0, Dec 2](https://github.com/home-assistant/core/releases/tag/2026.12.0) · [Apache 2.0](https://github.com/home-assistant/core/blob/dev/LICENSE.md) |
| Vikunja | [v2.8.0, Nov 5](https://github.com/go-vikunja/vikunja/releases/tag/v2.8.0) · [AGPL 3.0](https://github.com/go-vikunja/vikunja/blob/main/LICENSE) |
| Open WebUI | [v0.13.5, Nov 25](https://github.com/open-webui/open-webui/releases/tag/v0.13.5) · [Open WebUI license with branding conditions](https://github.com/open-webui/open-webui/blob/main/LICENSE) |
| Jan Desktop | [v0.8.8, Oct 28](https://github.com/janhq/jan/releases/tag/v0.8.8) · [Apache 2.0 notice with attribution request](https://github.com/janhq/jan/blob/main/LICENSE) |
| Hermes Agent | [v0.23.6, Dec 2](https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.6) · [MIT](https://github.com/NousResearch/hermes-agent/blob/main/LICENSE) |
| ComfyUI | [v0.47.0, Dec 2](https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.47.0) · [GPL 3.0](https://github.com/Comfy-Org/ComfyUI/blob/master/LICENSE) |

| Gap | Evidence from YURI’s test or code | Comparable application and source | User impact | Recommended fix |
| --- | --- | --- | --- | --- |
| Snoozing during a terminal voice briefing can lose the next alert | `snooze_during_briefing` moved an overdue one-shot reminder while the briefing spoke. `mark_reminders_notified` updated by ID only. | Home Assistant distinguishes changing a timer from finishing it. Vikunja preserves task identity while moving attached reminders forward. [Home Assistant timer actions](https://www.home-assistant.io/integrations/timer/#list-of-actions) · [Vikunja reminder behavior](https://vikunja.io/help/dates-and-reminders/#repeating-tasks) | A reminder remains visible but can fail to alert at the new time. | Match the original due timestamp as well as the ID when acknowledging a briefing occurrence. |
| Running diagnostics initiates a potentially billable cloud completion | `diagnostics_no_paid_turn` observed `stream_chat` called on a configured mock provider. | Open WebUI's explicit connection test requests model metadata. Hermes separates liveness and readiness from run submission. Jan explains provider errors in chat and distinguishes cloud processing from local models. [Open WebUI verification](https://docs.openwebui.com/troubleshooting/connection-error/#network-problem-when-you-verify-a-connection-url) · [Hermes health API](https://github.com/NousResearch/hermes-agent/blob/v0.23.6/website/docs/user-guide/features/api-server.md#get-health) · [Jan troubleshooting](https://docs.jan.ai/desktop/troubleshooting#cloud-provider-and-network-errors) | A settings check can consume quota and makes a cloud request the user may not expect. | Report configuration and leave model generation to an explicit chat turn. |
| Stop speech misses the standalone speaker preview | `stop_speaker_preview` started the Test speaker handler and checked the fake output object's stop call. `_test_voice_worker` created a speaker outside the shared stop path. | ComfyUI's interrupt route targets active work. The relevant design principle is connecting a stop control to the operation it represents. [ComfyUI server routes](https://docs.comfy.org/development/comfyui-server/comms_routes) | A preview can keep speaking after the user requests a stop. | Track the preview through the regular speech path, carry its cancellation signal into playback and suppress a success message after stopping. |

## Changes and regression coverage

- **Reminder acknowledgement** in [`briefing.py`](../src/yuri/briefing.py),
  [`store.py`](../src/yuri/memory/store.py) and [`session.py`](../src/yuri/voice/session.py)
  uses the occurrence captured by the briefing. The conditional database
  update preserves the new due time if the reminder changes during playback.
  `test_snoozing_during_the_briefing_keeps_the_new_alert_pending` exercises real SQLite.
- **Cloud configuration diagnostics** in [`doctor.py`](../src/yuri/doctor.py)
  reports the provider's configuration. `test_configured_cloud_chat_is_reported_without_sending_a_completion`
  verifies that no generation call is made even when the provider is configured and the machine is online.
- **Speaker preview cancellation** in [`gui.py`](../src/yuri/gui.py) and
  [`windows_speech.py`](../src/yuri/voice/windows_speech.py) tracks the preview
  and passes its cancellation event to the in-process playback job. The
  desktop smoke test and `test_speech_cancellation_reaches_the_shared_playback_job`
  cover the UI action, stopped status and cancellation propagation.

For the remaining human check, use **Connections → Voice → Test wake phrase**
and speak “Hey Yuri, show my reminders.” Then play **Test speaker** and press
Esc during playback. Windows sign-in verification requires a normal sign-out
and sign-in. The existing registration and shortcut target both passed inspection.
