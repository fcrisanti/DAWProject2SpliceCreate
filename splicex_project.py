"""Create a Splice Create project from a user-selected native project template."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import re
import shutil
import time
import uuid
import wave
from pathlib import Path
from typing import Any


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


def _clip_duration(clip: Any, tempo_bpm: float) -> float:
    if clip.duration_beats is not None and clip.duration_beats > 0:
        return clip.duration_beats
    note_end = max(
        (start + duration for start, duration, _, _ in clip.notes),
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
    for start, note_duration, pitch, velocity in source_clip.notes:
        relative_start = max(0.0, start - source_clip.start_beat)
        notes.append(
            {
                "type": "note",
                "channel": 0,
                "key": pitch,
                "time": round(relative_start, 6),
                "duration": round(note_duration, 6),
                "velocity": round(velocity / 127.0, 6),
            }
        )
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
            "enable": True,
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
    native_clip.update(
        {
            "type": "clip",
            "id": _new_id(),
            "name": clip_name,
            "contentTimeUnit": "beats",
            "loop": False,
            "reverse": False,
            "playStart": 0,
            "playStop": round(duration_beats, 6),
            "loopStart": 0,
            "loopEnd": round(duration_beats, 6),
            "enable": True,
            "time": round(source_clip.start_beat, 6),
            "duration": round(duration_beats, 6),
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


def create_splicex(
    template_path: Path,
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

    data = _load_template(template_path)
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

    master = _rekey_ids(copy.deepcopy(master_template))
    master_id = master["id"]
    master["name"] = "Master"
    master["channel"]["devices"] = []
    master["channel"]["sends"] = []
    native_tracks = [master]
    arrangement_lanes: list[dict[str, Any]] = []
    source_track_ids: list[str] = []
    file_entries: dict[str, dict[str, Any]] = {}
    native_asset_paths: dict[str, str] = {}
    end_beat = 16.0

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
