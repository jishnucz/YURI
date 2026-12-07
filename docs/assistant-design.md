# How YURI learns from open-source assistants

This walkthrough follows three concrete questions. How can you tell whether
YURI missed the microphone input or just the wake phrase? How does a spoken
sentence turn into a predictable local action? What keeps a repeating reminder
on schedule after a snooze or a shutdown?

## 1. Follow the audio from microphone to reply

Home Assistant Assist runs wake detection, speech-to-text, intent handling,
and speech synthesis as separate stages. In its default pipeline, audio
chunks enter a bounded buffer during wake detection. The pipeline forwards
both buffered audio and audio still queued by the wake detector to
speech-to-text. The detector finishes after a person has spoken the wake
word, so that queued audio can already contain the beginning of the command.
The pipeline then emits a structured wake-detection event separately from the
audio. Read `_DefaultPipelineProcessor`'s wake-detection code and follow
`stt_audio_buffer`, `result.queued_audio`, and the wake-end event. [Assist pipeline documentation](https://contributors.home-assistant.io/core/internals/assist-pipelines/) · [Home Assistant source at `9554a52`](https://github.com/home-assistant/core/blob/9554a522fadbe430b0e3bea430cf71b7ec8f7efd/homeassistant/components/assist_pipeline/default_pipeline.py#L306-L380)

YURI uses Whisper to transcribe a short utterance and then looks for the wake
phrase at the front of that transcript. Its microphone first reads the
device's native Windows sample rate. The capture code reassembles 30 ms
frames, keeps roughly one second before the activity trigger, and resamples
the captured utterance for Whisper. That earlier audio can contain a quieter
wake phrase even when the rest of the command is louder. [Microphone frames](../src/yuri/voice/microphone.py) · [Whisper capture and wake check](../src/yuri/voice/whisper_listener.py)

```mermaid
flowchart LR
    mic[Windows microphone] --> capture[Native audio capture]
    capture --> stt[Local speech recognition]
    stt --> wake[Check the wake phrase]
    wake -->|Test wake phrase| preview[Show the result in Connections]
    wake -->|Normal voice mode| dispatch[Dispatch the command]
    dispatch --> reply[Chat and spoken reply]
```

The **Test wake phrase** button uses the same microphone handoff and
recognizer as a normal turn. It displays a separate result for a match, an
unmatched transcript, or an attempt with no transcript. If Whisper hears a
command in the same breath, the preview displays it. Windows Speech uses a
wake grammar and listens for the command in a separate step. The preview
returns to the settings pane before dispatch, so a phrase such as
“Hey Yuri, complete reminder one” makes no change during a test. [Desktop handoff and preview](../src/yuri/gui.py) · [Wake result type](../src/yuri/voice/recognition.py)

Three related designs illuminate different tradeoffs:

| Project | What the inspected code does | What YURI uses |
| --- | --- | --- |
| Home Assistant Assist | Buffers audio across a delayed wake decision and exposes stage results. | A separate wake-phrase diagnostic and a buffered input path. |
| openWakeWord | Converts audio to shared features, scores a keyword model on successive windows, and can gate scores by voice activity or consecutive detections. | Activity across multiple frames helps reject short clicks. Whisper continues to handle the configurable wake phrase without shipping a bundled keyword model. |
| Leon | Initializes a provider-specific speech parser, returns a transcript event, and clears temporary audio after acknowledgement. | Local transcription and command execution have separate entry points. Diagnostic transcripts stay in the settings pane. |

[openWakeWord scoring source at `368c037`](https://github.com/dscripka/openWakeWord/blob/368c03716d1e/openwakeword/model.py#L232-L385) · [Leon ASR provider at `1ad2149`](https://github.com/leon-ai/leon/blob/1ad2149b6cd9/server/src/core/asr/asr-provider.ts#L91-L139)

## 2. Parse the sentence before changing state

The Home Assistant intents repository defines slots separately from the
different sentences that can supply them. A slot is a value such as an item
name, duration, or room. Grouping phrases by required slots makes it possible
to distinguish a complete request from a statement that sounds similar.
Hassil takes a sentence and returns the matched intent and values.
[Slot combinations at `e8207f2`](https://github.com/OHF-Voice/intents/blob/e8207f24c734314b013568b159aec137a56377d7/docs/slot_combinations.md) · [Hassil recognizer at `6328b44`](https://github.com/OHF-Voice/hassil/blob/6328b4449416/hassil/recognize.py)

In an isolated Python environment, Hassil 3.13.1 recognized an independently
written reminder grammar with a free-text title, a small set of recurrence
patterns, and an hour range. The actual results separated phrasing from
validation:

| Input | Result |
| --- | --- |
| Remind me to stretch every weekday at nine AM | Intent matched. Title `stretch`, pattern `weekday`, hour `9`. |
| Remind me to review every Monday at 6 PM | Intent matched. Title `review`, pattern `monday`, hour `6`. |
| Remind me to stretch every month at nine AM | No match. This experiment’s grammar has no monthly pattern. |
| Remind me to stretch every weekday at eighteen AM | No match. The twelve-hour field is out of range. |

To reproduce the parsing experiment in an environment with Hassil 3.13.1:

```python
from hassil import Intents, recognize

grammar = Intents.from_dict({
    "language": "en",
    "lists": {
        "title": {"wildcard": True},
        "cadence": {"values": ["weekday", "Monday"]},
        "hour": {"range": {"from": 1, "to": 12}},
    },
    "intents": {
        "RepeatReminder": {
            "data": [{"sentences": ["remind me to {title} every {cadence} at {hour} (AM|PM)"]}],
        },
    },
})

result = recognize("remind me to stretch every weekday at nine AM", grammar)
assert result is not None
assert result.entities["title"].value == "stretch"
assert result.entities["hour"].value == 9
```

YURI implements these boundaries in its existing local parser. It converts
the hour and meridiem before it opens a write transaction. An invalid time
such as `25:00`, or a snooze with no positive duration, produces a message
and leaves the reminders alone. A stable numeric reminder ID determines
which row to snooze, so similarly named reminders stay independent. Typed
and spoken commands enter this same path, ahead of the chat model.
[YURI work commands](../src/yuri/work_commands.py) · [Assistant routing](../src/yuri/assistant.py)

## 3. Keep the rule separate from the next alert

Vikunja offers multiple repeat policies. Its default policy advances using
the existing task dates, while the from-completion policy uses one captured
current time and preserves the relative offsets of the associated reminders.
Read `setTaskDatesDefault`, `setTaskDatesFromCurrentDateRepeat`, and
`updateDone` together. The helpers calculate the next dates. The caller
decides when a task completion should trigger that calculation. [Vikunja task model at `d8f9e6f`](https://github.com/go-vikunja/vikunja/blob/d8f9e6fe1f77eed0aeda9ed0c422b0d9309f1299/pkg/models/tasks.go#L1982-L2160)

YURI needs a calendar rule for a different workflow. A weekday reminder at
09:00 should alert on Monday at 09:00 even if you snoozed Friday's alert to
09:15. Its SQLite storage keeps two separate values:

- `reminders.remind_at` is the next UTC timestamp eligible for an alert.
- `reminder_schedules` is an optional row for the same reminder ID. It stores
  the repeat pattern and local clock time.

Snooze changes the first value, and the poller recomputes that value from
the rule when it delivers the delayed alert. If the app has been closed for
several days, it returns the outstanding reminder once and calculates the
next future occurrence from the current time. A missing local wall-clock
time during a daylight-saving transition is skipped. Existing one-shot
reminders retain their IDs and data in the original table. [Calendar rules](../src/yuri/reminder_schedule.py) · [Storage and atomic claiming](../src/yuri/memory/store.py)

Each poller reads eligible reminders and then updates each row only if its
timestamp and pending state still match what it read. That condition prevents
two processes from both announcing the same occurrence and prevents an old
read from undoing a newer snooze. The poller commits before returning the
alert to Windows or the terminal. A process exit between the commit and
display can therefore lose that one alert. The next recurrence is already
scheduled. Completing a repeating reminder stops its future alerts.

For example, on a Friday morning create “remind me to stretch every weekday
at 9 AM.” After that alert, use “show my reminders” to find its ID:

| Event | Effective next alert | Saved rule |
| --- | --- | --- |
| Friday 09:00 alert | Monday 09:00 | Weekdays at 09:00 |
| Snooze at Friday 09:00 for ten minutes | Friday 09:10 | Weekdays at 09:00 |
| Friday 09:10 alert | Monday 09:00 | Weekdays at 09:00 |

## Retest the boundaries

Run the project tests from the checkout:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests include a pre-upgrade database, two SQLite pollers forced to read
the same due rows concurrently, a simulated skipped wall-clock hour,
weekday and weekly transitions, snooze across an app restart, and a Windows
desktop wake preview that hears an action without executing it. For a
physical mic check, open **Connections → Voice**, run **Test microphone**,
then **Test wake phrase** and compare the two results using your own voice.
The automated tests isolate audio hardware where appropriate. A separate
Windows run used the installed Whisper recognizer on synthesized PCM to
verify that wake detection returns a transcript and a command preview. The
referenced packages and their models are independent research artifacts.
