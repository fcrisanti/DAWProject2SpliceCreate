"""Create a Splice Create .splicex project (built-in schema or optional template)."""

from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import struct
import sys
import time
import uuid
import wave
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any


_JUCE_BASE64_ALPHABET = (
    ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"
)
_JUCE_BASE64_LOOKUP = {
    character: index for index, character in enumerate(_JUCE_BASE64_ALPHABET)
}
_HEX_PLUGIN_ID_RE = re.compile(r"[0-9A-Fa-f]{32}")
_VSTW_HEADER = b"VstW\x00\x00\x00\x08\x00\x00\x00\x01\x00\x00\x00\x00"
# VST3 plugins that use Steinberg's 565354 ("VST") class-ID prefix for VST2
# compatibility yet read/write the unwrapped raw FXB/FXP chunk directly in
# IComponent::setState() instead of a VstW-wrapped FXB container.
_RAW_CHUNK_VST2_COMPAT_VST3_IDS = {
    "56535458667358736572756D00000000",  # Xfer Records Serum
    "565354415438314175746F2D54756E65",  # Antares Auto-Tune
}


@dataclass(frozen=True)
class _ScannedVst3Plugin:
    plugin_id: str
    name: str
    vendor: str
    path: Path
    uid: int | None
    multi_class: bool
    is_create_primary: bool
    is_instrument: bool | None = None


@dataclass(frozen=True)
class _ResolvedVst3Plugin:
    path: Path | None
    plugin_id: str | None = None
    name: str | None = None
    vendor: str | None = None
    skip_reason: str | None = None


class SplicexTemplateError(Exception):
    """Raised when a native Splice project cannot be used as a template."""


def _new_id() -> str:
    return str(uuid.uuid4())


def _asset_filename(path: str) -> str:
    source = Path(path)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", source.stem).strip("._-") or "audio"
    suffix = source.suffix.lower() or ".wav"
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]
    return f"audio/{digest}_{stem[:80]}{suffix}"


def _rekey_ids(value: Any) -> Any:
    identifiers: set[str] = set()

    def collect(item: Any) -> None:
        if isinstance(item, dict):
            identifier = item.get("id")
            if isinstance(identifier, str):
                identifiers.add(identifier)
            for child in item.values():
                collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)

    collect(value)
    mapping = {identifier: _new_id() for identifier in identifiers}

    def replace(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                key: (
                    mapping.get(child, child)
                    if key == "id" and isinstance(child, str)
                    else replace(child)
                )
                for key, child in item.items()
            }
        if isinstance(item, list):
            return [replace(child) for child in item]
        if isinstance(item, str):
            return mapping.get(item, item)
        return item

    return replace(value)


def _default_channel(
    role: str = "regular", destination: str | None = None
) -> dict[str, Any]:
    channel: dict[str, Any] = {
        "role": role,
        "type": "channel",
        "audioChannels": 2,
        "id": _new_id(),
        "volume": {
            "type": "realParameter",
            "id": _new_id(),
            "name": "Volume",
            "value": 0,
            "min": -60,
            "max": 12,
            "unit": "decibel",
        },
        "pan": {
            "type": "realParameter",
            "id": _new_id(),
            "name": "Pan",
            "value": 0,
            "min": -1,
            "max": 1,
            "unit": "linear",
        },
        "mute": {
            "type": "boolParameter",
            "id": _new_id(),
            "name": "Mute",
            "value": False,
        },
        "solo": False,
        "devices": [],
        "sends": [],
    }
    if destination is not None:
        channel["destination"] = destination
    return channel


def _default_template_data() -> dict[str, Any]:
    """Build a clean native Splice Create (v2 / dawStateVersion 8) project skeleton."""
    master_channel = _default_channel(role="master")
    master_id = master_channel["id"]
    audio_lane_id = _new_id()
    note_lane_id = _new_id()
    audio_track_id = _new_id()
    note_track_id = _new_id()
    master_track = {
        "type": "track",
        "id": _new_id(),
        "contentType": ["audio"],
        "name": "Master",
        "color": "#FFFFFF",
        "channel": master_channel,
    }
    audio_track = {
        "type": "track",
        "id": audio_track_id,
        "contentType": ["audio"],
        "name": "Audio",
        "activeContentId": audio_lane_id,
        "color": "#B068D0",
        "metadata": {
            "type": "metadata",
            "id": _new_id(),
            "audioInput": "Input 1-2 (Stereo)",
        },
        "recordArmed": False,
        "channel": _default_channel(role="regular", destination=master_id),
    }
    note_track = {
        "type": "track",
        "id": note_track_id,
        "contentType": ["notes"],
        "name": "Instrument",
        "activeContentId": note_lane_id,
        "color": "#C07030",
        "recordArmed": False,
        "metadata": {
            "type": "metadata",
            "id": _new_id(),
            "inputMonitoring": False,
            "armFollowsSelection": True,
            "monitoringFollowsSelection": True,
        },
        "channel": _default_channel(role="regular", destination=master_id),
    }
    return {
        "version": 2,
        "projectId": _new_id(),
        "name": "Untitled",
        "createdAt": 0,
        "modifiedAt": 0,
        "playground": {
            "steamProjectState": {
                "project": {
                    "type": "project",
                    "id": _new_id(),
                    "structure": [master_track, audio_track, note_track],
                    "name": "Untitled",
                    "scenes": [],
                    "sections": [],
                    "arrangement": {
                        "type": "arrangement",
                        "id": _new_id(),
                        "lanes": {
                            "type": "lanes",
                            "id": _new_id(),
                            "lanes": [
                                {
                                    "id": audio_lane_id,
                                    "track": audio_track_id,
                                    "type": "clips",
                                    "clips": [],
                                },
                                {
                                    "id": note_lane_id,
                                    "track": note_track_id,
                                    "type": "clips",
                                    "clips": [],
                                },
                            ],
                        },
                        "markers": {"type": "markers", "id": _new_id(), "markers": []},
                    },
                    "application": {
                        "type": "application",
                        "name": "steam",
                        "version": "0.0.1",
                    },
                    "version": "21",
                    "transport": {
                        "type": "transport",
                        "tempo": {
                            "type": "realParameter",
                            "id": _new_id(),
                            "name": "Tempo",
                            "value": 120,
                            "min": 60,
                            "max": 240,
                            "unit": "bpm",
                        },
                        "timeSignature": {
                            "type": "timeSignatureParameter",
                            "id": _new_id(),
                            "numerator": 4,
                            "denominator": 4,
                        },
                        "looping": False,
                        "useHostTransport": False,
                        "stopPosition": {
                            "type": "position",
                            "value": 0,
                            "timeUnit": "beats",
                        },
                        "loopStart": {
                            "type": "position",
                            "value": 0,
                            "timeUnit": "beats",
                        },
                        "loopStop": {
                            "type": "position",
                            "value": 16,
                            "timeUnit": "beats",
                        },
                    },
                    "syncSettings": {
                        "id": _new_id(),
                        "keySync": True,
                        "timeSync": True,
                        "type": "syncSettings",
                    },
                },
                "audition": {},
            },
            "dawStateVersion": 8,
            "pixelsPerSecond": 30,
            "verticalZoom": 1,
            "snapToGridEnabled": True,
            "auditionInstrument": None,
            "trackViewModels": {},
            "automationState": {
                "selectedParameters": {},
                "laneViewModels": {},
                "extraLanes": {},
                "expandedTracks": [],
                "foldedTracks": [],
            },
            "presets": {"devicePresets": {}},
            "view": {
                "timelineScrollX": 0,
                "timelineScrollY": 0,
                "playheadBeat": 0,
                "openClip": None,
                "midiEditorViewport": {
                    "scaleView": {"key": None, "highlight": False, "fold": False},
                    "pixelsPerPPQN": 0.2827731918238994,
                    "rowHeight": 17,
                    "offsetX": 0,
                    "offsetY": 52,
                },
                "selectedClipIds": [],
                "isExplicitMultiSelect": False,
                "selectedTrackIds": [],
                "insertMarker": {
                    "beat": 0,
                    "trackIndex": -1,
                    "endTrackIndex": -1,
                    "clipId": None,
                },
            },
        },
        "chat": {"timeline": [], "contextAssets": []},
        "chatHistory": [],
        "files": {},
    }


def _load_template(path: Path) -> dict[str, Any]:
    path = path.expanduser().resolve()
    if not path.is_file() or path.suffix.lower() != ".splicex":
        raise SplicexTemplateError(f"Select an existing .splicex template file: {path}")
    try:
        data = json.loads(gzip.decompress(path.read_bytes()))
    except (OSError, EOFError, gzip.BadGzipFile, json.JSONDecodeError) as exc:
        raise SplicexTemplateError(
            f"Could not read the .splicex template as gzip-compressed JSON: {exc}"
        ) from exc
    try:
        project = data["playground"]["steamProjectState"]["project"]
        tracks = project["structure"]
        arrangement_lanes = project["arrangement"]["lanes"]["lanes"]
        if not isinstance(tracks, list) or not isinstance(arrangement_lanes, list):
            raise TypeError("track and arrangement data must be lists")
        if not any(track.get("name") == "Master" for track in tracks):
            raise KeyError("Master track")
        if not any(
            content_type in ("notes", "audio") and track.get("activeContentId")
            for track in tracks
            for content_type in track.get("contentType", [])
        ):
            raise KeyError("notes or audio track template")
        if not isinstance(project.get("scenes", []), list):
            raise TypeError("scenes must be a list")
        if not isinstance(project.get("sections", []), list):
            raise TypeError("sections must be a list")
    except (KeyError, TypeError) as exc:
        raise SplicexTemplateError(
            "The selected .splicex file lacks the Create project structures required as a template."
        ) from exc
    return _rekey_ids(data)


def validate_template(path: Path) -> None:
    _load_template(path)


def _track_template(project: dict[str, Any], kind: str) -> dict[str, Any]:
    for track in project["structure"]:
        if kind in track.get("contentType", []) and track.get("activeContentId"):
            return track
    raise SplicexTemplateError(f"Template has no {kind!r} track.")


def _clip_template(project: dict[str, Any], kind: str) -> dict[str, Any] | None:
    track = _track_template(project, kind)
    active_lane_id = track.get("activeContentId")
    for lane in project["arrangement"]["lanes"]["lanes"]:
        if lane.get("id") == active_lane_id and lane.get("clips"):
            return lane["clips"][0]
    return None


def _time_parameter(template: dict[str, Any], value: float) -> dict[str, Any]:
    result = copy.deepcopy(template)
    result["value"] = round(value, 6)
    return result


def _encode_juce_base64(value: bytes) -> str:
    """Encode bytes using JUCE's MemoryBlock::toBase64Encoding() format."""
    parts = [f"{len(value)}."]
    length = len(value)
    offset = 0
    while offset < length:
        b0 = value[offset]
        b1 = value[offset + 1] if offset + 1 < length else 0
        b2 = value[offset + 2] if offset + 2 < length else 0
        combined = b0 | (b1 << 8) | (b2 << 16)
        remaining = length - offset
        count = 4 if remaining >= 3 else (3 if remaining == 2 else 2)
        for shift in range(count):
            parts.append(_JUCE_BASE64_ALPHABET[(combined >> (6 * shift)) & 0x3F])
        offset += 3
    return "".join(parts)


def _decode_juce_base64(encoded: str) -> bytes:
    """Decode JUCE's MemoryBlock::toBase64Encoding() string back to raw bytes."""
    size_text, payload = encoded.split(".", 1)
    expected_length = int(size_text)
    output = bytearray()
    position = 0
    payload_length = len(payload)
    while position < payload_length and len(output) < expected_length:
        chunk = [
            _JUCE_BASE64_LOOKUP[character]
            for character in payload[position : position + 4]
        ]
        while len(chunk) < 4:
            chunk.append(0)
        combined = chunk[0] | (chunk[1] << 6) | (chunk[2] << 12) | (chunk[3] << 18)
        output.append(combined & 0xFF)
        if len(output) < expected_length:
            output.append((combined >> 8) & 0xFF)
        if len(output) < expected_length:
            output.append((combined >> 16) & 0xFF)
        position += 4
    return bytes(output)


def _native_vst3_state_chunks(
    component_state: bytes, controller_state: bytes | None
) -> str:
    state_xml = (
        '<?xml version="1.0" encoding="UTF-8"?> <VST3PluginState>'
        f"<IComponent>{_encode_juce_base64(component_state)}</IComponent>"
    )
    if controller_state is not None:
        state_xml += (
            f"<IEditController>{_encode_juce_base64(controller_state)}</IEditController>"
        )
    state_xml += "</VST3PluginState>"
    state_bytes = state_xml.encode("utf-8")
    wrapped_state = b"VC2!" + len(state_bytes).to_bytes(4, "little") + state_bytes + b"\0"
    return base64.b64encode(wrapped_state).decode("ascii")


def _native_vst3_state(plugin: Any) -> str:
    return _native_vst3_state_chunks(
        plugin.component_state, plugin.controller_state
    )


def _create_plugin_cache_dir() -> Path | None:
    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "splice" / "Create" / "PluginCache")
        candidates.append(
            Path.home() / "AppData" / "Local" / "splice" / "Create" / "PluginCache"
        )
    elif sys.platform == "darwin":
        candidates.append(
            Path.home()
            / "Library"
            / "Application Support"
            / "Splice"
            / "Create"
            / "PluginCache"
        )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _engine_plugin_descriptions(cache_dir: Path) -> dict[str, tuple[str, int | None]]:
    xml_path = cache_dir / "engine_plugin_descriptions.xml"
    try:
        if not xml_path.is_file() or xml_path.stat().st_size > 16 * 1024 * 1024:
            return {}
        root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError):
        return {}

    descriptions: dict[str, tuple[str, int | None]] = {}
    for entry in root.findall("ENTRY"):
        key = entry.get("key", "")
        if not key.casefold().endswith("::vst3"):
            continue
        plugin_element = entry.find("PLUGIN")
        if plugin_element is None:
            continue
        plugin_path = key[:-6]
        name = plugin_element.get("name", "")
        uid_hex = plugin_element.get("uniqueId", "")
        uid: int | None = None
        if uid_hex:
            try:
                uid = int(uid_hex, 16)
            except ValueError:
                uid = None
        descriptions[plugin_path.casefold()] = (name, uid)
    return descriptions


@lru_cache(maxsize=1)
def _scanned_vst3_plugins() -> tuple[
    dict[str, _ScannedVst3Plugin], dict[str, tuple[_ScannedVst3Plugin, ...]]
]:
    cache_dir = _create_plugin_cache_dir()
    if cache_dir is None:
        return {}, {}
    scanned_path = cache_dir / "scanned_plugins.json"
    try:
        if not scanned_path.is_file() or scanned_path.stat().st_size > 16 * 1024 * 1024:
            return {}, {}
        payload = json.loads(scanned_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, {}

    raw_plugins = payload.get("plugins") if isinstance(payload, dict) else None
    if not isinstance(raw_plugins, list):
        return {}, {}

    engine_descriptions = _engine_plugin_descriptions(cache_dir)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in raw_plugins:
        if not isinstance(item, dict):
            continue
        if str(item.get("format", "")).upper() != "VST3":
            continue
        plugin_id = item.get("pluginId")
        plugin_path = item.get("path")
        if (
            not isinstance(plugin_id, str)
            or not _HEX_PLUGIN_ID_RE.fullmatch(plugin_id)
            or not isinstance(plugin_path, str)
            or not plugin_path
        ):
            continue
        grouped.setdefault(plugin_path.casefold(), []).append(item)

    by_id: dict[str, _ScannedVst3Plugin] = {}
    by_path: dict[str, tuple[_ScannedVst3Plugin, ...]] = {}
    for path_key, group in grouped.items():
        multi_class = len(group) > 1
        engine_primary = engine_descriptions.get(path_key)
        entries: list[_ScannedVst3Plugin] = []
        for item in group:
            plugin_id = item["pluginId"].upper()
            name = str(item.get("name", ""))
            vendor = str(item.get("manufacturer", ""))
            path = Path(item["path"])
            raw_uid = item.get("uid")
            uid = raw_uid if isinstance(raw_uid, int) else None
            if not multi_class:
                is_primary = True
            elif engine_primary is not None:
                engine_name, engine_uid = engine_primary
                is_primary = (
                    (engine_uid is not None and uid is not None and uid == engine_uid)
                    or (bool(engine_name) and engine_name.casefold() == name.casefold())
                )
            else:
                is_primary = False
            raw_is_instrument = item.get("isInstrument")
            is_instrument = (
                raw_is_instrument if isinstance(raw_is_instrument, bool) else None
            )
            scanned = _ScannedVst3Plugin(
                plugin_id=plugin_id,
                name=name,
                vendor=vendor,
                path=path,
                uid=uid,
                multi_class=multi_class,
                is_create_primary=is_primary,
                is_instrument=is_instrument,
            )
            entries.append(scanned)
            by_id.setdefault(plugin_id, scanned)
        by_path[path_key] = tuple(entries)
    return by_id, by_path


def _vst3_binary_path(plugin_path: str) -> Path | None:
    path = Path(plugin_path)
    if path.is_file():
        return path
    if not path.is_dir():
        return None

    architecture_dirs = {
        "win32": ("x86_64-win", "arm64-win", "x86-win"),
        "linux": ("x86_64-linux", "aarch64-linux"),
        "darwin": ("MacOS", "x86_64-macos", "aarch64-macos"),
    }.get(sys.platform, ())
    for architecture in architecture_dirs:
        binaries = sorted((path / "Contents" / architecture).glob("*.vst3"))
        same_name = [
            binary
            for binary in binaries
            if binary.stem.casefold() == path.stem.casefold()
        ]
        if same_name:
            return same_name[0]
        if len(binaries) == 1:
            return binaries[0]
    return None


def _vst3_roots() -> list[Path]:
    roots: list[Path] = []
    common_program_files = os.environ.get("CommonProgramFiles")
    common_program_w6432 = os.environ.get("CommonProgramW6432")
    program_files = os.environ.get("ProgramFiles")
    program_files_x86 = os.environ.get("ProgramFiles(x86)")
    local_app_data = os.environ.get("LOCALAPPDATA")
    for base in (
        Path(common_program_w6432) / "VST3" if common_program_w6432 else None,
        Path(common_program_files) / "VST3" if common_program_files else None,
        Path(program_files) / "Common Files" / "VST3" if program_files else None,
        Path(program_files_x86) / "Common Files" / "VST3" if program_files_x86 else None,
        Path(local_app_data) / "Programs" / "Common Files" / "VST3"
        if local_app_data
        else None,
    ):
        if base is not None and base.is_dir() and base not in roots:
            roots.append(base)
    return roots


@lru_cache(maxsize=1)
def _installed_vst3_paths() -> tuple[Path, ...]:
    paths: set[Path] = set()
    for root in _vst3_roots():
        try:
            candidates = root.rglob("*.vst3")
            for candidate in candidates:
                if not (candidate.is_file() or candidate.is_dir()):
                    continue
                if any(
                    parent != candidate and parent.suffix.casefold() == ".vst3"
                    for parent in candidate.parents
                ):
                    continue
                paths.add(candidate.resolve())
        except OSError:
            continue
    return tuple(sorted(paths, key=lambda path: str(path).casefold()))


def _vst2_fx_id_hex(source_device: Any) -> str | None:
    raw_id = str(getattr(source_device, "plugin_id", "")).strip()
    if raw_id:
        try:
            return struct.pack(">I", int(raw_id) & 0xFFFFFFFF).hex().upper()
        except ValueError:
            if re.fullmatch(r"[0-9A-Fa-f]{8}", raw_id):
                return raw_id.upper()
    raw_state = getattr(source_device, "component_state", None)
    if isinstance(raw_state, bytes) and len(raw_state) >= 20 and raw_state[:4] == b"CcnK":
        return raw_state[16:20].hex().upper()
    return None


def _vst3_compat_vst2_fx_id(vst3_plugin_id: str) -> str | None:
    plugin_id = vst3_plugin_id.upper()
    if len(plugin_id) != 32:
        return None
    if plugin_id.startswith("565354"):
        return plugin_id[6:14]
    if plugin_id.startswith("ABCDEF019182FAEB"):
        return plugin_id[24:32]
    return None


def _extract_fxb_chunk(fxb_data: bytes) -> bytes | None:
    if len(fxb_data) < 20 or fxb_data[:4] != b"CcnK":
        return None
    magic = fxb_data[8:12]
    if magic == b"FBCh" and len(fxb_data) >= 160:
        chunk_size = struct.unpack_from(">I", fxb_data, 156)[0]
        if 160 + chunk_size <= len(fxb_data):
            return fxb_data[160 : 160 + chunk_size]
    if magic == b"FPCh" and len(fxb_data) >= 60:
        chunk_size = struct.unpack_from(">I", fxb_data, 56)[0]
        if 60 + chunk_size <= len(fxb_data):
            return fxb_data[60 : 60 + chunk_size]
    return None


def _template_uses_vstw(template_device: dict[str, Any] | None) -> bool | None:
    if template_device is None:
        return None
    plugin_state = template_device.get("pluginState")
    if not isinstance(plugin_state, str) or not plugin_state:
        return None
    try:
        raw = base64.b64decode(plugin_state)
        if len(raw) < 9 or not raw.startswith(b"VC2!"):
            return None
        xml_len = int.from_bytes(raw[4:8], "little")
        root = ET.fromstring(raw[8 : 8 + xml_len].decode("utf-8"))
        encoded_comp = root.findtext("IComponent")
        if not encoded_comp:
            return None
        return _decode_juce_base64(encoded_comp.strip()).startswith(b"VstW")
    except (ValueError, UnicodeDecodeError, ET.ParseError, KeyError):
        return None


def _vst2_fxb_to_vst3_component(
    fxb_data: bytes,
    vst3_plugin_id: str,
    template_device: dict[str, Any] | None,
) -> bytes | None:
    template_vstw = _template_uses_vstw(template_device)
    if template_vstw is True:
        return _VSTW_HEADER + fxb_data
    if template_vstw is False:
        return _extract_fxb_chunk(fxb_data)
    normalized_id = vst3_plugin_id.upper()
    if (
        normalized_id.startswith("ABCDEF019182FAEB")
        or normalized_id in _RAW_CHUNK_VST2_COMPAT_VST3_IDS
    ):
        return _extract_fxb_chunk(fxb_data)
    return _VSTW_HEADER + fxb_data


def _resolve_vst2_counterpart(
    source_device: Any,
    template_devices: list[dict[str, Any]],
    template_plugin_ids: dict[int, set[str]],
) -> tuple[_ResolvedVst3Plugin, dict[str, Any] | None]:
    fx_id_hex = _vst2_fx_id_hex(source_device)
    if fx_id_hex is None:
        return _ResolvedVst3Plugin(path=None), None

    normalized_role = _normalized_device_role(source_device.role)
    want_instrument = normalized_role == "instrument"
    scanned_by_id, _ = _scanned_vst3_plugins()
    matches = [
        plugin
        for plugin in scanned_by_id.values()
        if _vst3_compat_vst2_fx_id(plugin.plugin_id) == fx_id_hex
        and (
            plugin.is_instrument is None
            or plugin.is_instrument == want_instrument
        )
    ]
    if len(matches) == 1:
        matched = matches[0]
        if matched.multi_class and not matched.is_create_primary:
            return (
                _ResolvedVst3Plugin(
                    path=None,
                    plugin_id=matched.plugin_id,
                    name=matched.name,
                    vendor=matched.vendor,
                    skip_reason=(
                        f"matches multi-class VST3 bundle {matched.path.name!r}, "
                        "and Splice Create cannot select secondary classes in a "
                        "multi-class VST3 bundle"
                    ),
                ),
                None,
            )
        template_device = next(
            (
                device
                for device in template_devices
                if _normalized_device_role(device.get("deviceRole", "")).casefold()
                == normalized_role.casefold()
                and matched.plugin_id in template_plugin_ids.get(id(device), set())
            ),
            None,
        )
        if _vst3_binary_path(str(matched.path)) is not None:
            return (
                _ResolvedVst3Plugin(
                    path=matched.path,
                    plugin_id=matched.plugin_id,
                    name=matched.name or source_device.name,
                    vendor=matched.vendor or source_device.vendor,
                ),
                template_device,
            )

    # Fallback: match against VST3 devices present in the selected template
    for device in template_devices:
        if (
            _normalized_device_role(device.get("deviceRole", "")).casefold()
            != normalized_role.casefold()
        ):
            continue
        template_path = device.get("pluginPath")
        if not isinstance(template_path, str) or _vst3_binary_path(template_path) is None:
            continue
        for candidate_id in template_plugin_ids.get(id(device), set()):
            if _vst3_compat_vst2_fx_id(candidate_id) == fx_id_hex:
                return (
                    _ResolvedVst3Plugin(
                        path=Path(template_path),
                        plugin_id=candidate_id,
                        name=device.get("deviceName") or source_device.name,
                        vendor=device.get("deviceVendor") or source_device.vendor,
                    ),
                    device,
                )

    return _ResolvedVst3Plugin(path=None), None


def _resolve_vst3_plugin(
    source_device: Any, template_device: dict[str, Any] | None
) -> _ResolvedVst3Plugin:
    source_id = source_device.plugin_id.upper()
    scanned_by_id, _ = _scanned_vst3_plugins()
    scanned = scanned_by_id.get(source_id) if source_id else None
    if scanned is not None and scanned.multi_class and not scanned.is_create_primary:
        return _ResolvedVst3Plugin(
            path=None,
            name=scanned.name or source_device.name,
            vendor=scanned.vendor or source_device.vendor,
            skip_reason=(
                f"shares multi-class VST3 bundle {scanned.path.name!r} with "
                "another plugin, and Splice Create cannot select secondary "
                "classes in a multi-class VST3 bundle"
            ),
        )

    if template_device is not None:
        template_path = template_device.get("pluginPath")
        if isinstance(template_path, str) and _vst3_binary_path(template_path) is not None:
            return _ResolvedVst3Plugin(
                path=Path(template_path),
                name=(scanned.name if scanned and scanned.name else None),
                vendor=(scanned.vendor if scanned and scanned.vendor else None),
            )

    if scanned is not None and _vst3_binary_path(str(scanned.path)) is not None:
        return _ResolvedVst3Plugin(
            path=scanned.path,
            name=scanned.name or source_device.name,
            vendor=scanned.vendor or source_device.vendor,
        )

    resolved_path = _resolve_vst3_plugin_path(source_device, template_device)
    if resolved_path is None:
        return _ResolvedVst3Plugin(path=None)
    return _ResolvedVst3Plugin(path=resolved_path)


def _resolve_vst3_plugin_path(
    source_device: Any, template_device: dict[str, Any] | None
) -> Path | None:
    if template_device is not None:
        template_path = template_device.get("pluginPath")
        if isinstance(template_path, str):
            candidate = Path(template_path)
            if _vst3_binary_path(template_path) is not None:
                return candidate

    installed = list(_installed_vst3_paths())
    source_id = source_device.plugin_id.upper()
    if source_id:
        id_matches = [
            path
            for path in installed
            if source_id in _vst3_plugin_ids({"pluginPath": str(path)})
        ]
        if len(id_matches) == 1:
            return id_matches[0]
        if len(id_matches) > 1:
            name_matches = [
                path
                for path in id_matches
                if path.stem.casefold() == source_device.name.casefold()
            ]
            if len(name_matches) == 1:
                return name_matches[0]
            return None

    name_matches = [
        path
        for path in installed
        if path.stem.casefold() == source_device.name.casefold()
    ]
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        vendor = source_device.vendor.casefold()
        vendor_matches = [
            path
            for path in name_matches
            if vendor and vendor in str(path).casefold()
        ]
        if len(vendor_matches) == 1:
            return vendor_matches[0]
    return None


def _vst3_plugin_ids(device: dict[str, Any]) -> set[str]:
    plugin_ids = {
        value.upper()
        for key in ("deviceID", "pluginId", "pluginUID")
        if isinstance((value := device.get(key)), str)
        and _HEX_PLUGIN_ID_RE.fullmatch(value)
    }
    plugin_path = device.get("pluginPath")
    if not isinstance(plugin_path, str):
        return plugin_ids

    _, scanned_by_path = _scanned_vst3_plugins()
    scanned_group = scanned_by_path.get(plugin_path.casefold(), ())
    if len(scanned_group) == 1:
        plugin_ids.add(scanned_group[0].plugin_id)
    elif len(scanned_group) > 1:
        device_name = str(device.get("deviceName", "")).casefold()
        for item in scanned_group:
            if item.is_create_primary and (
                not device_name or item.name.casefold() == device_name
            ):
                plugin_ids.add(item.plugin_id)

    path = Path(plugin_path)
    if not path.is_dir():
        return plugin_ids
    module_info = path / "Contents" / "moduleinfo.json"
    try:
        if module_info.stat().st_size > 2 * 1024 * 1024:
            return plugin_ids
        contents = module_info.read_text(encoding="utf-8")
    except OSError:
        return plugin_ids

    for field in re.finditer(r'"(?:CID|New|Old)"\s*:\s*("[^"]+"|\[[^\]]*\])', contents):
        plugin_ids.update(
            value.upper()
            for value in re.findall(r'"([0-9A-Fa-f]{32})"', field.group(1))
        )
    return plugin_ids


def _normalized_device_role(role: str) -> str:
    lowered = role.casefold()
    if lowered in ("audiofx", "audioeffect", "effect"):
        return "audioFX"
    if lowered == "instrument":
        return "instrument"
    return role


def _matching_template_device(
    source_device: Any,
    template_devices: list[dict[str, Any]],
    template_plugin_ids: dict[int, set[str]],
) -> dict[str, Any] | None:
    vendor = source_device.vendor.casefold()
    role = _normalized_device_role(source_device.role).casefold()
    exact_match = next(
        (
            device
            for device in template_devices
            if device.get("deviceName", "").casefold() == source_device.name.casefold()
            and device.get("deviceVendor", "").casefold() == vendor
            and _normalized_device_role(device.get("deviceRole", "")).casefold() == role
        ),
        None,
    )
    if exact_match is not None:
        return exact_match

    source_id = source_device.plugin_id.upper()
    if source_id:
        class_id_match = next(
            (
                device
                for device in template_devices
                if _normalized_device_role(device.get("deviceRole", "")).casefold()
                == role
                and source_id in template_plugin_ids.get(id(device), set())
                and (
                    not vendor
                    or not device.get("deviceVendor")
                    or device.get("deviceVendor", "").casefold() == vendor
                )
            ),
            None,
        )
        if class_id_match is not None:
            return class_id_match

    return None


def _new_vst3_device(
    source_device: Any,
    template_device: dict[str, Any] | None,
    template_devices: list[dict[str, Any]],
    template_plugin_ids: dict[int, set[str]],
    plugin_path: Path,
    canonical_name: str | None = None,
    canonical_vendor: str | None = None,
    vst3_plugin_id: str | None = None,
) -> dict[str, Any]:
    del template_devices  # Generic devices use a clean schema instead of cloning unrelated plugins.
    effective_plugin_id = (vst3_plugin_id or source_device.plugin_id or "").upper()
    normalized_role = _normalized_device_role(source_device.role)
    is_effect = normalized_role == "audioFX"
    if template_device is not None:
        native_device = _rekey_ids(copy.deepcopy(template_device))
        class_id_match = (
            bool(effective_plugin_id)
            and effective_plugin_id
            in template_plugin_ids.get(id(template_device), set())
        )
        if (
            template_device.get("deviceName", "").casefold()
            == source_device.name.casefold()
            or class_id_match
        ):
            device_name = template_device.get(
                "deviceName", canonical_name or source_device.name
            )
            device_vendor = template_device.get(
                "deviceVendor", canonical_vendor or source_device.vendor
            )
        else:
            device_name = canonical_name or source_device.name
            device_vendor = canonical_vendor or source_device.vendor
    else:
        native_device = {
            "type": "device",
            "id": _new_id(),
            "pluginType": "vst3",
            "supportedIO": {
                "midiIn": not is_effect,
                "midiOut": False,
                "audioIn": is_effect,
                "audioOut": True,
            },
            "enabled": {
                "type": "boolParameter",
                "id": _new_id(),
                "value": source_device.enabled,
            },
            "loaded": False,
            "parameters": [],
        }
        device_name = canonical_name or source_device.name
        device_vendor = canonical_vendor or source_device.vendor

    native_device.update(
        {
            "type": "device",
            "pluginType": "vst3",
            "deviceName": device_name,
            "deviceVendor": device_vendor,
            "deviceRole": normalized_role,
            "pluginPath": str(plugin_path),
            "supportedIO": {
                "midiIn": not is_effect,
                "midiOut": False,
                "audioIn": is_effect,
                "audioOut": True,
            },
        }
    )
    if effective_plugin_id and _HEX_PLUGIN_ID_RE.fullmatch(effective_plugin_id):
        native_device["deviceID"] = effective_plugin_id
    enabled = native_device.get("enabled")
    if isinstance(enabled, dict):
        enabled["value"] = source_device.enabled
    else:
        native_device["enabled"] = {
            "type": "boolParameter",
            "id": _new_id(),
            "value": source_device.enabled,
        }
    return native_device


def _clip_duration(clip: Any, tempo_bpm: float) -> float:
    if clip.duration_beats is not None and clip.duration_beats > 0:
        return clip.duration_beats
    note_end = max(
        (note[0] + note[1] for note in clip.notes),
        default=clip.start_beat + 1,
    )
    audio_end = max(
        (
            clip.start_beat
            + (audio.duration_seconds or 0) * tempo_bpm / 60.0
            for audio in clip.audio_paths
        ),
        default=clip.start_beat + 1,
    )
    return max(1.0, note_end - clip.start_beat, audio_end - clip.start_beat)


def _note_clip(
    template: dict[str, Any] | None, source_clip: Any, clip_index: int
) -> dict[str, Any]:
    native_clip = _rekey_ids(copy.deepcopy(template)) if template else {}
    duration = source_clip.duration_beats
    if duration is None or duration <= 0:
        duration = _clip_duration(source_clip, 120.0)
    notes = []
    for note_tuple in source_clip.notes:
        start, note_duration, pitch, velocity = note_tuple[:4]
        note_muted = bool(note_tuple[4]) if len(note_tuple) > 4 else False
        relative_start = max(0.0, start - source_clip.start_beat)
        note_entry: dict[str, Any] = {
            "type": "note",
            "channel": 0,
            "key": pitch,
            "time": round(relative_start, 6),
            "duration": round(note_duration, 6),
            "velocity": round(velocity / 127.0, 6),
        }
        if note_muted:
            note_entry["enable"] = False
        notes.append(note_entry)
    native_clip.update(
        {
            "type": "clip",
            "id": _new_id(),
            "name": source_clip.name or f"MIDI clip {clip_index}",
            "contentTimeUnit": "beats",
            "loop": False,
            "reverse": False,
            "playStart": 0,
            "playStop": round(duration, 6),
            "loopStart": 0,
            "loopEnd": round(duration, 6),
            "enable": bool(getattr(source_clip, "enabled", True)),
            "time": round(source_clip.start_beat, 6),
            "duration": round(duration, 6),
            "content": {"type": "notes", "id": _new_id(), "notes": notes},
            "metadata": {
                "type": "clipMetadata",
                "uuid": _new_id(),
                "name": source_clip.name or f"MIDI clip {clip_index}",
            },
        }
    )
    return native_clip


def _audio_info(audio: Any, media_path: Path) -> tuple[float, int, int]:
    duration = audio.duration_seconds or 0.0
    sample_rate = audio.sample_rate or 0
    channels = audio.channels or 0
    if not duration or not sample_rate or not channels:
        try:
            with wave.open(str(media_path), "rb") as wav:
                sample_rate = sample_rate or wav.getframerate()
                channels = channels or wav.getnchannels()
                if not duration and sample_rate:
                    duration = wav.getnframes() / sample_rate
        except (OSError, wave.Error):
            pass
    return duration or 1.0, sample_rate or 44100, channels or 2


def _audio_clip(
    template: dict[str, Any] | None,
    source_clip: Any,
    audio: Any,
    audio_file_path: str,
    media_path: Path,
    tempo_bpm: float,
    clip_index: int,
) -> tuple[dict[str, Any], float]:
    native_clip = _rekey_ids(copy.deepcopy(template)) if template else {}
    duration_seconds, sample_rate, channels = _audio_info(audio, media_path)
    duration_beats = _clip_duration(source_clip, tempo_bpm)
    warps_id = _new_id()
    audio_id = _new_id()
    clip_name = source_clip.name or f"Audio clip {clip_index}"
    audio_content = {
        "type": "audio",
        "id": audio_id,
        "duration": round(duration_seconds, 9),
        "timeUnit": "seconds",
        "name": clip_name,
        "sampleRate": sample_rate,
        "channels": channels,
        "algorithm": "stretch",
        "file": {"type": "fileReference", "path": audio_file_path},
    }
    clip_id = _new_id()
    native_clip.update(
        {
            "type": "clip",
            "id": clip_id,
            "name": clip_name,
            "contentTimeUnit": "beats",
            "loop": False,
            "reverse": False,
            "playStart": 0,
            "playStop": round(duration_beats, 6),
            "loopStart": 0,
            "loopEnd": round(duration_beats, 6),
            "enable": bool(getattr(source_clip, "enabled", True)),
            "time": round(source_clip.start_beat, 6),
            "duration": round(duration_beats, 6),
            "pitchShift": {
                "type": "realParameter",
                "id": f"{clip_id}-pitch",
                "name": "Clip Pitch",
                "value": 0,
                "min": -48,
                "max": 48,
                "unit": "semitones",
            },
            "volume": {
                "type": "realParameter",
                "id": _new_id(),
                "name": "Volume",
                "value": 0,
                "min": -60,
                "max": 10,
                "unit": "decibel",
            },
            "content": {
                "id": warps_id,
                "type": "warps",
                "events": [
                    {"type": "warp", "time": 0, "contentTime": 0},
                    {
                        "type": "warp",
                        "time": round(duration_beats, 6),
                        "contentTime": round(duration_seconds, 9),
                    },
                ],
                "content": audio_content,
                "contentTimeUnit": "seconds",
            },
            "metadata": {
                "type": "clipMetadata",
                "uuid": audio_id,
                "name": clip_name,
                "audioFileUri": audio_file_path,
                "duration": round(duration_seconds * 1000, 3),
            },
        }
    )
    return native_clip, duration_beats


_VOLUME_AUTOMATION_SKEW = math.log(0.5) / math.log(60.0 / 72.0)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _volume_point_to_splicex_norm(value: float, unit: str) -> float:
    normalized_unit = unit.strip().lower()
    if normalized_unit == "normalized":
        return _clamp01(value)
    if normalized_unit == "decibel":
        db = max(-60.0, min(12.0, float(value)))
    else:
        # DAWproject default Volume unit is "linear" amplitude gain (1.0 = 0 dB)
        db = (
            max(-60.0, min(12.0, 20.0 * math.log10(value)))
            if value > 1e-6
            else -60.0
        )
    return _clamp01(((db + 60.0) / 72.0) ** _VOLUME_AUTOMATION_SKEW)


def _pan_point_to_splicex_norm(value: float, unit: str) -> float:
    if unit.strip().lower() == "linear":
        return _clamp01((float(value) + 1.0) * 0.5)
    return _clamp01(value)


def _device_param_value_to_splicex_norm(
    value: float, min_value: float, max_value: float, unit: str
) -> float:
    if unit.strip().lower() == "normalized" or max_value <= min_value:
        return _clamp01(value)
    return _clamp01((float(value) - min_value) / (max_value - min_value))


def _apply_channel_mix(
    channel: dict[str, Any],
    volume_db: float | None,
    pan: float | None,
    muted: bool,
) -> None:
    if volume_db is not None:
        vol_param = channel.get("volume")
        if isinstance(vol_param, dict):
            vol_param["value"] = round(max(-60.0, min(12.0, float(volume_db))), 4)
        else:
            channel["volume"] = {
                "type": "realParameter",
                "id": _new_id(),
                "name": "Volume",
                "value": round(max(-60.0, min(12.0, float(volume_db))), 4),
                "min": -60,
                "max": 12,
                "unit": "decibel",
            }
    if pan is not None:
        pan_param = channel.get("pan")
        if isinstance(pan_param, dict):
            pan_param["value"] = round(max(-1.0, min(1.0, float(pan))), 6)
        else:
            channel["pan"] = {
                "type": "realParameter",
                "id": _new_id(),
                "name": "Pan",
                "value": round(max(-1.0, min(1.0, float(pan))), 6),
                "min": -1,
                "max": 1,
                "unit": "linear",
            }
    mute_param = channel.get("mute")
    if isinstance(mute_param, dict):
        mute_param["value"] = bool(muted)
    else:
        channel["mute"] = {
            "type": "boolParameter",
            "id": _new_id(),
            "name": "Mute",
            "value": bool(muted),
        }


def _convert_automation_value(lane: Any, raw_value: float) -> float:
    kind = lane.target_kind
    if kind == "volume":
        return _volume_point_to_splicex_norm(raw_value, lane.unit)
    if kind == "pan":
        return _pan_point_to_splicex_norm(raw_value, lane.unit)
    if kind == "device_param":
        return _device_param_value_to_splicex_norm(
            raw_value, lane.min_value, lane.max_value, lane.unit
        )
    return _clamp01(raw_value)


def _serialize_automation_points(lane: Any) -> list[dict[str, Any]]:
    raw_points = sorted(lane.points, key=lambda p: p.time_beat)
    if not raw_points:
        return []

    if lane.is_bool:
        bool_points: list[dict[str, Any]] = []
        for pt in raw_points:
            t = max(0.0, float(pt.time_beat))
            bval = bool(pt.value >= 0.5)
            if bool_points and abs(bool_points[-1]["time"] - t) <= 1e-6:
                if bool_points[-1]["value"] == bval:
                    continue
                t = bool_points[-1]["time"] + 0.0001
            bool_points.append(
                {"time": round(t, 6), "value": bval, "type": "boolPoint"}
            )
        return bool_points

    # Convert to normalized [0, 1] and expand hold segments into linear steps
    expanded: list[tuple[float, float]] = []
    for idx, pt in enumerate(raw_points):
        t = max(0.0, float(pt.time_beat))
        v = _convert_automation_value(lane, pt.value)
        expanded.append((t, v))
        if pt.interpolation == "hold" and idx + 1 < len(raw_points):
            next_t = max(0.0, float(raw_points[idx + 1].time_beat))
            next_v = _convert_automation_value(lane, raw_points[idx + 1].value)
            if next_t > t + 0.0002 and abs(next_v - v) > 1e-7:
                expanded.append((next_t - 0.0001, v))

    # Resolve identical timestamps (vertical jumps) into strictly monotonic times
    # matching Create's native (t - 0.0001, v1) -> (t, v2) representation.
    monotonic: list[list[float]] = []
    for t, v in expanded:
        if not monotonic:
            monotonic.append([t, v])
            continue
        prev_t, prev_v = monotonic[-1]
        if t <= prev_t + 1e-6:
            if abs(v - prev_v) <= 1e-7:
                continue
            prev_prev_t = monotonic[-2][0] if len(monotonic) >= 2 else -1.0
            nudged_prev = prev_t - 0.0001
            if nudged_prev >= 0.0 and nudged_prev > prev_prev_t + 1e-6:
                monotonic[-1][0] = nudged_prev
                monotonic.append([t, v])
            else:
                monotonic.append([prev_t + 0.0001, v])
        else:
            monotonic.append([t, v])

    return [
        {
            "time": round(t, 6),
            "value": round(v, 9),
            "type": "realPoint",
            "interpolation": "linear",
        }
        for t, v in monotonic
    ]


def _ensure_device_parameter(
    native_device: dict[str, Any], lane: Any, fallback_norm: float
) -> str:
    param_id_str = str(lane.plugin_parameter_id)
    params = native_device.setdefault("parameters", [])
    if isinstance(params, list):
        for existing in params:
            if (
                isinstance(existing, dict)
                and existing.get("pluginParameterId") is not None
                and str(existing.get("pluginParameterId")) == param_id_str
                and isinstance(existing.get("id"), str)
            ):
                return existing["id"]

    initial_norm = (
        _convert_automation_value(lane, lane.initial_value)
        if lane.initial_value is not None
        else fallback_norm
    )
    param_uuid = _new_id()
    if lane.is_bool:
        entry: dict[str, Any] = {
            "id": param_uuid,
            "name": lane.parameter_name,
            "pluginParameterId": param_id_str,
            "type": "boolParameter",
            "value": bool(initial_norm >= 0.5),
        }
    else:
        entry = {
            "id": param_uuid,
            "name": lane.parameter_name,
            "pluginParameterId": param_id_str,
            "type": "realParameter",
            "unit": "normalized",
            "value": round(initial_norm, 9),
            "min": 0,
            "max": 1,
        }
    if isinstance(params, list):
        params.append(entry)
    auto_params = native_device.get("automatedParameters")
    if isinstance(auto_params, list):
        auto_params.append(copy.deepcopy(entry))
    return param_uuid


def _load_channel_devices(
    source_devices: list[Any],
    track_name: str,
    channel: dict[str, Any],
    template_devices: list[dict[str, Any]],
    template_plugin_ids: dict[int, set[str]],
    project: Any,
) -> dict[int, tuple[dict[str, Any], Any, str | None]]:
    loaded_by_index: dict[int, tuple[dict[str, Any], Any, str | None]] = {}
    for device_index, source_device in enumerate(source_devices):
        if source_device.plugin_type not in ("vst3", "vst2"):
            continue
        role = source_device.role.casefold()
        if role not in ("instrument", "audiofx", "audioeffect", "effect"):
            project.warnings.append(
                f"{source_device.plugin_type.upper()} device {source_device.name!r} "
                f"on track {track_name!r} has unsupported role "
                f"{source_device.role!r} and was not loaded."
            )
            continue
        if source_device.component_state is None:
            if source_device.plugin_type == "vst3":
                project.warnings.append(
                    f"VST3 {source_device.role} {source_device.name!r} on track "
                    f"{track_name!r} has no embedded preset state and was not loaded."
                )
            continue

        if source_device.plugin_type == "vst2":
            resolved, template_device = _resolve_vst2_counterpart(
                source_device, template_devices, template_plugin_ids
            )
            if resolved.path is None or resolved.plugin_id is None:
                if resolved.skip_reason is not None:
                    project.warnings.append(
                        f"VST2 plugin {source_device.name!r} on track "
                        f"{track_name!r} was skipped because its VST3 "
                        f"counterpart {resolved.skip_reason}."
                    )
                else:
                    project.warnings.append(
                        f"VST2 plugin {source_device.name!r} on track "
                        f"{track_name!r} has no matching installed VST3 "
                        "counterpart; its state is not transferred."
                    )
                continue
            converted_component = _vst2_fxb_to_vst3_component(
                source_device.component_state,
                resolved.plugin_id,
                template_device,
            )
            if converted_component is None:
                project.warnings.append(
                    f"VST2 plugin {source_device.name!r} on track "
                    f"{track_name!r} uses a non-chunk FXB/FXP preset "
                    f"format that could not be converted for VST3 "
                    f"{resolved.name!r}."
                )
                continue
            native_device = _new_vst3_device(
                source_device,
                template_device,
                template_devices,
                template_plugin_ids,
                resolved.path,
                canonical_name=resolved.name,
                canonical_vendor=resolved.vendor,
                vst3_plugin_id=resolved.plugin_id,
            )
            native_device["pluginState"] = _native_vst3_state_chunks(
                converted_component, None
            )
            if isinstance(native_device.get("enabled"), dict):
                native_device["enabled"]["value"] = source_device.enabled
            channel["devices"].append(native_device)
            loaded_by_index[device_index] = (
                native_device,
                source_device,
                resolved.plugin_id,
            )
            project.warnings.append(
                f"VST2 {source_device.role} {source_device.name!r} on track "
                f"{track_name!r} was migrated to installed VST3 "
                f"{native_device['deviceName']!r} (best-effort state transfer); "
                "verify its preset in Create."
            )
            continue

        template_device = _matching_template_device(
            source_device, template_devices, template_plugin_ids
        )
        resolved = _resolve_vst3_plugin(source_device, template_device)
        if resolved.path is None:
            if resolved.skip_reason is not None:
                project.warnings.append(
                    f"VST3 {source_device.role} {source_device.name!r} on track "
                    f"{track_name!r} was skipped because it "
                    f"{resolved.skip_reason}."
                )
            else:
                project.warnings.append(
                    f"VST3 {source_device.role} {source_device.name!r} on track "
                    f"{track_name!r} was not loaded because its installed "
                    "plugin path could not be identified unambiguously."
                )
            continue
        native_device = _new_vst3_device(
            source_device,
            template_device,
            template_devices,
            template_plugin_ids,
            resolved.path,
            canonical_name=resolved.name,
            canonical_vendor=resolved.vendor,
        )
        native_device["pluginState"] = _native_vst3_state(source_device)
        if isinstance(native_device.get("enabled"), dict):
            native_device["enabled"]["value"] = source_device.enabled
        channel["devices"].append(native_device)
        loaded_by_index[device_index] = (
            native_device,
            source_device,
            source_device.plugin_id.upper() if source_device.plugin_id else None,
        )
    return loaded_by_index


def _build_track_automation_lanes(
    track: dict[str, Any],
    source_lanes: list[Any],
    loaded_devices: dict[int, tuple[dict[str, Any], Any, str | None]],
    project: Any,
) -> list[dict[str, Any]]:
    track_id = track["id"]
    track_name = track.get("name", "")
    channel = track["channel"]
    built: list[dict[str, Any]] = []

    for lane in source_lanes:
        serialized_points = _serialize_automation_points(lane)
        if not serialized_points:
            continue
        target_param_uuid: str | None = None
        if lane.target_kind == "volume":
            param = channel.get("volume")
            if isinstance(param, dict) and isinstance(param.get("id"), str):
                target_param_uuid = param["id"]
        elif lane.target_kind == "pan":
            param = channel.get("pan")
            if isinstance(param, dict) and isinstance(param.get("id"), str):
                target_param_uuid = param["id"]
        elif lane.target_kind == "mute":
            param = channel.get("mute")
            if isinstance(param, dict) and isinstance(param.get("id"), str):
                target_param_uuid = param["id"]
        elif lane.target_kind in ("device_enabled", "device_param"):
            loaded = (
                loaded_devices.get(lane.device_index)
                if lane.device_index is not None
                else None
            )
            if loaded is None:
                project.warnings.append(
                    f"Automation for {lane.parameter_name!r} on skipped plugin "
                    f"{lane.device_name or 'unknown'!r} (track {track_name!r}) "
                    "was not exported."
                )
                continue
            native_device, source_device, vst3_id = loaded
            if lane.target_kind == "device_enabled":
                en = native_device.get("enabled")
                if isinstance(en, dict) and isinstance(en.get("id"), str):
                    target_param_uuid = en["id"]
            else:
                if not lane.plugin_parameter_id:
                    project.warnings.append(
                        f"Automation for {lane.parameter_name!r} on plugin "
                        f"{native_device.get('deviceName')!r} (track {track_name!r}) "
                        "has no plugin parameter ID and was not exported."
                    )
                    continue
                first_val = (
                    1.0
                    if serialized_points[0]["value"] is True
                    else 0.0
                    if serialized_points[0]["value"] is False
                    else float(serialized_points[0]["value"])
                )
                target_param_uuid = _ensure_device_parameter(
                    native_device, lane, first_val
                )
                if (
                    source_device.plugin_type == "vst2"
                    and vst3_id
                    and vst3_id.startswith("ABCDEF019182FAEB")
                ):
                    project.warnings.append(
                        f"VST2 automation for {lane.parameter_name!r} on migrated "
                        f"JUCE VST3 {native_device.get('deviceName')!r} (track "
                        f"{track_name!r}) uses best-effort parameter ID "
                        f"{lane.plugin_parameter_id!r}; verify binding in Create."
                    )

        if target_param_uuid is None:
            continue
        built.append(
            {
                "type": "points",
                "id": _new_id(),
                "track": track_id,
                "target": {
                    "type": "automationTarget",
                    "parameter": target_param_uuid,
                },
                "points": serialized_points,
                "enabled": bool(lane.enabled),
            }
        )
    return built


def create_splicex(
    template_path: Path | None,
    project: Any,
    output_directory: Path,
    packaged_audio: dict[str, str],
    replace_existing: bool = False,
) -> str:
    output_name = f"{Path(project.source_name).stem}.splicex"
    output_file = output_directory / output_name
    if output_file.exists() and not replace_existing:
        raise SplicexTemplateError(f"Splice project already exists: {output_file}")
    old_audio_paths: set[str] = set()
    if output_file.is_file() and replace_existing:
        try:
            old_data = json.loads(gzip.decompress(output_file.read_bytes()))
            old_audio_paths = set(old_data.get("files", {}))
        except (OSError, EOFError, gzip.BadGzipFile, json.JSONDecodeError):
            old_audio_paths = set()

    data = _load_template(template_path) if template_path is not None else _default_template_data()
    native_project = data["playground"]["steamProjectState"]["project"]
    master_template = next(
        track for track in native_project["structure"] if track.get("name") == "Master"
    )
    track_templates = {
        kind: next(
            (
                track
                for track in native_project["structure"]
                if kind in track.get("contentType", [])
                and track.get("activeContentId")
            ),
            None,
        )
        for kind in ("notes", "audio")
    }
    clip_templates = {
        kind: _clip_template(native_project, kind) if track_templates[kind] else None
        for kind in ("notes", "audio")
    }
    template_devices = [
        device
        for track in native_project["structure"]
        for device in track.get("channel", {}).get("devices", [])
        if device.get("pluginType") == "vst3"
    ]
    template_plugin_ids = {
        id(device): _vst3_plugin_ids(device) for device in template_devices
    }

    master = _rekey_ids(copy.deepcopy(master_template))
    master_id = master["id"]
    master["name"] = "Master"
    master["channel"]["devices"] = []
    master["channel"]["sends"] = []
    _apply_channel_mix(
        master["channel"],
        getattr(project, "master_volume_db", None),
        getattr(project, "master_pan", None),
        bool(getattr(project, "master_muted", False)),
    )
    master_loaded_devices = _load_channel_devices(
        getattr(project, "master_devices", []),
        "Master",
        master["channel"],
        template_devices,
        template_plugin_ids,
        project,
    )
    native_tracks = [master]
    arrangement_lanes: list[dict[str, Any]] = []
    automation_lanes_to_append: list[dict[str, Any]] = []
    selected_parameters_map: dict[str, str] = {}
    source_track_ids: list[str] = []
    file_entries: dict[str, dict[str, Any]] = {}
    native_asset_paths: dict[str, str] = {}
    end_beat = 16.0

    master_points_lanes = _build_track_automation_lanes(
        master,
        getattr(project, "master_automation", []),
        master_loaded_devices,
        project,
    )
    automation_lanes_to_append.extend(master_points_lanes)
    for pt_lane in master_points_lanes:
        if pt_lane["points"]:
            end_beat = max(end_beat, float(pt_lane["points"][-1]["time"]))
        if pt_lane.get("enabled") and master_id not in selected_parameters_map:
            selected_parameters_map[master_id] = pt_lane["target"]["parameter"]

    for source_track in project.tracks:
        kind = source_track.content_type.lower()
        if kind not in ("notes", "audio"):
            kind = (
                "notes"
                if any(clip.notes for clip in source_track.clips)
                else "audio"
            )
        template_track = track_templates[kind]
        if template_track is None:
            raise SplicexTemplateError(
                f"Template has no {kind!r} track required by source track "
                f"{source_track.name!r}."
            )
        track = _rekey_ids(copy.deepcopy(template_track))
        track_id = track["id"]
        lane_id = _new_id()
        track.update(
            {
                "type": "track",
                "id": track_id,
                "contentType": [kind],
                "name": source_track.name,
                "activeContentId": lane_id,
                "recordArmed": False,
            }
        )
        track["channel"]["destination"] = master_id
        track["channel"]["devices"] = []
        track["channel"]["sends"] = []
        _apply_channel_mix(
            track["channel"],
            getattr(source_track, "volume_db", None),
            getattr(source_track, "pan", None),
            bool(getattr(source_track, "muted", False)),
        )
        loaded_devices = _load_channel_devices(
            source_track.devices,
            source_track.name,
            track["channel"],
            template_devices,
            template_plugin_ids,
            project,
        )
        track_points_lanes = _build_track_automation_lanes(
            track,
            getattr(source_track, "automation_lanes", []),
            loaded_devices,
            project,
        )
        automation_lanes_to_append.extend(track_points_lanes)
        for pt_lane in track_points_lanes:
            if pt_lane["points"]:
                end_beat = max(end_beat, float(pt_lane["points"][-1]["time"]))
            if track_id not in selected_parameters_map:
                selected_parameters_map[track_id] = pt_lane["target"]["parameter"]
            elif pt_lane.get("enabled"):
                selected_parameters_map[track_id] = pt_lane["target"]["parameter"]
        if isinstance(track.get("metadata"), dict):
            track["metadata"]["inputMonitoring"] = False
        native_tracks.append(track)
        source_track_ids.append(track_id)

        native_clips: list[dict[str, Any]] = []
        for clip_index, source_clip in enumerate(source_track.clips, start=1):
            if kind == "notes":
                if not source_clip.notes:
                    continue
                native_clips.append(
                    _note_clip(clip_templates["notes"], source_clip, clip_index)
                )
                end_beat = max(
                    end_beat,
                    source_clip.start_beat + _clip_duration(source_clip, project.tempo_bpm),
                )
                continue
            for audio in source_clip.audio_paths:
                package_audio = packaged_audio.get(audio.path)
                if audio.external or package_audio is None:
                    continue
                if audio.path not in native_asset_paths:
                    native_path = _asset_filename(audio.path)
                    source_asset = output_directory / package_audio
                    destination_asset = output_directory / native_path
                    if not source_asset.is_file():
                        raise SplicexTemplateError(
                            f"Packaged audio asset is missing: {source_asset}"
                        )
                    destination_asset.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_asset, destination_asset)
                    native_asset_paths[audio.path] = native_path
                    file_entries[native_path] = {
                        "originalName": Path(audio.path).name,
                        "originalAbsolutePath": str(destination_asset.resolve()).replace(
                            "\\", "/"
                        ),
                        "addedAt": int(time.time() * 1000),
                    }
                native_path = native_asset_paths[audio.path]
                native_clip, duration_beats = _audio_clip(
                    clip_templates["audio"],
                    source_clip,
                    audio,
                    native_path,
                    output_directory / native_path,
                    project.tempo_bpm,
                    clip_index,
                )
                native_clips.append(native_clip)
                end_beat = max(end_beat, source_clip.start_beat + duration_beats)

        arrangement_lanes.append(
            {
                "id": lane_id,
                "track": track_id,
                "type": "clips",
                "clips": native_clips,
            }
        )

    arrangement_lanes.extend(automation_lanes_to_append)
    if isinstance(getattr(project, "automation_summary", None), dict):
        project.automation_summary["splicex_automation_lanes"] = len(
            automation_lanes_to_append
        )
        project.automation_summary["splicex_automation_points"] = sum(
            len(l["points"]) for l in automation_lanes_to_append
        )

    scene = (
        _rekey_ids(copy.deepcopy(native_project["scenes"][0]))
        if native_project.get("scenes")
        else {
            "type": "scene",
            "id": _new_id(),
            "name": "Arrangement",
            "content": {"type": "lanes", "id": _new_id(), "lanes": []},
            "color": "#388b80",
        }
    )
    scene["name"] = "Arrangement"
    scene["content"]["lanes"] = [
        {"id": _new_id(), "type": "clipSlot", "track": track["id"]}
        for track in native_tracks
    ]
    scene_id = scene["id"]
    section = (
        _rekey_ids(copy.deepcopy(native_project["sections"][0]))
        if native_project.get("sections")
        else {
            "type": "section",
            "id": _new_id(),
            "color": "#7888C8",
        }
    )
    section["name"] = "Arrangement"
    section["content"] = [
        {
            "type": "sectionContent",
            "id": _new_id(),
            "duration": round(end_beat, 6),
            "timeUnit": "beats",
            "scene": scene_id,
        }
    ]

    native_project.update(
        {
            "id": _new_id(),
            "name": Path(project.source_name).stem,
            "structure": native_tracks,
            "scenes": [scene],
            "sections": [section],
            "arrangement": {
                "type": "arrangement",
                "id": _new_id(),
                "lanes": {
                    "type": "lanes",
                    "id": _new_id(),
                    "lanes": arrangement_lanes,
                },
                "markers": {"type": "markers", "id": _new_id(), "markers": []},
            },
        }
    )
    transport = native_project["transport"]
    transport["tempo"]["value"] = round(project.tempo_bpm, 6)
    transport["timeSignature"]["numerator"] = project.numerator
    transport["timeSignature"]["denominator"] = project.denominator
    transport["looping"] = False
    transport["stopPosition"] = _time_parameter(transport["stopPosition"], end_beat)
    transport["loopStart"] = _time_parameter(transport["loopStart"], 0)
    transport["loopStop"] = _time_parameter(transport["loopStop"], end_beat)

    root = data["playground"]
    root["steamProjectState"]["project"] = native_project
    root["steamProjectState"]["audition"] = {}
    root["trackViewModels"] = {}
    automation_state = copy.deepcopy(root.get("automationState", {}))
    automation_defaults = {
        "selectedParameters": {},
        "laneViewModels": {},
        "extraLanes": {},
        "expandedTracks": [],
        "foldedTracks": [],
    }
    for key, default in automation_defaults.items():
        value = automation_state.get(key, default)
        automation_state[key] = {} if isinstance(value, dict) else [] if isinstance(value, list) else default
    if isinstance(automation_state.get("laneViewModels"), dict):
        for pt_lane in automation_lanes_to_append:
            automation_state["laneViewModels"][pt_lane["id"]] = {
                "enabled": bool(pt_lane.get("enabled", True)),
                "visible": True,
            }
    if isinstance(automation_state.get("selectedParameters"), dict):
        automation_state["selectedParameters"].update(selected_parameters_map)
    root["automationState"] = automation_state
    presets = copy.deepcopy(root.get("presets", {}))
    device_presets = presets.get("devicePresets", {})
    presets["devicePresets"] = (
        {} if isinstance(device_presets, dict) else [] if isinstance(device_presets, list) else {}
    )
    root["presets"] = presets
    root["view"]["playheadBeat"] = 0
    root["view"]["openClip"] = None
    root["view"]["selectedClipIds"] = []
    root["view"]["selectedTrackIds"] = source_track_ids[:1]
    data["projectId"] = _new_id()
    data["name"] = Path(project.source_name).stem
    now_ms = int(time.time() * 1000)
    data["createdAt"] = now_ms
    data["modifiedAt"] = now_ms
    chat = copy.deepcopy(data.get("chat", {}))
    if not isinstance(chat, dict):
        raise SplicexTemplateError("The selected .splicex template has invalid chat data.")
    chat["timeline"] = []
    chat["contextAssets"] = []
    data["chat"] = chat
    data["chatHistory"] = []
    data["files"] = file_entries

    temporary_file = output_file.with_name(f".{output_file.name}.tmp")
    temporary_file.write_bytes(
        gzip.compress(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            compresslevel=9,
            mtime=0,
        )
    )
    temporary_file.replace(output_file)
    audio_root = (output_directory / "audio").resolve()
    for old_path in old_audio_paths - set(file_entries):
        relative = Path(old_path)
        if relative.parts and relative.parts[0] == "audio" and not relative.is_absolute():
            stale_asset = (output_directory / relative).resolve()
            if stale_asset.is_relative_to(audio_root) and stale_asset.is_file():
                stale_asset.unlink()
    return output_name
