import json
import os
import time

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

TARGET_URL = "https://www.algumon.com/n/deal"

NAV_TIMEOUT_MS = 60_000          # goto 대기 한도 (domcontentloaded 기준)
POST_LOAD_WAIT_MS = 4_000        # DOM 로드 후 렌더링/로그인 UI 반영 대기
MAX_NAV_ATTEMPTS = 2             # 페이지 접속 재시도 횟수
NAV_RETRY_DELAY_MS = 3_000       # 재시도 전 대기
CHALLENGE_WAIT_MS = 15_000       # "접속 확인" 페이지가 스스로 넘어가길 기다리는 최대 시간
CHALLENGE_POLL_MS = 1_500

DEFAULT_DOMAIN = "www.algumon.com"
SAME_SITE_ALIASES = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": None,
}


def normalize_cookies(raw_cookies, now=None):
    """Chrome 확장 등에서 내보낸 쿠키 JSON을 Playwright 형식으로 정리한다.

    반환값: (정리된 쿠키 목록, 통계 dict)
    쿠키 이름/값은 절대 로그로 내보내지 않는다.
    """
    if now is None:
        now = time.time()

    stats = {
        "total": 0,
        "added": 0,
        "expired_skipped": 0,
        "invalid_skipped": 0,
        "session_cookies": 0,
    }
    cleaned = []

    if not isinstance(raw_cookies, list):
        raise ValueError("SITE_COOKIES는 쿠키 배열(JSON list)이어야 합니다.")

    for c in raw_cookies:
        stats["total"] += 1
        if not isinstance(c, dict):
            stats["invalid_skipped"] += 1
            continue

        name = c.get("name")
        value = c.get("value")
        if not isinstance(name, str) or not name or value is None:
            stats["invalid_skipped"] += 1
            continue

        domain = c.get("domain")
        domain = domain.strip() if isinstance(domain, str) and domain.strip() else DEFAULT_DOMAIN
        path = c.get("path")
        path = path if isinstance(path, str) and path.startswith("/") else "/"

        cookie = {
            "name": name,
            "value": str(value),
            "domain": domain,
            "path": path,
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }

        same_site_raw = str(c.get("sameSite", "")).strip().lower()
        same_site = SAME_SITE_ALIASES.get(same_site_raw)
        if same_site:
            cookie["sameSite"] = same_site
            # SameSite=None은 Secure 쿠키에서만 유효하다.
            if same_site == "None":
                cookie["secure"] = True

        exp = c.get("expirationDate")
        if exp not in (None, "", 0, "0"):
            try:
                exp_val = int(float(exp))
            except (TypeError, ValueError):
                stats["invalid_skipped"] += 1
                continue
            if exp_val <= 0:
                stats["session_cookies"] += 1
            elif exp_val < now:
                stats["expired_skipped"] += 1
                continue
            else:
                cookie["expires"] = exp_val
        else:
            stats["session_cookies"] += 1

        cleaned.append(cookie)

    stats["added"] = len(cleaned)
    return cleaned, stats


def _short_exc(exc):
    text = str(exc).strip().splitlines()
    return f"{type(exc).__name__}: {text[0] if text else ''}"


def goto_with_retry(page, url):
    """domcontentloaded 기준으로 이동하고, 타임아웃/네트워크 오류는 재시도한다."""
    last_exc = None
    for attempt in range(1, MAX_NAV_ATTEMPTS + 1):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            status = resp.status if resp is not None else None
            print(f"[nav] 시도 {attempt}/{MAX_NAV_ATTEMPTS} 완료: HTTP {status} url={page.url}")
            return resp
        except (PlaywrightTimeoutError, PlaywrightError) as exc:
            last_exc = exc
            print(f"[nav] 시도 {attempt}/{MAX_NAV_ATTEMPTS} 실패: {_short_exc(exc)}")
            if attempt < MAX_NAV_ATTEMPTS:
                page.wait_for_timeout(NAV_RETRY_DELAY_MS)
    raise RuntimeError(
        f"페이지 접속에 {MAX_NAV_ATTEMPTS}회 실패했습니다: {_short_exc(last_exc)}"
    ) from last_exc


def is_challenge_page(page, html):
    url = (page.url or "").lower()
    try:
        title = page.title() or ""
    except PlaywrightError:
        title = ""
    markers = (
        "/challenge" in url,
        "접속 확인" in title,
        "cf-turnstile" in html.lower(),
        "challenge-form" in html.lower(),
        "challenges.cloudflare.com" in html.lower(),
    )
    return any(markers), title


def wait_for_challenge_clearance(page):
    """'접속 확인' 페이지가 자동으로 원래 페이지로 넘어가길 잠시 기다린다."""
    deadline = time.time() + CHALLENGE_WAIT_MS / 1000
    while time.time() < deadline:
        page.wait_for_timeout(CHALLENGE_POLL_MS)
        html = safe_content(page)
        challenge, _ = is_challenge_page(page, html)
        if not challenge:
            print(f"[challenge] 접속 확인 통과 → {page.url}")
            return True
    print("[challenge] 접속 확인 페이지가 그대로 남아 있음")
    return False


def safe_content(page):
    try:
        return page.content() or ""
    except PlaywrightError:
        return ""


def collect_diagnostics(page, status=None, cookie_stats=None):
    html = safe_content(page)
    lower = html.lower()
    try:
        title = page.title() or ""
    except PlaywrightError:
        title = ""
    challenge, _ = is_challenge_page(page, html)

    block_markers = [
        k for k in (
            "just a moment",
            "attention required",
            "access denied",
            "접속이 차단",
            "captcha",
            "verify you are human",
            "too many requests",
        ) if k in lower or k in title.lower()
    ]

    diag = {
        "http_status": status,
        "final_url": page.url,
        "title": title,
        "html_length": len(html),
        "has_logout_text": ("로그아웃" in html) or ("logout" in lower),
        "has_login_text": "로그인" in html,
        "challenge_page": challenge,
        "block_markers": block_markers,
        "cookies": cookie_stats,
    }
    print("[diag] " + json.dumps(diag, ensure_ascii=False))
    return diag


def run():
    cookies_raw = os.environ.get("SITE_COOKIES")
    if not cookies_raw:
        raise ValueError("SITE_COOKIES 환경변수가 비어 있습니다.")

    try:
        raw = json.loads(cookies_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("SITE_COOKIES JSON 파싱에 실패했습니다. (값은 출력하지 않음)") from exc

    cookies, cookie_stats = normalize_cookies(raw)
    print(
        "[cookies] total={total} added={added} expired_skipped={expired_skipped} "
        "invalid_skipped={invalid_skipped} session={session_cookies}".format(**cookie_stats)
    )
    if cookie_stats["added"] == 0:
        raise RuntimeError("❌ 사용할 수 있는 쿠키가 없습니다. SITE_COOKIES를 갱신해 주세요.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="ko-KR",
                timezone_id="Asia/Seoul",
            )
            context.add_cookies(cookies)
            page = context.new_page()

            resp = goto_with_retry(page, TARGET_URL)
            page.wait_for_timeout(POST_LOAD_WAIT_MS)

            status = resp.status if resp is not None else None
            challenge, _ = is_challenge_page(page, safe_content(page))
            if challenge and wait_for_challenge_clearance(page):
                page.wait_for_timeout(POST_LOAD_WAIT_MS)

            diag = collect_diagnostics(page, status=status, cookie_stats=cookie_stats)

            if diag["has_logout_text"]:
                print("✅ 알구몬 로그인 상태 접속 성공!")
            elif diag["challenge_page"] or diag["block_markers"]:
                raise RuntimeError(
                    "⚠️ 봇 차단(접속 확인) 페이지 때문에 로그인 상태를 확인하지 못했습니다. "
                    "로그인 만료가 아닐 수 있으니 위 [diag] 로그를 확인해 주세요."
                )
            elif diag["has_login_text"]:
                raise RuntimeError("❌ 로그인이 풀려 있습니다. SITE_COOKIES를 갱신해 주세요.")
            else:
                raise RuntimeError(
                    "❌ 로그인 상태를 확인할 수 없습니다(로그아웃/로그인 문구 없음). 위 [diag] 로그를 확인해 주세요."
                )
        finally:
            browser.close()


if __name__ == "__main__":
    run()
