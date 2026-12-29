import asyncio

import pytest

from app.hls import SEG_SEC, HlsManager, HlsSession, remux_command, transcode_command, vod_playlist


def test_vod_playlist_covers_duration():
    text = vod_playlist(10.5)
    assert text.count("#EXTINF") == 3
    assert "#EXTINF:2.500," in text and text.rstrip().endswith("#EXT-X-ENDLIST")


def _session(tmp_path, **kw):
    base = dict(id="s", source_id="x", abs_path="/media/a.mkv", mode="transcode", profile="h264-720", duration=60,
                video_codec="hevc", audio_codec="ac3", audio_index=1, dir=tmp_path)
    return HlsSession(**{**base, **kw})


def test_transcode_command_seeks_and_aligns(tmp_path):
    cmd = transcode_command(_session(tmp_path), 5, 0)
    assert cmd[cmd.index("-ss") + 1] == str(5 * SEG_SEC)
    assert cmd[cmd.index("-start_number") + 1] == "5"
    assert cmd[cmd.index("-output_ts_offset") + 1] == str(5 * SEG_SEC)
    assert "libx264" in cmd and "-ss" not in transcode_command(_session(tmp_path), 0, 0)


def test_remux_copies_video_and_converts_audio(tmp_path):
    cmd = remux_command(_session(tmp_path, mode="remux", profile="remux", video_codec="h264"), 0)
    assert cmd[cmd.index("-c:v") + 1] == "copy" and cmd[cmd.index("-c:a") + 1] == "aac"
    aac = remux_command(_session(tmp_path, mode="remux", profile="remux", video_codec="h264", audio_codec="aac"), 0)
    assert aac[aac.index("-c:a") + 1] == "copy"
    hevc = remux_command(_session(tmp_path, mode="remux", profile="remux"), 0)
    assert "fmp4" in hevc


def test_slots_and_session_ids(tmp_path):
    async def run():
        m = HlsManager(str(tmp_path / "hls"), max_transcodes=1, max_remux=1, threads=0)
        summary = {"duration_sec": 20, "video_codec": "h264", "tracks": []}
        sid1, sid2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
        await m.create(sid1, "src", "/nope.mkv", summary, "transcode", "h264-720")
        assert m.active_transcodes == 1
        await m.create(sid1, "src", "/nope.mkv", summary, "transcode", "h264-720")  # idempotent
        from app.hls import SlotsFull

        with pytest.raises(SlotsFull):
            await m.create(sid2, "src", "/nope.mkv", summary, "transcode", "h264-720")
        with pytest.raises(ValueError):
            await m.create("..", "src", "/nope.mkv", summary, "transcode", "h264-720")
        await m.close(sid1)
        assert m.active_transcodes == 0 and not (tmp_path / "hls" / sid1).exists()

    asyncio.run(run())


def test_requested_audio_track_wins_over_default():
    from app.hls import default_audio

    summary = {"tracks": [
        {"kind": "audio", "idx": 1, "codec": "ac3", "is_default": True},
        {"kind": "audio", "idx": 2, "codec": "aac", "is_default": False},
    ]}
    assert default_audio(summary) == (1, "ac3")
    assert default_audio(summary, 2) == (2, "aac")
    assert default_audio(summary, 9) == (1, "ac3")  # piste inconnue : celle par défaut


def test_external_subtitle_files_order_is_stable_and_scoped_to_the_video():
    from app.scanner import external_subtitle_files

    files = ["Film.mkv", "Film.fr.srt", "Film.en.forced.ass", "Film.srt", "Autre.fr.srt", "Film 2.fr.srt", "Film.fr.txt"]
    assert external_subtitle_files("Film", files) == ["Film.en.forced.ass", "Film.fr.srt", "Film.srt"]
    assert external_subtitle_files("Film", list(reversed(files))) == ["Film.en.forced.ass", "Film.fr.srt", "Film.srt"]
