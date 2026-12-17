"""마이크를 WASAPI RAW 모드로 엽니다(장치 제조사 처리 끔).

Windows 는 마이크마다 제조사 '오디오 처리 모듈(APO)' 을 끼워 둡니다(잡음 억제·에코 제거·빔포밍 등).
장치마다 하는 일이 달라 같은 프로그램이 PC 마다 다른 소리를 녹음합니다 — 2026-12-15 개발 PC 의 Realtek
모듈은 방 소음을 2초 만에 지워 12초 뒤 비트 0 을 만들었습니다. RAW 모드는 이 처리를 건너뛰고 마이크가
받은 그대로를 줍니다. 같은 처리는 micdsp.py 가 모든 장치에 똑같이 합니다.

soundcard 는 RAW 모드를 고르는 방법을 주지 않아, 장치를 여는 자리(_Device._audio_client) 바로 뒤에서
IAudioClient2::SetClientProperties(Options = AUDCLNT_STREAMOPTIONS_RAW) 를 부릅니다. 녹음 시작
(Initialize) 전에 불러야 효과가 있고, soundcard 는 Activate 와 Initialize 사이에 이 함수를 지납니다.
장치가 RAW 를 지원하지 않거나 무엇이든 실패하면 **조용히 원래대로(기본 모드)** 엽니다 — 녹음이 우선입니다.
결과는 status() 로 볼 수 있습니다(로그에 남김).
"""

from __future__ import annotations

import ctypes
import sys
import threading
import uuid

from ..logging_setup import get as get_logger

log = get_logger("recorder.wasapi_mode")

_IID_IAudioClient2 = uuid.UUID("{726778CD-F60A-4eda-82DE-E47610CD78AA}")
_AUDCLNT_STREAMOPTIONS_RAW = 0x1
_AudioCategory_Other = 0
_VT_SET_CLIENT_PROPERTIES = 16          # IUnknown(3) + IAudioClient(12) + IsOffloadCapable(1)
_VT_RELEASE = 2

_lock = threading.Lock()
_enabled = False
_installed = False
_status: dict[str, str] = {}            # 장치 이름 → "raw" / "기본(이유)"


class _GUID(ctypes.Structure):
    _fields_ = [("b", ctypes.c_byte * 16)]


class _Props(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("bIsOffload", ctypes.c_int32),
                ("eCategory", ctypes.c_int32), ("Options", ctypes.c_int32)]


def _set_raw(audio_client_ptr: int) -> int:
    """IAudioClient 포인터에 RAW 를 요청합니다. HRESULT(0 = 성공)."""
    fn = ctypes.WINFUNCTYPE
    vt = ctypes.cast(audio_client_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    iid = _GUID()
    ctypes.memmove(iid.b, _IID_IAudioClient2.bytes_le, 16)
    p2 = ctypes.c_void_p()
    hr = fn(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p))(vt[0])(audio_client_ptr, ctypes.byref(iid), ctypes.byref(p2))
    if hr != 0 or not p2.value:
        return hr & 0xFFFFFFFF
    v2 = ctypes.cast(p2.value, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    try:
        props = _Props(ctypes.sizeof(_Props), 0, _AudioCategory_Other, _AUDCLNT_STREAMOPTIONS_RAW)
        hr = fn(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_Props))(v2[_VT_SET_CLIENT_PROPERTIES])(
            p2.value, ctypes.byref(props))
    finally:
        fn(ctypes.c_ulong, ctypes.c_void_p)(v2[_VT_RELEASE])(p2.value)
    return hr & 0xFFFFFFFF


def _install() -> bool:
    """soundcard 의 장치 열기에 RAW 요청을 끼웁니다(한 번만). Windows 가 아니면 아무것도 안 함."""
    global _installed
    if _installed:
        return True
    if sys.platform != "win32":
        return False
    try:
        import soundcard.mediafoundation as mf
    except Exception as exc:  # noqa: BLE001 — soundcard 가 없거나 구조가 바뀜
        log.debug("soundcard 를 불러오지 못해 RAW 모드를 쓰지 않습니다: %s", exc)
        return False
    orig = getattr(getattr(mf, "_Device", None), "_audio_client", None)
    if orig is None or not hasattr(mf, "_ffi"):
        log.warning("soundcard 내부 구조가 달라 RAW 모드를 쓰지 않습니다(장치 처리 그대로 녹음).")
        return False

    def _audio_client(self):
        pp = orig(self)
        if not _enabled or getattr(self, "isloopback", True):    # 마이크만(루프백·스피커 제외)
            return pp
        name = str(getattr(self, "name", "") or "")
        try:
            hr = _set_raw(int(mf._ffi.cast("uintptr_t", pp[0])))
        except Exception as exc:  # noqa: BLE001 — 실패하면 기본 모드 그대로
            hr = None
            _note(name, f"기본(오류: {exc})")
        else:
            _note(name, "raw" if hr == 0 else f"기본(장치가 RAW 미지원, 0x{hr:08X})")
        return pp

    mf._Device._audio_client = _audio_client
    _installed = True
    return True


def _note(name: str, what: str) -> None:
    with _lock:
        before = _status.get(name)
        _status[name] = what
    if before != what:
        try:
            fx = describe_effects(name)
        except Exception:  # noqa: BLE001 — 조사 실패는 로그만 빠짐
            fx = ""
        fx = f" [{fx}]" if fx else ""
        if what == "raw":
            log.info("마이크 '%s': 장치 처리 끔(RAW)%s", name, fx)
        else:
            log.warning("마이크 '%s': RAW 모드를 못 써 장치 처리를 그대로 녹음합니다 — %s%s", name, what, fx)


def set_raw(enabled: bool) -> bool:
    """마이크를 RAW 로 열지 정합니다. 실제로 켤 수 있으면 True."""
    global _enabled
    ok = _install() if enabled else _installed
    _enabled = bool(enabled) and ok
    return _enabled


def status() -> dict[str, str]:
    with _lock:
        return dict(_status)


# ---------------------------------------------------------------------
# 장치 처리(APO) 조사 — 어느 제조사든 같은 방식(레지스트리)으로 읽습니다.
# ---------------------------------------------------------------------
# 2026-12-18 개발 PC 조사(공개된 것만 — INF·레지스트리·DLL 문자열, 디스어셈블 안 함):
#   인텔 DMIC 기본 드라이버(intcdmic.inf)에는 APO 가 없고, 삼성용 Realtek 확장 INF 4개가 붙어
#   Realtek APO(RtkIntU642.dll)를 SFX / MFX(볼륨→본처리→역볼륨) / EFX / 호출어 MFX 에 끼웁니다.
#   인텔 DSP 쪽 확장(OEM 라이브러리: 스피커 보호·EQ·DRC, MVA: 호출어)은 녹음 소리를 바꾸지 않습니다.
#   그래서 녹음 처리는 전부 사용자 모드 APO 이고, RAW 모드가 전부 끕니다.
_MMDEV_CAPTURE = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
_PK_DESC = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"          # '마이크 배열'
_PK_IFACE = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"         # '디지털 마이크용 …'
_PK_RAW_SUPPORTED = "{8943b373-388c-4395-b557-bc6dbaffafdb},2"
_PK_DISABLE_SYSFX = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},5"
_FX_SLOTS = {                                                   # PKEY_FX_* / PKEY_CompositeFX_*
    5: "SFX", 6: "MFX", 7: "EFX", 13: "SFX", 14: "MFX", 15: "EFX",
    8: "호출어 SFX", 9: "호출어 MFX", 10: "호출어 EFX", 16: "호출어 SFX", 17: "호출어 MFX",
    18: "호출어 EFX",
}
_FX_FMT = "{d04e05a6-594b-4fb6-a80d-01af5eed7d1d}"


def _reg_values(winreg, root, path: str) -> dict:
    out = {}
    try:
        with winreg.OpenKey(root, path) as k:
            i = 0
            while True:
                try:
                    name, val, _t = winreg.EnumValue(k, i)
                except OSError:
                    break
                out[name.lower()] = val
                i += 1
    except OSError:
        pass
    return out


def _apo_name(winreg, clsid: str) -> str:
    vals = _reg_values(winreg, winreg.HKEY_LOCAL_MACHINE,
                       rf"SOFTWARE\Classes\AudioEngine\AudioProcessingObjects\{clsid}")
    return str(vals.get("friendlyname") or clsid)


def endpoint_effects(name: str) -> dict | None:
    """녹음 장치 이름(soundcard 의 mic.name)으로 장치 처리 정보를 읽습니다. 못 찾거나 Windows 가 아니면 None.

    {"effects": [("SFX", "CRtkRecSFX"), ...], "raw_supported": True/False/None, "sysfx_disabled": bool}
    """
    if sys.platform != "win32" or not name:
        return None
    try:
        import winreg
    except ImportError:
        return None
    want = str(name).strip().lower()
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _MMDEV_CAPTURE)
    except OSError:
        return None
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                return None
            i += 1
            base = rf"{_MMDEV_CAPTURE}\{sub}"
            props = _reg_values(winreg, winreg.HKEY_LOCAL_MACHINE, base + r"\Properties")
            label = f"{props.get(_PK_DESC, '')} ({props.get(_PK_IFACE, '')})".strip().lower()
            if want != label and want not in label:
                continue
            fx = _reg_values(winreg, winreg.HKEY_LOCAL_MACHINE, base + r"\FxProperties")
            effects = []
            for key, val in fx.items():
                if not key.startswith(_FX_FMT):
                    continue
                try:
                    slot = _FX_SLOTS.get(int(key.rsplit(",", 1)[1]))
                except ValueError:
                    slot = None
                if not slot:
                    continue
                for clsid in (val if isinstance(val, list) else [val]):
                    clsid = str(clsid).strip()
                    if clsid and clsid.strip("{}0-"):
                        effects.append((slot, _apo_name(winreg, clsid)))
            raw = props.get(_PK_RAW_SUPPORTED)
            raw_ok = None
            if isinstance(raw, (bytes, bytearray)) and len(raw) >= 10:
                raw_ok = raw[8:10] != b"\x00\x00"                     # VT_BOOL: 0xFFFF = 참
            return {"effects": effects, "raw_supported": raw_ok,
                    "sysfx_disabled": bool(props.get(_PK_DISABLE_SYSFX) or
                                           fx.get(_PK_DISABLE_SYSFX))}


def describe_effects(name: str) -> str:
    """사람이 읽을 한 줄. 정보를 못 읽으면 ""."""
    info = endpoint_effects(name)
    if info is None:
        return ""
    if not info["effects"]:
        return "장치 처리 없음"
    names = ", ".join(sorted({n for _s, n in info["effects"]}))
    raw = {True: "RAW 지원", False: "RAW 미지원", None: "RAW 지원 여부 모름"}[info["raw_supported"]]
    off = " · 오디오 향상 꺼짐" if info["sysfx_disabled"] else ""
    return f"장치 처리 {len(info['effects'])}개({names}) · {raw}{off}"
