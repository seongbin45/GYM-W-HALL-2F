"""마이크 소리 처리(recorder/micdsp.py)와 RAW 모드(recorder/wasapi_mode.py).

장치(제조사 APO)가 하던 일을 프로그램이 모든 장치에 똑같이 합니다. 실제 마이크·스피커 없이 합성 신호로
갈래를 모두 시험합니다(리눅스 CI). 실기 측정치는 micdsp.py 머리말과 docs/research/02-vad.md 에 있습니다.
"""

from __future__ import annotations

import time
import types
import wave

import pytest

np = pytest.importorskip("numpy")

from syncnote.recorder import micdsp as M  # noqa: E402

SR = 48000
rng = np.random.default_rng(7)


def _db(x):
    return 20 * np.log10(max(float(np.sqrt(np.mean(np.square(x)))), 1e-12))


def _run(dsp, x, block=4096, ref=None, ref_sig=None, t0=1000.0):
    """녹음 스레드처럼 블록을 넣습니다. ref_sig 가 있으면 같은 시각의 시스템 소리를 먼저 넣습니다."""
    out = []
    for i in range(0, len(x), block):
        if ref is not None:
            ref.push(ref_sig[i:i + block], t_end=t0 + min(i + block, len(x)) / SR)
        out.append(dsp.process(x[i:i + block]))
    out.append(dsp.flush())
    return np.concatenate(out)


def _stereo(m):
    return np.stack([m, m], axis=1).astype(np.float32)


# --- 길이·시각 ------------------------------------------------------------------
@pytest.mark.parametrize("n,block", [(48000, 4096), (12305, 4096), (1000, 4096), (100, 7), (30000, 1234)])
def test_output_has_the_same_length_and_timing_as_the_input(n, block):
    """처리본은 원본과 나란히 합쳐지므로 길이·시각이 같아야 합니다(어긋나면 화면과 소리가 밀림)."""
    d = M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=0)
    x = _stereo(0.5 * np.sin(np.arange(n) / 7.0))
    y = _run(d, x, block=block)
    assert len(y) == n
    if n > 8192:
        assert np.abs(y[2048:-2048] - x[2048:-2048, 0]).max() < 1e-5      # 완전 복원(처리 끔)


# --- 저음 차단 -------------------------------------------------------------------
def test_highpass_removes_hum_but_keeps_voice_band():
    """실측 방 소음의 92% 가 50~200Hz(51Hz 험). 말소리 대역(1kHz)은 그대로."""
    t = np.arange(SR * 2) / SR
    d = M.MicDSP(SR, highpass_hz=90, aec=False, ns_db=0)
    hum = _run(d, _stereo(0.1 * np.sin(2 * np.pi * 51 * t)))
    d = M.MicDSP(SR, highpass_hz=90, aec=False, ns_db=0)
    voice = _run(d, _stereo(0.1 * np.sin(2 * np.pi * 1000 * t)))
    assert _db(hum[SR // 2:]) < _db(0.1 * np.sin(2 * np.pi * 51 * t)) - 20
    assert abs(_db(voice[SR // 2:-SR // 4]) - _db(0.1 * np.sin(2 * np.pi * 1000 * t))) < 1


# --- 잡음 억제 -------------------------------------------------------------------
def test_stationary_noise_is_reduced_but_not_erased_and_bursts_survive():
    """꾸준한 소음은 줄이되(기본 20 dB) 바닥 아래로 지우지 않습니다 — 장치 처리는 84 dB 를 지워 비트 0 을
    만들었고, 그러면 작은 말소리가 잘리고 무음 판정이 고장과 구별되지 않았습니다."""
    n = SR * 10
    noise = (rng.standard_normal(n) * 0.003).astype(np.float32)             # -50 dBFS
    burst = np.zeros(n, np.float32)
    t = np.arange(SR) / SR
    burst[6 * SR:7 * SR] = 0.05 * np.sin(2 * np.pi * 440 * t) * np.sin(np.pi * t)   # 말소리 같은 덩어리
    d = M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=20)
    y = _run(d, _stereo(noise + burst))
    quiet = slice(3 * SR, 6 * SR)
    reduced = _db(noise[quiet]) - _db(y[quiet])
    assert 12 < reduced < 25                                                 # 줄였지만 바닥(20 dB) 근처까지만
    sl = slice(6 * SR + SR // 4, 7 * SR - SR // 4)
    assert abs(_db(y[sl]) - _db((noise + burst)[sl])) < 3                     # 큰 소리는 그대로


def test_noise_suppression_can_be_switched_off():
    noise = (rng.standard_normal(SR * 4) * 0.003).astype(np.float32)
    y = _run(M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=0), _stereo(noise))
    assert abs(_db(y[SR:]) - _db(noise[SR:])) < 0.5


# --- 빔포밍 ----------------------------------------------------------------------
def test_dead_channel_is_ignored_instead_of_halving_the_voice():
    """한쪽 채널만 살아 있는 USB 마이크·단자: 평균을 내면 소리가 6 dB 줄고 빈 채널 잡음이 섞입니다."""
    t = np.arange(SR * 2) / SR
    live = (0.1 * np.sin(2 * np.pi * 700 * t)).astype(np.float32)
    x = np.stack([live, np.zeros_like(live)], axis=1)
    y = _run(M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=0), x)
    assert abs(_db(y[SR // 2:-SR // 4]) - _db(live)) < 1


def test_small_delay_between_array_mics_does_not_notch_the_voice():
    """배열 마이크 두 개는 소리 방향에 따라 몇 샘플 어긋납니다(실측 0~7). 그냥 평균하면 7샘플에서
    3.4kHz 가 패입니다 — 주파수마다 위상을 맞춰 더합니다."""
    t = np.arange(SR * 3) / SR
    tone = (0.1 * np.sin(2 * np.pi * 3430 * t)).astype(np.float32)
    x = np.stack([tone, np.roll(tone, 7)], axis=1)
    y = _run(M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=0), x)
    plain = x.mean(axis=1)
    assert _db(plain[SR:]) < _db(tone) - 15                                  # 단순 평균은 거의 지워짐
    assert abs(_db(y[SR:-SR // 4]) - _db(tone)) < 2


# --- 에코 제거 -------------------------------------------------------------------
def _room(ref, delay_ms=110):
    k = int(delay_ms / 1000 * SR)
    h = np.zeros(k + 3000, np.float32)
    h[k:k + 3000] = rng.standard_normal(3000) * np.exp(-np.arange(3000) / 500) * 0.03
    return np.convolve(ref, h)[:len(ref)].astype(np.float32)


def test_echo_of_the_pc_speaker_is_removed_and_the_talker_kept():
    n = SR * 16
    ref = (np.convolve(rng.standard_normal(n), np.ones(8) / 8, "same") * 0.2).astype(np.float32)
    echo = _room(ref)
    noise = (rng.standard_normal(n) * 3e-4).astype(np.float32)
    talker = np.zeros(n, np.float32)
    t = np.arange(2 * SR) / SR
    talker[12 * SR:14 * SR] = 0.03 * np.sin(2 * np.pi * 300 * t) * (1 + np.sin(2 * np.pi * 3 * t))
    rb = M.RefBuffer(SR)
    d = M.MicDSP(SR, highpass_hz=0, ref=rb, started_at=1000.0)
    y = _run(d, _stereo(echo + noise + talker), ref=rb, ref_sig=_stereo(ref), t0=1000.0)
    late = slice(8 * SR, 12 * SR)
    assert _db(y[late]) < _db(echo[late]) - 20                               # 에코 20 dB 넘게 줄임
    keep = slice(12 * SR + SR // 4, 14 * SR - SR // 4)
    assert _db(y[keep]) > _db(talker[keep]) - 4                              # 동시에 말한 소리는 남김
    assert d.stats["echo_frames"] > 0


def test_without_playback_the_echo_canceller_does_nothing():
    """스피커로 나가는 소리가 없으면(-70 dBFS 아래) 배우지 않습니다 — 잡음으로 배우면 가중치가 터졌음
    (실측: 출력이 입력보다 36 dB 커짐)."""
    n = SR * 4
    mic = (rng.standard_normal(n) * 0.003).astype(np.float32)
    ref_sig = (rng.standard_normal(n) * 1e-5).astype(np.float32)             # 루프백의 아주 작은 잡음
    rb = M.RefBuffer(SR)
    d = M.MicDSP(SR, highpass_hz=0, ns_db=0, ref=rb, started_at=1000.0)
    y = _run(d, _stereo(mic), ref=rb, ref_sig=_stereo(ref_sig), t0=1000.0)
    assert abs(_db(y) - _db(mic)) < 0.5
    assert d.stats["echo_frames"] == 0


@pytest.mark.parametrize("delay_ms", [400, 700])
def test_late_echo_from_bluetooth_or_usb_speakers_is_found_and_removed(delay_ms):
    """에코 제거 필터는 250ms 만 봅니다. 그보다 늦게 오는 에코(USB·블루투스 스피커)는 지연을 재서(GCC-PHAT)
    기준을 늦춰 맞춥니다. 실측(실제 재생음 + 방 울림): 400ms 에서 -37.7 → -47.1, 600ms 에서 -32.4 → -44.9 dBFS."""
    n = SR * 14
    ref = (np.convolve(rng.standard_normal(n), np.ones(8) / 8, "same") * 0.2).astype(np.float32)
    echo = _room(ref, delay_ms=delay_ms)
    noise = (rng.standard_normal(n) * 3e-4).astype(np.float32)
    late = slice(10 * SR, 14 * SR)
    results = {}
    for est in (False, True):
        rb = M.RefBuffer(SR)
        d = M.MicDSP(SR, highpass_hz=0, ns_db=0, res=0.0, ref=rb, started_at=1000.0)
        if not est:
            d.delay = None
        y = _run(d, _stereo(echo + noise), ref=rb, ref_sig=_stereo(ref), t0=1000.0)
        results[est] = (_db(y[late]), d.stats.get("delay_ms"))
    assert results[False][0] > _db(echo[late]) - 3                # 추정 없이는 거의 못 뺌
    assert results[True][0] < _db(echo[late]) - 12                # 추정하면 뺌(재는 데 몇 초 걸림)
    assert results[True][1] == pytest.approx(delay_ms, abs=20)


def test_delay_estimator_stays_quiet_without_an_echo_path():
    est = M._DelayEstimator(SR)
    ref = (rng.standard_normal(SR * 8) * 0.1).astype(np.float32)
    mic = (rng.standard_normal(SR * 8) * 0.003).astype(np.float32)      # 에코 없음(방 소음만)
    got = [est.push(mic[i:i + 512], ref[i:i + 512]) for i in range(0, len(ref) - 512, 512)]
    assert all(v is None for v in got)


def test_mismatched_array_mics_are_calibrated_before_combining():
    """두 마이크 감도가 다르면(실제 부품 편차·손가락으로 가림) 단순 평균은 약한 쪽을 덜 반영합니다."""
    t = np.arange(SR * 3) / SR
    voice = (0.1 * np.sin(2 * np.pi * 600 * t)).astype(np.float32)
    x = np.stack([voice, 0.25 * voice], axis=1)                     # 오른쪽이 12 dB 약함
    y = _run(M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=0), x)
    mid = slice(SR, 2 * SR)
    expect = _db(np.sqrt((voice ** 2 + (0.25 * voice) ** 2) / 2))   # 두 채널 평균 세기
    assert abs(_db(y[mid]) - expect) < 1


def test_output_limiter_never_exceeds_full_scale():
    t = np.arange(SR) / SR
    loud = (1.3 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)
    y = _run(M.MicDSP(SR, highpass_hz=0, aec=False, ns_db=0), _stereo(loud))
    assert np.abs(y).max() <= 1.0
    assert np.abs(y).max() > 0.9                                     # 누르되 죽이지는 않음


def test_effect_report_is_empty_off_windows(monkeypatch):
    from syncnote.recorder import wasapi_mode as W

    monkeypatch.setattr(W.sys, "platform", "linux")
    assert W.endpoint_effects("마이크") is None
    assert W.describe_effects("마이크") == ""


def test_refbuffer_aligns_by_time_and_fills_missing_with_zeros():
    rb = M.RefBuffer(SR, keep_sec=1.0)
    rb.push(np.arange(SR, dtype=np.float32), t_end=101.0)                    # 샘플 0 = 100.0초
    assert rb.t0 == pytest.approx(100.0)
    assert np.array_equal(rb.read(10, 3), np.array([10, 11, 12], np.float32))
    assert np.array_equal(rb.read(SR - 1, 3), np.array([SR - 1, 0, 0], np.float32))
    rb.push(np.zeros(SR // 2, np.float32), t_end=101.5)
    assert rb.read(0, 2).tolist() == [0.0, 0.0]                              # 오래된 것은 버림(keep_sec)


def test_mic_waits_for_a_late_system_thread_then_gives_up():
    """마이크 스레드가 시스템 스레드보다 앞서면 같은 시각의 기준 소리가 아직 없습니다 — 잠깐 기다림."""
    rb = M.RefBuffer(SR)
    d = M.MicDSP(SR, ref=rb, started_at=1000.0)
    x = _stereo(np.zeros(4096, np.float32))
    assert len(d.process(x)) == 0                                            # 기준이 아직 안 옴
    rb.push(np.zeros((8192, 2), np.float32), t_end=1000.0 + 8192 / SR)
    assert len(d.process(np.zeros((0, 2), np.float32))) > 0                  # 오면 바로 처리
    d2 = M.MicDSP(SR, ref=M.RefBuffer(SR), started_at=1000.0)                 # 시스템 트랙이 죽었으면
    got = sum(len(d2.process(x)) for _ in range(10))
    assert got > 0                                                            # 0.5초 넘게 쌓이면 기준 없이 진행


# --- 설정 ------------------------------------------------------------------------
def _cfg(**over):
    return types.SimpleNamespace(get=lambda k, d=None: over.get(k, d))


def test_config_default_is_program_processing():
    assert M.from_config(_cfg()) == {"highpass_hz": 90.0, "aec": True, "ns_db": 20.0}
    assert M.from_config(_cfg(**{"recording.audio.mic_processing": "device"})) is None
    assert M.raw_capture(_cfg()) is True


@pytest.mark.parametrize("value", ["off", "OFF", False, "none", "raw"])
def test_switching_processing_off_also_turns_the_device_processing_off(value):
    """스위치를 끄면 프로그램 처리만이 아니라 장치(제조사) 처리도 끕니다 — 마이크가 받은 그대로(RAW)."""
    cfg = _cfg(**{"recording.audio.mic_processing": value})
    assert M.processing_mode(cfg) == "off"
    assert M.from_config(cfg) is None                 # 프로그램 처리 없음
    assert M.raw_capture(cfg) is True                 # 장치 처리도 끔


def test_device_mode_keeps_the_manufacturer_processing():
    cfg = _cfg(**{"recording.audio.mic_processing": "device"})
    assert M.processing_mode(cfg) == "device" and M.raw_capture(cfg) is False
    got = M.from_config(_cfg(**{"recording.audio.mic_dsp_aec": False, "recording.audio.mic_dsp_ns_db": 0}))
    assert got["aec"] is False and got["ns_db"] == 0.0


def test_raw_mode_is_a_no_op_off_windows(monkeypatch):
    from syncnote.recorder import wasapi_mode as W

    monkeypatch.setattr(W, "_installed", False)
    monkeypatch.setattr(W.sys, "platform", "linux")
    assert W.set_raw(True) is False
    assert W.set_raw(False) is False


# --- 녹음기 배선 -----------------------------------------------------------------
class _Rec:
    def __init__(self, sr, level):
        self.sr, self.level, self.t = sr, level, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def record(self, numframes):
        time.sleep(numframes / self.sr)
        x = self.level * np.sin(np.arange(self.t, self.t + numframes) / 9.0)
        self.t += numframes
        return _stereo(x)


class _Src:
    def __init__(self, level=0.2):
        self.level = level
        self.name = "fake"

    def recorder(self, samplerate, channels, blocksize):
        return _Rec(samplerate, self.level)


def test_mic_track_writes_a_processed_copy_next_to_the_raw_wav(tmp_path, monkeypatch):
    from syncnote.recorder import audio as A

    monkeypatch.setattr(A.devices, "resolve_system_source", lambda n, fallback=True: _Src(0.1))
    rec = A.AudioRecorder(out_dir=tmp_path, system_enabled=True, mic_enabled=True,
                          mic_source=_Src(0.2), stereo_mix_enabled=False,
                          mic_dsp={"highpass_hz": 90.0, "aec": True, "ns_db": 20.0})
    rec.start("seg")
    by = {t.track_name: t for t in rec.tracks}
    assert by["mic"].dsp is not None and by["system"].dsp is None
    assert by["system"].ref_out is not None and by["system"].ref_out is by["mic"].dsp.ref
    time.sleep(0.6)
    results = {r.name: r for r in rec.stop()}
    mic = results["mic"]
    assert mic.dsp_path is not None and mic.dsp_path.name == "seg.mic.dsp.wav"
    with wave.open(str(mic.path)) as a, wave.open(str(mic.dsp_path)) as b:
        assert a.getnframes() == b.getnframes() and b.getnchannels() == a.getnchannels()
    assert results["system"].dsp_path is None


def test_processing_failure_keeps_the_raw_recording(tmp_path):
    from syncnote.recorder.audio import AudioTrack

    class Boom:
        t0 = None

        def process(self, block):
            raise RuntimeError("처리 오류")

    track = AudioTrack("mic", _Src(0.2), tmp_path / "m.wav", dsp=Boom())
    track.start()
    time.sleep(0.4)
    track.stop()
    track.join(timeout=5)
    assert track.result.error is None and track.result.frames > 0
    assert track.result.dsp_path is None
    assert not (tmp_path / "m.dsp.wav").exists()
