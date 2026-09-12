"""关注账号持仓价值异常监控任务。"""

import html
import smtplib
import threading
import time
import traceback
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List

from scripts.collect_leaderboard import _fetch_position_value
from src.utils.database import Database
from src.utils.external_apis import POLYMARKET_ZH_PROFILE_URL
from webapp.settings import (
    DB_PATH,
    EMAIL_AUTH_CODE,
    EMAIL_RECIPIENTS,
    EMAIL_SENDER,
    EMAIL_SMTP_HOST,
    EMAIL_SMTP_PORT,
    EMAIL_USE_SSL,
    ENABLE_FOLLOWED_POSITION_MONITOR,
    FOLLOWED_POSITION_ALERT_RATIO,
    FOLLOWED_POSITION_MONITOR_INTERVAL_MINS,
)


ALERT_SUBJECT = "polymarket关注账号持仓有异常变动，请跟进"


class FollowedPositionMonitor:
    """每隔固定时间监控启用关注账号的持仓价值增量。"""

    def __init__(self, db_path=None, log=print):
        self.db_path = str(db_path or DB_PATH)
        self.interval_seconds = max(60, int(FOLLOWED_POSITION_MONITOR_INTERVAL_MINS) * 60)
        self.alert_ratio = float(FOLLOWED_POSITION_ALERT_RATIO)
        self.enabled = bool(ENABLE_FOLLOWED_POSITION_MONITOR)
        self._log = log or (lambda *a, **k: None)
        self._stop_event = threading.Event()
        self._thread = None
        self._run_lock = threading.Lock()
        self._run_dispatcher = None

    def set_run_dispatcher(self, dispatcher):
        self._run_dispatcher = dispatcher

    def start(self):
        if not self.enabled:
            self._log("[follow-position-monitor] disabled")
            return
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._log(
            "[follow-position-monitor] started, interval="
            f"{FOLLOWED_POSITION_MONITOR_INTERVAL_MINS}m"
        )

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def _loop(self):
        while not self._stop_event.is_set():
            if self._stop_event.wait(self.interval_seconds):
                break
            try:
                if self._run_dispatcher:
                    self._run_dispatcher()
                else:
                    self.run_once()
            except Exception:
                traceback.print_exc()

    def run_once(self) -> Dict[str, Any]:
        """执行一次监控：保存快照，必要时发送汇总邮件。"""
        if not self._run_lock.acquire(blocking=False):
            return {"status": "busy"}
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        db = Database(self.db_path)
        alert_rows: List[Dict[str, Any]] = []
        checked = 0
        try:
            accounts = db.list_enabled_followed_accounts_for_position_monitor()
            for account in accounts:
                checked += 1
                row = self._check_account(db, account, started_at)
                if row:
                    alert_rows.append(row)

            if alert_rows:
                if self._send_alert_email(alert_rows):
                    db.mark_followed_position_alert_sent([r["history_id"] for r in alert_rows])

            self._log(
                "[follow-position-monitor] checked="
                f"{checked}, alerts={len(alert_rows)}, at={started_at}"
            )
            return {"status": "ok", "checked": checked, "alerts": len(alert_rows)}
        finally:
            self._run_lock.release()

    def _check_account(self, db: Database, account: Dict[str, Any], now_str: str):
        wallet = str(account.get("proxy_wallet") or "").strip().lower()
        user_name = str(account.get("user_name") or "").strip().lstrip("@")
        max_profit = float(account.get("max_profit") or 0)
        custom_threshold = self._parse_threshold(account.get("alert_threshold"))
        previous = db.get_latest_followed_position_history(wallet)
        previous_value = (
            float(previous.get("position_value"))
            if previous and previous.get("position_value") is not None
            else None
        )
        threshold = custom_threshold if custom_threshold is not None else (abs(max_profit) * self.alert_ratio if max_profit else 0.0)
        error_msg = ""

        try:
            if not user_name:
                raise ValueError("缺少用户名，无法拉取持仓价值")
            current_value = float(_fetch_position_value(user_name) or 0)
            db.update_leaderboard_tracker_position_value(wallet, current_value)
        except Exception as exc:
            current_value = float(account.get("position_value") or 0)
            error_msg = str(exc)

        delta_value = 0.0 if previous_value is None else current_value - previous_value
        if custom_threshold is not None:
            alert_required = previous_value is not None and delta_value > custom_threshold
        else:
            alert_required = (
                previous_value is not None
                and threshold > 0
                and delta_value >= threshold
            )
        history_id = db.insert_followed_position_history({
            "proxy_wallet": wallet,
            "user_name": user_name,
            "position_value": current_value,
            "previous_position_value": previous_value,
            "delta_value": delta_value,
            "max_profit": max_profit,
            "threshold_value": threshold,
            "alert_required": alert_required,
            "alert_sent": False,
            "error_msg": error_msg,
            "created_at": now_str,
        })

        if not alert_required or not history_id:
            return None
        return {
            "history_id": history_id,
            "user_name": user_name or wallet[:10],
            "wallet": wallet,
            "profile_url": POLYMARKET_ZH_PROFILE_URL.format(wallet=wallet),
            "note": str(account.get("note") or "").strip(),
            "delta_value": delta_value,
            "previous_position_value": previous_value,
            "current_position_value": current_value,
        }

    @staticmethod
    def _parse_threshold(value):
        if value is None or str(value).strip() == "":
            return None
        try:
            parsed = float(value)
        except Exception:
            return None
        return parsed if parsed >= 0 else None

    def _send_alert_email(self, rows: List[Dict[str, Any]]):
        if not self._email_config_ready():
            self._log("[follow-position-monitor] email config missing, skip alert email")
            return False

        msg = MIMEMultipart("alternative")
        msg["Subject"] = ALERT_SUBJECT
        msg["From"] = EMAIL_SENDER
        msg["To"] = ", ".join(EMAIL_RECIPIENTS)

        html_body = self._build_email_html(rows)
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        if EMAIL_USE_SSL:
            smtp = smtplib.SMTP_SSL(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
        else:
            smtp = smtplib.SMTP(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
            smtp.starttls()
        try:
            smtp.login(EMAIL_SENDER, EMAIL_AUTH_CODE)
            smtp.sendmail(EMAIL_SENDER, EMAIL_RECIPIENTS, msg.as_string())
            return True
        finally:
            smtp.quit()

    @staticmethod
    def _build_email_html(rows: List[Dict[str, Any]]) -> str:
        tr_html = []
        for row in rows:
            user_name = html.escape(str(row.get("user_name") or ""))
            profile_url_raw = str(row.get("profile_url") or "")
            profile_url = html.escape(profile_url_raw, quote=True)
            profile_url_display = FollowedPositionMonitor._format_wrappable_url(profile_url_raw)
            note = html.escape(str(row.get("note") or ""))
            delta_value = float(row.get("delta_value") or 0)
            previous_value = row.get("previous_position_value")
            current_value = row.get("current_position_value")
            change_ratio = FollowedPositionMonitor._format_position_change_ratio(
                previous_value,
                current_value,
            )
            detail = FollowedPositionMonitor._format_position_change_detail(
                previous_value,
                current_value,
            )
            tr_html.append(
                "<tr>"
                f"<td>{user_name}</td>"
                f"<td>{delta_value:,.2f}</td>"
                f"<td>{html.escape(change_ratio)}</td>"
                f"<td>{html.escape(detail)}</td>"
                f"<td>{note}</td>"
                "<td style='max-width:220px;white-space:normal;word-break:break-all;"
                "overflow-wrap:anywhere;'>"
                f"<a href=\"{profile_url}\" style=\"white-space:normal;word-break:break-all;"
                f"overflow-wrap:anywhere;color:#0d6efd;\">{profile_url_display}</a></td>"
                "</tr>"
            )
        return (
            "<html><body>"
            "<p>以下关注账号持仓价值出现异常变动，请跟进：</p>"
            "<table border='1' cellpadding='6' cellspacing='0' "
            "style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:14px;"
            "width:100%;max-width:100%;table-layout:fixed;'>"
            "<thead><tr><th>账号名</th><th>变动金额（USDC）</th><th>变动比例</th>"
            "<th>持仓变动明细</th><th>用户备注</th><th>账号地址</th></tr></thead>"
            f"<tbody>{''.join(tr_html)}</tbody>"
            "</table>"
            "</body></html>"
        )

    @staticmethod
    def _format_wrappable_url(value: str) -> str:
        text = html.escape(str(value or ""))
        for token in ("/", "?", "&", "=", "-"):
            text = text.replace(token, token + "<wbr>")
        return text

    @staticmethod
    def _format_position_change_ratio(previous_value, current_value) -> str:
        previous = float(previous_value or 0)
        current = float(current_value or 0)
        if previous == 0:
            return "无法计算"
        ratio = (current - previous) / previous
        return FollowedPositionMonitor._format_percent(ratio)

    @staticmethod
    def _format_position_change_detail(previous_value, current_value) -> str:
        previous = float(previous_value or 0)
        current = float(current_value or 0)
        return (
            f"上次持仓价值{FollowedPositionMonitor._format_usdc(previous)}，"
            f"当前持仓价值{FollowedPositionMonitor._format_usdc(current)}"
        )

    @staticmethod
    def _format_percent(value: float) -> str:
        percent = value * 100
        if abs(percent - round(percent)) < 0.005:
            return f"{round(percent):.0f}%"
        return f"{percent:.2f}%"

    @staticmethod
    def _format_usdc(value: float) -> str:
        if abs(value - round(value)) < 0.005:
            return f"{round(value):,}"
        return f"{value:,.2f}"

    @staticmethod
    def _email_config_ready() -> bool:
        return bool(EMAIL_SMTP_HOST and EMAIL_SENDER and EMAIL_AUTH_CODE and EMAIL_RECIPIENTS)
