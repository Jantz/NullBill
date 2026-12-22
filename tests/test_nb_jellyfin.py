"""nb-jellyfin's own reading of the graphics (ansible/roles/jellyfin); the
role's check runs the rest against a real Jellyfin, without graphics."""

import subprocess

import pytest
from test_game_tools import load

DEVICE = "/dev/dri/renderD128"
# vainfo's own lines, of graphics with AV1 and without VP8.
ENTRIES = """libva info: va_openDriver() returns 0
vainfo: Driver version: Intel iHD driver for Intel(R) Gen Graphics
vainfo: Supported profile and entrypoints
      VAProfileNone                   :\tVAEntrypointVideoProc
      VAProfileMPEG2Main              :\tVAEntrypointVLD
      VAProfileH264High               :\tVAEntrypointVLD
      VAProfileH264High               :\tVAEntrypointEncSliceLP
      VAProfileVP8Version0_3          :\tVAEntrypointEncSlice
      VAProfileHEVCMain               :\tVAEntrypointVLD
      VAProfileHEVCMain10             :\tVAEntrypointVLD
      VAProfileVP9Profile0            :\tVAEntrypointVLD
      VAProfileAV1Profile0            :\tVAEntrypointVLD
"""


@pytest.fixture
def nb_jellyfin(monkeypatch):
    return load(monkeypatch, "jellyfin", "nb-jellyfin")


def set_up(nb_jellyfin, monkeypatch, said: str | Exception) -> dict:
    """What `encoding qsv` sends Jellyfin when vainfo says that."""
    sent = {}
    asked = []

    def run(command, **_):
        asked.append(command)
        if isinstance(said, Exception):
            raise said
        return subprocess.CompletedProcess(command, 0, said, "")

    def call(method, path, body=None, token=None):
        if method == "POST":
            sent.update(body)
        return {"HardwareAccelerationType": "none", "EncodingThreadCount": -1}

    monkeypatch.setattr(nb_jellyfin.subprocess, "run", run)
    monkeypatch.setattr(nb_jellyfin, "call", call)
    monkeypatch.setattr(nb_jellyfin, "read_secret", lambda path: "key")
    nb_jellyfin.encoding("qsv", DEVICE)
    assert asked == [["runuser", "-u", "jellyfin", "--", nb_jellyfin.VAINFO, "--display", "drm", "--device", DEVICE]]
    return sent


def test_jellyfin_decodes_on_the_graphics_what_their_driver_names(nb_jellyfin, monkeypatch, capsys):
    sent = set_up(nb_jellyfin, monkeypatch, ENTRIES)
    # VP8 is only encoded there, so it is no codec to count on.
    assert sent["HardwareDecodingCodecs"] == ["av1", "h264", "hevc", "mpeg2video", "vp9"]
    assert (sent["EnableDecodingColorDepth10Hevc"], sent["EnableDecodingColorDepth10Vp9"]) == (True, False)
    assert sent["HardwareAccelerationType"] == "qsv" and sent["EncodingThreadCount"] == -1
    assert capsys.readouterr().out == "changed\n"


@pytest.mark.parametrize("said", ["", "vaInitialize failed with error code -1\n", FileNotFoundError("vainfo")])
def test_without_the_drivers_answer_it_is_what_every_supported_generation_decodes(nb_jellyfin, monkeypatch, said):
    sent = set_up(nb_jellyfin, monkeypatch, said)
    assert sent["HardwareDecodingCodecs"] == ["h264", "hevc", "mpeg2video", "vp9"]
    assert sent["EnableDecodingColorDepth10Hevc"] and sent["EnableDecodingColorDepth10Vp9"]
