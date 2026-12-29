"""Creature sounds: render the sounds of the game's bestiary to OGG files.

Uses the FMOD libraries that come with the game, so this part runs on Windows only and nothing
of the game's own files is stored here. soundsync.py then decides which sounds to upload.

    python -m assetsync.sounds --game-dir "D:\\...\\Icarus" --bestiary D_BestiaryData.json --out DIR

The game folder needs Content/FMOD/Desktop/<BANKS>.bank and Plugins/FMODStudio/Binaries/Win64.
"""

from __future__ import annotations

import argparse
import ctypes as C
import hashlib
import json
import os
import re
import sys
import tempfile
import wave
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import partial
from pathlib import Path

import numpy as np

RATE = 48000
LIST = "sounds.json"
EVENT_PATH = re.compile(r"/Game/FMOD/Events((?:/\w+)*/(\w+))\.\2")
# UI holds most creature events, SFX_Creatures the rest. Master and its strings are always needed.
BANKS = ("Master.strings", "Master", "UI", "SFX_Creatures")
# Events pick one of several recordings at random. A fixed seed always picks the same one.
SEED = 7
SILENCE = 30  # of 32767
TARGET_DB = -20.0
PEAK = 29204  # -1 dB
WINDOW = int(0.4 * RATE)
MAX_SECONDS = 20

FMOD_VERSION = 0x00020200
FMOD_OUTPUTTYPE_WAVWRITER_NRT = 5
FMOD_SPEAKERMODE_STEREO = 3
FMOD_STUDIO_INIT_SYNCHRONOUS_UPDATE = 4
FMOD_STUDIO_PLAYBACK_STOPPED = 2
BLOCK = 1024

SF_FORMAT_OGG_VORBIS = 0x200000 | 0x0060
SFM_WRITE = 0x20
SFC_SET_VBR_ENCODING_QUALITY = 0x1300


class SoundError(RuntimeError):
    pass


def bestiary_events(path: Path) -> list[str]:
    """The FMOD events of D_BestiaryData, each once: several creatures can share a sound."""
    events: dict[str, str] = {}
    for row in json.loads(path.read_text(encoding="utf-8-sig"))["Rows"]:
        asset = row.get("CreatureSound")
        if not asset or asset == "None":
            continue
        match = EVENT_PATH.fullmatch(asset)
        if not match:
            raise SoundError(f"{row['Name']}: unexpected sound path {asset}")
        event = f"event:{match[1]}"
        if events.setdefault(match[2], event) != event:
            raise SoundError(f"two events have the same name: {event}, {events[match[2]]}")
    if not events:
        raise SoundError(f"no sounds in {path.name}")
    return sorted(events.values())


def file_name(event: str) -> str:
    return event.rsplit("/", 1)[-1] + ".ogg"


def trim(samples: np.ndarray) -> np.ndarray:
    """Cut the silence at both ends. Its length depends on loading, so it isn't part of the sound."""
    loud = np.flatnonzero(np.abs(samples.astype(np.int32)).max(axis=1) > SILENCE)
    if not len(loud):
        raise SoundError("the sound is silent")
    return samples[loud[0] : loud[-1] + 1]


def fingerprint(samples: np.ndarray) -> str:
    return hashlib.sha256(samples.astype("<i2").tobytes()).hexdigest()


def loudness(samples: np.ndarray) -> float:
    """Level in dB of the loudest 0.4 seconds."""
    power = (samples.astype(np.float64) / 32768) ** 2
    total = np.concatenate([[0.0], np.cumsum(power.mean(axis=1))])
    window = min(WINDOW, len(samples))
    return float(10 * np.log10((total[window:] - total[:-window]).max() / window))


def level(samples: np.ndarray) -> np.ndarray:
    """Bring a sound to the common loudness, but never so far that it clips."""
    gain = 10 ** ((TARGET_DB - loudness(samples)) / 20)
    gain = min(gain, PEAK / int(np.abs(samples.astype(np.int32)).max()))
    return np.round(samples * gain).clip(-PEAK, PEAK).astype(np.int16)


class _AdvancedSettings(C.Structure):
    _fields_ = [
        ("cbSize", C.c_int),
        ("codecs", C.c_int * 7),
        ("ASIONumChannels", C.c_int),
        ("ASIOChannelList", C.c_void_p),
        ("ASIOSpeakerList", C.c_void_p),
        ("vol0virtualvol", C.c_float),
        ("defaultDecodeBufferSize", C.c_uint),
        ("profilePort", C.c_ushort),
        ("geometryMaxFadeTime", C.c_uint),
        ("distanceFilterCenterFreq", C.c_float),
        ("reverb3Dinstance", C.c_int),
        ("DSPBufferPoolSize", C.c_int),
        ("resamplerMethod", C.c_int),
        ("randomSeed", C.c_uint),
        ("maxConvolutionThreads", C.c_int),
        ("maxOpusCodecs", C.c_int),
    ]


def render(game_dir: Path, event: str, wav: Path) -> None:
    """Play one event into a WAV file, faster than real time and without a sound device.

    Every event gets its own FMOD system, so its random choice doesn't depend on earlier events.
    """
    libraries = game_dir / "Plugins/FMODStudio/Binaries/Win64"
    core = C.WinDLL(str(libraries / "fmod.dll"))
    studio = C.WinDLL(str(libraries / "fmodstudio.dll"))

    def check(result: int, step: str) -> None:
        if result:
            raise SoundError(f"{event}: FMOD error {result} while {step}")

    system, mixer = C.c_void_p(), C.c_void_p()
    check(studio.FMOD_Studio_System_Create(C.byref(system), C.c_uint(FMOD_VERSION)), "starting")
    try:
        check(studio.FMOD_Studio_System_GetCoreSystem(system, C.byref(mixer)), "starting")
        check(core.FMOD_System_SetOutput(mixer, FMOD_OUTPUTTYPE_WAVWRITER_NRT), "setting the output")
        settings = _AdvancedSettings(cbSize=C.sizeof(_AdvancedSettings))
        check(core.FMOD_System_GetAdvancedSettings(mixer, C.byref(settings)), "reading settings")
        settings.randomSeed = SEED
        check(core.FMOD_System_SetAdvancedSettings(mixer, C.byref(settings)), "setting the seed")
        check(core.FMOD_System_SetSoftwareFormat(mixer, RATE, FMOD_SPEAKERMODE_STEREO, 0), "setting the format")
        check(
            studio.FMOD_Studio_System_Initialize(
                system, 256, FMOD_STUDIO_INIT_SYNCHRONOUS_UPDATE, 0, C.c_char_p(str(wav).encode("utf-8"))
            ),
            "opening the output",
        )
        for bank in BANKS:
            path = game_dir / "Content/FMOD/Desktop" / f"{bank}.bank"
            handle = C.c_void_p()
            check(
                studio.FMOD_Studio_System_LoadBankFile(system, str(path).encode("utf-8"), 0, C.byref(handle)),
                f"loading {path.name}",
            )
        description, instance, state = C.c_void_p(), C.c_void_p(), C.c_int()
        check(studio.FMOD_Studio_System_GetEvent(system, event.encode(), C.byref(description)), "finding the event")
        check(studio.FMOD_Studio_EventDescription_LoadSampleData(description), "loading the recordings")
        check(studio.FMOD_Studio_System_FlushSampleLoading(system), "loading the recordings")
        check(studio.FMOD_Studio_EventDescription_CreateInstance(description, C.byref(instance)), "preparing")
        check(studio.FMOD_Studio_EventInstance_Start(instance), "playing")
        for _ in range(MAX_SECONDS * RATE // BLOCK):
            check(studio.FMOD_Studio_System_Update(system), "playing")
            check(studio.FMOD_Studio_EventInstance_GetPlaybackState(instance, C.byref(state)), "playing")
            if state.value == FMOD_STUDIO_PLAYBACK_STOPPED:
                break
        else:
            raise SoundError(f"{event}: still playing after {MAX_SECONDS} seconds")
    finally:
        studio.FMOD_Studio_System_Release(system)


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as file:
        if (file.getnchannels(), file.getsampwidth(), file.getframerate()) != (2, 2, RATE):
            raise SoundError(f"{path.name}: unexpected sound format")
        return np.frombuffer(file.readframes(file.getnframes()), "<i2").reshape(-1, 2)


class _SoundInfo(C.Structure):
    _fields_ = [("frames", C.c_int64)] + [
        (name, C.c_int) for name in ("samplerate", "channels", "format", "sections", "seekable")
    ]


def find_sndfile(given: Path | None) -> Path:
    """The library that writes OGG: the given one, else the one inside the `soundfile` package."""
    if given:
        return given
    try:
        import _soundfile_data
    except ImportError:
        raise SoundError("no OGG encoder: install the `sounds` extra or pass --sndfile") from None
    found = sorted(p for p in Path(_soundfile_data.__file__).parent.glob("*sndfile*") if p.is_file())
    if not found:
        raise SoundError("the soundfile package has no library for this system")
    return found[0]


def encode_ogg(samples: np.ndarray, out: Path, sndfile: Path, quality: float = 0.5) -> None:
    library = C.CDLL(str(sndfile))
    library.sf_open.restype = C.c_void_p
    library.sf_strerror.restype = C.c_char_p
    library.sf_writef_short.restype = C.c_int64
    info = _SoundInfo(samplerate=RATE, channels=2, format=SF_FORMAT_OGG_VORBIS)
    file = library.sf_open(str(out).encode("mbcs" if os.name == "nt" else "utf-8"), SFM_WRITE, C.byref(info))
    if not file:
        raise SoundError(f"cannot write {out.name}: {library.sf_strerror(None).decode()}")
    try:
        value = C.c_double(quality)
        library.sf_command(C.c_void_p(file), SFC_SET_VBR_ENCODING_QUALITY, C.byref(value), C.sizeof(value))
        data = np.ascontiguousarray(samples, dtype=np.int16)
        # In pieces: some versions of the Vorbis encoder crash on one long write.
        for start in range(0, len(data), 4096):
            piece = data[start : start + 4096]
            written = library.sf_writef_short(
                C.c_void_p(file), piece.ctypes.data_as(C.c_void_p), C.c_int64(len(piece))
            )
            if written != len(piece):
                raise SoundError(f"cannot write {out.name}")
    finally:
        library.sf_close(C.c_void_p(file))


def make_sound(event: str, *, game_dir: Path, out_dir: Path, sndfile: Path) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        wav = Path(folder) / "sound.wav"
        render(game_dir, event, wav)
        sound = trim(read_wav(wav))
    out = out_dir / file_name(event)
    encode_ogg(level(sound), out, sndfile)
    return {
        "fingerprint": fingerprint(sound),
        "seconds": round(len(sound) / RATE, 2),
        "bytes": out.stat().st_size,
    }


def render_all(events: list[str], out_dir: Path, make: Callable[[str], dict], jobs: int = 1) -> dict[str, dict]:
    """Render every event into ``out_dir`` and write the list, or name all failures and write none."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SoundError(f"{out_dir} is not empty")
    out_dir.mkdir(parents=True, exist_ok=True)
    made, errors = {}, []

    def collect(event: str, result: Callable[[], dict]) -> None:
        try:
            made[event.rsplit("/", 1)[-1]] = result()
        except SoundError as exc:
            errors.append(str(exc))

    if jobs == 1:
        for event in events:
            collect(event, partial(make, event))
    else:
        with ProcessPoolExecutor(jobs) as pool:
            waiting = {pool.submit(make, event): event for event in events}
            for future in as_completed(waiting):
                collect(waiting[future], future.result)
    if errors:
        raise SoundError("\n".join(sorted(errors)))
    made = dict(sorted(made.items()))
    (out_dir / LIST).write_text(json.dumps(made, indent=1) + "\n", encoding="utf-8", newline="\n")
    return made


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Render the bestiary's creature sounds to OGG.")
    parser.add_argument("--game-dir", type=Path, required=True, help="folder with Content and Plugins")
    parser.add_argument("--bestiary", type=Path, required=True, help="the game's D_BestiaryData.json")
    parser.add_argument("--out", type=Path, required=True, help="new or empty folder")
    parser.add_argument("--sndfile", type=Path, help="libsndfile (default: the soundfile package's)")
    parser.add_argument("--only", metavar="NAME", help="just this sound, e.g. UI_BESTIARY_CRE_WOLF")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    args = parser.parse_args(argv)
    try:
        events = bestiary_events(args.bestiary)
        if args.only:
            events = [e for e in events if e.endswith(f"/{args.only}")]
            if not events:
                raise SoundError(f"{args.only} is not in the bestiary")
        make = partial(make_sound, game_dir=args.game_dir, out_dir=args.out, sndfile=find_sndfile(args.sndfile))
        made = render_all(events, args.out, make, args.jobs)
    except SoundError as exc:
        sys.exit(str(exc))
    print(f"{len(made)} sounds, {sum(m['bytes'] for m in made.values()) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
