"""마이크 소리 처리(장치 효과를 프로그램이 똑같이, 어느 장치에서나).

왜 만들었나 (2026-12-15 실측, 개발 PC 의 인텔 마이크 배열):
  Windows 는 마이크마다 제조사 '오디오 처리 모듈(APO)' 을 끼워 둡니다. 이 PC 는 Realtek 모듈 6개
  (RtkIntU642.dll)가 기본 모드에서 걸려, 방 소음(-50 dBFS)을 2초 만에 -100, 12초 뒤 -135(결국 비트 0)
  로 지우고, PC 스피커 소리(에코)를 -31 → -120 dBFS 로 지웠습니다. 같은 처리가 **장치마다 다르거나
  아예 없어서**, 같은 프로그램이 PC 마다 다른 소리를 녹음했습니다(무음 판정·VAD·자동 증폭이 장치에
  따라 다르게 동작). 그래서 장치 처리를 끄고(WASAPI RAW 모드, wasapi_mode.py) 같은 처리를 여기서
  **모든 장치에 똑같이** 합니다.

Realtek 모듈 → 여기서 하는 일 (모듈 안은 공개되지 않아 RAW/기본 모드 동시 녹음 비교로 역할을 추정):
  CRtkRecEFX2      (장치 효과)     빔포밍: 2채널 배열 마이크를 한 방향으로(RAW 상관 0.94 → 기본 1.00)
                                  + 저음 차단: 방 소음의 92% 가 50~200Hz(51·120·125Hz 험)였음
  CRtkRecMFX2      (모드 효과)     에코 제거: PC 스피커 소리가 약 110ms 뒤 마이크로 들어옴
  CRtkRecSFX       (스트림 효과)   정상 잡음 억제: 꾸준한 소음(팬·에어컨·험)을 학습해 줄임
  CRtkRecInvVolMFX2 / VolMFX2      입력 볼륨 보정: 처리는 볼륨과 무관한 기준 레벨에서, 끝에 다시 키움 →
                                  여기서는 잡음 추정·이득이 모두 상대값(레벨 무관)이고, 키우기는 합칠 때
                                  dynaudnorm(autogain.py)이 맡습니다.
  CRtkRecKDMFX2    (호출어 감지)   "Hey Cortana" 같은 깨우기 말 감지용 — 녹음 소리를 바꾸지 않아 구현하지 않음.

장치 처리와 다르게 한 것(일부러):
  - 잡음을 '지우지' 않고 '줄입니다'(기본 20 dB, 바닥 아래로 안 내림). 장치는 84 dB 까지 내려 비트 0 을
    만들었는데, 그러면 작은 말소리가 잘리고 무음 판정이 장치 고장과 구별되지 않습니다.
  - 원본(RAW) WAV 는 그대로 남기고 처리본을 따로 씁니다. 전사는 원본을 씁니다 — 실측에서 잡음 억제가
    소음보다 작은 말소리의 전사를 나쁘게 했습니다(WER 83% → 119%).

녹음 중에 블록마다 처리합니다(합칠 때 하면 30분 세그먼트에 1분 가까이 걸려 다음 녹화가 늦어짐).
한 프레임(약 21ms) 늦게 나오고, 끝에 flush() 로 남은 소리를 내보냅니다. numpy 만 씁니다.
"""

from __future__ import annotations

import threading
import time

import numpy as np

N_FFT = 1024                  # 21ms @ 48kHz, 47Hz 간격
HOP = N_FFT // 2              # 50% 겹침 + sqrt-hann = 완전 복원


class RefBuffer:
    """시스템 소리(스피커로 나가는 소리)를 에코 제거 기준으로 넘기는 통로(스레드 안전).

    시스템 트랙 스레드가 push 하고, 마이크 트랙 스레드가 같은 '시각' 의 샘플을 read 합니다. 두 트랙은
    따로 열려 시작 시각이 조금 다르므로 time.time() 기준 첫 샘플 시각으로 맞춥니다.
    """

    def __init__(self, samplerate: int = 48000, keep_sec: float = 4.0) -> None:
        self.sr = int(samplerate)
        self.keep = int(keep_sec * self.sr)
        self._buf = np.zeros(0, np.float32)
        self._first = 0                # _buf[0] 의 전체 샘플 번호
        self.t0: float | None = None   # 샘플 0 의 시각
        self._lock = threading.Lock()

    def push(self, block: np.ndarray, *, t_end: float | None = None) -> None:
        mono = block.mean(axis=1) if block.ndim > 1 else block
        mono = np.asarray(mono, np.float32)
        with self._lock:
            if self.t0 is None:
                self.t0 = (t_end if t_end is not None else time.time()) - len(mono) / self.sr
            self._buf = np.concatenate([self._buf, mono])
            if len(self._buf) > self.keep:
                cut = len(self._buf) - self.keep
                self._buf = self._buf[cut:]
                self._first += cut

    @property
    def end(self) -> int:
        with self._lock:
            return self._first + len(self._buf)

    def read(self, start: int, n: int) -> np.ndarray:
        """전체 샘플 번호 start 부터 n 개. 없는 부분은 0."""
        out = np.zeros(n, np.float32)
        with self._lock:
            a, b = max(start, self._first), min(start + n, self._first + len(self._buf))
            if b > a:
                out[a - start:b - start] = self._buf[a - self._first:b - self._first]
        return out


class _MDF:
    """한 채널 에코 제거: 다중 지연 블록 주파수 영역 적응 필터(MDF, overlap-save — Speex 와 같은 계열).

    마이크 = 말소리 + 방 소음 + (스피커 소리가 방을 돌아 들어온 것). 스피커로 나간 소리(기준)를
    알므로, 방을 도는 길(지연·울림)을 배워 그만큼 뺍니다. 주파수마다 '기준 에너지 + 방 소음 × β' 로
    나눠 배우는 크기를 정합니다 — 방 소음이 큰 주파수에서 기준이 작을 때 가중치가 터지는 것을 막습니다
    (실측: 이 보정 없이는 출력이 입력보다 36 dB 커짐).
    """

    def __init__(self, B: int, taps_ms: float, sr: int, mu: float, beta: float = 16.0) -> None:
        self.B = B
        self.P = max(1, int(np.ceil(taps_ms / 1000 * sr / B)))
        nb = B + 1
        self.W = np.zeros((self.P, nb), np.complex64)
        self.X = np.zeros((self.P, nb), np.complex64)
        self.prev = np.zeros(B, np.float32)
        self.mu, self.beta = float(mu), float(beta)
        self.k = 0
        self.Sd: np.ndarray | None = None
        self.mins: list[np.ndarray] = []
        self.curmin: np.ndarray | None = None
        self.n = 0
        self.noise = np.zeros(nb, np.float32)

    def _track_noise(self, e: np.ndarray) -> None:
        p = np.abs(np.fft.rfft(np.concatenate([np.zeros(self.B, np.float32), e]))) ** 2
        self.Sd = p if self.Sd is None else 0.8 * self.Sd + 0.2 * p
        self.curmin = self.Sd.copy() if self.curmin is None else np.minimum(self.curmin, self.Sd)
        self.n += 1
        if self.n % 20 == 0:
            self.mins = ([*self.mins, self.curmin])[-8:]
            self.curmin = None
        stack = self.mins + ([self.curmin] if self.curmin is not None else [])
        self.noise = np.min(np.array(stack), axis=0) * 3.0

    def step(self, d: np.ndarray, x: np.ndarray, active: bool) -> tuple[np.ndarray, np.ndarray]:
        """(에코를 뺀 소리, 뺀 에코 추정) — 추정은 남은 에코 억제(MicDSP._ns)에 씁니다."""
        B = self.B
        self.X = np.roll(self.X, 1, axis=0)
        self.X[0] = np.fft.rfft(np.concatenate([self.prev, x]))
        self.prev = x.copy()
        y = np.fft.irfft((self.W * self.X).sum(axis=0), n=2 * B)[B:]
        e = (d - y).astype(np.float32)
        self._track_noise(e)
        if active:
            E = np.fft.rfft(np.concatenate([np.zeros(B, np.float32), e]))
            pw = (np.abs(self.X) ** 2).sum(axis=0)
            gain = self.mu * E / (pw + self.beta * self.P * self.noise + 1e-20)
            self.W += gain[None, :] * np.conj(self.X)
            j = self.k % self.P                       # 한 블록에 한 칸씩 시간 제약(MDF)
            w = np.fft.irfft(self.W[j], n=2 * B)
            w[B:] = 0
            self.W[j] = np.fft.rfft(w)
            self.k += 1
        return e, y.astype(np.float32)


class _DelayEstimator:
    """스피커 → 마이크 에코가 몇 ms 뒤에 오는지(GCC-PHAT). 1초마다 최근 3초로 잽니다.

    장치마다 지연이 다릅니다 — 노트북 스피커 ~110~145ms(실측), USB·블루투스 스피커는 200~500ms.
    에코 제거 필터는 250ms 만 보므로, 그보다 늦게 오는 에코는 통째로 못 뺍니다. Realtek 도 같은 문제로
    지연 추정(EchoDelayEst)을 따로 둡니다. 16kHz 로 줄여 계산해 가볍습니다(1초에 한 번 FFT 2개).
    """

    def __init__(self, sr: int, max_ms: float = 1000.0, win_s: float = 3.0) -> None:
        self.dec = max(1, sr // 16000)
        self.fs = sr / self.dec
        self.max_lag = int(max_ms / 1000 * self.fs)
        self.n = int(win_s * self.fs)
        self.mic = np.zeros(0, np.float32)
        self.ref = np.zeros(0, np.float32)
        self._pm = np.zeros(0, np.float32)
        self._pr = np.zeros(0, np.float32)
        self._mc: list[np.ndarray] = []
        self._rc: list[np.ndarray] = []
        self.since = 0
        self.every = int(self.fs)
        self.last: float | None = None          # 마지막으로 잰 지연(ms)
        self.agree = 0                          # 같은 값이 연달아 나온 횟수

    def push(self, mic: np.ndarray, ref: np.ndarray) -> float | None:
        """HOP 블록(모노)을 넣습니다. 믿을 만한 지연(ms)이 두 번 연달아 같게 나오면 그 값을 돌려줍니다."""
        d = self.dec
        # HOP(512)은 3 으로 나누어떨어지지 않습니다 — 남는 샘플을 다음 블록에 붙여야 신호가 끊기지 않음
        # (버리면 블록마다 2샘플씩 빠져 상관이 무너져 한 번도 못 쟀음)
        pm = np.concatenate([self._pm, mic])
        pr = np.concatenate([self._pr, ref])
        n = (len(pm) // d) * d
        self._pm, self._pr = pm[n:], pr[n:]
        # 블록마다 3초짜리 배열을 다시 만들면 처리가 2배 느려졌음 — 모아 두었다가 잴 때만 합칩니다
        self._mc.append(pm[:n].reshape(-1, d).mean(axis=1))
        self._rc.append(pr[:n].reshape(-1, d).mean(axis=1))
        self.since += n // d
        if self.since < self.every:
            return None
        self.since = 0
        self.mic = np.concatenate([self.mic, *self._mc])[-self.n:]
        self.ref = np.concatenate([self.ref, *self._rc])[-self.n:]
        self._mc, self._rc = [], []
        if len(self.mic) < self.n:
            return None
        if float(np.mean(self.ref ** 2)) < 1e-7:               # 재생이 거의 없으면 안 잼
            return None
        size = 1 << int(np.ceil(np.log2(2 * self.n)))
        M = np.fft.rfft(self.mic, size)
        R = np.fft.rfft(self.ref, size)
        G = M * np.conj(R)
        c = np.fft.irfft(G / (np.abs(G) + 1e-12), size)[: self.max_lag]   # 마이크가 늦는 쪽만
        k = int(np.argmax(c))
        peak = float(c[k])
        # 방 울림은 수십 ms 에 걸쳐 퍼져 있어, 그 안의 다른 탭은 경쟁 봉우리가 아닙니다(±80ms 제외).
        # 그 바깥의 가장 큰 값보다 뚜렷이(1.5배) 커야 믿습니다. 최대 탭은 울림 안에서 몇 ms 씩 옮겨 다니므로
        # (실측 403~410ms) 15ms 안이면 같은 값으로 봅니다.
        w = int(0.08 * self.fs)
        side = np.delete(c, range(max(0, k - w), min(len(c), k + w + 1)))
        if peak < 0.03 or (len(side) and peak < 1.5 * float(np.max(side))):
            self.agree = 0
            return None
        ms = k / self.fs * 1000.0
        self.agree = self.agree + 1 if (self.last is not None and abs(ms - self.last) < 15) else 1
        self.last = ms
        return ms if self.agree >= 2 else None


class MicDSP:
    """빔포밍 → 에코 제거 → 저음 차단 → 잡음 억제. 블록을 넣으면 처리된 모노 샘플이 나옵니다."""

    # 기준(스피커) 프레임의 주파수당 평균 파워가 이보다 작으면 '재생 없음'(약 -70 dBFS 백색잡음 수준)
    REF_ACTIVE = 1e-9

    def __init__(self, samplerate: int = 48000, *, highpass_hz: float = 90.0,
                 aec: bool = True, aec_tail_ms: float = 250.0, aec_mu: float = 0.3,
                 ns_db: float = 20.0, res: float = 1.0, ref: RefBuffer | None = None,
                 started_at: float | None = None) -> None:
        self.sr = int(samplerate)
        self.win = np.sqrt(np.hanning(N_FFT + 1)[:N_FFT]).astype(np.float32)   # periodic sqrt-hann
        self.freqs = np.fft.rfftfreq(N_FFT, 1.0 / self.sr)
        nb = len(self.freqs)
        # 저음 차단: highpass_hz 까지 0, 한 옥타브 위(2배)까지 부드럽게 올림(끊김 소리 방지). 47Hz 간격이라
        # highpass_hz 바로 위 칸까지 열어 두면 51Hz 험이 옆 칸(94Hz)으로 새어 14 dB 밖에 안 줄었음
        hp = float(highpass_hz)
        self.hp_gain = (np.clip(np.log2(np.maximum(self.freqs, 1e-3) / hp), 0.0, 1.0)
                        if hp > 0 else np.ones(nb)).astype(np.float32)
        # 빔포밍(채널 간 교차 스펙트럼, 천천히 갱신)
        self.cross = np.zeros(nb, np.complex64)
        self.pow_ch = np.zeros((2, nb), np.float32)
        # 에코 제거(채널마다 MDF). 기준 소리가 있을 때만 배웁니다.
        self.ref = ref if aec else None
        self.mdf = [_MDF(HOP, aec_tail_ms, self.sr, aec_mu) for _ in range(2)] if aec else []
        self.aec_args = (HOP, aec_tail_ms, self.sr, aec_mu)
        self.tail_ms = float(aec_tail_ms)
        # 에코가 늦게 오는 장치(USB·블루투스 스피커): 기준을 이만큼 늦춰 필터 창(tail) 안에 넣음
        self.bulk = 0                                        # 샘플
        self.delay = _DelayEstimator(self.sr) if aec else None
        # 잡음 억제(최소 통계: 짧게 평활한 파워의 1.5초 최솟값 × 보정)
        self.ns_floor = 10 ** (-abs(float(ns_db)) / 20) if ns_db else 1.0
        self.S = np.zeros(nb, np.float32)
        self.sub_len = max(1, int(0.2 * self.sr / HOP))      # 0.2초짜리 칸
        self.sub_n = 8                                       # 8칸 = 1.6초
        self.sub_mins = np.full((self.sub_n, nb), np.inf, np.float32)
        self.cur_min = np.full(nb, np.inf, np.float32)
        self.frame_i = 0
        self.noise = np.zeros(nb, np.float32)
        self.prev_clean = np.zeros(nb, np.float32)
        # 남은 에코 억제: 에코 추정 파워 × res 를 잡음처럼 봄, 울림 꼬리는 프레임마다 res_decay 배로 놓음
        self.res = float(res)
        self.res_decay = 0.7
        self.R = np.zeros(nb, np.float32)
        # 스트리밍 버퍼
        self.raw_buf = np.zeros((0, 2), np.float32)
        self.in_buf = np.zeros((HOP, 2), np.float32)        # 첫 프레임 앞쪽 반은 0(출력 길이 = 입력 길이)
        self.y_buf = np.zeros((HOP, 2), np.float32)         # 같은 자리의 에코 추정
        self.ola = np.zeros(N_FFT, np.float32)
        self.consumed = 0                                    # 에코 제거까지 간 샘플 수
        self.total_in = 0                                    # 넣은 샘플 수
        self.total_out = 0                                   # 내보낸 샘플 수
        self._skip = HOP                                     # 앞에 붙인 0 만큼 버려 시각을 맞춤
        self._flushing = False
        self.t0 = started_at
        self.stats = {"frames": 0, "echo_frames": 0}

    # -- 단계별 ---------------------------------------------------------
    def _beam(self, XL: np.ndarray, XR: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """두 채널을 주파수마다 위상을 맞춰 더합니다(가장 뚜렷한 소리 쪽으로). 한쪽이 죽었으면 다른 쪽.

        (왼쪽 가중치, 오른쪽 가중치) — 에코 추정도 같은 가중치로 합쳐야 맞습니다."""
        a = 0.95
        self.pow_ch[0] = a * self.pow_ch[0] + (1 - a) * (np.abs(XL) ** 2)
        self.pow_ch[1] = a * self.pow_ch[1] + (1 - a) * (np.abs(XR) ** 2)
        self.cross = a * self.cross + (1 - a) * (XL * np.conj(XR))
        pl, pr = float(self.pow_ch[0].sum()), float(self.pow_ch[1].sum())
        one = np.ones_like(XL)
        if pl < pr * 1e-2:                        # 왼쪽이 20 dB 이상 약함(빈 채널·단자)
            return 0 * one, one
        if pr < pl * 1e-2:
            return one, 0 * one
        phase = self.cross / (np.abs(self.cross) + 1e-20)
        # 마이크 보정(Realtek RTMicCal 과 같은 목적): 두 마이크의 감도가 다르면(부품 편차·가림) 단순 평균은
        # 약한 쪽 잡음을 똑같이 섞습니다. 전체 세기로 맞춘 뒤 더하고, 합친 세기는 두 채널 평균에 둡니다.
        gl = float(np.sqrt((pl + pr) / (2.0 * pl + 1e-30)))
        gr = float(np.sqrt((pl + pr) / (2.0 * pr + 1e-30)))
        return 0.5 * gl * one, 0.5 * gr * phase

    # 시스템 트랙 스레드가 늦으면 기다립니다(최대 이만큼 쌓일 때까지). 그 뒤엔 기준 없이 진행.
    MAX_WAIT_SEC = 0.5

    def _ref_ready(self) -> bool:
        """이번 블록과 같은 시각의 기준 소리가 도착했나. 마이크 스레드가 시스템보다 앞서 달릴 수 있음."""
        if self.ref is None or self._flushing:
            return True
        if len(self.raw_buf) >= self.MAX_WAIT_SEC * self.sr:
            return True
        if self.ref.t0 is None or self.t0 is None:
            return False
        offset = int(round((self.t0 - self.ref.t0) * self.sr))
        return self.ref.end >= self.consumed + offset + HOP

    def _aec(self, blk: np.ndarray, start: int) -> tuple[np.ndarray, np.ndarray]:
        """HOP 샘플 2채널 블록에서 에코를 뺍니다(start = 이 블록 첫 샘플의 번호). (소리, 에코 추정)."""
        if self.ref is None or self.ref.t0 is None or self.t0 is None:
            return blk, np.zeros_like(blk)
        offset = int(round((self.t0 - self.ref.t0) * self.sr))
        r = self.ref.read(start + offset - self.bulk, HOP)
        active = float(np.mean(r * r)) > self.REF_ACTIVE
        if self.delay is not None:
            ms = self.delay.push(blk.mean(axis=1), self.ref.read(start + offset, HOP))
            if ms is not None:
                self._retarget(ms)
        if active:
            self.stats["echo_frames"] += 1
        outs = [m.step(blk[:, c], r, active) for c, m in enumerate(self.mdf)]
        return (np.stack([o[0] for o in outs], axis=1), np.stack([o[1] for o in outs], axis=1))

    def _retarget(self, ms: float) -> None:
        """잰 지연이 필터 창 밖이면 기준을 늦추고(앞 60ms 는 남김) 필터를 새로 배웁니다."""
        lo = self.bulk / self.sr * 1000.0
        if lo + 10.0 <= ms <= lo + self.tail_ms - 60.0:
            return                                          # 이미 창 안 — 그대로
        self.bulk = int(max(0.0, ms - 60.0) / 1000.0 * self.sr)
        self.mdf = [_MDF(*self.aec_args) for _ in range(2)]
        self.stats["delay_ms"] = round(ms, 1)

    def _ns(self, E: np.ndarray, Yb: np.ndarray | None = None) -> np.ndarray:
        """정상 잡음 + 남은 에코를 줄입니다(Wiener 이득, 바닥 = ns_db).

        선형 에코 제거는 이 방의 말소리 에코를 약 6 dB 밖에 못 뺍니다 — 계산해 보니 기준과 마이크의
        상관(coherence)이 낮아 **어떤 선형 필터로도 -47.8 dBFS 아래로 못 내림**(울림·50~200Hz 소음).
        장치 처리(-87 dBFS)도 이 단계(남은 에코 억제)로 내립니다. 에코 추정 |Y|² 를 잡음에 더해, 그만큼만
        줄입니다 — 에코보다 큰 말소리(동시 발화)는 남습니다.
        """
        P = (np.abs(E) ** 2).astype(np.float32)
        self.S = 0.8 * self.S + 0.2 * P if self.frame_i else P
        self.cur_min = np.minimum(self.cur_min, self.S)
        self.frame_i += 1
        if self.frame_i % self.sub_len == 0:
            self.sub_mins = np.roll(self.sub_mins, 1, axis=0)
            self.sub_mins[0] = self.cur_min
            self.cur_min = np.full_like(self.cur_min, np.inf)
        mn = np.minimum(self.sub_mins.min(axis=0), self.cur_min)
        self.noise = np.where(np.isfinite(mn), mn * 3.0, P)
        if self.ns_floor >= 1.0:
            return E
        echo = self.res * (np.abs(Yb) ** 2).astype(np.float32) if Yb is not None else 0.0
        self.R = np.maximum(echo, self.R * self.res_decay)     # 울림 꼬리만큼 천천히 놓음
        total = self.noise + self.R
        post = P / (total + 1e-20)
        prio = 0.98 * self.prev_clean / (total + 1e-20) + 0.02 * np.maximum(post - 2.0, 0.0)
        # 말소리 존재 확률 이득(OM-LSA)도 시험했지만 이 처리에서는 차이가 없었습니다(2026-12-18, 정상 잡음 +
        # 말소리 -40/-50/-55 dBFS: WER·말 사이 잡음 모두 Wiener 와 같음 — 말 사이는 이미 바닥, 말할 때는 p≈1).
        g = np.maximum(prio / (1.0 + prio), self.ns_floor)
        self.prev_clean = (g ** 2) * P
        return E * g

    # -- 스트리밍 ---------------------------------------------------------
    def process(self, block: np.ndarray) -> np.ndarray:
        """(프레임, 채널) 블록 → 처리된 모노 샘플(입력과 같은 길이로 흐르되 약 한 프레임 늦게)."""
        x = np.asarray(block, np.float32)
        if x.ndim == 1:
            x = x[:, None]
        if x.shape[1] == 1:
            x = np.repeat(x, 2, axis=1)
        self.raw_buf = np.concatenate([self.raw_buf, x[:, :2]])
        self.total_in += len(x)
        out = []
        while len(self.raw_buf) >= HOP:
            if not self._ref_ready():
                break
            blk, yb = self._aec(self.raw_buf[:HOP], self.consumed)
            self.raw_buf = self.raw_buf[HOP:]
            self.consumed += HOP
            self.in_buf = np.concatenate([self.in_buf, blk])
            self.y_buf = np.concatenate([self.y_buf, yb])
            while len(self.in_buf) >= N_FFT:
                fr = self.in_buf[:N_FFT]
                XL, XR = np.fft.rfft(fr[:, 0] * self.win), np.fft.rfft(fr[:, 1] * self.win)
                wl, wr = self._beam(XL, XR)
                yf = self.y_buf[:N_FFT]
                Yb = wl * np.fft.rfft(yf[:, 0] * self.win) + wr * np.fft.rfft(yf[:, 1] * self.win)
                E = self._ns((wl * XL + wr * XR) * self.hp_gain, Yb * self.hp_gain)
                self.ola += np.fft.irfft(E, n=N_FFT).astype(np.float32) * self.win
                out.append(self.ola[:HOP].copy())
                self.ola = np.concatenate([self.ola[HOP:], np.zeros(HOP, np.float32)])
                self.in_buf = self.in_buf[HOP:]
                self.y_buf = self.y_buf[HOP:]
                self.stats["frames"] += 1
        y = np.concatenate(out) if out else np.zeros(0, np.float32)
        # 출력 리미터(Realtek SLimiter 자리): 빔포밍·위상 정렬로 원본보다 커질 수 있음. 0.9 위만 부드럽게
        # 눌러 1.0 을 넘지 않게(그대로 자르면 찢어지는 소리).
        big = np.abs(y) > 0.9
        if big.any():
            y = y.copy()
            y[big] = np.sign(y[big]) * (0.9 + 0.1 * np.tanh((np.abs(y[big]) - 0.9) / 0.1))
        if self._skip:
            cut = min(self._skip, len(y))
            y, self._skip = y[cut:], self._skip - cut
        y = y[: max(0, self.total_in - self.total_out)]
        self.total_out += len(y)
        return y

    def flush(self) -> np.ndarray:
        """남은 소리를 내보냅니다(녹음 끝). 지금까지 넣은 길이와 정확히 같아지게 맞춥니다."""
        tail = []
        self._flushing = True                   # 기준 소리를 더 기다리지 않음
        for _ in range(4):                      # 0 을 밀어 넣어 남은 프레임을 끝까지 계산
            if self.total_out >= self.total_in:
                break
            self.raw_buf = np.concatenate([self.raw_buf, np.zeros((N_FFT, 2), np.float32)])
            tail.append(self.process(np.zeros((0, 2), np.float32)))
        return np.concatenate(tail) if tail else np.zeros(0, np.float32)


def processing_mode(cfg, prefix: str = "recording.audio") -> str:
    """<prefix>.mic_processing 을 셋 중 하나로: "program" | "off" | "device".

    "program"(기본) = 장치 처리 끔(RAW) + 프로그램 처리. "off"(또는 false) = 장치 처리도 프로그램 처리도
    끔(마이크가 받은 그대로). "device" = 예전처럼 장치(제조사) 처리를 그대로 녹음.
    """
    raw = cfg.get(f"{prefix}.mic_processing", "program")
    if raw is False:
        return "off"
    if raw is True or raw is None:
        return "program"
    mode = str(raw).strip().lower()
    if mode in ("off", "none", "false", "0", "raw"):
        return "off"
    if mode == "device":
        return "device"
    return "program"


def raw_capture(cfg, prefix: str = "recording.audio") -> bool:
    """마이크를 RAW(장치 처리 끔)로 열지. "device" 일 때만 False."""
    return processing_mode(cfg, prefix) != "device"


def from_config(cfg, prefix: str = "recording.audio") -> dict | None:
    """MicDSP 인자(dict) 또는 None(프로그램 처리 안 함). "program" 일 때만 dict.

    <prefix>.mic_dsp_highpass_hz(90, 0 = 끔) · mic_dsp_aec(true) · mic_dsp_ns_db(20, 0 = 끔)
    """
    if processing_mode(cfg, prefix) != "program":
        return None
    return {
        "highpass_hz": float(cfg.get(f"{prefix}.mic_dsp_highpass_hz", 90.0)),
        "aec": bool(cfg.get(f"{prefix}.mic_dsp_aec", True)),
        "ns_db": float(cfg.get(f"{prefix}.mic_dsp_ns_db", 20.0)),
    }
