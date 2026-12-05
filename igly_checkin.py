#!/usr/bin/env python3
"""Igly.ai 每日签到 — 7 天连签奖励.

原理（2026-12-04 实测：公开页 + 登录态接口）:
  - 奖励 7 天一轮: 10/10/20/10/10/10/30，断一天整周重来；
    每天 UTC 00:00 重置（summary.nextOpensAt 给下一次开放时间）。
  - 领取与网页「Check in」按钮同款调用:
      POST /api/trpc/credits.checkIn   body {"json":null}（无参数）
    幂等：已签返回 status=already_checked_in；成功返回 checked_in + reward + summary。
  - 状态: GET /api/trpc/credits.getMemberBillingSummary?input={"json":null}
          → checkin.{canCheckIn, streakDay, todayReward, tomorrowReward, rewards[]}
  - 认证: 纯 Cookie（Auth.js 会话，无自定义鉴权头）。
    失效 = HTTP 401 + tRPC UNAUTHORIZED（最硬的失效信号）。
  - 响应是 tRPC + superjson 包装:
      成功 {"result":{"data":{"json":<payload>}}}
      失败 {"error":{"json":{"data":{"code":"...","httpStatus":...}}}}
  - 签到积分记在「一次性」桶（credits.getBalance → onetimeCredits），永不过期。

诚实口径（同 ModelScope）:
  报告里的 +N 取服务端返回的 reward / todayReward，不用余额差值推算，余额只作展示。
  Cookie 寿命未知，不做 L2 年龄预警，靠 401 直接判定 + L3 连败追踪兜底。

Secret:
  IGLY_CREDENTIALS = {"cookie": "<igly.ai 整段 Cookie 头>"} 或裸串（同 MODELSCOPE_CREDENTIALS）
  抓取（2026-12-05 验证）: ego lite 地址栏开 chrome://flags，搜 cookie，把「Allow cookie reads
        over the Node CDP bridge」切 Enabled 并重启（用完关回 Default），agent 即可用
        page.cdp("Network.getAllCookies") 代抓；或用户手抓: DevTools → Network 任选 /api/trpc
        请求 → Copy as cURL 取 Cookie 头
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

import requests

logger = logging.getLogger(__name__)

BASE = "https://igly.ai"
TRPC = f"{BASE}/api/trpc"
SUMMARY_URL = f"{TRPC}/credits.getMemberBillingSummary?input=%7B%22json%22%3Anull%7D"
BALANCE_URL = f"{TRPC}/credits.getBalance?input=%7B%22json%22%3Anull%7D"
CHECKIN_URL = f"{TRPC}/credits.checkIn"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 瞬时故障（网络异常 / 5xx / 429）的重试间隔；每天只有一次运行机会，值得多等几秒
RETRY_WAITS = (3, 8)


class AuthLost(Exception):
    """Cookie 失效（HTTP 401 或 tRPC UNAUTHORIZED）。"""


class Blocked(Exception):
    """被 Cloudflare 挑战页拦下。"""


def _load_cookie(site: dict) -> str:
    """从 IGLY_CREDENTIALS 读 Cookie 头。

    兼容 {"cookie": "<整段>"} 与裸串两种写法。粘贴时带进来的换行/多余空白压成单个空格——
    带换行的请求头会让 requests 抛 InvalidHeader，而那个报错原文会带上 Cookie 内容。
    """
    raw = os.getenv(site.get("credentials_env", "IGLY_CREDENTIALS"), "").strip()
    if not raw:
        return ""
    parsed: object = raw
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001
        parsed = raw  # 整段就是 Cookie 头的写法

    if isinstance(parsed, dict):
        cookie = str(parsed.get("cookie", ""))
    elif isinstance(parsed, str):
        cookie = parsed
    else:
        cookie = ""
    return re.sub(r"\s+", " ", cookie).strip()


def _session(cookie: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": BASE,
        "Referer": f"{BASE}/home",
        "Cookie": cookie,
    })
    return s


def _is_challenge(resp) -> bool:
    """Cloudflare 挑战页特征"""
    if resp.headers.get("cf-mitigated") == "challenge":
        return True
    if resp.status_code in (403, 503) and "text/html" in (resp.headers.get("content-type") or ""):
        body = resp.text[:2000].lower()
        return "just a moment" in body or "cf-chl" in body or "challenge-platform" in body
    return False


def _trpc_error(resp) -> str:
    """tRPC 错误响应里的 code（如 UNAUTHORIZED）；非错误响应返回空串。"""
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return ""
    detail = ((data.get("error") or {}).get("json") or {}).get("data") if isinstance(data, dict) else None
    return str(detail.get("code", "")) if isinstance(detail, dict) else ""


def _data(resp) -> dict:
    """取 tRPC 成功载荷 result.data.json；结构不符抛 ValueError（带上状态码方便定位）。"""
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        payload = None
    result = payload.get("result") if isinstance(payload, dict) else None
    envelope = result.get("data") if isinstance(result, dict) else None
    inner = envelope.get("json") if isinstance(envelope, dict) else None
    if not isinstance(inner, dict):
        raise ValueError(f"HTTP {resp.status_code} 非 tRPC 成功响应: {resp.text[:160]}")
    return inner


def _request(s: requests.Session, method: str, url: str, **kwargs):
    """发请求；网络异常 / 5xx / 429 这类瞬时故障按 RETRY_WAITS 重试。

    鉴权失效（AuthLost）与 Cloudflare 挑战页（Blocked）重试无意义，立即抛出。
    重试耗尽后：网络异常继续抛出，HTTP 响应原样返回交给调用方判定。
    """
    label = url.split("?")[0].rsplit("/", 1)[-1]
    last_exc: Exception | None = None
    resp = None
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            resp = s.request(method, url, timeout=30, **kwargs)
            last_exc = None
        except requests.exceptions.InvalidHeader:
            # 报错原文带请求头内容（即 Cookie），不记日志；由 _failure 给出不含凭证的提示
            raise
        except requests.RequestException as e:
            resp, last_exc = None, e
            logger.warning(f"  [Igly] {label} 网络异常（第 {attempt + 1} 次）: {e}")
        if resp is not None:
            if _is_challenge(resp):
                raise Blocked(f"HTTP {resp.status_code}（Cloudflare 挑战页）")
            code = _trpc_error(resp)
            if resp.status_code == 401 or code == "UNAUTHORIZED":
                raise AuthLost(f"HTTP {resp.status_code} {code}".strip())
            if resp.status_code < 500 and resp.status_code != 429:
                return resp
            logger.warning(f"  [Igly] {label} HTTP {resp.status_code}（第 {attempt + 1} 次）")
        if attempt < len(RETRY_WAITS):
            time.sleep(RETRY_WAITS[attempt])
    if last_exc is not None:
        raise last_exc
    return resp


def _summary(s: requests.Session) -> dict:
    """读签到状态（checkin 子对象）。字段缺失说明接口改版，按异常处理而不是误报「已签到」。"""
    checkin = _data(_request(s, "GET", SUMMARY_URL)).get("checkin")
    if not isinstance(checkin, dict) or "canCheckIn" not in checkin:
        raise ValueError("getMemberBillingSummary 响应缺少 checkin 字段（接口可能改版）")
    return checkin


def _balance(s: requests.Session) -> str:
    """余额展示片段；查询失败不影响签到判定。"""
    try:
        credits = _data(_request(s, "GET", BALANCE_URL)).get("credits")
    except (AuthLost, Blocked, requests.RequestException, ValueError) as e:
        logger.warning(f"  [Igly] 余额查询失败: {e}")
        return ""
    return f"，余额 {credits}" if isinstance(credits, (int, float)) else ""


def _day(checkin: dict) -> str:
    """「第 N/7 天」"""
    return f"第 {checkin.get('streakDay', '?')}/7 天"


def _failure(name: str, env: str, exc: Exception, action: str) -> tuple[bool, str]:
    """把查询/领取阶段的异常翻译成报告行。报告只取首行，所以修复提示写在同一行。"""
    if isinstance(exc, AuthLost):
        return False, (
            f"❌ {name}Cookie 已失效 — {action}返回 {exc}，"
            f"请在登录 igly.ai 的浏览器里重新抓取 Cookie 更新 Secret {env}"
        )
    if isinstance(exc, Blocked):
        return False, f"❌ {name}Cloudflare 拦截 — {action}返回 {exc}（出口 IP 被挑战页拦下）"
    if isinstance(exc, requests.exceptions.InvalidHeader):
        # requests 的报错原文会带上请求头内容，不能让它进日志或报告
        return False, f"❌ {name}Cookie 头格式非法 — 请把 Secret {env} 重新粘成单行（形如 a=1; b=2）"
    return False, f"❌ {name}{action}异常: {exc}"


def run_igly_checkin(site: dict, state: dict) -> tuple[bool, str]:
    """签到主流程：查状态 → 未签才领取 → 复核到账。

    state 只为与其他站点模块保持同一签名；Igly 没有轮换令牌，不写 state。
    """
    name = site["name"]
    env = site.get("credentials_env", "IGLY_CREDENTIALS")
    cookie = _load_cookie(site)
    if not cookie:
        return False, (
            f"❌ {name}缺少凭证 — 请配置 Secret {env}"
            "（{\"cookie\": \"<igly.ai 整段 Cookie 头>\"}）"
        )
    if not cookie.isascii():
        # requests 按 latin-1 编码请求头，非 ASCII 字符会抛 UnicodeEncodeError；在发请求前拦下
        return False, f"❌ {name}Cookie 头含非 ASCII 字符 — 请检查 Secret {env} 是否粘入了多余内容"

    s = _session(cookie)

    # ---- 1. 查状态（顺带验证 Cookie）----
    logger.info(f"[{name}] → GET credits.getMemberBillingSummary")
    try:
        before = _summary(s)
    except (AuthLost, Blocked, requests.RequestException, ValueError) as e:
        return _failure(name, env, e, "查询签到状态")

    if not before.get("canCheckIn"):
        # 今天已签：领取接口虽幂等，但没必要再打一次
        logger.info(f"  [{name}] 今日已签到 {_day(before)}")
        return True, (
            f"✅ {name}今日已签到 — {_day(before)}，"
            f"明日 +{before.get('tomorrowReward', '?')}{_balance(s)}"
        )

    # ---- 2. 领取（与网页按钮同款调用）----
    logger.info(f"[{name}] → POST credits.checkIn（{_day(before)}，预期 +{before.get('todayReward', '?')}）")
    try:
        result = _data(_request(s, "POST", CHECKIN_URL, json={"json": None}))
    except (AuthLost, Blocked, requests.RequestException, ValueError) as e:
        return _failure(name, env, e, "领取")

    status = result.get("status")
    if status not in ("checked_in", "already_checked_in"):
        return False, f"❌ {name}响应异常 — 领取接口返回 {json.dumps(result, ensure_ascii=False)[:160]}"

    # ---- 3. 复核：接口说成功不算数，状态回到「已签」才算到账 ----
    try:
        after = _summary(s)
    except (AuthLost, Blocked, requests.RequestException, ValueError) as e:
        if status == "checked_in":
            return True, (
                f"✅ {name}签到成功 — +{result.get('reward', '?')} credits（{_day(before)}），"
                f"但复核失败: {e}"
            )
        return _failure(name, env, e, "复核")

    if after.get("canCheckIn"):
        return False, f"❌ {name}签到未到账 — 领取接口返回 {status}，但复核仍为可签到"

    if status == "checked_in":
        return True, (
            f"✅ {name}签到成功 — +{result.get('reward', '?')} credits（{_day(after)}）"
            f"{_balance(s)}"
        )
    # already_checked_in，而领取前是可签状态：今天刚在别处签过（或本请求超时后被重试），
    # 当日奖励以领取前的 todayReward 为准
    return True, (
        f"✅ {name}今日已签到 — {_day(after)}（今日 +{before.get('todayReward', '?')}），"
        f"明日 +{after.get('tomorrowReward', '?')}{_balance(s)}"
    )
