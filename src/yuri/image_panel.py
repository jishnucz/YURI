"""Optional image generation and the local gallery in the desktop app."""

from __future__ import annotations

import io
import os
from pathlib import Path
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser

from PIL import Image, ImageTk
from keyring.errors import KeyringError

from yuri.ai.images import (
    IMAGE_MODELS, IMAGE_SIZES, ImageGenerationError, forget_image_key, generate_image, image_key,
    list_generated_images, save_generated_image, save_image_key,
)
from yuri.config import Settings
from yuri.integrations.google import GoogleIntegrationError


_KEY_ERRORS = (GoogleIntegrationError, KeyringError, OSError)


class ImagesPanel:
    def __init__(self, tab: ttk.Frame, settings: Settings, events) -> None:
        self.settings = settings
        self.events = events
        self.generated: bytes | None = None
        self.paths: list[Path | None] = []
        self.image: Image.Image | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self._resize_job: str | None = None
        self._busy = False
        self._saving = False
        self._folder_error = ""
        try:
            self.directory = settings.image_gallery()
        except (OSError, ValueError):
            self.directory = settings.database_path.parent / "Images"
            self._folder_error = "Could not load the saved gallery folder. Using the default."

        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(1, weight=1)
        ttk.Label(tab, text="Images", style="Page.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 10))
        ttk.Button(tab, text="OpenAI settings", command=self._open_settings).grid(row=0, column=1, sticky="e")

        controls = ttk.Frame(tab, style="Panel.TFrame", padding=12)
        controls.grid(row=1, column=0, sticky="nsew", padx=(0, 10))
        controls.columnconfigure(0, weight=1)
        controls.rowconfigure(8, weight=1)
        ttk.Label(controls, text="Image prompt", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        self.prompt = tk.Text(controls, width=28, height=3, wrap="word", font=("Segoe UI", 10),
                              undo=True, background="#132238", foreground="#e2edfc", insertbackground="white",
                              highlightcolor="#75dff4", highlightbackground="#304862", highlightthickness=1,
                              padx=8, pady=6)
        self.prompt.grid(row=1, column=0, sticky="ew", pady=(4, 8))
        self.prompt.bind("<Tab>", lambda _event: self._move_focus(True))
        self.prompt.bind("<Shift-Tab>", lambda _event: self._move_focus(False))
        self.prompt.bind("<Control-Return>", lambda _event: self._generate())
        selectors = ttk.Frame(controls, style="Panel.TFrame")
        selectors.grid(row=2, column=0, sticky="ew")
        selectors.columnconfigure(0, weight=1)
        self.model = ttk.Combobox(selectors, width=20, state="readonly",
                                  values=tuple(dict.fromkeys((settings.image_model, *IMAGE_MODELS))))
        self.model.set(settings.image_model)
        self.model.grid(row=0, column=0, sticky="ew")
        self.size = ttk.Combobox(selectors, width=9, state="readonly", values=list(IMAGE_SIZES))
        self.size.current(0)
        self.size.grid(row=0, column=1, padx=(5, 0))
        self.generate_button = ttk.Button(controls, text="Generate with OpenAI", command=self._generate,
                                          style="Accent.TButton")
        self.generate_button.grid(row=3, column=0, sticky="ew", pady=(8, 3))
        ttk.Label(controls, text="Online only. Sends this prompt to OpenAI and may use API quota or incur charges.",
                  style="PanelMuted.TLabel", wraplength=245, justify="left").grid(row=4, column=0, sticky="w")
        self.status = ttk.Label(controls, style="PanelMuted.TLabel", wraplength=248, justify="left")
        self.status.grid(row=5, column=0, sticky="ew", pady=(7, 2))
        self.progress = ttk.Progressbar(controls, mode="indeterminate", length=100)
        self.progress.grid(row=6, column=0, sticky="ew")
        self.progress.grid_remove()

        title = ttk.Frame(controls, style="Panel.TFrame")
        title.grid(row=7, column=0, sticky="ew", pady=(9, 4))
        title.columnconfigure(0, weight=1)
        ttk.Label(title, text="Saved gallery", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        self.folder_button = ttk.Button(title, text="Folder…", style="Chip.TButton", command=self._choose_folder)
        self.folder_button.grid(row=0, column=1)
        gallery = ttk.Frame(controls, style="Panel.TFrame")
        gallery.grid(row=8, column=0, sticky="nsew")
        gallery.rowconfigure(0, weight=1)
        gallery.columnconfigure(0, weight=1)
        self.gallery = tk.Listbox(gallery, height=3, width=24, exportselection=False, relief="flat",
                                  background="#132238", foreground="#e2edfc", selectbackground="#235269",
                                  highlightcolor="#75dff4", highlightbackground="#304862", highlightthickness=1)
        self.gallery.grid(row=0, column=0, sticky="nsew")
        self.gallery.bind("<<ListboxSelect>>", self._select_image)
        scroll = ttk.Scrollbar(gallery, orient="vertical", command=self.gallery.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.gallery.configure(yscrollcommand=scroll.set)

        preview = ttk.Frame(tab, style="Panel.TFrame", padding=12)
        preview.grid(row=1, column=1, sticky="nsew")
        preview.columnconfigure(0, weight=1)
        preview.rowconfigure(0, weight=1)
        self.preview = ttk.Label(preview, text="Generated and saved images appear here.",
                                 style="PanelMuted.TLabel", anchor="center", justify="center")
        self.preview.grid(row=0, column=0, columnspan=2, sticky="nsew")
        preview.bind("<Configure>", self._schedule_resize)
        self.save_button = ttk.Button(preview, text="Save to gallery", command=self._save, state="disabled")
        self.save_button.grid(row=1, column=0, sticky="w", pady=(7, 0))
        ttk.Button(preview, text="Open folder", command=self._open_folder).grid(row=1, column=1, sticky="e", pady=(7, 0))
        self._refresh_gallery()
        self._key_status()

    def _move_focus(self, forward: bool) -> str:
        (self.prompt.tk_focusNext() if forward else self.prompt.tk_focusPrev()).focus_set()
        return "break"

    def _key_status(self) -> None:
        try:
            configured = bool(image_key())
        except _KEY_ERRORS:
            self.status.configure(text="Credential Manager unavailable. Set OPENAI_API_KEY to use images.")
            return
        message = "Ready to generate." if configured else "Add an API key in OpenAI settings to generate."
        self.status.configure(text=self._folder_error or message)

    def _open_settings(self) -> None:
        dialog = tk.Toplevel(self.prompt)
        dialog.title("OpenAI image settings")
        dialog.transient(self.prompt.winfo_toplevel())
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill="both", expand=True)
        form.columnconfigure(0, weight=1)
        ttk.Label(form, text="OpenAI API key").grid(row=0, column=0, sticky="w")
        key = ttk.Entry(form, show="•", width=38)
        key.grid(row=1, column=0, sticky="ew", pady=(5, 8))
        text = ("OPENAI_API_KEY is set and takes priority."
                if os.environ.get("OPENAI_API_KEY", "").strip()
                else "Saved keys are kept in Windows Credential Manager.")
        feedback = ttk.Label(form, text=text, style="Muted.TLabel", wraplength=355)
        feedback.grid(row=2, column=0, sticky="w")
        buttons = ttk.Frame(form)
        buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))

        def update(save: bool) -> None:
            try:
                if save:
                    save_image_key(key.get())
                else:
                    forget_image_key()
            except ImageGenerationError as exc:
                feedback.configure(text=str(exc))
                return
            except _KEY_ERRORS:
                feedback.configure(text="YURI could not update Windows Credential Manager.")
                return
            self._key_status()
            dialog.destroy()

        ttk.Button(buttons, text="Save key", style="Accent.TButton", command=lambda: update(True)).pack(side="left")
        ttk.Button(buttons, text="Remove saved key", command=lambda: update(False)).pack(side="left", padx=5)
        ttk.Button(buttons, text="Get a key", command=lambda: webbrowser.open(
            "https://platform.openai.com/api-keys")).pack(side="left")
        dialog.bind("<Escape>", lambda _event: (dialog.destroy(), "break")[1])
        dialog.grab_set()
        key.focus_set()

    def _generate(self) -> None:
        prompt = self.prompt.get("1.0", "end-1c").strip()
        if self._busy or self._saving:
            return
        if not prompt:
            self.status.configure(text="Describe the image you want to generate.")
            self.prompt.focus_set()
            return
        if self.generated is not None and not messagebox.askyesno(
            "Unsaved image", "Generate another image? If successful, it will replace your unsaved preview.",
            parent=self.prompt, default="no",
        ):
            return
        model, size = self.model.get(), IMAGE_SIZES[self.size.get()]
        self._busy = True
        self.generate_button.state(["disabled"])
        self.save_button.state(["disabled"])
        self.status.configure(text=f"Generating with {model}…")
        self.progress.grid()
        self.progress.start(12)

        def work() -> None:
            try:
                data = generate_image(prompt, model, size, self.settings.timeout_seconds)
            except ImageGenerationError as exc:
                self.events.put(("image_result", (None, str(exc))))
            except _KEY_ERRORS:
                self.events.put(("image_result", (None, "Could not read the OpenAI key from Credential Manager.")))
            else:
                self.events.put(("image_result", (data, "")))

        Thread(target=work, daemon=True).start()

    def finish(self, data: bytes | None, error: str) -> None:
        self._busy = False
        self.progress.stop()
        self.progress.grid_remove()
        self.generate_button.state(["!disabled"])
        self.save_button.state(["!disabled"] if self.generated is not None else ["disabled"])
        if data is None:
            self.status.configure(text=error)
            return
        try:
            with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
                self.image = image.copy()
        except (OSError, ValueError, Image.DecompressionBombError):
            self.status.configure(text="The new image could not be displayed.")
            return
        self.generated = data
        self.status.configure(text="Image ready. Save it to keep a local copy.")
        self._refresh_gallery()
        self.gallery.selection_set(0)
        self.save_button.state(["!disabled"])
        self._draw_preview()

    def _choose_folder(self) -> None:
        if self._saving:
            return
        chosen = filedialog.askdirectory(parent=self.prompt, initialdir=self.directory if self.directory.is_dir()
                                         else self.settings.database_path.parent)
        if not chosen:
            return
        try:
            path = Path(chosen)
            self.settings.set_image_gallery(path)
        except (OSError, ValueError):
            self.status.configure(text="Could not save the gallery folder preference.")
            return
        self.directory = path
        self._folder_error = ""
        self._refresh_gallery()
        self.image = None
        self.save_button.state(["disabled"])
        if self.generated is not None:
            self.gallery.selection_set(0)
            self._select_image()
        else:
            self._draw_preview()
        self.status.configure(text="Gallery folder updated.")

    def _save(self) -> None:
        if self.generated is None or self._busy or self._saving:
            return
        directory, image = self.directory, self.generated
        self._saving = True
        for button in (self.save_button, self.folder_button, self.generate_button):
            button.state(["disabled"])
        self.status.configure(text="Saving the image…")

        def work() -> None:
            try:
                saved = save_generated_image(directory, image)
            except OSError:
                saved = None
            self.events.put(("image_saved", saved))

        Thread(target=work, daemon=True).start()

    def finish_save(self, saved: Path | None) -> None:
        self._saving = False
        self.folder_button.state(["!disabled"])
        self.generate_button.state(["!disabled"])
        if saved is None:
            self.save_button.state(["!disabled"])
            self.status.configure(text="Could not save the image. Choose a writable gallery folder.")
            return
        self.generated = None
        self.save_button.state(["disabled"])
        self._refresh_gallery()
        if saved in self.paths:
            self.gallery.selection_set(self.paths.index(saved))
        self.status.configure(text=f"Saved {saved.name}")

    def _refresh_gallery(self) -> None:
        self.paths = [None] if self.generated is not None else []
        try:
            self.paths.extend(list_generated_images(self.directory))
        except OSError:
            self.status.configure(text="Could not read the gallery folder.")
        self.gallery.delete(0, "end")
        for path in self.paths:
            self.gallery.insert("end", path.name if path else "New image (unsaved)")

    def _select_image(self, _event=None) -> None:
        selected = self.gallery.curselection()
        if not selected:
            return
        path = self.paths[selected[0]]
        self.save_button.state(["disabled"] if path or self._busy or self._saving else ["!disabled"])
        try:
            source = path if path else io.BytesIO(self.generated)
            with Image.open(source, formats=["PNG"]) as image:
                self.image = image.copy()
        except (OSError, ValueError, Image.DecompressionBombError):
            self.status.configure(text="This gallery image could not be opened.")
            self.image = None
        self._draw_preview()

    def _schedule_resize(self, _event) -> None:
        if self._resize_job is not None:
            self.preview.after_cancel(self._resize_job)
        self._resize_job = self.preview.after(60, self._draw_preview)

    def _draw_preview(self) -> None:
        self._resize_job = None
        if self.image is None:
            self.preview.configure(image="", text="Generated and saved images appear here.")
            self.photo = None
            return
        preview = self.image.copy()
        preview.thumbnail((max(1, self.preview.winfo_width() - 12),
                           max(1, self.preview.winfo_height() - 12)), Image.Resampling.LANCZOS)
        self.photo = ImageTk.PhotoImage(preview, master=self.preview)
        self.preview.configure(image=self.photo, text="")

    def _open_folder(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            os.startfile(self.directory)
        except (AttributeError, OSError):
            self.status.configure(text="Could not open the gallery folder.")
