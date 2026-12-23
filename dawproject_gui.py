#!/usr/bin/env python3
"""Simple desktop interface for exporting one or more DAWproject files."""

from __future__ import annotations

__version__ = "1.0.1"

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from dawproject_exporter import ExportError, export_project


BatchOutcome = tuple[Path, dict[str, object] | None, str | None]


def open_directory(path: Path) -> Path:
    """Open an existing folder in the system file manager."""
    target = path.expanduser().resolve()
    if not target.is_dir():
        raise ExportError(f"Folder does not exist yet: {target}")
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return target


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
    generate_splicex: bool = True,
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
                generate_splicex=generate_splicex,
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
        self.root.geometry("820x600")
        self.root.minsize(680, 500)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

        self.sources: list[Path] = []
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.busy = False
        self.output_directory = tk.StringVar(
            value=str(Path.home() / "Documents" / "Splice Create Exports")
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
        output_frame.pack(fill="x", pady=(4, 8))
        self.output_entry = ttk.Entry(output_frame, textvariable=self.output_directory)
        self.output_entry.pack(side="left", fill="x", expand=True)
        self.browse_button = ttk.Button(
            output_frame, text="Browse…", command=self._choose_output
        )
        self.browse_button.pack(side="left", padx=(8, 0))
        self.open_folder_button = ttk.Button(
            output_frame, text="Open folder", command=self._open_output_folder
        )
        self.open_folder_button.pack(side="left", padx=(8, 0))

        ttk.Label(
            outer,
            text=(
                "Installed VST3 instruments and audio effects with embedded presets, "
                "track volume/pan, and channel/VST automation are transferred directly "
                "into the generated .splicex project (VST2 plugins with a matching "
                "installed VST3 counterpart are migrated best-effort). If a companion "
                "Studio One .song file sits beside the .dawproject, muted tracks, "
                "clips, MIDI notes, and disabled automation lanes are imported automatically."
            ),
            wraplength=760,
        ).pack(anchor="w", pady=(0, 12))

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

    def _open_output_folder(self) -> None:
        output_text = self.output_directory.get().strip()
        if not output_text:
            messagebox.showerror(
                "Choose a destination",
                "Select an export folder first.",
                parent=self.root,
            )
            return
        try:
            open_directory(Path(output_text))
        except (ExportError, OSError) as exc:
            messagebox.showerror("Cannot open folder", str(exc), parent=self.root)

    def _preview(self) -> None:
        self._start_batch(preview=True)

    def _export(self) -> None:
        self._start_batch(preview=False)

    def _start_batch(self, preview: bool) -> None:
        output_text = self.output_directory.get().strip()
        if not output_text:
            messagebox.showerror("Choose a destination", "Select an export folder first.")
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
                "will not be overwritten. A .splicex project will be created for each song."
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
            args=(plan, preview),
            daemon=True,
        ).start()

    def _run_batch(
        self,
        plan: list[tuple[Path, Path]],
        preview: bool,
    ) -> None:
        def publish_item(
            index: int,
            total: int,
            source: Path,
            result: dict[str, object] | None,
            error: str | None,
        ) -> None:
            self.events.put(("item", (index, total, source, result, error, preview)))

        completed = export_batch(plan, preview, None, publish_item)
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
                        mute_detail = self._format_mute_detail(result)
                        auto_detail = self._format_automation_detail(result, preview)
                        if preview:
                            self._append_log(
                                f"PREVIEW — {source.name}: "
                                f"{result['note_tracks']} MIDI track(s), "
                                f"{result['note_events']} note(s), "
                                f"{result['audio_assets_to_copy']} bundled audio asset(s), "
                                f"{len(result['audio_assets_missing'])} missing/external"
                                f"{mute_detail}{auto_detail}; "
                                f"{result['native_splicex_file']} will be created."
                            )
                        else:
                            self._append_log(
                                f"EXPORTED — {source.name} → {result['output']} "
                                f"({result['audio_assets_copied']} audio asset(s) copied"
                                f"{mute_detail}{auto_detail}; "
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

    @staticmethod
    def _format_mute_detail(result: dict[str, object]) -> str:
        summary = result.get("mute_summary")
        if not isinstance(summary, dict):
            return ""
        tracks = int(summary.get("muted_tracks", 0) or 0)
        clips = int(summary.get("muted_clips", 0) or 0)
        notes = int(summary.get("muted_notes", 0) or 0)
        song_name = result.get("studio_one_song")
        if not (tracks or clips or notes):
            return ""
        parts = []
        if tracks:
            parts.append(f"{tracks} muted track(s)")
        if clips:
            parts.append(f"{clips} muted clip(s)")
        if notes:
            parts.append(f"{notes} muted note(s)")
        source_suffix = f" via {song_name}" if song_name else ""
        return f", {', '.join(parts)}{source_suffix}"

    @staticmethod
    def _format_automation_detail(
        result: dict[str, object], preview: bool
    ) -> str:
        summary = result.get("automation_summary")
        if not isinstance(summary, dict):
            return ""
        lanes = int(
            (
                summary.get("automation_lanes")
                if preview
                else summary.get(
                    "splicex_automation_lanes", summary.get("automation_lanes")
                )
            )
            or 0
        )
        points = int(
            (
                summary.get("automation_points")
                if preview
                else summary.get(
                    "splicex_automation_points", summary.get("automation_points")
                )
            )
            or 0
        )
        if not lanes:
            return ""
        return f", {lanes} automation lane(s) ({points} pt(s))"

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
