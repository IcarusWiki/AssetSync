import json

import pytest

np = pytest.importorskip("numpy")

from assetsync import sounds  # noqa: E402


def tone(seconds: float, level: float) -> "np.ndarray":
    t = np.arange(int(seconds * sounds.RATE)) / sounds.RATE
    wave = (np.sin(2 * np.pi * 440 * t) * level * 32767).astype(np.int16)
    return np.column_stack([wave, wave])


def padded(sound, before: int, after: int):
    return np.concatenate([np.zeros((before, 2), np.int16), sound, np.zeros((after, 2), np.int16)])


def test_trim_removes_silence_at_both_ends_only():
    sound = tone(0.5, 0.3)
    gap = np.zeros((4800, 2), np.int16)
    trimmed = sounds.trim(padded(np.concatenate([sound, gap, sound]), 9000, 7000))
    assert abs(len(trimmed) - (2 * len(sound) + 4800)) < 50


def test_trim_refuses_silence():
    with pytest.raises(sounds.SoundError, match="silent"):
        sounds.trim(np.zeros((1000, 2), np.int16))


def test_fingerprint_ignores_silence_length_but_not_the_sound():
    a = sounds.fingerprint(sounds.trim(padded(tone(0.5, 0.3), 100, 100)))
    assert a == sounds.fingerprint(sounds.trim(padded(tone(0.5, 0.3), 90000, 5)))
    assert a != sounds.fingerprint(sounds.trim(padded(tone(0.5, 0.31), 100, 100)))


def test_level_makes_quiet_and_loud_sounds_equal():
    quiet, loud = (sounds.level(tone(1, x)) for x in (0.05, 0.6))
    assert sounds.loudness(quiet) == pytest.approx(sounds.loudness(loud), abs=0.1)
    assert sounds.loudness(quiet) == pytest.approx(sounds.TARGET_DB, abs=0.1)


def test_level_never_clips():
    click = np.zeros((48000, 2), np.int16)
    click[100:110] = 20000
    assert np.abs(sounds.level(click)).max() <= sounds.PEAK


def test_level_handles_sounds_shorter_than_the_window():
    assert len(sounds.level(tone(0.05, 0.1))) == int(0.05 * sounds.RATE)


def test_file_name_is_the_event_name():
    assert sounds.file_name("event:/UI/Bestiary/CREATURES/UI_BESTIARY_CRE_WOLF") == "UI_BESTIARY_CRE_WOLF.ogg"


# --- the list of sounds and rendering them all ---------------------------------------------

GAME_PATH = "/Game/FMOD/Events/UI/Bestiary/CREATURES/{0}.{0}"


def bestiary(tmp_path, *sounds_of_rows):
    path = tmp_path / "D_BestiaryData.json"
    rows = [{"Name": f"C{i}", **({"CreatureSound": s} if s else {})} for i, s in enumerate(sounds_of_rows)]
    path.write_text(json.dumps({"Rows": rows}), encoding="utf-8-sig")
    return path


def test_events_lists_each_sound_once_and_skips_creatures_without_one(tmp_path):
    wolf, bear = GAME_PATH.format("UI_BESTIARY_CRE_WOLF"), GAME_PATH.format("UI_BESTIARY_CRE_BEAR")
    path = bestiary(tmp_path, wolf, None, "None", bear, wolf)
    assert sounds.bestiary_events(path) == [
        "event:/UI/Bestiary/CREATURES/UI_BESTIARY_CRE_BEAR",
        "event:/UI/Bestiary/CREATURES/UI_BESTIARY_CRE_WOLF",
    ]


@pytest.mark.parametrize("bad", ["/Game/Other/X.X", "/Game/FMOD/Events/UI/A B.A B", "/Game/FMOD/Events/../X.X"])
def test_events_refuses_paths_it_does_not_understand(tmp_path, bad):
    with pytest.raises(sounds.SoundError, match="sound path"):
        sounds.bestiary_events(bestiary(tmp_path, bad))


def test_events_refuses_two_events_that_would_share_a_file(tmp_path):
    with pytest.raises(sounds.SoundError, match="same name"):
        sounds.bestiary_events(bestiary(tmp_path, "/Game/FMOD/Events/A/X.X", "/Game/FMOD/Events/B/X.X"))


def test_events_refuses_a_bestiary_without_sounds(tmp_path):
    with pytest.raises(sounds.SoundError, match="no sounds"):
        sounds.bestiary_events(bestiary(tmp_path, None))


def test_render_all_writes_the_list_for_the_next_step(tmp_path):
    made = sounds.render_all(["event:/A/X", "event:/A/Y"], tmp_path / "out", lambda e: {"fingerprint": e[-1]})
    assert made == {"X": {"fingerprint": "X"}, "Y": {"fingerprint": "Y"}}
    assert json.loads((tmp_path / "out" / "sounds.json").read_text()) == made


def test_render_all_names_every_failure_and_writes_no_list(tmp_path):
    def make(event):
        if event != "event:/A/X":
            raise sounds.SoundError(f"{event} broke")
        return {}

    with pytest.raises(sounds.SoundError, match="(?s)A/Y broke.*A/Z broke"):
        sounds.render_all(["event:/A/X", "event:/A/Y", "event:/A/Z"], tmp_path / "out", make)
    assert not (tmp_path / "out" / "sounds.json").exists()


def test_render_all_refuses_a_folder_with_old_files(tmp_path):
    (tmp_path / "old.ogg").write_bytes(b"")
    with pytest.raises(sounds.SoundError, match="empty"):
        sounds.render_all(["event:/A/X"], tmp_path, lambda e: {})


def test_encode_ogg_with_the_library_from_the_soundfile_package(tmp_path):
    pytest.importorskip("_soundfile_data")
    out = tmp_path / "x.ogg"
    sounds.encode_ogg(tone(3, 0.1), out, sounds.find_sndfile(None))
    assert out.read_bytes()[:4] == b"OggS"
    assert out.stat().st_size > 5000
