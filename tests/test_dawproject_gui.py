import base64
import gzip
import json
import struct
import tempfile
import unittest
import zipfile
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from dawproject_exporter import ExportError
from dawproject_gui import export_batch, open_directory, plan_exports
from splicex_project import (
    _decode_juce_base64,
    _encode_juce_base64,
    _native_vst3_state_chunks,
    _scanned_vst3_plugins,
)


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
        _scanned_vst3_plugins.cache_clear()
        self._cache_patcher = patch(
            "splicex_project._create_plugin_cache_dir", return_value=None
        )
        self._cache_patcher.start()

    def tearDown(self):
        self._cache_patcher.stop()
        _scanned_vst3_plugins.cache_clear()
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

    def make_vst3_project(
        self,
        directory,
        name,
        device_name="Serum",
        plugin_id="56535458667358736572756D00000000",
        vendor="Xfer Records",
        compressed_state=True,
        device_role="instrument",
    ):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        component_state = bytes(range(256)) * 3
        controller_state = b"controller state fixture"
        component_chunk = (
            zlib.compress(component_state) if compressed_state else component_state
        )
        controller_chunk = (
            zlib.compress(controller_state) if compressed_state else controller_state
        )
        component_offset = 48
        controller_offset = component_offset + len(component_chunk)
        chunk_list_offset = controller_offset + len(controller_chunk)
        preset = (
            b"VST3"
            + struct.pack("<I", 1)
            + plugin_id.encode("ascii")
            + struct.pack("<Q", chunk_list_offset)
            + component_chunk
            + controller_chunk
            + b"List"
            + struct.pack("<I", 2)
            + b"Comp"
            + struct.pack("<QQ", component_offset, len(component_chunk))
            + b"Cont"
            + struct.pack("<QQ", controller_offset, len(controller_chunk))
        )
        xml = f"""<Project>
  <Transport><Tempo value="120"/></Transport>
  <Structure><Track id="track-1" name="Keys" contentType="notes">
    <Devices><Vst3Plugin id="device-1" loaded="true" deviceID="{plugin_id}"
      deviceName="{device_name}" deviceVendor="{vendor}" deviceRole="{device_role}">
      <State external="false" path="plugins/{device_name}.vstpreset"/>
    </Vst3Plugin></Devices>
  </Track></Structure>
  <Arrangement><Lanes timeUnit="beats">
    <Lanes track="track-1"><Clips><Clip time="0" duration="1">
      <Notes><Note time="0" duration="1" key="60" vel="1"/></Notes>
    </Clip></Clips></Lanes>
  </Lanes></Arrangement>
</Project>"""
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("project.xml", xml)
            archive.writestr(f"plugins/{device_name}.vstpreset", preset)
        return path, component_chunk, controller_chunk

    def make_splicex_template(
        self,
        no_scenes=False,
        no_audio_clip=False,
        no_audio_track=False,
        map_state=False,
        serum_device=False,
        repro_device=False,
        saturn_device=False,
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
        if serum_device:
            note_track["channel"]["devices"] = [
                {
                    "type": "device",
                    "id": "serum-device",
                    "pluginType": "vst3",
                    "deviceName": "Serum",
                    "deviceVendor": "Xfer Records",
                    "deviceRole": "instrument",
                    "pluginPath": r"C:\Program Files\Common Files\VST3\Serum.vst3",
                    "supportedIO": {
                        "midiIn": True,
                        "midiOut": False,
                        "audioIn": False,
                        "audioOut": True,
                    },
                    "enabled": {
                        "type": "boolParameter",
                        "id": "serum-enabled",
                        "value": True,
                    },
                    "loaded": False,
                    "parameters": [],
                    "pluginState": "template-state",
                }
            ]
        if repro_device:
            note_track["channel"]["devices"].append(
                {
                    "type": "device",
                    "id": "repro-device",
                    "pluginType": "vst3",
                    "deviceName": "Repro-1",
                    "deviceVendor": "u-he",
                    "deviceRole": "instrument",
                    "pluginPath": r"C:\Program Files\Common Files\VST3\Repro-1(x64).vst3",
                    "supportedIO": {
                        "midiIn": True,
                        "midiOut": False,
                        "audioIn": False,
                        "audioOut": True,
                    },
                    "enabled": {
                        "type": "boolParameter",
                        "id": "repro-enabled",
                        "value": True,
                    },
                    "loaded": False,
                    "parameters": [],
                    "pluginState": "template-state",
                }
            )
        if saturn_device:
            note_track["channel"]["devices"].append(
                {
                    "type": "device",
                    "id": "saturn-device",
                    "pluginType": "vst3",
                    "deviceName": "Saturn 2",
                    "deviceVendor": "FabFilter",
                    "deviceRole": "audioFX",
                    "pluginPath": r"C:\Program Files\Common Files\VST3\FabFilter\FabFilter Saturn 2.vst3",
                    "supportedIO": {
                        "midiIn": False,
                        "midiOut": False,
                        "audioIn": True,
                        "audioOut": True,
                    },
                    "enabled": {
                        "type": "boolParameter",
                        "id": "saturn-enabled",
                        "value": True,
                    },
                    "loaded": False,
                    "parameters": [
                        {
                            "id": "saturn-param-0",
                            "name": "Input Gain",
                            "pluginParameterId": "0",
                            "type": "realParameter",
                            "unit": "normalized",
                            "value": 0.5,
                            "min": 0,
                            "max": 1,
                        },
                        {
                            "id": "saturn-param-1",
                            "name": "Mix",
                            "pluginParameterId": "5",
                            "type": "realParameter",
                            "unit": "normalized",
                            "value": 0.75,
                            "min": 0,
                            "max": 1,
                        },
                    ],
                    "pluginState": "template-state",
                }
            )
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
        self.assertTrue((self.output / "First" / "First.splicex").is_file())
        self.assertTrue((self.output / "Second" / "Second.splicex").is_file())
        self.assertEqual(len(list(self.output.glob("*/midi/*.mid"))), 2)

    def test_generates_clean_splicex_without_any_template_file(self):
        project = self.make_project(self.root / "no-tpl", "NoTemplateSong.dawproject")
        outcomes = export_batch(plan_exports([project], self.output))
        self.assertIsNone(outcomes[0][2])
        self.assertEqual(outcomes[0][1]["native_splicex_file"], "NoTemplateSong.splicex")
        package = self.output / "NoTemplateSong"
        data = json.loads(
            gzip.decompress((package / "NoTemplateSong.splicex").read_bytes())
        )
        self.assertEqual(data["version"], 2)
        self.assertEqual(data["playground"]["dawStateVersion"], 8)
        native_project = data["playground"]["steamProjectState"]["project"]
        self.assertEqual(native_project["version"], "21")
        tracks = native_project["structure"]
        self.assertEqual([t["name"] for t in tracks], ["Master", "Keys", "Drums"])
        # Clean built-in tracks start at 0 dB volume with no leaked template state
        for track in tracks:
            self.assertEqual(track["channel"]["volume"]["value"], 0)
        audio_clip = native_project["arrangement"]["lanes"]["lanes"][1]["clips"][0]
        self.assertEqual(audio_clip["volume"]["value"], 0)
        self.assertEqual(audio_clip["pitchShift"]["value"], 0)
        self.assertTrue(
            (package / audio_clip["content"]["content"]["file"]["path"]).is_file()
        )

    def test_open_directory_launches_existing_folder_and_rejects_missing(self):
        missing = self.root / "does-not-exist"
        with self.assertRaisesRegex(ExportError, "does not exist"):
            open_directory(missing)
        with patch("dawproject_gui.os.startfile", create=True) as mock_start, patch(
            "dawproject_gui.subprocess.Popen"
        ) as mock_popen:
            opened = open_directory(self.output)
        self.assertEqual(opened, self.output.resolve())
        self.assertTrue(mock_start.called or mock_popen.called)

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

    def test_juce_base64_matches_native_create_vectors_and_roundtrips(self):
        self.assertEqual(_encode_juce_base64(b""), "0.")
        self.assertEqual(
            _encode_juce_base64(b"FFed\x00\x00\x00\x00\x00\x00\x80?"),
            "12.FYTYjA........3O",
        )
        self.assertEqual(
            _encode_juce_base64(b"VstW\x00\x00\x00\x08\x00\x00\x00\x01\x00\x00\x00\x00"),
            "16.VMGcWA...f....P.......",
        )
        for sample in (
            b"",
            b"a",
            b"ab",
            b"abc",
            b"FabF\x02\x00\x00\x00\x0f\x00\x00\x00Default Setting",
            bytes(range(256)),
            zlib.compress(b"Serum internal compressed state" * 10),
        ):
            encoded = _encode_juce_base64(sample)
            self.assertEqual(_decode_juce_base64(encoded), sample)

    def test_imports_matching_vst3_instrument_and_preserves_compressed_chunk(self):
        project, component_chunk, controller_chunk = self.make_vst3_project(
            self.root / "vst3", "Vst3Song.dawproject", compressed_state=True
        )
        template = self.make_splicex_template(serum_device=True)
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=Path(r"C:\Program Files\Common Files\VST3\Serum.vst3"),
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )
        self.assertIsNone(result[0][2])
        output = self.output / "Vst3Song"
        data = json.loads(gzip.decompress((output / "Vst3Song.splicex").read_bytes()))
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        self.assertEqual(len(note_track["channel"]["devices"]), 1)
        device = note_track["channel"]["devices"][0]
        self.assertEqual(device["deviceName"], "Serum")
        self.assertTrue(device["enabled"]["value"])
        self.assertEqual(
            device["pluginPath"],
            r"C:\Program Files\Common Files\VST3\Serum.vst3",
        )
        state = base64.b64decode(device["pluginState"])
        self.assertEqual(state[:4], b"VC2!")
        state_size = struct.unpack_from("<I", state, 4)[0]
        state_xml = ET.fromstring(state[8 : 8 + state_size])
        # Raw zlib-compressed bytes from the .vstpreset must be preserved intact (not inflated)
        self.assertEqual(
            _decode_juce_base64(state_xml.findtext("IComponent")),
            component_chunk,
        )
        self.assertEqual(
            _decode_juce_base64(state_xml.findtext("IEditController")),
            controller_chunk,
        )
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["tracks"][0]["plugins"][0]["embedded_preset"])

    def test_exports_raw_uncompressed_vst3_chunks_with_juce_base64(self):
        project, component_chunk, controller_chunk = self.make_vst3_project(
            self.root / "vst3-raw",
            "RawGeneric.dawproject",
            device_name="GenericSynth",
            plugin_id="00112233445566778899AABBCCDDEEFF",
            vendor="Test vendor",
            compressed_state=False,
        )
        template = self.make_splicex_template(serum_device=True)
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=Path(r"C:\Program Files\Common Files\VST3\Sylenth1.vst3"),
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )

        self.assertIsNone(result[0][2])
        output = self.output / "RawGeneric"
        data = json.loads(
            gzip.decompress((output / "RawGeneric.splicex").read_bytes())
        )
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        plugin_state = base64.b64decode(note_track["channel"]["devices"][0]["pluginState"])
        state_size = struct.unpack_from("<I", plugin_state, 4)[0]
        state_xml = ET.fromstring(plugin_state[8 : 8 + state_size])
        self.assertEqual(
            _decode_juce_base64(state_xml.findtext("IComponent")),
            component_chunk,
        )
        self.assertEqual(
            _decode_juce_base64(state_xml.findtext("IEditController")),
            controller_chunk,
        )

    def test_exports_vst3_audio_effect_with_template_role_and_parameters(self):
        project, component_chunk, controller_chunk = self.make_vst3_project(
            self.root / "saturn-effect",
            "Saturn.dawproject",
            device_name="Saturn 2",
            plugin_id="8D067533D8A0491DBAA36C064C6ABBFB",
            vendor="FabFilter",
            compressed_state=False,
            device_role="audioFX",
        )
        template = self.make_splicex_template(saturn_device=True)
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=Path(
                r"C:\Program Files\Common Files\VST3\FabFilter\FabFilter Saturn 2.vst3"
            ),
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )

        self.assertIsNone(result[0][2])
        output = self.output / "Saturn"
        data = json.loads(gzip.decompress((output / "Saturn.splicex").read_bytes()))
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        devices = note_track["channel"]["devices"]
        self.assertEqual(len(devices), 1)
        effect = devices[0]
        self.assertEqual(effect["deviceName"], "Saturn 2")
        self.assertEqual(effect["deviceRole"], "audioFX")
        self.assertEqual(effect["supportedIO"]["midiIn"], False)
        self.assertEqual(effect["supportedIO"]["audioIn"], True)
        self.assertEqual(
            [parameter["pluginParameterId"] for parameter in effect["parameters"]],
            ["0", "5"],
        )
        self.assertEqual(
            effect["pluginState"],
            _native_vst3_state_chunks(component_chunk, controller_chunk),
        )
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["tracks"][0]["plugins"][0]["role"], "audioFX")

    def test_exports_vst3_audio_effect_directly_without_matching_template_effect(self):
        project, component_chunk, controller_chunk = self.make_vst3_project(
            self.root / "vocodine-no-template",
            "VocodineNoTemplate.dawproject",
            device_name="Vocodine",
            plugin_id="ABCDEF019182FAEB427A62735663646E",
            vendor="Blezz Beats",
            compressed_state=False,
            device_role="audioFX",
        )
        template = self.make_splicex_template(saturn_device=True)
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=Path(r"C:\Program Files\Common Files\VST3\Vocodine.vst3"),
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )

        self.assertIsNone(result[0][2])
        output = self.output / "VocodineNoTemplate"
        data = json.loads(
            gzip.decompress((output / "VocodineNoTemplate.splicex").read_bytes())
        )
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        devices = note_track["channel"]["devices"]
        self.assertEqual(len(devices), 1)
        effect = devices[0]
        self.assertEqual(effect["deviceName"], "Vocodine")
        self.assertEqual(effect["deviceVendor"], "Blezz Beats")
        self.assertEqual(effect["deviceRole"], "audioFX")
        self.assertEqual(effect["parameters"], [])
        self.assertNotIn("automatedParameters", effect)
        self.assertEqual(effect["supportedIO"]["midiIn"], False)
        self.assertEqual(effect["supportedIO"]["audioIn"], True)
        self.assertEqual(
            effect["pluginState"],
            _native_vst3_state_chunks(component_chunk, controller_chunk),
        )

    def test_resolves_numbered_instances_and_skips_multiclass_secondary_via_cache(self):
        cache_dir = self.root / "PluginCache"
        cache_dir.mkdir()
        play_binary = self.root / "Play.vst3"
        play_binary.write_bytes(b"play")
        repro_binary = self.root / "Repro-1(x64).vst3"
        repro_binary.write_bytes(b"repro")
        (cache_dir / "scanned_plugins.json").write_text(
            json.dumps(
                {
                    "plugins": [
                        {
                            "format": "VST3",
                            "name": "Play",
                            "manufacturer": "East West",
                            "path": str(play_binary),
                            "pluginId": "ABCDEF019182FAEB2D45572D4577506C",
                            "uid": 256176233,
                        },
                        {
                            "format": "VST3",
                            "name": "Repro-1",
                            "manufacturer": "u-he",
                            "path": str(repro_binary),
                            "pluginId": "D39D5B69D6AF42FA1234567875525F31",
                            "uid": 1717814314,
                        },
                        {
                            "format": "VST3",
                            "name": "Repro-5",
                            "manufacturer": "u-he",
                            "path": str(repro_binary),
                            "pluginId": "D39D5B69D6AF42FA1234567875525F35",
                            "uid": 1717814318,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        (cache_dir / "engine_plugin_descriptions.xml").write_text(
            f'<STEAM_PLUGIN_DESCRIPTIONS version="2">'
            f'<ENTRY key="{repro_binary}::vst3">'
            f'<PLUGIN name="Repro-1" uniqueId="6663c42a"/>'
            f"</ENTRY></STEAM_PLUGIN_DESCRIPTIONS>",
            encoding="utf-8",
        )

        play_project, _, _ = self.make_vst3_project(
            self.root / "play-numbered",
            "PlayNumbered.dawproject",
            device_name="Play 2",
            plugin_id="ABCDEF019182FAEB2D45572D4577506C",
            vendor="East West",
        )
        repro5_project, _, _ = self.make_vst3_project(
            self.root / "repro5-multiclass",
            "Repro5Cache.dawproject",
            device_name="Repro-5 (2)",
            plugin_id="D39D5B69D6AF42FA1234567875525F35",
            vendor="u-he",
            compressed_state=False,
        )
        repro1_project, _, _ = self.make_vst3_project(
            self.root / "repro1-multiclass",
            "Repro1Cache.dawproject",
            device_name="Repro-1",
            plugin_id="D39D5B69D6AF42FA1234567875525F31",
            vendor="u-he",
            compressed_state=False,
        )
        template = self.make_splicex_template()

        _scanned_vst3_plugins.cache_clear()
        with patch("splicex_project._create_plugin_cache_dir", return_value=cache_dir):
            outcomes = export_batch(
                plan_exports(
                    [play_project, repro5_project, repro1_project], self.output
                ),
                native_template=template,
            )

        self.assertTrue(all(err is None for _, _, err in outcomes))
        play_data = json.loads(
            gzip.decompress((self.output / "PlayNumbered" / "PlayNumbered.splicex").read_bytes())
        )
        play_track = next(
            t
            for t in play_data["playground"]["steamProjectState"]["project"]["structure"]
            if t.get("name") == "Keys"
        )
        self.assertEqual(len(play_track["channel"]["devices"]), 1)
        self.assertEqual(play_track["channel"]["devices"][0]["deviceName"], "Play")
        self.assertEqual(play_track["channel"]["devices"][0]["pluginPath"], str(play_binary))

        repro5_data = json.loads(
            gzip.decompress((self.output / "Repro5Cache" / "Repro5Cache.splicex").read_bytes())
        )
        repro5_track = next(
            t
            for t in repro5_data["playground"]["steamProjectState"]["project"]["structure"]
            if t.get("name") == "Keys"
        )
        self.assertEqual(repro5_track["channel"]["devices"], [])
        self.assertTrue(
            any("multi-class VST3 bundle" in w for w in outcomes[1][1]["warnings"])
        )

        repro1_data = json.loads(
            gzip.decompress((self.output / "Repro1Cache" / "Repro1Cache.splicex").read_bytes())
        )
        repro1_track = next(
            t
            for t in repro1_data["playground"]["steamProjectState"]["project"]["structure"]
            if t.get("name") == "Keys"
        )
        self.assertEqual(len(repro1_track["channel"]["devices"]), 1)
        self.assertEqual(repro1_track["channel"]["devices"][0]["deviceName"], "Repro-1")

    def test_migrates_vst2_plugins_to_matching_installed_vst3_counterparts(self):
        def make_fbch(fx_id_4cc: bytes, payload: bytes) -> bytes:
            body = (
                b"FBCh"
                + struct.pack(">I", 2)
                + fx_id_4cc
                + struct.pack(">II", 1, 1)
                + b"\x00" * 128
                + struct.pack(">I", len(payload))
                + payload
            )
            return b"CcnK" + struct.pack(">I", len(body)) + body

        serum_payload = zlib.compress(b"serum vst2 state" * 20)
        serum_fxb = make_fbch(b"XfsX", serum_payload)
        soothe_payload = b'VC2!\x10\x00\x00\x00<SOOTHESETTINGS/>\x00'
        soothe_fxb = make_fbch(b"SthA", soothe_payload)
        vvv_payload = b"<ValhallaVintageVerb/>"
        vvv_fxb = make_fbch(b"vee3", vvv_payload)
        missing_fxb = make_fbch(b"CNKS", b"kickstart state")

        xml = """<Project>
  <Transport><Tempo value="120"/></Transport>
  <Structure><Track id="track-1" name="Synth" contentType="notes">
    <Devices>
      <Vst2Plugin id="d1" loaded="true" deviceID="1483109208" deviceName="Serum_x64 5"
        deviceVendor="Xfer Records" deviceRole="instrument">
        <State external="false" path="plugins/serum.fxb"/>
      </Vst2Plugin>
      <Vst2Plugin id="d2" loaded="true" deviceID="1400137793" deviceName="soothe64"
        deviceVendor="oeksound" deviceRole="audioFX">
        <State external="false" path="plugins/soothe.fxb"/>
      </Vst2Plugin>
      <Vst2Plugin id="d3" loaded="true" deviceID="1986356531" deviceName="ValhallaVintageVerb"
        deviceVendor="Valhalla DSP, LLC" deviceRole="audioFX">
        <State external="false" path="plugins/vvv.fxb"/>
      </Vst2Plugin>
      <Vst2Plugin id="d4" loaded="true" deviceID="1129204563" deviceName="Kickstart-64bit"
        deviceVendor="Nicky Romero" deviceRole="audioFX">
        <State external="false" path="plugins/kickstart.fxb"/>
      </Vst2Plugin>
    </Devices>
  </Track></Structure>
  <Arrangement><Lanes timeUnit="beats">
    <Lanes track="track-1"><Clips><Clip time="0" duration="1">
      <Notes><Note time="0" duration="1" key="60" vel="1"/></Notes>
    </Clip></Clips></Lanes>
  </Lanes></Arrangement>
</Project>"""
        source = self.root / "vst2-migrate" / "Vst2Migrate.dawproject"
        source.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("project.xml", xml)
            archive.writestr("plugins/serum.fxb", serum_fxb)
            archive.writestr("plugins/soothe.fxb", soothe_fxb)
            archive.writestr("plugins/vvv.fxb", vvv_fxb)
            archive.writestr("plugins/kickstart.fxb", missing_fxb)

        cache_dir = self.root / "PluginCacheVst2"
        cache_dir.mkdir()
        serum_bin = self.root / "Serum.vst3"
        serum_bin.write_bytes(b"serum")
        soothe_bin = self.root / "soothe64.vst3"
        soothe_bin.write_bytes(b"soothe")
        vvv_bin = self.root / "ValhallaVintageVerb.vst3"
        vvv_bin.write_bytes(b"vvv")
        (cache_dir / "scanned_plugins.json").write_text(
            json.dumps(
                {
                    "plugins": [
                        {
                            "format": "VST3",
                            "name": "Serum",
                            "manufacturer": "Xfer Records",
                            "path": str(serum_bin),
                            "pluginId": "56535458667358736572756D00000000",
                            "isInstrument": True,
                        },
                        {
                            "format": "VST3",
                            "name": "soothe",
                            "manufacturer": "oeksound",
                            "path": str(soothe_bin),
                            "pluginId": "ABCDEF019182FAEB4F656B5353746841",
                            "isInstrument": False,
                        },
                        {
                            "format": "VST3",
                            "name": "ValhallaVintageVerb",
                            "manufacturer": "Valhalla DSP, LLC",
                            "path": str(vvv_bin),
                            "pluginId": "5653547665653376616C68616C6C6176",
                            "isInstrument": False,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        template = self.make_splicex_template()
        _scanned_vst3_plugins.cache_clear()
        with patch("splicex_project._create_plugin_cache_dir", return_value=cache_dir):
            outcomes = export_batch(
                plan_exports([source], self.output),
                native_template=template,
            )

        self.assertIsNone(outcomes[0][2])
        data = json.loads(
            gzip.decompress((self.output / "Vst2Migrate" / "Vst2Migrate.splicex").read_bytes())
        )
        track = next(
            t
            for t in data["playground"]["steamProjectState"]["project"]["structure"]
            if t.get("name") == "Synth"
        )
        devices = track["channel"]["devices"]
        self.assertEqual([d["deviceName"] for d in devices], ["Serum", "soothe", "ValhallaVintageVerb"])
        self.assertEqual([d["deviceRole"] for d in devices], ["instrument", "audioFX", "audioFX"])

        def decode_comp(device):
            raw = base64.b64decode(device["pluginState"])
            size = struct.unpack_from("<I", raw, 4)[0]
            root = ET.fromstring(raw[8 : 8 + size])
            return _decode_juce_base64(root.findtext("IComponent"))

        # Serum & JUCE soothe use unwrapped FBCh payload; Steinberg-wrapped Valhalla uses VstW + FXB
        self.assertEqual(decode_comp(devices[0]), serum_payload)
        self.assertEqual(decode_comp(devices[1]), soothe_payload)
        self.assertEqual(
            decode_comp(devices[2]),
            b"VstW\x00\x00\x00\x08\x00\x00\x00\x01\x00\x00\x00\x00" + vvv_fxb,
        )
        warnings = outcomes[0][1]["warnings"]
        self.assertTrue(any("migrated to installed VST3 'Serum'" in w for w in warnings))
        self.assertTrue(any("Kickstart-64bit" in w and "no matching installed VST3" in w for w in warnings))

    def test_skips_repro5_when_template_only_identifies_repro1(self):
        project, component_state, controller_state = self.make_vst3_project(
            self.root / "repro-vst3",
            "Repro5.dawproject",
            device_name="Repro-5",
            plugin_id="D39D5B69D6AF42FA1234567875525F35",
            vendor="u-he",
            compressed_state=False,
        )
        template = self.make_splicex_template(repro_device=True)
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=None,
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )

        self.assertIsNone(result[0][2])
        output = self.output / "Repro5"
        data = json.loads(gzip.decompress((output / "Repro5.splicex").read_bytes()))
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        self.assertEqual(note_track["channel"]["devices"], [])
        self.assertTrue(
            any("Repro-5" in warning for warning in result[0][1]["warnings"])
        )

    def test_matches_vst3_by_class_id_when_display_name_differs(self):
        project, _, _ = self.make_vst3_project(
            self.root / "vst3-id-match", "Vst3IdMatch.dawproject", "Serum 2"
        )
        template = self.make_splicex_template(serum_device=True)
        bundle = self.root / "Serum.vst3"
        module_info = bundle / "Contents" / "moduleinfo.json"
        module_info.parent.mkdir(parents=True)
        module_info.write_text(
            '{"Compatibility":[{"New":"56535458667358736572756D00000000",'
            '"Old":[]}],"Classes":[{"CID":"56535458667358736572756D00000000"}]}',
            encoding="utf-8",
        )
        binary = bundle / "Contents" / "x86_64-win" / "Serum.vst3"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"fixture")
        template_data = json.loads(gzip.decompress(template.read_bytes()))
        note_template = next(
            track
            for track in template_data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Instrument"
        )
        note_template["channel"]["devices"][0]["pluginPath"] = str(bundle)
        template.write_bytes(
            gzip.compress(json.dumps(template_data).encode("utf-8"), mtime=0)
        )

        result = export_batch(
            plan_exports([project], self.output),
            native_template=template,
        )
        self.assertIsNone(result[0][2])
        output = self.output / "Vst3IdMatch"
        data = json.loads(gzip.decompress((output / "Vst3IdMatch.splicex").read_bytes()))
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        self.assertEqual(len(note_track["channel"]["devices"]), 1)
        self.assertEqual(note_track["channel"]["devices"][0]["deviceName"], "Serum")
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["tracks"][0]["plugins"][0]["embedded_preset"])
        self.assertFalse(any("no matching device" in warning for warning in manifest["warnings"]))

    def test_creates_generic_device_for_installed_vst3_missing_from_template(self):
        project, _, _ = self.make_vst3_project(
            self.root / "generic-vst3",
            "Generic.dawproject",
            device_name="Play",
            plugin_id="ABCDEF019182FAEB2D45572D4577506C",
            vendor="East West",
        )
        template = self.make_splicex_template(serum_device=True)
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=Path(r"C:\Program Files\Common Files\VST3\Play.vst3"),
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )
        self.assertIsNone(result[0][2])
        output = self.output / "Generic"
        data = json.loads(gzip.decompress((output / "Generic.splicex").read_bytes()))
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        self.assertEqual(len(note_track["channel"]["devices"]), 1)
        device = note_track["channel"]["devices"][0]
        self.assertEqual(device["deviceName"], "Play")
        self.assertEqual(device["deviceVendor"], "East West")
        self.assertEqual(device["pluginPath"], r"C:\Program Files\Common Files\VST3\Play.vst3")
        self.assertEqual(device["pluginType"], "vst3")
        raw_state = base64.b64decode(device["pluginState"])
        self.assertTrue(raw_state.startswith(b"VC2!"))
        self.assertEqual(device["parameters"], [])
        self.assertNotIn("automatedParameters", device)

    def test_skips_vst3_when_installed_plugin_path_is_ambiguous(self):
        project, _, _ = self.make_vst3_project(
            self.root / "unresolved-vst3", "Unresolved.dawproject"
        )
        template = self.make_splicex_template()
        with patch(
            "splicex_project._resolve_vst3_plugin_path",
            return_value=None,
        ):
            result = export_batch(
                plan_exports([project], self.output),
                native_template=template,
            )
        self.assertIsNone(result[0][2])
        output = self.output / "Unresolved"
        data = json.loads(gzip.decompress((output / "Unresolved.splicex").read_bytes()))
        note_track = next(
            track
            for track in data["playground"]["steamProjectState"]["project"]["structure"]
            if track.get("name") == "Keys"
        )
        self.assertEqual(note_track["channel"]["devices"], [])
        self.assertTrue(
            any(
                "could not be identified unambiguously" in warning
                for warning in json.loads(
                    (output / "manifest.json").read_text(encoding="utf-8")
                )["warnings"]
            )
        )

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
