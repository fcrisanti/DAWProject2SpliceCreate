"""Extract track, clip, and MIDI note mute states from a Studio One .song archive."""

from __future__ import annotations

import re
import struct
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


_PRESONUS_X_NS = "urn:presonus:x"
_X_ID = f"{{{_PRESONUS_X_NS}}}id"
_MAX_SONG_XML_BYTES = 50 * 1024**2
_MAX_MUSICX_BYTES = 32 * 1024**2


class StudioOneSongError(Exception):
    """Raised when a Studio One .song file cannot be safely parsed."""


@dataclass
class StudioOneClipMutes:
    name: str
    start_beat: float
    duration_beats: float
    offset_beats: float
    muted: bool = False
    muted_notes: list[tuple[float, float, int]] = field(default_factory=list)


@dataclass
class StudioOneAutomationMute:
    title: str
    target_kind: str  # "volume", "pan", "mute", "device_param", ""
    vst_param_id: str | None = None


@dataclass
class StudioOneTrackMutes:
    name: str
    media_type: str  # "Music" or "Audio"
    muted: bool = False
    clips: list[StudioOneClipMutes] = field(default_factory=list)
    muted_automations: list[StudioOneAutomationMute] = field(default_factory=list)


@dataclass
class StudioOneSongMutes:
    source_path: Path
    tracks: list[StudioOneTrackMutes]
    master_muted_automations: list[StudioOneAutomationMute] = field(default_factory=list)


def find_companion_song(dawproject_path: Path) -> Path | None:
    """Locate a matching Studio One .song file next to a .dawproject archive."""
    resolved = dawproject_path.expanduser().resolve()
    sibling = resolved.with_suffix(".song")
    if sibling.is_file():
        return sibling
    try:
        candidates = [
            path
            for path in resolved.parent.glob("*.song")
            if path.is_file() and "history" not in path.stem.casefold()
        ]
    except OSError:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return None


def _parse_s1_xml(xml_bytes: bytes) -> ET.Element:
    lowered = xml_bytes[:4096].lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise StudioOneSongError("DTD and entity declarations are not supported.")
    text = xml_bytes.decode("utf-8-sig", errors="replace")
    if "xmlns:x=" not in text[:512]:
        text = re.sub(
            r"<([A-Za-z_][\w.-]*)(\s|>)",
            rf'<\1 xmlns:x="{_PRESONUS_X_NS}"\2',
            text,
            count=1,
        )
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise StudioOneSongError(f"Invalid Studio One XML: {exc}") from exc


def parse_ubjson(data: bytes) -> Any:
    """Decode PreSonus UBJSON (.musicx) payloads into Python objects."""
    length = len(data)

    def read_value(pos: int, fixed_type: str | None = None) -> tuple[Any, int]:
        if fixed_type is None:
            if pos >= length:
                raise StudioOneSongError("Unexpected end of UBJSON data.")
            marker = chr(data[pos])
            pos += 1
        else:
            marker = fixed_type

        if marker == "Z":
            return None, pos
        if marker == "N":
            return None, pos
        if marker == "T":
            return True, pos
        if marker == "F":
            return False, pos
        if marker == "i":
            return struct.unpack_from(">b", data, pos)[0], pos + 1
        if marker == "U":
            return data[pos], pos + 1
        if marker == "I":
            return struct.unpack_from(">h", data, pos)[0], pos + 2
        if marker == "l":
            return struct.unpack_from(">i", data, pos)[0], pos + 4
        if marker == "L":
            return struct.unpack_from(">q", data, pos)[0], pos + 8
        if marker == "d":
            return struct.unpack_from(">f", data, pos)[0], pos + 4
        if marker == "D":
            return struct.unpack_from(">d", data, pos)[0], pos + 8
        if marker == "C":
            return chr(data[pos]), pos + 1
        if marker in ("S", "H"):
            size, pos = read_value(pos)
            if not isinstance(size, int) or size < 0 or pos + size > length:
                raise StudioOneSongError("Invalid UBJSON string length.")
            return data[pos : pos + size].decode("utf-8", errors="replace"), pos + size
        if marker == "[":
            elem_type: str | None = None
            count: int | None = None
            if pos < length and data[pos : pos + 1] == b"$":
                pos += 1
                elem_type = chr(data[pos])
                pos += 1
            if pos < length and data[pos : pos + 1] == b"#":
                pos += 1
                count, pos = read_value(pos)
                if not isinstance(count, int) or count < 0:
                    raise StudioOneSongError("Invalid UBJSON array count.")
            items: list[Any] = []
            if count is not None:
                for _ in range(count):
                    value, pos = read_value(pos, elem_type)
                    items.append(value)
                return items, pos
            while pos < length and data[pos : pos + 1] != b"]":
                value, pos = read_value(pos, elem_type)
                items.append(value)
            if pos >= length:
                raise StudioOneSongError("Unterminated UBJSON array.")
            return items, pos + 1
        if marker == "{":
            val_type: str | None = None
            count = None
            if pos < length and data[pos : pos + 1] == b"$":
                pos += 1
                val_type = chr(data[pos])
                pos += 1
            if pos < length and data[pos : pos + 1] == b"#":
                pos += 1
                count, pos = read_value(pos)
                if not isinstance(count, int) or count < 0:
                    raise StudioOneSongError("Invalid UBJSON object count.")
            mapping: dict[str, Any] = {}
            if count is not None:
                for _ in range(count):
                    klen, pos = read_value(pos)
                    if not isinstance(klen, int) or klen < 0 or pos + klen > length:
                        raise StudioOneSongError("Invalid UBJSON key length.")
                    key = data[pos : pos + klen].decode("utf-8", errors="replace")
                    pos += klen
                    val, pos = read_value(pos, val_type)
                    mapping[key] = val
                return mapping, pos
            while pos < length and data[pos : pos + 1] != b"}":
                klen, pos = read_value(pos)
                if not isinstance(klen, int) or klen < 0 or pos + klen > length:
                    raise StudioOneSongError("Invalid UBJSON key length.")
                key = data[pos : pos + klen].decode("utf-8", errors="replace")
                pos += klen
                val, pos = read_value(pos, val_type)
                mapping[key] = val
            if pos >= length:
                raise StudioOneSongError("Unterminated UBJSON object.")
            return mapping, pos + 1
        raise StudioOneSongError(f"Unsupported UBJSON marker {marker!r}.")

    try:
        value, _ = read_value(0)
        return value
    except (IndexError, struct.error) as exc:
        raise StudioOneSongError(f"Malformed UBJSON stream: {exc}") from exc


def _read_zip_member(archive: zipfile.ZipFile, name: str, limit: int) -> bytes | None:
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > limit:
        raise StudioOneSongError(f"Studio One member exceeds size limit: {name!r}.")
    return archive.read(info)


def _s1_to_beats(value: float, time_format: str | None, tempo_bpm: float) -> float:
    # Studio One timeFormat: "2" = musical beats, "0" = seconds
    if time_format == "0":
        return value * tempo_bpm / 60.0
    return value


def _float_attr(element: ET.Element, name: str, default: float = 0.0) -> float:
    raw = element.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_automation_region_mute(region: ET.Element) -> StudioOneAutomationMute | None:
    if region.get("mute") != "1":
        return None
    title = region.get("title", "")
    identity = region.get("identity", "")
    target_kind = ""
    vst_param_id: str | None = None
    lowered = identity.casefold()
    if lowered.endswith("/volume"):
        target_kind = "volume"
    elif lowered.endswith("/panx1") or lowered.endswith("/pan"):
        target_kind = "pan"
    elif lowered.endswith("/mute"):
        target_kind = "mute"
    else:
        match = re.search(r"/vst-?p(\d+)$", identity, re.IGNORECASE)
        if match:
            target_kind = "device_param"
            vst_param_id = match.group(1)
    return StudioOneAutomationMute(
        title=title,
        target_kind=target_kind,
        vst_param_id=vst_param_id,
    )


def parse_studio_one_mutes(
    song_path: Path, tempo_bpm: float = 120.0
) -> StudioOneSongMutes:
    """Extract muted tracks, muted clips, and muted MIDI notes from a .song archive."""
    resolved = song_path.expanduser().resolve()
    try:
        with zipfile.ZipFile(resolved) as archive:
            song_xml_bytes = _read_zip_member(
                archive, "Song/song.xml", _MAX_SONG_XML_BYTES
            )
            if song_xml_bytes is None:
                raise StudioOneSongError("Studio One .song archive is missing Song/song.xml.")
            song_root = _parse_s1_xml(song_xml_bytes)

            mediapool_bytes = _read_zip_member(
                archive, "Song/mediapool.xml", _MAX_SONG_XML_BYTES
            )
            musictrack_bytes = _read_zip_member(
                archive, "Devices/musictrackdevice.xml", _MAX_SONG_XML_BYTES
            )
            audiomixer_bytes = _read_zip_member(
                archive, "Devices/audiomixer.xml", _MAX_SONG_XML_BYTES
            )

            # 1. Channel mute state from Devices/audiomixer.xml
            mixer_muted: dict[str, bool] = {}
            if audiomixer_bytes is not None:
                mixer_root = _parse_s1_xml(audiomixer_bytes)
                for channel in mixer_root.iter():
                    if not channel.tag.endswith("Channel"):
                        continue
                    uid_el = next(
                        (
                            child
                            for child in channel
                            if child.tag == "UID" and child.get(_X_ID) == "uniqueID"
                        ),
                        None,
                    )
                    if uid_el is not None and uid_el.get("uid"):
                        mixer_muted[uid_el.get("uid", "")] = channel.get("mute") == "1"

            # 2. Instrument track header mute + connected synth output mute
            music_channel_muted: dict[str, bool] = {}
            if musictrack_bytes is not None:
                mt_root = _parse_s1_xml(musictrack_bytes)
                for channel in mt_root.iter("MusicTrackChannel"):
                    uid_el = next(
                        (
                            child
                            for child in channel
                            if child.tag == "UID" and child.get(_X_ID) == "uniqueID"
                        ),
                        None,
                    )
                    if uid_el is None or not uid_el.get("uid"):
                        continue
                    muted = channel.get("mute") == "1"
                    inst_out = next(
                        (
                            child
                            for child in channel
                            if child.tag == "Connection"
                            and child.get(_X_ID) == "instrumentOut"
                        ),
                        None,
                    )
                    if inst_out is not None:
                        obj_id = inst_out.get("objectID", "")
                        synth_uid = obj_id.split("/", 1)[0]
                        if synth_uid and mixer_muted.get(synth_uid, False):
                            muted = True
                    music_channel_muted[uid_el.get("uid", "")] = muted

            # 3. Map MediaPool MusicClip mediaID -> .musicx archive path
            media_to_musicx: dict[str, str] = {}
            if mediapool_bytes is not None:
                mp_root = _parse_s1_xml(mediapool_bytes)
                for mc in mp_root.iter("MusicClip"):
                    media_id = mc.get("mediaID")
                    url_el = next((c for c in mc if c.tag == "Url"), None)
                    if media_id and url_el is not None:
                        url = url_el.get("url", "")
                        if url.startswith("media:///"):
                            media_to_musicx[media_id] = url[len("media:///") :]

            # Cache parsed .musicx muted-note lists per archive member
            musicx_cache: dict[str, list[tuple[float, float, int]]] = {}

            def load_muted_notes(member_path: str) -> list[tuple[float, float, int]]:
                if member_path in musicx_cache:
                    return musicx_cache[member_path]
                raw = _read_zip_member(archive, member_path, _MAX_MUSICX_BYTES)
                if raw is None:
                    musicx_cache[member_path] = []
                    return []
                try:
                    parsed = parse_ubjson(raw)
                except StudioOneSongError:
                    musicx_cache[member_path] = []
                    return []
                muted_notes: list[tuple[float, float, int]] = []
                if isinstance(parsed, dict):
                    for event in parsed.get("events", []):
                        if not isinstance(event, dict):
                            continue
                        if not event.get("mute"):
                            continue
                        pitch = event.get("pitch")
                        if not isinstance(pitch, int) or not (0 <= pitch <= 127):
                            continue
                        note_start = float(event.get("start", 0.0))
                        note_length = float(event.get("length", 0.0))
                        if note_length > 0:
                            muted_notes.append((note_start, note_length, pitch))
                musicx_cache[member_path] = muted_notes
                return muted_notes

            # 4. Walk Tracks list in Song/song.xml
            tracks_list = next(
                (
                    el
                    for el in song_root.iter("List")
                    if el.get(_X_ID) == "Tracks"
                ),
                None,
            )
            if tracks_list is None:
                return StudioOneSongMutes(source_path=resolved, tracks=[])

            # Track muted folders (if a FolderTrack has mute="1" or muted channel)
            muted_folders: set[str] = set()
            for element in tracks_list:
                if element.tag != "FolderTrack":
                    continue
                folder_id = element.get("trackID")
                ch_uid_el = next(
                    (
                        c
                        for c in element
                        if c.tag == "UID" and c.get(_X_ID) == "channelID"
                    ),
                    None,
                )
                ch_uid = ch_uid_el.get("uid") if ch_uid_el is not None else None
                is_folder_muted = element.get("mute") == "1" or (
                    bool(ch_uid)
                    and (
                        mixer_muted.get(ch_uid, False)
                        or music_channel_muted.get(ch_uid, False)
                    )
                )
                if folder_id and is_folder_muted:
                    muted_folders.add(folder_id)

            tracks: list[StudioOneTrackMutes] = []
            master_muted_automations: list[StudioOneAutomationMute] = []
            for element in tracks_list:
                if element.tag == "AutomationTrack":
                    if element.get("name", "").casefold() in ("main", "master"):
                        for region in element.iter("AutomationRegion"):
                            parsed_mute = _parse_automation_region_mute(region)
                            if parsed_mute is not None:
                                master_muted_automations.append(parsed_mute)
                    continue
                if element.tag != "MediaTrack":
                    continue
                track_name = element.get("name", "")
                media_type = element.get("mediaType", "")
                track_tf = element.get("timeFormat", "2")
                ch_uid_el = next(
                    (
                        c
                        for c in element
                        if c.tag == "UID" and c.get(_X_ID) == "channelID"
                    ),
                    None,
                )
                ch_uid = ch_uid_el.get("uid") if ch_uid_el is not None else None
                parent_folder = element.get("parentFolder")
                track_muted = (
                    element.get("mute") == "1"
                    or (bool(parent_folder) and parent_folder in muted_folders)
                    or (
                        bool(ch_uid)
                        and (
                            music_channel_muted.get(ch_uid, False)
                            or mixer_muted.get(ch_uid, False)
                        )
                    )
                )

                clips: list[StudioOneClipMutes] = []
                events_list = next(
                    (
                        c
                        for c in element
                        if c.tag == "List" and c.get(_X_ID) == "Events"
                    ),
                    None,
                )
                if events_list is not None:
                    for event in events_list:
                        if event.tag not in ("MusicPart", "AudioEvent", "AudioPartEvent"):
                            continue
                        ev_tf = event.get("timeFormat", track_tf)
                        start_beat = _s1_to_beats(
                            _float_attr(event, "start", 0.0), ev_tf, tempo_bpm
                        )
                        duration_beats = _s1_to_beats(
                            _float_attr(event, "length", 0.0), ev_tf, tempo_bpm
                        )
                        offset_beats = _s1_to_beats(
                            _float_attr(event, "offset", 0.0), ev_tf, tempo_bpm
                        )
                        clip_muted = event.get("mute") == "1"
                        clip_name = event.get("name", track_name)

                        clipped_muted_notes: list[tuple[float, float, int]] = []
                        if event.tag == "MusicPart":
                            clip_id = event.get("clipID", "")
                            member = media_to_musicx.get(clip_id)
                            if member:
                                raw_muted = load_muted_notes(member)
                                region_end = (
                                    offset_beats + duration_beats
                                    if duration_beats > 0
                                    else None
                                )
                                for n_start, n_len, pitch in raw_muted:
                                    n_end = n_start + max(0.0, n_len)
                                    c_start = max(n_start, offset_beats)
                                    c_end = (
                                        min(n_end, region_end)
                                        if region_end is not None
                                        else n_end
                                    )
                                    if c_end <= c_start:
                                        continue
                                    clipped_muted_notes.append(
                                        (
                                            start_beat + c_start - offset_beats,
                                            c_end - c_start,
                                            pitch,
                                        )
                                    )

                        clips.append(
                            StudioOneClipMutes(
                                name=clip_name,
                                start_beat=start_beat,
                                duration_beats=duration_beats,
                                offset_beats=offset_beats,
                                muted=clip_muted,
                                muted_notes=clipped_muted_notes,
                            )
                        )

                muted_automations: list[StudioOneAutomationMute] = []
                for region in element.iter("AutomationRegion"):
                    parsed_mute = _parse_automation_region_mute(region)
                    if parsed_mute is not None:
                        muted_automations.append(parsed_mute)

                tracks.append(
                    StudioOneTrackMutes(
                        name=track_name,
                        media_type=media_type,
                        muted=track_muted,
                        clips=clips,
                        muted_automations=muted_automations,
                    )
                )

            return StudioOneSongMutes(
                source_path=resolved,
                tracks=tracks,
                master_muted_automations=master_muted_automations,
            )
    except (OSError, zipfile.BadZipFile) as exc:
        raise StudioOneSongError(f"Could not read Studio One .song archive: {exc}") from exc
