#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
claude_usage_tray.py — Claude 구독 사용량 상주 앱 (macOS 메뉴바 / Windows 트레이)

claude.ai 의 Settings -> Usage 와 같은 데이터(현재 5시간 세션 / 7일 주간 한도)를
항상 띄워두고 흘끗 확인하는 상주형 앱입니다. Claude Code 가 로컬에 저장해 둔
OAuth 토큰을 재사용하므로 별도의 API 키가 필요 없습니다.

플랫폼별로 네이티브 방식이 자동 선택됩니다.
  - macOS  : 메뉴바에 "🟡 37%" 식으로 표시(rumps). 클릭하면 전체 내역 드롭다운.
  - Windows: 트레이 아이콘이 세션 사용률 링(색상: 초록/노랑/빨강)으로 표시(pystray).
             마우스를 올리면 요약 툴팁, 우클릭하면 전체 내역 메뉴.

설치 (상주 앱 실행에 필요):
  - macOS  :  pip install rumps
  - Windows:  pip install pystray pillow

실행:
  python3 claude_usage_tray.py          # 상주 앱 (메뉴바/트레이)
  python3 claude_usage_tray.py --cli      # 터미널 1회 출력 (의존성 불필요)
  python3 claude_usage_tray.py --json     # 민감 키를 마스킹한 JSON 출력
  python3 claude_usage_tray.py --raw      # 원본 JSON 출력 (공유 금지)

응용프로그램(.app / .exe)으로 빌드 — 각 OS에서 한 번씩:
  pip install pyinstaller
  # macOS:
  pyinstaller --windowed --name "Claude Usage" claude_usage_tray.py
  #   메뉴바 전용(Dock 아이콘 숨김)으로 만들려면 빌드 후:
  #   /usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" \\
  #       "dist/Claude Usage.app/Contents/Info.plist"
  # Windows:
  pyinstaller --noconsole --onefile --name "Claude Usage" claude_usage_tray.py

주의: Claude Code 가 '구독'(Pro/Max/Team)으로 로그인돼 있어야 합니다. 비공식
      엔드포인트라 어느 날 막히면 아래 BETA_HEADER / CLIENT_UA 상수만 고치면 됩니다.
"""

import json
import os
import sys
import time
import platform
import threading
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path


def _default_cache_file() -> Path:
    if platform.system() == "Darwin":
        base = Path.home() / "Library" / "Caches"
    elif platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "claude_session_checker" / "claude_usage_cache.json"


# ---------------------------------------------------------------------------
# 설정값
# ---------------------------------------------------------------------------
USAGE_URL        = "https://api.anthropic.com/api/oauth/usage"
BETA_HEADER      = "oauth-2025-04-20"   # 없으면 401. 향후 바뀔 수 있음.
CLIENT_UA        = "claude-code/2.1.4"  # 없으면 즉시/지속 429.
CACHE_TTL        = 300                  # 초. 이 시간 안에는 네트워크 없이 캐시 사용.
REFRESH_SECONDS  = 300                  # 자동 새로고침 간격(초). 429 방지를 위해 5분.
UI_TICK_SECONDS  = 2                    # UI 갱신 주기(초).
TIMEOUT          = 10
CACHE_FILE       = _default_cache_file()
SENSITIVE_JSON_KEYS = {
    "accesstoken", "refreshtoken", "idtoken", "token", "authorization",
    "apikey", "secret", "email", "userid", "accountid", "organizationid",
}


# ===========================================================================
# 데이터 계층  (창 버전 / CLI 버전과 동일 — 검증된 로직)
# ===========================================================================
def _config_dir() -> Path:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(cfg) if cfg else (Path.home() / ".claude")


def _read_creds_file(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Claude Code 버전에 따라 OAuth 값이 최상위에 있거나 claudeAiOauth 아래에 있다.
    return data.get("claudeAiOauth", data)


def _read_keychain():
    if platform.system() != "Darwin":
        return None
    # Claude Code 릴리스별로 Keychain 서비스명이 달라서 알려진 후보를 순서대로 확인한다.
    for service in ("Claude Code-credentials", "claude-code", "Claude Code"):
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", service, "-w"],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if out.returncode == 0 and out.stdout.strip():
            try:
                data = json.loads(out.stdout.strip())
            except ValueError:
                continue
            return data.get("claudeAiOauth", data)
    return None


def get_oauth():
    tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if tok:
        return {"accessToken": tok.strip(), "expiresAt": None,
                "source": "env:CLAUDE_CODE_OAUTH_TOKEN"}
    # 우선순위: 명시적 환경변수 -> Claude 설정 파일 -> macOS Keychain.
    creds_path = _config_dir() / ".credentials.json"
    oauth = _read_creds_file(creds_path)
    if oauth and oauth.get("accessToken"):
        oauth["source"] = str(creds_path)
        return oauth
    oauth = _read_keychain()
    if oauth and oauth.get("accessToken"):
        oauth["source"] = "macOS Keychain"
        return oauth
    return None


def _load_cache():
    try:
        if CACHE_FILE.is_symlink():
            return None
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _prepare_cache_file():
    CACHE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        if CACHE_FILE.parent.is_symlink():
            raise OSError("cache directory is a symlink")
        os.chmod(CACHE_FILE.parent, 0o700)
        if CACHE_FILE.exists() and CACHE_FILE.is_symlink():
            raise OSError("cache file is a symlink")
        if CACHE_FILE.exists():
            os.chmod(CACHE_FILE, 0o600)


def _save_cache(payload):
    try:
        _prepare_cache_file()
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(CACHE_FILE, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        if os.name != "nt":
            os.chmod(CACHE_FILE, 0o600)
    except OSError:
        pass


def _safe_http_error(e):
    reason = str(getattr(e, "reason", None) or getattr(e, "msg", "") or "").strip()
    return f"HTTP {e.code}" + (f": {reason[:80]}" if reason else "")


def fetch_usage(token, use_cache=True):
    cache = _load_cache()
    if use_cache and cache and (time.time() - cache.get("fetched_at", 0) < CACHE_TTL):
        return cache["data"], True
    # Claude Code가 쓰는 OAuth 엔드포인트라 Authorization 외에도 beta/UA 헤더가 필요하다.
    req = urllib.request.Request(USAGE_URL, method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("anthropic-beta", BETA_HEADER)
    req.add_header("User-Agent", CLIENT_UA)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        _save_cache({"fetched_at": time.time(), "data": data})
        return data, False
    except urllib.error.HTTPError as e:
        # 트레이 앱은 상주해야 하므로, 서버 오류가 나도 마지막 성공 값을 우선 보여준다.
        if cache:
            return cache["data"], True
        raise RuntimeError(_safe_http_error(e)) from e
    except urllib.error.URLError as e:
        if cache:
            return cache["data"], True
        raise RuntimeError(f"네트워크 오류: {e.reason}") from e


def token_expired(oauth) -> bool:
    exp = oauth.get("expiresAt")
    if not exp:
        return False
    try:
        n = float(exp)
        # 저장 형식이 초 단위 Unix time이거나 밀리초 단위 Unix time일 수 있다.
        if n > 1e12:
            n /= 1000.0
        return n < time.time()
    except (TypeError, ValueError):
        dt = _parse_dt(exp)
        return bool(dt and dt < datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# 값 변환 / 표현 헬퍼
# ---------------------------------------------------------------------------
def _parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _fmt_reset(s):
    dt = _parse_dt(s)
    if not dt:
        return "—"
    secs = int((dt - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return "곧 리셋"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}일")
    if h:
        parts.append(f"{h}시간")
    if m and not d:
        parts.append(f"{m}분")
    # 하루 이상 남았을 때는 분을 생략해 메뉴 폭이 계속 흔들리지 않게 한다.
    return f"{' '.join(parts) or '<1분'} 후"


def _pct(util):
    if util is None:
        return None
    try:
        return max(0.0, min(100.0, float(util)))
    except (TypeError, ValueError):
        return None


WINDOW_KEYS = [
    ("현재 세션 (5시간)",        "five_hour"),
    ("주간 · 전체 모델 (7일)",   "seven_day"),
    ("주간 · Opus (7일)",        "seven_day_opus"),
    ("주간 · Sonnet (7일)",      "seven_day_sonnet"),
]
KEY_LABEL = {key: label for (label, key) in WINDOW_KEYS}


def summarize(data):
    """원본 응답을 화면 표시용으로 정규화."""
    out = {"by_key": {}, "session_pct": None, "worst_pct": None, "extra": None}
    worst = None
    for label, key in WINDOW_KEYS:
        w = data.get(key)
        pct = _pct(w.get("utilization")) if w else None
        reset = _fmt_reset(w.get("resets_at")) if w else None
        out["by_key"][key] = {"label": label, "pct": pct, "reset": reset, "present": w is not None}
        if key == "five_hour":
            out["session_pct"] = pct
        if pct is not None:
            worst = pct if worst is None else max(worst, pct)
    out["worst_pct"] = worst
    # extra_usage는 사용자 계정 설정에 따라 없거나 비활성 상태일 수 있다.
    ex = data.get("extra_usage") or {}
    if ex.get("is_enabled"):
        out["extra"] = {"pct": _pct(ex.get("utilization")),
                        "monthly_limit": ex.get("monthly_limit"),
                        "used_credits": ex.get("used_credits")}
    return out


def _status_color_rgb(pct):
    if pct is None:
        return (150, 150, 150)
    if pct < 50:
        return (63, 185, 80)
    if pct < 80:
        return (210, 153, 34)
    return (248, 81, 73)


def _status_emoji(pct):
    if pct is None:
        return "○"
    if pct < 50:
        return "🟢"
    if pct < 80:
        return "🟡"
    return "🔴"


# 메뉴/툴팁 텍스트 — 두 백엔드가 공유. 인자는 poller 의 최신 결과(res).
def window_line(res, key):
    label = KEY_LABEL[key]
    if not res or res.get("error") or not res.get("data"):
        return f"{label}: —"
    w = res["data"].get(key)
    if not w:
        return f"{label}: 해당 없음"
    pct = _pct(w.get("utilization"))
    p = f"{pct:.0f}%" if pct is not None else "?"
    return f"{label}: {p}   리셋 {_fmt_reset(w.get('resets_at'))}"


def extra_line(res):
    if not res or not res.get("data"):
        return "추가 사용량: —"
    ex = res["data"].get("extra_usage") or {}
    if not ex.get("is_enabled"):
        return "추가 사용량: 미사용"
    pct = _pct(ex.get("utilization"))
    return f"추가 사용량: {pct:.0f}%" if pct is not None else "추가 사용량: 활성화됨"


def updated_line(res):
    if not res:
        return "불러오는 중…"
    if res.get("error") == "no_token":
        return "토큰 없음 · Claude Code 로그인 필요"
    if res.get("error"):
        return f"오류: {str(res['error'])[:40]}"
    t = datetime.fromtimestamp(res["ts"]).strftime("%H:%M:%S")
    tag = " · 캐시" if res.get("from_cache") else ""
    warn = " · 토큰 만료? (`claude` 실행)" if res.get("expired") else ""
    return f"마지막 갱신 {t}{tag}{warn}"


def menubar_title(res):
    """macOS 메뉴바 / Windows 툴팁용 짧은 요약."""
    if not res or res.get("error"):
        return "Claude ⚠"
    s = summarize(res["data"])
    # 숫자는 현재 5시간 세션을 보여주고, 색상은 모든 한도 중 가장 높은 사용률을 반영한다.
    emoji = _status_emoji(s["worst_pct"])
    sp = s["session_pct"]
    return f"{emoji} {sp:.0f}%" if sp is not None else f"{emoji} –"


def tooltip_text(res):
    if not res:
        return "Claude 사용량 — 불러오는 중…"
    if res.get("error") == "no_token":
        return "Claude — 토큰 없음 (Claude Code 로그인 필요)"
    if res.get("error"):
        return "Claude — 오류 (메뉴 확인)"
    s = summarize(res["data"])
    sess = s["session_pct"]
    week = s["by_key"]["seven_day"]["pct"]
    a = f"세션 {sess:.0f}%" if sess is not None else "세션 –"
    b = f"주간 {week:.0f}%" if week is not None else "주간 –"
    return f"Claude · {a} · {b}"


def is_present(res, key):
    return bool(res and res.get("data") and res["data"].get(key))


def is_extra_enabled(res):
    return bool(res and res.get("data") and (res["data"].get("extra_usage") or {}).get("is_enabled"))


# ===========================================================================
# 백그라운드 폴러 — 네트워크를 UI 루프와 분리
# ===========================================================================
class UsagePoller:
    def __init__(self, interval=REFRESH_SECONDS):
        self.interval = interval
        self._lock = threading.Lock()
        self._latest = None
        self._stop = threading.Event()
        self._kick = threading.Event()
        self._thread = None

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def trigger(self):
        # 수동 새로고침은 다음 interval을 기다리지 않고 루프를 깨우는 방식으로 처리한다.
        self._kick.set()

    def stop(self):
        self._stop.set()
        self._kick.set()

    def get(self):
        with self._lock:
            return self._latest

    def _loop(self):
        while not self._stop.is_set():
            self._fetch_once()
            # Event.wait 덕분에 정기 폴링과 수동 새로고침, 종료 신호를 같은 경로로 처리한다.
            self._kick.wait(self.interval)
            self._kick.clear()

    def _fetch_once(self):
        res = {"data": None, "from_cache": False, "source": None,
               "expired": False, "error": None, "ts": time.time()}
        try:
            oauth = get_oauth()
            if not oauth or not oauth.get("accessToken"):
                res["error"] = "no_token"
            else:
                res["expired"] = token_expired(oauth)
                res["source"] = oauth.get("source")
                data, fc = fetch_usage(oauth["accessToken"], use_cache=True)
                res["data"], res["from_cache"] = data, fc
        except Exception as e:               # noqa: BLE001
            res["error"] = str(e)
        with self._lock:
            self._latest = res


# ===========================================================================
# Windows 트레이 아이콘 이미지 (PIL)
# ===========================================================================
def make_tray_image(session_pct, worst_pct, size=64):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad, w = 6, 7
    box = [pad, pad, size - pad, size - pad]
    d.ellipse(box, outline=(120, 120, 120, 110), width=w)          # 트랙
    col = _status_color_rgb(worst_pct if worst_pct is not None else session_pct)
    if session_pct and session_pct > 0:                            # 세션 사용률 호
        # -90도에서 시작하면 진행 호가 12시 방향부터 시계방향으로 채워진다.
        end = -90 + 360 * min(session_pct, 100) / 100.0
        d.arc(box, -90, end, fill=col + (255,), width=w)
    return img


# ===========================================================================
# macOS 백엔드 (rumps)
# ===========================================================================
def run_macos():
    try:
        import rumps
    except ImportError:
        sys.stderr.write("rumps 가 필요합니다:  pip install rumps\n"
                         "  (우선 확인만:  python3 claude_usage_tray.py --cli)\n")
        return 1

    poller = UsagePoller()

    class App(rumps.App):
        def __init__(self):
            super().__init__("Claude", title="Claude …", quit_button="종료")
            self.poller = poller
            # rumps.MenuItem은 callback이 필요하므로 표시 전용 행에는 빈 콜백을 붙인다.
            noop = (lambda _: None)
            self.mi = {k: rumps.MenuItem(window_line(None, k), callback=noop)
                       for _, k in WINDOW_KEYS}
            self.mi_extra = rumps.MenuItem(extra_line(None), callback=noop)
            self.mi_updated = rumps.MenuItem(updated_line(None), callback=noop)
            self.refresh_item = rumps.MenuItem("지금 새로고침", callback=self.on_refresh)
            self.menu = [
                self.mi["five_hour"], self.mi["seven_day"],
                self.mi["seven_day_opus"], self.mi["seven_day_sonnet"],
                None, self.mi_extra,
                None, self.refresh_item, self.mi_updated,
            ]
            self.timer = rumps.Timer(self.tick, UI_TICK_SECONDS)
            self.timer.start()
            self.poller.start()

        def on_refresh(self, _):
            self.poller.trigger()

        def tick(self, _):
            res = self.poller.get()
            self.title = menubar_title(res)
            # 네트워크 조회는 poller가 처리하고, UI 타이머는 최신 스냅샷만 반영한다.
            for _, k in WINDOW_KEYS:
                self.mi[k].title = window_line(res, k)
            self.mi_extra.title = extra_line(res)
            self.mi_updated.title = updated_line(res)

    App().run()
    return 0


# ===========================================================================
# Windows / 기타 백엔드 (pystray)
# ===========================================================================
def run_tray():
    try:
        import pystray
        from PIL import Image  # noqa: F401  (make_tray_image 에서 사용)
    except ImportError:
        sys.stderr.write("pystray 와 Pillow 가 필요합니다:  pip install pystray pillow\n"
                         "  (우선 확인만:  python3 claude_usage_tray.py --cli)\n")
        return 1

    poller = UsagePoller()
    noop = (lambda icon, item: None)

    def img():
        res = poller.get()
        if res and res.get("data"):
            s = summarize(res["data"])
            return make_tray_image(s["session_pct"], s["worst_pct"])
        return make_tray_image(None, None)

    def on_refresh(icon, item):
        poller.trigger()

    def on_quit(icon, item):
        poller.stop()
        icon.visible = False
        icon.stop()

    menu = pystray.Menu(
        # pystray는 callable label/visible을 지원해서 메뉴를 열 때 최신 poller 값을 평가한다.
        pystray.MenuItem(lambda i: window_line(poller.get(), "five_hour"), noop),
        pystray.MenuItem(lambda i: window_line(poller.get(), "seven_day"), noop),
        pystray.MenuItem(lambda i: window_line(poller.get(), "seven_day_opus"), noop,
                         visible=lambda i: is_present(poller.get(), "seven_day_opus")),
        pystray.MenuItem(lambda i: window_line(poller.get(), "seven_day_sonnet"), noop,
                         visible=lambda i: is_present(poller.get(), "seven_day_sonnet")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda i: extra_line(poller.get()), noop,
                         visible=lambda i: is_extra_enabled(poller.get())),
        pystray.MenuItem(lambda i: updated_line(poller.get()), noop, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("지금 새로고침", on_refresh),
        pystray.MenuItem("종료", on_quit),
    )

    icon = pystray.Icon("claude_usage", img(), "Claude 사용량 — 불러오는 중…", menu)

    def setup(ic):
        ic.visible = True
        poller.start()

        def updater():
            # 트레이 아이콘과 툴팁은 메뉴와 달리 자동 재평가되지 않아 별도 루프로 갱신한다.
            while getattr(ic, "visible", False):
                try:
                    ic.icon = img()
                    ic.title = tooltip_text(poller.get())
                    ic.update_menu()
                except Exception:
                    pass
                time.sleep(UI_TICK_SECONDS)

        threading.Thread(target=updater, daemon=True).start()

    icon.run(setup=setup)
    return 0


# ===========================================================================
# CLI 출력 (--cli / --json)
# ===========================================================================
def _ansi_bar(pct, width=24, color=True):
    if pct is None:
        return "[" + "·" * width + "]   데이터 없음"
    filled = max(0, min(width, int(round(pct / 100 * width))))
    bar = "█" * filled + "░" * (width - filled)
    if color:
        c = "\033[32m" if pct < 50 else ("\033[33m" if pct < 80 else "\033[31m")
        bar = f"{c}{bar}\033[0m"
    return f"[{bar}] {pct:5.1f}%"


def render_cli(data, from_cache):
    color = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
    print("\n  ─── Claude 구독 사용량 ───\n")
    for label, key in WINDOW_KEYS:
        w = data.get(key)
        print(f"  {label}")
        if w:
            print(f"    {_ansi_bar(_pct(w.get('utilization')), color=color)}"
                  f"   리셋까지 {_fmt_reset(w.get('resets_at'))}")
        else:
            print("    (해당 없음 / 데이터 없음)")
        print()
    ex = data.get("extra_usage") or {}
    if ex.get("is_enabled"):
        print("  추가 사용량 (Extra usage): 활성화됨")
        print(f"    {_ansi_bar(_pct(ex.get('utilization')), color=color)}\n")
    if from_cache:
        print("  * 캐시된 값입니다.\n")


def _is_sensitive_json_key(key):
    normalized = "".join(ch for ch in str(key).lower() if ch.isalnum())
    return normalized in SENSITIVE_JSON_KEYS


def _redact_for_output(value):
    if isinstance(value, dict):
        return {k: ("<redacted>" if _is_sensitive_json_key(k) else _redact_for_output(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_for_output(v) for v in value]
    return value


# ===========================================================================
# main
# ===========================================================================
def main(argv):
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0

    if "--json" in argv or "--raw" in argv or "--cli" in argv:
        # CLI 모드는 트레이 의존성 없이 같은 데이터 계층만 실행한다.
        fresh = "--fresh" in argv or "--no-cache" in argv
        oauth = get_oauth()
        if not oauth or not oauth.get("accessToken"):
            sys.stderr.write("OAuth 토큰을 찾지 못했습니다. (Claude Code 로그인 또는 "
                             "CLAUDE_CODE_OAUTH_TOKEN 환경변수 필요)\n")
            return 2
        try:
            data, from_cache = fetch_usage(oauth["accessToken"], use_cache=not fresh)
        except RuntimeError as e:
            sys.stderr.write(f"오류: {e}\n")
            return 1
        if "--raw" in argv:
            sys.stderr.write("주의: --raw는 원본 응답을 그대로 출력합니다. 공유하지 마세요.\n")
            print(json.dumps(data, ensure_ascii=False, indent=2))
        elif "--json" in argv:
            print(json.dumps(_redact_for_output(data), ensure_ascii=False, indent=2))
        else:
            render_cli(data, from_cache)
        return 0

    if platform.system() == "Darwin":
        return run_macos()
    return run_tray()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
