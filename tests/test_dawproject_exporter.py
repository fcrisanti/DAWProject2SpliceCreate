import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from dawproject_exporter import ExportError, export_project


FIXTURE_XML = """<?xml version="1.0"?>
<Project version="0.1">
  <Transport>
    <Tempo value="120"/>
    <TimeSignature numerator="3" denominator="4"/>
  </Transport>
  <Structure>
    <Track id="notes-1" name="Keys" contentType="notes"/>
    <Track id="audio-1" name="Drums" contentType="audio"/>
  </Structure>
  <Arrangement>
    <Lanes timeUnit="beats">
      <Lanes track="notes-1">
        <Clips>
          <Clip name="Keys A" time="4" duration="4" playStart="2" contentTimeUnit="beats">
            <Lanes><Notes>
              <Note time="1" duration="2" key="60" vel="0.8"/>
              <Note time="2" duration="2" key="64" vel="0.5"/>
              <Note time="7" duration="2" key="67" vel="0.9"/>
            </Notes></Lanes>
          </Clip>
        </Clips>
      </Lanes>
      <Lanes track="audio-1">
        <Clips>
          <Clip name="Drum hit" time="8" duration="1" contentTimeUnit="beats">
            <Audio><File external="false" path="audio/hit.wav"/></Audio>
          </Clip>
          <Clip name="Missing" time="9" duration="1" contentTimeUnit="beats">
            <Audio><File external="true" path="audio/missing.wav"/></Audio>
          </Clip>
        </Clips>
      </Lanes>
    </Lanes>
  </Arrangement>
</Project>
"""


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "fixture.dawproject"
        with zipfile.ZipFile(self.source, "w") as archive:
            archive.writestr("project.xml", FIXTURE_XML)
            archive.writestr("audio/hit.wav", b"fixture-audio")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _note_on_events(midi):
        track_length = int.from_bytes(midi[18:22], "big")
        payload = midi[22 : 22 + track_length]
        offset = 0
        tick = 0
        note_ons = []

        def read_vlq():
            nonlocal offset
            value = 0
            while True:
                byte = payload[offset]
                offset += 1
                value = (value << 7) | (byte & 0x7F)
                if byte < 0x80:
                    return value

        while offset < len(payload):
            tick += read_vlq()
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
                    note_ons.append((tick, pitch, velocity))
            else:
                raise AssertionError(f"Unexpected MIDI status byte: {status:#x}")
        return note_ons

    def test_dry_run_does_not_write_and_counts_effective_notes(self):
        output = self.root / "dry-run"
        result = export_project(self.source, output, dry_run=True)
        self.assertFalse(output.exists())
        self.assertEqual(result["note_tracks"], 1)
        self.assertEqual(result["note_events"], 2)
        self.assertEqual(result["audio_assets_to_copy"], 1)
        self.assertEqual(result["audio_assets_missing"], ["audio/missing.wav"])

    def test_exports_midi_audio_manifest_and_clip_positions(self):
        output = self.root / "package"
        result = export_project(self.source, output)
        self.assertEqual(result["audio_assets_copied"], 1)
        midi_files = list((output / "midi").glob("*.mid"))
        self.assertEqual(len(midi_files), 1)
        midi = midi_files[0].read_bytes()
        self.assertEqual(midi[:4], b"MThd")
        self.assertEqual(int.from_bytes(midi[12:14], "big"), 960)
        self.assertEqual(
            self._note_on_events(midi),
            [(4 * 960, 60, 102), (4 * 960, 64, 64)],
        )
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["tempo_bpm"], 120.0)
        self.assertEqual(manifest["time_signature"], {"numerator": 3, "denominator": 4})
        clips = manifest["tracks"][0]["clips"]
        self.assertEqual(clips[0]["midi_notes_exported"], 2)
        self.assertEqual(clips[0]["start_beat"], 4.0)
        self.assertEqual(
            (output / "media" / "audio" / "hit.wav").read_bytes(), b"fixture-audio"
        )
        self.assertIn("manual handoff", (output / "README.md").read_text(encoding="utf-8"))

    def test_rejects_unsafe_zip_member_paths(self):
        unsafe = self.root / "unsafe.dawproject"
        with zipfile.ZipFile(unsafe, "w") as archive:
            archive.writestr("project.xml", FIXTURE_XML)
            archive.writestr("../outside.txt", "no")
        with self.assertRaisesRegex(ExportError, "Unsafe archive path"):
            export_project(unsafe, self.root / "unsafe-output", dry_run=True)

    def test_external_audio_is_reported_without_reading_or_copying_it(self):
        output = self.root / "external-package"
        export_project(self.source, output)
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        audio_clip = manifest["tracks"][1]["clips"][1]
        self.assertEqual(audio_clip["audio_assets"][0]["status"], "external")
        self.assertIsNone(audio_clip["audio_assets"][0]["package_path"])
        self.assertFalse((output / "media" / "audio" / "missing.wav").exists())

    def test_refuses_to_overwrite_an_existing_destination(self):
        output = self.root / "existing"
        output.mkdir()
        with self.assertRaisesRegex(ExportError, "already exists"):
            export_project(self.source, output)


if __name__ == "__main__":
    unittest.main()
