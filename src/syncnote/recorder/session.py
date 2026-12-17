"""녹화 세션 = 세그먼트 여러 개.

왜 세그먼트로 쪼개나:
  1) GitHub 릴리스 에셋 상한 2GiB 를 자연스럽게 피합니다.
  2) 3시간 녹화 도중 노트북이 꺼져도 앞부분은 살아남습니다.
  3) 전사를 세그먼트 단위로 병렬/순차 처리할 수 있습니다.
  4) 녹화가 끝나는 즉시 조금씩 업로드할 수 있습니다.

대가:
  세그먼트 사이에 1초 안팎의 공백이 생깁니다. 강의 녹화에서는
  문제가 되지 않지만, 음악이나 연속 측정에는 맞지 않습니다.

다중 모니터 녹화:
  recording.video.monitors = [1, 2] 처럼 목록을 적으면 각 모니터를
  독립 프로세스로 동시에 녹화해 별도 파일로 저장합니다.
  파일명은 <stem>_mon1.<container>, <stem>_mon2.<container> 형식입니다.
  monitors 가 비어 있으면 기존 단일 monitor 설정을 그대로 씁니다.
"""

from __future__ import annotations

import os
import queue
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..logging_setup import get as get_logger
from ..paths import Layout, safe_name
from . import autogain, devices
from .audio import AudioRecorder
from .mux import MuxInput, mux
from .video import VideoRecorder

log = get_logger("recorder.session")


@dataclass
class Segment:
    index: int
    path: Path
    started_at: datetime
    seconds: float
    audio_tracks: list[str] = field(default_factory=list)
    wav_paths: dict[str, Path] = field(default_factory=dict)
    # 장치 무음으로 중단된 세그먼트. 로컬에는 두되 올리지는 않습니다 —
    # 소리 없는 영상이 백업된 것처럼 보이면 안 됩니다.
    broken: bool = False
    # 합치기가 실패해 path 와 함께 '따로' 올릴 파일들(올리는 순서대로, tracks.json 이 맨 뒤).
    # separate.py 참고. 정상이면 비어 있습니다.
    extra_files: list[Path] = field(default_factory=list)
    # 다른 드라이브의 암호 컨테이너(vault.py)에 쓴 세그먼트면 그 이름과 이번에 마운트된 뿌리.
    # 드라이브 글자는 마운트할 때마다 바뀌므로 경로를 오래 쥐지 않습니다.
    vault: str = ""
    vault_root: Path | None = None

    @property
    def upload_files(self) -> list[Path]:
        return [self.path, *[p for p in self.extra_files if p != self.path]]


_UNSET = object()

# 녹화 핫패스에서 ffmpeg 자동설치 타임아웃(초) — 느린 네트워크가 정해진 시각 녹화를 오래 막지
# 않게 짧게. 그리고 실패하면 이 프로세스에서 다시 시도하지 않는다(매 수업 2분씩 낭비 방지 —
# record schedule 은 하루 종일 한 프로세스로 돌며 수업마다 run() 한다).
_HOT_PATH_FFMPEG_TIMEOUT = 120
_ffmpeg_provision_tried = False


@dataclass
class SessionResult:
    label: str
    started_at: datetime
    ended_at: datetime | None = None
    directory: Path | None = None
    segments: list[Segment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_seconds(self) -> float:
        return sum(s.seconds for s in self.segments)

    def summary(self) -> str:
        mins = self.total_seconds / 60
        return (f"{self.label}: 세그먼트 {len(self.segments)}개, "
                f"총 {mins:.1f}분, 폴더 {self.directory}")


def _dsp_or_raw(track) -> Path:
    """합칠 마이크 소리: 프로그램이 처리한 것(micdsp)이 있으면 그것, 없으면 원본 WAV."""
    dsp = getattr(track, "dsp_path", None)
    return Path(dsp) if dsp and Path(dsp).exists() else track.path


def _join_vault_threads(threads, wait_s: float = 300.0) -> None:
    """프로세스가 끝날 때(녹화는 이미 멈춤): 암호 컨테이너 만들기·해제 뒷정리를 잠시 기다림."""
    deadline = time.time() + wait_s
    for t in threads:
        if t.is_alive():
            t.join(max(0.0, deadline - time.time()))
    if any(t.is_alive() for t in threads):
        log.warning("암호 컨테이너 뒷정리가 %.0f초 안에 안 끝났습니다(지킴이가 다시)", wait_s)


class RecordingSession:
    def __init__(
        self,
        cfg,
        layout: Layout,
        label: str,
        *,
        course=None,
        stop_on_silence: bool = False,
        video_not_before: float = 0.0,
        realtime_queue: queue.Queue | None = None,
        on_segment_done: Callable[[Segment], None] | None = None,
        meta=None,
    ) -> None:
        self.cfg = cfg
        self.layout = layout
        self.label = safe_name(label)
        # 파일 안에 넣을 메타데이터(recorder.meta.RecordingMeta). 안 주면 최소한
        # 이름·시각·'수동' 만이라도 남깁니다 — 모든 녹화 파일에 항상 남기는 것이 원칙.
        if meta is None:
            from .meta import RecordingMeta

            meta = RecordingMeta(label=label, trigger="manual")
        self.meta = meta
        # 이 녹화가 어느 과목인지. None 이면 과목 폴더 없이 예전 경로 그대로고,
        # 업로드도 하지 않습니다(어느 레포로 갈지 모르므로).
        self.course = course
        # 긴 무음을 경고할지(예약·감지 녹화). 어느 경우든 무음 때문에 녹화를 멈추거나
        # 업로드를 막지 않습니다 — 경고만 합니다(이름은 예전 그대로).
        self.stop_on_silence = bool(stop_on_silence)
        # 화면 캡처를 이 시각(epoch 초) 전에는 시작하지 않습니다.
        # pre-roll 이 수업 시작 2분 전부터 녹화를 켜는데, 그 2분 동안
        # 강의실 PC 앞에 앉은 사람의 화면이 그대로 찍혀 업로드됩니다.
        # 소리는 그때부터 받고(수업이 일찍 시작해도 안 놓치려고),
        # 화면만 정시에 시작합니다. mux 가 -itsoffset 으로 맞춥니다.
        self.video_not_before = float(video_not_before or 0.0)
        # 마이크는 세션당 한 번만 고릅니다. _UNSET 은 '아직 안 골랐다'
        # 이고 None 은 '골랐는데 쓸 게 없다' 입니다. 둘을 섞으면 매
        # 세그먼트마다 다시 시험해 그때마다 1.5초씩 소리가 빕니다.
        self._mic_source: object = _UNSET
        self._mic_fallback_count = 0
        # 마이크 소리 처리: "program"(기본) = 장치 처리를 끄고(RAW) 프로그램이 모든 장치에 똑같이
        # (micdsp.py), "device" = 예전처럼 장치(제조사 APO) 처리를 그대로 녹음.
        from . import micdsp, wasapi_mode
        self.mic_dsp = micdsp.from_config(cfg)
        # "off" 도 RAW — 스위치를 끄면 프로그램 처리와 함께 장치(제조사) 처리도 끕니다.
        wasapi_mode.set_raw(micdsp.raw_capture(cfg))
        self.use_vad = bool(cfg.get("recording.audio.use_vad", False))
        self._vad_detector = None
        if self.use_vad:
            try:
                from .vad import SileroVADDetector

                self._vad_detector = SileroVADDetector(cfg.get("recording.audio.vad_model_path", ""))
            except Exception as exc:
                log.warning("VAD 감지기 초기화 실패(진폭 판정으로 폴백): %s", exc)

        # 무음 경고 시점(초). 예전에는 여기서 녹화를 멈추고(stop) 업로드를 막았지만(abort),
        # 무음이어도 녹화·업로드는 계속합니다(조용한 시간·마이크 늦게 꽂음·장치 고장도
        # 기록은 남아야 함). 키 이름은 기존 config.toml 과 맞추려고 그대로 둡니다.
        self.silence_stop_sec = float(cfg.get("recording.audio.silence_stop_sec", 900))
        self.silence_abort_sec = float(cfg.get("recording.audio.silence_abort_sec", 3600))
        self._silence_warned: str | None = None
        # 마이크가 전 구간 무음이면(죽은/음소거/잘못된 장치) 다음 세그먼트에서 다른 장치로 전환.
        # 끝없이 바꾸지 않도록 현재(무음) 장치를 누적 제외하고 상한을 둔다.
        self._mic_silence_switches = 0
        self._mic_silent_streak = 0
        self._silent_excludes: set[str] = set()
        # 무음 시간은 트랙(세그먼트)마다 처음부터 셉니다. 세그먼트가 바뀌어도 이어서 세려고
        # '앞 세그먼트 끝까지 이어진 무음' 을 들고 갑니다(이게 없으면 30분 세그먼트에서
        # 60분 경고가 한 번도 나오지 않았음).
        self._quiet_carry = 0.0
        self._segment_t0 = 0.0
        # 화면 ffmpeg 가 곧바로 죽은 횟수(연속). 반복되면 그 세그먼트는 소리만 녹음.
        self._video_quick_deaths = 0
        self._video_died = False
        # 예전 '장치 무음으로 중단된 세션(업로드 안 함)' 표시. 이제 무음으로 세우지 않으므로 늘 False.
        self.broken = False
        self.realtime_queue = realtime_queue
        self.on_segment_done = on_segment_done
        self._stop_event = threading.Event()
        self._install_signal_handlers()

    # -- 무음 판정 ---------------------------------------------------
    # "루프백은 잡히는데 소리가 0" 은 녹화가 쓸모없어지는 가장 흔한 길입니다.
    # 지금까지는 60초 뒤 경고 한 줄이 전부라, 끝나고 로그를 봐야 알았습니다.
    #
    # 트랙 하나만 보면 안 됩니다. 마이크만 조용한 것은 아주 흔합니다
    # (교수가 판서만 하는 5분, 시험 시간). **켜져 있는 트랙이 전부
    # 동시에** 조용할 때만 장치 문제로 봅니다.
    #
    # 무음이어도 녹화를 멈추거나 업로드를 막지 않습니다. 오래 조용하면 경고만 남깁니다
    # ("long" = silence_stop_sec, "very_long" = silence_abort_sec). 수동 녹화(record start)는
    # 경고도 하지 않습니다.
    def _silence_verdict(self, audio_rec) -> tuple[str, str] | None:
        if audio_rec is None or not self.stop_on_silence:
            return None
        tracks = [t for t in getattr(audio_rec, "results", []) or [] if not t.error]
        if not tracks:
            return None
        quiet = min((t.silent_for for t in tracks), default=0.0)
        # 이 세그먼트가 시작부터 내내 조용했으면 앞 세그먼트의 무음에 이어 붙임
        elapsed = time.time() - self._segment_t0 if self._segment_t0 else 0.0
        if self._quiet_carry and elapsed and quiet >= elapsed - 5.0:
            quiet += self._quiet_carry
        tail = ("녹화와 업로드는 계속합니다(무음으로 멈추지 않음). 장치가 맞는지 "
                "python -m syncnote devices 로 확인하세요.")
        if self.silence_abort_sec and quiet >= self.silence_abort_sec:
            return ("very_long", f"모든 트랙이 {quiet / 60:.0f}분째 무음입니다. {tail}")
        if self.silence_stop_sec and quiet >= self.silence_stop_sec:
            return ("long", f"모든 트랙이 {quiet / 60:.0f}분째 무음입니다. {tail}")
        return None

    def _carry_silence(self, audio_rec, ended_at: float) -> None:
        """세그먼트 끝까지 이어진 무음을 다음 세그먼트로 넘깁니다(무음 시간을 이어서 세려고)."""
        tracks = [t for t in getattr(audio_rec, "results", []) or [] if not t.error]
        if not tracks:
            self._quiet_carry = 0.0
            return
        quiet = min(t.silent_for for t in tracks)
        elapsed = ended_at - self._segment_t0 if self._segment_t0 else 0.0
        self._quiet_carry = (self._quiet_carry + quiet if quiet >= elapsed - 5.0 else quiet)

    def _note_silence(self, audio_rec, result, index: int) -> None:
        """긴 무음을 단계마다 한 번씩 경고합니다. 녹화를 멈추지 않습니다."""
        verdict = self._silence_verdict(audio_rec)
        if verdict is None:
            self._silence_warned = None            # 소리가 다시 나면 다음 무음을 새로 경고
            return
        if verdict[0] == self._silence_warned:
            return
        self._silence_warned = verdict[0]
        result.warnings.append(f"세그먼트 {index}: {verdict[1]}")
        log.warning("%s", verdict[1])

    def _invalidate_and_fallback_mic(self) -> object | None:
        """마이크 에러 발생 시 캐시를 무효화하고 살아있는 다른 마이크로 전환합니다.

        아예 입력 신호가 0이거나 고장 난 장치는 select_working_mic 의
        프로브 단계에서 dead 로 판정되어 굳이 배제하지 않아도 자동으로
        다음 살아있는 장치로 넘어갑니다.
        """
        self._mic_fallback_count += 1
        self._mic_source = _UNSET

        cfg = self.cfg
        explicit = str(cfg.get("recording.audio.mic_device", "") or "").strip()
        if explicit or not cfg.get("recording.audio.mic_auto_select", True):
            log.warning("mic_device가 고정되어 있거나 auto_select가 꺼져 있어 자동 전환을 수행하지 않습니다.")
            self._mic_source = None
            return None

        new_mic, probes = devices.select_working_mic(
            duration_sec=float(cfg.get("recording.audio.mic_probe_sec", 1.5)),
            samplerate=int(cfg.get("recording.audio.samplerate", 48000)),
            channels=int(cfg.get("recording.audio.channels", 2)),
        )
        self._log_mic_choice(new_mic, probes)
        # select_working_mic 는 **장치 객체**를 돌려준다(ProbeResult 아님). 그래서 장치의 .dead 는
        # 늘 없음 → 전부 죽었을 때도 fallback(죽은 장치)을 받아 무음을 녹음할 수 있었다. 살아 있는
        # probe 가 하나라도 있어야 '쓸 수 있는 마이크' 다.
        #
        # 여기서 faint(<1e-3, -60 dBFS)까지 요구하면 **동작하는 마이크를 버린다**. 2026-12-10
        # 실측(삼성 노트북 인텔 마이크 배열): 조용할 때 6.2e-5~3.9e-4, 말할 때도 9.4e-4 로
        # 전부 faint 였지만, 말하면 조용할 때보다 +45.5 dB 로 멀쩡히 동작했다. 그 PC 에서
        # 예전 판정은 '사용 가능한 마이크 없음' 으로 수업 내내 마이크를 빼고 녹화했다 —
        # 강의 소리가 통째로 빈 영상이 남는 최악의 결과다. 그래서 살아 있으면(0 아님) 쓰고,
        # 약하면 버리지 않고 **경고만** 한다. 어느 쪽이 진짜인지는 레벨만으로 못 가른다
        # (빈 단자 4.1e-5 와 구간이 겹친다).
        alive = any(not getattr(p, "dead", True) for p in probes)
        if new_mic is None or not alive:
            log.error("사용 가능한 마이크가 없습니다. 마이크 없이 계속 녹화합니다.")
            self._mic_source = None
            return None

        thr = float(cfg.get("recording.audio.mic_silent_peak", 1e-4))
        picked = next((p for p in probes
                       if getattr(p, "name", None) == getattr(new_mic, "name", None)), None)
        picked_peak = getattr(picked, "peak", None) if picked is not None else None
        if picked_peak is not None and picked_peak < thr:
            log.warning("마이크 '%s' 는 신호가 매우 약합니다(최대 %.6f < %.6f). 그대로 녹음하지만 "
                        "음소거·입력 볼륨·단자 연결을 확인하세요.",
                        getattr(picked, "name", "(이름 없음)"), picked_peak, thr)
        log.info("마이크 전환 완료: '%s'", getattr(new_mic, "name", "(기본)"))
        self._mic_source = new_mic
        return new_mic

    MAX_SILENCE_SWITCHES = 3
    SILENCE_STREAK_TO_SWITCH = 2

    def _maybe_switch_silent_mic(self, result: SessionResult) -> None:
        """마이크가 여러 세그먼트 연속 전 구간 무음이면, 자동 모드에서 **실제로 신호가 잡히는**
        다른 장치로만 전환한다.

        전 구간 무음(peak<1e-5)은 죽은/음소거/잘못된 장치 신호에 가깝다. 단:
          (a) 사람이 고른 mic_device 는 건드리지 않는다(오판 위험),
          (b) 연속 SILENCE_STREAK_TO_SWITCH 개 세그먼트 무음일 때만 — 한 번 조용했다고 좋은
              마이크를 버리지 않게,
          (c) probe 로 **살아 있는(신호가 잡히는)** 장치로만 바꾼다. 그래서 방이 진짜 조용하면
              대체 장치도 probe-dead 라 바꾸지 않고 현재 장치를 유지한다(좋은 마이크 보존),
          (d) 실제 전환 때만 상한 카운터를 올리고 누적 제외해 무한 전환을 막는다.
        """
        cfg = self.cfg
        explicit = str(cfg.get("recording.audio.mic_device", "") or "").strip()
        if explicit or not cfg.get("recording.audio.mic_auto_select", True):
            return
        self._mic_silent_streak += 1
        if self._mic_silent_streak < self.SILENCE_STREAK_TO_SWITCH:
            return
        if self._mic_silence_switches >= self.MAX_SILENCE_SWITCHES:
            return
        cur = ""
        if self._mic_source not in (None, _UNSET):
            cur = str(getattr(self._mic_source, "name", "") or "")
        exclude = tuple(self._silent_excludes | ({cur} if cur else set()))
        new_mic, probes = devices.select_working_mic(
            duration_sec=float(cfg.get("recording.audio.mic_probe_sec", 1.5)),
            samplerate=int(cfg.get("recording.audio.samplerate", 48000)),
            channels=int(cfg.get("recording.audio.channels", 2)),
            exclude=exclude,
        )
        # 'dead'(정확히 0)만으로는 부족하다 — FAINT(빈 단자 전기잡음, <1e-3)인 장치로 바꾸면
        # 거기서도 무음을 녹음한다. **진짜 신호(not dead and not faint)** 가 잡히는 장치로만 전환해,
        # 조용한 방이거나 대체도 빈 단자면 현재 장치를 유지한다.
        alive = any(not getattr(p, "dead", True) and not getattr(p, "faint", False)
                    for p in probes)
        name = str(getattr(new_mic, "name", "") or "")
        if new_mic is None or not alive or name in exclude:
            log.warning("마이크가 전 구간 무음이지만, 실제로 신호가 잡히는 다른 마이크가 없습니다"
                        " — 현재 장치를 유지합니다(방이 조용하거나 다른 장치도 무음/없음).")
            return
        if cur:
            self._silent_excludes.add(cur)
        self._mic_silence_switches += 1
        self._mic_silent_streak = 0
        log.warning("마이크가 연속 무음이라 신호가 잡히는 다른 장치로 전환합니다: '%s'", name)
        result.warnings.append(f"무음으로 마이크 전환: '{name}'")
        self._mic_source = new_mic

    def _handle_audio_track_errors(self, audio_results: list, result: SessionResult) -> None:
        """오디오 트랙 결과 중 마이크 에러 발생 시 전환을 트리거하고 경고를 기록합니다."""
        for track in audio_results:
            if track.error:
                result.warnings.append(f"세그먼트 {track.name}: {track.error}")
                if track.name == "mic":
                    result.warnings.append(f"마이크 트랙 실패: {track.error}")
                    self._invalidate_and_fallback_mic()
            elif track.silent:
                result.warnings.append(
                    f"세그먼트 {track.name}: 전 구간 무음 (장치 설정 확인 필요)"
                )
                if track.name == "mic":
                    self._maybe_switch_silent_mic(result)
            elif track.name == "mic":
                self._mic_silent_streak = 0   # 마이크가 정상으로 돌아오면 연속 무음 streak 리셋

    def _resolve_mic(self):
        """이 세션에서 쓸 마이크. 한 번만 고르고 그대로 씁니다.

        설정에 이름이 적혀 있으면 그게 유일한 진실입니다 — 시험하지
        않습니다. 사람이 고른 것을 코드가 뒤집으면 안 됩니다. 죽어
        있으면 녹음이 끝나고 'peak 가 정확히 0' 오류가 알려 줍니다.
        """
        if self._mic_source is not _UNSET:
            return self._mic_source

        cfg = self.cfg
        if not cfg.get("recording.audio.mic_enabled", True):
            self._mic_source = None
            return None

        explicit = str(cfg.get("recording.audio.mic_device", "") or "").strip()
        auto = bool(cfg.get("recording.audio.mic_auto_select", True))
        # 이름이 있으면 그게 유일한 진실 — 단 auto 가 켜졌는데 그 장치가 **사라졌으면**(열거에
        # 없음) 침묵으로 유실하지 말고 살아 있는 마이크로 폴백한다. auto 가 꺼졌으면 자동선택 안 함.
        if (explicit and (not auto or devices.mic_name_present(explicit))) or (not explicit and not auto):
            # 리졸버가 평소처럼 이름으로 찾습니다.
            self._mic_source = None
            return None
        if explicit:
            log.warning("설정된 마이크 '%s' 가 보이지 않습니다 — 살아 있는 마이크로 자동 폴백합니다.",
                        explicit)

        def pick():
            return devices.select_working_mic(
                duration_sec=float(cfg.get("recording.audio.mic_probe_sec", 1.5)),
                samplerate=int(cfg.get("recording.audio.samplerate", 48000)),
                channels=int(cfg.get("recording.audio.channels", 2)),
            )

        mic, probes = pick()
        # 전부 죽었고 Windows 마이크 권한이 실제로 꺼져 있으면: 알리고, 켜고, 다시 시험
        if probes and all(p.dead for p in probes) and devices.mic_permission_denied():
            log.warning("Windows 마이크 권한이 꺼져 있어 마이크가 녹음되지 않습니다. 켭니다.")
            changed, problems = devices.enable_mic_permission()
            for c in changed:
                log.warning("  켰습니다: %s", c)
            for p in problems:
                log.error("  %s", p)
            if changed:
                mic, probes = pick()
        self._log_mic_choice(mic, probes)
        self._guide_if_mix_only(probes)
        self._mic_source = mic
        return mic

    @staticmethod
    def _guide_if_mix_only(probes) -> None:
        """기본 녹음 장치가 스테레오 믹스이고 마이크 입력이 없으면 드라이버 안내(사람이 해야 함)."""
        try:
            sc = devices._sc()
            default = str(getattr(sc.default_microphone(), "name", "") or "")
            names = [str(getattr(m, "name", "") or "")
                     for m in sc.all_microphones(include_loopback=False)]
        except Exception:  # noqa: BLE001 — 안내는 녹화를 막지 않음
            return
        if devices.mix_only(default, names, probes):
            from . import driver_help

            for line in devices.driver_guidance(default, driver_help.baseboard()).splitlines():
                log.error("%s", line)

    @staticmethod
    def _log_mic_choice(mic, probes) -> None:
        if not probes:
            log.warning("실제 마이크가 없습니다(스테레오 믹스는 기본 마이크로 고르지 않고, 있으면 "
                        "따로 한 트랙으로 함께 녹음합니다).")
            return
        if all(p.dead for p in probes):
            # '열지 못함' 과 '열었는데 정확히 0' 은 고칠 곳이 다릅니다. 권한은 짐작하지 않고
            # 실제 설정을 읽어서만 말합니다(강의실 PC: 권한은 Allow 인데 라이브러리가 장치
            # 형식을 못 받아 열지 못한 것을 '권한이 꺼져 있을 가능성' 이라고 안내했음).
            for p in probes:
                log.error("마이크 '%s': %s", p.name,
                          f"열지 못했습니다 — {p.error}" if p.error else "열었지만 신호가 정확히 0")
            denied = devices.mic_permission_denied()
            if denied:
                log.error("Windows 설정 > 개인 정보 및 보안 > 마이크 > '데스크톱 앱이 마이크에 "
                          "액세스하도록 허용' 이 꺼져 있습니다. 켜야 마이크가 녹음됩니다.")
            elif any(p.peak == 0.0 and not p.error for p in probes):
                log.error("마이크 권한은 켜져 있습니다%s. 정확히 0 이면 가상 장치·음소거·"
                          "단자에 아무것도 연결되지 않은 경우입니다.",
                          "" if denied is False else "(확인 못 함)")
            log.error("그래도 '%s' 로 시도는 합니다.", getattr(mic, "name", "(없음)"))
            return
        chosen = probes[-1]
        if chosen.via:
            log.warning("마이크 '%s' 는 soundcard 가 열지 못해 %s 로 엽니다.",
                        chosen.name, chosen.via)
        if chosen.faint:
            log.warning("마이크 '%s' 의 소리가 아주 작습니다(최대레벨 %.5f, -60 dB 아래) — "
                        "단자에 마이크가 꽂혀 있지 않거나 입력 볼륨이 0 에 가깝습니다.",
                        chosen.name, chosen.peak)
        if len(probes) == 1:
            log.info("마이크: '%s' (최대레벨 %.5f)", chosen.name, chosen.peak)
            return
        log.warning(
            "기본 마이크 '%s' 는 신호가 정확히 0 이라 '%s' 로 바꿉니다"
            "(최대레벨 %.5f). 고정하려면 config.toml 의 mic_device 에 "
            "이름 일부를 적으세요.",
            probes[0].name, chosen.name, chosen.peak,
        )
        for p in probes[:-1]:
            log.info("  건너뜀: '%s'%s", p.name,
                     f" — {p.error}" if p.error else " — 신호 0")

    def _wait_for_video_start(self) -> None:
        """화면 캡처 시작 시각까지 기다립니다. 첫 세그먼트에서만 걸립니다.

        기다리는 동안 소리는 이미 녹음되고 있습니다. 그래서 수업이
        정시보다 일찍 시작해도 말은 놓치지 않습니다 — 놓치는 것은
        그 시간의 화면뿐이고, 그건 놓치는 게 맞습니다.
        """
        if not self.video_not_before:
            return
        remain = self.video_not_before - time.time()
        if remain <= 0:
            return
        log.info("화면 캡처는 %.0f초 뒤에 시작합니다(수업 전 화면은 찍지 않습니다). "
                 "소리는 이미 녹음 중입니다.", remain)
        deadline = self.video_not_before
        while time.time() < deadline and not self._stop_event.is_set():
            time.sleep(min(0.5, max(0.05, deadline - time.time())))
        # 한 번 켠 뒤에는 다음 세그먼트에서 또 기다리면 안 됩니다.
        self.video_not_before = 0.0

    # -- 종료 신호 ---------------------------------------------------
    def _install_signal_handlers(self) -> None:
        def handler(signum, _frame):
            log.info("종료 신호(%s)를 받았습니다. 현재 세그먼트를 마무리합니다.", signum)
            self._stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass  # 메인 스레드가 아니면 무시

    def request_stop(self) -> None:
        self._stop_event.set()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    # -- 실행 --------------------------------------------------------
    @staticmethod
    def _try_provision_ffmpeg(result: SessionResult) -> bool:
        """영상 유실 방지: ffmpeg 가 없으면 한 번 자동 설치 시도(교차검증 #4).

        **핫패스라 바운드된 같은-프로세스 경로만** 쓴다 — pip 의 imageio-ffmpeg(약 40MB, 관리자
        불필요, 설치 즉시 find_ffmpeg 가 같은 프로세스에서 찾음). winget/대용량 릴리스 다운로드는
        여기서 쓰지 않는다: winget 은 이미 뜬 프로세스의 PATH 를 갱신하지 않아 못 찾고, 순차
        타임아웃이 쌓이면 정해진 시각에 시작해야 하는 녹화를 수십 분 지연시킬 수 있다. 실패해도
        치명적이지 않다 — 소리만 녹음하고 나중에 `record remux` 로 파일을 만든다.
        """
        global _ffmpeg_provision_tried
        if _ffmpeg_provision_tried:
            return False                       # 이 프로세스에서 이미 시도함 — 매 수업 재시도 안 함
        _ffmpeg_provision_tried = True
        try:
            from .. import ffmpeg_fetch
            log.warning("ffmpeg 가 없어 자동 설치를 시도합니다(영상 유실 방지, pip imageio-ffmpeg)…")
            exe = ffmpeg_fetch.pip_install(timeout=_HOT_PATH_FFMPEG_TIMEOUT)
            if exe:
                log.warning("ffmpeg 자동 설치 성공: %s", exe)
                return True
            result.warnings.append("ffmpeg 자동 설치를 시도했으나 실패했습니다(소리만 녹음).")
            return False
        except Exception as exc:  # noqa: BLE001 — 설치 실패는 치명적이지 않음(소리만으로 계속)
            log.warning("ffmpeg 자동 설치 실패(소리만 녹음): %s", exc)
            return False

    def run(self, *, duration_minutes: float | None = None) -> SessionResult:
        cfg = self.cfg
        started = datetime.now()
        out_dir = self.layout.session_dir(started, self.course, self.label)
        out_dir.mkdir(parents=True, exist_ok=True)

        result = SessionResult(label=self.label, started_at=started, directory=out_dir)

        max_minutes = float(duration_minutes or cfg.get("recording.max_duration_minutes", 240))
        seg_minutes = float(cfg.get("recording.segment_minutes", 30))
        if seg_minutes <= 0:
            seg_minutes = max_minutes
        seg_minutes = min(seg_minutes, max_minutes)

        container = str(cfg.get("recording.container", "mkv"))
        video_on = bool(cfg.get("recording.video.enabled", True))
        audio_on = bool(cfg.get("recording.audio.enabled", True))

        # ffmpeg 가 없으면 화면은 잡을 수 없지만 소리(soundcard -> WAV)는 됩니다.
        # 수업을 통째로 잃지 않게 소리만 녹음하고, 파일(mkv/mp4)은 ffmpeg 가 생긴 뒤
        # `record remux` 로 만듭니다. 세그먼트마다 실패를 반복하지 않게 처음에 한 번 봅니다.
        self.audio_only = False
        if audio_on:
            from .ffmpeg_util import FFmpegMissing, find_ffmpeg, reset_cache
            try:
                find_ffmpeg()
            except FFmpegMissing:
                # 영상을 통째로 잃기 전에 ffmpeg 를 한 번 자동 설치 시도(무관리자·같은 프로세스).
                self._try_provision_ffmpeg(result)
                reset_cache()
                try:
                    find_ffmpeg()
                except FFmpegMissing:
                    self.audio_only = True
                    video_on = False
                    msg = ("ffmpeg 가 없어 소리만 녹음합니다(화면은 녹화되지 않음). "
                           "ffmpeg 를 설치한 뒤 `python -m syncnote record remux` 로 파일을 만드세요.")
                    log.warning("%s", msg)
                    result.warnings.append(msg)

        log.info("=" * 58)
        log.info("녹화 시작: %s", self.label)
        log.info("  폴더   : %s", out_dir)
        log.info("  세그먼트: %g분  /  최대: %g분", seg_minutes, max_minutes)
        log.info("  영상=%s  오디오=%s", "켬" if video_on else "끔", "켬" if audio_on else "끔")
        log.info("  Ctrl+C 또는 stop 명령으로 안전하게 중단할 수 있습니다.")
        log.info("=" * 58)

        deadline = time.time() + max_minutes * 60
        index = 0
        fails = 0

        while not self._stop_event.is_set() and time.time() < deadline:
            index += 1
            remaining_min = (deadline - time.time()) / 60
            this_len = min(seg_minutes, remaining_min)
            if this_len <= 0.05:
                break
            # 화면 ffmpeg 가 연달아 곧바로 죽으면 이번 세그먼트는 소리만(소리를 잃지 않게).
            # 다음 세그먼트에서 화면을 다시 시도합니다.
            video_this = video_on and self._video_quick_deaths < 2
            if video_on and not video_this:
                log.warning("화면 녹화가 연달아 곧바로 멈춰 이번 세그먼트는 소리만 녹음합니다"
                            "(다음 세그먼트에서 화면을 다시 시도).")
                self._video_quick_deaths = 0
            self._video_died = False
            seg_t0 = time.time()
            seg_dir = self._segment_dir(out_dir)
            try:
                segment = self._record_segment(index, seg_dir, this_len, container,
                                               video_this, audio_on, result)
                fails = 0
            except Exception as exc:
                # 한 세그먼트가 실패했다고 녹화 전체를 멈추지 않습니다 — 그러면 수업의 나머지가
                # 통째로 빕니다. 간격을 두고(5 → 15 → 30 → 60초) 다음 세그먼트로 다시 시도합니다.
                log.exception("세그먼트 %d 실패 — 잠시 뒤 다음 세그먼트로 계속합니다", index)
                result.warnings.append(f"세그먼트 {index} 실패(녹화는 계속): {exc}")
                self._close_vault()
                wait = (5, 15, 30, 60)[min(fails, 3)]
                fails += 1
                self._stop_event.wait(min(wait, max(0.0, deadline - time.time())))
                continue
            if self._video_died:
                # 화면 ffmpeg 가 죽어 세그먼트를 일찍 마무리했음 — 세션은 계속(다음 세그먼트에서 다시 켬)
                quick = time.time() - seg_t0 < 60
                self._video_quick_deaths = self._video_quick_deaths + 1 if quick else 0
            else:
                self._video_quick_deaths = 0
            if segment is not None:
                v = getattr(self, "_vault", None)
                if v is not None:
                    segment.vault, segment.vault_root = v.name, v.mounted_root
                result.segments.append(segment)
                if self.on_segment_done:
                    try:
                        self.on_segment_done(segment)
                    except Exception:
                        log.exception("세그먼트 후처리 콜백 실패")
            self._close_vault()                # 다음 세그먼트는 다시 고름(남은 공간이 돌아왔을 수도)

        self._close_spare()                    # 미리 만들어 둔 빈 컨테이너 정리(기다리지 않음)
        result.ended_at = datetime.now()
        log.info("=" * 58)
        log.info("녹화 종료: %s", result.summary())
        for warning in result.warnings:
            log.warning("  ! %s", warning)
        log.info("=" * 58)
        return result

    def _journal(self, work: Path, stem: str, index: int, container: str, started: datetime,
                 audio_rec, video_recs) -> None:
        from .recover import write_journal

        # 일지는 복구를 돕는 것일 뿐 — 무슨 일이 있어도 녹화를 멈추게 하지 않습니다.
        try:
            meta = getattr(self, "meta", None)
            tracks = getattr(audio_rec, "tracks", None)
            data = {
                "version": 1, "stem": stem, "index": index, "container": container,
                "layout": str(self.cfg.get("recording.audio.track_layout", "separate")),
                "label": self.label, "course_id": str(getattr(self.course, "id", "") or ""),
                "started": started.isoformat(),
                "audio": {str(t.track_name): float(t.result.started_at or 0)
                          for t in (tracks if isinstance(tracks, list) else [])},
                "video": {sfx: float(vr.started_at or 0) for vr, sfx in video_recs
                          if vr is not None},
                "meta": meta.to_state() if meta is not None else None,
            }
        except Exception as exc:
            log.warning("녹화 일지 내용을 만들지 못했습니다(녹화는 계속): %s", exc)
            return
        write_journal(work, stem, data)

    # -- C: 가 모자라면 다음 세그먼트는 다른 드라이브에 ---------------------
    def _segment_dir(self, out_dir: Path) -> Path:
        """이번 세그먼트를 쓸 곳. 다른 드라이브로 넘기면 그 드라이브의 암호 컨테이너 안(vault.py).

        사용자 결정: 다른 드라이브에는 VeraCrypt 컨테이너(세그먼트마다 하나)로만 씁니다. 쓸 수
        없으면(설치 안 됨·관리자 권한 없음) 다른 드라이브에 두지 않고 원래 자리에 씁니다.
        """
        from .. import storage, vault

        self._vault = None
        self._vault_tags = None
        try:
            s = storage.Settings.from_config(self.cfg)
            root = storage.pick_root(self.layout.recordings, s)
        except Exception as exc:  # noqa: BLE001 — 공간을 못 보면 예전처럼 원래 자리에
            log.debug("녹화 드라이브 고르기 생략: %s", exc)
            return out_dir
        if Path(root) == Path(self.layout.recordings):
            return out_dir
        # 컨테이너 만들기는 녹화 루프에서 하지 않습니다(실측: NTFS 2.8초, FAT32 USB 2GB 111초 —
        # 그만큼 세그먼트 사이 소리가 빔). 뒤에서 미리 만들어 마운트해 두고(_spare), 여기서는 준비된
        # 것만 씁니다. 아직 없으면 기다리지 않고 이번 세그먼트는 원래 자리(비상 공간)에.
        base = Path(root).parent
        try:
            # 준비(뒤에서 만듦)보다 먼저 적음 — 쓰기 전에 세션이 죽어도 지킴이가 그 드라이브를 찾게.
            storage.remember_root(self.layout.state, Path(root))
        except OSError as exc:
            log.debug("넘김 드라이브를 적지 못했습니다: %s", exc)
        v, err = self._take_spare(base)
        self._start_spare(base)                    # 다음 세그먼트용을 곧바로 준비
        if v is None:
            if err is not None and getattr(self, "_vault_failed_noted", False) is False:
                # 암호 없이 다른 드라이브에 두지 않음(사용자 결정)
                self._vault_failed_noted = True
                log.error("다른 드라이브의 암호 컨테이너를 쓸 수 없어 원래 자리에 계속 씁니다: %s", err,
                          extra={"incident": "SYS.DISK.VAULT_UNAVAILABLE"})
            elif err is None:
                log.info("다른 드라이브의 암호 컨테이너를 뒤에서 준비 중 — 이번 세그먼트는 원래 자리에 씁니다")
            return out_dir
        try:
            rel = Path(out_dir).relative_to(self.layout.recordings)
            storage.remember_root(self.layout.state, Path(root))     # 남은 컨테이너를 다시 찾게
            target = v.mounted_root / "recordings" / rel
            target.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001 — 암호 없이 다른 드라이브에 두지 않음(사용자 결정)
            self._discard(v)
            if getattr(self, "_vault_failed_noted", False) is False:
                self._vault_failed_noted = True
                log.error("다른 드라이브의 암호 컨테이너를 쓸 수 없어 원래 자리에 계속 씁니다: %s", exc,
                          extra={"incident": "SYS.DISK.VAULT_UNAVAILABLE"})
            return out_dir
        self._vault, self._vault_tags = v, vault.metadata(v)
        if getattr(self, "_overflow_noted", None) != Path(root):
            self._overflow_noted = Path(root)
            log.warning("녹화 드라이브 공간이 모자라 이 세그먼트부터 다른 드라이브의 암호 컨테이너에 "
                        "씁니다: %s", root, extra={"incident": "SYS.DISK.OVERFLOW"})
        return target

    # -- 다음 세그먼트용 컨테이너를 녹화와 나란히 준비 --------------------------
    def _spare_lock(self):
        lk = getattr(self, "_spare_lk", None)
        if lk is None:
            lk = self._spare_lk = threading.Lock()
        return lk

    def _start_spare(self, base: Path) -> None:
        """base(<드라이브>/sync-note-overflow) 에 컨테이너를 뒤에서 만들고 마운트해 둡니다.
        이미 준비 중이거나 준비돼 있으면 아무것도 안 함. 녹화 루프는 절대 기다리지 않습니다."""
        with self._spare_lock():
            if getattr(self, "_spare_closed", False):
                return
            t = getattr(self, "_spare_thread", None)
            if (t is not None and t.is_alive()) or getattr(self, "_spare", None) is not None:
                return
            self._spare_err = None
            self._spare_thread = threading.Thread(target=self._make_spare, args=(Path(base),),
                                                  name="vault-spare", daemon=True)
            self._spare_thread.start()

    def _make_spare(self, base: Path) -> None:
        from .. import vault

        v = None
        try:
            name = f"{datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}"
            v = vault.create(base, self.layout.state, name)
            vault.mount(v)
        except Exception as exc:  # noqa: BLE001 — 다음 세그먼트에서 원래 자리로 + 이슈
            if v is not None:
                self._discard(v)
            with self._spare_lock():
                self._spare_err = exc
            return
        with self._spare_lock():
            if not getattr(self, "_spare_closed", False):
                self._spare, self._spare_base = v, base
                return
        self._discard(v)                            # 세션이 이미 끝남 — 쓰지 않은 빈 컨테이너

    def _take_spare(self, base: Path):
        """(준비된 컨테이너 | None, 준비 실패 예외 | None). 준비 중이면 (None, None) — 기다리지 않음."""
        with self._spare_lock():
            v, b = getattr(self, "_spare", None), getattr(self, "_spare_base", None)
            err = getattr(self, "_spare_err", None)
            self._spare_err = None
            if v is not None and Path(b) == Path(base):
                self._spare = None
                return v, None
        return None, err

    def _discard(self, v) -> None:
        try:
            from .. import vault
            vault.destroy(v, forget_key=True)         # 아무것도 안 담김 — 키링 백업도 필요 없음
        except Exception as exc:  # noqa: BLE001
            log.warning("쓰지 않은 암호 컨테이너를 지우지 못했습니다(지킴이가 다시): %s", exc)

    def _close_spare(self) -> None:
        """세션 끝: 쓰지 않은 준비분을 지움. 아직 만드는 중이면 끝나는 쪽(_make_spare)이 지웁니다.

        여기서는 기다리지 않습니다 — 연달아 있는 수업이면 다음 녹화 시작이 늦어집니다. 대신
        프로세스가 끝날 때(atexit, 녹화는 이미 멈춘 뒤) 뒤에서 돌던 만들기·해제를 잠시 기다립니다.
        안 기다리면 VeraCrypt Format 이 고아로 남고 반쯤 만든 컨테이너가 남습니다(실측)."""
        with self._spare_lock():
            self._spare_closed = True
            v, self._spare = getattr(self, "_spare", None), None
        if v is not None:
            self._discard(v)
        pending = [t for t in [getattr(self, "_spare_thread", None), *getattr(self, "_bg_dismounts", [])]
                   if t is not None and t.is_alive()]
        if pending:
            import atexit
            atexit.register(_join_vault_threads, pending)

    def _close_vault(self) -> None:
        """세그먼트가 끝나면 해제만 합니다. 지우는 것은 업로드·전사가 다 끝난 뒤(지킴이).

        해제는 뒤에서 합니다 — 녹화 루프는 곧바로 다음 세그먼트를 시작해야 합니다. 실측: USB 에서
        다음 컨테이너를 만드는 중이면 해제가 45초 걸렸고, 그 시간이 통째로 세그먼트 사이 공백이 됨."""
        v = getattr(self, "_vault", None)
        if v is None:
            return
        self._vault = None
        self._vault_tags = None

        def _dismount() -> None:
            try:
                from .. import vault
                vault.dismount(v)
            except Exception as exc:  # noqa: BLE001
                log.error("암호 컨테이너 해제 실패(다음 확인 때 다시): %s", exc)

        t = threading.Thread(target=_dismount, name="vault-dismount", daemon=True)
        t.start()
        bg = getattr(self, "_bg_dismounts", None)
        if bg is None:
            bg = self._bg_dismounts = []
        bg[:] = [x for x in bg if x.is_alive()] + [t]

    # -- 합친 파일 안 점검(이상하면 GitHub 이슈로만) ----------------------
    def _check_final(self, final: Path, video_path, video_started: float, mux_inputs,
                     ended_at: float, cfg) -> None:
        from .media_check import Expect, check_and_report, expected_audio_tracks

        try:
            n = sum(1 for i in mux_inputs if Path(i.path).exists() and Path(i.path).stat().st_size > 44)
            starts = [i.started_at for i in mux_inputs if i.started_at]
            if video_path is not None and video_started:
                starts.append(video_started)
            wall = (ended_at - min(starts)) if starts and ended_at else None
            layout = str(cfg.get("recording.audio.track_layout", "separate"))
            check_and_report(final, Expect(video=video_path is not None,
                                           audio_tracks=expected_audio_tracks(n, layout),
                                           seconds=wall, title=self.meta is not None),
                             where="녹화 직후")
        except Exception as exc:  # noqa: BLE001 — 점검은 녹화를 방해하지 않음
            log.debug("합친 파일 점검 생략: %s", exc)

    # -- 합치기 실패: 원본을 따로 ----------------------------------------
    def _separate_after_mux_failure(self, failed, mux_inputs, wav_copies: dict[str, Path],
                                    out_dir: Path, cfg, index: int, ended_at: float):
        """합치기 실패한 모니터마다 원본(화면·소리)과 tracks.json 을 따로 올릴 수 있게 둡니다.

        사용자 결정: 소리는 WAV 그대로, 반쯤 쓰인 합친 파일은 원본이 있을 때만 지움,
        다시 합치기는 PC 가 아니라 GitHub Actions 가(separate.py).
        """
        from .separate import FallbackFiles, write_tracks

        files = FallbackFiles([], [])
        if not failed:
            return files
        started = {i.name: i.started_at for i in mux_inputs}
        wavs = [(n, p, started[n]) for n, p in wav_copies.items()
                if n in started and Path(p).exists()]
        layout = str(cfg.get("recording.audio.track_layout", "separate"))
        for video_path, _sfx, final, video_started, reason in failed:
            has_video = video_path is not None and Path(video_path).exists()
            if video_path is not None and not has_video:
                # 화면 원본이 없으면 반쯤 쓰인 파일이 화면의 유일한 흔적일 수 있습니다 — 그대로 둡니다.
                log.error("합치기 실패 후 화면 원본이 없습니다(반쯤 쓰인 파일을 그대로 둠): %s", final.name)
                continue
            if mux_inputs and not wavs:
                log.error("합치기 실패 후 소리 원본이 없습니다(반쯤 쓰인 파일을 그대로 둠): %s", final.name)
                continue
            video_dest: Path | None = None
            if has_video:
                video_dest = out_dir / Path(video_path).name          # <세그먼트>.video.mkv
                try:
                    Path(video_path).replace(video_dest)             # 같은 디스크 — 옮기기만
                except OSError as exc:
                    log.error("화면 원본을 옮기지 못했습니다(작업 폴더에 둠): %s", exc)
                    video_dest = Path(video_path)
            # 원본이 다 있으니 반쯤 쓰인 합친 파일은 지웁니다 — 정상 녹화처럼 올라가면 안 됩니다.
            try:
                Path(final).unlink(missing_ok=True)
            except OSError as exc:
                log.warning("반쯤 쓰인 합친 파일을 지우지 못했습니다: %s", exc)
            try:
                note = write_tracks(
                    final, (video_dest, video_started) if video_dest else None, wavs,
                    layout=layout, meta=self.meta, segment_index=index, ended_at=ended_at,
                    mic_gain_filter=autogain.from_config(cfg), reason=reason,
                    extra_tags=getattr(self, "_vault_tags", None))
                files.notes.append(note)
            except Exception as exc:  # noqa: BLE001 — 기록을 못 써도 원본은 올립니다
                log.error("합치기 정보(tracks.json)를 쓰지 못했습니다: %s", exc)
            if video_dest is not None:
                files.media.append(video_dest)
        if files.media or files.notes:
            files.media.extend(p for _n, p, _s in wavs)
        return files

    # -- 세그먼트 하나 -----------------------------------------------
    def _record_segment(self, index: int, out_dir: Path, minutes: float, container: str,
                        video_on: bool, audio_on: bool, result: SessionResult) -> Segment | None:
        cfg = self.cfg
        now = datetime.now()
        stem = f"{now:%Y%m%d_%H%M%S}_part{index:03d}"
        work = out_dir / ".work"
        work.mkdir(parents=True, exist_ok=True)

        # --- 다중 모니터 목록 결정 ---
        # monitors = [1, 2] 처럼 목록이 있으면 각 모니터를 독립 녹화합니다.
        # 비어 있으면 기존 단일 monitor 설정을 그대로 씁니다.
        monitors_list: list[int] = list(cfg.get("recording.video.monitors", []) or [])
        # 단일 monitor > 0 도 목록으로 올려서 코드를 하나로 씁니다.
        if not monitors_list:
            single = int(cfg.get("recording.video.monitor", 0))
            monitors_list = [single]  # 0 = 전체, 양수 = 그 화면

        # --- VideoRecorder 목록 구성 ---
        def _make_video_rec(mon_idx: int) -> VideoRecorder:
            return VideoRecorder(
                out_dir=work,
                backend=str(cfg.get("recording.video.backend", "gdigrab")),
                fps=int(cfg.get("recording.video.fps", 10)),
                scale_width=int(cfg.get("recording.video.scale_width", 0)),
                scale_height=int(cfg.get("recording.video.scale_height", 0)),
                preset=str(cfg.get("recording.video.preset", "veryfast")),
                crf=int(cfg.get("recording.video.crf", 30)),
                window_title=str(cfg.get("recording.video.window_title", "")),
                monitor=mon_idx,
                draw_mouse=bool(cfg.get("recording.video.draw_mouse", True)),
                container=container,
            )

        # (VideoRecorder, suffix) 쌍 목록
        # 모니터가 여러 개면 파일명에 _mon<N> suffix 를 붙입니다.
        multi = len(monitors_list) > 1
        video_recs: list[tuple[VideoRecorder, str]] = []
        if video_on:
            for mon_idx in monitors_list:
                suffix = f"_mon{mon_idx}" if multi else ""
                video_recs.append((_make_video_rec(mon_idx), suffix))

        audio_rec = None
        if audio_on:
            audio_rec = AudioRecorder(
                out_dir=work,
                samplerate=int(cfg.get("recording.audio.samplerate", 48000)),
                channels=int(cfg.get("recording.audio.channels", 2)),
                system_enabled=bool(cfg.get("recording.audio.system_enabled", True)),
                system_device=str(cfg.get("recording.audio.system_device", "")),
                system_gain_db=float(cfg.get("recording.audio.system_gain_db", 0.0)),
                mic_enabled=bool(cfg.get("recording.audio.mic_enabled", True)),
                mic_device=str(cfg.get("recording.audio.mic_device", "")),
                mic_gain_db=float(cfg.get("recording.audio.mic_gain_db", 0.0)),
                silence_warn_sec=float(cfg.get("recording.audio.silence_warn_sec", 60)),
                silence_peak=float(cfg.get("recording.audio.silence_peak", 1e-5)),
                realtime_queue=self.realtime_queue,
                realtime_source=str(cfg.get("transcribe.source_track", "system")),
                mic_source=self._resolve_mic(),
                vad_detector=self._vad_detector,
                backend=str(cfg.get("recording.audio.backend", "soundcard")),
                stereo_mix_enabled=bool(cfg.get("recording.audio.stereo_mix_enabled", True)),
                stereo_mix_device=str(cfg.get("recording.audio.stereo_mix_device", "")),
                mic_dsp=self.mic_dsp,
            )
            audio_rec.start(stem)
        # 녹화 일지: 컴퓨터가 녹화 중에 꺼지면 다음 시작 때 이것으로 조각을 합쳐 올립니다.
        self._journal(work, stem, index, container, now, audio_rec, [])

        # 화면은 소리보다 늦게 켭니다(pre-roll 프라이버시).
        video_paths: list[tuple[Path | None, str]] = []  # (path, suffix)
        if video_recs:
            self._wait_for_video_start()
            if multi:
                # 여러 모니터를 병렬로 띄웁니다.
                errors_per_rec: list[Exception | None] = [None] * len(video_recs)
                started_paths: list[Path | None] = [None] * len(video_recs)

                def _start_one(i, vr, _suffix):
                    try:
                        started_paths[i] = vr.start(f"{stem}{_suffix}")
                    except Exception as e:
                        errors_per_rec[i] = e

                threads = [
                    threading.Thread(target=_start_one, args=(i, vr, sfx), daemon=True)
                    for i, (vr, sfx) in enumerate(video_recs)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                for i, ((_vr, sfx), err) in enumerate(zip(video_recs, errors_per_rec, strict=True)):
                    if err is not None:
                        log.error("모니터 %s 녹화 시작 실패: %s", sfx or "(전체)", err)
                        result.warnings.append(f"세그먼트 {index} 모니터{sfx} 시작 실패: {err}")
                        video_recs[i] = (None, sfx)  # type: ignore[assignment]
                    video_paths.append((started_paths[i], sfx))
            else:
                # 단일 모니터 (기존 경로)
                video_rec, sfx = video_recs[0]
                try:
                    p = video_rec.start(f"{stem}{sfx}")
                    video_paths.append((p, sfx))
                except Exception as exc:
                    log.error("화면 녹화 시작 실패: %s", exc)
                    result.warnings.append(f"세그먼트 {index} 화면 시작 실패: {exc}")
                    video_paths.append((None, sfx))
                    video_recs = []

        # --- 대기 ---
        self._segment_t0 = time.time()
        self._journal(work, stem, index, container, now, audio_rec, video_recs)
        journal_again = time.time() + 5      # 소리 트랙 시작 시각은 첫 소리가 들어온 뒤 정해짐
        end_at = time.time() + minutes * 60
        log.info("세그먼트 %d 녹화 중 (%.1f분)", index, minutes)
        while time.time() < end_at and not self._stop_event.is_set():
            time.sleep(0.5)
            if journal_again and time.time() >= journal_again:
                self._journal(work, stem, index, container, now, audio_rec, video_recs)
                journal_again = 0.0
            # 화면 ffmpeg 가 죽으면 이 세그먼트만 마무리하고 녹화는 계속합니다(다음 세그먼트에서
            # 화면을 다시 켬). 예전에는 녹화 전체를 멈춰 수업의 나머지를 잃었습니다.
            for vr, sfx in video_recs:
                if vr is not None and not vr.is_running:
                    log.error("화면 ffmpeg 가 예기치 않게 종료됐습니다%s. 이 세그먼트를 마무리하고 "
                              "다음 세그먼트로 계속합니다.", f" (모니터{sfx})" if multi else "")
                    result.warnings.append(f"세그먼트 {index}: ffmpeg 비정상 종료{sfx}(녹화는 계속)")
                    self._video_died = True
                    break
            if self._stop_event.is_set() or self._video_died:
                break
            self._note_silence(audio_rec, result, index)    # 경고만 — 멈추지 않음

        # --- 정지 ---
        ended_at = time.time()
        self._carry_silence(audio_rec, ended_at)
        audio_results = audio_rec.stop() if audio_rec else []
        audio_started = audio_rec.started_at if audio_rec else 0.0

        # 모든 VideoRecorder 를 병렬로 멈춥니다.
        stopped_video_paths: list[tuple[Path | None, str]] = []
        if video_recs:
            if multi:
                result_holders: list[Path | None] = [None] * len(video_recs)

                def _stop_one(i, vr):
                    result_holders[i] = vr.stop() if vr is not None else None

                stop_threads = [
                    threading.Thread(target=_stop_one, args=(i, vr), daemon=True)
                    for i, (vr, _) in enumerate(video_recs)
                ]
                for t in stop_threads:
                    t.start()
                for t in stop_threads:
                    t.join()
                stopped_video_paths = [(result_holders[i], sfx) for i, (_, sfx) in enumerate(video_recs)]
            else:
                vr, sfx = video_recs[0]
                stopped_video_paths = [(vr.stop() if vr is not None else None, sfx)]
        else:
            stopped_video_paths = [(None, sfx) for _, sfx in video_paths]

        self._handle_audio_track_errors(audio_results, result)

        # 합치기 전에: 디스크가 위험 수위면 비상 공간을 풀어 이번 합치기·업로드가 끝나게(storage.py).
        try:
            from .. import storage
            need = sum(Path(t.path).stat().st_size for t in audio_results if Path(t.path).exists())
            need += sum(Path(v).stat().st_size for v, _s in stopped_video_paths if v and Path(v).exists())
            storage.release_reserve_if_low(self.layout.state, out_dir, need=need // 4)
        except Exception as exc:  # noqa: BLE001 — 비상 공간 처리가 녹화를 막지 않음
            log.debug("비상 공간 확인 생략: %s", exc)

        # --- 합치기: 모니터마다 독립 파일 ---
        # 마이크는 프로그램이 처리한 소리(micdsp)가 있으면 그것으로 합칩니다. 전사는 원본 WAV 를 씁니다.
        mux_inputs = [
            MuxInput(_dsp_or_raw(t),
                     t.name, t.started_at or audio_started)
            for t in audio_results if t.path.exists() and not t.error
        ]
        wav_copies = {t.name: t.path for t in audio_results if t.path.exists()}
        keep_wav = bool(cfg.get("transcribe.enabled", True))
        audio_only = bool(getattr(self, "audio_only", False)) and bool(mux_inputs)

        # 모니터가 여러 개면 모니터마다 mux, 하나면 기존대로.
        final_paths: list[Path] = []
        mux_failed: list[tuple[Path | None, str, Path, float, str]] = []
        for video_path, sfx in ([] if audio_only else stopped_video_paths):
            video_started = 0.0
            if video_recs:
                for vr, s in video_recs:
                    if s == sfx and vr is not None:
                        video_started = vr.started_at
                        break
            final = out_dir / f"{stem}{sfx}.{container}"
            try:
                mux(
                    final, video_path, video_started, mux_inputs,
                    layout=str(cfg.get("recording.audio.track_layout", "separate")),
                    delete_video=True,
                    delete_audio=False,  # 마지막 mux 뒤에 한 번만 지웁니다
                    meta=self.meta, segment_index=index, ended_at=ended_at,
                    mic_gain_filter=autogain.from_config(cfg),
                    extra_tags=getattr(self, "_vault_tags", None),
                )
                final_paths.append(final)
                self._check_final(final, video_path, video_started, mux_inputs, ended_at, cfg)
            except Exception as exc:
                log.error("합치기 실패%s: %s", f" (모니터{sfx})" if multi else "", exc)
                result.warnings.append(f"세그먼트 {index} 합치기 실패{sfx}: {exc}")
                mux_failed.append((video_path, sfx, final, video_started, str(exc)))

        # 처리본(micdsp)은 합치기에만 씁니다 — 다 합쳤으면(실패했어도: 그땐 원본 WAV 가 기록) 지웁니다.
        for t in audio_results:
            dsp = getattr(t, "dsp_path", None)
            if dsp:
                try:
                    Path(dsp).unlink(missing_ok=True)
                except OSError as exc:
                    log.debug("처리본 삭제 실패(무시): %s", exc)

        # WAV 삭제 (전사 불필요) or 이동. 소리만 녹음했으면 그 WAV 가 유일한 기록이라
        # 전사 설정과 상관없이 남깁니다(파일을 만든 뒤 지울지는 pending 에 적어 둠).
        # 합치기가 실패했어도 남깁니다 — 그때는 WAV 가 소리의 유일한 기록이고 따로 올립니다.
        if not keep_wav and not audio_only and not mux_failed:
            for t in audio_results:
                if t.path.exists():
                    try:
                        t.path.unlink(missing_ok=True)
                    except OSError:
                        pass
        else:
            audio_dir = out_dir / "audio"
            audio_dir.mkdir(exist_ok=True)
            moved: dict[str, Path] = {}
            for name, path in wav_copies.items():
                if not path.exists():
                    continue
                target = audio_dir / path.name
                try:
                    path.replace(target)
                    moved[name] = target
                except OSError:
                    moved[name] = path
            wav_copies = moved

        # 정상으로 마무리됨 — 일지가 남아 있으면 다음 시작 때 '꺼진 녹화' 로 봅니다
        from .recover import clear_journal
        clear_journal(work, stem)

        # 작업 폴더 정리
        try:
            leftover = list(work.iterdir())
            if leftover:
                log.debug("작업 폴더에 %d개 파일이 남았습니다: %s", len(leftover), work)
            else:
                work.rmdir()
        except OSError as exc:
            log.debug("작업 폴더 정리 생략: %s", exc)

        fallback = self._separate_after_mux_failure(
            mux_failed, mux_inputs, wav_copies, out_dir, cfg, index, ended_at)

        if audio_only:
            from .remux import write_pending
            write_pending(
                out_dir / f"{stem}.{container}",
                [(t.name, wav_copies.get(t.name, t.path), t.started_at or audio_started)
                 for t in audio_results if not t.error and wav_copies.get(t.name)],
                layout=str(cfg.get("recording.audio.track_layout", "separate")),
                meta=self.meta, segment_index=index, ended_at=ended_at,
                delete_wav=not keep_wav, course_id=str(getattr(self.course, "id", "") or ""),
                started=now)
            # 예전에는 누가 `record remux` 를 손으로 돌릴 때까지 아무것도 올라가지 않았습니다(고아
            # 파일). WAV 와 tracks.json(화면 없음)을 따로 올려 저장소 쪽(merge-tracks)이 소리 파일로
            # 만듭니다. pending 은 PC 에서 나중에 직접 만들 때를 위해 그대로 둡니다.
            from .separate import write_tracks
            wavs = [(t.name, wav_copies.get(t.name, t.path), t.started_at or audio_started)
                    for t in audio_results if not t.error and wav_copies.get(t.name)]
            if wavs:
                try:
                    note = write_tracks(out_dir / f"{stem}.{container}", None, wavs,
                                        layout=str(cfg.get("recording.audio.track_layout", "separate")),
                                        meta=self.meta, segment_index=index, ended_at=ended_at,
                                        mic_gain_filter=autogain.from_config(cfg),
                                        reason="ffmpeg 없음 — 저장소 쪽에서 소리 파일로 만듦",
                                        extra_tags=getattr(self, "_vault_tags", None))
                    fallback.media.extend(Path(p) for _n, p, _s in wavs)
                    fallback.notes.append(note)
                except Exception as exc:  # noqa: BLE001 — 기록을 못 써도 녹음은 PC 에 남음
                    log.error("tracks.json 을 쓰지 못했습니다(소리는 PC 에 남음): %s", exc)

        from .ffmpeg_util import duration_of

        # 대표 파일(첫 번째 모니터)로 길이를 잽니다.
        ref_path = final_paths[0] if final_paths else None
        # ffprobe 가 없거나 실패하면(디스크 가득 참 등) None — 그때 '/ 60' 에서 죽으면 합친 파일이
        # 있는데도 세그먼트가 넘겨지지 않아 올라가지 않았습니다. 벽시계로 대신합니다.
        wall = max(0.0, time.time() - (audio_started or time.time()))
        measured = duration_of(ref_path) if ref_path else None
        seconds = measured if measured is not None else wall

        # 합친 파일이 하나면 기존 Segment 그대로, 여러 개면 목록 중 첫 번째로.
        # 하나도 못 합쳤으면 따로 올릴 원본 중 첫 번째(화면)가 대표입니다.
        extra = fallback.ordered
        primary_final = ref_path if ref_path else (
            extra[0] if extra else out_dir / f"{stem}.{container}")
        log.info("세그먼트 %d 완료: %s (%.1f분)%s", index, primary_final.name, seconds / 60,
                 f" + {len(final_paths) - 1}개 추가 파일" if len(final_paths) > 1 else "")
        if extra:
            log.warning("세그먼트 %d: 합치지 못해 원본 %d개를 따로 올립니다: %s", index, len(extra),
                        ", ".join(p.name for p in extra))
        return Segment(index, primary_final, now, seconds,
                       [t.name for t in audio_results], wav_copies,
                       broken=self.broken, extra_files=extra)
