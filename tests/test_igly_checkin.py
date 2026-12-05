#!/usr/bin/env python3
"""本地测试 — 用假 Session 验证 igly_checkin 的判定逻辑（不联网）.

运行: python3 tests/test_igly_checkin.py   或   python3 -m pytest -q tests/

每个用例给 FakeSession 一串按顺序返回的响应，断言 (是否成功, 报告首行) 与实际发出的请求。
响应形状取自 2026-12-04 的真实抓包。
"""
import json
import logging
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

import igly_checkin
from igly_checkin import run_igly_checkin

SITE = {"name": "Igly", "auth_mode": "igly", "credentials_env": "IGLY_CREDENTIALS"}
# 假 Cookie 值。任何报告/日志里出现它都算泄露。
SECRET = "sid=TOPSECRET"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("No JSON")
        return self._payload


def ok(payload):
    """tRPC + superjson 的成功包装"""
    return FakeResponse(200, {"result": {"data": {"json": payload}}})


def summary(can_check_in, day=1, today=10, tomorrow=10):
    return ok({"hasActiveSubscription": False, "checkin": {
        "canCheckIn": can_check_in, "streakDay": day, "todayReward": today,
        "tomorrowReward": tomorrow, "nextOpensAt": "2026-12-05T00:00:00.000Z",
        "rewards": [10, 10, 20, 10, 10, 10, 30], "signedUpToday": False}})


def unauthorized():
    """未登录时的真实响应形状"""
    return FakeResponse(401, {"error": {"json": {"data": {
        "code": "UNAUTHORIZED", "httpStatus": 401, "path": "credits.getMemberBillingSummary"}}}})


def challenge():
    return FakeResponse(403, headers={"cf-mitigated": "challenge", "content-type": "text/html"},
                        text="<html><title>Just a moment...</title></html>")


class FakeSession:
    """按顺序吐出 responses（元素是响应或要抛的异常），并记录每次请求。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def request(self, method, url, **kwargs):
        procedure = url.split("?")[0].rsplit("/", 1)[-1]
        self.calls.append((method, procedure, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def sent(self):
        """[(方法, 过程名), ...]"""
        return [(m, p) for m, p, _ in self.calls]


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


def run(responses, secret='{"cookie": "%s"}' % SECRET, waits=(), session=None):
    """装上假 Session 跑一次签到，返回 (是否成功, 报告首行, session, sleeps, 日志行)。"""
    session = session or FakeSession(responses)
    sleeps = []
    stub = types.SimpleNamespace(
        Session=lambda: session,
        RequestException=requests.RequestException,
        exceptions=requests.exceptions,
    )
    capture = _Capture()
    logger = logging.getLogger("igly_checkin")
    saved = (getattr(igly_checkin, "requests", None), igly_checkin.RETRY_WAITS, igly_checkin.time,
             logger.level, os.environ.get("IGLY_CREDENTIALS"))
    igly_checkin.requests = stub
    igly_checkin.RETRY_WAITS = waits
    igly_checkin.time = types.SimpleNamespace(sleep=sleeps.append)
    logger.addHandler(capture)
    logger.setLevel(logging.DEBUG)
    if secret is None:
        os.environ.pop("IGLY_CREDENTIALS", None)
    else:
        os.environ["IGLY_CREDENTIALS"] = secret
    try:
        ok_, msg = run_igly_checkin(SITE, {})
        return ok_, msg, session, sleeps, capture.lines
    finally:
        igly_checkin.requests = saved[0]
        igly_checkin.RETRY_WAITS = saved[1]
        igly_checkin.time = saved[2]
        logger.removeHandler(capture)
        logger.setLevel(saved[3])
        if saved[4] is None:
            os.environ.pop("IGLY_CREDENTIALS", None)
        else:
            os.environ["IGLY_CREDENTIALS"] = saved[4]


# ---------------- 用例 ----------------

def test_missing_secret():
    ok_, msg, s, _, _ = run([], secret=None)
    assert ok_ is False and "缺少凭证" in msg and "IGLY_CREDENTIALS" in msg, msg
    assert s.sent() == [], s.sent()


def test_expired_cookie():
    ok_, msg, s, _, _ = run([unauthorized()])
    assert ok_ is False and "Cookie 已失效" in msg and "IGLY_CREDENTIALS" in msg, msg
    # 不重试、不领取
    assert s.sent() == [("GET", "credits.getMemberBillingSummary")], s.sent()


def test_already_checked_in_skips_post():
    ok_, msg, s, _, _ = run([summary(False, day=3, tomorrow=10), ok({"credits": 130})])
    assert ok_ is True, msg
    assert msg == "✅ Igly今日已签到 — 第 3/7 天，明日 +10，余额 130", msg
    assert s.sent() == [("GET", "credits.getMemberBillingSummary"), ("GET", "credits.getBalance")], s.sent()


def test_claim_success():
    ok_, msg, s, _, _ = run([
        summary(True, day=3, today=20),
        ok({"status": "checked_in", "reward": 20, "summary": {"streakDay": 3}}),
        summary(False, day=3, tomorrow=10),
        ok({"credits": 130}),
    ])
    assert ok_ is True, msg
    # +N 取服务端 reward，余额只作展示
    assert msg == "✅ Igly签到成功 — +20 credits（第 3/7 天），余额 130", msg
    method, procedure, kwargs = s.calls[1]
    assert (method, procedure) == ("POST", "credits.checkIn"), s.calls[1]
    assert kwargs["json"] == {"json": None}, kwargs   # 与网页按钮同款请求体
    assert s.headers["Cookie"] == SECRET, "Cookie 未原样放进请求头"


def test_claim_returns_already_checked_in():
    ok_, msg, s, _, _ = run([
        summary(True, day=2, today=10),
        ok({"status": "already_checked_in"}),
        summary(False, day=2, tomorrow=20),
        ok({"credits": 120}),
    ])
    assert ok_ is True, msg
    assert msg == "✅ Igly今日已签到 — 第 2/7 天（今日 +10），明日 +20，余额 120", msg


def test_claim_not_credited():
    ok_, msg, s, _, _ = run([summary(True), ok({"status": "checked_in", "reward": 10}), summary(True)])
    assert ok_ is False and "未到账" in msg, msg


def test_cloudflare_challenge():
    ok_, msg, s, _, _ = run([challenge()])
    assert ok_ is False and "Cloudflare 拦截" in msg, msg
    assert s.sent() == [("GET", "credits.getMemberBillingSummary")], s.sent()


def test_transient_failures_retry_then_succeed():
    ok_, msg, s, sleeps, _ = run(
        [FakeResponse(502, text="<html>bad gateway</html>"), summary(False),
         requests.ConnectionError("boom"), ok({"credits": 110})],
        waits=(3, 8))
    assert ok_ is True, msg
    assert msg == "✅ Igly今日已签到 — 第 1/7 天，明日 +10，余额 110", msg
    assert sleeps == [3, 3], sleeps   # 5xx 与网络异常各重试一次（第一次等 3s）


def test_retries_exhausted_on_network_error():
    ok_, msg, s, sleeps, _ = run([requests.ConnectionError("boom")] * 3, waits=(3, 8))
    assert ok_ is False and "查询签到状态异常" in msg, msg
    assert sleeps == [3, 8] and len(s.calls) == 3, (sleeps, s.calls)


def test_claim_success_but_verify_fails():
    ok_, msg, s, _, _ = run([summary(True), ok({"status": "checked_in", "reward": 10}),
                             requests.ConnectionError("boom")])
    assert ok_ is True and "签到成功" in msg and "复核失败" in msg, msg


def test_bare_string_and_messy_cookie():
    ok_, msg, s, _, _ = run([summary(False), ok({"credits": 110})], secret="a=1; b=2")
    assert ok_ is True and s.headers["Cookie"] == "a=1; b=2", s.headers["Cookie"]
    ok_, msg, s, _, _ = run([summary(False), ok({"credits": 110})], secret='{"cookie": "a=1;\\n  b=2"}')
    # 粘贴带进来的换行压成空格，否则 requests 会报带 Cookie 原文的 InvalidHeader
    assert ok_ is True and s.headers["Cookie"] == "a=1; b=2", repr(s.headers["Cookie"])


def test_non_ascii_cookie_rejected_before_request():
    ok_, msg, s, _, _ = run([], secret='{"cookie": "a=1；b=2"}')
    assert ok_ is False and "非 ASCII" in msg, msg
    assert s.sent() == [], s.sent()


def test_invalid_header_error_never_echoes_cookie():
    class Boom(FakeSession):
        def request(self, method, url, **kwargs):
            raise requests.exceptions.InvalidHeader(f"Invalid return character in header value: {SECRET}")

    ok_, msg, s, _, logs = run([], session=Boom([]))
    assert ok_ is False and "格式非法" in msg, msg
    assert SECRET not in msg and all(SECRET not in line for line in logs), "Cookie 值进了报告或日志"


def test_api_changed_missing_checkin():
    ok_, msg, s, _, _ = run([ok({"hasActiveSubscription": False})])
    assert ok_ is False and "查询签到状态异常" in msg and "checkin" in msg, msg


def test_malformed_success_envelope():
    """result 为 null / 列表 / 非 JSON 时报可读错误，而不是抛 AttributeError"""
    for bad in (FakeResponse(200, {"result": None}), FakeResponse(200, {"result": []}),
                FakeResponse(200, text="<html>hi</html>")):
        ok_, msg, s, _, _ = run([bad])
        assert ok_ is False and "查询签到状态异常" in msg, (bad.text, msg)


def test_unknown_claim_status():
    ok_, msg, s, _, _ = run([summary(True), ok({"status": "weird"})])
    assert ok_ is False and "响应异常" in msg, msg


if __name__ == "__main__":
    print("=" * 60)
    failed = 0
    cases = [(name, fn) for name, fn in list(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in cases:
        try:
            fn()
        except AssertionError as e:
            failed += 1
            print(f"  ❌ {name}: {e or '断言失败'}")
        else:
            print(f"  ✅ {name}")
    print("=" * 60)
    print(f"测试完成：{len(cases) - failed}/{len(cases)} 通过" if failed else f"测试完成：{len(cases)} 个用例全部通过")
    sys.exit(1 if failed else 0)
