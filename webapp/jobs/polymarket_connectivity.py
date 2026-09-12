"""Polymarket 网络联通性检查任务。"""

import html
import smtplib
import time
import traceback
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict

import requests

from webapp.settings import (
    EMAIL_AUTH_CODE,
    EMAIL_RECIPIENTS,
    EMAIL_SENDER,
    EMAIL_SMTP_HOST,
    EMAIL_SMTP_PORT,
    EMAIL_USE_SSL,
    POLYMARKET_CONNECTIVITY_TEST_URL,
)


REQUEST_TIMEOUT_SECONDS = 20
ALERT_SUBJECT = "polymarket网络联通性异常，请跟进"


def check_polymarket_connectivity() -> Dict[str, Any]:
    """请求 Polymarket 数据接口，验证当前服务与 Polymarket 的网络联通性。

    请求异常会写入任务结果并发送邮件，但任务本身仍返回 ok，避免运行轨迹被标记为失败。
    """
    started = time.monotonic()
    result = {
        "status": "ok",
        "reachable": False,
        "url": POLYMARKET_CONNECTIVITY_TEST_URL,
    }
    try:
        resp = requests.get(POLYMARKET_CONNECTIVITY_TEST_URL, timeout=REQUEST_TIMEOUT_SECONDS)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        result.update({
            "http_status": resp.status_code,
            "elapsed_ms": elapsed_ms,
            "response_preview": resp.text[:200],
        })
        resp.raise_for_status()
        result["reachable"] = True
        try:
            payload = resp.json()
            result["response_type"] = type(payload).__name__
            if isinstance(payload, dict):
                result["response_keys"] = sorted(payload.keys())[:20]
        except ValueError:
            result["response_type"] = "text"
            result["response_preview"] = resp.text[:200]
        return result
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        result.update({
            "elapsed_ms": elapsed_ms,
            "reachable": False,
            "error_type": type(exc).__name__,
            "error_msg": str(exc),
            "traceback": traceback.format_exc(),
        })
        try:
            result.update(_send_connectivity_alert(result))
        except Exception as alert_exc:
            result.update({
                "email_sent": False,
                "email_error": f"{type(alert_exc).__name__}: {alert_exc}",
            })
        return result


def _send_connectivity_alert(result: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if not _email_config_ready():
            return {
                "email_sent": False,
                "email_error": "邮箱配置不完整，跳过发送",
            }

        msg = MIMEMultipart("alternative")
        msg["Subject"] = ALERT_SUBJECT
        msg["From"] = EMAIL_SENDER
        msg["To"] = ", ".join(EMAIL_RECIPIENTS)
        msg.attach(MIMEText(_build_email_html(result), "html", "utf-8"))

        if EMAIL_USE_SSL:
            smtp = smtplib.SMTP_SSL(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
        else:
            smtp = smtplib.SMTP(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
            smtp.starttls()
        try:
            smtp.login(EMAIL_SENDER, EMAIL_AUTH_CODE)
            smtp.sendmail(EMAIL_SENDER, EMAIL_RECIPIENTS, msg.as_string())
        finally:
            smtp.quit()
        return {"email_sent": True, "email_error": ""}
    except Exception as exc:
        return {
            "email_sent": False,
            "email_error": f"{type(exc).__name__}: {exc}",
        }


def _build_email_html(result: Dict[str, Any]) -> str:
    rows = [
        ("请求地址", result.get("url", "")),
        ("HTTP 状态", result.get("http_status", "")),
        ("耗时毫秒", result.get("elapsed_ms", "")),
        ("异常类型", result.get("error_type", "")),
        ("异常信息", result.get("error_msg", "")),
        ("响应预览", result.get("response_preview", "")),
    ]
    row_html = "".join(
        "<tr>"
        f"<th align='left'>{html.escape(str(label))}</th>"
        f"<td>{html.escape(str(value or '-'))}</td>"
        "</tr>"
        for label, value in rows
    )
    return (
        "<html><body>"
        "<p>Polymarket 网络联通性检查出现异常，请跟进。</p>"
        "<table border='1' cellpadding='6' cellspacing='0' "
        "style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:14px;'>"
        f"{row_html}"
        "</table>"
        "</body></html>"
    )


def _email_config_ready() -> bool:
    return bool(EMAIL_SMTP_HOST and EMAIL_SENDER and EMAIL_AUTH_CODE and EMAIL_RECIPIENTS)
