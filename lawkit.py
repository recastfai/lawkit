#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lawkit: 법제처 국가법령정보 Open API(DRF) 위에 얹은 얇은 도구.

korean-law MCP와 함께 쓰는 보완 도구다. 세무 검토에서 자주 막히던 것을 채운다.
  1) 부칙(적용례·경과조치) 원문 조회                → law_addenda
  2) 조문 본문 키워드 검색(법령 전문을 훑어서)         → law_grep
  3) 조문 원문·특정 시행일 판 인출, JSON 우선          → law_article / law_versions
  4) 조문 안의 참조 조문·위임 문구 따라가기            → law_refs
  5) 국세청 예규를 제목+본문으로 검색                → nts_search
  6) 예규 요약표(사실관계·질의요지·요지·회신 앞부분)·본문 묶음 파일 → nts_pack
  7) 조례·규칙(자치법규) 기준일 판 조문·판 목록(폐지 판 포함), 부칙 시행일 단서 경고 → ordin_article / ordin_versions
     예규 본문(요지·회신·질의내용 전문)은 법제처 API에 없어 taxlaw.nts.go.kr에서 받는다.

설계 메모(2026-09 실측)
- 법제처 XML 엔드포인트가 통째로 죽은 날이 있었다(2026-09-16·17). JSON(type=JSON)은 살아 있었다. JSON만 쓴다.
- lawSearch의 `law`는 1건이면 dict, 여러 건이면 list. 둘 다 받는다.
- JO 파라미터는 6자리 "조번호4+가지번호2". 제103조의30 → 010330.
- 조문·검색은 target=eflaw에 연혁에서 선택한 MST·시행일을 함께 보낸다. target=law의 공포판 본문과 구분한다. 부칙은 관련 개정 공포판을 target=law로 조회한다.
- 조문·부칙 내용은 문자열/dict/list가 섞여 오므로 재귀로 편다. JO 조회에도 장·절 제목 단위(조문여부='전문')가 끼어 온다.
- 인증키(OC)는 요청 URL에만 넣고, 응답·오류·캐시 어디에도 남기지 않는다. 법제처 응답 속 상세 링크의 'OC=<키>'도 저장 전에 가리고, 0.3.0 전 버전이 남긴 캐시는 실행할 때 가린다.

의존성: 표준 라이브러리만. Windows(PYTHONUTF8=1)·WSL 동일.
실행:  python lawkit.py --mcp                       (Claude Code MCP 서버, stdio)
       python lawkit.py article 법인세법 제73조 [--efyd 20260101] [--refresh]
       python lawkit.py addenda "법인세법 시행규칙" --require 제43조 --grep 적용례 경과조치 --last 6
       python lawkit.py grep 부가가치세법 등록 공제하지 --all [--efyd 20250101]
       python lawkit.py versions 법인세법
       python lawkit.py refs "법인세법 시행령" 제89조
       python lawkit.py nts 가지급금 [--scope both|title|body] [--display 20] [--page 1]
       python lawkit.py pack 200000000000013380 010000000000025173 --out triage.md [--full]
       python lawkit.py ordin "서울특별시 시세 감면 조례" 제3조 [--efyd 20200601] [--ordin-id ID]   (조 생략 시 목차)
       python lawkit.py ordin-versions "서울특별시 시세 감면 조례"
       python lawkit.py --selftest                   (오프라인 단위검사 → 네트워크 preflight → 실 API 2건)
       python lawkit.py --selftest-full              (위와 같고 실 API는 회귀 검사 전체)
       python lawkit.py --version
인증키: 환경변수 LAW_OC. Windows에서는 다음으로 Windows가 보관한 사용자·시스템 환경변수 LAW_OC(0.3.5). 없으면 ~/.claude.json, Claude 데스크톱 앱 설정(claude_desktop_config.json)의 korean-law·lawkit 항목(사용자·기본 범위)의 env를 읽고,
그래도 없으면 Korean Law MCP 항목(이름이 달라도 korean-law-mcp 패키지나 mcp.gomdori.app/law·korean-law-mcp.fly.dev 주소를 가리키면)의
env, apikey 등 헤더(공개 서버 주소일 때만), 주소의 ?oc=를 읽는다.
찾았는지는 python lawkit.py --check-key (키 값은 출력하지 않음, 종료 코드 0=있음 1=없음).
"""
import json, os, re, sys, time, sqlite3, hashlib, urllib.request, urllib.parse, argparse, pathlib, threading
from concurrent.futures import ThreadPoolExecutor

from datetime import datetime, timedelta, timezone

API = "https://www.law.go.kr/DRF/"
CACHE_DIR = pathlib.Path(os.environ.get("LAWKIT_CACHE", pathlib.Path.home() / ".cache" / "lawkit"))
TTL_SEARCH, TTL_LAW = 6 * 3600, 7 * 24 * 3600
# 판 목록(lawSearch law/eflaw)은 하루 단위로 바뀐다. MST로 지정한 본문은 그 판 고유의 문언이라 바뀌지 않는다.
TTL_VERSIONS, TTL_FIXED_BODY = TTL_SEARCH, 3650 * 24 * 3600
__version__ = "0.3.5"
MIN_PY = (3, 10)  # 지원 기준 최소 파이썬 판(README 설치 요건). 실행 시험은 3.11·3.12만. 그 아래는 경고만 낸다(3.10 전용 문법·표준 라이브러리 0건)


def _workers(v):
    """동시 요청 수를 1~16으로 묶는다. 숫자가 아니면 6(0이면 첫 요청부터 멈추고 음수는 서버가 안 떴다, 2026-12-06 리뷰 F13)."""
    try:
        return max(1, min(int(str(v).strip()), 16))
    except (TypeError, ValueError):
        return 6


WORKERS = _workers(os.environ.get('LAWKIT_WORKERS', '6'))  # 동시 요청 수(법제처·국세청 부하를 고려한 상한)
_KST = timezone(timedelta(hours=9))


def _today(now=None):
    """기준일 기본값 '오늘'은 한국 날짜다. UTC로 도는 기계에서 KST 0~9시에 전날 판을 고르지 않게(2026-12-06 리뷰 F9). now는 단위검사용."""
    return (now or datetime.now(_KST)).astimezone(_KST).strftime("%Y%m%d")


_RUN_WARN, _RUN_WARN_LOCK = [], threading.Lock()


def _warn(msg):
    """도구 한 번 실행 중 생긴 경고(캐시를 못 씀, 깨진 글자 등). 결과의 lawkit_warnings로 나간다."""
    with _RUN_WARN_LOCK:
        if msg not in _RUN_WARN and len(_RUN_WARN) < 50:  # 도구를 직접 import해 오래 돌리는 스크립트에서 끝없이 쌓이지 않게
            _RUN_WARN.append(msg)


def _take_warnings():
    with _RUN_WARN_LOCK:
        w = list(_RUN_WARN)
        _RUN_WARN.clear()
    return w


def _with_warnings(fn):
    """fn을 실행하고 그동안 생긴 경고를 결과 맨 앞 lawkit_warnings로 붙인다. 오류로 끝나면 경고를 예외에 실어 오류문 뒤에 붙인다."""
    _take_warnings()
    try:
        r = fn()
    except Exception as e:
        e.lawkit_warnings = _take_warnings()
        raise
    w = _take_warnings()
    return dict(lawkit_warnings=w, **r) if w and isinstance(r, dict) and "lawkit_warnings" not in r else r


def _warn_tail(w):
    return ("\n[lawkit 경고] " + " / ".join(w)) if w else ""


def _front(d, *keys):
    """요약·잘림·실패·경고 칸을 결과 앞으로. Claude Code는 5만 자 넘는 결과를 파일로 돌리고 앞부분부터 읽는다(2026-12-06 리뷰 F8)."""
    return {**{k: d[k] for k in keys if k in d}, **d}
_HTTP_SLOTS = threading.BoundedSemaphore(WORKERS)  # 바깥·안쪽 병렬이 겹쳐도 law.go.kr 동시 요청은 WORKERS개까지
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
PAGE = 100  # lawSearch display 최대치


class ConfigError(Exception):
    pass


_OC_MEMO = {}


def _desktop_configs():
    """데스크톱 앱 설정 파일 후보. Windows Microsoft Store판(MSIX)은 %APPDATA% 아래에 새로 만든 파일을 패키지 전용 위치
    (%LOCALAPPDATA%\\Packages\\Claude_<id>\\LocalCache\\Roaming\\Claude)에 쓰고 그곳을 먼저 연다(Microsoft MSIX 문서 'Write under AppData'). 0.3.5부터 둘 다 본다."""
    out = []
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        try:
            out += sorted(pathlib.Path(os.environ["LOCALAPPDATA"], "Packages").glob("Claude_*/LocalCache/Roaming/Claude/claude_desktop_config.json"))
        except OSError:
            pass
    p = _desktop_config()
    return out + ([p] if p else [])


def _desktop_config():
    """Claude 데스크톱 앱 설정 파일 경로."""
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return pathlib.Path(base) / "Claude" / "claude_desktop_config.json" if base else None
    if sys.platform == "darwin":
        return pathlib.Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return pathlib.Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


# Korean Law MCP 서버가 법제처 키로 받는 헤더. 서버(src/server/http-server.ts 300~314행, 2026-12-06 확인)가 보는 순서 그대로다.
# Authorization은 빼었다: 직접 운영하는 서버에 MCP_AUTH_TOKEN을 켜면 그 헤더에 서버 접근 토큰이 들어가므로(docs/SELF-HOSTING.md), 법제처로 보내면 안 된다.
_OC_HEADERS = ("apikey", "law_oc", "law-oc", "x-api-key", "x-law-oc")
# 안내문 예시 값. 키가 아니다(법제처 가이드의 test, Korean Law MCP 안내문의 예시 등)
_OC_EXAMPLES = {"honggildong", "test", "your_key", "your-key", "yourkey", "your-api-key", "your_api_key", "your_oc", "your_oc_key", "your-oc-key",
                "api_key", "oc_key", "본인키", "내키", "발급받은키", "인증키"}


def _oc_value(v, strict=True):
    """키 후보 값 정리. 키가 아니면 빈 문자열: 빈 값, '$VAR'·'${…}' 자리표시, 안내문 예시 값.
    strict(주소·헤더 값)면 공백·'<'·'>'·ASCII 밖 글자가 든 값('<본인키>', '발급받은 키')도 예시로 본다.
    LAW_OC 환경변수·env 값은 사용자가 그 이름으로 직접 넣은 값이라 strict를 끈다(형식이 공식 문서에 없어 진짜 키를 막지 않으려고)."""
    v = v.strip() if isinstance(v, str) else ""
    if not v or v.startswith("$") or "${" in v or re.search(r"%[^%\s]+%", v) or v.lower() in _OC_EXAMPLES:  # %VAR%: 풀리지 않은 Windows식 자리표시(0.3.5)
        return ""
    if strict and (not v.isascii() or any(c.isspace() or c in "<>" for c in v)):
        return ""
    return v


def _oc_in_url(u):
    """주소 문자열의 oc 쿼리 값(이름 대소문자 무시, 처음 것). 없거나 주소가 깨졌으면 빈 문자열."""
    if not isinstance(u, str) or "oc=" not in u.lower():
        return ""
    try:
        pairs = urllib.parse.parse_qsl(urllib.parse.urlsplit(u.strip()).query)
    except ValueError:
        return ""
    for k, v in pairs:
        if k.lower() == "oc":
            return _oc_value(v)
    return ""


def _oc_in_entry(s):
    """MCP 항목 하나에서 (인증키, 찾은 방식). env의 LAW_OC → 헤더(_OC_HEADERS 순서. mcp-remote의 '--header 이름:값' 인자 포함, 공개 서버 항목만) → url·args 속 ?oc= 순서.
    헤더를 주소보다 먼저 보는 것은 Korean Law MCP 서버 코드(header > URL query)를 따른 것이다. 원저자 README 「API 키 전달 방법 정리」 표는 주소를 위에 적었다."""
    if not isinstance(s, dict):
        return "", ""
    env = s.get("env")
    if isinstance(env, dict):
        v = _oc_value(env.get("LAW_OC"), strict=False)
        if v:
            return v, "env"
    args = s.get("args") if isinstance(s.get("args"), list) else []
    hdr = {}
    # 헤더는 항목이 Korean Law MCP 공개 서버(_kl_url)를 부를 때만 본다. 직접 운영 서버 앞에 게이트웨이(예: Kong key-auth, 기본 키 이름 apikey)를 두면
    # 그 헤더에는 게이트웨이 키가 들어가므로 법제처로 보내면 안 된다(2026-12-06 리뷰). 직접 운영 항목은 env와 주소의 ?oc=만 본다.
    if _kl_url(s.get("url")) or any(_kl_url(a) for a in args):
        if isinstance(s.get("headers"), dict):
            for k, v in s["headers"].items():
                hdr.setdefault(str(k).strip().lower(), v)
        for a, b in zip(args, args[1:]):
            if a == "--header" and isinstance(b, str) and ":" in b:
                k, v = b.split(":", 1)
                hdr.setdefault(k.strip().lower(), v)
    for k in _OC_HEADERS:
        v = hdr.get(k)
        m = re.fullmatch(r"\s*\$\{(\w+)\}\s*", v) if isinstance(v, str) else None
        if m and isinstance(env, dict):  # mcp-remote 안내의 '--header 이름:${변수}' + 같은 항목 env 꼴
            v = env.get(m.group(1))
        v = _oc_value(v)
        if v:
            return v, "헤더"
    for u in [s.get("url")] + args:
        v = _oc_in_url(u)
        if v:
            return v, "주소"
    return "", ""


def _kl_url(u):
    """Korean Law MCP 원격 주소인지: 호스트가 mcp.gomdori.app이고 경로가 /law(/…)이거나, 옛 주소 korean-law-mcp.fly.dev."""
    if not isinstance(u, str) or "://" not in u:
        return False
    try:
        p = urllib.parse.urlsplit(u.strip())
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    if host == "korean-law-mcp.fly.dev":
        return True
    return host == "mcp.gomdori.app" and (p.path.rstrip("/") == "/law" or p.path.startswith("/law/"))


def _kl_cmd(x):
    """실행 명령·인자가 Korean Law MCP 패키지(korean-law-mcp)인지: 경로 끝 이름에서 .cmd·.exe·.ps1과 @버전을 뗀 값으로 본다."""
    if not isinstance(x, str) or "://" in x:
        return False
    b = x.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    for suf in (".cmd", ".exe", ".ps1"):
        if b.endswith(suf):
            b = b[: -len(suf)]
    return b.split("@", 1)[0] == "korean-law-mcp"


def _is_korean_law(name, s):
    """Korean Law MCP나 lawkit 항목인지. 이름이 korean-law·lawkit이거나, url·args가 Korean Law MCP 원격 주소이거나, command·args가 Korean Law MCP 패키지이면 그렇다."""
    if name in ("korean-law", "lawkit"):
        return True
    if not isinstance(s, dict):
        return False
    args = s.get("args") if isinstance(s.get("args"), list) else []
    return _kl_url(s.get("url")) or _kl_cmd(s.get("command")) or any(_kl_url(a) or _kl_cmd(a) for a in args)


def _oc_from_config(d, wide=None):
    """설정 JSON에서 (인증키, 항목 이름). 형식이 달라도 예외를 내지 않는다.
    wide=False: 0.3.2까지 보던 곳. 최상위 mcpServers(사용자 범위·데스크톱 앱) → projects.*.mcpServers(기본 local 범위) 순서로 korean-law → lawkit의 env.LAW_OC.
    wide=True: 0.3.3에서 넓힌 곳. 같은 범위 순서로 korean-law → lawkit → 그 밖에 Korean Law MCP를 가리키는 항목(이름순)을 _oc_in_entry 순서로 본다.
      env가 아닌 곳(헤더·주소)에서 찾으면 이름 뒤에 그 방식을 붙인다.
    wide=None: False로 먼저 보고, 없을 때만 True로 본다.
    0.3.3(2026-12-06): Korean Law MCP 원저자 안내가 원격 연결(주소 ?oc=·apikey 헤더) 위주로 바뀌어, 그렇게 등록한 사용자도 설치 때 키를 다시 넣지 않게 했다.
    플러그인·claude.ai 커넥터에 넣은 키는 이 컴퓨터 설정 파일에 없으므로 찾지 않는다."""
    if not isinstance(d, dict):
        return None, None
    if wide is None:
        oc, name = _oc_from_config(d, False)
        return (oc, name) if oc else _oc_from_config(d, True)
    projects = d.get("projects")
    scopes = [d.get("mcpServers")] + ([v.get("mcpServers") for v in projects.values() if isinstance(v, dict)] if isinstance(projects, dict) else [])
    for servers in scopes:
        if not isinstance(servers, dict):
            continue
        if not wide:
            for name in ("korean-law", "lawkit"):
                s = servers.get(name)
                env = s.get("env") if isinstance(s, dict) else None
                oc = _oc_value(env.get("LAW_OC"), strict=False) if isinstance(env, dict) else ""
                if oc:
                    return oc, name
            continue
        first = [n for n in ("korean-law", "lawkit") if n in servers]
        for name in first + sorted(n for n in servers if isinstance(n, str) and n not in first):
            s = servers.get(name)
            if not _is_korean_law(name, s):
                continue
            oc, how = _oc_in_entry(s)
            if oc:
                return oc, name if how == "env" else f"{name}({how})"
    return None, None


_WIN_ENV_KEYS = (("HKCU", "Environment", "Windows 사용자 환경변수 LAW_OC"),
                 ("HKLM", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", "Windows 시스템 환경변수 LAW_OC"))


def _win_env_raw(reg=None):
    """Windows 환경변수 저장소(레지스트리)의 LAW_OC 원래 값 목록 [(곳, 값 또는 None)]. Windows가 아니면 빈 목록.
    데스크톱 앱 Chat 탭의 stdio MCP 서버는 앱의 환경변수를 일부만 물려받고(MCP 문서 Debugging 'Environment variables', SDK의 Windows 기본 12개), 앱을 켠 뒤 넣은 환경변수는
    앱을 다시 켜기 전까지 전달되지 않는다. 그래서 명령줄에서는 찾던 키를 데스크톱 앱 MCP에서 못 찾았다(2026-12-14 사용자 문의).
    프로세스 환경에 없을 때 Windows가 환경변수를 보관하는 곳을 직접 읽는다. reg는 단위검사용."""
    if reg is None:
        if os.name != "nt":
            return []
        try:
            import winreg as reg
        except ImportError:
            return []
    out = []
    for root, sub, label in _WIN_ENV_KEYS:
        v = None
        try:
            with reg.OpenKey(getattr(reg, "HKEY_CURRENT_USER" if root == "HKCU" else "HKEY_LOCAL_MACHINE"), sub) as k:
                v, typ = reg.QueryValueEx(k, "LAW_OC")
            if typ == getattr(reg, "REG_EXPAND_SZ", -1) and isinstance(v, str):
                v = reg.ExpandEnvironmentStrings(v)
        except OSError:
            v = None
        out.append((label, v))
    return out


def _oc_state(v):
    """키 후보 값의 상태(값은 돌려주지 않는다): 있음·없음·빈 값·바뀌지 않은 자리표시·안내문 예시 값."""
    if v is None:
        return "없음"
    if not isinstance(v, str):
        return "글자가 아닌 값"
    s = v.strip()
    if not s:
        return "빈 값"
    if s.startswith("$") or "${" in s or re.search(r"%[^%\s]+%", s):
        return "바뀌지 않은 자리표시"
    if s.lower() in _OC_EXAMPLES:
        return "안내문 예시 값"
    return "있음"


def _home_short(p):
    """경로 앞의 홈 폴더를 ~로(오류문에 Windows 사용자 이름이 나가지 않게, 0.3.5 리뷰 F7)."""
    s, h = str(p), str(pathlib.Path.home())
    la = os.environ.get("LOCALAPPDATA") or ""
    s = s.replace(str(pathlib.Path(la, "Packages")), "%LOCALAPPDATA%\\Packages") if la else s
    return "~" + s[len(h):] if h and s.lower().startswith(h.lower()) else s


def _oc_report():
    """키를 찾는 곳마다 상태 한 줄씩(값은 빼고). '키 없음' 오류문과 --check-key가 쓴다."""
    lines = [f"환경변수 LAW_OC: {_oc_state(os.environ.get('LAW_OC'))}"]
    lines += [f"{label}: {_oc_state(v)}" for label, v in _win_env_raw()]
    for p in (pathlib.Path.home() / ".claude.json", *_desktop_configs()):
        if p is None:
            continue
        try:
            with open(p, encoding="utf-8-sig") as f:
                d = json.load(f)
        except FileNotFoundError:
            lines.append(f"{_home_short(p)}: 파일 없음")
            continue
        except Exception as e:
            lines.append(f"{_home_short(p)}: 읽지 못함({type(e).__name__})")
            continue
        found = []
        projects = d.get("projects") if isinstance(d, dict) else None
        scopes = [d.get("mcpServers") if isinstance(d, dict) else None] + ([v.get("mcpServers") for v in projects.values() if isinstance(v, dict)] if isinstance(projects, dict) else [])
        for servers in scopes:
            if not isinstance(servers, dict):
                continue
            for name in sorted(n for n in servers if isinstance(n, str)):
                s = servers.get(name)
                if not _is_korean_law(name, s):
                    continue
                env = s.get("env") if isinstance(s, dict) else None
                st = _oc_state(env.get("LAW_OC")) if isinstance(env, dict) else "없음"
                txt = f"{name} 항목 env.LAW_OC {st}"
                if st != "있음" and _oc_in_entry(s)[0]:
                    txt += "(헤더·주소에는 키 있음)"
                found.append(txt)
        lines.append(f"{_home_short(p)}: " + (", ".join(dict.fromkeys(found)) if found else "Korean Law MCP·lawkit 항목 없음"))
    return lines


def _oc_source():
    """(인증키, 찾은 곳). 환경변수 LAW_OC → (Windows) 사용자·시스템 환경변수 저장소 → 설정 파일(~/.claude.json, 데스크톱 앱 설정. Store판 위치 포함).
    0.3.5: 저장소를 설정 파일보다 먼저 본다. 명령줄과 MCP가 같은 키를 쓰게 하려는 것이다. 그래서 0.3.4가 설정 파일 키를 쓰던 PC에 다른 키가 사용자 환경변수에 있으면 그 키로 바뀐다.
    설정 파일은 두 번 훑는다: 먼저 두 파일 모두에서 0.3.2까지 보던 곳(_oc_from_config wide=False)을, 없을 때만 넓힌 곳(wide=True)을 본다.
    그래서 0.3.2가 찾던 키가 있으면 0.3.3도 같은 키를 쓴다.
    설치 때 키를 옮겨 적지 않게 하려는 것이다(옮기면 대화 기록·셸 기록에 키가 남는다). 찾으면 프로세스 안에서 기억한다.
    lawkit 항목도 보는 것은, 키를 lawkit 등록에만 넣은 사용자의 터미널 --check-key·--selftest가 키를 못 찾지 않게 하려는 것이다."""
    oc = _oc_value(os.environ.get("LAW_OC"), strict=False)
    if oc:
        return oc, "환경변수 LAW_OC"
    for label, v in _win_env_raw():  # 0.3.5: 앱이 넘기지 않은 Windows 사용자·시스템 환경변수
        oc = _oc_value(v, strict=False)
        if oc:
            return oc, label
    if "oc" in _OC_MEMO:
        return _OC_MEMO["oc"], _OC_MEMO["src"]
    if time.time() - _OC_MEMO.get("miss", -1e9) < 60:  # 없다는 결과도 1분 기억(가릴 때마다 설정 파일을 다시 읽지 않게)
        return None, None
    cfgs = []
    for p in (pathlib.Path.home() / ".claude.json", *_desktop_configs()):
        if p is None:
            continue
        try:
            with open(p, encoding="utf-8-sig") as f:  # 메모장 등이 붙인 BOM도 읽는다
                cfgs.append((p, json.load(f)))
        except Exception:
            continue
    for wide in (False, True):
        for p, d in cfgs:
            try:
                oc, name = _oc_from_config(d, wide)
            except Exception:
                continue
            if oc:
                _OC_MEMO.update(oc=oc, src=f"{_home_short(p)}의 {name}")
                return oc, _OC_MEMO["src"]
    _OC_MEMO["miss"] = time.time()
    return None, None


def _oc():
    oc, _ = _oc_source()
    if oc:
        return oc
    raise ConfigError("법제처 인증키(LAW_OC)를 찾지 못했습니다. Korean Law MCP를 플러그인·claude.ai 커넥터로 쓰거나 키 없이 썼다면 키가 이 컴퓨터 설정에 없으니, lawkit README의 MISSING 안내대로 lawkit 등록에 키를 한 번 넣으세요. Windows는 키를 Windows 사용자 환경변수 LAW_OC에 넣고 앱을 완전히 껐다 켜면 됩니다(설정 파일에 키가 남지 않음, README 「Windows 권장 설정」). 키는 채팅창에 붙여 넣지 말고 사용자가 별도 터미널에서 넣습니다. 키가 없으면 https://open.law.go.kr 에서 발급받으세요. 확인: python lawkit.py --check-key" + " [찾아본 곳] " + "; ".join(_oc_report()))


# ---------- HTTP + cache ----------
_CACHE_SCRUB = {"done": False, "lock": threading.Lock()}


def _private(p, mode):
    """macOS·Linux에서 캐시 폴더·파일을 본인만 읽게 한다(Windows는 ACL이라 건드리지 않음)."""
    if os.name != "nt":
        try:
            os.chmod(p, mode)
        except OSError:
            pass


def _db():
    """캐시 연결. 열 수 없으면(파일 손상·권한·잠금) None을 돌려주고 경고를 남긴다. 캐시 없이도 조회는 한다(2026-12-06 리뷰 F7)."""
    path = CACHE_DIR / "cache.sqlite"
    con = None
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        con = sqlite3.connect(path, timeout=30)  # 병렬 조회 중 쓰기 잠금 대기
        con.execute("CREATE TABLE IF NOT EXISTS c (k TEXT PRIMARY KEY, t REAL, v TEXT)")
        if not _CACHE_SCRUB["done"]:
            with _CACHE_SCRUB["lock"]:
                if not _CACHE_SCRUB["done"]:
                    _private(CACHE_DIR, 0o700)
                    _private(path, 0o600)
                    _scrub_cache(con)
                    _CACHE_SCRUB["done"] = True
        return con
    except (sqlite3.Error, OSError) as e:
        _close(con)
        _warn(f"캐시를 열지 못해 캐시 없이 조회함({type(e).__name__}: {str(e)[:80]}). 파일이 깨졌으면 지우거나 옮기면 다시 만든다: {path}")
        return None


def _dup_warn(what, total, uniq):
    """두 번 받아도 서로 다른 건수가 totalCnt보다 적게 같으면 중복을 빼고 진행하며 알린다(2026-12-06 리뷰 V5·D1).
    원천 목록에 같은 행이 두 번 있는 경우와, 매번 같은 페이지 경계에서 행이 빠지는 경우를 가르지 못한다."""
    _warn(f"{what}: totalCnt {total}건 중 서로 다른 건 {uniq}건. 두 번 받아도 같아 중복 행을 빼고 진행함. "
          "원천 목록에 같은 행이 두 번 있거나 페이지 경계에서 빠진 건이 있을 수 있으니 목록은 법제처 화면으로 확인")


def _close(con):
    """캐시 연결을 닫는다. Windows는 열린 파일을 지우지 못한다(2026-12-06 리뷰 V12: 단위검사 임시 폴더가 남음)."""
    if con is not None and hasattr(con, "close"):
        try:
            con.close()
        except sqlite3.Error:
            pass


def _scrub_cache(con):
    """캐시에 남은 인증키를 가린다. 하루에 한 번은 캐시 전체를, 그 사이에는 마지막으로 가린 때(1분 여유) 뒤에 쓴 행만 본다.
    0.3.0 전 버전이 같은 캐시를 계속 쓰거나 다른 기계의 캐시를 옮겨 와도 가려진다. 캐시에서 꺼낼 때도 따로 가린다(_get).
    2026-12-04 실측: 0.2.1 캐시(WSL 4,892행 중 391행, Windows 1,380행 중 155행)에 법령상세링크·자치법규상세링크로 키가 남아 있었다.
    2026-12-05 실측: WSL 캐시 295MB 전체 검사 약 0.7초(0.3.1 1차). 미리 거르는 조건을 OC·oc·Oc·oC로 넓힌 뒤 306MB 합성 캐시 약 3초(독립 리뷰 실측). 하루 한 번이다."""
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS c_t ON c (t)")
    meta = dict(con.execute("SELECT k, v FROM meta WHERE k IN ('oc_scrub_t', 'oc_full_t')").fetchall())
    start = time.time()

    def meta_t(name):  # 미래 시각(시계 오류·오염)이면 없는 것으로 본다
        try:
            t = float(meta.get(name, -1.0))
        except (TypeError, ValueError):  # NULL·글자
            return -1.0
        return t if t <= start + 300 else -1.0

    full = start - meta_t("oc_full_t") > 86400
    since = -1.0 if full else meta_t("oc_scrub_t")
    known = _known_oc() or "\uffff-no-key-\uffff"
    rows = con.execute("SELECT k FROM c WHERE t >= ? AND (instr(v, 'OC') > 0 OR instr(v, 'oc') > 0 OR instr(v, 'Oc') > 0"
                       " OR instr(v, 'oC') > 0 OR instr(v, ?) > 0)", (since, known)).fetchall()
    for (k,) in rows:
        (v,) = con.execute("SELECT v FROM c WHERE k=?", (k,)).fetchone()
        nv = _scrub_oc(v)
        if nv != v:
            con.execute("UPDATE c SET v=? WHERE k=?", (nv, k))
    con.execute("REPLACE INTO meta VALUES ('oc_scrub_t', ?)", (repr(start - 60),))
    if full:
        con.execute("REPLACE INTO meta VALUES ('oc_full_t', ?)", (repr(start),))
    con.commit()


def _unit_cache_scrub():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE c (k TEXT PRIMARY KEY, t REAL, v TEXT)")
    con.executemany("INSERT INTO c VALUES (?, 0, ?)", [("a", '{"u":"x?OC=ab12&y"}'), ("b", '{"u":"none"}')])
    _scrub_cache(con)
    first = dict(con.execute("SELECT k, v FROM c")) == {"a": '{"u":"x?OC=***&y"}', "b": '{"u":"none"}'}
    con.execute("INSERT INTO c VALUES ('c', ?, '{\"u\":\"z?OC=ab12\"}')", (time.time(),))  # 옛 버전이 그 뒤에 다시 씀
    con.execute("INSERT INTO c VALUES ('d', 0, '{\"u\":\"w?oc=ab12\"}')")  # 옛 시각으로 옮겨 온 행: 다음 전체 검사 때
    _scrub_cache(con)
    second = dict(con.execute("SELECT k, v FROM c WHERE k IN ('c', 'd')")) == {"c": '{"u":"z?OC=***"}', "d": '{"u":"w?oc=ab12"}'}
    con.execute("REPLACE INTO meta VALUES ('oc_full_t', '0')")  # 하루가 지남
    _scrub_cache(con)
    return first and second and con.execute("SELECT v FROM c WHERE k='d'").fetchone()[0] == '{"u":"w?oc=***"}'


def _unit_read_scrub():
    """캐시에서 꺼낸 값도 가리고, 시각이 미래인 행은 쓰지 않는다."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE c (k TEXT PRIMARY KEY, t REAL, v TEXT)")
    public = _public_url("x.do", {"a": "1"})
    con.execute("INSERT INTO c VALUES (?, ?, ?)", (hashlib.sha1(public.encode()).hexdigest(), time.time(), '{"u":"y?OC=ab12&z"}'))
    g = globals()
    old = g["_db"]
    g["_db"] = lambda: con
    try:
        d, _ = _get("x.do", {"a": "1"}, 3600)
    finally:
        g["_db"] = old
    return d == {"u": "y?OC=***&z"} and not _fresh(time.time() + 86400, 3650 * 86400) and _fresh(time.time() - 10, 3600)


def _unit_win_env():
    class K:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def fake(vals):
        r = type("R", (), {})()
        r.HKEY_CURRENT_USER, r.HKEY_LOCAL_MACHINE, r.REG_SZ, r.REG_EXPAND_SZ = "U", "M", 1, 2
        def OpenKey(root, sub):
            if root not in vals:
                raise OSError("없음")
            k = K(); k.root = root; return k
        def QueryValueEx(k, name):
            v = vals[k.root]
            if isinstance(v, Exception):
                raise v
            return v
        r.OpenKey, r.QueryValueEx, r.ExpandEnvironmentStrings = OpenKey, QueryValueEx, (lambda s: s.replace("%K%", "FAKEKEY_EXP"))
        return r
    a = _win_env_raw(fake({"U": ("FAKEKEY_U", 1), "M": ("FAKEKEY_M", 1)}))
    b = _win_env_raw(fake({"U": PermissionError("거부"), "M": ("%K%", 2)}))
    c = _win_env_raw(fake({}))
    ok = ([v for _, v in a] == ["FAKEKEY_U", "FAKEKEY_M"] and a[0][0].startswith("Windows 사용자")
          and [v for _, v in b] == [None, "FAKEKEY_EXP"] and [v for _, v in c] == [None, None]
          and (os.name == "nt" or _win_env_raw() == []))
    st = [_oc_state(x) for x in (None, "  ", "${LAW_OC}", "$LAW_OC", "%LAW_OC%", "your_key", "FAKEKEY_S", 7, "FAKE_%X%")]
    rep = "; ".join(_oc_report())
    hs = _home_short(pathlib.Path.home() / ".claude.json")
    import tempfile
    tmp, old = tempfile.mkdtemp(prefix="lawkit-la-"), os.environ.get("LOCALAPPDATA")
    try:
        cfg = pathlib.Path(tmp, "Packages", "Claude_x1", "LocalCache", "Roaming", "Claude")
        cfg.mkdir(parents=True)
        (cfg / "claude_desktop_config.json").write_text("{}", encoding="utf-8")
        os.environ["LOCALAPPDATA"] = tmp
        found = _desktop_configs()
        st_ok = ((found[:1] == [cfg / "claude_desktop_config.json"]) if os.name == "nt" else (found == ([_desktop_config()] if _desktop_config() else [])))
        pk_ok = _home_short(cfg / "claude_desktop_config.json").startswith("%LOCALAPPDATA%")
    finally:
        if old is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = old
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    ok = ok and st_ok and pk_ok and _oc_state("%ProgramFiles(x86)%") == "바뀌지 않은 자리표시"
    return (ok and st == ["없음", "빈 값", "바뀌지 않은 자리표시", "바뀌지 않은 자리표시", "바뀌지 않은 자리표시", "안내문 예시 값", "있음", "글자가 아닌 값", "바뀌지 않은 자리표시"]
            and "FAKEKEY" not in rep and hs.startswith("~") and _oc_value("FAKE_%X%", strict=False) == "" and _oc_value("ab%cd", strict=False) == "ab%cd")


def _unit_known_oc():
    """키 글자 가림: 숫자만인 키는 안 씀, 단어 속 키는 그대로, 인코딩 뒤 키는 가림, 바꾼 뒤 JSON이 깨지면 그 치환은 취소."""
    old = os.environ.get("LAW_OC")
    try:
        os.environ["LAW_OC"] = "20240101"
        digit = _known_oc() is None and _scrub_oc('{"d":"20240101"}') == '{"d":"20240101"}'
        os.environ["LAW_OC"] = "abcd1234"
        bound = (_scrub_oc('{"a":"xabcd1234y","b":"abcd1234","c":"%3Dabcd1234","e":"\\u003dabcd1234","f":"%25253Dabcd1234"}')
                 == '{"a":"xabcd1234y","b":"***","c":"%3D***","e":"\\u003d***","f":"%25253D***"}')
        os.environ["LAW_OC"] = 'ab":"cd123'
        revert = _scrub_oc('{"ab":"cd123"}') == '{"ab":"cd123"}'
        return digit and bound and revert
    finally:
        if old is None:
            os.environ.pop("LAW_OC", None)
        else:
            os.environ["LAW_OC"] = old


def _unit_meta_scrub():
    """meta 시각이 미래·NULL·글자여도 전체 검사가 돌고 멈추지 않는다."""
    ok = True
    for bad in (str(time.time() + 10 * 86400), None, "abc"):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE c (k TEXT PRIMARY KEY, t REAL, v TEXT)")
        con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        con.execute("INSERT INTO c VALUES ('a', 0, ?)", ('{"u":"x?OC=ab12&y"}',))
        con.executemany("INSERT INTO meta VALUES (?, ?)", [("oc_full_t", bad), ("oc_scrub_t", bad)])
        _scrub_cache(con)
        ok = ok and con.execute("SELECT v FROM c WHERE k='a'").fetchone()[0] == '{"u":"x?OC=***&y"}'
    return ok


def _unit_read_bad_json():
    """캐시 행이 JSON이 아니면 그 행을 쓰지 않고 다시 받아 가린 값으로 바꿔 둔다(네트워크는 가짜)."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE c (k TEXT PRIMARY KEY, t REAL, v TEXT)")
    public = _public_url("y.do", {"a": "1"})
    con.execute("INSERT INTO c VALUES (?, ?, ?)", (hashlib.sha1(public.encode()).hexdigest(), time.time(), '{"broken'))

    class _Resp:
        def read(self):
            return b'{"ok":1,"l":"z?OC=ab12&q"}'

    g = globals()
    old_db, old_oc, old_open = g["_db"], g["_oc"], urllib.request.urlopen
    class _Keep:  # _get은 끝나면 연결을 닫는다(리뷰 V12). 시험이 뒤에서 행을 읽을 수 있게 닫기만 무시한다
        def __getattr__(self, n):
            return getattr(con, n)

        def close(self):
            pass
    g["_db"], g["_oc"] = (lambda: _Keep()), (lambda: "FAKEKEY_UNIT")
    urllib.request.urlopen = lambda url, timeout=None: _Resp()
    try:
        d, _ = _get("y.do", {"a": "1"}, 3600)
    finally:
        g["_db"], g["_oc"] = old_db, old_oc
        urllib.request.urlopen = old_open
    return d == {"ok": 1, "l": "z?OC=***&q"} and json.loads(con.execute("SELECT v FROM c").fetchone()[0]) == d


def _public_url(path, params):
    """OC를 뺀 요청 URL. 응답의 source·오류문에는 이것만 쓴다."""
    return API + path + "?" + urllib.parse.urlencode(dict(params, type="JSON"))


_OC_IN_TEXT = re.compile(r"(?:(?<![A-Za-z0-9_%])|(?<=%[0-9A-Fa-f]{2})|(?<=%25[0-9A-Fa-f]{2})|(?<=%2525[0-9A-Fa-f]{2})|(?<=\\u00[0-9A-Fa-f]{2}))(?P<pre>(?i:OC(?:=|%3D|%253D|%25253D|\\u003d)))(?!\*\*\*(?:$|[&\"'\s<>\\]|%26|%2526|%252526))(?P<val>(?:(?!%26|%2526|%252526)(?:[^&\"'\s<>\\]|\\u00(?!26)[0-9A-Fa-f]{2}|\\/))+)")
_OC_JSON = re.compile(r'(?P<pre>"(?i:OC)"\s*:\s*)(?:"(?!\*\*\*")(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')
_KEY_BEFORE = r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2})|(?<=%25[0-9A-Fa-f]{2})|(?<=%2525[0-9A-Fa-f]{2})|(?<=\\u00[0-9A-Fa-f]{2}))"


def _known_oc():
    """이미 알고 있는 인증키. 8자 이상이고 숫자만이 아닐 때만(짧거나 날짜·숫자 같은 키는 본문 글자와 겹칠 수 있어서). 없으면 None. 예외를 내지 않는다."""
    oc, _ = _oc_source()
    return oc if oc and len(oc) >= 8 and not oc.isdigit() else None


def _scrub_oc(raw):
    """응답 원문 속 인증키를 가린다. 'OC=<값>'(대소문자, &·%XX·%25XX·\\u00XX 뒤, OC%3D·OC%253D·OC%25253D 꼴 포함)과 JSON 필드 "OC":<값>을 '***'로 바꾸고,
    0.3.0이 덜 가린 'OC=***%40…'도 마저 가린다. 키 값을 알면(8자 이상, 숫자만이 아님) 키 글자도 바꾸는데, 앞이 영숫자(인코딩 %XX·\\u00XX 끝은 예외)이거나
    뒤가 영숫자면 단어 속 글자로 보고 두며, 바꾼 뒤 JSON이 깨지면 그 치환은 하지 않는다.
    2026-12-04 실측: 바꾸기 전 캐시 28행에 법령상세링크 2,156곳·자치법규상세링크 143곳. 2026-12-05 보안 리뷰 1~3차 반영."""
    k = _known_oc()
    has_oc = "OC" in raw or "oc" in raw or "Oc" in raw or "oC" in raw
    if not has_oc and not (k and k in raw):
        return raw
    out = _OC_JSON.sub(lambda m: m.group("pre") + '"***"', _OC_IN_TEXT.sub(lambda m: m.group("pre") + "***", raw)) if has_oc else raw
    if k and k in out:
        new = re.sub(_KEY_BEFORE + re.escape(k) + r"(?![A-Za-z0-9])", "***", out)
        if new != out and out.lstrip()[:1] in ("{", "["):
            try:
                json.loads(new)
            except ValueError:
                try:
                    json.loads(out)
                    new = out  # 원래 JSON이었는데 깨졌으면 취소
                except ValueError:
                    pass  # 원래도 JSON이 아니면 가린 쪽을 쓴다
        out = new
    return out


def _fresh(t, ttl):
    """캐시 행을 쓸 수 있나. 시각이 미래(5분 넘게)인 행은 오염으로 보고 쓰지 않는다."""
    now = time.time()
    return t <= now + 300 and now - t < ttl


def _get(path, params, ttl, refresh=False, valid=None):
    """JSON 응답과 공개용 URL. 캐시 키는 OC를 제외한 URL의 해시(같은 키로 여러 인증키가 캐시를 공유한다).
    valid(data)가 거짓인 응답(오류 JSON 등)은 캐시에 저장하지 않고, 캐시에 남은 것도 쓰지 않는다.
    캐시를 못 읽거나 못 써도 조회는 계속하고 경고만 남긴다. 캐시 쓰기는 HTTP 재시도 밖에서 한다(쓰기 실패로 같은 요청을 다시 보내지 않게).
    연 캐시 연결은 끝나면 닫는다(리뷰 V12)."""
    con = _db()
    try:
        return _get_con(con, path, params, ttl, refresh, valid)
    finally:
        _close(con)


def _get_con(con, path, params, ttl, refresh, valid):
    public = _public_url(path, params)
    key = hashlib.sha1(public.encode()).hexdigest()
    if not refresh and con is not None:
        try:
            row = con.execute("SELECT t, v FROM c WHERE k=?", (key,)).fetchone()
        except sqlite3.Error as e:
            row = None
            _warn(f"캐시를 읽지 못해 다시 받음({type(e).__name__}: {str(e)[:80]})")
        if row and _fresh(row[0], ttl):
            text = _scrub_oc(row[1])
            try:
                cached = json.loads(text)
            except ValueError:
                cached = None
            if cached is not None and text != row[1]:  # 옛 버전이 실행 중에 쓴 행
                try:
                    con.execute("UPDATE c SET v=? WHERE k=? AND v=?", (text, key, row[1]))
                    con.commit()
                except sqlite3.Error:
                    pass
            if cached is not None and (valid is None or valid(cached)):
                _check_fffd(text, public)
                return cached, public
    oc = _oc()
    url = API + path + "?" + urllib.parse.urlencode(dict(params, OC=oc, type="JSON"))
    last = None
    for _ in range(3):
        try:
            with _HTTP_SLOTS:
                raw = urllib.request.urlopen(url, timeout=45).read().decode("utf-8", "replace")
            raw = _scrub_oc(raw)
            if raw.lstrip().startswith("<"):
                raise RuntimeError("API가 HTML/XML을 반환(JSON 아님)")
            data = json.loads(raw)
            break
        except Exception as e:
            last = e
            time.sleep(1.5)
    else:
        raise RuntimeError(f"법제처 API 호출 실패({type(last).__name__}: {str(last)[:120]}): {public}")
    broken = _check_fffd(raw, public)
    if con is not None and not broken and (valid is None or valid(data)):
        try:
            con.execute("REPLACE INTO c VALUES (?,?,?)", (key, time.time(), raw))
            con.commit()
        except sqlite3.Error as e:
            _warn(f"캐시에 저장하지 못함({type(e).__name__}: {str(e)[:80]}). 이번 결과는 정상으로 받은 것")
    return data, public


def _check_fffd(text, public):
    """깨진 바이트를 버리지 않고 U+FFFD로 남긴다. 있으면 경고하고 캐시에 저장하지 않는다(2026-12-06 리뷰 F12)."""
    if "\ufffd" in text:
        _warn(f"응답에 깨진 글자(U+FFFD)가 있음. 그 자리의 글자는 법제처 원문 화면으로 확인: {public}")
        return True
    return False


# ---------- helpers ----------
def _aslist(x):
    return [] if x is None else (x if isinstance(x, list) else [x])


def _flat(x, out):
    if isinstance(x, str):
        out.append(x)
    elif isinstance(x, list):
        for i in x:
            _flat(i, out)
    elif isinstance(x, dict):
        for k in ("조문내용", "항내용", "호내용", "목내용"):
            if k in x:
                _flat(x[k], out)
        for k in ("항", "호", "목"):
            if k in x:
                _flat(x[k], out)


def _text(x):
    out = []
    _flat(x, out)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def _jo(s):
    """'제103조의30' / '103의30' / '103조의30' / '010330' → '010330'. 그 외 형식은 거부."""
    s = re.sub(r"\s+", "", str(s))
    if re.fullmatch(r"\d{6}", s):
        n, b = int(s[:4]), int(s[4:])
    else:
        m = re.fullmatch(r"제?(\d{1,4})조?(?:의(\d{1,2}))?", s)
        if not m:
            raise ValueError(f"조문 번호 형식이 아님: {s!r} (예: 제73조, 제103조의30, 010330)")
        n, b = int(m.group(1)), int(m.group(2) or 0)
    if not (1 <= n <= 9999):
        raise ValueError(f"조 번호 범위 밖: {n}")
    return f"{n:04d}{b:02d}"


def _jo_label(n, b):
    n, b = int(n or 0), int(b or 0)
    return f"제{n}조" + (f"의{b}" if b else "")


def _link(name, jo=None):
    u = "https://www.law.go.kr/법령/" + urllib.parse.quote(name)
    if jo:
        u += "/" + urllib.parse.quote(jo)
    return u


def _efyd(s):
    s = str(s).replace("-", "").replace(".", "").strip()
    if not re.fullmatch(r"(19|20)\d{6}", s):
        raise ValueError(f"시행일은 YYYYMMDD 형식이어야 함: {s!r}")
    return s


# ---------- search / resolve ----------
_SEARCH_MEMO, _MEMO_LOCK, _KEY_LOCKS = {}, threading.Lock(), {}


def _is_law_search(d):
    return isinstance(d, dict) and isinstance(d.get("LawSearch"), dict)


def _has_basic_info(d):
    law = d.get("법령") if isinstance(d, dict) else None
    return isinstance(law, dict) and isinstance(law.get("기본정보"), dict)


def _search_all(name, target, refresh=False):
    """정확 일치하는 법령의 판 목록 전부(페이지네이션). 없으면 후보와 함께 LookupError.
    첫 쪽의 totalCnt로 나머지 쪽을 병렬로 받고, 같은 프로세스 안에서는 결과를 다시 쓴다."""
    key = (name, target)
    with _MEMO_LOCK:
        key_lock = _KEY_LOCKS.setdefault(key, threading.Lock())
    with key_lock:  # 같은 법령을 동시에 찾는 작업은 한 번만 받고 나머지는 기다렸다 쓴다
        if not refresh:
            with _MEMO_LOCK:
                hit = _SEARCH_MEMO.get(key)
            if hit and time.time() - hit[0] < TTL_VERSIONS:
                return list(hit[1])
        return _search_all_fetch(name, target, key, refresh)


def _search_params(target, name, page=None):
    """lawSearch 인자. eflaw는 nw=1,2,3(연혁·시행예정·현행)을 명시한다.
    2026-12-04 실측: nw를 빼면 현행 1판만 온다(법인세법 totalCnt 3 / nw=1,2,3이면 618). selftest '연혁 페이지네이션: 법인세법 50건 초과'가 통과하던 때는 빼도 전체가 왔다."""
    p = dict(target=target, query=name, display=PAGE)
    if target == "eflaw":
        p["nw"] = "1,2,3"
    if page is not None:
        p["page"] = page
    return p


def _search_all_fetch(name, target, key, refresh, prev=None):
    fetch = lambda page: _aslist(_get("lawSearch.do", _search_params(target, name, page), TTL_VERSIONS, refresh, valid=_is_law_search)[0]
                                 .get("LawSearch", {}).get("law"))
    first, _ = _get("lawSearch.do", _search_params(target, name, 1), TTL_VERSIONS, refresh, valid=_is_law_search)
    if not _is_law_search(first):  # 인증키 오류·IP 미등록이면 '정확 일치 없음'이 아니라 원인을 보여 준다
        raise RuntimeError(f"법제처 법령 검색 응답이 예상 형식이 아님(인증키·IP 등록·요청 확인): {_resp_brief(first)}")
    pages = [_aslist(first.get("LawSearch", {}).get("law"))]
    try:
        total = int(first.get("LawSearch", {}).get("totalCnt") or 0)
    except (TypeError, ValueError):
        total = 0
    if total > PAGE * 30:
        raise LookupError(f"'{name}' 검색 결과 {total}건: 3,000건을 넘어 판 목록을 다 받지 못함. 법령명을 정확히 넣을 것")
    if total > PAGE:
        last = -(-total // PAGE)
        with ThreadPoolExecutor(WORKERS) as pool:
            pages += list(pool.map(fetch, range(2, last + 1)))
    elif len(pages[0]) == PAGE:  # totalCnt가 없으면 예전처럼 차례로
        page = 2
        while page <= 30:
            laws = fetch(page); pages.append(laws)
            if len(laws) < PAGE:
                break
            page += 1
    got = sum(len(p) for p in pages)
    if total and got != total:
        raise LookupError(f"'{name}' 검색 결과를 {got}건 받았는데 totalCnt는 {total}건. refresh로 다시 조회")
    ukey = lambda l: (l.get("법령일련번호"), l.get("시행일자"), l.get("법령ID"))
    keys = {ukey(l) for p in pages for l in p}
    if total and len(keys) != total:  # 페이지 사이에 행이 겹치고 다른 행이 빠지면 건수만으로는 못 잡는다(2026-12-06 리뷰 F3)
        if prev is None:  # 한 번 새로 받는다
            return _search_all_fetch(name, target, key, True, keys)
        if keys != prev:
            raise LookupError(f"'{name}' 검색 결과 {total}건 중 서로 다른 판은 {len(keys)}건(페이지 사이 중복·누락). 다시 받아도 달라 멈춤. 잠시 뒤 refresh로 다시 조회")
        # 두 번 받아 같은 판들이면 중복만 빼고 진행한다(리뷰 V5: 0.3.3은 이때 결과를 냈다). 빠진 판이 있을 수 있어 메모하지 않는다(D1)
        _dup_warn(f"'{name}' 판 목록", total, len(keys))
    deduped = bool(total and len(keys) != total)
    rows, cands, seen = [], [], set()
    for laws in pages:
        for l in laws:
            if ukey(l) in seen:
                continue
            seen.add(ukey(l))
            if l.get("법령명한글") == name:
                rows.append(l)
            elif l.get("법령명한글") and l["법령명한글"] not in cands:
                cands.append(l["법령명한글"])
    if rows and not deduped:
        with _MEMO_LOCK:
            _SEARCH_MEMO[key] = (time.time(), list(rows))
    if not rows:
        raise LookupError(f"'{name}' 정확 일치 없음. 법제처 표기와 같아야 한다. 후보: {cands[:10]}")
    return rows


def find_law(name, refresh=False):
    """현행 법령 → dict(mst, efYd, pubDate, pubNo, name)."""
    l = _search_all(name, "law", refresh)[0]
    return dict(mst=l["법령일련번호"], efYd=l["시행일자"], pubDate=l["공포일자"], pubNo=l["공포번호"], name=name)


def law_versions(name, refresh=False):
    """시행일 기준 연혁(eflaw). 시행일 내림차순, 같은 시행일은 공포일·MST 내림차순."""
    rows = _search_all(name, "eflaw", refresh)
    rows.sort(key=lambda l: (l.get("시행일자", ""), l.get("공포일자", ""), l.get("법령일련번호", "")), reverse=True)
    return dict(name=name, count=len(rows), versions=[dict(mst=l["법령일련번호"], efYd=l["시행일자"], pubDate=l["공포일자"], pubNo=l["공포번호"], kind=l.get("제개정구분명")) for l in rows],
                source=_public_url("lawSearch.do", _search_params("eflaw", name)))


# ---------- core ----------
def _select_effective(name, efYd=None, refresh=False):
    """Select the requested day's effective edition; omission means today.

    This dated-body path differs from the current-display edition (find_law).
    The request date is not the API's edition effective-date parameter.
    늦게 공포됐지만 먼저 시행된 개정의 문구는 시행일 본문(eflaw, MST+efYd)에 합쳐져 온다. 2026-12-06 실측: 부가가치세법
    MST 276117(공포 2025-10-01, 시행 2026-01-02) 제60조③에 2025-12-23 공포 개정의 4%가 들어 있음. 그래서 판 사이 경고는 달지 않는다
    (리뷰 F4 경고는 이 실측으로 헛경고라 0.3.4에서 뺌). MST만 주고 efYd를 빼면 공포 당시 본문이 오므로 efYd를 늘 함께 넘긴다.
    """
    requested = _efyd(efYd) if efYd is not None else _today()
    datetime.strptime(requested, "%Y%m%d")
    rows = [v for v in law_versions(name, refresh)["versions"] if _efyd(v["efYd"]) <= requested]
    rows.sort(key=lambda v: (v["efYd"], v["pubDate"], int(v["mst"])), reverse=True)
    if not rows:
        raise LookupError(f"{name}: {requested} 이전 시행판 미확보; 현행판으로 대체하지 않음")
    selected = dict(rows[0], requestedDate=requested)
    note = f"시행 {selected['efYd']} 판(MST {selected['mst']}); 요청 기준일 {requested}; 시행일 본문 조회; 부칙 적용은 별도 확인"
    same = [v for v in rows if v["efYd"] == selected["efYd"]]
    if len(same) > 1:
        note += f"; 같은 시행일 {len(same)}판 중 공포일·MST 최신 선택"
    return selected, note

def _effective_body(name, info, jo6=None, refresh=False):
    params = dict(target="eflaw", MST=info["mst"], efYd=info["efYd"])
    if jo6 is not None:
        params['JO'] = jo6
    data, url = _get("lawService.do", params, TTL_FIXED_BODY, refresh, valid=_has_basic_info)
    law = data.get("법령") if isinstance(data, dict) else None
    basic = law.get("기본정보") if isinstance(law, dict) else None
    if not isinstance(basic, dict):
        raise LookupError("시행일 본문 기본정보 미확보; 공포판·현행판으로 대체하지 않음")
    expected = {"법령명_한글": name, "시행일자": info["efYd"],
                "공포일자": info["pubDate"], "공포번호": info["pubNo"]}
    if any(str(basic.get(key, "")) != str(value) for key, value in expected.items()):
        raise LookupError("시행일 본문의 법령명·시행일·공포 정보가 선택 연혁과 불일치; 대체하지 않음")
    container = law.get("조문", {})
    units = _aslist(container.get("조문단위")) if isinstance(container, dict) else []
    articles = []
    for unit in units:
        if not isinstance(unit, dict) or unit.get('조문여부') not in ('조문', '전문'):
            raise LookupError('조문 단위 형식 또는 조문여부 미확인; 일부 단위를 버리고 검색하지 않음')
        if unit['조문여부'] == '조문':
            articles.append(unit)
        elif not re.match(r'^제\d+(?:편|장|절|관)(?:의[1-9]\d*)?\s', _text(unit)):
            raise LookupError('장·절 등 제목으로 확인되지 않은 비조문 단위; 조용히 제외하지 않음')
    units = articles
    expected_number = (int(jo6[:4]), int(jo6[4:])) if jo6 is not None else None
    for unit in units:
        try:
            number = (int(unit.get("조문번호")), int(unit.get("조문가지번호") or 0))
        except (ValueError, TypeError):
            raise LookupError("시행일 본문 조문 식별자 미확보") from None
        if number[0] < 1 or number[1] < 0:
            raise LookupError("시행일 본문 조문 식별자 범위 오류")
        if expected_number is not None and number != expected_number:
            raise LookupError("요청과 다른 조문 반환; 해당 조문으로 대체하지 않음")
    if not units or any(not _text(unit) for unit in units):
        raise LookupError("시행일 본문 조문 목록 또는 본문 미확보")
    if jo6 is not None and len(units) != 1:
        raise LookupError("요청 조문 단일 본문 미확보; 적용 여부는 부칙과 별도 확인")
    return law, units, url

def _image_links(unit):
    """Preserve image URLs without implying image retrieval or visual inspection."""
    strings = []
    def visit(value):
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, dict):
            for child in value.values(): visit(child)
        elif isinstance(value, list):
            for child in value: visit(child)
    visit(unit)
    return sorted(set(url for text in strings for url in re.findall(
        r'<img\b[^>]*\bsrc=[\"\x27](https?://[^\"\x27<>]+)', text, re.I)))


def law_article(name, jo, efYd=None, refresh=False):
    """Effective-date article body; absent efYd means today's effective edition."""
    jo6 = _jo(jo)
    info, note = _select_effective(name, efYd, refresh)
    law, units, url = _effective_body(name, info, jo6, refresh)
    basic = law.get("기본정보", {})
    parts = [dict(label=_jo_label(u.get("조문번호"), u.get("조문가지번호")), title=u.get("조문제목"),
                  efYd=u.get("조문시행일자"), text=_text(u), image_links=_image_links(u),
                  image_visual_check_performed=False) for u in units]
    return dict(name=name, jo=parts[0]["label"], version=note, mst=info["mst"], efYd=info["efYd"],
               requestedDate=info["requestedDate"], pubDate=basic["공포일자"], pubNo=basic["공포번호"],
               retrieval_view="effective_date_body", source_metadata_matched=True,
               legal_application_verified=False, history_coverage_verified=False,
               articles=parts, link=_link(name, parts[0]["label"]), source=url)


def law_articles(requests, refresh=False):
    """One dispatch for explicit dated articles; preserve each individual result.

    Requests run in parallel (LAWKIT_WORKERS). This neither reduces HTTP requests nor
    establishes legal applicability, reading, or completeness of a history range.
    """
    if not isinstance(requests, list) or not 1 <= len(requests) <= 30:
        raise ValueError('requests must contain 1..30 items; split larger lists explicitly')
    if not isinstance(refresh, bool):
        raise ValueError('refresh must be boolean')
    checked = []
    for index, request in enumerate(requests):
        if not isinstance(request, dict) or set(request) != {'name', 'jo', 'efYd'}:
            raise ValueError(f'requests[{index}] requires exactly name, jo, efYd')
        if any(not isinstance(request[k], str) or not request[k].strip() for k in request):
            raise ValueError(f'requests[{index}] fields must be nonempty strings')
        if not re.fullmatch(r'[0-9]{8}', request['efYd']):
            raise ValueError(f'requests[{index}].efYd must be YYYYMMDD')
        datetime.strptime(request['efYd'], '%Y%m%d')
        _jo(request['jo'])
        checked.append(dict(request))
    def one(pair):
        index, request = pair
        item = dict(index=index, request=request)
        try:
            item.update(status='ok', result=law_article(**request, refresh=refresh))
        except Exception as error:
            item.update(status='error', error=dict(type=type(error).__name__, message=str(error)))
        return item
    with ThreadPoolExecutor(WORKERS) as pool:  # 순서는 요청 순서 그대로
        items = list(pool.map(one, enumerate(checked)))
    succeeded = sum(item['status'] == 'ok' for item in items)
    return dict(requested_count=len(items), succeeded_count=succeeded,
                failed_count=len(items)-succeeded, all_requests_succeeded=succeeded == len(items),
                legal_application_verified=False, history_coverage_verified=False, items=items)


def law_addenda(name, keywords=None, require=None, last=None, limit=20, max_chars=4000, refresh=False, mst=None, efYd=None):
    """부칙 목록. require = 전부 들어 있어야 하는 단어(AND), keywords = 하나라도 들어 있으면(OR). 둘 다 주면 require AND keywords."""
    if mst is not None and efYd is not None:
        raise ValueError("mst와 efYd는 함께 지정할 수 없음")
    for label, value in [('limit', limit), ('max_chars', max_chars), ('last', last)]:
        if (value is None and label != 'last') or (value is not None and (type(value) is not int or value < 1)):
            raise ValueError(label + "은 양의 정수여야 함")
    requested_date = None
    if mst is not None:
        if isinstance(mst, bool) or not re.fullmatch(r'[1-9][0-9]{0,11}', str(mst)):
            raise ValueError("mst는 양의 정수 판 번호여야 함")
        matches = [v for v in law_versions(name, refresh)['versions'] if str(v['mst']) == str(mst)]
        if not matches:
            raise LookupError("명시한 MST의 연혁 공포정보 미확보; 다른 판으로 대체하지 않음")
        if len({(v.get('pubDate'), v.get('pubNo')) for v in matches}) != 1:
            raise LookupError("같은 MST의 연혁 공포정보 불일치")
        info = dict(matches[0], efYd=None)
        selection = 'explicit_publication'
    elif efYd is not None:
        info, _ = _select_effective(name, efYd, refresh)
        requested_date = info['requestedDate']
        selection = 'requested_effective_date'
    else:
        info = find_law(name, refresh)
        selection = 'current_display_publication'
    d, url = _get("lawService.do", dict(target="law", MST=info["mst"]), TTL_LAW, refresh, valid=_has_basic_info)
    law = d.get('법령') if isinstance(d, dict) else None
    basic = law.get('기본정보') if isinstance(law, dict) else None
    expected = {'법령명_한글': name, '공포일자': info.get('pubDate'), '공포번호': info.get('pubNo')}
    if (not isinstance(basic, dict) or any(not value for value in expected.values())
            or any(str(basic.get(key, '')) != str(value) for key, value in expected.items())):
        raise LookupError("부칙 원응답의 법령명·공포정보가 선택판과 불일치 또는 미확보")
    container = law.get('부칙')
    if not isinstance(container, dict) or '부칙단위' not in container:
        raise LookupError("부칙 응답 구조 미확보; 부칙 없음으로 처리하지 않음")
    raw_units = container['부칙단위']
    if not isinstance(raw_units, (dict, list)):
        raise LookupError("부칙단위 응답 형식 미확인")
    bu = _aslist(raw_units)
    if any(not isinstance(b, dict) or not _text(b.get('부칙내용')) for b in bu):
        raise LookupError("부칙 본문 누락 또는 빈 본문; 부칙 없음으로 처리하지 않음")
    rows = [dict(pubNo=b.get("부칙공포번호"), pubDate=b.get("부칙공포일자"), text=_text(b.get("부칙내용"))) for b in bu]
    rows.sort(key=lambda r: (r["pubDate"] or ""), reverse=True)
    total = len(rows)
    if last:
        rows = rows[: int(last)]
    after_last = len(rows)
    req = [k for k in (require or []) if k]
    kws = [k for k in (keywords or []) if k]
    if req:
        rows = [r for r in rows if all(k in r["text"] for k in req)]
    if kws:
        rows = [r for r in rows if any(k in r["text"] for k in kws)]
    matched_total = len(rows)
    for r in rows:
        hits = []
        for k in req + kws:
            for m in re.finditer(re.escape(k), r["text"]):
                a = max(0, m.start() - 120)
                hits.append(r["text"][a:m.end() + 220])
                if len(hits) >= 6:
                    break
        r["hits"] = hits
        r['original_text_length'] = len(r['text'])
        r['text_truncated'] = len(r['text']) > max_chars
        if r['text_truncated']:
            r["text"] = r["text"][:max_chars] + f" …[{len(r['text']) - max_chars}자 생략, max_chars를 늘려 다시 조회]"
    truncated = len(rows) > int(limit)
    rows = rows[: int(limit)]
    note = ""
    if not rows:
        note = "매칭되는 부칙이 없다. '부칙 없음'이 아니라 '부칙 미확인'으로 적을 것. require/keywords를 바꿔 다시 훑거나 조건 없이 전체를 읽어라."
    elif req and not kws:
        note = "require만 적용됨. 적용례·경과조치를 찾는 목적이면 keywords=['적용례','경과조치']를 함께 주어라."
    if truncated:
        note += f" 결과 {limit}건으로 잘림(limit 조정)."
    return _front(dict(name=name, mst=info["mst"], efYd=basic.get('시행일자'), selected_efYd=info['efYd'],
                requestedDate=requested_date, selection=selection,
                pubDate=basic['공포일자'], pubNo=basic['공포번호'], retrieval_view='publication_addenda',
                source_metadata_matched=True, metadata_checked=list(expected), mst_identity_verified=False,
                applicable_text_verified=False, history_coverage_verified=False, legal_application_verified=False,
                total=total, count=len(rows), addenda=rows, note=note.strip(), link=_link(name), source=url,
                coverage=dict(response_structure='explicit_empty' if total == 0 else 'present',
                    omitted_by_last=total-after_last, excluded_by_keywords=after_last-matched_total,
                    omitted_by_limit=max(0, matched_total-len(rows)),
                    truncated_body_count=sum(r['text_truncated'] for r in rows),
                    full_stored_addenda_returned=total == len(rows) and not any(r['text_truncated'] for r in rows)),
                limitations=['공포판 부칙 조회이며 법적 적용 시점 검증이 아니다.',
                    'MST는 요청 URL과 연혁으로 연결했으며 원응답의 독립 MST 식별값으로 확인한 것은 아니다.',
                    'selected_efYd와 공포판 기본 시행일 efYd는 다를 수 있다.']), "name", "note", "total", "count", "coverage", "limitations")


def law_grep(name, keywords, mode="any", efYd=None, limit=40, refresh=False):
    """법령 전문을 조문 단위로 키워드 검색. efYd가 있으면 그 시행일 판을 훑는다."""
    if type(limit) is not int or limit < 1:
        raise ValueError('limit은 양의 정수여야 함')
    if mode not in ('any', 'all'):
        raise ValueError('mode는 any 또는 all이어야 함')
    kws = [k for k in keywords if k]
    if not kws:
        raise ValueError("keywords가 비어 있음")
    info, note = _select_effective(name, efYd, refresh)
    law, units, url = _effective_body(name, info, refresh=refresh)
    out = []
    for u in units:
        t = _text(u)
        ok = all(k in t for k in kws) if mode == "all" else any(k in t for k in kws)
        if not ok:
            continue
        snippets = []
        for k in kws:
            m = re.search(re.escape(k), t)
            if m:
                a = max(0, m.start() - 90)
                snippets.append(t[a:m.end() + 160])
        label = _jo_label(u.get("조문번호"), u.get("조문가지번호"))
        out.append(dict(jo=label, title=u.get("조문제목"), efYd=u.get("조문시행일자"), snippets=snippets[:3], link=_link(name, label)))
    returned = out[:limit]
    return dict(name=name, version=note, mst=info['mst'], efYd=info['efYd'], requestedDate=info['requestedDate'],
                pubDate=info['pubDate'], pubNo=info['pubNo'], retrieval_view='effective_date_body',
                source_metadata_matched=True, history_coverage_verified=False, legal_application_verified=False,
                keywords=kws, mode=mode, scanned=len(units), total_articles=len(units),
                matched=len(returned), matched_total=len(out), truncated=len(out)>limit, articles=returned, source=url)


_REF_RE = re.compile(r"(?:「([^」]+)」\s*|(?<![가-힣])(같은\s*법\s*시행령|같은\s*법\s*시행규칙|같은\s*법|같은\s*영|같은\s*규칙|동법\s*시행령|동법\s*시행규칙|동법|동령|이\s*법|이\s*영|이\s*규칙|부칙|법|영|규칙)\s*)?"
                     r"제(\d+)조(?:의(\d+))?(?:제(\d+)항)?")
_REF_JOIN = re.compile(r"(?:\s|제\d+항|제\d+호|[가나다라마바사아자차카타파하]목|의\d+|까지|및|또는|ㆍ|·|,|부터|내지|와|과|이나)+")  # 앞 인용과 이 조 사이가 항·호 번호와 이음말뿐이면 이어진 인용
_REF_CONJ = re.compile(r"및|또는|ㆍ|·|,|부터|내지|와|과|이나")
_DELEG_RE = re.compile(r"(?<![가-힣])(?:대통령령|총리령|[가-힣]{0,12}부령|[가-힣]{0,20}조례)\s*(?:으로|로|이|가)\s*정(?:하는|한다|하며|할|하고|하여)[^.。,]{0,40}")


def _ref_law(prefix, bracket, name, prev, prev_sub=None):
    """참조 조문의 법령을 정한다 → (법령명 또는 None, 근거). 시행령 속 '법'은 모법, 시행규칙 속 '영'은 시행령, '같은 법'은 바로 앞에 이름이 나온 법령.
    '같은 영'·'같은 규칙'은 그 뒤 '같은 법 시행령'·'동법 시행규칙' 등으로 정한 것(prev_sub)이 있으면 그것, 없으면 바로 앞에 이름이 나온 시행령·시행규칙.
    정하지 못하면 None(2026-12-06 리뷰 F1: 0.3.3은 「」 없는 조를 모두 조회한 법령의 조로 붙였다. V2: 동법 시행령, 같은 법 시행령 뒤의 같은 영)."""
    base = re.sub(r"\s*(시행령|시행규칙)$", "", name)
    sub = name != base  # 시행령·시행규칙이면 True
    prev_sub = prev_sub or {}
    if bracket:
        return bracket.strip(), "「」"
    p = re.sub(r"\s+", " ", prefix or "").strip()
    q = p.replace(" ", "")  # '같은법'처럼 붙여 쓴 꼴도 같게 본다
    if q in ("", "이법", "이영", "이규칙"):
        return name, p or "접두어 없음"
    if q in ("같은법", "동법"):  # 앞에 이름이 나온 법률. 앞이 시행령·시행규칙이면 정하지 않는다
        return (prev, p) if prev and not re.search(r"(시행령|시행규칙)$", prev) else (None, p)
    if q in ("같은영", "동령"):
        return (prev_sub.get("시행령") or (prev if prev and prev.endswith("시행령") else None)), p
    if q == "같은규칙":
        return (prev_sub.get("시행규칙") or (prev if prev and prev.endswith("시행규칙") else None)), p
    m = re.fullmatch(r"(?:같은법|동법)(시행령|시행규칙)", q)
    if m:
        return ((re.sub(r"\s*(시행령|시행규칙)$", "", prev) + " " + m.group(1)) if prev else None), p
    if q == "법":
        return (base, p) if sub else (None, p)
    if q == "영":
        return (base + " 시행령", p) if sub else (None, p)
    if q == "규칙":
        return (base + " 시행규칙", p) if sub else (None, p)
    return None, p  # 부칙 제N조 등: 본문 조가 아니다


def law_refs(name, jo, efYd=None, refresh=False):
    """조문 안의 참조 조문과 위임 문구. 「」 법령·'법'·'영'·'규칙'·'같은 법'·'이 법' 접두어로 법령을 정하고,
    「A법」 제1조 및 제2조처럼 바로 앞 인용에 '및'·'ㆍ'·'부터' 등으로 이어진 조는 앞 인용의 법령으로 본다(basis에 표시).
    앞 인용의 법령을 정하지 못했으면 이어진 조도 정하지 않는다(2026-12-06 리뷰 V2).
    조회한 법령의 조만 제목·첫 200자를 붙인다. 법령을 정하지 못한 조는 law=None·unresolved=True."""
    art = law_article(name, jo, efYd, refresh)
    text = " ".join(a["text"] for a in art["articles"])
    refs, seen = [], set()
    prev_named, prev_sub, prev_end, prev_law, prev_unres = None, {}, None, None, False
    for m in _REF_RE.finditer(text):
        bracket, prefix = m.group(1), m.group(2)
        label = _jo_label(m.group(3), m.group(4))
        gap = text[prev_end:m.start()] if prev_end is not None else None
        joined = bool(not bracket and not prefix and gap is not None and _REF_JOIN.fullmatch(gap) and _REF_CONJ.search(gap))
        if joined and prev_law:
            law_name, basis = prev_law, "앞 인용에 이어짐(원문 확인)"
        elif joined and prev_unres:  # 법령을 정하지 못한 인용에 이어진 조를 조회한 법령의 조로 보지 않는다(2026-12-06 리뷰 V2)
            law_name, basis = None, "미확인 인용에 이어짐"
        else:
            law_name, basis = _ref_law(prefix, bracket, name, prev_named, prev_sub)
        q = re.sub(r"\s+", "", prefix or "")
        if bracket or (prefix and law_name and q in ("법", "영", "규칙")):
            prev_named, prev_sub = law_name, {}
        elif law_name and re.fullmatch(r"(?:같은법|동법)(시행령|시행규칙)", q):
            prev_sub = dict(prev_sub, **{("시행령" if q.endswith("시행령") else "시행규칙"): law_name})
        prev_end, prev_unres = m.end(), law_name is None
        prev_law = law_name if (bracket or prefix or basis.startswith("앞 인용")) and law_name != name else None
        if law_name == name and label == art["jo"]:
            continue
        key = (law_name, label, basis if law_name is None else "")
        if key in seen:
            continue
        seen.add(key)
        item = dict(law=law_name, jo=label, para=m.group(5), basis=basis)
        if law_name is None:
            item.update(unresolved=True, note="어느 법령의 조인지 정하지 못함(부칙 조이거나 앞에 이름이 없는 '같은 법' 등). 원문 확인")
        elif law_name == name:
            try:
                a = law_article(name, label, efYd, refresh)
                item["title"] = a["articles"][0]["title"]
                item["head"] = a["articles"][0]["text"][:200]
            except Exception as e:
                item["error"] = str(e)[:120]
        refs.append(item)
    delegations = list(dict.fromkeys(m.group(0).strip() for m in _DELEG_RE.finditer(text)))
    return dict(name=name, jo=art["jo"], version=art["version"], refs=refs, delegations=delegations[:20], link=art["link"])


# ---------- 자치법규(조례·규칙) ----------
# 법제처 lawSearch target=ordin: nw=1 현행, nw=2 연혁(개정 전·폐지 판 포함). 판 하나 = 자치법규일련번호(MST).
# 같은 조례의 판은 자치법규ID로 묶인다(이름이 바뀌어도, 전부개정이어도 대개 같은 ID). 지자체 통합이나 옛 조례를 폐지하고 새로 만든 조례는 ID가 다르다.
# 2026-12-04 실측: 서울특별시 시세 감면 조례 ID 2000202 = 71판('서울특별시세감면조례' 시절 포함).
# 광주광역시 시세 감면 조례(ID 2035993)는 2026-07-01 '폐지' 판으로 끝나고 지자체명이 '(구)광주광역시'(전남광주통합특별시 출범).
# 2007년 전 광주는 '광주광역시세감면조례'(ID 2035920)라 다른 조례로 본다. 제주·전북·경기·강남구 감면 조례는 폐지 기록 없는 옛 ID가 같은 이름으로 남아 있다.
# 자치법규 API는 공포 단위로만 판을 나누고, 시행일자가 부칙과 다를 때가 있다. 그래서 그 판 본문의 부칙을 읽는다.
#  - 일부 조항만 늦게 시행(서울 2020-07-16 판 "다만, 제5조제1항 … 개정규정은 2021년 1월 1일부터 시행") → 경고·개정 전 문언
#  - 시행일자가 공포일로 적혔지만 그 판 자신의 부칙(머리 공포번호로 찾음)이 조례 전체를 늦게 시행(수원 시세 감면 조례 2019-05-17 판 → 부칙 2019-07-01)
#    → 자기 부칙 문구가 모두 기준일 뒤일 때만 그 판을 건너뜀. 하나라도 이미 시행(공포한 날 등)이면 건너뛰지 않고 경고(장수군 2023-12-01 판)
#  - 같은 날 공포된 판이 여럿(김제 2023-12-19 제1624호·제1628호)이면 날짜만 있는 머리로는 자기 부칙을 가리지 않음
#  - 시행일자 99991231(강남구 구세 감면 조례 2008-05-09 판) → 부칙의 시행일로 바꿔 봄, 못 찾으면 실패
#  - '공포 후 N개월이 경과한 날' = 공포일+N+1일(법제처 법령 시행일자 실측)
#  - 공포일 ≤ 기준일 < 법제처 시행일자인 뒤 판은 부칙을 읽어, 조례 전체가 이미 시행됐으면 그 판을 고르고 일부만이면 경고·later_article(세종 2022-12-20 판)
#  - 유효기간·적용시한은 판 자신의 부칙에 적힌 것만 경고한다. 누적 부칙의 옛 시한과 본칙의 유효기간 조문은 판단하지 않는다
#  - 부칙의 '제N조'는 그 판에서 실제로 바뀐 조(직전 판과 조문 비교) 안에 들 때만 이 조례의 조로 믿는다. 아니면 일괄·타법개정 부칙으로 보고
#    (구리시 시세감면 조례 2024-05-03 판: '29개 조례의 일부개정에 관한 조례' 부칙 '제1조부터 제6조까지 … 2024년 5월 17일부터', 실제로 바뀐 조는 제4조뿐)
#    바뀐 조를 물을 때만 경고한다. 법제처 제개정구분은 이런 판도 '일부개정'이라 구분으로는 못 가린다
#  - 부칙 머리 형식(현행 감면 조례 160판 표본, 2026-12-04): <제7609호,2020.7.16> · (2019.05.17 조례 제3910호) · <2018-04-23 조례 제5961호>
#    · 〈2017ㆍ3ㆍ15 조례 제1234호〉 · [1999-06-23] · <조례 제1557호>(날짜 없음) · <2026. 4. 3. 조례 제2097호(닫는 꺾쇠 없음) · 머리 없음(제정·전부개정 부칙)
#    공포번호가 판 목록에 있으면 그 판의 공포일을 쓴다(머리 날짜가 판 공포일과 1년 다른 경우가 있었음: 2032387).
#  - 같은 표본에서 판 자신의 개정 부칙이 본문 부칙에 없는 판이 있었다(빈 부칙 1, 최근 부칙 누락 3, 머리 없는 끝 부칙 1 / 160) → 경고
_ORDIN_REPEAL = ("폐지", "타법폐지", "일괄폐지")
_ORDIN_SEARCH_MAX = PAGE * 10      # 조례 하나의 판은 수십~백여 개. 이보다 많으면 이름이 너무 넓다
_ORDIN_ADDENDA_MAX = 6000
_ORDIN_BRACKETS = (r"<([^<>]{1,250})>|<([^<>]{1,60}?호)(?=\s+[^\s>,])|〈([^〈〉]{1,120})〉"
                   r"|\[([^\[\]]{0,60}\d{4}[^\[\]]{0,60})\]")
# '부칙 (○○ 일괄개정조례) <제1536호, 2024.8.14.>'처럼 제목 괄호 뒤의 머리도 읽는다. 뒤에 '제N조에·의·제N항…'이 오면 본문 속 인용이라 머리로 보지 않는다.
_ORDIN_HEAD = re.compile(r"부\s*칙\s*(?:(?:\([^()]{1,80}\)\s*)?(?:" + _ORDIN_BRACKETS + r")"
                         r"|\(([^()]{0,60}(?:\d{4}|제\s*\d+\s*호)[^()]{0,200})\))"
                         r"(?!\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*(?:에|의|제\s*\d|및|와|과|를|을))")
_ORDIN_HEAD_DATE = re.compile(r"(?<!\d)(\d{4})\s*(?:[.\-ㆍ·]|년)\s*(\d{1,2})\s*(?:[.\-ㆍ·]|월)\s*(\d{1,2})")
_ORDIN_HEAD_NO = re.compile(r"제\s*(\d[\d,]*)\s*호|조례?\s*제?\s*(\d[\d,]*)(?![\d,.\-ㆍ·년월])")
_ORDIN_UNTIL = r"(?:\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일\s*까지\s*)?"
_ORDIN_WHEN = re.compile(
    r"(?:(?<!\d)(?P<y>\d{4})\s*년\s*(?P<m>\d{1,2})\s*월\s*(?P<d>\d{1,2})\s*일"
    r"|(?<!\d)(?P<y2>\d{4})\s*\.\s*(?P<m2>\d{1,2})\s*\.\s*(?P<d2>\d{1,2})\s*\.?"
    r"|공포\s*(?:(?:한|하는)\s*날|일)?\s*(?:로부터|부터|후)\s*(?P<n>\d+)\s*(?P<u>개월|월|년|일)이?\s*(?:경과한|지난)\s*날"
    r"|(?P<now>공포\s*(?:(?:한|하는)\s*날|일)))\s*(?:로)?부터\s*" + _ORDIN_UNTIL + r"시행")
_ORDIN_FROM = re.compile(r"부터\s*" + _ORDIN_UNTIL + r"시행")
_ORDIN_ART = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")
_ORDIN_ART_TITLE = re.compile(r"(?:부\s*칙\s*)?제\s*\d+\s*조(?:\s*의\s*\d+)?\s*(?:\(([^()]{1,40})\)|【([^【】]{1,40})】|\[([^\[\]]{1,40})\]|〔([^〔〕]{1,40})〕)")
_ORDIN_RANGE = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*\d+)?\s*(?:부터|에서|내지|[~∼～])\s*제\s*(\d+)\s*조(?:\s*의\s*\d+)?")
_ORDIN_ADDENDA_REF = re.compile(r"부\s*칙\s*$")
_ORDIN_RANGE_BR = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?\s*(?:부터|에서|내지|[~∼～])\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")
_ORDIN_ANNEX = re.compile(r"별\s*표\s*(?:제\s*)?\d|별\s*지\s*(?:제\s*)?\d|\d+\s*호\s*서\s*식")  # '감면신청 서식 전산화'처럼 번호 없는 낱말은 아님
_ORDIN_FOREIGN = re.compile(r"(?:조례|규칙)\s*[」』]?\s*$")
_ORDIN_LAWNAME = re.compile(r"(?:조례|규칙|법률|법|령)\s*[」』]?\s*$")
_ORDIN_QUOTED = re.compile(r"“[^“”]{0,400}”|\"[^\"]{0,400}\"|‘[^‘’]{0,200}’")  # 개정 문구(인용부호 안)는 단서의 대상이 아님
_ORDIN_PROVISO = re.compile(r"\s*(?:다만|단)\s*,")
_ORDIN_THIS = re.compile(r"(?:이|같은)\s*(?:조례|규칙)\s*$")
_ORDIN_ANNOT = re.compile(r"[<〈\[]\s*(?:본조\s*)?(?:개정|신설|삭제|전문\s*개정|제목\s*개정|조\s*번호\s*변경|이동|종전)[^<>〈〉\[\]]{0,80}[>〉\]]")
_ORDIN_TITLE_WORDS = re.compile(r"시행일|적용례|경과조치|유효기간|적용시한|다른\s*조례")
_ORDIN_CITE_NEXT = re.compile(r"\s*(?:제\s*\d+\s*[항호목]|단서|본문|전단|후단|및|,|ㆍ|·)|\s+(?:은|는|의|을|를|에|와|과)(?=\s|,|$)")
_ORDIN_OTHER_LAW = re.compile(r"일괄|타법|\d+\s*개\s*조례")
_ORDIN_CITED_LABEL = "부칙의 일부 조(일괄·타법개정이거나 부칙의 조 번호가 그 판에서 바뀐 조와 맞지 않아 이 조례의 어느 조인지 미확인)"
_ORDIN_OTHER_ART = re.compile(r"제\s*(\d+)\s*조\s*\(\s*다른\s*(?:조례|법령)\s*의?\s*(?:개정|관계)\s*\)")
_ORDIN_CIRCLED = re.compile("[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf]")
_ORDIN_ADD_HANG = re.compile(r"부\s*칙\s*제\s*(\d+)\s*조\s*제\s*(\d+)\s*항")
_ORDIN_AMEND_THIS = re.compile(r"일부를\s*다음과\s*같이\s*개정")
_ORDIN_EXPIRE = re.compile(r"(?<!\d)(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일\s*까지\s*(?:그\s*)?(?:효력을\s*가진다|적용한다|유효하다|시행한다)")
_ORDIN_BODY_NO = re.compile(r"\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")
_ORDIN_HEADING = re.compile(r"제\s*\d+\s*(장|절|관|편)")


def _is_ordin_search(d):
    return isinstance(d, dict) and isinstance(d.get("OrdinSearch"), dict)


def _has_ordin_body(d):
    s = d.get("LawService") if isinstance(d, dict) else None
    return isinstance(s, dict) and isinstance(s.get("자치법규기본정보"), dict)


def _resp_brief(data):
    """형식이 틀린 응답을 오류문에 실을 때 result·msg 같은 칸만 싣는다. 응답 원문에는 가리개가 못 잡는 짧은 키가
    맨 글자로 있을 수 있어서, 아는 키 글자는 길이와 상관없이 가린다(2026-12-06 리뷰 V19)."""
    try:
        oc = _oc_source()[0]
    except Exception:  # noqa: BLE001 키를 못 찾아도 오류문은 낸다
        oc = None

    def mask(s):  # 자르기 전에 가린다(자르면 키 앞부분이 남을 수 있다, 2026-12-06 리뷰 D5)
        s = _scrub_oc(s)
        return s.replace(oc, "***") if oc else s
    if isinstance(data, dict):
        got = {str(k): mask(str(data[k]))[:120] for k in ("result", "msg", "message", "error", "code") if k in data}
        if got:
            return json.dumps(got, ensure_ascii=False)
    return mask(json.dumps(data, ensure_ascii=False))[:200]  # 아는 칸이 없으면 가린 응답 앞부분(D6)


def _ordin_checked(data, ok, what):
    """_get은 형식이 틀린 응답(인증키 오류 등)도 돌려준다. 그대로 쓰면 KeyError만 나므로 원인을 보여 주고 멈춘다."""
    if not ok(data):
        raise RuntimeError(f"법제처 {what} 응답이 예상 형식이 아님(인증키·요청 확인): {_resp_brief(data)}")
    return data


def _ordin_norm(s):
    """이름 비교용: 공백을 없애고 가운뎃점 변형(U+00B7·U+318D·U+30FB·U+2027·U+2219)을 하나로."""
    return re.sub(r"\s+", "", str(s or "")).translate({ord(c): "·" for c in "ㆍ・‧∙"})


def _ordin_search_all(name, refresh=False, prev=None):
    """연혁 포함(nw=2) 검색 결과 전부. 100건씩 받고, 받은 건수가 totalCnt와 다르면 실패한다."""
    params = lambda page: dict(target="ordin", query=name, display=PAGE, page=page, nw="2")
    fetch = lambda page: _ordin_checked(_get("lawSearch.do", params(page), TTL_VERSIONS, refresh, valid=_is_ordin_search)[0],
                                        _is_ordin_search, "자치법규 검색")["OrdinSearch"]
    root = fetch(1)
    try:
        total = int(root.get("totalCnt"))
    except (TypeError, ValueError):
        raise RuntimeError(f"'{name}' 자치법규 검색 응답에 totalCnt가 없어 판 목록을 다 받았는지 알 수 없음") from None
    if total > _ORDIN_SEARCH_MAX:
        raise LookupError(f"'{name}' 검색 결과 {total}건. 지자체명을 넣은 조례 이름으로 좁힐 것(예: '서울특별시 시세 감면 조례')")
    rows = _aslist(root.get("law"))
    if total > PAGE:
        with ThreadPoolExecutor(WORKERS) as pool:
            for more in pool.map(lambda page: _aslist(fetch(page).get("law")), range(2, -(-total // PAGE) + 1)):
                rows += more
    if len(rows) != total:
        raise LookupError(f"'{name}' 판 목록을 {len(rows)}건 받았는데 totalCnt는 {total}건. refresh=true로 다시 조회")
    ukey = lambda r: (str(r.get("자치법규일련번호")), str(r.get("시행일자")), str(r.get("자치법규ID")))
    keys = {ukey(r) for r in rows}
    if len(keys) != total:  # 페이지 사이 중복·누락(2026-12-06 리뷰 F3)
        if prev is None:
            return _ordin_search_all(name, True, keys)
        if keys != prev:
            raise LookupError(f"'{name}' 판 목록 {total}건 중 서로 다른 판은 {len(keys)}건(페이지 사이 중복·누락). 다시 받아도 달라 멈춤. 잠시 뒤 refresh=true로 다시 조회")
        # 두 번 받아 같으면 중복만 빼고 진행한다(리뷰 V5·D1)
        _dup_warn(f"'{name}' 조례 판 목록", total, len(keys))
        seen, uniq_rows = set(), []
        for r in rows:
            if ukey(r) not in seen:
                seen.add(ukey(r))
                uniq_rows.append(r)
        return uniq_rows, len(uniq_rows)
    return rows, total


def _ordin_version(row):
    return dict(mst=str(row.get("자치법규일련번호", "")), ordinId=str(row.get("자치법규ID", "")),
                name=row.get("자치법규명"), org=row.get("지자체기관명"), kind=row.get("자치법규종류"),
                efYd=str(row.get("시행일자", "")), pubDate=str(row.get("공포일자", "")),
                pubNo=str(row.get("공포번호", "")), change=row.get("제개정구분명"))


def _ordin_sortkey(v):
    return (v["efYd"], v["pubDate"], int(v["mst"]) if str(v["mst"]).isdigit() else 0)


def _ordin_summary(k, g):
    g = sorted(g, key=_ordin_sortkey)
    return dict(ordinId=k, org=g[-1]["org"], names=sorted({v["name"] for v in g}), count=len(g),
                first_efYd=g[0]["efYd"], last_efYd=g[-1]["efYd"], last_change=g[-1]["change"],
                repealed=g[-1]["change"] in _ORDIN_REPEAL)


def _ordin_groups(name, refresh=False):
    """검색 결과를 자치법규ID별로 묶는다. matched = 판 이름 하나라도 name과 같은(공백 무시) ID."""
    rows, total = _ordin_search_all(name, refresh)
    want = _ordin_norm(name)
    if not any(_ordin_norm(r.get("자치법규명")) == want for r in rows) and re.search(r"[·ㆍ・‧∙]", name):
        # 법제처 검색은 가운뎃점 글자가 다르면 못 찾는다('부과·징수'(U+00B7)로는 0건, 'ㆍ'(U+318D)로는 찾음, 2026-12-05 5차 리뷰)
        seen = {str(r.get("자치법규일련번호")) for r in rows}
        for dot in ("ㆍ", "·"):
            alt = re.sub(r"[·ㆍ・‧∙]", dot, name)
            if alt != name:
                more, _ = _ordin_search_all(alt, refresh)
                rows += [r for r in more if str(r.get("자치법규일련번호")) not in seen]
                seen |= {str(r.get("자치법규일련번호")) for r in more}
        total = len(rows)
    groups = {}
    for row in rows:
        v = _ordin_version(row)
        groups.setdefault(v["ordinId"], []).append(v)
    matched = [k for k, g in groups.items() if any(_ordin_norm(v["name"]) == want for v in g)]
    if not matched:
        cands = [dict(ordinId=k, org=s["org"], names=s["names"][-2:]) for k, s in ((k, _ordin_summary(k, g)) for k, g in list(groups.items())[:10])]
        raise LookupError(f"'{name}'과 이름이 같은 자치법규 없음(공백 무시, 연혁 포함). 법제처 표기대로 지자체명을 넣을 것. 후보: "
                          + json.dumps(cands, ensure_ascii=False))
    return groups, matched, total


def ordin_versions(name, refresh=False):
    """조례·규칙의 판 목록(연혁, 폐지 판 포함). name과 이름(공백 무시)이 같은 판이 하나라도 있는 자치법규ID를 고르고
    그 ID의 판을 전부 준다(이름이 바뀐 옛 판 포함). 같이 검색된 다른 ID는 others로 따로 알린다."""
    groups, matched, total = _ordin_groups(name, refresh)
    others = [_ordin_summary(k, g) for k, g in groups.items() if k not in matched]
    versions = sorted((v for k in matched for v in groups[k]), key=_ordin_sortkey, reverse=True)
    return dict(name=name, count=len(versions), ids=[_ordin_summary(k, groups[k]) for k in matched], versions=versions,
                others=others[:20], others_total=len(others), search_total=total, history_coverage_verified=False,
                note="efYd는 법제처 검색 결과의 시행일자 그대로다(99991231=미상, 부칙과 다를 수 있음. ordin_article은 부칙으로 바로잡는다). "
                     "자치법규ID가 다르면 별개 조례로 본다(지자체 통합, 옛 조례를 폐지하고 새로 만든 경우 등). 옛 이름 조례는 others에서 찾아 "
                     "그 이름이나 ordin_article의 ordinId로 조회한다. 법제처 연혁에 빠진 판이 있는지는 확인하지 않았다.",
                source=_public_url("lawSearch.do", dict(target="ordin", query=name, display=PAGE, nw="2")))


def _ordin_select(versions, requested):
    """기준일에 시행 중이던 판. 같은 날 판이 여럿이면 공포일·일련번호가 가장 늦은 것.
    자치법규ID가 여럿이면 ID마다 기준일 현재 최신 판을 보고 폐지되지 않은 것만 후보로 삼는다.
    기준일 현재 폐지면 LookupError(폐지 전 판으로 대체하지 않음). 후보가 둘 이상이면 LookupError(ordinId로 지정)."""
    rows = sorted((v for v in versions if v["efYd"] and v["efYd"] <= requested), key=_ordin_sortkey, reverse=True)
    if not rows:
        first = min((v["efYd"] for v in versions if v["efYd"]), default="?")
        raise LookupError(f"{requested} 이전에 시행된 판 없음(가장 이른 시행일 {first})")
    latest = {}
    for v in rows:
        latest.setdefault(v["ordinId"], v)
    odd = [v for v in latest.values() if "폐지" in str(v["change"]) and v["change"] not in _ORDIN_REPEAL]
    if odd:
        raise LookupError(f"제개정구분 '{odd[0]['change']}'(일련번호 {odd[0]['mst']})의 의미를 확인하지 못해 판을 고르지 않음")
    alive = [v for v in latest.values() if v["change"] not in _ORDIN_REPEAL]
    if not alive:
        last = rows[0]
        head = f"{requested} 기준 폐지됨: {last['name']}({last['org']}) {last['efYd']} 시행 '{last['change']}'(일련번호 {last['mst']})"
        if all(v["change"] in _ORDIN_REPEAL for v in versions if v["ordinId"] == last["ordinId"]):
            raise LookupError(head + ". 법제처 연혁에 폐지 전 판이 없음")
        prev = (datetime.strptime(last["efYd"], "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
        raise LookupError(head + f". 폐지 전 판은 efYd={prev} 이전으로 조회")
    if len(alive) > 1:
        desc = "; ".join(f"ordinId {v['ordinId']}('{v['name']}', {v['org']}, 기준일 현재 {v['efYd']} {v['change']} 판)"
                         for v in sorted(alive, key=_ordin_sortkey, reverse=True))
        raise LookupError(f"{requested}에 시행 중인 같은 이름 조례가 둘 이상(폐지 기록이 없는 옛 조례일 수 있음): {desc}. "
                          "ordin_versions로 판 범위를 보고 ordinId를 지정해 다시 조회")
    sel = alive[0]
    same = [v for v in rows if v["ordinId"] == sel["ordinId"] and v["efYd"] == sel["efYd"]]
    return sel, len(same)


def _ordin_no(unit):
    """조문번호 '000402'(조4+가지2) 또는 ['000402','000402'] → (4, 2). 숫자만 오면 조문가지번호를 붙인다."""
    raw = unit.get("조문번호")
    vals = [str(x).strip() for x in raw] if isinstance(raw, list) else [str(raw or "").strip()]
    s = vals[0] if vals else ""
    if re.fullmatch(r"\d{6}", s):
        return int(s[:4]), int(s[4:])
    if re.fullmatch(r"\d{1,4}", s):
        b = str(unit.get("조문가지번호") or "0").strip()
        return int(s), int(b) if b.isdigit() else 0
    return None


def _ordin_text(x):
    out = []

    def visit(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            for i in v:
                visit(i)
        elif isinstance(v, dict):
            for i in v.values():
                visit(i)
    visit(x)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def _ordin_unit_no(unit):
    """조 번호 → ((조, 가지), 어긋남). 본문 머리('제4조의2(…)')가 있으면 그것을 따른다.
    2026-12-04 실측: 강남구 구세 감면 조례 2008-03-07 판(1044581)은 조 38개 중 34개가 조문번호 필드와 본문 머리가 달랐다."""
    no = _ordin_no(unit)
    m = _ORDIN_BODY_NO.match(_ordin_text(unit.get("조내용")))
    if m:
        head = (int(m.group(1)), int(m.group(2) or 0))
        return head, no is not None and no != head
    return no, False


def _ordin_link(mst):
    return "https://www.law.go.kr/LSW/ordinInfoP.do?ordinSeq=" + urllib.parse.quote(str(mst))


def _ymd_shift(ymd, n, unit):
    d = datetime.strptime(ymd, "%Y%m%d")
    if unit == "일":
        return (d + timedelta(days=n)).strftime("%Y%m%d")
    total = d.month - 1 + (n * 12 if unit == "년" else n)
    y, m = d.year + total // 12, total % 12 + 1
    last = (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return f"{y:04d}{m:02d}{min(d.day, last):02d}"


def _ordin_after(prom, n, unit):
    """'공포 후 N개월(년·일)이 경과한 날' = 공포 다음 날부터 세어 N이 끝난 다음 날 = 공포일 + N + 1일.
    2026-12-04 실측(법제처 법령 시행일자, 개인정보 보호법 등 10개 법률): 개월 41건·년 6건 모두 공포일+N+1일
    (예: 중대재해 처벌 등에 관한 법률 공포 2021-01-26, '공포 후 1년이 경과한 날' → 시행 2022-01-27). 일 단위는 실측 없이 같은 방식."""
    base = _ymd_shift(prom, n, "개월" if unit == "월" else unit)
    return (datetime.strptime(base, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")


def _ordin_ymd(y, m, d):
    """있는 날짜면 YYYYMMDD, 아니면 None(머리 오타 '2019.2.30'·'20201.5.28' 등)."""
    try:
        s = f"{int(y):04d}{int(m):02d}{int(d):02d}"
        datetime.strptime(s, "%Y%m%d")
    except ValueError:
        return None
    return s if "1900" <= s[:4] <= "2100" else None


def _ordin_pubno(s):
    return re.sub(r"\D", "", str(s or "")).lstrip("0") or None


def _ordin_strip_titles(sent):
    """부칙 자신의 조 제목('제1조(시행일)'·'제1조【시행일】'·'제1조 [시행일]')을 지운다. [ ]는 시행일·적용례 같은 제목 낱말일 때만(장수군 1877977 '제1조 [시행일]'). 타법개정 부칙의 '(○○ 일괄개정조례) 제1조(시행일)'처럼 문장 중간이어도.
    제목 뒤에 조사가 바로 붙거나('제5조(공연장에 대한 감면)의') 제N항·단서·및이 오면('제31조(감면신청 등) 제1항 단서') 본칙 조 인용이라 남긴다."""
    def repl(m):
        if _ORDIN_TITLE_WORDS.search(m.group(1) or m.group(2) or m.group(3) or m.group(4)):
            return " "
        if m.group(3) is not None or m.group(4) is not None:
            return m.group(0)  # '[별표 1]'·'[본조신설 …]' 같은 표시는 남김
        rest = sent[m.end():]
        if _ORDIN_CITE_NEXT.match(rest) or (rest[:1] and not rest[:1].isspace() and rest[:1] not in "①②③④⑤⑥⑦⑧⑨⑩"):
            return m.group(0)  # '제31조(감면신청 등) 제1항 단서', '제5조(…)의' 같은 본칙 인용
        return " "
    return _ORDIN_ART_TITLE.sub(repl, sent)


def _ordin_segments(addenda, nos=None, only_prom=None):
    """부칙 전문 → 개정 부칙 조각 [dict(head, prom, no, body)]. 첫 머리 앞(제정·전부개정 부칙 등)은 머리 없는 조각(head "").
    no = 머리의 공포번호. prom = no가 nos({공포번호: 공포일}, 판 목록)에 있으면 그 공포일, 없으면 머리 날짜(없는 날짜면 None).
    머리 날짜와 판 목록 공포일이 다를 때: 다른 조각의 머리 날짜가 판 목록 공포일과 같으면 판 목록 공포번호가 틀린 것으로 보고 머리 날짜를 쓴다
    (성주군 군세 감면 조례 1880007: 판 목록은 제2502호 2024-05-16, 부칙은 '제2502호, 2023. 12. 11.'과 '2024.5.16. 조례 제2522호').
    아니면 머리 날짜 오기로 보고 판 목록 공포일을 쓴다('2026ㆍ4ㆍ17 조례 제2957호', 판 목록 2025-04-17).
    머리가 하나도 없고 only_prom이 있으면(제정·전부개정 판 자신의 부칙뿐) 그 공포일로 본다."""
    heads = list(_ORDIN_HEAD.finditer(addenda))
    segs = []
    first = addenda[: heads[0].start()] if heads else addenda
    if first.strip():
        segs.append(dict(head="", raw="", prom=None if heads else only_prom, no=None, body=first))
    parsed = []
    for i, m in enumerate(heads):
        head = next((g for g in m.groups() if g is not None), "").strip()
        hn = _ORDIN_HEAD_NO.search(head)
        no = _ordin_pubno(next(g for g in hn.groups() if g)) if hn else None
        hd = _ORDIN_HEAD_DATE.search(head)
        parsed.append((head, no, _ordin_ymd(*hd.groups()) if hd else None, addenda[m.end(): heads[i + 1].start() if i + 1 < len(heads) else len(addenda)], m.group(0)))
    hdates = [p[2] for p in parsed]
    for j, (head, no, hdate, body, raw) in enumerate(parsed):
        listed = (nos or {}).get(no) if no else None
        if listed and hdate and hdate != listed and listed in hdates[:j] + hdates[j + 1:]:
            prom = hdate
        else:
            prom = listed or hdate
        segs.append(dict(head=head, raw=raw, prom=prom, no=no, body=body))
    return segs


def _ordin_own(segs, sel, same_pub):
    """판 sel 자신의 개정 부칙 조각 번호(집합). ① 머리 공포번호 = 판 공포번호. ② 없으면 only_prom으로 공포일이 붙은 머리 없는 조각
    (제정·전부개정 판이고 부칙에 머리가 없음). ③ 그래도 없으면 공포일이 같은 조각이 하나뿐이고 그날 공포된 판도 하나일 때 그 조각
    (머리 번호 오기: 양주시 시세 감면 조례 2130639는 판 공포번호 1525, 부칙 머리 제1526호). 같은 날 공포된 판이 여럿이면 날짜로 가리지 않는다
    (2026-12-04 재리뷰: 김제시 시세 감면 조례 2023-12-19 제1624호 2024-01-18 시행·제1628호 공포한 날 시행).
    ①은 조각 공포일(_ordin_segments가 정한 prom)이 판 공포일과 같아야 한다(성주군 군세 감면 조례 1880007: 법제처 공포번호 2502·공포일 2024-05-16인데
    부칙 '제2502호'는 2023-12-11 조각이고 그날 조각은 '제2522호 … 2024년 5월 17일부터 시행')."""
    segs = [g if g["body"].strip() else dict(g, no=None, prom=None, head="빈 조각") for g in segs]  # 빈 조각은 자기 부칙으로 세지 않음(강원 1819265)
    no = _ordin_pubno(sel["pubNo"])
    by_no = {i for i, g in enumerate(segs) if g["no"] and g["no"] == no and (g["prom"] is None or g["prom"] == sel["pubDate"])}
    if by_no:
        return by_no
    bare = {i for i, g in enumerate(segs) if g["head"] == "" and g["prom"] is not None and g["prom"] == sel["pubDate"]}
    if bare:
        return bare
    by_date = {i for i, g in enumerate(segs) if g["prom"] is not None and g["prom"] == sel["pubDate"]}
    return by_date if same_pub == 1 and len(by_date) == 1 else set()


def _ordin_refs(text):
    """문구 속 '제N조' → (본칙 조 [(조, 가지)], 부칙 조 번호 [N]). '제A조부터(에서) 제B조까지'는 A~B로 펼치고,
    '부칙 제N조'는 본칙 조로 세지 않는다(삼척시 시세 감면 조례 2026-03-27 판 '제4조의 개정규정 및 부칙 제2조는 2026년 3월 31일부터')."""
    refs, adds, skip = set(), set(), []
    for m in _ORDIN_RANGE.finditer(text):
        if _ORDIN_ADDENDA_REF.search(text[max(0, m.start() - 6): m.start()]):
            adds.update(range(int(m.group(1)), int(m.group(2)) + 1) if int(m.group(1)) <= int(m.group(2)) <= int(m.group(1)) + 50 else ())
            skip.append((m.start(), m.end()))
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if a <= b <= a + 300:
            refs.update((n, 0) for n in range(a, b + 1))
    for m in _ORDIN_ART.finditer(text):
        if any(x <= m.start() < y for x, y in skip):
            continue
        if _ORDIN_ADDENDA_REF.search(text[max(0, m.start() - 6): m.start()]):
            adds.add(int(m.group(1)))
            continue
        refs.add((int(m.group(1)), int(m.group(2) or 0)))
    return sorted(refs), sorted(adds)


def _ordin_circled(ch):
    o = ord(ch)
    return o - 0x2460 + 1 if o <= 0x2473 else (o - 0x3251 + 21 if o <= 0x325F else o - 0x32B1 + 36)


def _ordin_ranges(text):
    """'제A조(의a)부터 제B조(의b)까지'(부칙 조 제외) → [((A, a), (B, b))]. 가지 조(제5조의2)는 범위 안이면 대상으로 본다."""
    out = []
    for m in _ORDIN_RANGE_BR.finditer(text):
        if _ORDIN_ADDENDA_REF.search(text[max(0, m.start() - 6): m.start()]):
            continue
        lo, hi = (int(m.group(1)), int(m.group(2) or 0)), (int(m.group(3)), int(m.group(4) or 0))
        if lo <= hi:
            out.append((lo, hi))
    return out


def _ordin_foreign(text, names=None, laws=False):
    """'제N조' 인용이 있고 모두 다른 조례·규칙 이름 뒤에 붙었으면 True('고성군계획 조례 제55조제4항'). 법률 조('「지방세특례제한법」 제92조의2에 따른')는
    이 조례 조의 범위를 설명하는 것일 수 있어 다른 조례로 보지 않는다(2026-12-05 7차 리뷰).
    '이 조례 제N조'·'같은 조례 제N조'와 이 조례 이름(names, _ordin_norm) 뒤의 조는 이 조례의 조로 본다
    (일괄개정조례 부칙 '다만, 「가나시 시세 감면 조례」 제4조의 개정규정은 …', 2026-12-05 7차 리뷰)."""
    ms = [m for m in _ORDIN_ART.finditer(text) if not _ORDIN_ADDENDA_REF.search(text[max(0, m.start() - 6): m.start()])]
    if not ms:
        return False
    for m in ms:
        ctx = text[max(0, m.start() - 14): m.start()]
        if not (_ORDIN_LAWNAME if laws else _ORDIN_FOREIGN).search(ctx) or _ORDIN_THIS.search(ctx):
            return False
        if names and _ordin_is_named(text, m.start(), names):
            return False
    return True


def _ordin_is_named(text, pos, names):
    """text[:pos]가 이 조례 이름(names, _ordin_norm 꼴)으로 끝나는지(낫표·공백 무시). 이름 앞은 문장 시작·공백·「『(, 따위로 끊겨야 한다
    ('「나가나시 시세 감면 조례」'는 '가나시 시세 감면 조례'가 아님)."""
    ctx = text[max(0, pos - 120): pos].translate({ord(c): "·" for c in "ㆍ・‧∙"})
    ctx = re.sub(r"\s*[」』]?\s*$", "", ctx)
    return any(re.search(r"(?<![^\s「『(,“\"'‘])" + r"\s*".join(re.escape(c) for c in n) + r"$", ctx) for n in names if n)


_ORDIN_CHAIN_GAP = re.compile(r"(?:\s|제\s*\d+\s*[항호목]|및|ㆍ|·|,|부터|에서|내지|[~∼～]|같은\s*조례|이\s*조례)*")


def _ordin_named(text, names):
    """이 조례 이름(names) 바로 뒤의 '제N조'와 그에 이어 적은 조('제4조 및 제5조', '제4조부터 제6조까지', '제4조제1항ㆍ제5조', '같은 조례 제5조')
    → ([(조, 가지)], 범위 [((A, 0), (B, 0))]). 일괄개정조례 부칙이 이 조례를 이름으로 집어 단서를 둔 경우
    (서울특별시 종로구 구세 감면 조례 2024-05-17 판: '국가유산체제 전환에 따른 서울특별시 종로구 통·반 설치 조례 등 10개 조례 일부개정조례' 부칙
    '다만, 「서울특별시 종로구 구세 감면 조례」 제3조제1항의 개정 규정은 「서울특별시 국가유산 보존 및 활용에 관한 조례」가 최초 시행된 날부터 시행한다').
    이어진 조를 놓치면 그 조가 경고 없이 새 문언으로 나가므로(2026-12-05 8차 리뷰) 사슬 전체를 잡는다."""
    if not names:
        return [], []
    out, rng = set(), []
    for m in _ORDIN_ART.finditer(text):
        if _ORDIN_ADDENDA_REF.search(text[max(0, m.start() - 6): m.start()]) or not _ordin_is_named(text, m.start(), names):
            continue
        out.add((int(m.group(1)), int(m.group(2) or 0)))
        prev = m
        for m2 in _ORDIN_ART.finditer(text, m.end()):
            gap = text[prev.end(): m2.start()]
            if not _ORDIN_CHAIN_GAP.fullmatch(gap):
                break
            a, b = (int(prev.group(1)), int(prev.group(2) or 0)), (int(m2.group(1)), int(m2.group(2) or 0))
            if re.search(r"부터|에서|내지|[~∼～]", gap) and a < b and b[0] <= a[0] + 300:
                out.update((n, 0) for n in range(a[0] + 1, b[0]))
                rng.append((a, b))
            out.add(b)
            prev = m2
    return sorted(out), rng


def _ordin_other_refs(text):
    """법령·다른 조례 이름 바로 뒤의 '제N조'(「지방세특례제한법」 제92조의2, 같은 법 제112조, ○○ 조례 제5조) → {(조, 가지)}.
    단서에 이런 조가 있으면 그 조는 이 조례의 조가 아니고, 단서가 이 조례의 어느 조인지도 확인하지 못한 것으로 본다(2026-12-05 8차 리뷰)."""
    out = set()
    for m in _ORDIN_ART.finditer(text):
        ctx = text[max(0, m.start() - 14): m.start()]
        if _ORDIN_LAWNAME.search(ctx) and not _ORDIN_THIS.search(ctx) and not _ORDIN_ADDENDA_REF.search(text[max(0, m.start() - 6): m.start()]):
            out.add((int(m.group(1)), int(m.group(2) or 0)))
    return out


def _ordin_add_hangs(text, K):
    """'부칙 제K조제1항 및 제2항'·'제1항ㆍ제2항'·'제1항부터 제3항까지' → {1, 2(, 3)}. 항을 적지 않았으면 빈 집합."""
    out = set()
    for m in re.finditer(r"부\s*칙\s*제\s*(\d+)\s*조((?:\s*(?:제\s*\d+\s*항|및|ㆍ|·|,|부터|까지|에서|내지|[~∼～]))+)", text):
        if int(m.group(1)) != K:
            continue
        tail = m.group(2)
        nums = [(int(x.group(1)), x.end()) for x in re.finditer(r"제\s*(\d+)\s*항", tail)]
        for i, (n, end) in enumerate(nums):
            out.add(n)
            if i + 1 < len(nums) and re.match(r"\s*(?:부터|에서|내지|[~∼～])", tail[end:]) and n <= nums[i + 1][0] <= n + 30:
                out.update(range(n, nums[i + 1][0] + 1))
    return out


def _ordin_via(body, names):
    """이 조례를 고친 '다른 조례의 개정' 부칙 → (조 번호 K, 항 번호 H 또는 None). 조각이 다른 조례의 개정 부칙이고 그 '제K조(다른 조례의 개정)'에
    '<이 조례 이름> 일부를 다음과 같이 개정한다'가 있으면 K, 그 바로 앞 동그라미 숫자(①, '&#x2470;' 같은 문자 참조 포함)가 H. 아니면 None.
    names = 이 조례 이름들(_ordin_norm)."""
    if not names:
        return None
    body = re.sub(r"&#x([0-9a-fA-F]{2,5});", lambda m: chr(int(m.group(1), 16)), body)
    arts = list(_ORDIN_OTHER_ART.finditer(body))
    if not arts:
        return None
    for m in _ORDIN_AMEND_THIS.finditer(body):
        raw = body[max(0, m.start() - 120): m.start()]
        before = _ordin_norm(re.sub(r"[「」『』]", "", raw))
        if any(before.endswith(n) for n in names):
            k = [a for a in arts if a.start() < m.start()]
            if k:
                circ = list(_ORDIN_CIRCLED.finditer(raw))
                tail = _ordin_norm(re.sub(r"[「」『』]", "", raw[circ[-1].end():])) if circ else ""
                return int(k[-1].group(1)), (_ordin_circled(circ[-1].group()) if circ and tail in names else None)
    return None


def _ordin_items(addenda, nos=None, only_prom=None, own=None, other=None, names=None):
    """부칙의 '…부터 시행' 문구마다 dict(head, no, prom, own, effective, estimated, now, unknown, targets, sentence).
    날짜('2021년 1월 1일', '2021. 1. 1.'), '공포 후(공포한 날·공포일부터) N개월(월·년·일)이 경과한(지난) 날', '공포한(하는) 날·공포일',
    '…부터 YYYY년 M월 D일까지 시행'을 읽는다. 읽지 못한 '부터 시행'(다른 법령 시행일·조건부 등)과 공포일 없는 상대 날짜는 effective=None.
    한 문장에 시행일이 여럿이면 각각 그 앞의 조를 대상으로 본다. 대상 조가 없으면 조례 전체.
    own(조각 목록) → 자기 부칙 조각 번호 집합. 그 조각의 문구는 own=True.
    일괄·타법개정 부칙 조각(머리·앞부분에 '일괄'·'타법', 또는 공포번호가 other(타법개정 판 공포번호 집합)에 있음)의 조 번호는
    그 개정조례 자신의 조일 수 있어 대상 조로 쓰지 않는다(완주군 군세 감면 조례 제3163호 '다만, 제11조(완주군 공인 조례) 는 공포한 날부터').
    그런 문구와 부칙 조만 가리키는 문구('부칙 제2조는 …')는 cited=True: 조례 전체 시행일로는 쓰지 않고(_ordin_redate),
    이 조례의 어느 조인지 모르는 일부 규정으로 다룬다. 대상 조가 그 판에서 실제로 바뀐 조와 맞는지는 _ordin_trust가 본다.
    다른 조례의 개정 부칙(그 부칙 제K조제H항이 이 조례를 고침, _ordin_via)이면 시행일을 가린다: '부칙 제K조'를 적은 문구가 있으면 그 날,
    없으면 대상 조 없는 문구(본문 시행일)가 이 조례 전체에 해당하고, 그 조례 본칙 조만 적은 문구는 버린다.
    '부칙 제K조제N항'처럼 항까지 적었으면 N이 H일 때만 그 날, 다르면 버리고, H를 모르면 cited(해당 여부 미확인)
    (삼척시 시세 감면 조례 2026-03-27 판: '다만, 제4조의 개정규정 및 부칙 제2조는 2026년 3월 31일부터' → 3월 31일.
    예산군 세입징수포상금 지급 조례 2022-11-30 판: '다만, 제18조제6호 … 출범하는 날부터'는 그 조례 것 → 본문 2022-12-31)."""
    out = []
    segs = _ordin_segments(addenda, nos, only_prom)
    own_ids = own(segs) if own else set()
    for idx, seg in enumerate(segs):
        is_own, prom = idx in own_ids, seg["prom"]
        lead = re.match(r"\s*[(<〈\[]([^()<>〈〉\[\]]{0,150})[)>〉\]]", seg["body"])
        first = re.search(r"제\s*1\s*조|이\s*(?:조례|규칙)\s*[은는]", seg["body"][:200])
        title = seg["body"][: first.start()] if first and first.start() <= 160 else ""  # 맨 글·「」 제목(나주 2185007, 강진 2168147)
        other_law = (bool(_ORDIN_OTHER_LAW.search(seg.get("raw", "") + " " + seg["head"] + " " + (lead.group(1) if lead else "") + " " + title))
                     or bool(seg["no"] and seg["no"] in (other or ())))  # 머리·제목 괄호에서만 본다(문장 속 '일괄'은 아님, 정선 2117581)
        via = _ordin_via(seg["body"], names)
        mine = []
        for sent in re.split(r"(?<=다)\.", seg["body"]):
            sent = _ordin_strip_titles(sent)
            known = {m.end(): m for m in _ORDIN_WHEN.finditer(sent)}
            prev = 0
            for f in _ORDIN_FROM.finditer(sent):
                m = known.get(f.end())
                est = now = False
                if m is None:
                    eff, start = None, f.start()
                elif m.group("y"):
                    eff, start = _ordin_ymd(m.group("y"), m.group("m"), m.group("d")), m.start()
                elif m.group("y2"):
                    eff, start = _ordin_ymd(m.group("y2"), m.group("m2"), m.group("d2")), m.start()
                elif m.group("n"):
                    eff, est, start = (_ordin_after(prom, int(m.group("n")), m.group("u")) if prom else None), True, m.start()
                else:
                    eff, now, start = prom, True, m.start()
                part = sent[prev:start]
                refs, adds = _ordin_refs(part)
                bare = _ORDIN_QUOTED.sub(" ", part)
                named, named_rng = _ordin_named(bare, names)
                proviso = bool(_ORDIN_PROVISO.match(part))
                if refs and not named and proviso and _ordin_foreign(bare, names):
                    prev = f.end()
                    continue  # 다른 조례·규칙의 조만 적은 단서(고성군 군세 감면 조례 2024-05-10 판 '다만, 고성군계획 조례 제55조제4항제2호 …')
                if refs and not named and not proviso and _ordin_foreign(bare, names, laws=True):
                    refs = []  # 본문 시행 문구 속 다른 법령 조('「지방자치법」 제5조에 따라 … 날부터')는 대상 조가 아님
                unsure = False
                if proviso and via is None:
                    bare_refs = set(_ordin_refs(bare)[0])
                    if named:
                        unsure = bool(bare_refs - set(named))  # 이름 뒤 사슬 밖의 조가 더 있으면 미확인으로도 둔다
                    else:
                        other = _ordin_other_refs(bare)
                        if other:
                            refs, unsure = [t for t in refs if t not in other], True  # 법령·다른 조례의 조는 대상이 아니고 단서 범위도 미확인
                annex = not refs and not adds and bool(_ORDIN_ANNEX.search(part)) and proviso
                ranges = _ordin_ranges(part)
                if via is not None:
                    K, H = via
                    hangs = _ordin_add_hangs(part, K)
                    item_via, cited = K in adds, False
                    if item_via and hangs and H not in hangs:
                        item_via, cited = False, H is None  # 다른 항(다른 조례)을 가리키거나, 이 조례가 몇 항인지 모름
                    if (refs or adds) and not item_via and not cited and not named:
                        prev = f.end()
                        continue  # 그 조례 자신의 조·다른 부칙 조
                    refs, adds = ([], []) if not named else (named, [])
                else:
                    item_via = False
                    cited = unsure or (not named and ((other_law and (bool(refs) or bool(adds))) or (bool(adds) and not refs)))
                plain = named or not (other_law or via is not None)
                mine.append(dict(head=seg["head"], no=seg["no"], prom=prom, own=is_own, effective=eff, estimated=est, now=now,
                                 unknown=eff is None, targets=(named or refs) if plain else [], cited=cited, via=item_via, named=bool(named),
                                 annex=annex and via is None, ranges=(named_rng if named else ranges) if plain else [], sentence=sent.strip()[:300]))
                prev = f.end()
        if via is not None and any(it["via"] for it in mine):
            mine = [it for it in mine if it["via"] or it["named"]]  # '부칙 제K조'의 시행일이 따로 있으면 본문 시행일은 이 조례에 안 맞음
        out += mine
    return out


def _ordin_pending_items(items, requested):
    """기준일 뒤에 시행되는 규정. 시행일을 못 읽은 문구(effective None)는 그 판 자신의 부칙(own)일 때만 넣는다."""
    out = []
    for it in items:
        if it["effective"] is None:
            if not it["own"]:
                continue
        elif it["effective"] <= requested:
            continue
        out.append(dict(amendment=it["head"], promulgated=it["prom"], effective=it["effective"], estimated=it["estimated"],
                        articles=[_jo_label(*t) for t in it["targets"]] or [_ORDIN_CITED_LABEL if it.get("cited") else "별표·별지·서식" if it.get("annex") else "조례 전체"],
                        _targets=it["targets"], _cited=it.get("cited", False), _changed=it.get("_changed"), _annex=it.get("annex", False),
                        _ranges=it.get("ranges", []), sentence=it["sentence"]))
    return out


def _ordin_pending(addenda, requested, nos=None, own=None):
    """부칙에서 기준일(requested) 뒤에 시행되는 규정. own = 조각 목록 → 판 자신의 부칙 조각 번호 집합(없으면 없음)."""
    return _ordin_pending_items(_ordin_items(addenda, nos, None, own), requested)


def _ordin_late_whole(items, requested):
    """판 자신의 부칙(own)이 조례 전체를 기준일 뒤에 시행하면 그 날(그 판을 건너뛸 근거), 아니면 None.
    자신의 부칙 문구가 하나라도 기준일까지 시행됐거나(공포한 날 포함) 시행일을 못 읽었으면 None(건너뛰지 않고 경고로 다룬다).
    2026-12-04 재리뷰: 장수군 군세 감면 조례 2023-12-01 판은 '공포한 날부터 시행. 단, "전라북도"를 … 하는 개정 규정은 2024년 1월 18일부터'."""
    own = [it for it in items if it["own"] and not it.get("annex")]
    if not own or any(it["effective"] is None or it["effective"] <= requested for it in own):
        return None
    whole = sorted(it["effective"] for it in own if not it["targets"])
    return whole[0] if whole else None


def _ordin_body(sel, refresh=False):
    """선택한 판의 본문 → (기본정보, [(조번호, 조 단위)], 부칙 전문, 호출 URL, 조 번호 어긋난 수).
    판 식별자가 어긋나거나 형식을 모르는 단위가 있으면 실패."""
    data, url = _get("lawService.do", dict(target="ordin", MST=sel["mst"]), TTL_FIXED_BODY, refresh, valid=_has_ordin_body)
    svc = _ordin_checked(data, _has_ordin_body, "자치법규 본문")["LawService"]
    basic = svc["자치법규기본정보"]
    expected = {"자치법규ID": sel["ordinId"], "자치법규일련번호": sel["mst"], "시행일자": sel.get("apiEfYd", sel["efYd"]), "공포일자": sel["pubDate"]}
    bad = [k for k, v in expected.items() if str(basic.get(k, "")) != str(v)]
    if bad:
        raise LookupError(f"본문의 {', '.join(bad)}가 선택한 판과 다름(일련번호 {sel['mst']}); 대체하지 않음")
    container = svc.get("조문")
    units = [u for u in _aslist(container.get("조") if isinstance(container, dict) else container)
             if not (isinstance(u, str) and not u.strip())]  # 조문이 빈 문자열인 판(금천구 866201 등) → 아래에서 '조문 없음'
    arts, mism = [], 0
    for u in units:
        flag = u.get("조문여부") if isinstance(u, dict) else None
        if flag in ("N", "전문"):
            head = _ordin_text(u.get("조내용"))
            if not (_ORDIN_HEADING.match(head) or (len(head) <= 20 and not _ORDIN_BODY_NO.match(head))):  # '제2장 감면'·'보 칙'
                raise LookupError(f"조문이 아닌 단위가 장·절 제목 형식이 아님(일련번호 {sel['mst']}): {head[:60]}")
            continue
        if flag not in ("Y", "조문"):
            raise LookupError(f"조문 단위 형식 미확인(일련번호 {sel['mst']}); 일부를 버리고 진행하지 않음")
        no, off = _ordin_unit_no(u)
        if no is None or no[0] < 1:
            raise LookupError(f"조문 번호 미확보(일련번호 {sel['mst']}): {str(u.get('조문번호'))[:40]}")
        mism += off
        arts.append((no, u))
    addenda = _ordin_text([x.get("부칙내용") if isinstance(x, dict) else x for x in _aslist(svc.get("부칙"))])
    return basic, arts, addenda, url, mism


def _ordin_read(sel, pool, nos, refresh=False):
    """판 본문과 부칙 문구(자기 부칙 표시), 자기 부칙 조각이 있는지."""
    basic, arts, addenda, url, mism = _ordin_body(sel, refresh)
    only = sel["pubDate"] if sel["change"] in ("제정", "전부개정") else None
    # 같은 날 공포된 판 수는 공포번호로 센다(송파구 구세 감면 조례 2011-12-30: 공포번호 '1118'·'1,118' 두 판이 같은 개정)
    same_pub = len({_ordin_pubno(v["pubNo"]) or v["mst"] for v in pool if v["ordinId"] == sel["ordinId"] and v["pubDate"] == sel["pubDate"]})
    own = lambda segs: _ordin_own(segs, sel, same_pub)
    segs = _ordin_segments(addenda, nos, only)
    own_ids = own(segs)
    other = {_ordin_pubno(v["pubNo"]) for v in pool if v["ordinId"] == sel["ordinId"] and _ORDIN_OTHER_LAW.search(str(v["change"]))}
    names = {_ordin_norm(v["name"]) for v in pool if v["ordinId"] == sel["ordinId"]} | {_ordin_norm(basic.get("자치법규명"))}
    return dict(sel=sel, basic=basic, arts=arts, addenda=addenda, url=url, mism=mism, items=_ordin_items(addenda, nos, only, own, other, names),
                own_found=bool(own_ids), expiries=_ordin_expiries([g for i, g in enumerate(segs) if i in own_ids]))


def _ordin_pred(v, pool):
    """같은 ID에서 공포일·일련번호가 바로 앞인 판(폐지 판 제외)."""
    c = [w for w in pool if w["ordinId"] == v["ordinId"] and w["mst"] != v["mst"] and w["change"] not in _ORDIN_REPEAL and w["pubDate"]
         and (w["pubDate"], w["mst"]) < (v["pubDate"], v["mst"])]
    return max(c, key=lambda w: (w["pubDate"], w["mst"]), default=None)


def _ordin_artkeys(arts):
    def key(t):
        t = re.sub(r"<img[^>]*>|https?://\S+|flSeq=\d+|alt=\"[^\"]*\"", "", t)  # 이미지 주소만 바뀐 조(세종 1759567 제7조)
        return re.sub(r"[\s·ㆍ・]", "", _ORDIN_ANNOT.sub("", t))
    return {no: key(_ordin_text(u.get("조내용"))) for no, u in arts}


def _ordin_changed(v, arts, pool, refresh=False):
    """판 v에서 실제로 바뀐 조(직전 판과 조내용 비교, 공백·<개정 …> 표시 무시, 추가·삭제 포함). 제정·전부개정은 모든 조.
    직전 판이 없거나 못 읽으면(네트워크 오류 포함) None. 일부개정인데 5조 이상이면서 60% 넘게 다르면 표기 차이일 수 있어 None.
    바뀐 조가 하나도 없으면 빈 집합(자기 부칙을 못 찾은 뒤 판 경고에서는 '안 바뀜'). 대상 조·미확인 문구를 믿을지 볼 때는 _ordin_trust가 비교 불가로 본다.
    2026-12-05 실측: 구리시 시세감면 조례 1924089 → 제4조만, 삼척시 시세 감면 조례 2117095 → 제8조만(둘 다 다른 조례의 일괄개정, 법제처 구분은 '일부개정')."""
    if v["change"] in ("제정", "전부개정"):
        return {no for no, _ in arts}
    p = _ordin_pred(v, pool)
    if p is None:
        return None
    try:
        a, b = _ordin_artkeys(arts), _ordin_artkeys(_ordin_body(p, refresh)[1])
    except (LookupError, RuntimeError, OSError):
        return None
    ch = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
    return None if len(ch) >= 5 and len(ch) > 0.6 * len(set(a) | set(b)) else ch


def _ordin_trust(items, changed, group):
    """group에 드는 문구 중 대상 조가 있는 것이 모두 changed(그 판에서 실제로 바뀐 조) 안에 들면 믿는다(True).
    하나라도 벗어나거나 changed를 모르면 그 문구들의 대상 조를 버리고 cited로 바꾼다. cited 문구에는 _changed를 달아
    요청한 조가 그 판에서 바뀐 조일 때만 관련으로 본다(_ordin_relevant)."""
    tg = [it for it in items if group(it) and it["targets"]]
    if changed is not None and not changed and any(group(it) and (it["targets"] or it["cited"]) for it in items):
        changed = None  # 단서가 있는데 직전 판과 본문이 같음: 데이터 이상일 수 있어 비교 불가
    bad = changed is None or any(t not in changed for it in tg for t in it["targets"])
    if not bad:
        for it in tg:
            it["targets"] = sorted(set(it["targets"]) | {c for c in changed for lo, hi in it.get("ranges", []) if lo <= c <= hi})
    for it in items:
        if group(it):
            if bad and it["targets"]:
                it["targets"], it["cited"] = [], True
            if it["cited"]:
                it["_changed"] = changed
    return not bad


def _ordin_relevant(it, target):
    """문구(또는 대기 규정)가 요청한 조(target, 목차면 None)에 관련되는지."""
    if target is None:
        return True
    if it.get("annex", it.get("_annex")):
        return False  # 별표·별지·서식만 적은 단서는 조 문언과 무관
    if it.get("cited", it.get("_cited")):
        ch = it.get("_changed")
        return ch is None or target in ch
    tg = it["targets"] if "targets" in it else it["_targets"]
    rg = it.get("ranges", it.get("_ranges")) or []
    return not tg or target in tg or any(lo <= target <= hi for lo, hi in rg)


def _ordin_expiries(segs):
    """조각들의 '…까지 효력을 가진다·적용한다·유효하다·시행한다'(유효기간·적용시한) → [dict(date, targets, sentence)].
    누적 부칙 전체에 쓰면 옛 시한이 남아 있어 현행 판도 대부분 '끝남'으로 보인다(현행 감면 조례 160판 중 66판) → 판 자신의 부칙에만 쓴다."""
    out = []
    for g in segs:
        for sent in re.split(r"(?<=다)\.", g["body"]):
            sent, prev = _ordin_strip_titles(sent), 0
            for m in _ORDIN_EXPIRE.finditer(sent):
                d = _ordin_ymd(*m.groups())
                refs, adds = _ordin_refs(sent[prev:m.start()])
                if d and not (adds and not refs):
                    out.append(dict(date=d, targets=refs, sentence=sent.strip()[:300]))
                prev = m.end()
    return out


def _ordin_pick(pool, requested, nos, refresh=False):
    """기준일 판. _ordin_select로 고른 뒤 그 판 자신의 부칙이 조례 전체를 기준일 뒤에 시행하면(법제처 시행일자가 공포일로 적힌 경우)
    그 판을 건너뛰고 다시 고른다(5번까지). → _ordin_read 결과 + same_day·skipped."""
    skipped = []
    while True:
        try:
            sel, same_day = _ordin_select([v for v in pool if v["mst"] not in {s["mst"] for s in skipped}], requested)
        except LookupError as e:
            if skipped:
                raise LookupError(f"{e}. 부칙상 기준일에 아직 시행 전이라 건너뛴 판: "
                                  + ", ".join(f"{s['mst']}(부칙 시행 {s['addendaEfYd']})" for s in skipped)) from None
            raise
        r = _ordin_read(sel, pool, nos, refresh)
        late = _ordin_late_whole(r["items"], requested)
        if late and len(skipped) < 5:
            skipped.append(dict(mst=sel["mst"], efYd=sel["efYd"], addendaEfYd=late, link=_ordin_link(sel["mst"]), _items=r["items"]))
            continue
        return dict(r, same_day=same_day, skipped=skipped)


def _ordin_redate(pool, requested, nos, refresh=False):
    """공포일 ≤ 기준일 < 법제처 시행일자(99991231 포함)인 판은 그 판 자신의 부칙을 읽는다(늦게 공포된 판부터).
    - 대상 조 없는 시행 문구 중 가장 이른 날(조례 전체 시행일)이 법제처 시행일자와 다르면 그 날을 efYd로 쓴다. 기준일까지면 그 판이 기준일 판이 된다
      (인천광역시 중구 구세 감면 조례 2023-12-26 판: 법제처 시행일자 2024-01-01, 부칙 '공포한 날부터 시행. 다만, 제4조 및 제6조의 개정규정은 2024년 1월 1일부터').
    - 단, 그 판 자신의 부칙에 이 조례의 어느 조인지 모르는 단서(cited)가 있고 본문 시행일이 법제처 시행일자보다 이르면 앞당기지 않는다.
      일괄개정조례 부칙은 이 조례를 고친 조가 단서 범위에 드는지 본문에 안 실린다. 법제처는 조례마다 시행일자를 따로 적는다
      (2026-12-05 6차 리뷰, 원문 대조 3건: 구리시 시세감면 조례 2024-05-03 판은 '29개 조례' 일괄개정조례 제6조로 고쳐져 단서 '제1조부터 제6조까지 … 2024년 5월 17일'에 들고
      법제처 시행일자 2024-05-17이 맞음. 부산진구 구세 감면 조례 2024-04-30 판은 일괄개정조례 제2조, 단서 '제2조의 개정규정은 2024년 5월 31일', 법제처 2024-05-31.
      경기도 도세 조례 2022-10-31 판은 일괄정비조례 제16조, 단서 '제16조의 개정규정은 2023년 1월 1일', 법제처 2023-01-01).
      이때 본문 시행일이 기준일까지면 그 판에서 바뀐 조에만 '본문 시행일부터 시행 중일 수 있음' 경고(early, main)를 준다.
    - 99991231인데 조례 전체 시행일을 못 읽으면 실패(2026-12-04 실측: 충청남도 도세 감면 조례 2007-03-30 판 1035998은 부칙이 비어 있음).
    - 여전히 기준일 뒤인데 대상 조가 있는 문구가 기준일까지 시행됐으면 early로 돌려준다
      (세종특별자치시 시세 감면 조례 2022-12-20 판: 시행일자 2023-01-01, '다만, 제3조 … 개정규정은 공포한 날부터 시행').
      자기 부칙을 못 찾은 판도 early(unknown)로 돌려준다(먼저 시행된 조가 있는지 확인 못 함).
    - 대상 조 문구가 있으면 그 판에서 실제로 바뀐 조와 맞는지 본다(_ordin_trust). 안 맞으면 cited로 바뀌어 조례 전체 시행일 계산에서 빠진다.
    그 뒤에 공포된 판이 기준일까지 시행됐으면 읽지 않는다(그 판 본문·부칙에 이 개정이 들어 있다).
    → (판 목록, 알림, early [dict(v, items, arts, url)], 읽은 판 [dict(v, items)])"""
    cand = lambda v: bool(v["pubDate"]) and v["pubDate"] <= requested < v["efYd"]
    out, notes, early, reads = [v for v in pool if not cand(v)], [], [], []
    for v in sorted((v for v in pool if cand(v)), key=lambda v: (v["pubDate"], v["mst"]), reverse=True):
        if any(w["ordinId"] == v["ordinId"] and w["efYd"] != "99991231" and v["pubDate"] < w["pubDate"] and w["efYd"] <= requested for w in out):
            out.append(v)
            continue
        r = _ordin_read(v, pool, nos, refresh)
        own = [it for it in r["items"] if it["own"]]
        changed = "미계산"
        if any(it["targets"] or it["cited"] for it in own) or not r["own_found"]:
            changed = _ordin_changed(v, r["arts"], pool, refresh)
            _ordin_trust(r["items"], changed, lambda it: it["own"])
            if changed is not None and not changed and any(it["targets"] or it["cited"] for it in own):
                changed = None
        whole = sorted(it["effective"] for it in own if not it["targets"] and not it["cited"] and not it.get("annex") and it["effective"])
        if v["efYd"] == "99991231" and not whole:
            raise LookupError(f"시행일자 미상(99991231) 판(일련번호 {v['mst']}, 공포 {v['pubDate']})의 시행일을 부칙에서 찾지 못해 판을 고르지 않음: {_ordin_link(v['mst'])}")
        nv = v
        amb = [it for it in own if it["cited"]]
        hold = bool(whole and amb and v["efYd"] != "99991231" and whole[0] < v["efYd"])
        if hold:
            notes.append(f"일련번호 {v['mst']}(공포 {v['pubDate']}) 판 부칙의 본문 시행일은 {whole[0]}이지만, 단서"
                         f"({', '.join(sorted({it['effective'] or '날짜 미상' for it in amb}))})가 이 조례의 어느 조인지 확인하지 못해(일괄개정조례 부칙일 수 있음) "
                         f"법제처 시행일자 {v['efYd']}를 따름")
        elif whole and whole[0] != v["efYd"]:
            nv = dict(v, efYd=whole[0], apiEfYd=v["efYd"])
            notes.append(f"일련번호 {v['mst']}(공포 {v['pubDate']})는 법제처 시행일자가 {v['efYd']}이지만 그 판 부칙 본문(단서 밖 조항)이 {whole[0]}부터 시행이라 그 날을 판 시행일로 봄"
                         + ("(단서 조항은 따로 경고)" if any(_ORDIN_PROVISO.match(it["sentence"]) for it in own) else ""))
        out.append(nv)
        reads.append(dict(v=nv, items=r["items"]))
        if nv["efYd"] > requested:
            hits = [it for it in own if (it["targets"] or it["cited"]) and it["effective"] and it["effective"] <= requested]
            if hold and whole[0] <= requested:
                hits += [dict(it, cited=True, main=True, _changed=changed) for it in own
                         if not it["targets"] and not it["cited"] and not it.get("annex") and it["effective"] and it["effective"] <= requested]
            if hits or not r["own_found"]:
                early.append(dict(v=nv, items=hits, arts=r["arts"], url=r["url"], unknown=not r["own_found"], changed=changed))
    return out, notes, early, reads


def ordin_article(name, jo=None, efYd=None, ordinId=None, refresh=False):
    """조례·규칙의 기준일 판 조문. jo를 생략하면 그 판의 목차(조 번호·제목)만 준다. efYd를 생략하면 오늘.
    같은 이름 조례가 둘 이상 시행 중이면 ordinId로 고른다(ordin_versions의 ids·others에 있는 ID)."""
    requested = _efyd(efYd) if efYd not in (None, "") else _today()
    datetime.strptime(requested, "%Y%m%d")
    want = _jo(jo) if jo not in (None, "") else None
    groups, matched, _ = _ordin_groups(name, refresh)
    if ordinId not in (None, ""):
        oid = str(ordinId).strip()
        if oid not in groups:
            raise LookupError(f"'{name}' 검색 결과에 ordinId {oid} 없음. 있는 ID: {', '.join(list(groups)[:20])}")
        pool = groups[oid]
    else:
        pool = [v for k in matched for v in groups[k]]
    nos = {_ordin_pubno(v["pubNo"]): v["pubDate"] for v in pool if _ordin_pubno(v["pubNo"])}
    pool, efyd_notes, early, reads = _ordin_redate(pool, requested, nos, refresh)
    try:
        r = _ordin_pick(pool, requested, nos, refresh)
    except LookupError as e:
        msg = str(e)
        others = [k for k in groups if k not in matched] if ordinId in (None, "") else []
        if others and "이전에 시행된 판 없음" in msg:
            msg += ". 같이 검색된 이름·ID가 다른 조례: " + "; ".join(
                f"'{s['names'][-1]}'(ordinId {s['ordinId']}, {s['first_efYd']}~{s['last_efYd']} {s['last_change']})"
                for s in (_ordin_summary(k, groups[k]) for k in others[:5])) + ". 옛 조례면 그 이름이나 ordinId로 다시 조회"
        raise LookupError(msg) from None
    sel, basic, arts, addenda, url, skipped = r["sel"], r["basic"], r["arts"], r["addenda"], r["url"], r["skipped"]
    if not arts:
        raise LookupError(f"{basic.get('자치법규명')} {sel['efYd']} 시행판: 법제처 본문의 조문 필드가 비어 있음(첨부파일로만 올라온 옛 판일 수 있음). "
                          f"법제처 화면에서 확인: {_ordin_link(sel['mst'])}")
    warnings = list(efyd_notes)
    if not r["own_found"]:
        warnings.append(f"법제처 본문의 부칙에서 이 판(공포 {sel['pubDate']}, 제{sel['pubNo']}호) 자신의 부칙을 찾지 못함(부칙 누락·머리 형식 미확인). "
                        "이 판의 시행일 단서를 확인하지 못했으니 link의 법제처 화면에서 부칙 확인")
    for s in skipped:
        warnings.append(f"일련번호 {s['mst']} 판은 법제처 시행일자가 {s['efYd']}이지만 그 판 부칙상 조례 전체가 {s['addendaEfYd']}부터 시행이라 건너뛰고 그 전 판을 골랐음")
    if r["mism"]:
        warnings.append(f"원천 조문번호 필드와 본문 머리 번호가 다른 조 {r['mism']}개: 본문 머리('제N조') 번호로 찾음")
    counts = {}
    for no, _ in arts:
        counts[no] = counts.get(no, 0) + 1
    dup = [_jo_label(*k) for k, c in counts.items() if c > 1]
    if dup:
        warnings.append("원천 본문에 같은 조 번호가 여러 번 나옴: " + ", ".join(dup) + ". 해당 조는 모두 반환")
    # 대기 중인 대상 조 문구는 그 문구를 낸 판에서 실제로 바뀐 조와 맞는지 본다(자기 부칙: 이 판, 옛 부칙: 그날 공포된 판, 3개까지)
    raw = [it for it in r["items"] if (it["effective"] is None and it["own"]) or (it["effective"] and it["effective"] > requested)]
    sel_changed = "미계산"
    if any(it["own"] and (it["targets"] or it["cited"]) for it in raw) or any(x["targets"] and x["date"] < requested for x in r["expiries"]):
        sel_changed = _ordin_changed(sel, arts, pool, refresh)
        if sel_changed is not None and not sel_changed:
            sel_changed = None
        sel_trusted = _ordin_trust(r["items"], sel_changed, lambda it: it["own"])
        for x in r["expiries"]:
            if x["targets"] and (not sel_trusted or sel_changed is None or any(t not in sel_changed for t in x["targets"])):
                x["targets"], x["cited"], x["_changed"] = [], True, sel_changed
    for i, h in enumerate(sorted({it["head"] for it in raw if not it["own"] and it["targets"]})):
        its = [it for it in r["items"] if it["head"] == h and not it["own"]]
        x = next((v for v in pool if v["ordinId"] == sel["ordinId"] and v["pubDate"] == its[0]["prom"]
                  and (not its[0]["no"] or _ordin_pubno(v["pubNo"]) == its[0]["no"])), None) if i < 3 else None
        changed = None
        if x is not None:
            try:
                changed = _ordin_changed(x, _ordin_body(x, refresh)[1], pool, refresh)
            except (LookupError, RuntimeError, OSError):
                changed = None
        _ordin_trust(r["items"], changed, lambda it, h=h: it["head"] == h and not it["own"])
    pending = _ordin_pending_items(r["items"], requested)
    note = (f"시행 {sel['efYd']} 판(일련번호 {sel['mst']}, {sel['change']}); 요청 기준일 {requested}. 부칙의 시행일 문구(날짜·공포 후 N개월·공포한 날)로 "
            "늦게 시행되는 규정을 찾아 경고한다. 적용례·경과조치는 판단하지 않는다. addenda는 이 판까지의 부칙이라, 뒤 판 부칙이 기준일 전 성립분에 소급 적용하는지는 ordin_versions로 다음 판을 찾아 ordin_article(efYd=그 판 시행일)의 addenda로 확인")
    if r["same_day"] > 1:
        note += f"; 같은 시행일 {r['same_day']}판 중 공포일·일련번호 최신 선택"
    out = dict(name=name, ordinName=basic.get("자치법규명"), org=basic.get("지자체기관명"), ordinId=sel["ordinId"],
               mst=sel["mst"], efYd=sel["efYd"], requestedDate=requested, pubDate=basic.get("공포일자"),
               pubNo=basic.get("공포번호"), change=sel["change"], version=note, retrieval_view="ordinance_version_body",
               source_metadata_matched=True, in_force_text_verified=True, legal_application_verified=False,
               history_coverage_verified=False, successor_followed=False, link=_ordin_link(sel["mst"]), source=url)
    if skipped:
        out["skipped_versions"] = [{k: v for k, v in s.items() if not k.startswith("_")} for s in skipped]
    # 건너뛴 판의 부칙에, 고른 판 뒤에 공포돼 기준일까지 시행된 다른 개정이 있으면 고른 판 문언에 빠져 있다(법제처 연혁 누락).
    # 2026-12-04 실측: 송파구 구세 감면 조례 2011-12-31 → 2011-01-01 판, 건너뛴 2011-12-30 판 부칙에 2011.12.12 개정(공포한 날 시행)이 있는데 그 판은 연혁에 없음.
    gap_early = False
    # 뒤 판(건너뛴 판·바로잡기에서 읽은 판·고른 판 바로 다음 판)의 누적 부칙에, 고른 판 뒤에 공포되고 기준일까지 시행된 개정이 있는데
    # 그날 공포된 판이 연혁에 없으면 연혁 누락(성주군 군세 감면 조례: 부칙 '제2502호, 2023. 12. 11.'(공포한 날 시행) 판이 법제처 연혁에 없음)
    same = [v for v in pool if v["ordinId"] == sel["ordinId"]]
    listed = {v["pubDate"] for v in same}
    later = [s["_items"] for s in skipped] + [x["items"] for x in reads if x["v"]["ordinId"] == sel["ordinId"] and x["v"]["pubDate"] > sel["pubDate"]]
    seen = {s["mst"] for s in skipped} | {x["v"]["mst"] for x in reads}
    nxt = min((v for v in same if v["pubDate"] and v["pubDate"] > sel["pubDate"] and v["change"] not in _ORDIN_REPEAL), key=lambda v: (v["pubDate"], v["mst"]), default=None)
    if nxt is not None and nxt["mst"] not in seen:
        try:
            later.append(_ordin_read(nxt, pool, nos, refresh)["items"])
        except (LookupError, RuntimeError, OSError) as e:
            gap_early = True
            warnings.append(f"연혁 누락 확인용으로 다음 판(일련번호 {nxt['mst']}, 공포 {nxt['pubDate']}) 부칙을 읽지 못함: {str(e)[:120]}")
    gap = sorted({it["head"] for items in later for it in items if not it["own"] and it["prom"] and it["prom"] > sel["pubDate"] and it["prom"] not in listed
                  and it["effective"] and sel["efYd"] < it["effective"] <= requested})
    if sel["pubDate"] and sel["pubDate"] > requested:
        gap_early = True
        warnings.append(f"이 판은 기준일 뒤({sel['pubDate']})에 공포돼 {sel['efYd']}부터로 소급 시행됨. 기준일 당시 공포돼 있던 문언은 앞 판이니 소급 적용 여부를 확인")
    hit = pending
    target = None
    if want is None:
        out.update(jo=None, article_count=len(arts), toc=[dict(label=_jo_label(*no), title=u.get("조제목")) for no, u in arts])
    else:
        target = (int(want[:4]), int(want[4:]))
        hits = [u for no, u in arts if no == target]
        if not hits:
            raise LookupError(f"{basic.get('자치법규명')} {sel['efYd']} 시행판에 {_jo_label(*target)} 없음(조 {len(arts)}개). jo 없이 불러 목차 확인")
        out.update(jo=_jo_label(*target), articles=[dict(label=_jo_label(*target), title=u.get("조제목"), text=_ordin_text(u.get("조내용")),
                                                        image_links=_image_links(u), image_visual_check_performed=False) for u in hits])
        hit = [p for p in pending if _ordin_relevant(p, target)]
    for p in hit:
        when = p["effective"] or "날짜 계산 불가"
        warnings.append(f"부칙({p['amendment'] or '머리 없음'})에서 {', '.join(p['articles'])} 규정은 {when}부터 시행{'(공포일로 계산한 추정)' if p['estimated'] else ''}. "
                        f"기준일 {requested}에는 이 판 문언이 아직 시행 전일 수 있음: \"{p['sentence'][:160]}\"")
    for e in early:
        v = e["v"]
        if v["ordinId"] != sel["ordinId"] or v["pubDate"] <= sel["pubDate"]:
            continue
        rel = [it for it in e["items"] if _ordin_relevant(it, target)]
        unk = e["unknown"] and (target is None or e["changed"] in (None, "미계산") or target in e["changed"])
        if unk:
            warnings.append(f"뒤에 공포된 판(일련번호 {v['mst']}, 공포 {v['pubDate']}, 법제처 시행일자 {v.get('apiEfYd', v['efYd'])})의 자기 부칙을 법제처 본문에서 찾지 못해 "
                            f"기준일 {requested}까지 먼저 시행된 규정이 있는지 확인하지 못함. link의 법제처 화면에서 그 판 부칙 확인")
        for it in rel:
            if it.get("main"):
                warnings.append(f"뒤에 공포된 판(일련번호 {v['mst']}, 공포 {v['pubDate']}, 법제처 시행일자 {v['efYd']})의 부칙 본문 시행일은 {it['effective']}. "
                                f"단서가 이 조례에 해당하지 않으면 그 판에서 바뀐 이 조는 기준일 {requested}에 이미 뒤에 공포된 판 문언(later_article)으로 시행 중: \"{it['sentence'][:160]}\"")
                continue
            warnings.append(f"뒤에 공포된 판(일련번호 {v['mst']}, 공포 {v['pubDate']}, 법제처 시행일자 {v.get('apiEfYd', v['efYd'])})의 부칙상 "
                            f"{', '.join(_jo_label(*t) for t in it['targets']) or _ORDIN_CITED_LABEL} 규정은 {it['effective']}부터 시행돼 기준일 {requested}에 이미 시행 중. "
                            f"이 판 문언과 다를 수 있음: \"{it['sentence'][:160]}\"")
        if rel or unk:
            gap_early = True
            if want is not None and "later_article" not in out:
                lhits = [u for no, u in e["arts"] if no == target]
                out["later_article"] = dict(efYd=v.get("apiEfYd", v["efYd"]), mst=v["mst"], pubDate=v["pubDate"], link=_ordin_link(v["mst"]), source=e["url"],
                                            text=_ordin_text(lhits[0].get("조내용")) if lhits else None,
                                            note=("부칙상 기준일까지 먼저 시행된 뒤에 공포된 판의 같은 조. 부칙에 적힌 항·호 단위로 이 판 문언과 합쳐 읽을 것"
                                                  if rel and all(it["targets"] for it in rel) else
                                                  "뒤에 공포된 판의 같은 조(그 판에서 바뀐 조). 그 판 부칙의 어느 시행일이 이 조에 해당하는지 확인하지 못했으니 법제처 화면에서 확인")
                                                 + ("" if lhits else ". 뒤에 공포된 판에 이 조가 없음(삭제·이동일 수 있음)"))
    for x in r["expiries"]:
        if x["date"] < requested and _ordin_relevant(x, target):
            gap_early = True
            warnings.append(f"이 판 부칙상 {', '.join(_jo_label(*t) for t in x['targets']) or (_ORDIN_CITED_LABEL if x.get('cited') else '조례 전체')} 규정은 {x['date']}까지 효력(적용): "
                            f"기준일 {requested}에는 효력이 끝났을 수 있음: \"{x['sentence'][:160]}\"")
    if gap:
        warnings.append(f"뒤에 공포된 판의 누적 부칙에 기준일까지 시행된 다른 개정({'; '.join(gap)})이 있는데 고른 {sel['efYd']} 판 문언에는 들어 있지 않음"
                        "(법제처 연혁에 그 판이 빠졌을 수 있음). link의 법제처 화면 연혁에서 확인")
    if hit or not r["own_found"] or gap or gap_early:
        out["in_force_text_verified"] = False
    if hit and want is not None:
        proms = sorted(p["promulgated"] for p in hit if p["promulgated"])
        if proms:
            before = (datetime.strptime(proms[0], "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
            try:
                pr = _ordin_pick([v for v in pool if v["ordinId"] == sel["ordinId"]], before, nos, refresh)
                phits = [u for no, u in pr["arts"] if no == target]
                pnote = f"늦게 시행되는 개정({proms[0]} 공포) 전 판의 같은 조" + ("" if phits else ". 이 판에는 이 조가 없음(신설 조문일 수 있음)")
                if pr["skipped"]:
                    pnote += ". 부칙상 시행 전이라 건너뛴 판: " + ", ".join(s["mst"] for s in pr["skipped"])
                out["prior_article"] = dict(efYd=pr["sel"]["efYd"], mst=pr["sel"]["mst"], link=_ordin_link(pr["sel"]["mst"]), source=pr["url"],
                                            text=_ordin_text(phits[0].get("조내용")) if phits else None, note=pnote)
            except (LookupError, RuntimeError, OSError) as e:
                out["prior_article"] = dict(text=None, note=f"개정 전 판을 못 열었음: {e}")
        if (out.get("prior_article") or {}).get("text") and all(p["_cited"] for p in hit):
            warnings.append("부칙 단서가 이 조례의 어느 조인지 확인하지 못해 기준일 문언이 개정 전 판(prior_article)인지 이 판인지 정하지 못함. "
                            "단서의 조·항 번호는 다른 조례(일괄개정조례)의 것일 수 있으니 link의 법제처 화면에서 확인")
        elif (out.get("prior_article") or {}).get("text"):
            warnings.append("기준일에 시행 중인 문언은 개정 전 판(prior_article)과 이 판을 부칙에 적힌 항·호 단위로 합쳐 읽어야 함")
        elif str((out.get("prior_article") or {}).get("note", "")).startswith("개정 전 판을 못 열었음"):
            warnings.append("개정 전 문언을 자동으로 받지 못했음(개정 전 판을 법제처에서 읽지 못함, prior_article.note 참고). link의 법제처 화면 연혁에서 확인")
        else:
            warnings.append("개정 전 문언을 자동으로 받지 못했음(늦게 시행되는 개정의 공포일을 모르거나 그 전 판이 없음). link의 법제처 화면 연혁에서 확인")
    out["pending_provisions"] = [{k: v for k, v in p.items() if not k.startswith("_")} for p in pending]
    cut = len(addenda) > _ORDIN_ADDENDA_MAX
    out["addenda"] = dict(text=addenda[-_ORDIN_ADDENDA_MAX:] if cut else addenda, chars=len(addenda), truncated=cut,
                          note=f"이 판 본문에 실린 부칙(마지막 전부개정 이후 누적). {_ORDIN_ADDENDA_MAX:,}자를 넘으면 앞쪽 옛 부칙을 자르고 "
                               "뒤쪽(이 판 자신의 부칙 포함)을 남김. 잘렸으면 link에서 전문 확인")
    if warnings:
        out["warnings"] = warnings
    return _front(out, "warnings", "in_force_text_verified")


def _catch(fn, *a, **k):
    try:
        fn(*a, **k)
    except Exception as e:  # noqa: BLE001 단위검사용
        return str(e)
    return ""


def _ordin_unit_select():
    V = lambda mst, oid, ef, ch, pub=None: dict(mst=mst, ordinId=oid, name="가 조례", org="가시", kind="", efYd=ef, pubDate=pub or ef, pubNo="1", change=ch)
    vs = [V("1", "A", "20100101", "제정"), V("2", "A", "20200101", "일부개정"), V("3", "A", "20260701", "폐지"), V("4", "B", "20260701", "제정")]
    same = [V("5", "C", "20200101", "일부개정", "20191231"), V("6", "C", "20200101", "일부개정", "20200101")]
    ghost = [V("7", "D", "20060405", "제정"), V("8", "E", "20070103", "제정")]
    return (_ordin_select(vs, "20200601")[0]["mst"] == "2" and _ordin_select(vs, "20200101")[0]["mst"] == "2"
            and _raises(_ordin_select, vs[:3], "20261201") and _raises(_ordin_select, vs, "20000101")
            and _ordin_select(vs, "20260630")[0]["mst"] == "2" and _ordin_select(vs, "20261201")[0]["mst"] == "4"
            and _ordin_select(same, "20200601") == (same[1], 2)
            and _raises(_ordin_select, [V("9", "F", "20100101", "제정"), V("10", "F", "20260701", "일괄폐지")], "20261201")
            and "폐지 전 판이 없음" in _catch(_ordin_select, [V("11", "G", "20120101", "폐지")], "20120101")
            and "ordinId" in _catch(_ordin_select, ghost, "20200101")
            and "의미를 확인하지 못해" in _catch(_ordin_select, [V("12", "H", "20100101", "폐지제정")], "20200101"))


def _ordin_unit_pending():
    seoul = ("부칙 <제7338호,2019.9.26.>제1조(시행일) 이 조례는 공포한 날부터 시행한다. 부칙 <제7609호,2020.7.16>제1조(시행일) 이 조례는 공포한 날부터 시행한다. "
             "다만, 제5조제1항, 제9조제1항 및 제2항, 제10조의 개정규정은 2021년 1월 1일부터 시행한다.제2조(적용례) 이 조례는 시행 후 납세의무가 성립하는 분부터 적용한다.")
    rel = "부칙 <2020. 3. 10.> 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 다만, 제3조의2의 개정규정은 공포 후 6개월이 경과한 날부터 시행한다."
    paren = "부칙 (2019.05.17 조례 제3910호) 제1조(시행일) 이 조례는 2019년 7월 1일부터 시행한다.제2조(일반적 경과조치) 종전의 규정에 따른다."
    hyphen = "부칙 <2018-04-23 조례 제5961호> 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 다만, 제7조는 공포 후 3개월이 지난 날부터 시행한다."
    multi = "부칙 <2020.3.1> 제1조(시행일) 제5조는 2021년 1월 1일부터 시행하고, 제7조는 2022. 1. 1.부터 시행한다."
    first = ("부칙 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 다만, 제10조의 개정규정은 2027년 1월 1일부터 시행한다. "
             "부칙 <제100호,2026.3.1.> 제1조(시행일) 이 조례는 공포한 날부터 시행한다.")
    after = "부칙 <2020.1.10> 이 조례는 공포한 날부터 3개월이 경과한 날부터 시행한다."
    P = _ordin_pending
    s, r, pa, hy = P(seoul, "20201001"), P(rel, "20200501"), P(paren, "20190601"), P(hyphen, "20180501")
    return (len(s) == 1 and s[0]["effective"] == "20210101" and s[0]["articles"] == ["제5조", "제9조", "제10조"] and s[0]["promulgated"] == "20200716"
            and P(seoul, "20210101") == [] and len(r) == 1 and r[0]["effective"] == "20200911" and r[0]["estimated"]
            and r[0]["articles"] == ["제3조의2"] and len(P(rel, "20200910")) == 1 and P(rel, "20200911") == []
            and len(pa) == 1 and pa[0]["articles"] == ["조례 전체"] and pa[0]["effective"] == "20190701" and pa[0]["promulgated"] == "20190517"
            and len(hy) == 1 and hy[0]["effective"] == "20180724" and hy[0]["articles"] == ["제7조"]
            and [(p["effective"], p["articles"]) for p in P(multi, "20210601")] == [("20220101", ["제7조"])]
            and [(p["effective"], p["articles"]) for p in P(multi, "20201001")] == [("20210101", ["제5조"]), ("20220101", ["제7조"])]
            and [(p["effective"], p["articles"]) for p in P(first, "20260601")] == [("20270101", ["제10조"])]
            and [(p["effective"], p["articles"], p["estimated"]) for p in P(after, "20200201")] == [("20200411", ["조례 전체"], True)]
            and _ordin_unit_pending_more())


def _ordin_unit_pending_more():
    P = _ordin_pending
    full = "부칙 〈2017ㆍ3ㆍ15 조례 제1234호〉 이 조례는 2017년 7월 1일부터 시행한다."
    sq = "부 칙 [1999-06-23] 이 조례는 공포한 날부터 시행한다. 다만, 제3조는 공포 후 3개월이 경과한 날부터 시행한다."
    num = "부칙 <조례 제1557호> 이 조례는 공포한 날로부터 시행한다. 다만, 제4조는 공포일부터 1년이 지난 날부터 시행한다."
    open_ = "부칙 <2026. 4. 3. 조례 제2097호 이 조례는 2026년 7월 1일부터 시행한다."
    unk = "부칙 <2020.1.1> 이 조례는 공포하는 날부터 시행한다. 다만, 제2조는 「지방세특례제한법 시행령」 부칙에서 정하는 날부터 시행한다."
    typo = "부칙 <2026ㆍ4ㆍ17 조례 제2957호> 이 조례는 공포한 날부터 시행한다."
    sj = "부칙 <조례 제2502호, 2023. 12. 11.> 이 조례는 공포한 날부터 시행한다. 부칙 <2024.5.16. 조례 제2522호> 이 조례는 2024년 5월 17일부터 시행한다."
    first = "부칙 제1조(시행일) 이 조례는 공포 후 6개월이 경과한 날부터 시행한다."
    titled = "부칙 (국가유산 체제 전환에 따른 일괄개정조례) <제1536호, 2024.8.14.> 이 조례는 공포 후 6월이 경과한 날부터 시행한다."
    cite = "부칙 <제100호, 2020.1.1> 이 조례는 공포한 날부터 시행한다. 종전의 부칙(2019.5.17.) 제2조에 따른 감면은 2021년 1월 1일부터 시행한다."
    bad = "부칙 <2019.2.30> 이 조례는 공포 후 3개월이 경과한 날부터 시행한다."
    until = "부칙 <2002.12.31> 이 조례는 공포한 날로부터 2003년 12월 31일까지 시행한다."
    ref = "부칙 <2020.1.1> 이 조례는 공포한 날부터 시행한다. 다만, 제5조(공연장에 대한 감면)의 개정규정은 2021년 1월 1일부터 시행한다."
    own2020 = lambda segs: {i for i, g in enumerate(segs) if g["prom"] == "20200101"}
    f = P(full, "20170401")
    return (len(f) == 1 and f[0]["promulgated"] == "20170315" and f[0]["effective"] == "20170701" and f[0]["articles"] == ["조례 전체"]
            and [(p["effective"], p["articles"]) for p in P(sq, "19990701")] == [("19990924", ["제3조"])]
            and [(p["effective"], p["articles"]) for p in P(num, "20200601", {"1557": "20200301"})] == [("20210302", ["제4조"])]
            and P(num, "20200601") == []
            and [(p["promulgated"], p["effective"]) for p in P(open_, "20260501")] == [("20260403", "20260701")]
            and [(p["effective"], p["articles"]) for p in P(unk, "20200601", None, own2020)] == [(None, ["제2조"])]
            and P(unk, "20200601") == [] and [p["effective"] for p in P(unk, "20191231")] == ["20200101"]
            and [it["prom"] for it in _ordin_items(typo, {"2957": "20250417"})] == ["20250417"]
            and [(it["effective"], it["estimated"]) for it in _ordin_items(first, None, "20200110")] == [("20200711", True)]
            and [it["effective"] for it in _ordin_items(first)] == [None]
            and [(s["no"], s["prom"]) for s in _ordin_segments(titled)] == [("1536", "20240814")]
            and [p["effective"] for p in P(titled, "20240901")] == ["20250215"]
            and len(_ordin_segments(cite)) == 1 and [p["articles"] for p in P(cite, "20200601")] == [["제2조"]]
            and [(it["prom"], it["effective"]) for it in _ordin_items(bad)] == [(None, None)]
            and [(it["effective"], it["now"]) for it in _ordin_items(until)] == [("20021231", True)]
            and [p["articles"] for p in P(ref, "20200601")] == [["제5조"]]
            and [(s["no"], s["prom"]) for s in _ordin_segments("부칙 <제1,118호, 2011.12.30> 이 조례는 2012년 1월 1일부터 시행한다.")] == [("1118", "20111230")]
            and [p["articles"] for p in P("부칙 <2001.5.1> 이 조례는 공포한 날부터 시행한다. 다만, 이 조례 제9장 보칙 제31조(감면신청 등) 제1항 단서 개정규정은 "
                                          "2002년 1월 1일부터 시행한다.", "20010601")] == [["제31조"]]
            and [(it["effective"], it["targets"], it["cited"]) for it in _ordin_items("부칙 <제3163호, 2023.12.21> (○○ 조례 등 일괄정비조례) 이 조례는 2024년 1월 18일부터 시행한다. "
                                                                          "다만, 제11조(완주군 공인 조례) 는 공포한 날부터 시행한다.")] == [("20240118", [], False), ("20231221", [], True)]
            and _ordin_own(_ordin_segments(sj, {"2502": "20240516"}), dict(pubNo="2502", pubDate="20240516"), 1) == {1}
            and [g["prom"] for g in _ordin_segments(sj, {"2502": "20240516"})] == ["20231211", "20240516"]
            and [(it["effective"], it["targets"]) for it in _ordin_items("부 칙 (개정 2009.12.17 조례 제474호) 제1조【시행일】 이 조례는 2010년 1월 1일부터 시행한다.")] == [("20100101", [])]
            and _ordin_refs("다만, 제1조부터 제3조까지의 개정규정 및 제7조(문화재 용어 정비에 관한 사항에 한정한다)·제8조의 개정규정은") == ([(1, 0), (2, 0), (3, 0), (7, 0), (8, 0)], [])
            and _ordin_refs("다만, 제4조의 개정규정 및 부칙 제2조는") == ([(4, 0)], [2])
            and [(it["effective"], it["targets"], it["cited"]) for it in _ordin_items(
                "부칙 <조례 제1775호, 2026. 3. 27.> (삼척시 행정기구 및 정원 조례 일부개정조례) 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 다만, 제4조의 개정규정 및 부칙 제2조는 "
                "2026년 3월 31일부터 시행하고, 제17조제3호다목의 개정규정은 2026년 7월 1일부터 시행한다.제2조(다른 조례의 개정) ①<생략>② 삼척시 시세 감면 조례 일부를 다음과 같이 개정한다.",
                names={"삼척시시세감면조례"})] == [("20260331", [], False)]
            and [(it["effective"], it["targets"]) for it in _ordin_items(
                "부칙 <제2795호, 2022.11.30.> 제1조(시행일) 이 조례는 2022년 12월 31일부터 시행한다. 다만, 제18조제6호의 개정규정은 조합이 출범하는 날부터 시행한다."
                "제2조(다른 조례의 개정) ① (생략) ② 「예산군 세입징수포상금 지급 조례」 일부를 다음과 같이 개정한다.", names={"예산군세입징수포상금지급조례"})] == [("20221231", [])]
            and _ordin_via("(○○ 조례 일부개정조례) 제2조(다른 조례의 개정) ① 「갑 조례」 일부를 다음과 같이 개정한다. &#x2461; 「삼척시 시세 감면 조례」 일부를 다음과 같이 개정한다.",
                           {"삼척시시세감면조례"}) == (2, 2)
            and [(it["effective"], it["cited"]) for it in _ordin_items(
                "부칙 <제1호, 2026. 3. 27.> (○○ 조례 일부개정조례) 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 다만, 부칙 제2조제1항은 2026년 7월 1일부터 시행한다."
                "제2조(다른 조례의 개정) ① 갑 조례 일부를 다음과 같이 개정한다. ② 삼척시 시세 감면 조례 일부를 다음과 같이 개정한다.", names={"삼척시시세감면조례"})] == [("20260327", False)]
            and [(it["effective"], it["cited"]) for it in _ordin_items(
                "부칙 <제1호, 2026. 3. 27.> (○○ 조례 일부개정조례) 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 다만, 부칙 제2조제2항은 2026년 7월 1일부터 시행한다."
                "제2조(다른 조례의 개정) ① 갑 조례 일부를 다음과 같이 개정한다. ② 삼척시 시세 감면 조례 일부를 다음과 같이 개정한다.", names={"삼척시시세감면조례"})] == [("20260701", False)]
            and [(it["effective"], it["targets"]) for it in _ordin_items("부칙 <2009.01.02 조례 제1823호> 제1조 [시행일] 이 조례는 공포한 날부터 시행한다.")] == [("20090102", [])]
            and [(it["effective"], it["targets"]) for it in _ordin_items("부칙 <2009.01.02 조례 제1823호> 제1조〔시행일〕 이 조례는 2010년 1월 1일부터 시행한다.")] == [("20100101", [])]
            and [(it["effective"], it["annex"]) for it in _ordin_items("부칙 <2021.8.30.> 이 규칙은 2022년 2월 3일부터 시행한다. 다만, 별지 제9호서식(갑)의 개정규정은 공포한 날부터 시행한다.")] == [("20220203", False), ("20210830", True)]
            and [it["effective"] for it in _ordin_items("부칙 <2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 고성군계획 조례 제55조제4항제2호 개정규정은 2024년 9월 15일부터 시행한다.")] == ["20240501"]
            and [it["effective"] for it in _ordin_items("부칙 <2024.5.10.> 이 조례는 2024년 5월 17일부터 시행한다. 다만, 고성군계획 조례 제55조제4항제2호 개정규정 중 “「근현대문화유산의 보존 및 활용에 관한 법률」 제2조제2호에 따른 등록문화유산” 부분은 2024년 9월 15일부터 시행한다.")] == ["20240517"]
            and [(it["effective"], it["targets"]) for it in _ordin_items("부칙 <2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 「가나시 시세 감면 조례」 제4조의 개정규정은 2024년 9월 15일부터 시행한다.",
                                                                     names={"가나시시세감면조례"})] == [("20240501", []), ("20240915", [(4, 0)])]
            and [(it["effective"], it["targets"], it["cited"]) for it in _ordin_items("부 칙 <조례 제1610호, 2024. 5. 17.>(○○ 조례 등 10개 조례 일부개정조례) 이 조례는 2024년 5월 17일부터 시행한다. "
                "다만, 「서울특별시 종로구 구세 감면 조례」 제3조제1항의 개정 규정은 「○○ 조례」가 최초 시행된 날부터 시행한다.", names={"서울특별시종로구구세감면조례"})] == [("20240517", [], False), (None, [(3, 0)], False)]
            and [(it["effective"], it["targets"], it["cited"]) for it in _ordin_items("부칙 <제100호, 2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 「지방세특례제한법」 제92조의2에 따른 감면의 개정규정은 2025년 1월 1일부터 시행한다.")] == [("20240501", [], False), ("20250101", [], True)]
            and [(it["targets"], it["cited"]) for it in _ordin_items("부칙 <제100호, 2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 「지방세법」 제7조에 따른 제5조의 개정규정은 2025년 1월 1일부터 시행한다.")][1] == ([(5, 0)], True)
            and [(it["targets"], it["ranges"], it["cited"]) for it in _ordin_items("부 칙 (○○시 조례 일괄개정조례) <제100호, 2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 「가나시 시세 감면 조례」 제4조 및 제5조, 같은 조례 제7조부터 제9조까지의 개정규정은 2024년 9월 15일부터 시행한다.",
                                                                     names={"가나시시세감면조례"})][1] == ([(4, 0), (5, 0), (7, 0), (8, 0), (9, 0)], [((7, 0), (9, 0))], False)
            and [it["targets"] for it in _ordin_items("부 칙 (○○시 조례 일괄개정조례) <제100호, 2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 「나가나시 시세 감면 조례」 제4조의 개정규정은 2024년 9월 15일부터 시행한다.",
                                                      names={"가나시시세감면조례"})] == [[]]  # 다른 조례 단서라 버림
            and [it["effective"] for it in _ordin_items("부칙 <제100호, 2024.5.1.> 이 조례는 「지방자치법」 제5조에 따른 판단 기준일부터 시행한다.")] == [None]
            and _ordin_add_hangs("다만, 부칙 제2조제1항부터 제3항까지는", 2) == {1, 2, 3} and _ordin_add_hangs("다만, 부칙 제2조제3항 및 제2항은", 2) == {2, 3}
            and [it["annex"] for it in _ordin_items("부칙 <제100호, 2024.5.1.> 이 조례는 공포한 날부터 시행한다. 다만, 감면신청 서식 전산화에 관한 개정규정은 2025년 1월 1일부터 시행한다.")] == [False, False]
            and [(it["effective"], it["targets"]) for it in _ordin_items("부칙 <2024.5.1.> 이 조례는 「지방자치법」 제5조에 따라 시가 설치되는 날부터 시행한다.")] == [(None, [])]
            and [(it["targets"], it["cited"]) for it in _ordin_items("부칙 (○○ 등 12개 조례 일괄정비조례) <제7473호, 2022.10.31.> 이 조례는 공포한 날부터 시행한다. 다만, 제16조의 개정규정은 2023년 1월 1일부터 시행한다.")] == [([], False), ([], True)]
            and _ordin_relevant(dict(targets=[(5, 0), (7, 0)], ranges=[((5, 0), (7, 0))], cited=False), (5, 2))
            and not _ordin_relevant(dict(targets=[], cited=False, annex=True), (3, 0))
            and [g["no"] for g in _ordin_segments("부칙 <2001.1.1> 이 조례는 공포한 날부터 시행한다. 부 칙 (2023. 12. 15. 「전북특별자치도 설치 등에 관한 특별법」 시행에 따른 명칭 변경을 위한 "
                                                   "군산시 조례 일괄개정조례 제2120호) 이 조례는 2024년 1월 18일부터 시행한다.")] == [None, "2120"]
            and _ordin_unit_trust()
            and [(it["effective"], it["targets"]) for it in _ordin_items("부칙 <제100호, 2020.1.1> 이 조례는 공포한 날부터 시행한다. 다만, 제7조 는 2021년 1월 1일부터 시행한다.",
                                                                          None, None, None, {"100"})] == [("20200101", []), ("20210101", [])]
            and [p["articles"] for p in P("부칙 <2020.1.1> 이 조례는 공포한 날부터 시행한다. 다만, 제5조(공연장 감면) 는 2021년 1월 1일부터 시행한다.", "20200601")] == [["제5조"]]
            and [(x["date"], x["targets"]) for x in _ordin_expiries(_ordin_segments("부칙 <2012.3.22> 이 조례는 공포한 날부터 시행한다. "
                                                                                     "다만, 제2조의 개정규정은 2012년 12월 31일까지 효력을 가진다."))] == [("20121231", [(2, 0)])])


def _ordin_unit_trust():
    """부칙 대상 조가 그 판에서 실제로 바뀐 조와 안 맞으면 cited(바뀐 조만 관련), 맞으면 조 단위로 믿는다."""
    gr = "부칙 <조례 제2220호, 2024.5.3., ○○ 조례 등 29개 조례의 일부개정에 관한 조례> 이 조례는 공포한 날부터 시행한다. 다만, 제1조부터 제6조까지의 개정규정은 2024년 5월 17일부터 시행한다."
    sj = "부칙 <제2025호, 2022.12.20> 이 조례는 2023년 1월 1일부터 시행한다. 다만, 제3조의 개정규정은 공포한 날부터 시행한다."
    a = _ordin_items(gr.replace("29개 조례의 일부개정에 관한 ", ""), own=lambda segs: {0})
    ok_a = not _ordin_trust(a, {(4, 0)}, lambda it: it["own"]) and [(it["effective"], it["targets"], it["cited"]) for it in a] == [("20240503", [], False), ("20240517", [], True)]
    ok_rel = _ordin_relevant(a[1], (4, 0)) and not _ordin_relevant(a[1], (2, 0)) and _ordin_relevant(a[1], None)
    b = _ordin_items(sj, own=lambda segs: {0})
    ok_b = _ordin_trust(b, {(3, 0), (5, 0)}, lambda it: it["own"]) and [it["targets"] for it in b] == [[], [(3, 0)]]
    c = _ordin_items(gr, own=lambda segs: {0})  # '29개 조례' → 일괄
    return ok_a and ok_rel and ok_b and all(not it["targets"] for it in c) and c[1]["cited"]


def _ordin_unit_skip():
    """판 건너뛰기 판단(자기 부칙만, 모든 문구가 기준일 뒤일 때만). 재리뷰 반례 김제·장수·순창·수원 모양."""
    def items(addenda, pub_no, pub_date, same_pub=1, change="일부개정"):
        sel = dict(pubNo=pub_no, pubDate=pub_date, change=change)
        return _ordin_items(addenda, None, None, lambda segs: _ordin_own(segs, sel, same_pub))
    suwon = "부칙 (2019.05.17 조례 제3910호) 제1조(시행일) 이 조례는 2019년 7월 1일부터 시행한다.제2조(일반적 경과조치) 종전의 규정에 따른다."
    gimje = ("부 칙 <조례 제1624호, 전북특별자치도 설치 등에 관한 특별법 시행에 따른 명칭 변경을 위한 김제시 조례 일괄개정조례 2023.12.19.> 이 조례는 2024년 1월 18일부터 시행한다."
             "부 칙 <조례 제1628호, 일부개정 2023.12.19.> 제1조(시행일) 이 조례는 공포한 날부터 시행한다.제2조(일반적 적용례) 이 조례는 이 조례 시행 이후 최초로 납세의무가 성립하는 경우부터 적용한다.")
    jangsu = ("부 칙 <조례 제2717호, 2023. 12. 1.> 제1조(시행일) 이 조례는 공포한 날부터 시행한다. 단, “전라북도”를 “전북특별자치도”로 하는 개정 규정은 "
              "2024년 1월 18일부터 시행한다.제2조(일반적 경과조치) 종전의 규정에 따른다.")
    sunchang = "부 칙 <2023.12.15. 조례2846> (순창군 자치법규 일제정비 조례) 제1조(시행일) 이 조례는 공포 후 20일이 경과한 날부터 시행한다.제2조(효력기간) 생략"
    nohead = "부칙 제1조(시행일) 이 조례는 2012년 1월 1일부터 시행한다."
    L = _ordin_late_whole
    g28, g24, js, sc = items(gimje, "1628", "20231219", 2), items(gimje, "1624", "20231219", 2), items(jangsu, "2717", "20231201"), items(sunchang, "2846", "20231215")
    return (L(items(suwon, "3910", "20190517"), "20190601") == "20190701" and L(items(suwon, "3910", "20190517"), "20190701") is None
            and L(g28, "20231220") is None and L(g24, "20231220") == "20240118"
            and [(p["effective"], p["articles"]) for p in _ordin_pending_items(g28, "20231220")] == [("20240118", ["조례 전체"])]
            and L(js, "20231215") is None and [(p["effective"], p["articles"]) for p in _ordin_pending_items(js, "20231215")] == [("20240118", ["조례 전체"])]
            and L(sc, "20231220") == "20240105" and [it["targets"] for it in sc] == [[]]
            and L(_ordin_items(nohead, None, "20111230", lambda segs: _ordin_own(segs, dict(pubNo="9", pubDate="20111230"), 1)), "20111231") == "20120101"
            and _ordin_own([dict(head="2023.12.19", prom="20231219", no=None, body="시행")], dict(pubNo="1628", pubDate="20231219"), 2) == set()
            and _ordin_own([dict(head="2023.12.19", prom="20231219", no=None, body="시행")], dict(pubNo="1628", pubDate="20231219"), 1) == {0}
            and _ordin_own([dict(head="제1398호, 2024.12.9.", prom="20241209", no="1398", body="시행"), dict(head="제1526호, 2026.5.26.", prom="20260526", no="1526", body="시행")],
                           dict(pubNo="1525", pubDate="20260526"), 1) == {1}
            and _ordin_own([dict(head="제1624호, 2023.12.19.", prom="20231219", no="1624", body="시행"), dict(head="제1629호, 2023.12.19.", prom="20231219", no="1629", body="시행")],
                           dict(pubNo="1628", pubDate="20231219"), 2) == set()
            and _ordin_own([dict(head="제1628호, 2023.12.19.", prom="20231219", no="1628", body="  ")], dict(pubNo="1628", pubDate="20231219"), 1) == set())


def _ordin_unit_no_check():
    return (_ordin_unit_no({"조문번호": ["000500", "000500"], "조내용": "제4조의2(지방의료원에 대한 감면) ① …"}) == ((4, 2), True)
            and _ordin_unit_no({"조문번호": "000300", "조내용": "제3조(목적) 이 조례는"}) == ((3, 0), False)
            and _ordin_unit_no({"조문번호": "000300", "조내용": "① 본문 머리 없음"}) == ((3, 0), False))


NTS_AND_MAX = 300  # 본문 AND 계산 때 단어 하나의 본문 검색 건수 상한(=API 3쪽). 넘는 단어는 AND에서 빼고 note에 남긴다(속도)


def _nts_terms(query):
    """'가지급금 인정이자' → ['가지급금','인정이자'], 따옴표 구절은 한 덩어리로."""
    return [m.group(1) or m.group(2) for m in re.finditer(r'"([^"]+)"|(\S+)', query.strip())]


def _nts_page(query, sv, display, page, sort, refresh):
    ok = lambda d: isinstance(d, dict) and isinstance(d.get("CgmExpc"), dict)
    data, src = _get("lawSearch.do", dict(target="ntsCgmExpc", query=query, search=sv, display=display, page=page, sort=sort), TTL_SEARCH, refresh, valid=ok)
    if not ok(data):  # 인증키 오류·IP 미등록이면 '예규 0건'이 아니라 원인을 보여 준다(2026-12-06 리뷰 F2)
        raise RuntimeError(f"법제처 예규 검색 응답이 예상 형식이 아님(인증키·IP 등록·요청 확인): {_resp_brief(data)}")
    root = data["CgmExpc"]
    return int(root.get("totalCnt") or 0), _aslist(root.get("cgmExpc")), src


def _nts_item(it):
    link = it.get("법령해석상세링크") or ""
    m = re.search(r"ntstDcmId=([0-9]+)", link)
    return dict(no=(it.get("안건번호") or "").strip(), title=(it.get("안건명") or "").strip(), date=it.get("해석일자", ""),
                ntstDcmId=m.group(1) if m else None, link=link)


def _nts_key(x):
    """예규 한 건의 열쇠. 안건번호가 같은 다른 예규가 있다(2026-12-06 실측: '익금불산입' 본문 224건 중 안건번호 223종) → ntstDcmId 우선."""
    return x["ntstDcmId"] or x["link"] or x["no"]


def nts_search(query, scope="both", display=20, page=1, sort="ddes", refresh=False):
    """국세청 예규(법령해석) 검색. 법제처 lawSearch target=ntsCgmExpc의 검색범위 변수 search(1=안건명, 2=본문).
    2026-10-02 실측: 띄어쓰기는 제목 검색에서 AND, 본문 검색에서 OR로 동작한다('가지급금 인정이자' 제목 70 / 본문 861).
    그래서 본문은 단어(따옴표 구절은 한 덩어리)마다 따로 받아 안건번호로 교집합(AND)을 낸다. 단어 하나가 NTS_AND_MAX건을
    넘으면 교집합을 내지 않고 note로 알린다. 결과의 ntstDcmId는 nts_pack으로 본문을 받을 때 쓴다."""
    if scope not in ("both", "title", "body"):
        raise ValueError("scope는 both|title|body")
    display = max(1, min(int(display), PAGE))
    terms = _nts_terms(query)
    if not terms:
        raise ValueError("검색어가 비었다")
    totals, notes, sources, merged = {}, [], [], {}

    def add(it, label):
        k = _nts_key(it)
        merged.setdefault(k, dict(it, matched=[]))
        if label not in merged[k]["matched"]:
            merged[k]["matched"].append(label)

    if scope in ("both", "title"):
        n, items, src = _nts_page(" ".join(terms), 1, display, page, sort, refresh)
        totals["title"] = n; sources.append(src)
        for it in items:
            add(_nts_item(it), "title")
    if scope in ("both", "body"):
        if len(terms) == 1:
            n, items, src = _nts_page(terms[0], 2, display, page, sort, refresh)
            totals["body"] = n; sources.append(src)
            for it in items:
                add(_nts_item(it), "body")
        else:
            per = {}
            with ThreadPoolExecutor(WORKERS) as pool:
                counted = list(pool.map(lambda t: _nts_page(t, 2, 1, 1, sort, refresh), terms))
            for t, (n, _, src) in zip(terms, counted):
                per[t] = n; sources.append(src)
            totals["body_per_term"] = per
            too_big = [t for t, n in per.items() if n > NTS_AND_MAX]
            use = [t for t in terms if t not in too_big]
            if too_big:
                notes.append(f"흔한 단어는 AND에서 뺌: {', '.join(f'{t} {per[t]}건' for t in too_big)}. 이 단어 포함 여부는 본문을 열어 확인할 것")
            if not use:
                totals["body"] = None
                notes.append("모든 단어가 너무 흔해 본문 AND 계산 불가. 더 구체적인 단어나 \"구절\"로 다시 검색할 것")
            else:
                totals["body_and_terms"] = use
                def term_rows(t):
                    # 서로 다른 예규 수가 totalCnt와 다르면(페이지 사이 중복·누락) 한 번 새로 받는다(2026-12-06 리뷰 F3).
                    # 두 번 받아 같은 예규들이면 원천 목록의 중복 행으로 보고 경고만 남기고, 다르면 멈춘다(리뷰 V5)
                    want, prev = per[t], None
                    for i, fresh in enumerate((refresh, True)):
                        if i:
                            want = _nts_page(t, 2, 1, 1, sort, True)[0]
                        rows = {}
                        for _, items, _ in (_nts_page(t, 2, PAGE, pg, sort, fresh) for pg in (range(1, -(-want // PAGE) + 1) if want else [])):
                            for it in items:
                                x = _nts_item(it); rows[_nts_key(x)] = x
                        if len(rows) == want:
                            return rows
                        if prev is not None and prev == (want, set(rows)):
                            _dup_warn(f"예규 본문 검색 '{t}'", want, len(rows))
                            return rows
                        prev = (want, set(rows))
                    raise LookupError(f"예규 본문 검색 '{t}' {want}건 중 서로 다른 예규 {len(rows)}건만 받음(페이지 사이 중복·누락). 다시 받아도 달라 멈춤. 잠시 뒤 refresh로 다시 조회")
                with ThreadPoolExecutor(WORKERS) as pool:
                    sets = dict(zip(use, pool.map(term_rows, use)))
                keys = set.intersection(*(set(r) for r in sets.values()))
                totals["body"] = len(keys)
                inter = sorted((sets[use[0]][k] for k in keys), key=lambda x: x["date"], reverse=(sort == "ddes"))
                start = (page - 1) * display
                for x in inter[start:start + display]:
                    add(x, "body")
    items = sorted(merged.values(), key=lambda x: x["date"], reverse=(sort == "ddes"))
    if scope == "both" and isinstance(totals.get("body"), int) and totals["body"] > totals.get("title", 0):
        notes.append(f"본문 검색 {totals['body']}건 중 제목 검색에 걸리는 것은 {totals['title']}건. 제목 검색만 하면 나머지를 놓친다.")
    out = dict(query=query, terms=terms, scope=scope, totals=totals, page=page, display=display, items=items, note=" / ".join(notes),
                how_to_read="본문 교집합에 실제 사용한 단어는 totals.body_and_terms와 note를 확인한다. 상한 초과로 제외한 단어까지 AND 검증한 결과가 아니다. 각 건 본문은 nts_pack(ids=[ntstDcmId…])으로 받는다. 목록만으로 인용 금지.",
                source=sources)
    return _front(out, "query", "terms", "scope", "note", "how_to_read", "totals")

# ---------- 국세청 예규 본문(taxlaw.nts.go.kr) : 요약표·본문 묶음 ----------
NTS_CACHE = CACHE_DIR / "nts"
NTS_PACK_MAX = 20  # 한 번에 받는 예규 수 상한(국세청 사이트 대량 호출 금지)


def _nts_strip(h):
    if not h:
        return ""
    h = re.sub(r"<br\s*/?>", "\n", h, flags=re.I)
    h = re.sub(r"</\s*(p|div|tr|li)\s*>", "\n", h, flags=re.I)
    h = re.sub(r"</\s*t[dh]\s*>", " | ", h, flags=re.I)  # 표의 칸 글자가 붙지 않게(2026-12-06 리뷰 F10). 대문자·공백 태그도(V18)
    h = re.sub(r"<[^>]+>", "", h)
    import html as _html
    return re.sub(r"\n{3,}", "\n\n", _html.unescape(h)).strip()


def nts_doc(dcm_id, refresh=False):
    """예규 1건의 본문(요지·회신·질의내용 전문). 응답 원문을 ~/.cache/lawkit/nts/<id>.json 에 보관해 다시 받지 않는다"""
    if not re.fullmatch(r"[0-9]{6,24}", str(dcm_id)):
        raise ValueError(f"ntstDcmId 형식 오류: {dcm_id}")
    NTS_CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    _private(NTS_CACHE, 0o700)
    f = NTS_CACHE / f"{dcm_id}.json"
    if f.exists() and not f.is_symlink() and not refresh:
        with f.open(encoding="utf-8") as cached:
            res = json.load(cached)
    else:
        body = urllib.parse.urlencode({"actionId": "ASIQTB002PR01", "paramData": json.dumps({"dcmDVO": {"ntstDcmId": str(dcm_id)}})}).encode()
        req = urllib.request.Request("https://taxlaw.nts.go.kr/action.do", data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})
        with urllib.request.urlopen(req, timeout=30) as response:
            res = json.load(response)
    if not isinstance(res, dict):
        raise LookupError("예규 본문 응답 형식 오류")
    d = (res.get("data") or {}).get("ASIQTB002PR01") or {}
    v = d.get("dcmDVO")
    if res.get("status") != "SUCCESS" or not v:
        raise LookupError(f"예규 본문 조회 실패({res.get('status')}): ntstDcmId={dcm_id}")
    if not isinstance(v, dict) or str(v.get("ntstDcmId", "")) != str(dcm_id):
        raise LookupError("예규 본문 요청·반환 식별자 불일치; 원문 확인 필요")
    if not f.exists() or f.is_symlink() or refresh:
        tmp = f.with_name(f".{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as cached:
                json.dump(res, cached, ensure_ascii=False)
            _private(tmp, 0o600)
            os.replace(tmp, f)  # 링크면 링크 자체를 바꾼다
        finally:
            if tmp.exists():
                tmp.unlink()
    q = "\n".join(_nts_strip(e.get("dcmFleByte")) for e in (d.get("dcmHwpEditorDVOList") or []) if "<html" in (e.get("dcmFleByte") or ""))
    return dict(id=str(dcm_id), no=v.get("ntstDcmDscmCntn") or "", title=v.get("ntstDcmTtl") or "", date=v.get("ntstDcmRgtDt") or "",
                gist=_nts_strip(v.get("ntstDcmGistCntn")), reply=_nts_strip(v.get("ntstDcmCntn")), query_text=q,
                link=f"https://taxlaw.nts.go.kr/qt/USEQTA002P.do?ntstDcmId={dcm_id}")


def _nts_section(text, heads, stops, n):
    """질의내용 전문에서 '사실관계'·'질의요지' 같은 소제목 아래를 n자까지."""
    for h in heads:
        m = re.search(h, text)
        if m:
            rest = text[m.end():]
            e = min([x.start() for x in (re.search(sp, rest) for sp in stops) if x] or [len(rest)])
            return re.sub(r"\s+", " ", rest[:e]).strip()[:n]
    return ""


_PACK_MARK = "<!-- lawkit nts_pack -->"
_NTS_NO_QUERY = "(질의내용을 읽지 못함: 원문 링크 확인)"  # 응답에 질의내용이 없거나 읽는 형식(HTML)이 아님. '없음'으로 읽히지 않게(2026-12-06 리뷰 F10)
_WIN_DEVICE = re.compile(r"(?i)^(con|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3]|conin\$|conout\$)(\..*)?$")
_SHORT_NAME = re.compile(r"[A-Za-z0-9_$!#%&'()@^{}~-]{1,7}~[0-9]{1,7}(?:\.[A-Za-z0-9_$!#%&'()@^{}~-]{0,3})?")  # Windows 8.3 짧은 이름 꼴
_AGENT_FILES = {"claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md"}  # 에이전트가 자동으로 읽는 지시 파일(Codex는 AGENTS.override.md를 먼저 읽는다)


def _pack_path_bad(p):
    """경로 p가 nts_pack 결과로 쓰면 안 되는 곳이면 이유, 아니면 None. 파일 시스템에 접근하지 않는다."""
    s = str(p)
    if re.match(r"^[\\\\/]{2}", s) or p.drive.startswith(("\\\\", "//")):
        return "out에 네트워크 경로(\\\\host·//host)는 쓸 수 없음"
    parts = p.parts[1:]
    if ".." in parts or any(x.startswith(".") and x != "." for x in parts):
        return "out에 '..'이나 숨김 폴더·파일(.으로 시작)은 쓸 수 없음"
    if any(_SHORT_NAME.fullmatch(x) and len(x.split(".")[0]) <= 8 for x in parts):
        return "out에 Windows 짧은 이름(CLAUDE~1 꼴)은 쓸 수 없음. 폴더·파일 전체 이름을 쓸 것"
    if p.name.lower() in _AGENT_FILES:
        return "out에 에이전트 지시 파일 이름(CLAUDE.md·AGENTS.md 등)은 쓸 수 없음. 다른 이름을 쓸 것"
    if any(re.search(r'[:?*"<>|]', x) for x in parts):
        return "out의 폴더·파일 이름에 : ? * \" < > | 는 쓸 수 없음"
    if any(_WIN_DEVICE.match(x.split(".")[0].rstrip(" ")) for x in parts) or s.replace("\\", "/").startswith(("/dev/", "/proc/", "/sys/")):
        return "out에 장치 경로는 쓸 수 없음"
    return None


def _pack_out(out):
    """nts_pack 결과 파일 경로 검사. MCP 인자로 받는 경로라, 모델이 지시를 잘못 따라도 엉뚱한 파일을 덮어쓰지 않게 한다(2026-12-05 보안 리뷰 1·2차).
    .md만, 이미 있는 폴더 안에만 쓴다. 네트워크(구분자를 섞은 UNC 포함)·숨김 폴더(.claude·.ssh 등)·'..'·짧은 이름(~1)·장치·':' 경로는
    파일 시스템에 닿기 전에 거부하고, 실제 경로(링크·짧은 이름을 푼 것)로 한 번 더 본다. 이미 있는 파일은 nts_pack이 만든 것(첫 줄 표시)만 덮어쓴다."""
    s = str(out or "").strip()
    if not s.lower().endswith(".md"):
        raise ValueError("out은 .md 파일 경로여야 함")
    if re.match(r"^[\\\\/]{2}", s) or re.match(r"(?i)^[a-z][a-z0-9+.-]+:[\\\\/]{2}", s):
        raise ValueError("out에 네트워크 경로(\\\\host·//host·URL)는 쓸 수 없음")
    p = pathlib.Path(s).expanduser()
    if not p.is_absolute():
        p = pathlib.Path.cwd() / p
    why = _pack_path_bad(p)
    if why is None:  # Windows는 resolve가 짧은 이름을 풀고, 링크 폴더는 가리키는 곳으로 바뀐다
        try:
            real = p.parent.resolve(strict=True) / p.name
        except (OSError, RuntimeError):
            raise ValueError(f"out의 폴더가 없음: {p.parent} (폴더를 먼저 만들 것)")
        why = _pack_path_bad(real)
    if why:
        raise ValueError(why)
    if not real.parent.is_dir():
        raise ValueError(f"out의 폴더가 없음: {p.parent} (폴더를 먼저 만들 것)")
    if real.is_symlink() or (real.exists() and not real.is_file()):
        raise ValueError("out이 일반 파일이 아님(링크·폴더 등)")
    if real.exists():
        with open(real, encoding="utf-8", errors="replace") as f:
            if f.readline().rstrip("\r\n") != _PACK_MARK:
                raise ValueError("out에 이미 다른 파일이 있음(nts_pack이 만든 파일만 덮어씀). 다른 이름을 쓸 것")
    return real


def _unit_pack_out():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        (root / "mine.md").write_text("내 메모", encoding="utf-8")
        (root / "sub").mkdir()
        (root / "CLAUDE~1").mkdir()
        (root / ".hid").mkdir()
        (root / "2024~2025").mkdir()
        (root / "1~3월").mkdir()
        bad = [str(root / "a.txt"), "\\\\host\\share\\a.md", "//host/share/a.md", "\\/host/share/a.md", "/\\host\\share\\a.md",
               str(root / ".claude" / "a.md"), str(root / "sub" / ".." / "a.md"), str(root / "CLAUDE~1" / "a.md"), str(root / "x.txt:y.md"), str(root / "nul .md"), str(root / "COM1 .x.md"), str(root / "COM\u00b9.md"), str(root / "2024~2~1" / "a.md"), str(root / "CLAUDE.md"), str(root / "sub" / "AGENTS.md"), str(root / "sub" / "AGENTS.override.md"),
               str(root / "none" / "a.md"), str(root / "mine.md"), "/dev/stdout.md", str(root / "NUL.md"), "file://x/a.md"]
        try:  # 링크 폴더로 숨김 폴더·장치에 닿는 경우(링크를 못 만드는 환경이면 건너뜀)
            os.symlink(root / ".hid", root / "lnk", target_is_directory=True)
            bad.append(str(root / "lnk" / "a.md"))
            if os.name != "nt":
                os.symlink("/dev", root / "devlink", target_is_directory=True)
                bad.append(str(root / "devlink" / "shm" / "a.md"))
        except (OSError, NotImplementedError):
            pass
        rejected = all(_raises(_pack_out, b) for b in bad)
        allowed = not any(_raises(_pack_out, str(root / n / "a.md")) for n in ("2024~2025", "1~3월"))  # 8.3 꼴이 아닌 ~ 이름
        target = root / "sub" / "pack.md"
        r = nts_pack(["bad-id"], str(target))  # 형식 오류 id: 네트워크 없이 파일만 쓴다
        first = target.read_text(encoding="utf-8").splitlines()[0] == _PACK_MARK and r["failed"]
        nts_pack(["bad-id"], str(target))  # 자기가 만든 파일은 다시 덮어씀
        return rejected and allowed and bool(first) and (root / "mine.md").read_text(encoding="utf-8") == "내 메모" and not list(root.rglob("*.tmp"))


def nts_pack(ids, out, full=False, refresh=False):
    """예규 여러 건을 받아 파일 하나로 쓴다. full=False면 요약표(사실관계·질의요지·요지·회신 앞부분, 후보 고르기용),
    full=True면 본문 전체(인용·리뷰어 공유용). 같은 예규는 캐시에서 즉시 나온다. 결과 파일 경로와 건별 성공 여부를 돌려준다."""
    target = _pack_out(out)
    ids = [str(i) for i in dict.fromkeys(ids)]
    if not ids:
        raise ValueError("ids가 비었다")
    if len(ids) > NTS_PACK_MAX:
        raise ValueError(f"한 번에 {NTS_PACK_MAX}건까지(국세청 사이트 대량 호출 금지). 나눠서 부를 것")
    docs, fails = [], []
    for i in ids:
        try:
            docs.append(nts_doc(i, refresh))
        except Exception as e:
            fails.append(dict(id=i, error=f"{type(e).__name__}: {str(e)[:120]}"))
    lines = [_PACK_MARK]
    if full:
        lines.append(f"# 국세청 예규 본문 묶음 ({len(docs)}건)\n")
        for d in docs:
            lines += [f"## {d['no']} ({d['date']}) {d['title']}", f"- 원문: {d['link']}", f"- ntstDcmId: {d['id']}", "", "### 요지", d["gist"], "", "### 회신·결정", d["reply"], "", "### 질의내용 전문", d["query_text"] or _NTS_NO_QUERY, "", "---", ""]
    else:
        lines.append(f"# 국세청 예규 요약표 ({len(docs)}건): 후보 고르기용. 인용은 본문 전체를 읽은 뒤에만\n")
        lines.append("판정 칸: 관련 / 애매(본문을 연다) / 무관(사유). 무관으로 버린 건도 이 파일에 남는다.\n")
        for d in docs:
            fact = _nts_section(d["query_text"], [r"사실\s*관계"], [r"\n\s*\d\.\s", r"질의\s*요지", r"질의\s*내용"], 350)
            ask = _nts_section(d["query_text"], [r"질의\s*요지", r"질의\s*내용"], [r"\n\s*\d\.\s", r"관련\s*법령", r"회신"], 250)
            flat = lambda x, n: re.sub(r"\s+", " ", x or "").strip()[:n]
            if not fact:
                fact = "(소제목 없음, 질의 앞부분) " + flat(d["query_text"], 350) if d["query_text"] else _NTS_NO_QUERY
            lines += [f"## {d['no']} ({d['date']})", f"- 제목: {d['title']}", f"- ntstDcmId: {d['id']}",
                      f"- 사실관계: {fact}", f"- 질의요지: {ask or '-'}", f"- 요지: {flat(d['gist'], 250)}", f"- 회신 앞부분: {flat(d['reply'], 250)}", "- 판정: ", ""]
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return dict(out=str(target), mode="full" if full else "triage", ok=[d["id"] for d in docs], failed=fails)


# ---------- MCP (stdio JSON-RPC, 외부 라이브러리 없음) ----------
_REFRESH = dict(type="boolean", description="캐시를 무시하고 다시 받는다(개정 직후)")
TOOLS = [
    dict(name="law_articles", description="명시한 (name, jo, efYd) 목록의 조문 전문을 한 번에 조회. 항목마다 기준일 YYYYMMDD 필수, 1~30건(기술 한도, 초과는 나눠 호출). 내부는 law_article을 병렬 실행하고 결과는 요청 순서를 유지하며 원문·메타데이터 그대로 반환. items의 개별 status/error를 확인할 것. 다른 요청 실패가 성공 원문을 지우지 않는다. HTTP 절감·독해·법적 적용·연혁 전수 확인을 뜻하지 않는다.",
         inputSchema=dict(type="object", properties=dict(requests=dict(type="array", minItems=1, maxItems=30,
             items=dict(type="object", properties=dict(name=dict(type="string"), jo=dict(type="string"), efYd=dict(type="string", pattern="^[0-9]{8}$")),
                        required=["name", "jo", "efYd"], additionalProperties=False)), refresh=_REFRESH), required=["requests"])),
    dict(name="law_article", description="법령 조문 시행일 본문(JSON). name=법령명, jo='제73조'|'제103조의30', efYd=조회 기준일 YYYYMMDD. 생략하면 오늘까지 시행된 판을 연혁에서 선택(기존 현행 표시판 선택과 다름). 선택판의 법령명·시행일·공포정보·조문번호를 대조하고 불일치 시 실패. requestedDate는 요청 검토 기준일, efYd는 선택 시행판 날짜. 부칙 적용·중간 연혁 전수·법적 적용 검증은 별도.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), jo=dict(type="string"), efYd=dict(type="string"), refresh=_REFRESH), required=["name", "jo"])),
    dict(name="law_addenda", description="공포판 부칙 원문. mst=관련 개정 공포판(law_versions의 공포번호·공포일로 확인) 또는 efYd=요청 검토 기준일 중 하나만 지정. 현재 조문의 MST가 다른 개정 부칙까지 포함하지는 않음. 둘 다 생략하면 기존 현행 표시 공포판 사용. 법령명·공포정보 대조이며 법적 적용 검증 아님. selected_efYd와 공포판 efYd는 구분. require=AND, keywords=OR, last/limit/max_chars의 누락 범위는 coverage에 표시. 빈 결과는 부칙 미확인으로 적을 것.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), mst=dict(type="string"), efYd=dict(type="string"), require=dict(type="array", items=dict(type="string")), keywords=dict(type="array", items=dict(type="string")), last=dict(type="integer"), limit=dict(type="integer"), max_chars=dict(type="integer"), refresh=_REFRESH), required=["name"])),
    dict(name="law_grep", description="선택 시행판 전문의 조문 키워드 검색. keywords 배열, mode=any|all, efYd=요청 검토 기준일 YYYYMMDD, 생략하면 오늘까지 시행된 판. law_article과 같은 시행일 본문 경로. 전체 조문을 검색한 matched_total과 반환 matched, limit 잘림 truncated를 구분한다. snippets는 발췌이므로 결론 조문은 law_article로 원문 조회. 가산세·명세서 제출 의무는 법·시행령·시행규칙을 각각 확인.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), keywords=dict(type="array", items=dict(type="string")), mode=dict(type="string", enum=["any", "all"]), efYd=dict(type="string"), limit=dict(type="integer"), refresh=_REFRESH), required=["name", "keywords"])),
    dict(name="law_versions", description="법령의 시행일 연혁 전체(eflaw, 미시행 판 포함). law_article/law_grep의 efYd로 특정 판을 열 때 시행일을 여기서 고른다.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), refresh=_REFRESH), required=["name"])),
    dict(name="law_refs", description="조문 안의 참조 조문과 위임 문구('대통령령으로 정하는')를 추출. refs마다 law(어느 법령의 조인지)와 basis(그렇게 본 근거: 「」·'법'·'영'·'같은 법'·앞 인용에 이어짐 등). 조회한 법령 자신의 조는 제목·첫 200자를 붙인다. 법령을 정하지 못한 조는 law=null·unresolved=true라 원문으로 확인한다.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), jo=dict(type="string"), efYd=dict(type="string"), refresh=_REFRESH), required=["name", "jo"])),
    dict(name="nts_search", description="국세청 예규를 제목+본문으로 검색하고 단어별 교집합을 낸다. query=검색어, scope=both(기본)|title|body, display≤100, page, sort=ddes(최신순)|dasc. 결과마다 matched(제목/본문)·ntstDcmId. 본문은 nts_pack으로 받아 읽고 인용.",
         inputSchema=dict(type="object", properties=dict(query=dict(type="string"), scope=dict(type="string", enum=["both", "title", "body"]), display=dict(type="integer"), page=dict(type="integer"), sort=dict(type="string", enum=["ddes", "dasc"]), refresh=_REFRESH), required=["query"])),
    dict(name="nts_pack", description="국세청 예규 여러 건(ids=ntstDcmId 배열, 20건까지)을 받아 파일 하나(out=경로)로 쓴다. full=false면 요약표(사실관계·질의요지·요지·회신 앞부분: 후보 고르기용), full=true면 본문 전체(인용·리뷰어 공유용). 한 번 받은 예규는 캐시에서 즉시 나온다.",
         inputSchema=dict(type="object", properties=dict(ids=dict(type="array", items=dict(type="string")), out=dict(type="string"), full=dict(type="boolean"), refresh=_REFRESH), required=["ids", "out"])),
    dict(name="ordin_versions", description="자치법규(조례·규칙) 판 목록(연혁, 폐지 판 포함). name=지자체명을 넣은 조례 이름(법제처 표기, 공백 무시). 이름이 같은 판이 있는 자치법규ID의 판을 모두 준다(같은 ID면 옛 이름 판 포함). 같이 검색된 다른 ID(옛 이름 조례 등)는 others. ordin_article의 efYd·ordinId를 고를 때 쓴다.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), refresh=_REFRESH), required=["name"])),
    dict(name="ordin_article", description="자치법규(조례·규칙) 기준일 판 조문. name=지자체명을 넣은 조례 이름(예: '서울특별시 시세 감면 조례'), jo='제3조'|'제4조의2'(생략하면 그 판의 목차만), efYd=기준일 YYYYMMDD(생략하면 오늘), ordinId=같은 이름 조례가 둘 이상 시행 중일 때 고를 자치법규ID. 그날 시행 중이던 판을 연혁에서 골라 본문을 받고 자치법규ID·일련번호·시행일·공포일을 대조한다. 기준일 현재 폐지면 실패(폐지 전 판으로 대체하지 않음). 부칙에 기준일 뒤 시행 단서가 있으면 warnings와 in_force_text_verified=false를 주고, 요청한 조가 대상이면 개정 전 판 문언(prior_article)도 준다. 부칙은 addenda(6,000자를 넘으면 앞쪽 옛 부칙을 자름). 법제처 시행일자가 판 자신의 부칙과 다르면 부칙을 따른다(skipped_versions, 뒤에 공포된 판에서 먼저 시행된 조는 later_article). 단, 부칙 단서가 이 조례의 어느 조인지 모르면(일괄개정조례 부칙 등) 법제처 시행일자를 따르고 그 판에서 바뀐 조에 경고한다. 유효기간·적용시한은 그 판 자신의 부칙에 적힌 것만 경고한다. ID가 다른 조례(지자체 통합 등)는 잇지 않는다. 적용례·경과조치 해석과 법적 적용 검증은 별도.",
         inputSchema=dict(type="object", properties=dict(name=dict(type="string"), jo=dict(type="string"), efYd=dict(type="string"), ordinId=dict(type="string"), refresh=_REFRESH), required=["name"])),
]


_TOOL_BY_NAME = {t["name"]: t for t in TOOLS}
_INSTRUCTIONS = """lawkit은 법제처 Open API로 세법 조문·부칙·국세청 예규·조례를 기준일 판으로 조회한다. 판례·심판례·법령해석례·별표 본문과 일반 법령 질문은 Korean Law MCP(연결돼 있으면)를 쓴다.
- 기준일 판: law_versions로 시행일을 확인하고 law_grep(키워드)·law_article(조문)에 efYd를 준다. efYd를 생략하면 오늘까지 시행된 판이다.
- 국세청 예규: nts_search로 찾고 nts_pack으로 요약표나 본문 전체를 받아 읽는다. 목록만으로 인용하지 않는다.
- 조례: ordin_versions로 판을 확인하고 ordin_article에 efYd를 준다.
- 결과의 lawkit_warnings·warnings·note·coverage를 먼저 읽는다. 빈 결과(부칙 0건, 검색 0건)는 '없음'이 아니라 '미확인'으로 적는다.
- 결론에 쓰는 조문은 law_article(조례는 ordin_article)로 원문을 다시 열어 확인한다."""


def _check_args(name, a):
    """MCP 인자를 도구 스키마로 검사한다(2026-12-06 리뷰 F11). 필수 인자와 타입을 보고, 모르는 인자는 빼고 경고한다(V4: 0.3.3은 조용히 무시했다).
    문자열 하나는 배열로 감싸고, 정수 모양 문자열은 정수로, 숫자는 문자열 칸에서 글자로 바꾼다.
    불리언 칸은 true/false만 받는다(문자열 "false"가 참이 되지 않게). efYd ""·null은 생략으로 본다."""
    t = _TOOL_BY_NAME.get(name)
    if t is None:
        raise ValueError("unknown tool " + repr(name)[:100])
    if not isinstance(a, dict):
        raise ValueError(f"{name}: arguments는 객체여야 함")
    schema = t["inputSchema"]
    props, required = schema.get("properties", {}), schema.get("required", [])
    a = dict(a)
    for k in [k for k in a if k not in props]:  # 대소문자만 틀린 인자(efyd)는 맞는 이름으로 받는다. 버리면 기준일 없이 오늘 판이 나온다(2026-12-06 리뷰 D7)
        same = [p for p in props if isinstance(k, str) and p.lower() == k.lower()]
        if len(same) == 1 and same[0] not in a:
            _warn(f"{name}: 인자 {k}를 {same[0]}로 받음")
            a[same[0]] = a.pop(k)
    a = {k: v for k, v in a.items() if not (v is None and k not in required) and not (k == "efYd" and v == "")}
    unknown = sorted(k for k in a if k not in props)
    if unknown:  # 오류로 막으면 0.3.3에서 되던 호출이 깨지고, 조용히 버리면 모델이 그 인자가 반영된 줄 안다
        _warn(f"{name}: 모르는 인자 {', '.join(str(k)[:40] for k in unknown)}는 무시함. 쓸 수 있는 인자: {', '.join(props)}")
        a = {k: v for k, v in a.items() if k in props}
    missing = [k for k in required if k not in a]
    if missing:
        raise ValueError(f"{name}: 필수 인자 없음: {', '.join(missing)}")
    out = {}
    for k, v in a.items():
        p, typ = props[k], props[k].get("type")
        if typ == "string":
            if isinstance(v, bool) or not isinstance(v, (str, int)):
                raise ValueError(f"{name}.{k}: 문자열이어야 함")
            v = str(v)
        elif typ == "integer":
            if isinstance(v, str) and re.fullmatch(r"\s*-?[0-9]+\s*", v):
                v = int(v)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"{name}.{k}: 정수여야 함")
        elif typ == "boolean":
            if not isinstance(v, bool):
                raise ValueError(f"{name}.{k}: true 또는 false여야 함(문자열 \"false\"는 받지 않음)")
        elif typ == "array":
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list):
                raise ValueError(f"{name}.{k}: 배열이어야 함")
            if p.get("items", {}).get("type") == "string":
                if any(isinstance(x, bool) or not isinstance(x, (str, int)) for x in v):
                    raise ValueError(f"{name}.{k}: 문자열 배열이어야 함")
                v = [str(x) for x in v]
        if "enum" in p and v not in p["enum"]:
            raise ValueError(f"{name}.{k}: {', '.join(p['enum'])} 중 하나여야 함")
        out[k] = v
    if name == "nts_search" and out.get("page", 1) < 1:
        raise ValueError("nts_search.page는 1 이상이어야 함")
    return out


def _call(name, a):
    a = _check_args(name, a)
    r = bool(a.get("refresh"))
    if name == "law_articles":
        return law_articles(a["requests"], a.get("refresh", False))
    if name == "law_article":
        return law_article(a["name"], a["jo"], a.get("efYd"), r)
    if name == "law_addenda":
        return law_addenda(a["name"], a.get("keywords"), a.get("require"), a.get("last"), a.get("limit", 20), a.get("max_chars", 4000), r, mst=a.get("mst"), efYd=a.get("efYd"))
    if name == "law_grep":
        return law_grep(a["name"], a["keywords"], a.get("mode", "any"), a.get("efYd"), a.get("limit", 40), r)
    if name == "law_versions":
        return law_versions(a["name"], r)
    if name == "law_refs":
        return law_refs(a["name"], a["jo"], a.get("efYd"), r)
    if name == "nts_pack":
        return nts_pack(a["ids"], a["out"], bool(a.get("full")), r)
    if name == "nts_search":
        return nts_search(a["query"], a.get("scope", "both"), a.get("display", 20), a.get("page", 1), a.get("sort", "ddes"), r)
    if name == "ordin_versions":
        return ordin_versions(a["name"], r)
    if name == "ordin_article":
        return ordin_article(a["name"], a.get("jo"), a.get("efYd"), a.get("ordinId"), r)
    raise ValueError("unknown tool " + repr(name)[:100])


def handle_rpc(line):
    """한 줄 JSON-RPC 요청 → 응답 dict 또는 None(알림). 테스트에서 직접 부른다."""
    try:
        req = json.loads(line)
    except Exception:
        return dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="parse error"))
    if not isinstance(req, dict):
        return dict(jsonrpc="2.0", id=None, error=dict(code=-32600, message="invalid request: object expected"))
    mid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    if method == "initialize":
        want = str(params.get("protocolVersion", ""))
        ver = want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return dict(jsonrpc="2.0", id=mid, result=dict(protocolVersion=ver, capabilities=dict(tools={}), serverInfo=dict(name="lawkit", version=__version__), instructions=_INSTRUCTIONS))
    if mid is None or (isinstance(method, str) and method.startswith("notifications/")):
        return None
    if method == "tools/list":
        return dict(jsonrpc="2.0", id=mid, result=dict(tools=TOOLS))
    if method == "tools/call":
        try:
            res = _with_warnings(lambda: _call(params.get("name"), params.get("arguments") or {}))
            return dict(jsonrpc="2.0", id=mid, result=dict(content=[dict(type="text", text=json.dumps(res, ensure_ascii=False, indent=1))]))
        except Exception as e:  # ConfigError·LookupError·ValueError·RuntimeError 전부 도구 오류로
            return dict(jsonrpc="2.0", id=mid, result=dict(content=[dict(type="text", text=f"[lawkit 오류] {type(e).__name__}: {e}" + _warn_tail(getattr(e, "lawkit_warnings", None)))], isError=True))
    if method == "ping":
        return dict(jsonrpc="2.0", id=mid, result={})
    return dict(jsonrpc="2.0", id=mid, error=dict(code=-32601, message="method not found: " + repr(method)[:100]))


def serve_mcp():
    # 잘못된 바이트·짝 없는 서로게이트가 와도 죽지 않게(2026-12-05 보안 리뷰: 한 줄로 서버가 멈췄다)
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            resp = handle_rpc(line)
        except Exception as e:
            resp = dict(jsonrpc="2.0", id=None, error=dict(code=-32603, message="internal error: " + type(e).__name__))
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


# ---------- selftest: 오프라인 단위검사 → 네트워크 preflight → 실 API ----------
def _selftest_dir():
    """selftest가 nts_pack 결과를 쓰는 곳(숨김 폴더인 캐시 폴더에는 nts_pack이 쓰지 않으므로 임시 폴더)."""
    import tempfile
    return pathlib.Path(tempfile.mkdtemp(prefix="lawkit_selftest_"))



def _cache_key_free():
    """캐시 전체에 인증키가 없는지. 가리개(_scrub_oc) 하나로만 보면 가리개가 못 바꾸는 꼴을 놓치므로 세 가지로 본다
    (2026-12-05 3차 독립 리뷰 S2): 가리개가 더 바꿀 것 0, 아는 키 글자 그대로 0, 값을 가리지 않은 OC= 꼴 0."""
    con = _db()
    if con is None:  # 키가 나갔다는 뜻이 아니므로 거짓(FAIL) 대신 이유를 단 오류(ERR)로 보인다(2026-12-06 리뷰 V14)
        raise RuntimeError(f"캐시를 열지 못해 검사 못 함({CACHE_DIR / 'cache.sqlite'})")
    try:
        return _cache_key_free_con(con)
    finally:
        _close(con)


def _cache_key_free_con(con):
    rows = [v for (v,) in con.execute("SELECT v FROM c WHERE instr(v, 'OC') > 0 OR instr(v, 'oc') > 0 OR instr(v, 'Oc') > 0 OR instr(v, 'oC') > 0")]
    if any(_scrub_oc(v) != v for v in rows):
        return False
    k = _known_oc()
    if k and con.execute("SELECT 1 FROM c WHERE instr(v, ?) > 0 LIMIT 1", (k,)).fetchone():
        return False
    raw = re.compile(r"(?i)(?<![a-z0-9])oc(?:=|%3d|%253d|\\u003d)(?!\*\*\*)")
    return not any(raw.search(v) for v in rows)


def _unit_v034_refs():
    """F1·F5: 가짜 law_article로 참조 조문의 법령과 위임 문구를 본다."""
    g = globals()
    old = g["law_article"]
    texts = {
        ("법인세법 시행령", "제89조"): "제89조(시가) ① 법 제52조제2항에 따른 시가는 제88조에 따른다. 「조세특례제한법」 제10조 및 같은 법 제11조를 준용하고, "
                                     "이 영 제90조와 부칙 제2조를 따른다. 「상속세 및 증여세법」 제38조와 같은 법 시행령 제28조제3항부터 제7항까지, 제29조제2항, 제29조의2제1항ㆍ제2항 및 제32조의2를 준용한다. 이자율은 대통령령으로 정하는 이자율로 하며 세부 사항은 기획재정부령으로 정한다. 같은 영 제3조",
        ("법인세법 시행규칙", "제43조"): "제43조(이자율) 영 제89조제3항 및 법 제52조, 「소득세법」 제20조 및 제21조ㆍ제22조에 따른다. 시ㆍ도 조례로 정하는 바에 따른다.",
        ("법인세법", "제52조"): "제52조(부당행위계산의 부인) 법 제1조에 따른다. 이 법 제53조를 본다.",
    }

    def fake(name, jo, efYd=None, refresh=False):
        t = texts.get((name, jo), f"{jo}({name} {jo} 제목) 본문")
        return dict(name=name, jo=jo, version="v", link="l", articles=[dict(title=f"{name} {jo} 제목", text=t)])
    try:
        g["law_article"] = fake
        r = law_refs("법인세법 시행령", "제89조")
        got = {(x["law"], x["jo"]) for x in r["refs"]}
        a = (("법인세법", "제52조") in got and ("법인세법 시행령", "제88조") in got and ("조세특례제한법", "제10조") in got
             and ("조세특례제한법", "제11조") in got and ("법인세법 시행령", "제90조") in got and ("법인세법 시행령", "제11조") not in got
             and ("법인세법 시행령", "제52조") not in got and (None, "제2조") in got and ("법인세법 시행령", "제3조") not in got)
        a &= all(("title" in x) == (x["law"] == "법인세법 시행령") for x in r["refs"])
        a &= all((("상속세 및 증여세법 시행령", j) in got) and (("법인세법 시행령", j) not in got) for j in ("제28조", "제29조", "제29조의2", "제32조의2"))
        a &= ("상속세 및 증여세법", "제38조") in got and ("상속세 및 증여세법 시행령", "제3조") in got  # 같은 법 시행령 뒤의 같은 영(V2)
        a &= any(x["jo"] == "제2조" and x.get("unresolved") and "title" not in x for x in r["refs"])
        d = r["delegations"]
        b = bool(d) and d[0].startswith("대통령령으로 정하는 이자율") and any("기획재정부령으로 정한다" in x for x in d)
        r2 = law_refs("법인세법 시행규칙", "제43조")
        got2 = {(x["law"], x["jo"]): x["basis"] for x in r2["refs"]}
        c = (got2.get(("법인세법 시행령", "제89조")) == "영" and got2.get(("법인세법", "제52조")) == "법" and got2.get(("소득세법", "제20조")) == "「」"
             and got2.get(("소득세법", "제21조", )) == "앞 인용에 이어짐(원문 확인)" and got2.get(("소득세법", "제22조")) == "앞 인용에 이어짐(원문 확인)"
             and any("조례로 정하는" in x for x in r2["delegations"]))
        r3 = law_refs("법인세법", "제52조")
        got3 = {(x["law"], x["jo"]) for x in r3["refs"]}
        e = (None, "제1조") in got3 and ("법인세법", "제53조") in got3
        # V2·V15·V16: 미확인 인용에 이어진 조, 동법 시행령, 같은 법 시행령 뒤 같은 영, '품목' 같은 낱말, 앞 글자 없는 '부령'
        texts[("소득세법 시행령", "제1조")] = ("제1조(예시) 같은 법 제11조 및 제12조, 부칙 제2조 및 제3조, 동법 시행령 제5조, "
                                          "「조세특례제한법」 제5조와 동법 시행령 제6조 및 같은 영 제7조, 같은 법 제8조, 품목 제9조. 총리령 또는 부령으로 정한다.")
        r4 = law_refs("소득세법 시행령", "제1조")
        got4 = {(x["law"], x["jo"]): x["basis"] for x in r4["refs"]}
        f = (got4.get((None, "제11조")) == "같은 법" and got4.get((None, "제12조")) == "미확인 인용에 이어짐"
             and got4.get((None, "제3조")) == "미확인 인용에 이어짐" and got4.get((None, "제5조")) == "동법 시행령"
             and got4.get(("조세특례제한법 시행령", "제6조")) == "동법 시행령" and got4.get(("조세특례제한법 시행령", "제7조")) == "같은 영"
             and got4.get(("조세특례제한법", "제8조")) == "같은 법" and got4.get(("소득세법 시행령", "제9조")) == "접두어 없음"
             and not any(j in ("제12조", "제3조", "제5조") and law == "소득세법 시행령" for law, j in got4)
             and any(x.startswith("부령으로 정한다") for x in r4["delegations"]))
        return a and b and c and e and f
    finally:
        g["law_article"] = old


def _unit_v034_nts():
    """F2·F3: 오류 응답은 오류, 안건번호가 같아도 ntstDcmId가 다르면 다른 예규."""
    g = globals()
    old_get, old_page = g["_get"], g["_nts_page"]
    try:
        g["_get"] = lambda *a, **k: ({"result": "사용자 정보 검증에 실패하였습니다."}, "u")
        a = all("예상 형식이 아님" in m and "사용자 정보 검증에 실패" in m for m in (_catch(nts_search, *q) for q in (("가지급금",), ("가지급금 인정이자", "body"))))
        old_env = os.environ.get("LAW_OC")
        try:  # 짧은 숫자 키도 오류문에서 가리고, 가린 뒤 자른다(D5·D6)
            os.environ["LAW_OC"] = "123456"
            m1, m2 = _resp_brief({"result": "x" * 117 + "123456"}), _resp_brief({"zz": "키 123456 끝"})
            a &= "123" not in m1 and "123456" not in m2 and "***" in m2
        finally:
            if old_env is None:
                os.environ.pop("LAW_OC", None)
            else:
                os.environ["LAW_OC"] = old_env
        g["_get"] = old_get

        def item(i, no):
            return {"안건번호": no, "안건명": f"t{i}", "해석일자": f"2026010{i}", "법령해석상세링크": f"https://x/?ntstDcmId={100 + i}"}
        rows = {"alpha": [item(1, "같은번호"), item(2, "같은번호"), item(3, "다른번호")], "beta": [item(1, "같은번호"), item(2, "같은번호")],
                "gamma": [item(1, "같은번호"), item(1, "같은번호")]}
        g["_nts_page"] = lambda t, sv, display, page, sort, refresh: (len(rows[t]), rows[t][:display] if page == 1 else [], "s")
        r = nts_search("alpha beta", scope="body")
        b = r["totals"]["body"] == 2 and sorted(x["ntstDcmId"] for x in r["items"]) == ["101", "102"]
        r2 = _with_warnings(lambda: nts_search("alpha gamma", scope="body"))  # 원천에 같은 예규가 두 번(V5)
        b &= r2["totals"]["body"] == 1 and any("중복 행을 빼고 진행함" in x for x in r2.get("lawkit_warnings", []))
        b &= list(r)[:6] == ["query", "terms", "scope", "note", "how_to_read", "totals"]
        return a and b
    finally:
        g["_get"], g["_nts_page"] = old_get, old_page


def _unit_v034_pages():
    """F3·V5: 받은 건수는 맞는데 서로 다른 판이 모자라면 refresh로 한 번 새로 받는다. 두 번 같으면 중복만 빼고 경고, 다르면 오류."""
    g = globals()
    old_get = g["_get"]
    calls = []

    def rows(dup, at=99):
        r = [{"법령명한글": "예시법", "법령일련번호": str(1000 + i), "시행일자": f"2012{i % 12 + 1:02d}01", "법령ID": "9"} for i in range(150)]
        if dup:
            r[at] = dict(r[at + 1])  # 1쪽 끝에 2쪽 첫 행이 겹치고 원래 행이 빠짐
        return r

    def fake(path, params, ttl, refresh=False, valid=None, fix=True, shift=False):
        calls.append(refresh)
        r = rows(dup=not (refresh and fix), at=49 if (shift and refresh) else 99)
        p = params.get("page", 1)
        return {"LawSearch": {"totalCnt": "150", "law": r[(p - 1) * PAGE: p * PAGE]}}, "u"
    try:
        _SEARCH_MEMO.clear()
        g["_get"] = fake
        a = len(_search_all_fetch("예시법", "eflaw", ("예시법", "eflaw"), False)) == 150 and True in calls
        g["_get"] = lambda *x, **k: fake(*x, **k, fix=False)
        w = _with_warnings(lambda: dict(n=len(_search_all_fetch("예시법", "eflaw", ("예시법", "eflaw2"), False))))
        b = w["n"] == 149 and any("중복 행을 빼고 진행함" in x for x in w.get("lawkit_warnings", [])) and ("예시법", "eflaw2") not in _SEARCH_MEMO
        g["_get"] = lambda *x, **k: fake(*x, **k, fix=False, shift=True)
        b &= "다시 받아도 달라" in _catch(_search_all_fetch, "예시법", "eflaw", ("예시법", "eflaw3"), False)

        def ordin(path, params, ttl, refresh=False, valid=None, fix=True, shift=False):
            calls.append(refresh)
            r = [{"자치법규일련번호": str(2000 + i), "시행일자": f"2012{i % 12 + 1:02d}01", "자치법규ID": "7"} for i in range(150)]
            if not (refresh and fix):
                at = 49 if (shift and refresh) else 99
                r[at] = dict(r[at + 1])
            p = params.get("page", 1)
            return {"OrdinSearch": {"totalCnt": "150", "law": r[(p - 1) * PAGE: p * PAGE]}}, "u"
        calls.clear()
        g["_get"] = ordin
        c = len(_ordin_search_all("예시 조례")[0]) == 150 and True in calls
        g["_get"] = lambda *x, **k: ordin(*x, **k, fix=False)
        w = _with_warnings(lambda: dict(r=_ordin_search_all("예시 조례")))
        d = len(w["r"][0]) == 149 and w["r"][1] == 149 and any("중복 행을 빼고 진행함" in x for x in w.get("lawkit_warnings", []))
        g["_get"] = lambda *x, **k: ordin(*x, **k, fix=False, shift=True)
        d &= "서로 다른 판은 149건" in _catch(_ordin_search_all, "예시 조례") and "다시 받아도 달라" in _catch(_ordin_search_all, "예시 조례")
        return a and b and c and d
    finally:
        g["_get"] = old_get
        _SEARCH_MEMO.clear()


def _unit_v034_pub_order():
    """판 선택: 기준일까지 시행된 판 중 시행일·공포일·MST 순으로 최신을 고르고, 판 사이 경고는 달지 않는다(F4 경고는 0.3.4에서 뺌)."""
    g = globals()
    old = g["law_versions"]
    vers = [dict(mst="10", efYd="20250701", pubDate="20241231", pubNo="1"), dict(mst="11", efYd="20250314", pubDate="20250314", pubNo="2"),
            dict(mst="9", efYd="20250101", pubDate="20241231", pubNo="1")]
    try:
        g["law_versions"] = lambda name, refresh=False: dict(versions=list(vers))
        s1, n1 = _select_effective("예시법", "20250801")
        s2, n2 = _select_effective("예시법", "20250401")
        return s1["mst"] == "10" and s2["mst"] == "11" and "warning" not in s1 and "warning" not in s2 and "warnings" not in n1
    finally:
        g["law_versions"] = old


class _FakeResp:
    def __init__(self, b):
        self.b = b

    def read(self):
        return self.b


def _unit_v034_cache():
    """F7·F12: 깨진 캐시 파일, 캐시 쓰기 실패, 깨진 바이트."""
    import tempfile
    g = globals()
    old = dict(CACHE_DIR=g["CACHE_DIR"], urlopen=urllib.request.urlopen, done=_CACHE_SCRUB["done"], db=g["_db"])
    old_env = os.environ.get("LAW_OC")
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="lawkit_unit_"))
    calls = []
    body = json.dumps({"법령": {"기본정보": {"법령명_한글": "예시법"}}}, ensure_ascii=False).encode()
    try:
        os.environ["LAW_OC"] = "FAKEKEY_UNIT"
        urllib.request.urlopen = lambda url, timeout=None: (calls.append(1), _FakeResp(body))[1]
        (tmp / "cache.sqlite").write_bytes(b"not a database " * 64)
        g["CACHE_DIR"] = tmp
        _CACHE_SCRUB["done"] = False
        data = _with_warnings(lambda: dict(r=_get("lawService.do", dict(MST="1"), 3600, valid=_has_basic_info)[0]))
        a = data["r"]["법령"]["기본정보"]["법령명_한글"] == "예시법" and any("캐시를 열지 못해" in w for w in data.get("lawkit_warnings", []))

        class LockedCon:
            def execute(self, sql, *args):
                if sql.startswith("REPLACE"):
                    raise sqlite3.OperationalError("database is locked")
                return sqlite3.connect(":memory:").execute("SELECT NULL, NULL WHERE 0")

            def commit(self):
                pass
        g["_db"] = lambda: LockedCon()
        calls.clear()
        data = _with_warnings(lambda: dict(r=_get("lawService.do", dict(MST="2"), 3600, valid=_has_basic_info)[0]))
        b = len(calls) == 1 and any("저장하지 못함" in w for w in data.get("lawkit_warnings", []))
        g["_db"] = old["db"]
        good = tmp / "ok"
        g["CACHE_DIR"] = good
        _CACHE_SCRUB["done"] = False
        broken = json.dumps({"법령": {"기본정보": {"법령명_한글": "예시법"}}}, ensure_ascii=False).encode().replace("예시".encode(), b"\xff\xfe")
        urllib.request.urlopen = lambda url, timeout=None: (calls.append(1), _FakeResp(broken))[1]
        calls.clear()
        data = _with_warnings(lambda: dict(r=_get("lawService.do", dict(MST="3"), 3600)[0]))
        data2 = _with_warnings(lambda: dict(r=_get("lawService.do", dict(MST="3"), 3600)[0]))
        c = ("�" in data["r"]["법령"]["기본정보"]["법령명_한글"] and any("U+FFFD" in w for w in data.get("lawkit_warnings", []))
             and len(calls) == 2 and "lawkit_warnings" in data2)
        bad = tmp / "bad"
        bad.mkdir()
        (bad / "cache.sqlite").write_bytes(b"not a database " * 64)
        g["CACHE_DIR"] = bad
        _CACHE_SCRUB["done"] = False
        urllib.request.urlopen = lambda url, timeout=None: _FakeResp(b'{"LawSearch":{"totalCnt":"0","law":[]}}')
        txt = handle_rpc(json.dumps(dict(jsonrpc="2.0", id=9, method="tools/call", params=dict(name="law_versions", arguments=dict(name="예시법")))))["result"]["content"][0]["text"]
        d = txt.startswith("[lawkit 오류]") and "[lawkit 경고] 캐시를 열지 못해" in txt
        return a and b and c and d
    finally:
        g["CACHE_DIR"], g["_db"] = old["CACHE_DIR"], old["db"]
        urllib.request.urlopen = old["urlopen"]
        _CACHE_SCRUB["done"] = old["done"]
        if old_env is None:
            os.environ.pop("LAW_OC", None)
        else:
            os.environ["LAW_OC"] = old_env
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _unit_v034_args():
    """F11: MCP 인자 검사."""
    c = _check_args
    a = c("law_grep", dict(name="부가가치세법", keywords="공제하지"))["keywords"] == ["공제하지"]
    b = _raises(c, "law_versions", dict(name="x", refresh="false")) and _raises(c, "nts_pack", dict(ids=["1"], out="a.md", full="false"))
    d = "efYd" not in c("law_article", dict(name="x", jo="제1조", efYd="")) and "efYd" not in c("ordin_article", dict(name="x", efYd=None))
    w = _with_warnings(lambda: dict(r=c("law_article", dict(name="x", jo="제1조", efyd="20250101", foo=1))))
    ws = w.get("lawkit_warnings", [])
    e = ("필수" in _catch(c, "law_article", dict(name="x")) and w["r"].get("efYd") == "20250101" and "efyd" not in w["r"] and "foo" not in w["r"]
         and any("efyd를 efYd로 받음" in x for x in ws) and any("모르는 인자 foo는 무시함" in x for x in ws))
    f = _raises(c, "nts_search", dict(query="x", page=0)) and c("nts_search", dict(query="x", display="5"))["display"] == 5
    h = c("nts_pack", dict(ids=[200000000000013380], out="a.md"))["ids"] == ["200000000000013380"] and _raises(c, "nts_search", dict(query="x", scope="all"))
    i = handle_rpc(json.dumps(dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="law_versions", arguments=dict(name="x", refresh="false")))))["result"]["isError"] is True
    return a and b and d and e and f and h and i


def _unit_v034_misc():
    """F8·F9·F10·F13·F15·F18."""
    g = globals()
    old = g["law_article"]
    try:
        g["law_article"] = lambda **k: dict(ok=1)
        r = law_articles([dict(name="x", jo="제1조", efYd="20250101")])
        a = list(r)[:4] == ["requested_count", "succeeded_count", "failed_count", "all_requests_succeeded"]
    finally:
        g["law_article"] = old
    init = handle_rpc(json.dumps(dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2025-06-18"))))["result"]
    b = init["serverInfo"]["version"] == __version__ and "nts_pack" in init.get("instructions", "") and "미확인" in init["instructions"]
    kst = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    c = (_today() == kst and _today(datetime(2026, 12, 31, 15, 30, tzinfo=timezone.utc)) == "20270101"
         and _today(datetime(2026, 12, 31, 14, 59, tzinfo=timezone.utc)) == "20261231")
    d = _workers("0") == 1 and _workers("-1") == 1 and _workers("abc") == 6 and _workers("99") == 16 and _workers(" 4 ") == 4
    e = "a | b" in _nts_strip("<table><tr><td>a</td><td>b</td></tr></table>") and "a | b" in _nts_strip("<TABLE><TR><TD>a</TD ><TD>b</Td></TR></TABLE>")
    f = _front(dict(x=1, y=2, note="n"), "note", "zz") == dict(note="n", x=1, y=2) and list(_front(dict(x=1, note="n"), "note")) == ["note", "x"]
    docs = (nts_pack.__doc__, __doc__) if sys.flags.optimize < 2 else ()  # -OO로 돌리면 docstring이 없다(2026-12-06 리뷰 V11)
    h = ("병렬" in _TOOL_BY_NAME["law_articles"]["description"] and "순차" not in _TOOL_BY_NAME["law_articles"]["description"]
         and all("요지·회신 앞부분" in x for x in (_TOOL_BY_NAME["nts_pack"]["description"],) + docs) and (not docs or "실 API 2건" in __doc__))
    import io, contextlib
    ends = []
    for args in ((0,), (0, "이유"), (2,), (1, "이유")):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = _selftest_end(*args)
        ends.append((code, buf.getvalue().strip().splitlines()[-1].split(":")[0]))
    i = ends == [(0, "selftest OK"), (0, "selftest SKIP"), (1, "selftest FAIL"), (1, "selftest FAIL")]
    return a and b and c and d and e and f and h and i


def _unit_v033():
    """0.3.3: Korean Law MCP를 주소(?oc=)·헤더로 등록했거나 이름을 다르게 등록해도 키를 찾는다.
    안내문 예시·자리표시·다른 서버의 값·Authorization(직접 운영 서버의 접근 토큰일 수 있음)·직접 운영 서버 항목의 헤더(게이트웨이 키일 수 있음)는 키가 아니다. 0.3.2가 찾던 키가 있으면 그 키가 먼저다."""
    f = _oc_from_config
    G = "https://mcp.gomdori.app/law"
    a = (f({"mcpServers": {"korean-law": {"type": "http", "url": G + "?profile=lite&oc=FAKEKEY_A1"}}}) == ("FAKEKEY_A1", "korean-law(주소)")
         and f({"mcpServers": {"law": {"command": "npx", "args": ["-y", "mcp-remote", G + "?OC=FAKEKEY_A2"]}}}) == ("FAKEKEY_A2", "law(주소)")
         and f({"mcpServers": {"law": {"url": "https://korean-law-mcp.fly.dev/mcp?oc=FAKEKEY_A3"}}}) == ("FAKEKEY_A3", "law(주소)"))
    c = (f({"projects": {"/p": {"mcpServers": {"klaw": {"command": "npx", "args": ["-y", "korean-law-mcp@4.15.43"], "env": {"LAW_OC": "FAKEKEY_C3"}}}}}}) == ("FAKEKEY_C3", "klaw")
         and f({"mcpServers": {"klaw": {"command": "C:\\npm\\korean-law-mcp.cmd", "env": {"LAW_OC": "FAKEKEY_C4"}}}}) == ("FAKEKEY_C4", "klaw"))
    d = (f({"mcpServers": {"korean-law": {"type": "http", "url": G, "headers": {"X-API-Key": "FAKEKEY_D1", "apikey": "FAKEKEY_D2"}}}}) == ("FAKEKEY_D2", "korean-law(헤더)")
         and f({"mcpServers": {"korean-law": {"type": "http", "url": G, "headers": {"x-law-oc": "FAKEKEY_D3"}}}}) == ("FAKEKEY_D3", "korean-law(헤더)")
         and f({"mcpServers": {"law": {"command": "npx", "args": ["mcp-remote", G, "--header", "apikey:FAKEKEY_D4"]}}}) == ("FAKEKEY_D4", "law(헤더)")
         and f({"mcpServers": {"korean-law": {"url": G + "?oc=FAKEKEY_D5", "headers": {"apikey": "FAKEKEY_D6"}}}}) == ("FAKEKEY_D6", "korean-law(헤더)"))
    e = (f({"mcpServers": {"korean-law": {"type": "http", "url": "https://law.example.com/mcp", "headers": {"Authorization": "Bearer FAKEKEY_E1"}}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"type": "http", "url": G, "headers": {"apikey": "${user_config.api_key}"}}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"url": G + "?oc=honggildong"}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"url": G + "?oc=%3C%EB%B3%B8%EC%9D%B8%ED%82%A4%3E"}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"headers": {"apikey": "your-api-key"}}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"url": G + "?doc=1"}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"url": "http://[bad?oc=FAKEKEY_E2"}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"args": 5, "headers": [], "url": 3}}}) == (None, None))
    g = (f({"mcpServers": {"other": {"url": "https://example.com/x?oc=FAKEKEY_G1"}}}) == (None, None)
         and f({"mcpServers": {"gw": {"url": "https://gw.example.com/mcp?upstream=" + G, "headers": {"apikey": "FAKEKEY_G2"}}}}) == (None, None)
         and f({"mcpServers": {"lawyer": {"url": "https://mcp.gomdori.app/lawyer?oc=FAKEKEY_G3"}}}) == (None, None)
         and f({"mcpServers": {"notes": {"command": "node", "args": ["/home/u/korean-law-mcp-notes/index.js"], "env": {"LAW_OC": "FAKEKEY_G4"}}}}) == (None, None))
    k = (f({"mcpServers": {"korean-law": {"type": "http", "url": "https://law.myorg.example/mcp", "headers": {"apikey": "FAKEKEY_K1"}}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"command": "npx", "args": ["mcp-remote", "https://law.myorg.example/mcp", "--header", "x-api-key:FAKEKEY_K2"]}}}) == (None, None)
         and f({"mcpServers": {"korean-law": {"url": "https://law.myorg.example/mcp?oc=FAKEKEY_K3", "headers": {"apikey": "FAKEKEY_K4"}}}}) == ("FAKEKEY_K3", "korean-law(주소)")
         and f({"mcpServers": {"law": {"command": "npx", "args": ["mcp-remote", G, "--header", "apikey:${KLAW_KEY}"], "env": {"KLAW_KEY": "FAKEKEY_K5"}}}}) == ("FAKEKEY_K5", "law(헤더)")
         and f({"mcpServers": {"law": {"command": "npx", "args": ["mcp-remote", G, "--header", "apikey:${NOPE}"], "env": {"KLAW_KEY": "FAKEKEY_K6"}}}}) == (None, None))
    h = (f({"mcpServers": {"aaa": {"args": ["korean-law-mcp"], "env": {"LAW_OC": "FAKEKEY_H1"}}, "korean-law": {"env": {"LAW_OC": "FAKEKEY_H2"}}}}) == ("FAKEKEY_H2", "korean-law")
         and f({"mcpServers": {"korean-law": {"url": G + "?oc=FAKEKEY_H3"}, "lawkit": {"env": {"LAW_OC": "FAKEKEY_H4"}}}}) == ("FAKEKEY_H4", "lawkit")
         and f({"mcpServers": {"law": {"url": G + "?oc=FAKEKEY_H5"}}, "projects": {"/p": {"mcpServers": {"korean-law": {"env": {"LAW_OC": "FAKEKEY_H6"}}}}}}) == ("FAKEKEY_H6", "korean-law"))
    return a and c and d and e and g and h and k


def _unit_v032():
    """0.3.2: AGENTS.override.md 거부, 설정의 공백·$VAR 값은 키 아님, JSON 아닌 행은 키 글자를 가림, 캐시 검사 세 갈래."""
    a = _pack_path_bad(pathlib.Path("/x/sub/AGENTS.override.md")) is not None and _pack_path_bad(pathlib.Path("/x/sub/agents.OVERRIDE.md")) is not None
    b = (_oc_from_config({"mcpServers": {"korean-law": {"env": {"LAW_OC": "   "}}, "lawkit": {"env": {"LAW_OC": "$LAW_OC"}}}}) == (None, None)
         and _oc_from_config({"mcpServers": {"lawkit": {"env": {"LAW_OC": " FAKEKEY_X1 "}}}}) == ("FAKEKEY_X1", "lawkit"))
    old = os.environ.get("LAW_OC")
    g = globals()
    old_db = g["_db"]
    try:
        os.environ["LAW_OC"] = "abcd1234"
        c = _scrub_oc('{"a":"abcd1234","b":') == '{"a":"***","b":' and _scrub_oc('{"a":"abcd1234"}') == '{"a":"***"}'
        d = True
        for rows, want in ((['{"u":"x?OC=***&y"}'], True), (['{"u":"x\\nabcd1234"}'], False), (['{"u":"y?oc=ZZ9&z"}'], False), (['{"doc=1":"TOC=2"}'], True)):
            con = sqlite3.connect(":memory:")
            con.execute("CREATE TABLE c (k TEXT PRIMARY KEY, t REAL, v TEXT)")
            con.executemany("INSERT INTO c VALUES (?, 0, ?)", [(str(n), v) for n, v in enumerate(rows)])
            g["_db"] = lambda con=con: con
            d &= _cache_key_free() is want
        return a and b and c and d
    finally:
        g["_db"] = old_db
        if old is None:
            os.environ.pop("LAW_OC", None)
        else:
            os.environ["LAW_OC"] = old


def _unit_checks(return_failed=False):
    checks = [
        ("0.3.4 참조 조문의 법령(시행령 속 '법'·시행규칙 속 '영'·「」·같은 법·이어진 인용·부칙 조)과 위임 문구 전체", _unit_v034_refs),
        ("0.3.4 예규 검색 오류 응답은 0건이 아니라 오류, 안건번호가 같은 다른 예규를 합치지 않음", _unit_v034_nts),
        ("0.3.4 판 목록(법령·조례) 페이지 사이 중복·누락은 한 번 새로 받고, 두 번 같으면 중복만 빼고 경고, 다르면 오류", _unit_v034_pages),
        ("0.3.4 기준일 판 선택(시행일·공포일·MST 순 최신), 판 사이 경고 없음", _unit_v034_pub_order),
        ("0.3.4 캐시가 깨지거나 못 써도 조회는 하고 경고, 쓰기 실패로 다시 요청하지 않음, 깨진 글자 경고·미저장", _unit_v034_cache),
        ("0.3.4 MCP 인자 검사(문자열 하나→배열, \"false\" 거부, efYd \"\"=생략, 필수 인자, 대소문자만 틀린 인자는 받고 모르는 인자는 빼고 경고, page≤0)", _unit_v034_args),
        ("0.3.4 결과 앞쪽 요약 칸·instructions·버전·동시 요청 수·한국 날짜·표 칸 구분·도구 설명·selftest 마지막 줄", _unit_v034_misc),
        ("0.3.3 Korean Law MCP 주소(?oc=)·헤더·다른 이름 항목에서 인증키 찾기", _unit_v033),
        ("0.3.2 보완(AGENTS.override.md·설정 공백 값·JSON 아닌 행·캐시 검사)", _unit_v032),
        ("_jo 정상 경계", lambda: _jo("제1조") == "000100" and _jo("제100조의2") == "010002" and _jo("103의30") == "010330" and _jo("010330") == "010330"),
        ("_jo 비정상 거부", lambda: all(_raises(_jo, s) for s in ["제1조abc", "제1조제2항", "1.5", "제0조", "제12345조"])),
        ("_efyd 검증", lambda: _efyd("2026-01-02") == "20260102" and _raises(_efyd, "0102")),
        ("eflaw 연혁 검색은 nw=1,2,3 명시(현행만 오는 것 방지)", lambda: _search_params("eflaw", "법인세법", 2) == dict(target="eflaw", query="법인세법", display=PAGE, nw="1,2,3", page=2) and "nw" not in _search_params("law", "법인세법")),
        ("조례 판 선택: 기준일·같은 시행일 여러 판·폐지·일괄폐지·폐지 판만·제정 전·통합 후 새 조례·폐지 기록 없는 옛 ID", _ordin_unit_select),
        ("조례 부칙 시행일 문구 찾기(꺾쇠·괄호·하이픈·머리 없는 부칙, 한 문장 여러 날짜, 공포 후 N개월)", _ordin_unit_pending),
        ("조례 조 번호는 본문 머리 우선(조문번호 필드가 어긋난 판)", _ordin_unit_no_check),
        ("조례 판 건너뛰기는 자기 부칙(공포번호)의 시행 문구가 모두 기준일 뒤일 때만(김제·장수·순창·수원 모양)", _ordin_unit_skip),
        ("조례 조문번호 파싱(000402→제4조의2)", lambda: _ordin_no({"조문번호": ["000402", "000402"]}) == (4, 2) and _ordin_no({"조문번호": "12", "조문가지번호": "3"}) == (12, 3)),
        ("응답 속 OC=값 링크를 가림(키 단독 문자열·OC=***·TOC= 같은 본문은 그대로)", lambda: _scrub_oc('{"l":"/DRF/lawService.do?OC=ab12&target=law","t":"ab12","m":"?OC=***&x","n":"TOC=5mg"}') == '{"l":"/DRF/lawService.do?OC=***&target=law","t":"ab12","m":"?OC=***&x","n":"TOC=5mg"}'),
        ("인코딩 앞뒤·이중 인코딩·JSON 숫자 꼴도 가림, 값 속 %는 %26에서만 끊음", lambda: _scrub_oc('%3FOC%3Dab12%26x \\u003fOC=ab12 OC%253Dab12%2526y {"OC":123} ?OC=ab%40cd&z %253FOC%253Dab12 {"OC":"a\\"b"}')
            == '%3FOC%3D***%26x \\u003fOC=*** OC%253D***%2526y {"OC":"***"} ?OC=***&z %253FOC%253D*** {"OC":"***"}'),
        ("소문자·인코딩·JSON 필드 꼴 OC도 가림(\\u0026OC=·oc=·OC%3D·%26OC%3D·\"OC\":)", lambda: _scrub_oc('a\\u0026OC=ab12\\u0026b oc=ab12& x?OC%3Dab12%26y z%26OC%3Dab12 {"OC":"ab12"} doc=1')
            == 'a\\u0026OC=***\\u0026b oc=***& x?OC%3D***%26y z%26OC%3D*** {"OC":"***"} doc=1'),
        ("캐시의 OC=키 가림: 처음 열 때 전체, 그 뒤엔 새로 쓴 행(옛 버전이 다시 써도), 하루에 한 번 전체", _unit_cache_scrub),
        ("캐시에서 꺼낸 값도 가림, 시각이 미래인 캐시 행은 안 씀", _unit_read_scrub),
        ("nts_pack 결과는 있는 폴더의 .md에만, 숨김·네트워크·장치 경로와 남의 파일 덮어쓰기는 거부", _unit_pack_out),
        ("설정에서 인증키 찾기: korean-law·lawkit 항목, 사용자·기본(local) 범위, ${…} 자리표시와 형식 오류는 건너뜀", lambda: _oc_from_config({"mcpServers": {"lawkit": {"env": {"LAW_OC": "k1"}}}}) == ("k1", "lawkit")
            and _oc_from_config({"mcpServers": {"korean-law": {"env": {"LAW_OC": "${LAW_OC}"}}}, "projects": {"/p": {"mcpServers": {"korean-law": {"env": {"LAW_OC": "k2"}}}}}}) == ("k2", "korean-law")
            and _oc_from_config({"mcpServers": {"korean-law": "x", "lawkit": {"env": []}}, "projects": []}) == (None, None) and _oc_from_config([]) == (None, None)),
        ("키 글자 가림: 숫자만인 키 제외, 단어 속 키는 그대로, 인코딩 뒤 키는 가림, JSON을 깨면 취소", _unit_known_oc),
        ("Windows 환경변수 저장소에서 키 읽기(사용자 먼저, %VAR% 확장, 없거나 막히면 다음 곳), 상태 표시는 값 없이, Store판 설정 위치, 경로의 홈·Packages 가림", _unit_win_env),
        ("0.3.0이 덜 가린 OC=***%40… 마저 가림, 값 속 JSON 이스케이프(\\u0046·\\/)도 가림, 지수 숫자 JSON 유지, 가린 값은 그대로", lambda: _scrub_oc('?OC=***%40cd&x {"OC":1e5} ?OC=***&y OC%3D***%26 ?OC=\\u0046ab12&z {"u":"?OC=ab\\/cd\\u0026q"}') == '?OC=***&x {"OC":"***"} ?OC=***&y OC%3D***%26 ?OC=***&z {"u":"?OC=***\\u0026q"}'),
        ("meta 시각이 미래·NULL·글자여도 캐시 검사가 멈추지 않음", _unit_meta_scrub),
        ("캐시 행이 JSON이 아니면 다시 받아 가린 값으로 바꿈", _unit_read_bad_json),
        ("공개 URL에 인증키 없음", lambda: "OC=" not in _public_url("lawService.do", dict(target="law", MST="1", JO="000100"))),
        ("MCP initialize 미지원 버전 협상", lambda: handle_rpc(json.dumps(dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2099-01-01"))))["result"]["protocolVersion"] == SUPPORTED_PROTOCOLS[0]),
        ("MCP parse error -32700", lambda: handle_rpc("{bad")["error"]["code"] == -32700),
        ("MCP 배열 요청 -32600", lambda: handle_rpc("[1,2]")["error"]["code"] == -32600),
        ("MCP 알림 무응답", lambda: handle_rpc(json.dumps(dict(jsonrpc="2.0", method="notifications/initialized"))) is None),
        ("MCP unknown tool → isError", lambda: handle_rpc(json.dumps(dict(jsonrpc="2.0", id=2, method="tools/call", params=dict(name="nope", arguments={}))))["result"]["isError"] is True),
    ]
    failed = 0
    for label, fn in checks:
        try:
            r = bool(fn())
        except Exception as e:
            r = False
            label += f" ({e})"
        failed += not r
        print(("PASS " if r else "FAIL ") + label)
    return failed if return_failed else failed == 0


def _raises(fn, *a):
    try:
        fn(*a)
        return False
    except (ValueError, LookupError):
        return True


def _quick_checks():
    """설치 확인용 실호출 2건(법령 1, 예규 검색 1)과 캐시 키 검사. 현행 문언이나 국세청 사이트에 묶이지 않은 것만(2026-12-06 리뷰 R3)."""
    return [
        ("법령 조문: 부가가치세법 제60조, 기준일 생략 = 오늘까지 시행된 판의 시행일 본문", lambda: (lambda r: r["requestedDate"] == _today() and r["efYd"] <= r["requestedDate"] and r["source_metadata_matched"] and "target=eflaw" in r["source"])(law_article("부가가치세법", "제60조"))),
        ("국세청 예규 제목 검색: 가지급금 1건 이상", lambda: nts_search("가지급금", scope="title", display=5)["totals"]["title"] > 0),
        ("캐시 전체에 인증키 없음(가리개 재적용·아는 키 글자·가리지 않은 OC= 꼴 세 가지로 봄)", _cache_key_free),
    ]


def _live_checks():
    checks = [
        ("시행일 본문에 늦게 공포된 개정이 합쳐져 옴: 부가가치세법 제60조③ 2026-01-02 판에 '공급가액의 4퍼센트'(2025-12-23 공포 개정, 0.3.4에서 판 사이 경고를 뺀 근거)",
         lambda: (lambda x: "공급가액의 4퍼센트" in x[x.find("③"):x.find("④")])(law_article("부가가치세법", "제60조", "20260102")["articles"][0]["text"])),
        ("법인세법 제73조에 비영업대금 25%", lambda: "100분의 25" in law_article("법인세법", "제73조")["articles"][0]["text"]),
        ("지방세법 제103조의30 미러링 10%", lambda: "100분의 10" in law_article("지방세법", "제103조의30")["articles"][0]["text"]),
        ("시행규칙 제43조 2026.1.2 개정 부칙 = 직제 명칭 정비 (require+keywords)", lambda: any("재정경제부" in r["text"] for r in law_addenda("법인세법 시행규칙", keywords=["직제", "적용례"], require=["제43조"], last=8)["addenda"])),
        ("부가가치세법 본문 grep: 등록 전 매입세액", lambda: any(a["jo"] == "제39조" for a in law_grep("부가가치세법", ["등록", "공제하지"], mode="all")["articles"])),
        ("시행규칙 제43조 2025-12-31 시행판은 '기획재정부령'(과거 판 선택)", lambda: "기획재정부령" in law_article("법인세법 시행규칙", "제43조", "20251231")["articles"][0]["text"]),
        ("law_grep efYd도 과거 판을 훑음", lambda: law_grep("법인세법 시행규칙", ["기획재정부령으로 정하는 당좌대출이자율"], efYd="20251231")["matched"] >= 1),
        ("연혁 페이지네이션: 법인세법 50건 초과", lambda: law_versions("법인세법")["count"] > 50),
        ("법인세법 시행령 제89조 참조 추적에 제88조", lambda: any(r["jo"] == "제88조" for r in law_refs("법인세법 시행령", "제89조")["refs"])),
        ("JO 조회 시 장·절 단위 제외(법인세법 제71조 제목)", lambda: law_article("법인세법", "제71조")["articles"][0]["title"] == "징수 및 환급"),
        ("국세청 예규 본문 검색이 제목 검색보다 넓음(가지급금)", lambda: (lambda r: r["totals"]["body"] > r["totals"]["title"] > 0 and any("body" in i["matched"] and "title" not in i["matched"] for i in r["items"]) and all(i["ntstDcmId"] for i in r["items"]))(nts_search("가지급금", display=50))),
        ("예규 본문 검색 여러 단어 = AND(외국자회사 익금불산입 ≤ 외국자회사 단독)", lambda: (lambda r: isinstance(r["totals"]["body"], int) and 0 < r["totals"]["body"] <= r["totals"]["body_per_term"]["외국자회사"])(nts_search("외국자회사 익금불산입", scope="body"))),
        ("흔한 단어는 AND에서 빠지고 note에 남음(가지급금 642건)", lambda: "AND에서 뺌" in nts_search("가지급금 인정이자", scope="body")["note"]),
        ("예규 요약표에 사실관계가 뽑힘(서면-2024-법규국조-3783)", lambda: "A법인은 해외소재 지주회사" in (lambda p: (nts_pack(["200000000000013380"], p), open(p, encoding="utf-8").read())[1])(str(_selftest_dir() / "selftest_triage.md"))),
        ("조문 기준일 생략: 오늘까지 시행된 판의 시행일 본문", lambda: (lambda r: r["requestedDate"] == _today() and r["efYd"] <= r["requestedDate"] and r["source_metadata_matched"] and "target=eflaw" in r["source"])(law_article("부가가치세법", "제60조"))),
        ("조례 기준일 판: 서울특별시 시세 감면 조례 2020-06-01 → 2019-09-26 시행판(일련번호 1409875)", lambda: (lambda r: r["mst"] == "1409875" and r["efYd"] == "20190926" and "시각장애인" in r["articles"][0]["text"])(ordin_article("서울특별시 시세 감면 조례", "제3조", "20200601"))),
        ("조례 판 목록: 옛 이름 판까지 한 ID로 묶음(서울 시세 감면 조례 50판 초과)", lambda: (lambda r: r["count"] > 50 and len(r["ids"]) == 1 and any(_ordin_norm(n) != _ordin_norm("서울특별시 시세 감면 조례") for n in r["ids"][0]["names"]))(ordin_versions("서울특별시 시세 감면 조례"))),
        ("폐지 조례: 폐지일엔 실패, 전날은 폐지 전 판(광주광역시 시세 감면 조례)", lambda: _raises(ordin_article, "광주광역시 시세 감면 조례", "제1조", "20260701") and ordin_article("광주광역시 시세 감면 조례", "제1조", "20260630")["efYd"] < "20260701"),
        ("조 생략 → 목차(서울 시세 감면 조례 2025-12-31 판에 제4조의2)", lambda: any(t["label"] == "제4조의2" for t in ordin_article("서울특별시 시세 감면 조례", efYd="20251231")["toc"])),
        ("부칙 시행일 단서: 서울 시세 감면 조례 제5조 2020-10-01 → 경고와 개정 전 판(2019-09-26) 문언", lambda: (lambda r: r["mst"] == "1518263" and not r["in_force_text_verified"] and r["prior_article"]["efYd"] == "20190926" and "제146조제2항" in (r["prior_article"]["text"] or "") and "제146조제3항" in r["articles"][0]["text"])(ordin_article("서울특별시 시세 감면 조례", "제5조", "20201001"))),
        ("ID가 다른 옛 조례 안내: 광주 시세 감면 조례 2005-01-01 → 광주광역시세감면조례", lambda: "광주광역시세감면조례" in _catch(ordin_article, "광주광역시 시세 감면 조례", "제1조", "20050101")),
        ("부칙상 늦게 시행되는 판 건너뜀: 수원시 시세 감면 조례 2019-06-01 → 2019-01-01 판(2019-05-17 판은 부칙상 2019-07-01 시행)", lambda: (lambda r: r["mst"] == "1378546" and r["skipped_versions"][0]["mst"] == "1394609")(ordin_article("수원시 시세 감면 조례", "제2조", "20190601"))),
        ("같은 날 공포된 다른 판의 늦은 시행일로 건너뛰지 않음: 김제시 시세 감면 조례 제5조 2023-12-20 → 2023-12-19 판(제1628호)·경고·개정 전 판", lambda: (lambda r: r["mst"] == "1883613" and not r["in_force_text_verified"] and r["prior_article"]["efYd"] == "20221219")(ordin_article("김제시 시세 감면 조례", "제5조", "20231220"))),
        ("문장 중간 부칙 조 제목·공포 후 N일: 순창군 군세 감면 조례 제4조 2023-12-20 → 2023-12-15 판(부칙상 2024-01-05 시행) 건너뜀", lambda: (lambda r: r["mst"] == "1703813" and r["skipped_versions"][0]["mst"] == "1884693")(ordin_article("순창군 군세 감면 조례", "제4조", "20231220"))),
        ("뒤 판 부칙상 먼저 시행된 조: 세종특별자치시 시세 감면 조례 제3조 2022-12-25 → 앞 판·경고·later_article(제3조 삭제)", lambda: (lambda r: r["mst"] == "1701279" and not r["in_force_text_verified"] and "삭제" in (r["later_article"]["text"] or ""))(ordin_article("세종특별자치시 시세 감면 조례", "제3조", "20221225"))),
        ("법제처 시행일자보다 부칙이 이른 판: 인천광역시 중구 구세 감면 조례 제7조 2023-12-28 → 2023-12-26 공포 판(부칙 공포한 날, 제4·6조만 2024-01-01)", lambda: (lambda r: r["mst"] == "1887953" and r["efYd"] == "20231226" and r["in_force_text_verified"])(ordin_article("인천광역시 중구 구세 감면 조례", "제7조", "20231228", "2182433"))),
        ("일괄개정 부칙의 조 번호를 믿지 않음: 구리시 시세감면 조례 제4조 2024-05-10 → 경고·false(바뀐 조는 제4조뿐, 부칙은 '제1조부터 제6조까지 … 2024년 5월 17일부터')", lambda: (lambda r: not r["in_force_text_verified"])(ordin_article("구리시 시세감면 조례", "제4조", "20240510", "2038212"))),
        ("일괄개정 판에서 안 바뀐 조는 그대로 확인: 구리시 시세감면 조례 제2조 2024-05-10", lambda: (lambda r: r["in_force_text_verified"])(ordin_article("구리시 시세감면 조례", "제2조", "20240510", "2038212"))),
        ("다른 조례 부칙으로 고친 판은 그 부칙의 '부칙 제K조' 시행일로: 삼척시 시세 감면 조례 제8조 2026-03-28 → 2025-10-10 판, 2026-03-31 → 2026-03-27 공포 판(행정기구 조례 부칙 제2조, 2026-03-31 시행)", lambda: (lambda a, b: a["mst"] == "2077663" and a["in_force_text_verified"] and b["mst"] == "2117095" and b["in_force_text_verified"])(ordin_article("삼척시 시세 감면 조례", "제8조", "20260328", "2230317"), ordin_article("삼척시 시세 감면 조례", "제8조", "20260331", "2230317"))),
        ("일괄개정조례 부칙(단서가 이 조례 조인지 미확인)이면 법제처 시행일자를 따름: 부산광역시 부산진구 구세 감면 조례 제4조 2024-05-20 → 앞 판·경고·later_article(일괄개정조례 제2조, 단서 2024-05-31)", lambda: (lambda r: r["mst"] == "1878427" and not r["in_force_text_verified"] and r["later_article"]["mst"] == "1923379")(ordin_article("부산광역시 부산진구 구세 감면 조례", "제4조", "20240520"))),
        ("별지 서식만 적은 단서로 판 시행일을 앞당기지 않음: 경상북도 도세 징수조례 시행규칙 제4조 2021-10-01 → 2019-05-02 판(2021-08-30 판은 2022-02-03 시행)", lambda: (lambda r: r["mst"] == "1392979" and r["in_force_text_verified"])(ordin_article("경상북도 도세 징수조례 시행규칙", "제4조", "20211001"))),
        ("부칙 조 제목 【】: 울산광역시 동구 구세 감면 조례 제2조 2009-12-20 → 2009-12-17 공포 판 건너뜀(부칙 2010-01-01)", lambda: (lambda r: r["mst"] == "675801")(ordin_article("울산광역시 동구 구세 감면 조례", "제2조", "20091220", "2100904"))),
        ("시행일자 99991231 판은 부칙 시행일로: 강남구 구세 감면 조례 2008-06-01 → 2008-05-09 공포 판", lambda: (lambda r: r["mst"] == "1044582" and r["efYd"] == "20080509")(ordin_article("서울특별시 강남구 구세 감면 조례", "제5조", "20080601", "2142464"))),
        ("조문번호 필드가 어긋난 판: 강남구 구세 감면 조례 2008-04-01 제5조 → 본문 머리 '제5조'", lambda: (lambda r: r["mst"] == "1044581" and r["articles"][0]["text"].startswith("제5조(노인복지시설"))(ordin_article("서울특별시 강남구 구세 감면 조례", "제5조", "20080401", "2142464"))),
        ("캐시 전체에 인증키 없음(가리개 재적용·아는 키 글자·가리지 않은 OC= 꼴 세 가지로 봄)", _cache_key_free),
    ]
    return _run_checks(checks)


def _run_checks(checks):
    """실 API 검사를 돌리고 실패 건수를 돌려준다."""
    failed = 0
    for label, fn in checks:
        try:
            r = bool(fn())
            print(("PASS " if r else "FAIL ") + label)
        except Exception as e:
            r = False
            print(f"ERR  {label}: {type(e).__name__}: {str(e)[:160]}")
        failed += not r
    return failed


def _selftest_end(failed, skip=None):
    """마지막 줄: selftest OK / selftest SKIP: 이유 / selftest FAIL: n건. 종료 코드 OK·SKIP 0, FAIL 1."""
    if failed:
        print(f"selftest FAIL: {failed}건 실패(위 FAIL·ERR 줄)")
        return 1
    if skip:
        print(f"selftest SKIP: {skip}. 오프라인 단위검사는 모두 통과, 실 API 검사는 안 함")
        return 0
    print("selftest OK")
    return 0


def selftest(full=False):
    print("[1/3] 오프라인 단위검사")
    failed = _unit_checks(return_failed=True)
    print("[2/3] 네트워크 preflight")
    try:
        _oc()
    except ConfigError as e:
        return _selftest_end(failed, "인증키를 찾지 못함. " + str(e))
    try:
        urllib.request.urlopen("https://www.law.go.kr/DRF/", timeout=15)
        print("PASS law.go.kr 연결")
    except Exception as e:
        return _selftest_end(failed, f"law.go.kr에 연결하지 못함({type(e).__name__}). 네트워크·프록시를 확인")
    if full:
        print("[3/3] 실 API 회귀 검사 전체(기준선 사건 기반, 법 개정·사이트 점검으로 실패할 수 있음)")
        failed += _live_checks()  # 실패 건수를 그대로 센다(2026-12-06 리뷰 V10)
    else:
        print("[3/3] 실 API 검사(법령 1건·예규 검색 1건·캐시 키 검사, 전체는 --selftest-full)")
        failed += _run_checks(_quick_checks())
    return _selftest_end(failed)


def main(argv=None):
    # 모든 모드에서 출력은 UTF-8(Windows cp949 콘솔·파이프에서 한글·기호로 죽지 않게, 2026-12-06 리뷰 F6)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if sys.version_info < MIN_PY:  # 멈추지 않는다. 0.3.3까지 3.10 미만에서 돌던 MCP 서버가 업데이트로 뜨지 않게 되면 안 된다(2026-12-06 리뷰 V3)
        print(f"[lawkit 경고] lawkit은 Python {MIN_PY[0]}.{MIN_PY[1]} 이상을 기준으로 합니다(지금 {sys.version.split()[0]}). 오류가 나면 새 Python으로 다시 실행하세요.", file=sys.stderr)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mcp", action="store_true"); ap.add_argument("--selftest", action="store_true"); ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--selftest-full", action="store_true", help="실 API 회귀 검사 전체(법 개정·사이트 점검으로 실패할 수 있음)")
    ap.add_argument("--version", action="version", version=f"lawkit {__version__}")
    ap.add_argument("--check-key", action="store_true", help="인증키를 찾을 수 있는지만 확인(값은 출력하지 않음)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("article"); p.add_argument("name"); p.add_argument("jo"); p.add_argument("--efyd")
    p = sub.add_parser("addenda"); p.add_argument("name"); p.add_argument("--grep", nargs="*"); p.add_argument("--require", nargs="*"); p.add_argument("--last", type=int); p.add_argument("--limit", type=int, default=20)
    p.add_argument("--max-chars", type=int, default=4000)
    date_group = p.add_mutually_exclusive_group(); date_group.add_argument("--mst"); date_group.add_argument("--efyd")
    p = sub.add_parser("grep"); p.add_argument("name"); p.add_argument("keywords", nargs="+"); p.add_argument("--all", action="store_true"); p.add_argument("--efyd")
    p = sub.add_parser("versions"); p.add_argument("name")
    p = sub.add_parser("refs"); p.add_argument("name"); p.add_argument("jo"); p.add_argument("--efyd")
    p = sub.add_parser("pack"); p.add_argument("ids", nargs="+"); p.add_argument("--out", required=True); p.add_argument("--full", action="store_true")
    p = sub.add_parser("nts"); p.add_argument("query"); p.add_argument("--scope", default="both", choices=["both", "title", "body"]); p.add_argument("--display", type=int, default=20); p.add_argument("--page", type=int, default=1); p.add_argument("--sort", default="ddes", choices=["ddes", "dasc"])
    p = sub.add_parser("ordin"); p.add_argument("name"); p.add_argument("jo", nargs="?"); p.add_argument("--efyd"); p.add_argument("--ordin-id")
    p = sub.add_parser("ordin-versions"); p.add_argument("name")
    a = ap.parse_args(argv)
    if a.mcp:
        return serve_mcp()
    if a.check_key:
        _, where = _oc_source()
        print(f"FOUND 인증키 있음: {where}" if where else "MISSING 인증키 없음: LAW_OC 환경변수, Windows 사용자·시스템 환경변수, ~/.claude.json·데스크톱 앱 설정의 Korean Law MCP·lawkit 항목(env의 LAW_OC, apikey 등 헤더, 주소의 ?oc=) 모두 없음. Korean Law MCP를 플러그인·claude.ai 커넥터로 쓰거나 키 없이 썼다면 lawkit README의 MISSING 안내대로 lawkit 등록에 키를 한 번 넣으세요(채팅창에 붙여 넣지 말 것). Windows는 키를 Windows 사용자 환경변수 LAW_OC에 넣고 앱을 완전히 껐다 켜면 됩니다(설정 파일에 키가 남지 않음, README 「Windows 권장 설정」).")
        if not where:
            print("찾아본 곳(값은 표시 안 함):\n  " + "\n  ".join(_oc_report()))
        return 0 if where else 1
    if a.selftest or a.selftest_full:
        return selftest(full=a.selftest_full)
    _take_warnings()
    try:
        if a.cmd == "article": r = law_article(a.name, a.jo, a.efyd, a.refresh)
        elif a.cmd == "addenda": r = law_addenda(a.name, a.grep, a.require, a.last, a.limit, a.max_chars, refresh=a.refresh, mst=a.mst, efYd=a.efyd)
        elif a.cmd == "grep": r = law_grep(a.name, a.keywords, "all" if a.all else "any", a.efyd, refresh=a.refresh)
        elif a.cmd == "versions": r = law_versions(a.name, a.refresh)
        elif a.cmd == "refs": r = law_refs(a.name, a.jo, a.efyd, a.refresh)
        elif a.cmd == "pack": r = nts_pack(a.ids, a.out, a.full, a.refresh)
        elif a.cmd == "nts": r = nts_search(a.query, a.scope, a.display, a.page, a.sort, a.refresh)
        elif a.cmd == "ordin": r = ordin_article(a.name, a.jo, a.efyd, a.ordin_id, a.refresh)
        elif a.cmd == "ordin-versions": r = ordin_versions(a.name, a.refresh)
        else:
            ap.print_help(); return 2
    except (ConfigError, LookupError, ValueError, RuntimeError) as e:
        print(f"[lawkit 오류] {type(e).__name__}: {e}" + _warn_tail(_take_warnings()), file=sys.stderr); return 1
    w = _take_warnings()
    if w and isinstance(r, dict):
        r = dict(lawkit_warnings=w, **r)
    print(json.dumps(r, ensure_ascii=False, indent=1)); return 0


if __name__ == "__main__":
    sys.exit(main())
