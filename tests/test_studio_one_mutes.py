import gzip
import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from dawproject_exporter import export_project
from studio_one_song import find_companion_song, parse_studio_one_mutes, parse_ubjson


def _encode_ubjson(value) -> bytes:
    """Minimal UBJSON encoder for unit test fixtures."""
    if value is None:
        return b"Z"
    if isinstance(value, bool):
        return b"T" if value else b"F"
    if isinstance(value, int):
        if -128 <= value <= 127:
            return b"i" + struct.pack(">b", value)
        if 0 <= value <= 255:
            return b"U" + bytes((value,))
        return b"l" + struct.pack(">i", value)
    if isinstance(value, float):
        return b"D" + struct.pack(">d", value)
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        return b"S" + _encode_ubjson(len(encoded)) + encoded
    if isinstance(value, list):
        return b"[" + b"".join(_encode_ubjson(item) for item in value) + b"]"
    if isinstance(value, dict):
        parts = [b"{"]
        for k, v in value.items():
            kb = k.encode("utf-8")
            parts.append(_encode_ubjson(len(kb)))
            parts.append(kb)
            parts.append(_encode_ubjson(v))
        parts.append(b"}")
        return b"".join(parts)
    raise TypeError(f"Unsupported UBJSON test value: {type(value)!r}")


def _midi_note_pitches(midi: bytes) -> list[int]:
    track_length = int.from_bytes(midi[18:22], "big")
    payload = midi[22 : 22 + track_length]
    offset = 0
    pitches: list[int] = []

    def read_vlq() -> int:
        nonlocal offset
        value = 0
        while True:
            byte = payload[offset]
            offset += 1
            value = (value << 7) | (byte & 0x7F)
            if byte < 0x80:
                return value

    while offset < len(payload):
        read_vlq()
        status = payload[offset]
        offset += 1
        if status == 0xFF:
            meta_type = payload[offset]
            offset += 1
            size = read_vlq()
            offset += size
            if meta_type == 0x2F:
                break
        elif status & 0xF0 in (0x80, 0x90):
            pitch, velocity = payload[offset : offset + 2]
            offset += 2
            if status & 0xF0 == 0x90 and velocity:
                pitches.append(pitch)
    return pitches


class MuteExtractionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_ubjson_decoder_roundtrips_musicx_structure(self):
        payload = {
            "version": 1,
            "events": [
                {"pitch": 60, "length": 1.0, "velocity": 0.8},
                {"start": 2.5, "pitch": 64, "length": 0.5, "mute": 1},
            ],
        }
        raw = _encode_ubjson(payload)
        self.assertEqual(parse_ubjson(raw), payload)

    def test_native_dawproject_mutes_and_nested_warped_audio_clips(self):
        xml = """<?xml version="1.0"?>
<Project version="1.0">
  <Transport><Tempo value="120"/></Transport>
  <Structure>
    <Track id="t-notes" name="Lead" contentType="notes">
      <Channel role="regular"><Mute value="true"/></Channel>
    </Track>
    <Track id="t-audio" name="Vocal" contentType="audio">
      <Channel role="regular"><Mute value="false"/></Channel>
    </Track>
  </Structure>
  <Arrangement>
    <Lanes timeUnit="beats">
      <Lanes track="t-notes">
        <Clips>
          <Clip name="Active Clip" time="0" duration="4" contentTimeUnit="beats">
            <Notes>
              <Note time="0" duration="1" key="60" vel="0.8"/>
              <Note time="1" duration="1" key="62" vel="0.8" enable="false"/>
              <Note time="2" duration="1" key="64" vel="0.8" mute="true"/>
            </Notes>
          </Clip>
          <Clip name="Muted Clip" time="4" duration="4" enable="false" contentTimeUnit="beats">
            <Notes>
              <Note time="0" duration="1" key="67" vel="0.9"/>
            </Notes>
          </Clip>
        </Clips>
      </Lanes>
      <Lanes track="t-audio">
        <Clips>
          <Clip name="Warped Take" time="16" duration="8" enable="false" contentTimeUnit="beats">
            <Clips>
              <Clip time="0" duration="8" contentTimeUnit="seconds">
                <Warps contentTimeUnit="seconds">
                  <Audio duration="4.0" sampleRate="44100" channels="2">
                    <File external="false" path="audio/vocal.wav"/>
                  </Audio>
                </Warps>
              </Clip>
            </Clips>
          </Clip>
        </Clips>
      </Lanes>
    </Lanes>
  </Arrangement>
</Project>
"""
        source = self.root / "NativeMutes.dawproject"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("project.xml", xml)
            archive.writestr("audio/vocal.wav", b"RIFF" + b"\x00" * 40)

        out_dir = self.root / "out-native"
        result = export_project(source, out_dir, generate_splicex=True)
        self.assertEqual(result["mute_summary"]["muted_tracks"], 1)
        self.assertEqual(result["mute_summary"]["muted_clips"], 2)
        self.assertEqual(result["mute_summary"]["muted_notes"], 2)

        data = json.loads(
            gzip.decompress((out_dir / "NativeMutes.splicex").read_bytes())
        )
        proj = data["playground"]["steamProjectState"]["project"]
        tracks = {t["name"]: t for t in proj["structure"]}
        self.assertTrue(tracks["Lead"]["channel"]["mute"]["value"])
        self.assertFalse(tracks["Vocal"]["channel"]["mute"]["value"])

        lanes = {l["track"]: l["clips"] for l in proj["arrangement"]["lanes"]["lanes"]}
        lead_clips = lanes[tracks["Lead"]["id"]]
        self.assertEqual(len(lead_clips), 2)
        self.assertTrue(lead_clips[0]["enable"])
        self.assertFalse(lead_clips[1]["enable"])
        notes = lead_clips[0]["content"]["notes"]
        self.assertEqual([n["key"] for n in notes], [60, 62, 64])
        self.assertNotIn("enable", notes[0])
        self.assertIs(notes[1]["enable"], False)
        self.assertIs(notes[2]["enable"], False)

        # Nested inner warped <Clip time="0"> must NOT create a duplicate beat-0 clip
        vocal_clips = lanes[tracks["Vocal"]["id"]]
        self.assertEqual(len(vocal_clips), 1)
        self.assertEqual(vocal_clips[0]["time"], 16)
        self.assertIs(vocal_clips[0]["enable"], False)

        # Exported .mid skips both muted notes and muted clips
        midi_bytes = next((out_dir / "midi").glob("*.mid")).read_bytes()
        self.assertEqual(_midi_note_pitches(midi_bytes), [60])

    def _build_companion_song_pair(self) -> tuple[Path, Path]:
        song_dir = self.root / "DemoSong"
        song_dir.mkdir()
        dawproject_path = song_dir / "DemoSong.dawproject"
        song_path = song_dir / "DemoSong.song"

        # DAWproject omits instrument track mutes, clip mutes, and note mutes
        dp_xml = """<?xml version="1.0"?>
<Project version="1.0">
  <Transport><Tempo value="120"/></Transport>
  <Structure>
    <Track id="t-master" name="Master" contentType="audio">
      <Channel role="master"/>
    </Track>
    <Track id="t-pad" name="Pad" contentType="notes">
      <Channel role="regular"/>
    </Track>
    <Track id="t-empty" name="Empty Track" contentType="notes">
      <Channel role="regular"/>
    </Track>
    <Track id="t-synth" name="Synth" contentType="notes">
      <Channel role="regular"/>
    </Track>
    <Track id="t-folder-child" name="Arp" contentType="notes">
      <Channel role="regular"/>
    </Track>
    <Track id="t-vox" name="Vox" contentType="audio">
      <Channel role="regular"/>
    </Track>
  </Structure>
  <Arrangement>
    <Lanes timeUnit="beats">
      <Lanes track="t-pad">
        <Clips>
          <Clip name="Pad Intro" time="8" duration="8" playStart="4" contentTimeUnit="beats">
            <Notes>
              <Note time="4" duration="1" key="60" vel="0.8"/>
              <Note time="6" duration="2" key="64" vel="0.8"/>
              <Note time="8" duration="1" key="67" vel="0.8"/>
            </Notes>
          </Clip>
          <Clip name="Pad Muted" time="16" duration="4" contentTimeUnit="beats">
            <Notes>
              <Note time="0" duration="2" key="72" vel="0.9"/>
            </Notes>
          </Clip>
        </Clips>
      </Lanes>
      <Lanes track="t-synth">
        <Clips>
          <Clip name="Synth Clip" time="0" duration="4" contentTimeUnit="beats">
            <Notes>
              <Note time="0" duration="1" key="48" vel="0.7"/>
              <Note time="1" duration="1" key="55" vel="0.7"/>
            </Notes>
          </Clip>
        </Clips>
      </Lanes>
      <Lanes track="t-folder-child">
        <Clips>
          <Clip name="Arp Clip" time="0" duration="4" contentTimeUnit="beats">
            <Notes>
              <Note time="0" duration="1" key="76" vel="0.7"/>
            </Notes>
          </Clip>
        </Clips>
      </Lanes>
      <Lanes track="t-vox">
        <Clips>
          <Clip name="Vox Hook" time="10" duration="4" contentTimeUnit="beats">
            <Audio duration="2.0" sampleRate="44100" channels="2">
              <File external="false" path="audio/vox.wav"/>
            </Audio>
          </Clip>
        </Clips>
      </Lanes>
    </Lanes>
  </Arrangement>
</Project>
"""
        with zipfile.ZipFile(dawproject_path, "w") as archive:
            archive.writestr("project.xml", dp_xml)
            archive.writestr("audio/vox.wav", b"RIFF" + b"\x00" * 40)

        # Companion Studio One .song with x:id attributes (no xmlns:x declared, matching real S1)
        song_xml = """<?xml version="1.0" encoding="UTF-8"?>
<Song>
  <List x:id="Tracks">
    <FolderTrack trackID="folder-1" name="Muted Folder" mute="1"/>
    <MediaTrack name="Pad" mediaType="Music" timeFormat="2">
      <UID x:id="channelID" uid="{pad-ch}"/>
      <List x:id="Events">
        <MusicPart name="Pad Intro" start="8" length="8" offset="4" clipID="clip-pad-1"/>
        <MusicPart name="Pad Muted" start="16" length="4" offset="0" mute="1" clipID="clip-pad-2"/>
      </List>
    </MediaTrack>
    <MediaTrack name="Empty Track" mediaType="Music" timeFormat="2">
      <UID x:id="channelID" uid="{empty-ch}"/>
      <List x:id="Events"/>
    </MediaTrack>
    <MediaTrack name="Synth" mediaType="Music" timeFormat="2">
      <UID x:id="channelID" uid="{synth-ch}"/>
      <List x:id="Events">
        <MusicPart name="Synth Clip" start="0" length="4" offset="0" clipID="clip-synth-1"/>
      </List>
    </MediaTrack>
    <MediaTrack name="Arp" mediaType="Music" timeFormat="2" parentFolder="folder-1">
      <UID x:id="channelID" uid="{arp-ch}"/>
      <List x:id="Events">
        <MusicPart name="Arp Clip" start="0" length="4" offset="0" clipID="clip-arp-1"/>
      </List>
    </MediaTrack>
    <MediaTrack name="Vox" mediaType="Audio" timeFormat="0">
      <UID x:id="channelID" uid="{vox-ch}"/>
      <List x:id="Events">
        <AudioEvent name="Vox Hook" start="5.0" length="2.0" offset="0" mute="1"/>
      </List>
    </MediaTrack>
  </List>
</Song>
"""
        musictrack_xml = """<?xml version="1.0" encoding="UTF-8"?>
<MusicTrackDevice>
  <MusicTrackChannel mute="1">
    <UID x:id="uniqueID" uid="{pad-ch}"/>
  </MusicTrackChannel>
  <MusicTrackChannel mute="0">
    <UID x:id="uniqueID" uid="{synth-ch}"/>
    <Connection x:id="instrumentOut" objectID="{synth-out-ch}/output"/>
  </MusicTrackChannel>
  <MusicTrackChannel mute="0">
    <UID x:id="uniqueID" uid="{arp-ch}"/>
  </MusicTrackChannel>
</MusicTrackDevice>
"""
        audiomixer_xml = """<?xml version="1.0" encoding="UTF-8"?>
<AudioMixer>
  <AudioSynthChannel mute="1">
    <UID x:id="uniqueID" uid="{synth-out-ch}"/>
  </AudioSynthChannel>
  <AudioTrackChannel mute="1">
    <UID x:id="uniqueID" uid="{vox-ch}"/>
  </AudioTrackChannel>
</AudioMixer>
"""
        mediapool_xml = """<?xml version="1.0" encoding="UTF-8"?>
<MediaPool>
  <MusicClip mediaID="clip-pad-1">
    <Url url="media:///Performances/pad1.musicx"/>
  </MusicClip>
  <MusicClip mediaID="clip-synth-1">
    <Url url="media:///Performances/synth1.musicx"/>
  </MusicClip>
</MediaPool>
"""
        pad1_musicx = _encode_ubjson(
            {
                "events": [
                    {"start": 4.0, "length": 1.0, "pitch": 60, "mute": 1},
                    {"start": 6.0, "length": 2.0, "pitch": 64},
                    {"start": 8.0, "length": 1.0, "pitch": 67, "mute": 1},
                ]
            }
        )
        # Note at beat 0 omits "start" key, just like real Studio One .musicx files
        synth1_musicx = _encode_ubjson(
            {
                "events": [
                    {"length": 1.0, "pitch": 48, "mute": 1},
                    {"start": 1.0, "length": 1.0, "pitch": 55},
                ]
            }
        )
        with zipfile.ZipFile(song_path, "w") as archive:
            archive.writestr("Song/song.xml", song_xml)
            archive.writestr("Song/mediapool.xml", mediapool_xml)
            archive.writestr("Devices/musictrackdevice.xml", musictrack_xml)
            archive.writestr("Devices/audiomixer.xml", audiomixer_xml)
            archive.writestr("Performances/pad1.musicx", pad1_musicx)
            archive.writestr("Performances/synth1.musicx", synth1_musicx)

        return dawproject_path, song_path

    def test_auto_extracts_studio_one_track_clip_and_note_mutes_into_splicex(self):
        dawproject_path, song_path = self._build_companion_song_pair()
        self.assertEqual(find_companion_song(dawproject_path), song_path.resolve())

        parsed = parse_studio_one_mutes(song_path, tempo_bpm=120.0)
        self.assertEqual(len(parsed.tracks), 5)

        out_dir = self.root / "out-s1"
        result = export_project(dawproject_path, out_dir, generate_splicex=True)
        self.assertEqual(result["studio_one_song"], "DemoSong.song")
        summary = result["mute_summary"]
        self.assertEqual(summary["muted_tracks"], 4)  # Pad, Synth (via synthOut), Arp (via folder), Vox
        self.assertEqual(summary["muted_clips"], 2)  # Pad Muted + Vox Hook (timeFormat="0")
        self.assertEqual(summary["muted_notes"], 3)  # Pad key 60 & 67 + Synth key 48 (omitted start)

        data = json.loads(
            gzip.decompress((out_dir / "DemoSong.splicex").read_bytes())
        )
        proj = data["playground"]["steamProjectState"]["project"]
        tracks = {t["name"]: t for t in proj["structure"]}
        for name in ("Pad", "Synth", "Arp", "Vox"):
            self.assertTrue(
                tracks[name]["channel"]["mute"]["value"],
                f"Expected track {name!r} to be muted",
            )

        lanes = {l["track"]: l["clips"] for l in proj["arrangement"]["lanes"]["lanes"]}
        pad_clips = lanes[tracks["Pad"]["id"]]
        self.assertIs(pad_clips[0]["enable"], True)
        self.assertIs(pad_clips[1]["enable"], False)
        pad_notes = pad_clips[0]["content"]["notes"]
        self.assertIs(pad_notes[0]["enable"], False)  # key 60
        self.assertNotIn("enable", pad_notes[1])  # key 64
        self.assertIs(pad_notes[2]["enable"], False)  # key 67

        synth_notes = lanes[tracks["Synth"]["id"]][0]["content"]["notes"]
        self.assertIs(synth_notes[0]["enable"], False)  # key 48 (start omitted in .musicx)
        self.assertNotIn("enable", synth_notes[1])  # key 55

        vox_clips = lanes[tracks["Vox"]["id"]]
        self.assertEqual(len(vox_clips), 1)
        self.assertIs(vox_clips[0]["enable"], False)

        # Standalone .mid for Pad skips muted notes (60, 67) AND muted clip (72)
        pad_midi = next((out_dir / "midi").glob("*pad*.mid")).read_bytes()
        self.assertEqual(_midi_note_pitches(pad_midi), [64])

    def test_can_disable_auto_companion_song_detection(self):
        dawproject_path, _ = self._build_companion_song_pair()
        out_dir = self.root / "out-no-s1"
        result = export_project(
            dawproject_path,
            out_dir,
            generate_splicex=True,
            auto_studio_one_song=False,
        )
        self.assertIsNone(result["studio_one_song"])
        self.assertEqual(result["mute_summary"]["muted_tracks"], 0)
        self.assertEqual(result["mute_summary"]["muted_clips"], 0)
        self.assertEqual(result["mute_summary"]["muted_notes"], 0)


if __name__ == "__main__":
    unittest.main()
