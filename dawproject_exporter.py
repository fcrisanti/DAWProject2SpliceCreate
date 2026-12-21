#!/usr/bin/env python3
"""Export DAWproject note clips and bundled audio into a Splice Create handoff package."""

from __future__ import annotations

__version__ = "1.0.0"

import argparse
import base64
import json
import math
import os
import re
import shutil
import struct
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any


TICKS_PER_BEAT = 960
MAX_ARCHIVE_ENTRIES = 50_000
MAX_UNCOMPRESSED_BYTES = 4 * 1024**3
MAX_PROJECT_XML_BYTES = 50 * 1024**2
MAX_VST3_PRESET_BYTES = 64 * 1024**2
MAX_VST3_STATE_BYTES = 256 * 1024**2


class ExportError(Exception):
    """Raised when a DAWproject cannot be safely or reliably exported."""


@dataclass
class AudioReference:
    path: str
    external: bool
    duration_seconds: float | None = None
    sample_rate: int | None = None
    channels: int | None = None


@dataclass
class PluginDevice:
    plugin_type: str
    plugin_id: str
    name: str
    vendor: str
    role: str
    enabled: bool = True
    component_state: bytes | None = None
    controller_state: bytes | None = None
    preset_path: str | None = None


@dataclass
class Clip:
    name: str
    start_beat: float
    duration_beats: float | None
    play_start_beats: float
    notes: list[tuple[float, float, int, int]] = field(default_factory=list)
    audio_paths: list[AudioReference] = field(default_factory=list)


@dataclass
class Track:
    track_id: str
    name: str
    content_type: str
    clips: list[Clip] = field(default_factory=list)
    midi_path: str | None = None
    devices: list[PluginDevice] = field(default_factory=list)


@dataclass
class Project:
    source_name: str
    source_path: Path
    tempo_bpm: float
    numerator: int
    denominator: int
    tracks: list[Track]
    archive_members: set[str]
    warnings: list[str] = field(default_factory=list)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element if _local_name(child.tag) == name), None)


def _find_descendants(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element.iter() if _local_name(child.tag) == name]


def _float_attr(element: ET.Element, name: str, default: float | None = None) -> float:
    raw = element.get(name)
    if raw is None:
        if default is None:
            raise ExportError(f"Missing required {name!r} value in project.xml.")
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ExportError(f"Invalid numeric value for {name!r}: {raw!r}.") from exc
    if not math.isfinite(value):
        raise ExportError(f"Non-finite numeric value for {name!r}.")
    return value


def _archive_path(name: str) -> PurePosixPath:
    if not name or "\\" in name or name.startswith("/"):
        raise ExportError(f"Unsafe archive path: {name!r}.")
    path = PurePosixPath(name)
    if not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise ExportError(f"Unsafe archive path: {name!r}.")
    if ":" in path.parts[0]:
        raise ExportError(f"Unsafe archive path: {name!r}.")
    return path


def _validate_archive(archive: zipfile.ZipFile) -> tuple[set[str], zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise ExportError(f"Archive has too many entries ({len(infos)}).")
    if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_BYTES:
        raise ExportError("Archive exceeds the 4 GiB uncompressed-size safety limit.")

    names: set[str] = set()
    for info in infos:
        path = _archive_path(info.filename.rstrip("/"))
        if info.filename in names:
            raise ExportError(f"Archive contains duplicate entry {info.filename!r}.")
        names.add(info.filename)
        if info.flag_bits & 0x1:
            raise ExportError(f"Encrypted archive entry is not supported: {info.filename!r}.")
        mode = info.external_attr >> 16
        if mode and (mode & 0o170000) == 0o120000:
            raise ExportError(f"Symbolic links are not supported in the archive: {info.filename!r}.")
        if path.is_absolute():
            raise ExportError(f"Unsafe archive path: {info.filename!r}.")

    project_xml = archive.getinfo("project.xml") if "project.xml" in names else None
    if project_xml is None:
        raise ExportError("Archive does not contain project.xml at its root.")
    if project_xml.file_size > MAX_PROJECT_XML_BYTES:
        raise ExportError("project.xml exceeds the 50 MiB safety limit.")
    return names, project_xml


def _to_beats(value: float, unit: str, tempo_bpm: float) -> float:
    normalized = unit.strip().lower()
    if normalized in ("beat", "beats"):
        return value
    if normalized in ("second", "seconds", "s"):
        return value * tempo_bpm / 60.0
    raise ExportError(f"Unsupported DAWproject time unit {unit!r}.")


def _validate_vst3_chunk(data: bytes, path: str) -> bytes:
    if len(data) > MAX_VST3_STATE_BYTES:
        raise ExportError(f"VST3 preset state exceeds the size limit: {path!r}.")
    return data


def _vst3_preset_chunks(data: bytes, path: str) -> tuple[str, bytes, bytes | None]:
    if len(data) < 48 or data[:4] != b"VST3":
        raise ExportError(f"Plugin state is not a VST3 preset: {path!r}.")
    plugin_id = data[8:40].decode("ascii", errors="replace").upper()
    list_offset = struct.unpack_from("<Q", data, 40)[0]
    if list_offset + 8 > len(data) or data[list_offset : list_offset + 4] != b"List":
        raise ExportError(f"Invalid VST3 preset chunk list in {path!r}.")
    chunk_count = struct.unpack_from("<I", data, list_offset + 4)[0]
    if chunk_count > 100 or list_offset + 8 + chunk_count * 20 > len(data):
        raise ExportError(f"Invalid VST3 preset chunk count in {path!r}.")

    chunks: dict[str, bytes] = {}
    offset = list_offset + 8
    for _ in range(chunk_count):
        chunk_id = data[offset : offset + 4].decode("ascii", errors="replace")
        chunk_offset, chunk_size = struct.unpack_from("<QQ", data, offset + 4)
        offset += 20
        if chunk_offset < 48 or chunk_offset + chunk_size > list_offset:
            if chunk_size:
                raise ExportError(f"Invalid VST3 preset chunk range in {path!r}.")
            chunks[chunk_id] = b""
            continue
        chunks[chunk_id] = data[chunk_offset : chunk_offset + chunk_size]
    if "Comp" not in chunks:
        raise ExportError(f"VST3 preset has no component state: {path!r}.")
    component = _validate_vst3_chunk(chunks["Comp"], path)
    controller = (
        _validate_vst3_chunk(chunks["Cont"], path)
        if chunks.get("Cont")
        else None
    )
    return plugin_id, component, controller


def _parse_project(source: Path) -> Project:
    try:
        with zipfile.ZipFile(source) as archive:
            members, project_info = _validate_archive(archive)
            xml_bytes = archive.read(project_info)
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise ExportError(f"Could not read DAWproject archive: {exc}") from exc

    lowered = xml_bytes.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise ExportError("DTD and entity declarations are not supported in project.xml.")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ExportError(f"Invalid project.xml: {exc}") from exc

    transport = _find_child(root, "Transport")
    warnings: list[str] = []
    tempo_bpm = 120.0
    numerator, denominator = 4, 4
    if transport is not None:
        tempo = _find_child(transport, "Tempo")
        if tempo is not None:
            tempo_bpm = _float_attr(tempo, "value", tempo_bpm)
        else:
            warnings.append("Tempo is absent; the MIDI files use 120 BPM.")
        signature = _find_child(transport, "TimeSignature")
        if signature is not None:
            try:
                numerator = int(signature.get("numerator", str(numerator)))
                denominator = int(signature.get("denominator", str(denominator)))
            except ValueError as exc:
                raise ExportError("Invalid time signature in project.xml.") from exc
        else:
            warnings.append("Time signature is absent; the MIDI files use 4/4.")
    else:
        warnings.append("Transport is absent; the MIDI files use 120 BPM and 4/4.")
    if tempo_bpm <= 0 or numerator <= 0 or denominator <= 0:
        raise ExportError("Tempo and time-signature values must be positive.")
    if denominator & (denominator - 1):
        raise ExportError("MIDI time-signature denominator must be a power of two.")

    structure = _find_child(root, "Structure")
    arrangement = _find_child(root, "Arrangement")
    if structure is None or arrangement is None:
        raise ExportError("project.xml must contain Structure and Arrangement elements.")

    structure_tracks = {
        track.get("id", ""): track
        for track in structure
        if _local_name(track.tag) == "Track" and track.get("id")
    }
    arrangement_lanes = _find_child(arrangement, "Lanes")
    if arrangement_lanes is None:
        raise ExportError("Arrangement does not contain Lanes.")
    timeline_unit = arrangement_lanes.get("timeUnit", "beats")

    tracks: list[Track] = []
    for lane in _find_descendants(arrangement_lanes, "Lanes"):
        track_id = lane.get("track")
        source_track = structure_tracks.get(track_id or "")
        if not track_id or source_track is None:
            continue
        track = Track(
            track_id=track_id,
            name=source_track.get("name", f"Track {track_id}"),
            content_type=source_track.get("contentType", "unknown"),
        )
        for plugin_element in source_track.iter():
            plugin_element_name = _local_name(plugin_element.tag).lower()
            if plugin_element_name not in ("vst3plugin", "vst2plugin"):
                continue
            plugin_type = "vst3" if plugin_element_name == "vst3plugin" else "vst2"
            plugin = PluginDevice(
                plugin_type=plugin_type,
                plugin_id=plugin_element.get("deviceID", ""),
                name=plugin_element.get("deviceName", "Unknown plugin"),
                vendor=plugin_element.get("deviceVendor", ""),
                role=plugin_element.get("deviceRole", ""),
                enabled=next(
                    (
                        element.get("value", "true").lower() not in ("false", "0")
                        for element in plugin_element
                        if _local_name(element.tag).lower() == "enabled"
                    ),
                    True,
                ),
            )
            state_element = next(
                (
                    element
                    for element in plugin_element
                    if _local_name(element.tag).lower() == "state"
                ),
                None,
            )
            if state_element is not None:
                state_path = state_element.get("path", "")
                is_external = state_element.get("external", "false").lower() in (
                    "true",
                    "1",
                )
                if is_external:
                    warnings.append(
                        f"{plugin_type.upper()} preset for {plugin.name!r} on track "
                        f"{track.name!r} is external and was not included."
                    )
                else:
                    try:
                        safe_state_path = _archive_path(state_path)
                        if state_path not in members:
                            raise ExportError(
                                f"{plugin_type.upper()} preset asset is missing: {state_path!r}."
                            )
                        with zipfile.ZipFile(source) as archive:
                            state_info = archive.getinfo(state_path)
                            if state_info.file_size > MAX_VST3_PRESET_BYTES:
                                raise ExportError(
                                    f"{plugin_type.upper()} preset exceeds the 64 MiB limit: {state_path!r}."
                                )
                            preset_data = archive.read(state_info)
                        if plugin_type == "vst3":
                            preset_plugin_id, component, controller = _vst3_preset_chunks(
                                preset_data, safe_state_path.as_posix()
                            )
                            if plugin.plugin_id and preset_plugin_id != plugin.plugin_id.upper():
                                raise ExportError(
                                    f"VST3 preset ID does not match plugin {plugin.name!r}."
                                )
                            plugin.component_state = component
                            plugin.controller_state = controller
                        else:
                            if len(preset_data) < 20 or preset_data[:4] != b"CcnK":
                                raise ExportError(
                                    f"Plugin state is not a VST2 FXB/FXP bank or preset: {safe_state_path.as_posix()!r}."
                                )
                            if not plugin.plugin_id:
                                plugin.plugin_id = str(
                                    struct.unpack_from(">I", preset_data, 16)[0]
                                )
                            plugin.component_state = preset_data
                        plugin.preset_path = safe_state_path.as_posix()
                    except (ExportError, KeyError) as exc:
                        warnings.append(
                            f"{plugin_type.upper()} preset for {plugin.name!r} on track "
                            f"{track.name!r} could not be converted: {exc}"
                        )
            elif plugin_type != "vst3":
                warnings.append(
                    f"{plugin_type.upper()} plugin {plugin.name!r} on track "
                    f"{track.name!r} has no embedded preset state and was not loaded."
                )
            track.devices.append(plugin)
        seen_clips: set[int] = set()
        for clip_element in _find_descendants(lane, "Clip"):
            if id(clip_element) in seen_clips:
                continue
            seen_clips.add(id(clip_element))
            content_unit = clip_element.get("contentTimeUnit", "beats")
            clip_start = _to_beats(
                _float_attr(clip_element, "time", 0.0), timeline_unit, tempo_bpm
            )
            clip_duration_raw = clip_element.get("duration")
            clip_duration = (
                _to_beats(_float_attr(clip_element, "duration"), timeline_unit, tempo_bpm)
                if clip_duration_raw is not None
                else None
            )
            play_start = _to_beats(
                _float_attr(clip_element, "playStart", 0.0), content_unit, tempo_bpm
            )
            clip = Clip(
                name=clip_element.get("name", track.name),
                start_beat=clip_start,
                duration_beats=clip_duration,
                play_start_beats=play_start,
            )

            for notes_element in _find_descendants(clip_element, "Notes"):
                for note in notes_element:
                    if _local_name(note.tag) != "Note":
                        continue
                    note_start = _to_beats(
                        _float_attr(note, "time", 0.0), content_unit, tempo_bpm
                    )
                    note_duration = _to_beats(
                        _float_attr(note, "duration", 0.0), content_unit, tempo_bpm
                    )
                    try:
                        pitch = int(note.get("key", ""))
                    except ValueError as exc:
                        raise ExportError(f"Invalid MIDI key on track {track.name!r}.") from exc
                    if pitch < 0 or pitch > 127:
                        raise ExportError(f"MIDI key is out of range on track {track.name!r}.")
                    velocity_value = _float_attr(note, "vel", 1.0)
                    velocity = round(velocity_value * 127 if velocity_value <= 1 else velocity_value)
                    velocity = max(1, min(127, velocity))
                    note_end = note_start + max(0.0, note_duration)
                    region_end = (
                        play_start + clip_duration
                        if clip_duration is not None
                        else note_end
                    )
                    clipped_start = max(note_start, play_start)
                    clipped_end = min(note_end, region_end)
                    if clipped_end <= clipped_start:
                        continue
                    clip.notes.append(
                        (
                            clip.start_beat + clipped_start - play_start,
                            clipped_end - clipped_start,
                            pitch,
                            velocity,
                        )
                    )

            for audio_element in _find_descendants(clip_element, "Audio"):
                for file_element in _find_descendants(audio_element, "File"):
                    raw_path = file_element.get("path")
                    if raw_path:
                        external = file_element.get("external", "false").lower() in (
                            "true",
                            "1",
                        )
                        if not external:
                            _archive_path(raw_path)
                        duration_seconds = (
                            _float_attr(audio_element, "duration")
                            if audio_element.get("duration") is not None
                            else None
                        )
                        try:
                            sample_rate = (
                                int(audio_element.get("sampleRate", ""))
                                if audio_element.get("sampleRate")
                                else None
                            )
                            channels = (
                                int(audio_element.get("channels", ""))
                                if audio_element.get("channels")
                                else None
                            )
                        except ValueError as exc:
                            raise ExportError(
                                f"Invalid audio format metadata on track {track.name!r}."
                            ) from exc
                        clip.audio_paths.append(
                            AudioReference(
                                raw_path,
                                external,
                                duration_seconds,
                                sample_rate,
                                channels,
                            )
                        )
            track.clips.append(clip)
        if track.clips:
            tracks.append(track)

    if not tracks:
        warnings.append("No tracks with clips were found in the arrangement.")
    return Project(
        source_name=source.name,
        source_path=source,
        tempo_bpm=tempo_bpm,
        numerator=numerator,
        denominator=denominator,
        tracks=tracks,
        archive_members=members,
        warnings=warnings,
    )


def _vlq(value: int) -> bytes:
    value = max(0, value)
    buffer = value & 0x7F
    encoded = bytearray()
    while value >> 7:
        value >>= 7
        buffer <<= 8
        buffer |= ((value & 0x7F) | 0x80)
    while True:
        encoded.append(buffer & 0xFF)
        if buffer & 0x80:
            buffer >>= 8
        else:
            break
    return bytes(encoded)


def _midi_file(track: Track, tempo_bpm: float, numerator: int, denominator: int) -> bytes:
    events: list[tuple[int, int, bytes]] = []
    name_bytes = track.name.encode("utf-8")[:127]
    events.append((0, -3, b"\xff\x03" + bytes((len(name_bytes),)) + name_bytes))
    microseconds_per_beat = round(60_000_000 / tempo_bpm)
    events.append(
        (0, -2, b"\xff\x51\x03" + microseconds_per_beat.to_bytes(3, "big"))
    )
    denominator_power = int(math.log2(denominator))
    events.append(
        (0, -1, bytes((0xFF, 0x58, 0x04, numerator & 0xFF, denominator_power, 24, 8)))
    )
    for clip in track.clips:
        for start, duration, pitch, velocity in clip.notes:
            start_tick = max(0, round(start * TICKS_PER_BEAT))
            end_tick = max(start_tick + 1, round((start + duration) * TICKS_PER_BEAT))
            events.append((start_tick, 1, bytes((0x90, pitch, velocity))))
            events.append((end_tick, 0, bytes((0x80, pitch, 0))))
    events.sort(key=lambda event: (event[0], event[1]))
    payload = bytearray()
    previous_tick = 0
    for tick, _, message in events:
        payload.extend(_vlq(tick - previous_tick))
        payload.extend(message)
        previous_tick = tick
    payload.extend(b"\x00\xff\x2f\x00")
    midi_track = b"MTrk" + len(payload).to_bytes(4, "big") + payload
    header = b"MThd" + (6).to_bytes(4, "big") + (0).to_bytes(2, "big")
    header += (1).to_bytes(2, "big") + TICKS_PER_BEAT.to_bytes(2, "big")
    return header + midi_track


def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._-")
    return slug[:80] or "track"


def _copy_audio_assets(
    source: Path, staging: Path, project: Project
) -> tuple[dict[str, str], list[str]]:
    referenced = {
        audio.path
        for track in project.tracks
        for clip in track.clips
        for audio in clip.audio_paths
        if not audio.external
    }
    packaged: dict[str, str] = {}
    missing: list[str] = []
    with zipfile.ZipFile(source) as archive:
        for audio_path in sorted(referenced):
            if audio_path not in project.archive_members:
                missing.append(audio_path)
                continue
            relative = _archive_path(audio_path)
            package_path = Path("media", *relative.parts)
            destination = staging / package_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(audio_path) as input_file, destination.open("wb") as output_file:
                shutil.copyfileobj(input_file, output_file)
            packaged[audio_path] = package_path.as_posix()
    return packaged, missing


def _manifest(
    project: Project,
    packaged_audio: dict[str, str],
    missing_audio: list[str],
    native_splicex_file: str | None = None,
) -> dict[str, Any]:
    track_rows: list[dict[str, Any]] = []
    for track in project.tracks:
        clip_rows = []
        for clip in track.clips:
            clip_rows.append(
                {
                    "clip_name": clip.name,
                    "start_beat": round(clip.start_beat, 6),
                    "duration_beats": (
                        round(clip.duration_beats, 6)
                        if clip.duration_beats is not None
                        else None
                    ),
                    "source_play_start_beats": round(clip.play_start_beats, 6),
                    "midi_notes_exported": len(clip.notes),
                    "audio_assets": [
                        {
                            "archive_path": audio.path,
                            "package_path": (
                                packaged_audio.get(audio.path) if not audio.external else None
                            ),
                            "status": (
                                "external"
                                if audio.external
                                else "included"
                                if audio.path in packaged_audio
                                else "missing"
                            ),
                        }
                        for audio in clip.audio_paths
                    ],
                }
            )
        track_rows.append(
            {
                "source_track_id": track.track_id,
                "track_name": track.name,
                "content_type": track.content_type,
                "midi_file": track.midi_path,
                "plugins": [
                    {
                        "name": device.name,
                        "vendor": device.vendor,
                        "type": device.plugin_type,
                        "role": device.role,
                        "embedded_preset": device.component_state is not None,
                    }
                    for device in track.devices
                ],
                "clip_count": len(track.clips),
                "clips": clip_rows,
            }
        )
    return {
        "format": "dawproject-splice-create-handoff",
        "format_version": 1,
        "source_file": project.source_name,
        "tempo_bpm": project.tempo_bpm,
        "time_signature": {
            "numerator": project.numerator,
            "denominator": project.denominator,
        },
        "ticks_per_beat": TICKS_PER_BEAT,
        "tracks": track_rows,
        "audio_assets_included": sorted(packaged_audio.values()),
        "audio_assets_missing": missing_audio,
        "native_splicex_file": native_splicex_file,
        "warnings": project.warnings,
        "limitations": [
            (
                "The .splicex file was generated from the selected Create project template; its version-specific format is undocumented, so open it in Create and verify the result."
                if native_splicex_file
                else "This package is not a native .splicex project and does not use a documented direct-import format."
            ),
            "MIDI carries note timing, pitch, velocity, tempo, and time signature; it does not render plugin instruments or preserve their sound.",
            "Bundled audio files are copied unchanged. Clip placement and source offsets are described in the manifest, not baked into audio.",
            "VST3 instruments and audio effects are transferred directly when their embedded preset can be read and the matching installed plugin can be identified unambiguously. VST2 plugins with a matching installed VST3 counterpart (by VST2 four-character ID) are migrated best-effort to VST3; VST2 plugins without a VST3 counterpart and secondary classes in multi-class VST3 bundles are not transferred.",
            "Audio references missing from the DAWproject archive are listed but cannot be rendered or included.",
        ],
    }


def _readme(manifest: dict[str, Any]) -> str:
    signature = manifest["time_signature"]
    native_file = manifest.get("native_splicex_file")
    if native_file:
        import_guidance = (
            f"Open `{native_file}` in Splice Create. The MIDI and audio files are also "
            "provided separately for inspection or manual import if needed. Embedded "
            "VST3 instruments and audio effects (and VST2 plugins with matching "
            "installed VST3 counterparts) are transferred directly."
        )
    else:
        import_guidance = (
            "Create a project in Splice Create, set its tempo and meter to the values above, "
            "then import the files in `midi/` as MIDI clips. Import audio files from `media/` "
            "separately. Use `manifest.json` to match source track IDs and names to MIDI files, "
            "and to see each clip's timeline position, duration, and audio references. The "
            "manifest's beat positions are arrangement positions; align imported clips to "
            "those positions manually."
        )
    lines = [
        "# DAWproject handoff for Splice Create",
        "",
        f"- **Source:** `{manifest['source_file']}`",
        f"- **Tempo:** {manifest['tempo_bpm']:g} BPM",
        f"- **Time signature:** {signature['numerator']}/{signature['denominator']}",
        f"- **MIDI resolution:** {manifest['ticks_per_beat']} ticks per beat",
        f"- **Tracks with clips:** {len(manifest['tracks'])}",
        f"- **Bundled audio assets:** {len(manifest['audio_assets_included'])}",
        "",
        "## Import guidance",
        "",
        import_guidance,
        "",
        (
            "The `.splicex` format is undocumented and Create-version-specific; open "
            "the generated project in your installed Create version and verify the result."
            if native_file
            else "This is a manual handoff package, not a native Create project or a direct-import operation."
        ),
        "",
        "## Track and clip mapping",
        "",
        "| Track | Type | MIDI file | Clip | Start (beats) | Duration (beats) | MIDI notes | Audio assets |",
        "|---|---|---|---|---:|---:|---:|---|",
    ]
    for track in manifest["tracks"]:
        for clip in track["clips"]:
            audio = ", ".join(
                asset["package_path"] or f"missing: {asset['archive_path']}"
                for asset in clip["audio_assets"]
            ) or "—"
            duration = (
                f"{clip['duration_beats']:g}"
                if clip["duration_beats"] is not None
                else "unknown"
            )
            lines.append(
                "| "
                + " | ".join(
                    (
                        track["track_name"].replace("|", "\\|"),
                        track["content_type"],
                        f"`{track['midi_file']}`" if track["midi_file"] else "—",
                        clip["clip_name"].replace("|", "\\|"),
                        f"{clip['start_beat']:g}",
                        duration,
                        str(clip["midi_notes_exported"]),
                        audio.replace("|", "\\|"),
                    )
                )
                + " |"
            )
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {item}" for item in manifest["limitations"])
    if manifest["warnings"]:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {warning}" for warning in manifest["warnings"])
    lines.extend(
        [
            "",
            "For complete source IDs and clip-level mapping, see `manifest.json`.",
            "",
        ]
    )
    return "\n".join(lines)


def export_project(
    source: Path,
    output: Path,
    dry_run: bool = False,
    native_template: Path | None = None,
    generate_splicex: bool = False,
) -> dict[str, Any]:
    source = source.expanduser().resolve()
    output = output.expanduser().resolve()
    if not source.is_file():
        raise ExportError(f"Source file does not exist: {source}")
    if source.suffix.lower() != ".dawproject":
        raise ExportError("Source file must have the .dawproject extension.")
    if output.exists() and not dry_run:
        raise ExportError(f"Output directory already exists: {output}")
    if output == source or output in source.parents:
        raise ExportError("Output directory cannot replace or contain the source file.")

    want_splicex = generate_splicex or native_template is not None
    project = _parse_project(source)
    if native_template is not None:
        from splicex_project import SplicexTemplateError, validate_template

        try:
            validate_template(native_template)
        except SplicexTemplateError as exc:
            raise ExportError(str(exc)) from exc
    used_names: dict[str, int] = {}
    for track in project.tracks:
        if any(clip.notes for clip in track.clips):
            base = _slug(track.name).lower()
            used_names[base] = used_names.get(base, 0) + 1
            track.midi_path = f"midi/{used_names[base]:02d}_{base}.mid"

    note_tracks = sum(track.midi_path is not None for track in project.tracks)
    note_events = sum(len(clip.notes) for track in project.tracks for clip in track.clips)
    audio_refs = {
        audio.path
        for track in project.tracks
        for clip in track.clips
        for audio in clip.audio_paths
        if not audio.external
    }
    external_audio = sorted(
        {
            audio.path
            for track in project.tracks
            for clip in track.clips
            for audio in clip.audio_paths
            if audio.external
        }
    )
    present_audio = len(audio_refs & project.archive_members)
    missing_audio = sorted(audio_refs - project.archive_members)
    if dry_run:
        native_file = f"{source.stem}.splicex" if want_splicex else None
        manifest = _manifest(project, {}, missing_audio, native_file)
        return {
            "dry_run": True,
            "note_tracks": note_tracks,
            "note_events": note_events,
            "tracks": len(project.tracks),
            "clips": sum(len(track.clips) for track in project.tracks),
            "audio_assets_to_copy": present_audio,
            "audio_assets_missing": sorted(set(missing_audio) | set(external_audio)),
            "native_splicex_file": native_file,
            "warnings": project.warnings,
            "limitations": manifest["limitations"],
        }

    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    try:
        for track in project.tracks:
            if track.midi_path:
                destination = staging / track.midi_path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(
                    _midi_file(track, project.tempo_bpm, project.numerator, project.denominator)
                )
        packaged_audio, missing_audio = _copy_audio_assets(source, staging, project)
        native_file = None
        if want_splicex:
            from splicex_project import SplicexTemplateError, create_splicex

            try:
                native_file = create_splicex(
                    native_template, project, staging, packaged_audio
                )
            except SplicexTemplateError as exc:
                raise ExportError(str(exc)) from exc
        manifest = _manifest(project, packaged_audio, missing_audio, native_file)
        (staging / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        (staging / "README.md").write_text(_readme(manifest), encoding="utf-8")
        os.replace(staging, output)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return {
        "dry_run": False,
        "output": str(output),
        "note_tracks": note_tracks,
        "note_events": note_events,
        "tracks": len(project.tracks),
        "clips": sum(len(track.clips) for track in project.tracks),
        "audio_assets_copied": len(packaged_audio),
        "audio_assets_missing": missing_audio,
        "native_splicex_file": native_file,
        "warnings": project.warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export DAWproject MIDI notes and bundled audio to a Create handoff package."
    )
    parser.add_argument("project", type=Path, help="Input .dawproject ZIP archive")
    parser.add_argument(
        "--output", required=True, type=Path, help="New output package directory"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect the project and report export counts without writing files",
    )
    parser.add_argument(
        "--splicex-template",
        type=Path,
        help="Optional .splicex project saved by Splice Create to use as a custom template instead of the built-in layout",
    )
    parser.add_argument(
        "--no-splicex",
        action="store_true",
        help="Export only MIDI, bundled media, manifest, and README without generating a .splicex project",
    )
    args = parser.parse_args(argv)
    try:
        result = export_project(
            args.project,
            args.output,
            dry_run=args.dry_run,
            native_template=args.splicex_template,
            generate_splicex=not args.no_splicex,
        )
    except (ExportError, OSError, zipfile.BadZipFile) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["dry_run"]:
        print("\nDry run only: no files were written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
