import gzip
import json
import math
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from dawproject_exporter import export_project
from splicex_project import _scanned_vst3_plugins


def _make_vst3_preset(plugin_id: str, comp: bytes = b"comp-state") -> bytes:
    comp_offset = 48
    list_offset = comp_offset + len(comp)
    return (
        b"VST3"
        + struct.pack("<I", 1)
        + plugin_id.encode("ascii")
        + struct.pack("<Q", list_offset)
        + comp
        + b"List"
        + struct.pack("<I", 1)
        + b"Comp"
        + struct.pack("<QQ", comp_offset, len(comp))
    )


def _make_vst2_fbch(fx_id_4cc: bytes, payload: bytes = b"vst2-state") -> bytes:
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


def _midi_events(midi: bytes) -> list[tuple[int, int, tuple[int, int]]]:
    track_length = int.from_bytes(midi[18:22], "big")
    payload = midi[22 : 22 + track_length]
    offset = 0
    tick = 0
    events: list[tuple[int, int, tuple[int, int]]] = []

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
        elif status & 0xF0 in (0x80, 0x90, 0xB0, 0xE0):
            d1, d2 = payload[offset : offset + 2]
            offset += 2
            events.append((tick, status, (d1, d2)))
    return events


class AutomationExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        _scanned_vst3_plugins.cache_clear()
        self._cache_patcher = patch(
            "splicex_project._create_plugin_cache_dir", return_value=None
        )
        self._cache_patcher.start()

    def tearDown(self):
        self._cache_patcher.stop()
        _scanned_vst3_plugins.cache_clear()
        self.temp.cleanup()

    def test_exports_channel_mix_volume_pan_mute_and_vst3_automation(self):
        serum_id = "56535458667358736572756D00000000"
        saturn_id = "8D067533D8A0491DBAA36C064C6ABBFB"
        xml = f"""<?xml version="1.0"?>
<Project version="1.0">
  <Application name="Studio One" version="6.5.2"/>
  <Transport><Tempo value="120"/></Transport>
  <Structure>
    <Channel id="ch-master" role="master">
      <Volume id="p-mvol" unit="linear" min="0" max="3.1622" value="0.501187"/>
      <Pan id="p-mpan" unit="normalized" min="0" max="1" value="0.5"/>
    </Channel>
    <Track id="t-1" name="Serum" contentType="notes">
      <Channel id="ch-1" role="regular">
        <Volume id="p-vol" unit="linear" min="0" max="3.1622" value="0.5"/>
        <Pan id="p-pan" unit="normalized" min="0" max="1" value="0.75"/>
        <Mute id="p-mute" value="false"/>
        <Devices>
          <Vst3Plugin id="d-serum" loaded="true" deviceID="{serum_id}"
            deviceName="Serum" deviceVendor="Xfer Records" deviceRole="instrument">
            <Enabled id="p-sen" value="true"/>
            <Parameters>
              <RealParameter id="p-cutoff" parameterID="45" name="Fil Cutoff #45"
                min="0" max="1" unit="normalized" value="0.38"/>
            </Parameters>
            <State external="false" path="plugins/serum.vstpreset"/>
          </Vst3Plugin>
          <Vst3Plugin id="d-saturn" loaded="true" deviceID="{saturn_id}"
            deviceName="Saturn 2" deviceVendor="FabFilter" deviceRole="audioFX">
            <Enabled id="p-fben" value="true"/>
            <Parameters>
              <RealParameter id="p-mix" parameterID="5" name="Mix"
                min="0" max="1" unit="normalized"/>
            </Parameters>
            <State external="false" path="plugins/saturn.vstpreset"/>
          </Vst3Plugin>
        </Devices>
      </Channel>
    </Track>
  </Structure>
  <Arrangement>
    <Lanes timeUnit="beats">
      <Lanes track="ch-master">
        <Points id="pts-mvol" name="Volume" unit="linear">
          <Target parameter="p-mvol"/>
          <RealPoint time="0" value="1.0" interpolation="linear"/>
          <RealPoint time="8" value="1.0" interpolation="linear"/>
        </Points>
      </Lanes>
      <Lanes track="t-1">
        <Clips>
          <Clip name="Lead" time="0" duration="16" contentTimeUnit="beats">
            <Lanes>
              <Notes>
                <Note time="0" duration="4" key="60" vel="0.8"/>
              </Notes>
              <Points unit="normalized">
                <Target expression="channelController" channel="0" controller="64"/>
                <RealPoint time="0" value="1.0" interpolation="hold"/>
                <RealPoint time="4" value="0.0" interpolation="hold"/>
              </Points>
              <Points unit="normalized">
                <Target expression="pitchBend" channel="0"/>
                <RealPoint time="2" value="0.75" interpolation="linear"/>
              </Points>
            </Lanes>
          </Clip>
        </Clips>
        <Points id="pts-vol" name="Volume" unit="linear">
          <Target parameter="p-vol"/>
          <RealPoint time="0" value="1.0" interpolation="linear"/>
          <RealPoint time="4" value="3.98107" interpolation="linear"/>
          <RealPoint time="8" value="0.0" interpolation="linear"/>
        </Points>
        <Points id="pts-pan" name="Pan L/R" unit="normalized">
          <Target parameter="p-pan"/>
          <RealPoint time="0" value="0.25" interpolation="hold"/>
          <RealPoint time="4" value="0.75" interpolation="linear"/>
        </Points>
        <Points id="pts-mute" name="Mute">
          <Target parameter="p-mute"/>
          <BoolPoint time="0" value="false"/>
          <BoolPoint time="8" value="true"/>
        </Points>
        <Points id="pts-cutoff" name="Fil Cutoff #45" unit="normalized">
          <Target parameter="p-cutoff"/>
          <RealPoint time="0" value="0.2" interpolation="linear"/>
          <RealPoint time="4" value="0.2" interpolation="linear"/>
          <RealPoint time="4" value="0.9" interpolation="linear"/>
        </Points>
        <Points id="pts-mix" name="Mix" unit="normalized">
          <Target parameter="p-mix"/>
          <RealPoint time="0" value="0.5" interpolation="linear"/>
          <RealPoint time="8" value="1.0" interpolation="linear"/>
        </Points>
        <Points id="pts-fben" name="Bypass">
          <Target parameter="p-fben"/>
          <BoolPoint time="0" value="true"/>
          <BoolPoint time="4" value="false"/>
        </Points>
      </Lanes>
    </Lanes>
  </Arrangement>
</Project>
"""
        source = self.root / "AutoVst3.dawproject"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("project.xml", xml)
            archive.writestr("plugins/serum.vstpreset", _make_vst3_preset(serum_id))
            archive.writestr("plugins/saturn.vstpreset", _make_vst3_preset(saturn_id))

        cache_dir = self.root / "PluginCache"
        cache_dir.mkdir()
        serum_bin = self.root / "Serum.vst3"
        serum_bin.write_bytes(b"serum")
        saturn_bin = self.root / "Saturn2.vst3"
        saturn_bin.write_bytes(b"saturn")
        (cache_dir / "scanned_plugins.json").write_text(
            json.dumps(
                {
                    "plugins": [
                        {
                            "format": "VST3",
                            "name": "Serum",
                            "manufacturer": "Xfer Records",
                            "path": str(serum_bin),
                            "pluginId": serum_id,
                            "isInstrument": True,
                        },
                        {
                            "format": "VST3",
                            "name": "Saturn 2",
                            "manufacturer": "FabFilter",
                            "path": str(saturn_bin),
                            "pluginId": saturn_id,
                            "isInstrument": False,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        out_dir = self.root / "out-vst3"
        _scanned_vst3_plugins.cache_clear()
        with patch("splicex_project._create_plugin_cache_dir", return_value=cache_dir):
            result = export_project(source, out_dir, generate_splicex=True)

        self.assertEqual(result["automation_summary"]["splicex_automation_lanes"], 7)
        self.assertEqual(result["automation_summary"]["midi_expression_events"], 3)

        data = json.loads(gzip.decompress((out_dir / "AutoVst3.splicex").read_bytes()))
        pg = data["playground"]
        proj = pg["steamProjectState"]["project"]
        tracks = {t["name"]: t for t in proj["structure"]}

        # Static channel mix (dB volume & bipolar pan)
        master = tracks["Master"]
        self.assertAlmostEqual(master["channel"]["volume"]["value"], -6.0, places=2)
        serum_track = tracks["Serum"]
        self.assertAlmostEqual(
            serum_track["channel"]["volume"]["value"],
            20.0 * math.log10(0.5),
            places=2,
        )
        self.assertAlmostEqual(serum_track["channel"]["pan"]["value"], 0.5, places=4)

        # Check devices received automated parameters with exact pluginParameterId
        serum_dev = serum_track["channel"]["devices"][0]
        saturn_dev = serum_track["channel"]["devices"][1]
        self.assertEqual(len(serum_dev["parameters"]), 1)
        self.assertEqual(serum_dev["parameters"][0]["pluginParameterId"], "45")
        self.assertAlmostEqual(serum_dev["parameters"][0]["value"], 0.38, places=4)
        self.assertEqual(len(saturn_dev["parameters"]), 1)
        self.assertEqual(saturn_dev["parameters"][0]["pluginParameterId"], "5")
        self.assertAlmostEqual(saturn_dev["parameters"][0]["value"], 0.5, places=4)

        # Inspect generated points lanes
        points_lanes = [
            l for l in proj["arrangement"]["lanes"]["lanes"] if l.get("type") == "points"
        ]
        self.assertEqual(len(points_lanes), 7)
        by_target = {l["target"]["parameter"]: l for l in points_lanes}

        # Master volume 1.0 linear gain (0 dB) -> exact 0.5 in Splice Create
        mvol_lane = by_target[master["channel"]["volume"]["id"]]
        self.assertAlmostEqual(mvol_lane["points"][0]["value"], 0.5, places=6)

        # Track volume: 1.0 gain (0 dB)->0.5, +12 dB->1.0, 0.0 gain (-60 dB)->0.0
        vol_pts = by_target[serum_track["channel"]["volume"]["id"]]["points"]
        self.assertAlmostEqual(vol_pts[0]["value"], 0.5, places=6)
        self.assertAlmostEqual(vol_pts[1]["value"], 1.0, places=4)
        self.assertAlmostEqual(vol_pts[2]["value"], 0.0, places=6)

        # Pan hold expansion: (0, 0.25) hold -> (3.9999, 0.25), (4, 0.75)
        pan_pts = by_target[serum_track["channel"]["pan"]["id"]]["points"]
        self.assertEqual(len(pan_pts), 3)
        self.assertAlmostEqual(pan_pts[1]["time"], 3.9999, places=4)
        self.assertAlmostEqual(pan_pts[1]["value"], 0.25, places=6)

        # Mute uses boolPoint
        mute_pts = by_target[serum_track["channel"]["mute"]["id"]]["points"]
        self.assertEqual(mute_pts[0]["type"], "boolPoint")
        self.assertIs(mute_pts[0]["value"], False)
        self.assertIs(mute_pts[1]["value"], True)

        # Vertical jump on Serum Fil Cutoff: (0,0.2), (4,0.2), (4,0.9) -> (0,0.2), (3.9999,0.2), (4,0.9)
        cutoff_pts = by_target[serum_dev["parameters"][0]["id"]]["points"]
        self.assertEqual([p["time"] for p in cutoff_pts], [0.0, 3.9999, 4.0])
        self.assertEqual([p["value"] for p in cutoff_pts], [0.2, 0.2, 0.9])

        # Device enabled lane targets device.enabled.id
        en_pts = by_target[saturn_dev["enabled"]["id"]]["points"]
        self.assertEqual(en_pts[0]["type"], "boolPoint")
        self.assertIs(en_pts[1]["value"], False)

        # automationState populated for UI visibility
        auto_state = pg["automationState"]
        for lane in points_lanes:
            self.assertEqual(
                auto_state["laneViewModels"][lane["id"]],
                {"enabled": True, "visible": True},
            )
        self.assertIn(serum_track["id"], auto_state["selectedParameters"])

        # Exported .mid includes CC 64 and Pitch Bend events
        midi_bytes = next((out_dir / "midi").glob("*.mid")).read_bytes()
        events = _midi_events(midi_bytes)
        cc_events = [e for e in events if e[1] == 0xB0]
        pb_events = [e for e in events if e[1] == 0xE0]
        self.assertEqual(cc_events, [(0, 0xB0, (64, 127)), (4 * 960, 0xB0, (64, 0))])
        self.assertEqual(len(pb_events), 1)
        self.assertEqual(pb_events[0][0], 2 * 960)

    def test_migrated_studio_one_vst2_automation_unwraps_4099_offset_and_respects_song_mute(
        self,
    ):
        serum_vst3_id = "56535458667358736572756D00000000"
        serum_fxb = _make_vst2_fbch(b"XfsX", zlib.compress(b"serum-state" * 8))
        missing_fxb = _make_vst2_fbch(b"CNKS", b"kickstart-state")

        dp_xml = """<?xml version="1.0"?>
<Project version="1.0">
  <Application name="Studio One" version="6.5.2.97444"/>
  <Transport><Tempo value="120"/></Transport>
  <Structure>
    <Track id="t-1" name="Serum_x64" contentType="notes">
      <Channel id="ch-1" role="regular">
        <Devices>
          <Vst2Plugin id="d-1" loaded="true" deviceID="1483109208"
            deviceName="Serum_x64 5" deviceVendor="Xfer Records" deviceRole="instrument">
            <Enabled id="en-1" value="true"/>
            <Parameters>
              <RealParameter id="p-dly" parameterID="4223" name="Dly_Wet"
                min="0" max="1" unit="normalized"/>
            </Parameters>
            <State external="false" path="plugins/serum.fxb"/>
          </Vst2Plugin>
          <Vst2Plugin id="d-2" loaded="true" deviceID="1129204563"
            deviceName="Kickstart-64bit" deviceVendor="Nicky Romero" deviceRole="audioFX">
            <Enabled id="en-2" value="true"/>
            <Parameters>
              <RealParameter id="p-ks" parameterID="4115" name="Mix"
                min="0" max="1" unit="normalized"/>
            </Parameters>
            <State external="false" path="plugins/kickstart.fxb"/>
          </Vst2Plugin>
        </Devices>
      </Channel>
    </Track>
  </Structure>
  <Arrangement>
    <Lanes timeUnit="beats">
      <Lanes track="t-1">
        <Clips>
          <Clip name="Part" time="0" duration="8" contentTimeUnit="beats">
            <Notes><Note time="0" duration="2" key="60" vel="0.8"/></Notes>
          </Clip>
        </Clips>
        <Points id="pts-dly" name="Dly_Wet" unit="normalized">
          <Target parameter="p-dly"/>
          <RealPoint time="0" value="0.3" interpolation="linear"/>
          <RealPoint time="4" value="0.3" interpolation="linear"/>
          <RealPoint time="4" value="0.1" interpolation="linear"/>
        </Points>
        <Points id="pts-ks" name="Mix" unit="normalized">
          <Target parameter="p-ks"/>
          <RealPoint time="0" value="1.0" interpolation="linear"/>
        </Points>
      </Lanes>
    </Lanes>
  </Arrangement>
</Project>
"""
        song_xml = """<?xml version="1.0" encoding="UTF-8"?>
<Song>
  <List x:id="Tracks">
    <MediaTrack name="Serum_x64" mediaType="Music" timeFormat="2">
      <List x:id="Events">
        <MusicPart name="Part" start="0" length="8" offset="0"/>
      </List>
      <Attributes x:id="AutomationRegionList">
        <AutomationRegion title="Dly_Wet" identity="param:///Synths/{abc}/vst-p124" mute="1"/>
      </Attributes>
    </MediaTrack>
  </List>
</Song>
"""
        song_dir = self.root / "S1Vst2Auto"
        song_dir.mkdir()
        source = song_dir / "S1Vst2Auto.dawproject"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("project.xml", dp_xml)
            archive.writestr("plugins/serum.fxb", serum_fxb)
            archive.writestr("plugins/kickstart.fxb", missing_fxb)
        with zipfile.ZipFile(song_dir / "S1Vst2Auto.song", "w") as archive:
            archive.writestr("Song/song.xml", song_xml)

        cache_dir = self.root / "PluginCacheVst2Auto"
        cache_dir.mkdir()
        serum_bin = self.root / "Serum.vst3"
        serum_bin.write_bytes(b"serum")
        (cache_dir / "scanned_plugins.json").write_text(
            json.dumps(
                {
                    "plugins": [
                        {
                            "format": "VST3",
                            "name": "Serum",
                            "manufacturer": "Xfer Records",
                            "path": str(serum_bin),
                            "pluginId": serum_vst3_id,
                            "isInstrument": True,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        out_dir = self.root / "out-vst2-auto"
        _scanned_vst3_plugins.cache_clear()
        with patch("splicex_project._create_plugin_cache_dir", return_value=cache_dir):
            result = export_project(source, out_dir, generate_splicex=True)

        # Serum Dly_Wet exported (with 4223 - 4099 = 124!), Kickstart skipped with warning
        self.assertEqual(result["automation_summary"]["splicex_automation_lanes"], 1)
        self.assertEqual(result["mute_summary"]["muted_automation_lanes"], 1)
        self.assertTrue(
            any("Kickstart-64bit" in w and "Automation" in w for w in result["warnings"])
        )

        data = json.loads(
            gzip.decompress((out_dir / "S1Vst2Auto.splicex").read_bytes())
        )
        pg = data["playground"]
        proj = pg["steamProjectState"]["project"]
        track = next(t for t in proj["structure"] if t["name"] == "Serum_x64")
        dev = track["channel"]["devices"][0]
        self.assertEqual(dev["deviceName"], "Serum")
        self.assertEqual(dev["parameters"][0]["pluginParameterId"], "124")

        pts_lanes = [
            l for l in proj["arrangement"]["lanes"]["lanes"] if l.get("type") == "points"
        ]
        self.assertEqual(len(pts_lanes), 1)
        lane = pts_lanes[0]
        self.assertEqual(lane["target"]["parameter"], dev["parameters"][0]["id"])
        # Disabled by Studio One .song AutomationRegion mute="1"
        self.assertIs(lane["enabled"], False)
        self.assertEqual(
            pg["automationState"]["laneViewModels"][lane["id"]],
            {"enabled": False, "visible": True},
        )


if __name__ == "__main__":
    unittest.main()
