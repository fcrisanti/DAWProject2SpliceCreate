#!/usr/bin/env python3
"""Simple desktop interface for exporting one or more DAWproject files."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from dawproject_exporter import ExportError, export_project
from splicex_project import SplicexTemplateError, validate_template


BatchOutcome = tuple[Path, dict[str, object] | None, str | None]


def plan_exports(
    sources: list[Path], output_directory: Path, check_existing: bool = True
) -> list[tuple[Path, Path]]:
    """Validate a batch and map each input to its own output package directory."""
    if not sources:
        raise ExportError("Add at least one .dawproject file.")
    output_directory = output_directory.expanduser().resolve()
    if output_directory.exists() and not output_directory.is_dir():
        raise ExportError(f"Export location is not a folder: {output_directory}")

    planned: list[tuple[Path, Path]] = []
    seen_sources: set[Path] = set()
    seen_targets: set[str] = set()
    for selected_source in sources:
        source = selected_source.expanduser().resolve()
        if not source.is_file():
            raise ExportError(f"Source file does not exist: {source}")
        if source.suffix.lower() != ".dawproject":
            raise ExportError(f"Not a .dawproject file: {source.name}")
        if source in seen_sources:
            continue
        seen_sources.add(source)
        destination = output_directory / source.stem
        target_key = str(destination).casefold()
        if target_key in seen_targets:
            raise ExportError(
                f"More than one selected song would use this package name: {destination.name}"
            )
        seen_targets.add(target_key)
        if check_existing and destination.exists():
            raise ExportError(
                f"Package already exists and will not be overwritten: {destination}"
            )
        planned.append((source, destination))
    return planned


def export_batch(
    plan: list[tuple[Path, Path]],
    preview: bool = False,
    native_template: Path | None = None,
    on_item: Callable[[int, int, Path, dict[str, object] | None, str | None], None]
    | None = None,
) -> list[BatchOutcome]:
    """Run each planned export and keep processing if one song fails."""
    completed: list[BatchOutcome] = []
    for index, (source, destination) in enumerate(plan, start=1):
        try:
            result = export_project(
                source,
                destination,
                dry_run=preview,
                native_template=native_template,
            )
            error = None
        except Exception as exc:
            result = None
            error = str(exc)
        completed.append((source, result, error))
        if on_item:
            on_item(index, len(plan), source, result, error)
    return completed


class ExporterApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("DAWproject to Splice Create")
        self.root.geometry("820x660")
        self.root.minsize(680, 560)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

        self.sources: list[Path] = []
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.busy = False
        self.output_directory = tk.StringVar(
            value=str(Path.home() / "Documents" / "Splice Create Exports")
        )
        self.template_file = tk.StringVar(
            value=str(
                Path.home()
                / "Documents"
                / "Splice Projects"
                / "Untitled"
                / "Untitled.splicex"
            )
        )
        self.status = tk.StringVar(value="Add one or more DAWproject files to begin.")

        self._build_ui()
        self.root.after(100, self._poll_events)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="Select one or more .dawproject songs",
            font=("", 12, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text="Each song becomes a separate package folder containing a .splicex project, MIDI, bundled audio, and a mapping guide.",
            wraplength=760,
        ).pack(anchor="w", pady=(3, 10))

        list_frame = ttk.Frame(outer)
        list_frame.pack(fill="both", expand=True)
        self.song_list = tk.Listbox(list_frame, selectmode=tk.EXTENDED, height=10)
        self.song_list.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.song_list.yview)
        scrollbar.pack(side="right", fill="y")
        self.song_list.configure(yscrollcommand=scrollbar.set)

        list_buttons = ttk.Frame(outer)
        list_buttons.pack(fill="x", pady=(8, 14))
        self.add_button = ttk.Button(list_buttons, text="Add songs…", command=self._add_songs)
        self.add_button.pack(side="left")
        self.remove_button = ttk.Button(
            list_buttons, text="Remove selected", command=self._remove_selected
        )
        self.remove_button.pack(side="left", padx=(8, 0))
        self.clear_button = ttk.Button(list_buttons, text="Clear list", command=self._clear_list)
        self.clear_button.pack(side="left", padx=(8, 0))

        ttk.Label(outer, text="Export packages into:").pack(anchor="w")
        output_frame = ttk.Frame(outer)
        output_frame.pack(fill="x", pady=(4, 12))
        self.output_entry = ttk.Entry(output_frame, textvariable=self.output_directory)
        self.output_entry.pack(side="left", fill="x", expand=True)
        self.browse_button = ttk.Button(
            output_frame, text="Browse…", command=self._choose_output
        )
        self.browse_button.pack(side="left", padx=(8, 0))

        ttk.Label(outer, text="Splice Create project template (.splicex):").pack(anchor="w")
        template_frame = ttk.Frame(outer)
        template_frame.pack(fill="x", pady=(4, 12))
        self.template_entry = ttk.Entry(template_frame, textvariable=self.template_file)
        self.template_entry.pack(side="left", fill="x", expand=True)
        self.template_button = ttk.Button(
            template_frame, text="Browse…", command=self._choose_template
        )
        self.template_button.pack(side="left", padx=(8, 0))
        ttk.Label(
            outer,
            text="The template is read-only. Installed VST3 instruments and audio effects with embedded presets are transferred directly without needing to pre-load them in the template. VST2 plugins with a matching installed VST3 counterpart are migrated best-effort.",
            wraplength=760,
        ).pack(anchor="w", pady=(0, 10))

        actions = ttk.Frame(outer)
        actions.pack(fill="x")
        self.preview_button = ttk.Button(
            actions, text="Preview selected", command=self._preview
        )
        self.preview_button.pack(side="left")
        self.export_button = ttk.Button(
            actions, text="Export selected", command=self._export
        )
        self.export_button.pack(side="left", padx=(8, 0))
        self.progress = ttk.Progressbar(actions, mode="determinate")
        self.progress.pack(side="right", fill="x", expand=True, padx=(16, 0))

        ttk.Label(outer, textvariable=self.status).pack(anchor="w", pady=(8, 4))
        self.log = tk.Text(outer, height=8, wrap="word", state="disabled")
        self.log.pack(fill="both", expand=True)

    def _add_songs(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="Choose DAWproject songs",
            filetypes=(("DAWproject files", "*.dawproject"), ("All files", "*.*")),
        )
        if not paths:
            return
        known = {path.resolve() for path in self.sources}
        for value in paths:
            source = Path(value).resolve()
            if source not in known:
                self.sources.append(source)
                self.song_list.insert(tk.END, str(source))
                known.add(source)
        self.status.set(f"{len(self.sources)} song(s) selected.")

    def _remove_selected(self) -> None:
        selected = list(self.song_list.curselection())
        for index in reversed(selected):
            self.song_list.delete(index)
            del self.sources[index]
        self.status.set(f"{len(self.sources)} song(s) selected.")

    def _clear_list(self) -> None:
        self.song_list.delete(0, tk.END)
        self.sources.clear()
        self.status.set("Song list cleared.")

    def _choose_output(self) -> None:
        initial = self.output_directory.get().strip()
        if not Path(initial).is_dir():
            initial = str(Path.home() / "Documents")
        folder = filedialog.askdirectory(
            parent=self.root,
            title="Choose export destination",
            initialdir=initial,
            mustexist=False,
        )
        if folder:
            self.output_directory.set(folder)

    def _choose_template(self) -> None:
        initial = self.template_file.get().strip()
        initial_dir = (
            str(Path(initial).parent)
            if initial
            else str(Path.home() / "Documents")
        )
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Choose a Splice Create project template",
            initialdir=initial_dir,
            filetypes=(("Splice Create projects", "*.splicex"), ("All files", "*.*")),
        )
        if selected:
            self.template_file.set(selected)

    def _preview(self) -> None:
        self._start_batch(preview=True)

    def _export(self) -> None:
        self._start_batch(preview=False)

    def _start_batch(self, preview: bool) -> None:
        output_text = self.output_directory.get().strip()
        if not output_text:
            messagebox.showerror("Choose a destination", "Select an export folder first.")
            return
        template_text = self.template_file.get().strip()
        if not template_text:
            messagebox.showerror(
                "Choose a template",
                "Select a .splicex project saved by Splice Create.",
                parent=self.root,
            )
            return
        template_path = Path(template_text)
        try:
            validate_template(template_path)
        except SplicexTemplateError as exc:
            messagebox.showerror("Invalid template", str(exc), parent=self.root)
            return
        try:
            plan = plan_exports(
                self.sources,
                Path(output_text),
                check_existing=not preview,
            )
        except ExportError as exc:
            messagebox.showerror("Cannot start", str(exc))
            return

        if not preview:
            question = (
                f"Export {len(plan)} song(s) into:\n\n{Path(output_text).expanduser()}\n\n"
                "Each song will be placed in its own new folder. Existing package folders "
                "will not be overwritten. A .splicex project will be created using the selected template."
            )
            if not messagebox.askyesno("Confirm export", question, parent=self.root):
                return

        self.busy = True
        self.progress.configure(maximum=len(plan), value=0)
        self.status.set(
            f"{'Previewing' if preview else 'Exporting'} {len(plan)} song(s)…"
        )
        self._set_controls_enabled(False)
        threading.Thread(
            target=self._run_batch,
            args=(plan, preview, template_path),
            daemon=True,
        ).start()

    def _run_batch(
        self,
        plan: list[tuple[Path, Path]],
        preview: bool,
        native_template: Path,
    ) -> None:
        def publish_item(
            index: int,
            total: int,
            source: Path,
            result: dict[str, object] | None,
            error: str | None,
        ) -> None:
            self.events.put(("item", (index, total, source, result, error, preview)))

        completed = export_batch(plan, preview, native_template, publish_item)
        self.events.put(("done", (completed, preview)))

    def _poll_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "item":
                    index, total, source, result, error, preview = payload
                    self.progress.configure(value=index)
                    if error:
                        self._append_log(f"ERROR — {source.name}: {error}")
                    elif result is not None:
                        warnings = result.get("warnings", [])
                        if isinstance(warnings, list):
                            for warning in warnings:
                                self._append_log(f"WARNING — {source.name}: {warning}")
                        if preview:
                            self._append_log(
                                f"PREVIEW — {source.name}: "
                                f"{result['note_tracks']} MIDI track(s), "
                                f"{result['note_events']} note(s), "
                                f"{result['audio_assets_to_copy']} bundled audio asset(s), "
                                f"{len(result['audio_assets_missing'])} missing/external; "
                                f"{result['native_splicex_file']} will be created."
                            )
                        else:
                            self._append_log(
                                f"EXPORTED — {source.name} → {result['output']} "
                                f"({result['audio_assets_copied']} audio asset(s) copied; "
                                f"{result['native_splicex_file']} created)."
                            )
                    self.status.set(f"{'Previewed' if preview else 'Processed'} {index} of {total}.")
                elif event == "done":
                    self._finish_batch(payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _finish_batch(self, payload: object) -> None:
        completed, preview = payload
        failures = sum(error is not None for _, _, error in completed)
        successes = len(completed) - failures
        self.busy = False
        self._set_controls_enabled(True)
        self.status.set(
            f"{'Preview complete' if preview else 'Export complete'}: "
            f"{successes} succeeded, {failures} failed."
        )
        if failures == 0:
            messagebox.showinfo(
                "Preview complete" if preview else "Export complete",
                f"{successes} song(s) {'previewed' if preview else 'exported'}.",
                parent=self.root,
            )
        elif successes:
            messagebox.showwarning(
                "Batch finished",
                f"{successes} song(s) succeeded and {failures} failed. See the log for details.",
                parent=self.root,
            )
        else:
            messagebox.showerror(
                "Batch failed",
                f"All {failures} song(s) failed. See the log for details.",
                parent=self.root,
            )

    def _append_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)
        self.log.configure(state="disabled")

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in (
            self.add_button,
            self.remove_button,
            self.clear_button,
            self.output_entry,
            self.browse_button,
            self.template_entry,
            self.template_button,
            self.preview_button,
            self.export_button,
        ):
            widget.configure(state=state)

    def _close(self) -> None:
        if self.busy:
            messagebox.showinfo(
                "Batch in progress",
                "Wait for the current batch to finish before closing.",
                parent=self.root,
            )
            return
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    ExporterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
