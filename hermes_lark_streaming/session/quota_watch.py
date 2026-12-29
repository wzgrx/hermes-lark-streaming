"""Monitor quota spikes and stop detached jobs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import jobs
    from .controller import Controller

_logger = logging.getLogger("hermes_lark_streaming")


class QuotaWatcher:
    def __init__(self, controller: Controller) -> None:
        self.ctl = controller

    def stop_job(self, *, job_id: str, chat_id: str) -> bool:
        """The card's ⏹ 停止任务: stop the job, then say what happened in the chat (Hermes never sees the
        click). Jobs only the quota watch found carry their unit name in the id."""
        from .controller import jobs

        job = self.ctl._jobs.get(job_id)
        if job is None and job_id.startswith("unit:"):
            job = jobs.Job(chat_id=chat_id, command="", unit=job_id[5:])
        loop = self.ctl._get_loop()
        if job is None or loop is None:
            return False
        self.ctl._fire(self.ctl._stop_job(job, chat_id), loop)
        return True

    async def _stop_job(self, job: jobs.Job, chat_id: str) -> None:
        from .controller import jobs

        try:
            outcome = await jobs.stop(job)
        except Exception as exc:
            outcome = f"停止 {job.label} 失败 · {type(exc).__name__}"
        _logger.info("background job stop: job=%s %s", job.id, outcome)
        with contextlib.suppress(Exception):
            client = await self.ctl._client_for(chat_id)
            await client.send_text(chat_id, f"⏹ {outcome}")

    def _alert_chat(self) -> str:
        chats = self.ctl.details_config.account_chats or self.ctl.details_config.allowed_chats
        return chats[0] if chats else ""

    async def _quota_watch(self) -> None:
        """Every ten minutes read each Go key's 5-hour window; a rise of ten points within half an hour
        that Hermes' own requests do not explain gets an alert card with the running background jobs."""
        from .controller import _WATCH_EVERY_SEC

        while True:
            try:
                await self.ctl._check_quota()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.debug("quota watch failed", exc_info=True)
            await asyncio.sleep(_WATCH_EVERY_SEC)

    async def _check_quota(self, now: float | None = None) -> None:
        from .controller import _ALERT_GAP_SEC, _SPIKE_POINTS, _SPIKE_WINDOW_SEC, time

        now = time.time() if now is None else now
        for label, used in await asyncio.to_thread(self.ctl._rolling_usage):
            seen = [(t, u) for t, u in self.ctl._usage_seen.get(label, []) if now - t <= _SPIKE_WINDOW_SEC]
            seen.append((now, used))
            self.ctl._usage_seen[label] = seen
            low_t, low = min(seen, key=lambda item: item[1])
            if used - low < _SPIKE_POINTS or now - self.ctl._alerted.get(label, 0.0) < _ALERT_GAP_SEC:
                continue
            self.ctl._alerted[label] = now
            await self.ctl._send_spike_alert(label, low, used, low_t, now)

    def _rolling_usage(self) -> list[tuple[str, float]]:
        """``(label, used %)`` of each configured Go key's 5-hour window, straight from Go's usage API."""
        import json as _json
        import os
        import urllib.request

        from .controller import ENDPOINTS

        out = []
        for row in self.ctl.details_config.account_settings().get("accounts") or []:
            if not isinstance(row, dict) or row.get("provider") != "opencode-go" or not row.get("key_env"):
                continue
            key = os.environ.get(str(row["key_env"]), "")
            if not key:
                continue
            request = urllib.request.Request(ENDPOINTS["opencode-go"],
                                             headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    window = (_json.load(response).get("usage") or {}).get("rolling") or {}
            except Exception:
                continue
            if isinstance(window.get("percent"), (int, float)):
                out.append((str(row.get("label") or row["key_env"]), float(window["percent"])))
        return out

    async def _send_spike_alert(self, label: str, low: float, used: float, since: float, now: float) -> None:
        from ..card.render import job_elements
        from ..details.ledger import UsageLedger
        from .controller import jobs

        report = await asyncio.to_thread(
            UsageLedger(self.ctl.details_config.ledger_path()).report, start=since, end=now, group_by="provider",
            timezone=self.ctl.details_config.zone,
        )
        go: dict[str, Any] = next((g for g in report.get("groups") or [] if g.get("key") == ["opencode-go"]), {})
        minutes = max(1, round((now - since) / 60))
        lines = [f"**⚠️ 额度突增 · {label}**",
                 f"5 小时用量 {low:.0f}% → **{used:.0f}%** · {minutes} 分钟内 +{used - low:.0f}",
                 f"同期 Hermes 自己只发了 {go.get('requests') or 0} 次 Go 请求"
                 " · 多出来的多半是后台任务或别的程序在用这个 key"]
        elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(lines), "text_size": "normal_v2"}]
        running: list[tuple[str, str]] = []
        for job in list(self.ctl._jobs.values()):
            if not job.stopped and await jobs.alive(job):
                running.append((job.id, job.describe()))
        tracked = {job.unit for job in self.ctl._jobs.values() if job.unit}
        running += [(f"unit:{unit}", f"{unit} · {desc[:80]}") for unit, desc in await jobs.running_units()
                    if unit not in tracked]
        for job_id, description in running[:6]:
            elements.extend(job_elements(description, job_id))
        if not running:
            elements.append({"tag": "markdown", "content": "没有找到在跑的后台任务 · 请检查是否有别处在用这个 key",
                             "text_size": "notation"})
        card = {"schema": "2.0", "config": {"update_multi": True, "summary": {"content": f"额度突增 {label}"}},
                "body": {"elements": elements}}
        chat = self.ctl._alert_chat()
        client = await self.ctl._client_for(chat)
        await client.send_card(chat, card)
        _logger.warning("quota spike alert: %s %.0f%% -> %.0f%% in %d min, jobs=%d", label, low, used, minutes,
                        len(running))
