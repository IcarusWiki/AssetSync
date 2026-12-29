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
