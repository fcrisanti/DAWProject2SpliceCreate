import gzip
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from dawproject_exporter import ExportError
from dawproject_gui import export_batch, plan_exports


PROJECT_XML = """<Project>
  <Transport><Tempo value="120"/></Transport>
  <Structure>
    <Track id="track-1" name="Keys" contentType="notes"/>
    <Track id="track-2" name="Drums" contentType="audio"/>
  </Structure>
  <Arrangement><Lanes timeUnit="beats">
    <Lanes track="track-1"><Clips><Clip time="0" duration="1">
      <Notes><Note time="0" duration="1" key="60" vel="1"/></Notes>
    </Clip></Clips></Lanes>
    <Lanes track="track-2"><Clips><Clip name="Hit" time="1" duration="1">
      <Audio duration="0.25" sampleRate="44100" channels="2">
        <File external="false" path="audio/hit.wav"/>
      </Audio>
    </Clip></Clips></Lanes>
  </Lanes></Arrangement>
</Project>"""


class BatchPlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.output = self.root / "exports"
        self.output.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def make_project(self, directory, name):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("project.xml", PROJECT_XML)
            archive.writestr("audio/hit.wav", b"fixture-audio")
        return path

    def make_note_only_project(self, directory, name):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        xml = """<Project>
  <Transport><Tempo value="120"/></Transport>
  <Structure><Track id="track-1" name="Keys" contentType="notes"/></Structure>
  <Arrangement><Lanes timeUnit="beats">
    <Lanes track="track-1"><Clips><Clip time="0" duration="1">
      <Notes><Note time="0" duration="1" key="60" vel="1"/></Notes>
    </Clip></Clips></Lanes>
  </Lanes></Arrangement>
</Project>"""
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("project.xml", xml)
        return path

    def make_splicex_template(
        self,
        no_scenes=False,
        no_audio_clip=False,
        no_audio_track=False,
        map_state=False,
    ):
        def channel(identifier, role="regular"):
            return {
                "type": "channel",
                "id": identifier,
                "role": role,
                "audioChannels": 2,
                "volume": {"type": "realParameter", "id": identifier + "-volume", "value": 0},
                "pan": {"type": "realParameter", "id": identifier + "-pan", "value": 0},
                "mute": {"type": "boolParameter", "id": identifier + "-mute", "value": False},
                "solo": {"type": "boolParameter", "id": identifier + "-solo", "value": False},
                "destination": None,
                "devices": [],
                "sends": [],
            }

        master = {
            "type": "track",
            "id": "master",
            "name": "Master",
            "contentType": ["audio"],
            "channel": channel("master-channel", "master"),
            "color": "#888888",
        }
        audio_track = {
            "type": "track",
            "id": "audio-track",
            "name": "Audio",
            "contentType": ["audio"],
            "activeContentId": "audio-lane",
            "channel": channel("audio-channel"),
            "metadata": {"type": "metadata", "id": "audio-metadata"},
        }
        note_track = {
            "type": "track",
            "id": "note-track",
            "name": "Instrument",
            "contentType": ["notes"],
            "activeContentId": "note-lane",
            "channel": channel("note-channel"),
            "metadata": {"type": "metadata", "id": "note-metadata"},
        }
        audio_clip = {
            "type": "clip",
            "id": "audio-clip",
            "name": "Example audio",
            "contentTimeUnit": "beats",
            "time": 0,
            "duration": 4,
            "content": {
                "id": "audio-content",
                "type": "warps",
                "events": [],
                "content": {"type": "audio", "id": "audio-data"},
                "contentTimeUnit": "seconds",
            },
        }
        audio_clips = [] if no_audio_clip else [audio_clip]
        note_clip = {
            "type": "clip",
            "id": "note-clip",
            "name": "Example MIDI",
            "contentTimeUnit": "beats",
            "time": 0,
            "duration": 4,
            "content": {"type": "notes", "id": "notes-content", "notes": []},
        }
        project = {
            "type": "project",
            "id": "project",
            "name": "Template",
            "structure": [master, audio_track, note_track],
            "scenes": [] if no_scenes else [
                {
                    "type": "scene",
                    "id": "scene",
                    "name": "Scene",
                    "content": {"type": "lanes", "id": "scene-lanes", "lanes": []},
                }
            ],
            "sections": [] if no_scenes else [
                {
                    "type": "section",
                    "id": "section",
                    "name": "Section",
                    "content": [],
                }
            ],
            "arrangement": {
                "type": "arrangement",
                "id": "arrangement",
                "lanes": {
                    "type": "lanes",
                    "id": "arrangement-lanes",
                    "lanes": [
                        {
                            "id": "audio-lane",
                            "track": "audio-track",
                            "type": "clips",
                            "clips": audio_clips,
                        },
                        {
                            "id": "note-lane",
                            "track": "note-track",
                            "type": "clips",
                            "clips": [note_clip],
                        },
                    ],
                },
                "markers": {"type": "markers", "id": "markers", "markers": []},
            },
            "transport": {
                "type": "transport",
                "tempo": {"type": "realParameter", "id": "tempo", "value": 125},
                "timeSignature": {
                    "type": "timeSignatureParameter",
                    "id": "signature",
                    "numerator": 4,
                    "denominator": 4,
                },
                "looping": False,
                "useHostTransport": False,
                "stopPosition": {"type": "position", "value": 0, "timeUnit": "beats"},
                "loopStart": {"type": "position", "value": 0, "timeUnit": "beats"},
                "loopStop": {"type": "position", "value": 16, "timeUnit": "beats"},
            },
            "application": {"type": "application", "name": "steam", "version": "0.0.1"},
            "version": "21",
            "syncSettings": {"type": "syncSettings", "id": "sync"},
            "metadata": {"type": "metadata", "id": "metadata"},
        }
        if no_audio_track:
            project["structure"] = [
                track for track in project["structure"] if track["id"] != "audio-track"
            ]
            project["arrangement"]["lanes"]["lanes"] = [
                lane
                for lane in project["arrangement"]["lanes"]["lanes"]
                if lane["track"] != "audio-track"
            ]
        template = {
            "version": 2,
            "projectId": "template-project-id",
            "name": "Template",
            "createdAt": 0,
            "modifiedAt": 0,
            "playground": {
                "steamProjectState": {"project": project, "audition": {}},
                "trackViewModels": {},
                "automationState": {
                    "selectedParameters": {} if map_state else [],
                    "laneViewModels": {},
                    "extraLanes": {} if map_state else [],
                    "expandedTracks": [],
                    "foldedTracks": [],
                },
                "presets": {"devicePresets": {} if map_state else []},
                "view": {
                    "playheadBeat": 0,
                    "openClip": None,
                    "selectedClipIds": [],
                    "selectedTrackIds": [],
                },
            },
            "chat": {
                "timeline": [{"type": "greeting"}],
                "contextAssets": [{"id": "template-context"}],
                "templateMetadata": "preserved",
            },
            "chatHistory": [],
            "files": {},
        }
        path = self.root / "CreateTemplate.splicex"
        path.write_bytes(gzip.compress(json.dumps(template).encode("utf-8"), mtime=0))
        return path

    def test_plans_multiple_projects_as_separate_packages(self):
        first = self.make_project(self.root / "one", "First.dawproject")
        second = self.make_project(self.root / "two", "Second.dawproject")
        plan = plan_exports([first, second], self.output)
        self.assertEqual(
            plan,
            [
                (first.resolve(), (self.output / "First").resolve()),
                (second.resolve(), (self.output / "Second").resolve()),
            ],
        )

    def test_exports_multiple_projects_to_separate_packages(self):
        first = self.make_project(self.root / "one", "First.dawproject")
        second = self.make_project(self.root / "two", "Second.dawproject")
        outcomes = export_batch(plan_exports([first, second], self.output))
        self.assertEqual(len(outcomes), 2)
        self.assertTrue(all(error is None for _, _, error in outcomes))
        self.assertTrue((self.output / "First" / "manifest.json").is_file())
        self.assertTrue((self.output / "Second" / "manifest.json").is_file())
        self.assertEqual(len(list(self.output.glob("*/midi/*.mid"))), 2)

    def test_native_splicex_is_generated_from_read_only_template(self):
        project = self.make_project(self.root / "native", "NativeSong.dawproject")
        template = self.make_splicex_template()
        original_template = template.read_bytes()
        package = self.output / "NativeSong"
        result = export_batch(
            plan_exports([project], self.output),
            native_template=template,
        )
        self.assertIsNone(result[0][2])
        self.assertEqual(result[0][1]["native_splicex_file"], "NativeSong.splicex")
        self.assertEqual(template.read_bytes(), original_template)

        native_file = package / "NativeSong.splicex"
        data = json.loads(gzip.decompress(native_file.read_bytes()))
        native_project = data["playground"]["steamProjectState"]["project"]
        tracks = native_project["structure"]
        self.assertEqual([track["name"] for track in tracks], ["Master", "Keys", "Drums"])
        track_ids = {track["id"] for track in tracks}
        lane_ids = [lane["id"] for lane in native_project["arrangement"]["lanes"]["lanes"]]
        self.assertEqual(len(lane_ids), len(set(lane_ids)))
        self.assertEqual(
            {track["activeContentId"] for track in tracks if track.get("activeContentId")},
            set(lane_ids),
        )
        self.assertTrue(all(lane["track"] in track_ids for lane in native_project["arrangement"]["lanes"]["lanes"]))
        self.assertEqual(native_project["transport"]["tempo"]["value"], 120.0)
        lanes = native_project["arrangement"]["lanes"]["lanes"]
        note_clip = lanes[0]["clips"][0]
        self.assertEqual(len(note_clip["content"]["notes"]), 1)
        audio_clip = lanes[1]["clips"][0]
        audio_ref = audio_clip["content"]["content"]["file"]["path"]
        self.assertTrue((package / audio_ref).is_file())
        self.assertEqual(data["chat"]["timeline"], [])
        self.assertEqual(data["chat"]["contextAssets"], [])
        self.assertEqual(data["chat"]["templateMetadata"], "preserved")
        self.assertEqual(len(note_clip["content"]["notes"]), 1)
        audio_content = audio_clip["content"]["content"]
        self.assertEqual(audio_content["id"], audio_clip["metadata"]["uuid"])

    def test_generates_note_only_project_from_note_only_template(self):
        project = self.make_note_only_project(
            self.root / "note-only", "NoteOnly.dawproject"
        )
        template = self.make_splicex_template(no_audio_track=True, map_state=True)
        outcomes = export_batch(
            plan_exports([project], self.output),
            native_template=template,
        )
        self.assertIsNone(outcomes[0][2])
        package = self.output / "NoteOnly"
        data = json.loads(gzip.decompress((package / "NoteOnly.splicex").read_bytes()))
        native_project = data["playground"]["steamProjectState"]["project"]
        self.assertEqual([track["name"] for track in native_project["structure"]], ["Master", "Keys"])
        self.assertEqual(len(native_project["arrangement"]["lanes"]["lanes"][0]["clips"]), 1)
        playground = data["playground"]
        self.assertIsInstance(playground["automationState"]["selectedParameters"], dict)
        self.assertIsInstance(playground["automationState"]["extraLanes"], dict)
        self.assertIsInstance(playground["presets"]["devicePresets"], dict)

    def test_accepts_create_template_without_scenes_sections_or_audio_clip(self):
        project = self.make_project(self.root / "no-scenes", "Fallback.dawproject")
        template = self.make_splicex_template(no_scenes=True, no_audio_clip=True)
        outcomes = export_batch(
            plan_exports([project], self.output),
            native_template=template,
        )
        self.assertIsNone(outcomes[0][2])
        output = self.output / "Fallback"
        data = json.loads(gzip.decompress((output / "Fallback.splicex").read_bytes()))
        native_project = data["playground"]["steamProjectState"]["project"]
        self.assertEqual(len(native_project["scenes"]), 1)
        self.assertEqual(len(native_project["sections"]), 1)
        self.assertEqual(len(native_project["arrangement"]["lanes"]["lanes"][1]["clips"]), 1)

    def test_rejects_duplicate_package_names_before_export(self):
        first = self.make_project(self.root / "one", "Song.dawproject")
        second = self.make_project(self.root / "two", "Song.dawproject")
        with self.assertRaisesRegex(ExportError, "package name"):
            plan_exports([first, second], self.output)

    def test_rejects_existing_package_without_overwriting(self):
        project = self.make_project(self.root / "one", "Song.dawproject")
        (self.output / "Song").mkdir()
        with self.assertRaisesRegex(ExportError, "will not be overwritten"):
            plan_exports([project], self.output)


if __name__ == "__main__":
    unittest.main()
