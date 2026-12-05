#!/usr/bin/env python3
"""每日签到主入口 — 遍历所有已配置站点，执行签到，汇总报告，推送通知。

架构:
  curl_bash 回放模式 → 解析 → 发请求 → 关键词判定 → 汇总

支持任意数量的站点，加站点只需在 sites.py 加配置 + 在 GitHub 加 Secret。
"""
import json
import logging
import sys
from datetime import datetime, timezone, timedelta

import requests

from curl_parser import parse_curl
from log_utils import setup_logging
from push import push
from sites import get_enabled_sites, get_disabled_reasons
from state import load_state, save_state, record_results, build_streak_summary
from health import check_all
from moss_checkin import run_moss_sso_checkin, apply_chain_token_for_health
from libtv_checkin import run_libtv_checkin
from workbuddy_checkin import run_workbuddy_checkin
from modelscope_checkin import run_modelscope_checkin
from runninghub_checkin import run_runninghub_checkin
from igly_checkin import run_igly_checkin

logger = logging.getLogger(__name__)


def classify(text: str, status: int, site: dict) -> tuple[str, bool]:
    """根据响应文本/状态码分类：(结果描述, 是否成功)"""
    text_lower = text.lower()

    if status >= 500:
        return (f"❌ 服务器异常 HTTP {status}\n响应: {text[:200]}", False)

    # 302/301 重定向 — 通常是被踢到登录页
    if status in (301, 302, 303, 307, 308):
        return (
            f"❌ {site['name']} Cookie/Token 失效 — HTTP {status}\n"
            f"💡 请重新登录后抓包更新 {site['curl_bash_env']}",
            False,
        )

    # 尝试 JSON 解析
    ret, msg = None, text
    try:
        data = json.loads(text)
        ret = data.get("ret")
        msg = data.get("msg", "")
        # msg 为空时才尝试其他字段，不要 fallback 到原始 text
        if not msg:
            msg = data.get("message", "")
    except Exception:
        pass

    # SSPanel 系（hitun/忍者云）: ret=1 为成功
    if ret == 1:
        if not msg:
            msg = "签到成功"
        # 检查是否已签过
        already_kws = site.get("already_keywords", [])
        if any(k in msg for k in already_kws):
            return (f"✅ {site['name']}今日已签到 — {msg}", True)
        return (f"✅ {site['name']}签到成功 — {msg}", True)

    # ListenHub 系: code=0 成功，code=28101 已签
    if ret is None:
        try:
            data = json.loads(text)
            code = data.get("code")
            if code == 0:
                detail = data.get("data", {})
                if isinstance(detail, dict):
                    credits = detail.get("rewardCredits", "?")
                    extras = []
                    if "proRelaxGranted" in detail or "proRelaxGrantedCount" in detail:
                        granted = detail.get("proRelaxGranted")
                        cnt = detail.get("proRelaxGrantedCount", 0)
                        extras.append(f"proRelax={granted}({cnt})")
                    free_usages = detail.get("freeUsages")
                    if isinstance(free_usages, dict) and free_usages:
                        fu_parts = []
                        for k, v in free_usages.items():
                            rem = v.get("remaining", v) if isinstance(v, dict) else v
                            short_k = k.split(":")[1] if ":" in k else k
                            fu_parts.append(f"{short_k}={rem}")
                        extras.append("freeUsages[" + ", ".join(fu_parts) + "]")
                    logger.info(f"  [{site['name']}] checkin raw data: {json.dumps(detail, ensure_ascii=False)[:500]}")
                    extra_str = f" | {' · '.join(extras)}" if extras else ""
                else:
                    credits = "?"
                    extra_str = ""
                return (f"✅ {site['name']}签到成功 — +{credits} credits{extra_str}", True)
            if code == 28101:
                return (f"✅ {site['name']}今日已签到 — Already checked in today", True)
        except Exception:
            pass

    # idkey: status=success/fail，fail=今日已签，返回积分余额
    # 注意: 用 body_status 而非 status，避免覆盖 HTTP 状态码参数（会让后面的 403 判定失效）
    try:
        data = json.loads(text)
        body_status = data.get("status")
        if body_status == "success":
            points = data.get("points", "?")
            return (f"✅ {site['name']}签到成功 — {points} points", True)
        if body_status == "fail":
            points = data.get("points", "?")
            return (f"✅ {site['name']}今日已签到 — {points} points", True)
    except Exception:
        pass

    # ListenHub 系: JSON 带 success/error 字段
    try:
        data = json.loads(text)
        if data.get("success") or data.get("ok"):
            detail = data.get("data", {})
            if isinstance(detail, dict):
                msg = detail.get("message", "") or detail.get("msg", "") or str(detail)[:100]
            return (f"✅ {site['name']}签到成功 — {msg}", True)
        if data.get("error"):
            err_msg = data.get("error", "")
            if isinstance(err_msg, dict):
                err_msg = err_msg.get("message", str(err_msg))
            msg = str(err_msg)[:200]
    except Exception:
        pass

    # 关键词匹配
    success_kw = site.get("success_keywords", [])
    already_kw = site.get("already_keywords", [])
    auth_kw = site.get("auth_fail_keywords", [])
    cf_kw = site.get("cf_fail_keywords", [])

    if any(k in msg for k in already_kw) or any(k.lower() in text_lower for k in already_kw):
        return (f"✅ {site['name']}今日已签到 — {msg}", True)

    if any(k.lower() in text_lower for k in cf_kw):
        return (
            f"❌ {site['name']} Cloudflare 拦截 — {text[:200]}\n"
            f"💡 可能需要更新 Cookie 中的 cf_clearance",
            False,
        )

    if any(k in msg for k in auth_kw) or any(k.lower() in text_lower for k in auth_kw):
        return (
            f"❌ {site['name']} Cookie/Token 失效 — {msg}\n"
            f"💡 请重新登录后抓包更新 {site['curl_bash_env']}",
            False,
        )

    if any(k in msg for k in success_kw):
        return (f"✅ {site['name']}签到成功 — {msg}", True)

    if status == 403:
        return (f"❌ {site['name']} HTTP 403 — {text[:200]}", False)

    if ret == 0:
        return (f"❌ {site['name']} ret=0 — {msg}", False)

    return (f"⚠️ {site['name']}未知响应\nHTTP {status}\nret={ret}\nmsg={msg}\n原始: {text[:300]}", False)


def run_site_checkin(site: dict, state: dict | None = None) -> tuple[bool, str]:
    """执行单个站点的签到"""
    auth_mode = site.get("auth_mode")

    if auth_mode == "sspanel_login":
        return run_sspanel_login_checkin(site)

    if auth_mode == "moss_sso":
        return run_moss_sso_checkin(site, state or {})

    if auth_mode == "libtv":
        return run_libtv_checkin(site, state or {})

    if auth_mode == "workbuddy":
        return run_workbuddy_checkin(site, state or {})

    if auth_mode == "modelscope":
        return run_modelscope_checkin(site, state or {})

    if auth_mode == "runninghub":
        return run_runninghub_checkin(site, state or {})

    if auth_mode == "igly":
        return run_igly_checkin(site, state or {})

    return run_curl_checkin(site)


def run_sspanel_login_checkin(site: dict) -> tuple[bool, str]:
    """SSPanel 账号密码登录模式：登录拿 Cookie → 签到 → 判定

    绕过 IP 绑定问题（curl_bash 中的 Cookie 含 IP 校验，换 IP 后失效）。
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
    })

    # --- 登录 ---
    logger.info(f"[{site['name']}] → 登录 {site['login_url']}")
    try:
        login_resp = session.post(
            site["login_url"],
            data={"email": site["email"], "passwd": site["passwd"], "remember_me": "on"},
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException as e:
        return False, f"❌ {site['name']}登录网络异常: {e}"

    try:
        login_data = login_resp.json()
    except Exception:
        login_data = {"ret": 0, "msg": login_resp.text[:200]}

    if login_data.get("ret") != 1:
        msg = login_data.get("msg", "未知错误")
        return False, f"❌ {site['name']}登录失败 — {msg}"

    logger.info(f"  [{site['name']}] 登录成功")

    # --- 签到 ---
    logger.info(f"[{site['name']}] → POST {site['checkin_url']}")
    try:
        resp = session.post(site["checkin_url"], timeout=30, allow_redirects=False)
    except requests.RequestException as e:
        return False, f"❌ {site['name']}签到网络异常: {e}"

    # 重定向时记录 Location
    if resp.status_code in (301, 302, 303, 307, 308):
        location = resp.headers.get("Location", "(无 Location)")
        logger.warning(f"  [{site['name']}] HTTP {resp.status_code} → {location}")

    desc, success = classify(resp.text.strip(), resp.status_code, site)
    if success:
        logger.info(desc)
    else:
        logger.error(desc)

    return success, desc


def run_curl_checkin(site: dict) -> tuple[bool, str]:
    """curl_bash 回放模式"""
    try:
        spec = parse_curl(site["curl_bash"])
    except Exception as e:
        return False, f"❌ {site['name']}解析 curl 失败: {e}"

    # 如果 curl 里没有 body 但站点配了 default_body，用它
    body = spec["body"]
    if not body and site.get("default_body"):
        body = site["default_body"]
        logger.info(f"  [{site['name']}] 使用默认 body: {body}")

    # body 是 JSON 但 curl 里没带 content-type，补上
    if body and body.strip().startswith("{"):
        has_ct = any(k.lower() == "content-type" for k in spec["headers"])
        if not has_ct:
            spec["headers"]["Content-Type"] = "application/json"
            logger.info(f"  [{site['name']}] 补 Content-Type: application/json")

    logger.info(f"[{site['name']}] → {spec['method']} {spec['url']}")
    logger.info(f"  Cookie: {len(spec['cookies'])} 个 | Header: {len(spec['headers'])} 个 | Body: {'有' if body else '无'}")

    session = requests.Session()
    session.headers.update(spec["headers"])
    session.cookies.update(spec["cookies"])

    try:
        if spec["method"] == "GET":
            resp = session.get(spec["url"], timeout=30)
        else:
            resp = session.request(
                spec["method"],
                spec["url"],
                data=body,
                timeout=30,
                allow_redirects=False,
            )
    except requests.RequestException as e:
        return False, f"❌ {site['name']}网络异常: {e}"

    # 重定向时记录 Location，方便诊断
    if resp.status_code in (301, 302, 303, 307, 308):
        location = resp.headers.get("Location", "(无 Location)")
        logger.warning(f"  [{site['name']}] HTTP {resp.status_code} → {location}")

    desc, success = classify(resp.text.strip(), resp.status_code, site)
    if success:
        logger.info(desc)
    else:
        logger.error(desc)

    return success, desc


def main() -> int:
    setup_logging()

    beijing_tz = timezone(timedelta(hours=8))
    now_str = datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S")

    logger.info("=" * 60)
    logger.info(f"📅 每日签到启动 — {now_str}")
    logger.info("=" * 60)

    sites = get_enabled_sites()
    disabled = get_disabled_reasons()

    if not sites and not disabled:
        logger.error("没有可执行的签到任务")
        return 1

    # ---- 载入跨天状态 ----
    state = load_state()

    # ---- L2: 凭证到期预警（在签到前先检查）----
    # moss：有活跃链条时预警改看链头 token（种子的 exp 固定，会天天误报）
    apply_chain_token_for_health(sites, state)
    logger.info("\n--- 凭证健康检查 ---")
    cred_warnings = check_all(sites, state)
    for w in cred_warnings:
        logger.warning(w)
    if not cred_warnings:
        logger.info("✓ 所有凭证在有效期内")

    results: list[tuple[str, bool, str]] = []

    for site in sites:
        logger.info(f"\n--- [{site['name']}] ---")
        try:
            success, desc = run_site_checkin(site, state)
        except Exception as e:
            success, desc = False, f"❌ {site['name']}执行异常: {e}"
            logger.exception(f"{site['name']} 异常")
        results.append((site["name"], success, desc))

    # ---- L3: 记录结果并检测连续失败 ----
    now_dt = datetime.now(beijing_tz)
    streak_alerts = record_results(state, results, now_dt)
    for a in streak_alerts:
        logger.error(a)

    # ---- 汇总报告 ----
    success_count = sum(1 for _, s, _ in results if s)
    fail_count = len(results) - success_count
    all_success = fail_count == 0

    # 标题分级: 连续失败或凭证即将过期 → 升级为告警，不让问题淹没在日报里
    urgent = bool(streak_alerts) or any("🚨" in w for w in cred_warnings)
    if urgent:
        title = "🚨 签到异常 — 需人工介入"
    elif cred_warnings:
        title = "⚠️ 每日签到报告 — 凭证即将过期"
    else:
        title = "📅 每日签到报告"

    report_lines = [
        title,
        f"🕐 {now_str}",
        f"",
    ]

    streak_notes = build_streak_summary(state, results)

    for name, success, desc in results:
        emoji = "✅" if success else "❌"
        # 只取描述的第一行
        # 去掉描述开头已有的 emoji，避免重复
        first_line = desc.split("\n")[0]
        for e in ("✅ ", "❌ ", "⚠️ "):
            if first_line.startswith(e):
                first_line = first_line[len(e):]
                break
        report_lines.append(f"{emoji} {first_line}")
        # 失败且非首次 → 跟一行连续失败说明（按站点名精确匹配）
        note = streak_notes.get(name)
        if note:
            report_lines.append(note)

    # ---- 凭证预警区 ----
    if cred_warnings:
        report_lines.append("")
        report_lines.append("── 凭证到期提醒 ──")
        for w in cred_warnings:
            report_lines.append(w)

    if disabled:
        report_lines.append("")
        for d in disabled:
            report_lines.append(d)

    report_lines.append("")
    report_lines.append(f"📊 汇总: ✅ 成功 {success_count} | ❌ 失败 {fail_count}")

    report = "\n".join(report_lines)
    logger.info(f"\n{'=' * 60}\n{report}\n{'=' * 60}")

    # ---- 写回状态（同时承担 L1 保活: 每天一次 commit 防 60 天自动禁用）----
    save_state(state)

    # ---- 推送 ----
    import os
    push_method = os.getenv("PUSH_METHOD", "")
    if push_method:
        logger.info(f"推送渠道: {push_method}")
        push(report, push_method, is_success=all_success and not urgent)
    else:
        logger.info("未配置推送渠道，跳过推送")

    # 严格模式（2026-11-16 用户决定）：任一站点失败 → 退出码 1 → Action 标红。
    # 旧行为是「只要还有站点在跑就返回 0」，导致连续 6 天 Moss/ModelScope 失败
    # 却全程绿勾，只能靠 Telegram 报告里的 ❌ 才能发现。宁可红，不可静默。
    # 0 站点（全部未配置）同样返回 1，属于配置错误。
    if len(results) == 0:
        logger.error("没有执行任何站点 — 全部未配置或已禁用")
        return 1
    if fail_count > 0:
        logger.error(f"{fail_count} 个站点签到失败 — 退出码 1（严格模式）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
