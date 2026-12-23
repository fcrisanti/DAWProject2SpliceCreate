#!/usr/bin/env python3
"""Export DAWproject note clips and bundled audio into a Splice Create handoff package."""

from __future__ import annotations

__version__ = "1.0.1"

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
class AutomationPoint:
    time_beat: float
    value: float
    interpolation: str = "linear"


@dataclass
class AutomationLane:
    target_kind: str  # "volume", "pan", "mute", "device_enabled", "device_param"
    parameter_name: str
    unit: str = "normalized"
    is_bool: bool = False
    device_index: int | None = None
    device_name: str | None = None
    plugin_parameter_id: str | None = None
    raw_parameter_id: str | None = None
    min_value: float = 0.0
    max_value: float = 1.0
    initial_value: float | None = None
    enabled: bool = True
    points: list[AutomationPoint] = field(default_factory=list)


@dataclass
class Clip:
    name: str
    start_beat: float
    duration_beats: float | None
    play_start_beats: float
    enabled: bool = True
    notes: list[tuple[float, float, int, int, bool]] = field(default_factory=list)
    expressions: list[tuple[float, str, int | None, int, float]] = field(
        default_factory=list
    )
    audio_paths: list[AudioReference] = field(default_factory=list)


@dataclass
class Track:
    track_id: str
    name: str
    content_type: str
    muted: bool = False
    volume_db: float | None = None
    pan: float | None = None
    structure_index: int | None = None
    clips: list[Clip] = field(default_factory=list)
    midi_path: str | None = None
    devices: list[PluginDevice] = field(default_factory=list)
    automation_lanes: list[AutomationLane] = field(default_factory=list)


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
    source_application: str = ""
    master_volume_db: float | None = None
    master_pan: float | None = None
    master_muted: bool = False
    master_devices: list[PluginDevice] = field(default_factory=list)
    master_automation: list[AutomationLane] = field(default_factory=list)
    studio_one_song: str | None = None
    mute_summary: dict[str, int] = field(default_factory=dict)
    automation_summary: dict[str, int] = field(default_factory=dict)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element if _local_name(child.tag) == name), None)


def _find_descendants(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element.iter() if _local_name(child.tag) == name]


def _top_level_clips(element: ET.Element) -> list[ET.Element]:
    """Return arrangement-level <Clip> elements without recursing into nested <Clip>s."""
    clips: list[ET.Element] = []

    def walk(node: ET.Element) -> None:
        for child in node:
            if _local_name(child.tag) == "Clip":
                clips.append(child)
            else:
                walk(child)

    walk(element)
    return clips


def _arrangement_points(
    element: ET.Element, inherited_time_unit: str
) -> list[tuple[ET.Element, str]]:
    """Return arrangement-level <Points> elements without recursing into <Clip>s."""
    found: list[tuple[ET.Element, str]] = []

    def walk(node: ET.Element, time_unit: str) -> None:
        current_unit = node.get("timeUnit") or time_unit
        for child in node:
            tag = _local_name(child.tag)
            if tag == "Clip":
                continue
            if tag == "Points":
                found.append((child, child.get("timeUnit") or current_unit))
            else:
                walk(child, current_unit)

    walk(element, inherited_time_unit)
    return found


_STUDIO_ONE_VST2_PARAM_OFFSET = 4099


def _dawproject_volume_to_db(value: float, unit: str) -> float:
    normalized = unit.strip().lower()
    if normalized == "decibel":
        return round(max(-60.0, min(12.0, value)), 4)
    if normalized == "normalized":
        clamped = max(0.0, min(1.0, value))
        return round(-60.0 + 72.0 * clamped, 4)
    # Default DAWproject Volume unit is "linear" (amplitude gain, 1.0 = 0 dB)
    if value <= 1e-6:
        return -60.0
    return round(max(-60.0, min(12.0, 20.0 * math.log10(value))), 4)


def _dawproject_pan_to_bipolar(value: float, unit: str) -> float:
    normalized = unit.strip().lower()
    if normalized == "linear":
        return round(max(-1.0, min(1.0, value)), 6)
    clamped = max(0.0, min(1.0, value))
    return round(clamped * 2.0 - 1.0, 6)


def _parse_channel_mix(
    channel_el: ET.Element | None,
) -> tuple[float | None, float | None, bool]:
    if channel_el is None:
        return None, None, False
    mute_el = _find_child(channel_el, "Mute")
    muted = (
        mute_el is not None
        and mute_el.get("value", "false").strip().lower() in ("true", "1")
    )
    vol_el = _find_child(channel_el, "Volume")
    volume_db: float | None = None
    if vol_el is not None and vol_el.get("value") is not None:
        volume_db = _dawproject_volume_to_db(
            _float_attr(vol_el, "value", 1.0), vol_el.get("unit", "linear")
        )
    pan_el = _find_child(channel_el, "Pan")
    pan: float | None = None
    if pan_el is not None and pan_el.get("value") is not None:
        pan = _dawproject_pan_to_bipolar(
            _float_attr(pan_el, "value", 0.5), pan_el.get("unit", "normalized")
        )
    return volume_db, pan, muted


def _resolve_dawproject_plugin_param_id(
    raw_param_id: str, plugin_type: str, source_application: str
) -> str:
    cleaned = raw_param_id.strip()
    if (
        plugin_type == "vst2"
        and source_application.casefold().startswith("studio one")
        and cleaned.isdigit()
    ):
        numeric = int(cleaned)
        if numeric >= _STUDIO_ONE_VST2_PARAM_OFFSET:
            return str(numeric - _STUDIO_ONE_VST2_PARAM_OFFSET)
    return cleaned


def _register_channel_targets(
    owner_id: str,
    channel_el: ET.Element | None,
    param_targets: dict[str, dict[str, Any]],
) -> None:
    if channel_el is None:
        return
    for tag, target_kind, default_unit, is_bool in (
        ("Volume", "volume", "linear", False),
        ("Pan", "pan", "normalized", False),
        ("Mute", "mute", "boolean", True),
    ):
        el = _find_child(channel_el, tag)
        if el is None:
            continue
        pid = el.get("id")
        if not pid:
            continue
        initial: float | None = None
        if el.get("value") is not None:
            if is_bool:
                initial = (
                    1.0
                    if el.get("value", "false").strip().lower() in ("true", "1")
                    else 0.0
                )
            else:
                initial = _float_attr(el, "value", 0.0)
        param_targets[pid] = {
            "owner_id": owner_id,
            "target_kind": target_kind,
            "parameter_name": el.get("name") or tag,
            "unit": el.get("unit", default_unit),
            "is_bool": is_bool,
            "min_value": _float_attr(el, "min", 0.0) if not is_bool else 0.0,
            "max_value": _float_attr(el, "max", 1.0) if not is_bool else 1.0,
            "initial_value": initial,
        }


def _parse_plugin_devices(
    container: ET.Element,
    owner_id: str,
    owner_name: str,
    source: Path,
    members: set[str],
    warnings: list[str],
    source_application: str,
    param_targets: dict[str, dict[str, Any]],
) -> list[PluginDevice]:
    devices: list[PluginDevice] = []
    for plugin_element in container.iter():
        plugin_element_name = _local_name(plugin_element.tag).lower()
        if plugin_element_name not in ("vst3plugin", "vst2plugin"):
            continue
        plugin_type = "vst3" if plugin_element_name == "vst3plugin" else "vst2"
        enabled_el = next(
            (
                element
                for element in plugin_element
                if _local_name(element.tag).lower() == "enabled"
            ),
            None,
        )
        plugin = PluginDevice(
            plugin_type=plugin_type,
            plugin_id=plugin_element.get("deviceID", ""),
            name=plugin_element.get("deviceName", "Unknown plugin"),
            vendor=plugin_element.get("deviceVendor", ""),
            role=plugin_element.get("deviceRole", ""),
            enabled=(
                enabled_el.get("value", "true").lower() not in ("false", "0")
                if enabled_el is not None
                else True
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
                    f"{owner_name!r} is external and was not included."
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
                        if (
                            plugin.plugin_id
                            and preset_plugin_id != plugin.plugin_id.upper()
                        ):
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
                        f"{owner_name!r} could not be converted: {exc}"
                    )
        elif plugin_type != "vst3":
            warnings.append(
                f"{plugin_type.upper()} plugin {plugin.name!r} on track "
                f"{owner_name!r} has no embedded preset state and was not loaded."
            )

        device_index = len(devices)
        devices.append(plugin)

        if enabled_el is not None and enabled_el.get("id"):
            param_targets[enabled_el.get("id", "")] = {
                "owner_id": owner_id,
                "target_kind": "device_enabled",
                "parameter_name": enabled_el.get("name") or "Enabled",
                "unit": "boolean",
                "is_bool": True,
                "device_index": device_index,
                "device_name": plugin.name,
                "min_value": 0.0,
                "max_value": 1.0,
                "initial_value": 1.0 if plugin.enabled else 0.0,
            }

        for param_el in plugin_element.iter():
            ptag = _local_name(param_el.tag)
            if ptag not in (
                "RealParameter",
                "BoolParameter",
                "IntegerParameter",
                "EnumParameter",
                "Parameter",
            ):
                continue
            xml_id = param_el.get("id")
            if not xml_id:
                continue
            raw_param_id = param_el.get("parameterID", "")
            is_bool = ptag == "BoolParameter"
            initial: float | None = None
            if param_el.get("value") is not None:
                if is_bool:
                    initial = (
                        1.0
                        if param_el.get("value", "false").strip().lower()
                        in ("true", "1")
                        else 0.0
                    )
                else:
                    try:
                        initial = _float_attr(param_el, "value")
                    except ExportError:
                        initial = None
            resolved_pid = (
                _resolve_dawproject_plugin_param_id(
                    raw_param_id, plugin_type, source_application
                )
                if raw_param_id
                else ""
            )
            param_targets[xml_id] = {
                "owner_id": owner_id,
                "target_kind": "device_param",
                "parameter_name": param_el.get("name")
                or (f"Parameter {resolved_pid}" if resolved_pid else "Parameter"),
                "unit": "boolean" if is_bool else param_el.get("unit", "normalized"),
                "is_bool": is_bool,
                "device_index": device_index,
                "device_name": plugin.name,
                "plugin_parameter_id": resolved_pid or None,
                "raw_parameter_id": raw_param_id or None,
                "min_value": _float_attr(param_el, "min", 0.0) if not is_bool else 0.0,
                "max_value": _float_attr(param_el, "max", 1.0) if not is_bool else 1.0,
                "initial_value": initial,
            }
    return devices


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

    app_el = _find_child(root, "Application")
    source_application = app_el.get("name", "") if app_el is not None else ""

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

    param_targets: dict[str, dict[str, Any]] = {}
    master_volume_db: float | None = None
    master_pan: float | None = None
    master_muted = False
    master_devices: list[PluginDevice] = []
    master_channel_el: ET.Element | None = None
    master_container: ET.Element | None = None
    for child in structure:
        tag = _local_name(child.tag)
        if tag == "Channel" and child.get("role", "").lower() == "master":
            master_channel_el = child
            master_container = child
            break
        if tag == "Track":
            ch = _find_child(child, "Channel")
            if ch is not None and ch.get("role", "").lower() == "master":
                master_channel_el = ch
                master_container = child
                break
    if master_container is not None:
        master_volume_db, master_pan, master_muted = _parse_channel_mix(master_channel_el)
        _register_channel_targets("__master__", master_channel_el, param_targets)
        master_devices = _parse_plugin_devices(
            master_container,
            "__master__",
            "Master",
            source,
            members,
            warnings,
            source_application,
            param_targets,
        )

    structure_tracks = {
        track.get("id", ""): track
        for track in structure
        if _local_name(track.tag) == "Track" and track.get("id")
    }
    media_structure_indices: dict[str, int] = {}
    media_idx = 0
    for track_el in structure:
        if _local_name(track_el.tag) != "Track":
            continue
        tid = track_el.get("id")
        channel_el = _find_child(track_el, "Channel")
        channel_role = (channel_el.get("role", "") if channel_el is not None else "").lower()
        if channel_role in ("master", "effect", "submix"):
            continue
        if tid:
            media_structure_indices[tid] = media_idx
        media_idx += 1

    arrangement_lanes = _find_child(arrangement, "Lanes")
    if arrangement_lanes is None:
        raise ExportError("Arrangement does not contain Lanes.")
    timeline_unit = arrangement_lanes.get("timeUnit", "beats")

    tracks: list[Track] = []
    tracks_by_id: dict[str, Track] = {}
    for lane in _find_descendants(arrangement_lanes, "Lanes"):
        track_id = lane.get("track")
        source_track = structure_tracks.get(track_id or "")
        if not track_id or source_track is None:
            continue
        channel_el = _find_child(source_track, "Channel")
        channel_role = (channel_el.get("role", "") if channel_el is not None else "").lower()
        if channel_role == "master":
            continue
        volume_db, pan, track_muted = _parse_channel_mix(channel_el)
        track = Track(
            track_id=track_id,
            name=source_track.get("name", f"Track {track_id}"),
            content_type=source_track.get("contentType", "unknown"),
            muted=track_muted,
            volume_db=volume_db,
            pan=pan,
            structure_index=media_structure_indices.get(track_id),
        )
        _register_channel_targets(track_id, channel_el, param_targets)
        track.devices = _parse_plugin_devices(
            source_track,
            track_id,
            track.name,
            source,
            members,
            warnings,
            source_application,
            param_targets,
        )
        seen_clips: set[int] = set()
        for clip_element in _top_level_clips(lane):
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
            clip_enabled = clip_element.get("enable", "true").strip().lower() not in (
                "false",
                "0",
            )
            clip = Clip(
                name=clip_element.get("name", track.name),
                start_beat=clip_start,
                duration_beats=clip_duration,
                play_start_beats=play_start,
                enabled=clip_enabled,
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
                    note_muted = (
                        note.get("enable", "true").strip().lower() in ("false", "0")
                        or note.get("mute", "false").strip().lower() in ("true", "1")
                    )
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
                            note_muted,
                        )
                    )

            for expr_points in _find_descendants(clip_element, "Points"):
                target_el = _find_child(expr_points, "Target")
                if target_el is None:
                    continue
                expression = (target_el.get("expression") or "").strip()
                if expression not in ("channelController", "pitchBend"):
                    continue
                try:
                    midi_channel = max(0, min(15, int(target_el.get("channel", "0"))))
                except ValueError:
                    midi_channel = 0
                controller: int | None = None
                if expression == "channelController":
                    try:
                        controller = int(target_el.get("controller", ""))
                    except ValueError:
                        continue
                    if not (0 <= controller <= 127):
                        continue
                expr_unit = expr_points.get("timeUnit") or content_unit
                region_end = (
                    play_start + clip_duration if clip_duration is not None else None
                )
                for pt in expr_points:
                    pt_tag = _local_name(pt.tag)
                    if pt_tag == "Target" or not pt_tag.endswith("Point"):
                        continue
                    pt_time = _to_beats(
                        _float_attr(pt, "time", 0.0), expr_unit, tempo_bpm
                    )
                    if pt_time < play_start:
                        continue
                    if region_end is not None and pt_time > region_end:
                        continue
                    pt_val = max(0.0, min(1.0, _float_attr(pt, "value", 0.0)))
                    clip.expressions.append(
                        (
                            max(0.0, clip.start_beat + pt_time - play_start),
                            expression,
                            controller,
                            midi_channel,
                            pt_val,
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
            tracks_by_id[track_id] = track

    master_automation: list[AutomationLane] = []
    for points_el, points_time_unit in _arrangement_points(
        arrangement_lanes, timeline_unit
    ):
        target_el = _find_child(points_el, "Target")
        if target_el is None:
            continue
        target_param_id = target_el.get("parameter")
        if not target_param_id:
            continue
        target_info = param_targets.get(target_param_id)
        if target_info is None:
            continue
        owner_id = target_info["owner_id"]
        if owner_id != "__master__" and owner_id not in tracks_by_id:
            continue
        is_bool = bool(target_info["is_bool"])
        parsed_points: list[AutomationPoint] = []
        for pt in points_el:
            pt_tag = _local_name(pt.tag)
            if pt_tag == "Target" or not pt_tag.endswith("Point"):
                continue
            pt_time = max(
                0.0, _to_beats(_float_attr(pt, "time", 0.0), points_time_unit, tempo_bpm)
            )
            if is_bool or pt_tag == "BoolPoint":
                raw_val = pt.get("value", "false").strip().lower()
                pt_val = 1.0 if raw_val in ("true", "1") else 0.0
                interp = "hold"
            else:
                pt_val = _float_attr(pt, "value", 0.0)
                interp = (
                    "hold"
                    if pt.get("interpolation", "linear").strip().lower() == "hold"
                    else "linear"
                )
            parsed_points.append(AutomationPoint(pt_time, pt_val, interp))
        if not parsed_points:
            continue
        lane_enabled = points_el.get("enable", "true").strip().lower() not in (
            "false",
            "0",
        )
        auto_lane = AutomationLane(
            target_kind=target_info["target_kind"],
            parameter_name=points_el.get("name") or target_info["parameter_name"],
            unit=points_el.get("unit") or target_info["unit"],
            is_bool=is_bool,
            device_index=target_info.get("device_index"),
            device_name=target_info.get("device_name"),
            plugin_parameter_id=target_info.get("plugin_parameter_id"),
            raw_parameter_id=target_info.get("raw_parameter_id"),
            min_value=float(target_info.get("min_value", 0.0)),
            max_value=float(target_info.get("max_value", 1.0)),
            initial_value=target_info.get("initial_value"),
            enabled=lane_enabled,
            points=parsed_points,
        )
        if owner_id == "__master__":
            master_automation.append(auto_lane)
        else:
            tracks_by_id[owner_id].automation_lanes.append(auto_lane)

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
        source_application=source_application,
        master_volume_db=master_volume_db,
        master_pan=master_pan,
        master_muted=master_muted,
        master_devices=master_devices,
        master_automation=master_automation,
    )


def _apply_studio_one_mutes(project: Project, song_path: Path) -> None:
    from studio_one_song import StudioOneSongError, parse_studio_one_mutes

    try:
        song_mutes = parse_studio_one_mutes(song_path, tempo_bpm=project.tempo_bpm)
    except StudioOneSongError as exc:
        project.warnings.append(
            f"Could not extract mutes from Studio One song {song_path.name!r}: {exc}"
        )
        return

    s1_tracks = song_mutes.tracks
    if not s1_tracks:
        return

    # Align DAWproject tracks with Studio One MediaTracks.
    # Studio One writes Structure tracks in exact Song/song.xml MediaTrack order.
    exact_positional = all(
        track.structure_index is not None
        and 0 <= track.structure_index < len(s1_tracks)
        and track.name.casefold() == s1_tracks[track.structure_index].name.casefold()
        for track in project.tracks
    )
    track_pairs: list[tuple[Track, Any]] = []
    if exact_positional:
        for track in project.tracks:
            assert track.structure_index is not None
            track_pairs.append((track, s1_tracks[track.structure_index]))
    else:
        used_s1: set[int] = set()
        for track in project.tracks:
            want_music = track.content_type.lower() == "notes"
            best_idx: int | None = None
            best_score = -1
            for idx, s1_track in enumerate(s1_tracks):
                if idx in used_s1:
                    continue
                if s1_track.name.casefold() != track.name.casefold():
                    continue
                is_music = s1_track.media_type.casefold() == "music"
                if is_music != want_music:
                    continue
                clip_starts = {round(c.start_beat, 2) for c in track.clips}
                s1_starts = {round(c.start_beat, 2) for c in s1_track.clips}
                score = len(clip_starts & s1_starts)
                if score > best_score:
                    best_score = score
                    best_idx = idx
            if best_idx is not None:
                used_s1.add(best_idx)
                track_pairs.append((track, s1_tracks[best_idx]))

    applied_tracks = 0
    applied_clips = 0
    applied_notes = 0
    applied_automations = 0

    def _matches_s1_auto(lane: AutomationLane, s1_auto: Any) -> bool:
        if s1_auto.target_kind and lane.target_kind == s1_auto.target_kind:
            if lane.target_kind != "device_param":
                return True
            if (
                s1_auto.vst_param_id
                and lane.plugin_parameter_id
                and s1_auto.vst_param_id == lane.plugin_parameter_id
            ):
                return True
        return bool(
            s1_auto.title
            and lane.parameter_name.casefold() == s1_auto.title.casefold()
        )

    for track, s1_track in track_pairs:
        if s1_track.muted and not track.muted:
            track.muted = True
            applied_tracks += 1

        if getattr(s1_track, "muted_automations", None) and track.automation_lanes:
            for lane in track.automation_lanes:
                if not lane.enabled:
                    continue
                if any(
                    _matches_s1_auto(lane, s1_auto)
                    for s1_auto in s1_track.muted_automations
                ):
                    lane.enabled = False
                    applied_automations += 1

        used_s1_clips: set[int] = set()
        for clip in track.clips:
            best_clip_idx: int | None = None
            best_key: tuple[float, float, int] | None = None
            for c_idx, s1_clip in enumerate(s1_track.clips):
                if c_idx in used_s1_clips:
                    continue
                start_diff = abs(clip.start_beat - s1_clip.start_beat)
                if start_diff > 0.05:
                    continue
                dur_diff = (
                    abs(clip.duration_beats - s1_clip.duration_beats)
                    if clip.duration_beats is not None and s1_clip.duration_beats > 0
                    else 0.0
                )
                if dur_diff > 0.25:
                    continue
                name_mismatch = (
                    0 if clip.name.casefold() == s1_clip.name.casefold() else 1
                )
                key = (start_diff, dur_diff, name_mismatch)
                if best_key is None or key < best_key:
                    best_key = key
                    best_clip_idx = c_idx
            if best_clip_idx is None:
                continue
            used_s1_clips.add(best_clip_idx)
            s1_clip = s1_track.clips[best_clip_idx]
            if s1_clip.muted and clip.enabled:
                clip.enabled = False
                applied_clips += 1

            if s1_clip.muted_notes and clip.notes:
                used_note_indices: set[int] = set()
                for m_start, m_dur, m_pitch in s1_clip.muted_notes:
                    best_note_idx: int | None = None
                    best_note_diff: tuple[float, float] | None = None
                    for n_idx, (n_start, n_dur, n_pitch, _vel, n_muted) in enumerate(
                        clip.notes
                    ):
                        if n_idx in used_note_indices or n_muted:
                            continue
                        if n_pitch != m_pitch:
                            continue
                        s_diff = abs(n_start - m_start)
                        d_diff = abs(n_dur - m_dur)
                        if s_diff > 0.02 or d_diff > 0.05:
                            continue
                        diff = (s_diff, d_diff)
                        if best_note_diff is None or diff < best_note_diff:
                            best_note_diff = diff
                            best_note_idx = n_idx
                    if best_note_idx is not None:
                        used_note_indices.add(best_note_idx)
                        n_start, n_dur, n_pitch, n_vel, _ = clip.notes[best_note_idx]
                        clip.notes[best_note_idx] = (
                            n_start,
                            n_dur,
                            n_pitch,
                            n_vel,
                            True,
                        )
                        applied_notes += 1

    if getattr(song_mutes, "master_muted_automations", None) and project.master_automation:
        for lane in project.master_automation:
            if not lane.enabled:
                continue
            if any(
                _matches_s1_auto(lane, s1_auto)
                for s1_auto in song_mutes.master_muted_automations
            ):
                lane.enabled = False
                applied_automations += 1

    project.studio_one_song = song_path.name
    project.mute_summary = {
        "muted_tracks": sum(1 for t in project.tracks if t.muted),
        "muted_clips": sum(
            1 for t in project.tracks for c in t.clips if not c.enabled
        ),
        "muted_notes": sum(
            1
            for t in project.tracks
            for c in t.clips
            for n in c.notes
            if n[4]
        ),
        "muted_automation_lanes": sum(
            1
            for lane in [
                *project.master_automation,
                *(l for t in project.tracks for l in t.automation_lanes),
            ]
            if not lane.enabled
        ),
        "from_studio_one_tracks": applied_tracks,
        "from_studio_one_clips": applied_clips,
        "from_studio_one_notes": applied_notes,
        "from_studio_one_automations": applied_automations,
    }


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
        if not clip.enabled:
            continue
        for beat_time, expr_type, controller, midi_ch, value in clip.expressions:
            tick = max(0, round(beat_time * TICKS_PER_BEAT))
            ch = midi_ch & 0x0F
            if expr_type == "channelController" and controller is not None:
                val7 = max(0, min(127, round(value * 127)))
                events.append((tick, 0, bytes((0xB0 | ch, controller & 0x7F, val7))))
            elif expr_type == "pitchBend":
                val14 = max(0, min(16383, round(value * 16383)))
                events.append(
                    (tick, 0, bytes((0xE0 | ch, val14 & 0x7F, (val14 >> 7) & 0x7F)))
                )
        for start, duration, pitch, velocity, muted in clip.notes:
            if muted:
                continue
            start_tick = max(0, round(start * TICKS_PER_BEAT))
            end_tick = max(start_tick + 1, round((start + duration) * TICKS_PER_BEAT))
            events.append((start_tick, 2, bytes((0x90, pitch, velocity))))
            events.append((end_tick, 1, bytes((0x80, pitch, 0))))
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
                    "enabled": clip.enabled,
                    "midi_notes_exported": len(clip.notes),
                    "midi_notes_muted": sum(1 for note in clip.notes if note[4]),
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
                "muted": track.muted,
                "volume_db": track.volume_db,
                "pan": track.pan,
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
                "automation_lanes": [
                    {
                        "target_kind": lane.target_kind,
                        "parameter_name": lane.parameter_name,
                        "device_name": lane.device_name,
                        "plugin_parameter_id": lane.plugin_parameter_id,
                        "enabled": lane.enabled,
                        "point_count": len(lane.points),
                    }
                    for lane in track.automation_lanes
                ],
                "clip_count": len(track.clips),
                "clips": clip_rows,
            }
        )
    all_auto_lanes = [
        *project.master_automation,
        *(lane for t in project.tracks for lane in t.automation_lanes),
    ]
    automation_summary = project.automation_summary or {
        "automation_lanes": len(all_auto_lanes),
        "automation_points": sum(len(l.points) for l in all_auto_lanes),
        "vst_automation_lanes": sum(
            1
            for l in all_auto_lanes
            if l.target_kind in ("device_param", "device_enabled")
        ),
        "channel_automation_lanes": sum(
            1 for l in all_auto_lanes if l.target_kind in ("volume", "pan", "mute")
        ),
        "midi_expression_events": sum(
            len(c.expressions) for t in project.tracks for c in t.clips
        ),
    }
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
        "master_automation_lanes": [
            {
                "target_kind": lane.target_kind,
                "parameter_name": lane.parameter_name,
                "device_name": lane.device_name,
                "plugin_parameter_id": lane.plugin_parameter_id,
                "enabled": lane.enabled,
                "point_count": len(lane.points),
            }
            for lane in project.master_automation
        ],
        "audio_assets_included": sorted(packaged_audio.values()),
        "audio_assets_missing": missing_audio,
        "native_splicex_file": native_splicex_file,
        "studio_one_song": project.studio_one_song,
        "mute_summary": project.mute_summary
        or {
            "muted_tracks": sum(1 for t in project.tracks if t.muted),
            "muted_clips": sum(
                1 for t in project.tracks for c in t.clips if not c.enabled
            ),
            "muted_notes": sum(
                1
                for t in project.tracks
                for c in t.clips
                for n in c.notes
                if n[4]
            ),
        },
        "automation_summary": automation_summary,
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
    ]
    mute_summary = manifest.get("mute_summary") or {}
    if manifest.get("studio_one_song") or any(
        mute_summary.get(k, 0) for k in ("muted_tracks", "muted_clips", "muted_notes")
    ):
        source_note = (
            f" (including Studio One `{manifest['studio_one_song']}`)"
            if manifest.get("studio_one_song")
            else ""
        )
        lines.append(
            f"- **Mutes preserved{source_note}:** "
            f"{mute_summary.get('muted_tracks', 0)} track(s), "
            f"{mute_summary.get('muted_clips', 0)} clip(s), "
            f"{mute_summary.get('muted_notes', 0)} MIDI note(s)"
        )
    auto_summary = manifest.get("automation_summary") or {}
    if auto_summary.get("automation_lanes", 0) or auto_summary.get(
        "midi_expression_events", 0
    ):
        lines.append(
            f"- **Automation preserved:** "
            f"{auto_summary.get('automation_lanes', 0)} lane(s) "
            f"({auto_summary.get('automation_points', 0)} point(s)), "
            f"{auto_summary.get('midi_expression_events', 0)} MIDI CC/pitch-bend event(s)"
        )
    lines.extend([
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
    ])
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
    studio_one_song: Path | None = None,
    auto_studio_one_song: bool = True,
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
    companion_song: Path | None = None
    if studio_one_song is not None:
        companion_song = studio_one_song.expanduser().resolve()
        if not companion_song.is_file():
            raise ExportError(f"Studio One song file does not exist: {companion_song}")
    elif auto_studio_one_song:
        from studio_one_song import find_companion_song

        companion_song = find_companion_song(source)
    if companion_song is not None:
        _apply_studio_one_mutes(project, companion_song)
    else:
        project.mute_summary = {
            "muted_tracks": sum(1 for t in project.tracks if t.muted),
            "muted_clips": sum(
                1 for t in project.tracks for c in t.clips if not c.enabled
            ),
            "muted_notes": sum(
                1
                for t in project.tracks
                for c in t.clips
                for n in c.notes
                if n[4]
            ),
        }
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
    all_auto_lanes = [
        *project.master_automation,
        *(lane for t in project.tracks for lane in t.automation_lanes),
    ]
    project.automation_summary = {
        "automation_lanes": len(all_auto_lanes),
        "automation_points": sum(len(l.points) for l in all_auto_lanes),
        "vst_automation_lanes": sum(
            1
            for l in all_auto_lanes
            if l.target_kind in ("device_param", "device_enabled")
        ),
        "channel_automation_lanes": sum(
            1 for l in all_auto_lanes if l.target_kind in ("volume", "pan", "mute")
        ),
        "midi_expression_events": sum(
            len(c.expressions) for t in project.tracks for c in t.clips
        ),
    }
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
            "studio_one_song": project.studio_one_song,
            "mute_summary": project.mute_summary,
            "automation_summary": project.automation_summary,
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
        "studio_one_song": project.studio_one_song,
        "mute_summary": project.mute_summary,
        "automation_summary": project.automation_summary,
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
    parser.add_argument(
        "--studio-one-song",
        type=Path,
        help="Optional companion Studio One .song file to extract muted tracks, clips, and MIDI notes (auto-detected beside the .dawproject by default)",
    )
    parser.add_argument(
        "--no-studio-one-song",
        action="store_true",
        help="Do not auto-detect a companion Studio One .song file for mute extraction",
    )
    args = parser.parse_args(argv)
    try:
        result = export_project(
            args.project,
            args.output,
            dry_run=args.dry_run,
            native_template=args.splicex_template,
            generate_splicex=not args.no_splicex,
            studio_one_song=args.studio_one_song,
            auto_studio_one_song=not args.no_studio_one_song,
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
