"""Interactive terminal entry point for Phase 1."""

from __future__ import annotations

import logging
import sys
import argparse
from datetime import date, datetime
from pathlib import Path
import sqlite3

from yuri.ai.ollama import OllamaError, model_installed
from yuri.assistant import Assistant
from yuri.briefing import build_daily_briefing
from yuri.config import Settings
from yuri.integrations.google import GoogleIntegrationError, GoogleServices
from yuri.integrations.quick import load_services
from yuri.memory.archive import copy_database, export_conversation
from yuri.memory.store import Memory, MemoryStore, Reminder, Task
from yuri.startup import (
    get_startup_command,
    install_desktop_shortcut,
    install_startup,
    remove_startup,
)
from yuri.voice.session import VoiceSession
from yuri.voice.listener import make_listener
from yuri.voice.windows_speech import WindowsSpeechError


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)],
    )


def _print_memories(memories: list[Memory]) -> None:
    if not memories:
        print("No saved memories.")
        return
    for memory in memories:
        print(f"[{memory.id}] {memory.content}")


def _print_tasks(tasks: list[Task]) -> None:
    if not tasks:
        print("No open tasks.")
        return
    for task in tasks:
        due_text = f" (due {task.due_on})" if task.due_on else ""
        print(f"[{task.id}] {task.title}{due_text}")


def _print_reminders(reminders: list[Reminder]) -> None:
    if not reminders:
        print("No open reminders.")
        return
    for reminder in reminders:
        local_time = datetime.fromisoformat(reminder.remind_at).astimezone()
        print(
            f"[{reminder.id}] {reminder.title} "
            f"({local_time:%Y-%m-%d %I:%M %p %Z})"
        )


def main(argv: list[str] | None = None) -> None:
    _configure_logging()
    parser = argparse.ArgumentParser(description="YURI local desktop assistant")
    voice_modes = parser.add_mutually_exclusive_group()
    voice_modes.add_argument(
        "--desktop",
        action="store_true",
        help="Open the YURI desktop interface.",
    )
    voice_modes.add_argument(
        "--voice",
        action="store_true",
        help="Enable the microphone and listen for the configured wake phrase.",
    )
    voice_modes.add_argument(
        "--push-to-talk",
        action="store_true",
        help="Enable offline speech using Enter as the push-to-talk control.",
    )
    voice_modes.add_argument(
        "--jarvis",
        action="store_true",
        help="JARVIS-style continuous voice: always listening, no wake phrase needed.",
    )
    voice_modes.add_argument(
        "--install-startup",
        action="store_true",
        help="Start YURI minimized when you sign in to Windows.",
    )
    voice_modes.add_argument(
        "--doctor",
        action="store_true",
        help="Test every part of YURI (AI, internet, mail, microphone, speech) and report.",
    )
    voice_modes.add_argument(
        "--install-shortcut",
        action="store_true",
        help="Put a YURI shortcut on the Desktop that opens the window with no console.",
    )
    voice_modes.add_argument(
        "--remove-startup",
        action="store_true",
        help="Stop YURI from starting automatically when you sign in to Windows.",
    )
    voice_modes.add_argument(
        "--startup-status",
        action="store_true",
        help="Show whether YURI is registered to start when you sign in to Windows.",
    )
    voice_modes.add_argument(
        "--connect-google",
        action="store_true",
        help="Authorize read-only Gmail and Google Calendar access in your browser.",
    )
    voice_modes.add_argument(
        "--google-status",
        action="store_true",
        help="Check whether Google authorization is stored on this Windows account.",
    )
    voice_modes.add_argument(
        "--disconnect-google",
        action="store_true",
        help="Remove YURI's Google authorization from Windows Credential Manager.",
    )
    voice_modes.add_argument("--backup-db", type=Path, metavar="FILE", help="Back up local records to a new SQLite file.")
    voice_modes.add_argument("--restore-db", type=Path, nargs=2, metavar=("BACKUP", "NEW_FILE"),
                             help="Restore a backup into a new SQLite file.")
    voice_modes.add_argument("--export-chat", type=Path, metavar="FILE", help="Export the latest chat as UTF-8 text.")
    arguments = parser.parse_args(argv)
    if arguments.backup_db or arguments.restore_db or arguments.export_chat:
        try:
            if arguments.restore_db:
                backup, destination = arguments.restore_db
                copy_database(backup, destination)
                print(f"Restored to {destination}. Set YURI_DB_PATH to that file to open it.")
            else:
                source = Settings.from_env().database_path
                if arguments.backup_db:
                    copy_database(source, arguments.backup_db)
                    print(f"Backup saved to {arguments.backup_db}.")
                else:
                    if not source.is_file():
                        raise FileNotFoundError("The YURI database was not found.")
                    store = MemoryStore(source)
                    conversation_id = store.latest_conversation_id()
                    if conversation_id is None:
                        raise ValueError("There is no saved conversation to export.")
                    export_conversation(store, conversation_id, arguments.export_chat)
                    print(f"Chat saved to {arguments.export_chat}.")
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.exit(1, f"YURI data operation failed. {exc}\n")
        return
    if arguments.desktop:
        from yuri.gui import main as desktop_main

        desktop_main()
        return
    if arguments.install_startup:
        try:
            command = install_startup()
        except (OSError, RuntimeError) as exc:
            logging.error("Could not register Windows startup: %s", exc)
            print(f"Could not register Windows startup: {exc}", file=sys.stderr)
            return
        print("YURI will start minimized when you sign in to Windows.")
        print(f"Startup command: {command}")
        return
    if arguments.doctor:
        from yuri.doctor import format_report, run_checks

        settings = Settings.from_env()
        store = MemoryStore(settings.database_path)
        print("Testing YURI... (the speech check takes a few seconds)")
        print(format_report(run_checks(settings, Assistant(settings, store))))
        return
    if arguments.install_shortcut:
        try:
            shortcut = install_desktop_shortcut()
        except (OSError, RuntimeError) as exc:
            print(f"Could not create the Desktop shortcut: {exc}", file=sys.stderr)
            return
        print(f"Desktop shortcut created: {shortcut}")
        return
    if arguments.remove_startup:
        try:
            removed = remove_startup()
        except (OSError, RuntimeError) as exc:
            logging.error("Could not remove Windows startup: %s", exc)
            print(f"Could not remove Windows startup: {exc}", file=sys.stderr)
            return
        print(
            "YURI startup registration removed."
            if removed
            else "YURI was not registered to start with Windows."
        )
        return
    if arguments.startup_status:
        try:
            command = get_startup_command()
        except (OSError, RuntimeError) as exc:
            logging.error("Could not check Windows startup: %s", exc)
            print(f"Could not check Windows startup: {exc}", file=sys.stderr)
            return
        if command:
            print("YURI is registered to start when you sign in to Windows.")
            print(f"Startup command: {command}")
        else:
            print("YURI is not registered to start with Windows.")
        return
    if arguments.connect_google or arguments.google_status or arguments.disconnect_google:
        try:
            settings = Settings.from_env()
            if arguments.connect_google:
                if settings.google_client_file is None:
                    raise GoogleIntegrationError(
                        "Set YURI_GOOGLE_CLIENT_FILE to your Google OAuth "
                        "Desktop client JSON path before connecting."
                    )
                GoogleServices.connect(settings.google_client_file)
                print(
                    "Google Gmail and Calendar connected with read-only access. "
                    "The refresh token is stored in Windows Credential Manager."
                )
            elif arguments.google_status:
                if GoogleServices.load() is None:
                    print("Google Gmail and Calendar are not connected.")
                else:
                    print(
                        "Google authorization is stored in Windows Credential "
                        "Manager. YURI can read Gmail and Calendar."
                    )
            elif GoogleServices.disconnect():
                print("Google authorization removed from Windows Credential Manager.")
            else:
                print("No Google authorization was stored for YURI.")
        except (GoogleIntegrationError, OSError, ValueError) as exc:
            logging.error("Google integration command failed: %s", exc)
            print(f"Google integration command failed: {exc}", file=sys.stderr)
        return
    try:
        settings = Settings.from_env()
        store = MemoryStore(settings.database_path)
        assistant = Assistant(settings, store)
    except (OSError, ValueError) as exc:
        logging.error("%s", exc)
        print(f"YURI could not start: {exc}", file=sys.stderr)
        return

    voice_mode = arguments.voice or arguments.push_to_talk or arguments.jarvis
    try:
        if not settings.hermes_enabled():
            available_models = assistant.client.list_models()
            if not model_installed(settings.model, available_models):
                available = ", ".join(available_models) or "none"
                raise OllamaError(
                    f"Configured model '{settings.model}' is not available in local "
                    f"Ollama. Installed models: {available}. Set YURI_MODEL to choose one."
                )
    except OllamaError as exc:
        logging.warning("Local chat is unavailable: %s", exc)
        print(f"Local chat is unavailable. Built-in commands and saved information still work. {exc}")

    conversation_id = store.latest_conversation_id()
    if conversation_id is None:
        conversation_id = store.create_conversation()

    if voice_mode:
        speech = None
        try:
            google_services = None
            google_error = None
            try:
                google_services = load_services()
            except GoogleIntegrationError as exc:
                google_error = str(exc)
                logging.warning("Google integration unavailable: %s", exc)
            speech = make_listener(settings, on_status=print)
            voice_session = VoiceSession(
                assistant,
                speech,
                settings.wake_phrase,
                on_status=print,
                on_response=lambda response: print(f"YURI: {response}"),
                startup_briefing=build_daily_briefing(
                    store, google_services=google_services, google_error=google_error
                ),
                continuous=arguments.jarvis,
            )
            if arguments.jarvis:
                voice_session.run_continuous(conversation_id)
            elif arguments.voice:
                voice_session.run_wake_word(conversation_id)
            else:
                voice_session.run_push_to_talk(conversation_id)
        except KeyboardInterrupt:
            print("\nVoice mode stopped.")
        except (WindowsSpeechError, OllamaError, OSError, ValueError) as exc:
            logging.error("Voice mode stopped: %s", exc)
            print(f"Voice mode stopped: {exc}", file=sys.stderr)
        finally:
            getattr(speech, "close", lambda: None)()
        return

    backend = f"Hermes Agent · {settings.hermes_model}" if settings.hermes_enabled() else settings.model
    print(f"YURI is ready (local model: {backend}). Type /help for commands.")
    while True:
        try:
            user_text = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye.")
            return
        if not user_text:
            continue
        if user_text == "/quit":
            print("Goodbye.")
            return
        if user_text == "/help":
            print(
                "/remember <note>  Save an explicit long-term memory\n"
                "/memories         List saved memories\n"
                "/search <text>    Search saved memories\n"
                "/edit <id> <note> Update a saved memory\n"
                "/forget <id>      Review and confirm memory deletion\n"
                "/tasks [all]      List open tasks, or all tasks\n"
                "/task add [date] <title>  Add a task (date: YYYY-MM-DD)\n"
                "/task done <id>   Complete a task\n"
                "/reminders [all]  List open reminders, or all reminders\n"
                "/reminder add <date> <time> <title>  Add a local reminder\n"
                "/reminder done <id>  Complete a reminder\n"
                "/new              Start a new conversation\n"
                "/quit             Exit YURI"
            )
            continue
        if user_text == "/tasks" or user_text == "/tasks all":
            _print_tasks(store.list_tasks(include_completed=user_text.endswith(" all")))
            continue
        if user_text.startswith("/task "):
            parts = user_text.split(maxsplit=2)
            if len(parts) < 3:
                print("Use /task add [YYYY-MM-DD] <title> or /task done <ID>.")
                continue
            if parts[1] == "add":
                task_text = parts[2]
                first_word, separator, remainder = task_text.partition(" ")
                if (
                    len(first_word) == 10
                    and first_word[4] == "-"
                    and first_word[7] == "-"
                ):
                    try:
                        due_on = date.fromisoformat(first_word).isoformat()
                    except ValueError:
                        print("Task due date must be a valid YYYY-MM-DD date.")
                        continue
                    title = remainder.strip() if separator else ""
                else:
                    due_on = None
                    title = task_text
                if not title:
                    print("Use /task add [YYYY-MM-DD] <title>.")
                    continue
                try:
                    task_id = store.create_task(title, due_on)
                except ValueError as exc:
                    print(exc)
                    continue
                print(f"Added task [{task_id}]: {title}")
                continue
            if parts[1] == "done":
                try:
                    task_id = int(parts[2])
                except ValueError:
                    print("Use /task done followed by a task ID.")
                    continue
                if store.complete_task(task_id):
                    print(f"Completed task [{task_id}].")
                else:
                    print(f"No open task with ID {task_id}.")
                continue
            print("Use /task add [YYYY-MM-DD] <title> or /task done <ID>.")
            continue
        if user_text == "/reminders" or user_text == "/reminders all":
            _print_reminders(
                store.list_reminders(include_completed=user_text.endswith(" all"))
            )
            continue
        if user_text.startswith("/reminder "):
            parts = user_text.split(maxsplit=4)
            if len(parts) < 3:
                print(
                    "Use /reminder add <YYYY-MM-DD> <HH:MM> <title> "
                    "or /reminder done <ID>."
                )
                continue
            if parts[1] == "add":
                if len(parts) != 5:
                    print("Use /reminder add <YYYY-MM-DD> <HH:MM> <title>.")
                    continue
                try:
                    remind_at = datetime.fromisoformat(
                        f"{parts[2]}T{parts[3]}"
                    ).astimezone()
                    reminder_id = store.create_reminder(parts[4], remind_at)
                except ValueError as exc:
                    print(f"Invalid reminder date/time: {exc}")
                    continue
                print(f"Added reminder [{reminder_id}]: {parts[4]}")
                continue
            if parts[1] == "done":
                try:
                    reminder_id = int(parts[2])
                except ValueError:
                    print("Use /reminder done followed by a reminder ID.")
                    continue
                if store.complete_reminder(reminder_id):
                    print(f"Completed reminder [{reminder_id}].")
                else:
                    print(f"No open reminder with ID {reminder_id}.")
                continue
            print("Use /reminder add <YYYY-MM-DD> <HH:MM> <title> or /reminder done <ID>.")
            continue
        if user_text == "/new":
            conversation_id = store.create_conversation()
            print("Started a new conversation.")
            continue
        if user_text == "/memories":
            _print_memories(store.list_memories())
            continue
        if user_text.startswith("/remember "):
            try:
                memory_id = store.remember(user_text[len("/remember ") :])
                print(f"Saved memory [{memory_id}].")
            except ValueError as exc:
                print(exc)
            continue
        if user_text.startswith("/search "):
            _print_memories(store.search_memories(user_text[len("/search ") :]))
            continue
        if user_text.startswith("/edit "):
            parts = user_text.split(maxsplit=2)
            if len(parts) != 3:
                print("Use /edit <memory ID> <replacement note>.")
                continue
            try:
                memory_id = int(parts[1])
                updated = store.update_memory(memory_id, parts[2])
            except ValueError as exc:
                print(exc)
                continue
            if updated:
                print(f"Updated memory [{memory_id}].")
            else:
                print(f"No memory with ID {memory_id}.")
            continue
        if user_text.startswith("/forget "):
            raw_id = user_text[len("/forget ") :].strip()
            try:
                memory_id = int(raw_id)
            except ValueError:
                print("Use /forget followed by a memory ID, such as /forget 3.")
                continue
            memory = next(
                (item for item in store.list_memories() if item.id == memory_id),
                None,
            )
            if memory is None:
                print(f"No memory with ID {memory_id}.")
                continue
            print(f"Memory [{memory.id}]: {memory.content}")
            confirmation = input("Delete this memory? Type 'yes' to confirm: ").strip()
            if confirmation == "yes" and store.delete_memory(memory_id):
                print("Memory deleted.")
            else:
                print("Deletion cancelled.")
            continue

        print("\nYURI: ", end="", flush=True)
        try:
            for chunk in assistant.stream_reply(conversation_id, user_text):
                print(chunk, end="", flush=True)
            print()
        except (OllamaError, OSError, ValueError) as exc:
            print(f"\nYURI could not answer: {exc}")


if __name__ == "__main__":
    main()
