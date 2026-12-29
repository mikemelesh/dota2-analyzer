"""Telegram bot for automatic Dota 2 match predictions, drafts, and outcome stats.

Uses pure httpx against the official Telegram Bot API (zero extra dependencies):
- Broadcasts a prediction card once per pro live match as soon as a complete 5x5 draft appears,
  simultaneously freezing the live baseline in SQLite (`captured_stage="live"`).
- Sends a follow-up result card (replying to the original prediction) when the match finishes,
  recording `radiant_win` without recalculating probabilities and showing updated live-verified accuracy.
- Supports channel/chat broadcast via `TELEGRAM_CHAT_ID` plus personal subscriptions via `/start` & `/stop`,
  and interactive commands `/live`, `/stats`, `/predict <match_id>`, `/help`.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.telegram import TelegramNotification, TelegramSubscriber
from app.services.combine import combined_pre_draft
from app.services.draft import draft_win_probability
from app.services.live import live_win_probability
from app.services.opendota import (
    get_heroes_constants,
    get_live_games,
    get_match,
    get_pro_matches,
)
from app.services.prediction_store import (
    compute_accuracy_stats,
    get_snapshot,
    record_match_outcome,
    save_baseline_snapshot,
    save_full_snapshot,
)
from app.services.prematch import prematch_win_probability

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"


def _esc(val: Any) -> str:
    return html.escape(str(val)) if val is not None else ""


def _pct(p: float | None) -> str:
    if p is None:
        return "—"
    return f"{p * 100:.1f}%"


def _favored_label(rad_prob: float, rad_name: str, dire_name: str) -> tuple[str, float]:
    if abs(rad_prob - 0.5) < 0.0005:
        return ("Равные шансы", 0.5)
    if rad_prob > 0.5:
        return (rad_name, rad_prob)
    return (dire_name, 1.0 - rad_prob)


def _prob_bar(rad_prob: float, width: int = 10) -> str:
    filled = max(0, min(width, round(rad_prob * width)))
    return "🟩" * filled + "🟥" * (width - filled)


def _hero_name(heroes_map: dict[str, Any], hero_id: int) -> str:
    entry = heroes_map.get(str(hero_id))
    if not entry and heroes_map:
        for v in heroes_map.values():
            if isinstance(v, dict) and v.get("id") == hero_id:
                entry = v
                break
    if isinstance(entry, dict):
        return (
            entry.get("localized_name")
            or (entry.get("name") or "").replace("npc_dota_hero_", "").replace("_", " ").title()
            or f"Hero #{hero_id}"
        )
    return f"Hero #{hero_id}"


def _format_duration(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return "0:00"
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


def _match_links(match_id: int) -> str:
    links = [f'<a href="https://www.opendota.com/matches/{match_id}">OpenDota</a>']
    if settings.APP_PUBLIC_URL:
        base = settings.APP_PUBLIC_URL.rstrip("/")
        links.insert(0, f'<a href="{_esc(base)}/match/{match_id}">Аналитика</a>')
    return " · ".join(links)


def _extract_live_picks(game: dict) -> tuple[list[dict], list[dict]]:
    rad: list[dict] = []
    dire: list[dict] = []
    for p in game.get("players") or []:
        if not isinstance(p, dict):
            continue
        hid = int(p.get("hero_id") or 0)
        if hid <= 0:
            continue
        team = p.get("team")
        item = {
            "hero_id": hid,
            "account_id": int(p.get("account_id") or 0),
            "name": p.get("name") or p.get("personaname") or "",
        }
        if team == 0:
            rad.append(item)
        elif team == 1:
            dire.append(item)
    return rad, dire


def _extract_match_picks(match: dict) -> tuple[list[dict], list[dict]]:
    rad: list[dict] = []
    dire: list[dict] = []
    for p in match.get("players") or []:
        if not isinstance(p, dict):
            continue
        hid = int(p.get("hero_id") or 0)
        if hid <= 0:
            continue
        is_rad = p.get("isRadiant")
        slot = p.get("player_slot")
        item = {
            "hero_id": hid,
            "account_id": int(p.get("account_id") or 0),
            "name": p.get("name") or p.get("personaname") or "",
        }
        if is_rad is True or (isinstance(slot, int) and slot < 128):
            rad.append(item)
        else:
            dire.append(item)
    return rad, dire


def _format_roster(picks: list[dict], heroes_map: dict[str, Any]) -> str:
    parts = []
    for p in picks[:5]:
        h_name = _esc(_hero_name(heroes_map, p["hero_id"]))
        pl = (p.get("name") or "").strip()
        if pl:
            parts.append(f"• {h_name} (<i>{_esc(pl)}</i>)")
        else:
            parts.append(f"• {h_name}")
    return "\n".join(parts) if parts else "• —"


def _pair_pct(rad_prob: float | None) -> str:
    if rad_prob is None:
        return "—"
    return f"{rad_prob * 100:.1f}% / {(1.0 - rad_prob) * 100:.1f}%"


def _team_vs_line(rad_name: str, dire_name: str, rad_prob: float) -> str:
    return (
        f"🟢 {_esc(rad_name)}: <b>{_pct(rad_prob)}</b>  |  "
        f"🔴 {_esc(dire_name)}: <b>{_pct(1.0 - rad_prob)}</b>"
    )


def _gold_lead_label(gold_lead: int | None, rad_name: str, dire_name: str) -> str:
    if not gold_lead:
        return "ровно по золоту"
    amt = f"{abs(int(gold_lead)):,}".replace(",", " ")
    if gold_lead > 0:
        return f"🟢 {_esc(rad_name)} +{amt}g"
    return f"🔴 {_esc(dire_name)} +{amt}g"


def format_prediction_message(
    *,
    match_id: int,
    radiant_name: str,
    dire_name: str,
    league_name: str | None,
    prematch_prob: float,
    pre_components: dict[str, Any],
    draft_prob: float,
    combined_prob: float,
    live_prob: float | None,
    game_time: int | None,
    rad_picks: list[dict],
    dire_picks: list[dict],
    heroes_map: dict[str, Any],
    captured_stage: str = "live",
    gold_lead: int | None = None,
) -> str:
    fav_team, fav_prob = _favored_label(combined_prob, radiant_name, dire_name)
    fav_icon = "⚖️" if abs(combined_prob - 0.5) < 0.0005 else ("🟢" if combined_prob > 0.5 else "🔴")

    lines: list[str] = []
    if league_name:
        lines.append(f"🏆 <b>{_esc(league_name)}</b>")
    lines.append(f"⚔️ 🟢 <b>{_esc(radiant_name)}</b> (Radiant)  vs  🔴 <b>{_esc(dire_name)}</b> (Dire)")
    lines.append("")

    # 1. Pre-match (team strength)
    lines.append("1️⃣ <b>Шансы до матча (команды):</b>")
    lines.append(_team_vs_line(radiant_name, dire_name, prematch_prob))
    rating_p = pre_components.get("rating_probability")
    form_p = pre_components.get("form_probability")
    h2h_p = pre_components.get("h2h_probability")
    lines.append(
        f"<i>Elo: {_pair_pct(rating_p)} · Форма: {_pair_pct(form_p)} · H2H: {_pair_pct(h2h_p)}</i>"
    )
    lines.append("")

    # 2. Draft (heroes & players)
    lines.append("2️⃣ <b>Шансы по драфту (герои + игроки):</b>")
    lines.append(_team_vs_line(radiant_name, dire_name, draft_prob))
    lines.append("")

    # 3. Combined final prediction
    lines.append("🎯 <b>Итоговый прогноз (команды + драфт):</b>")
    lines.append(_team_vs_line(radiant_name, dire_name, combined_prob))
    lines.append(_prob_bar(combined_prob))
    if abs(combined_prob - 0.5) < 0.0005:
        lines.append("⚖️ Фаворит: <b>равные шансы (50/50)</b>")
    else:
        lines.append(f"🏆 Фаворит: <b>{fav_icon} {_esc(fav_team)} — {_pct(fav_prob)}</b>")

    # 4. Current live state (if match already running)
    if live_prob is not None and game_time and game_time > 0:
        lines.append("")
        lead_txt = _gold_lead_label(gold_lead, radiant_name, dire_name)
        lines.append(f"⏱ <b>Сейчас в live ({_format_duration(game_time)}, {lead_txt}):</b>")
        lines.append(_team_vs_line(radiant_name, dire_name, live_prob))

    lines.append("")
    lines.append(f"🟢 <b>Драфт {_esc(radiant_name)}:</b>")
    lines.append(_format_roster(rad_picks, heroes_map))
    lines.append(f"🔴 <b>Драфт {_esc(dire_name)}:</b>")
    lines.append(_format_roster(dire_picks, heroes_map))
    lines.append("")

    stage_note = (
        "🔒 Прогноз заморожен в live — результат матча не пересчитает статистику"
        if captured_stage in ("live", "prematch")
        else "📦 Пост-матчевый снимок (заморожен)"
    )
    lines.append(f"<i>{stage_note}</i>")
    lines.append(f"ID: <code>{match_id}</code> · {_match_links(match_id)}")
    return "\n".join(lines)


def format_result_message(
    *,
    match_id: int,
    radiant_name: str,
    dire_name: str,
    league_name: str | None,
    radiant_win: bool,
    radiant_score: int | None,
    dire_score: int | None,
    duration: int | None,
    predicted_rad_prob: float,
    stats: dict[str, Any],
) -> str:
    correct = (predicted_rad_prob >= 0.5 and radiant_win) or (
        predicted_rad_prob < 0.5 and not radiant_win
    )
    verdict = "✅ <b>Прогноз зашёл!</b>" if correct else "❌ <b>Прогноз не зашёл</b>"
    winner = radiant_name if radiant_win else dire_name
    win_icon = "🟢" if radiant_win else "🔴"
    fav_team, fav_prob = _favored_label(predicted_rad_prob, radiant_name, dire_name)

    lines = [verdict]
    if league_name:
        lines.append(f"🏆 <b>{_esc(league_name)}</b>")
    score_part = (
        f" ({radiant_score}:{dire_score}, {_format_duration(duration)})"
        if radiant_score is not None and dire_score is not None
        else ""
    )
    lines.append(f"⚔️ 🟢 {_esc(radiant_name)} vs 🔴 {_esc(dire_name)}{score_part}")
    lines.append(f"🏁 Победитель: <b>{win_icon} {_esc(winner)}</b>")
    lines.append("")
    lines.append("🎯 <b>Наш замороженный прогноз был:</b>")
    lines.append(_team_vs_line(radiant_name, dire_name, predicted_rad_prob))
    lines.append(f"Фаворит: <b>{_esc(fav_team)} ({_pct(fav_prob)})</b>")

    fwd = (stats.get("forward") or {}).get("combined") or {}
    if fwd.get("total", 0) > 0:
        lines.append("")
        lines.append(
            f"📊 Live-verified точность: <b>{fwd['correct']}/{fwd['total']} "
            f"({_pct(fwd.get('accuracy'))})</b>"
        )
    lines.append(f"ID: <code>{match_id}</code> · {_match_links(match_id)}")
    return "\n".join(lines)


def format_stats_message(stats: dict[str, Any]) -> str:
    fwd = stats.get("forward") or {}
    post = stats.get("post_match") or {}
    pending = stats.get("pending_live", 0)

    def _fmt_bucket(title: str, bucket: dict[str, Any]) -> list[str]:
        cmb = bucket.get("combined") or {}
        if not cmb.get("total"):
            return [f"<b>{title}:</b> пока нет завершённых матчей"]
        pre = bucket.get("prematch") or {}
        drf = bucket.get("draft") or {}
        rat = bucket.get("rating") or {}
        frm = bucket.get("form") or {}
        return [
            f"<b>{title} ({cmb['total']} матчей):</b>",
            f"• Combined: <b>{cmb['correct']}/{cmb['total']} ({_pct(cmb.get('accuracy'))})</b>",
            f"• Pre-match: {pre.get('correct', 0)}/{pre.get('total', 0)} ({_pct(pre.get('accuracy'))}) "
            f"| Draft: {drf.get('correct', 0)}/{drf.get('total', 0)} ({_pct(drf.get('accuracy'))})",
            f"• Elo: {rat.get('correct', 0)}/{rat.get('total', 0)} ({_pct(rat.get('accuracy'))}) "
            f"| Form: {frm.get('correct', 0)}/{frm.get('total', 0)} ({_pct(frm.get('accuracy'))})",
        ]

    lines = ["📊 <b>Статистика точности Dota 2 Analyzer</b>", ""]
    lines.extend(_fmt_bucket("Live-verified (без утечек)", fwd))
    lines.append(f"🔒 Заморожено live-матчей в ожидании результата: <b>{pending}</b>")
    lines.append("")
    lines.extend(_fmt_bucket("Post-match архив", post))
    return "\n".join(lines)


def configured_chat_ids() -> list[str]:
    raw = settings.TELEGRAM_CHAT_ID or ""
    return [c.strip() for c in raw.split(",") if c.strip()]


def get_all_target_chat_ids(db: Session) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for cid in configured_chat_ids():
        if cid not in seen:
            seen.add(cid)
            ids.append(cid)
    rows = db.query(TelegramSubscriber).filter(TelegramSubscriber.active.is_(True)).all()
    for r in rows:
        if r.chat_id not in seen:
            seen.add(r.chat_id)
            ids.append(r.chat_id)
    return ids


def upsert_subscriber(
    db: Session,
    *,
    chat_id: str,
    username: str | None = None,
    first_name: str | None = None,
    chat_type: str = "private",
    active: bool = True,
) -> TelegramSubscriber:
    row = db.get(TelegramSubscriber, chat_id)
    if row is None:
        row = TelegramSubscriber(
            chat_id=chat_id,
            username=username,
            first_name=first_name,
            chat_type=chat_type,
            active=active,
        )
        db.add(row)
    else:
        row.active = active
        if username is not None:
            row.username = username
        if first_name is not None:
            row.first_name = first_name
        row.chat_type = chat_type
    db.commit()
    db.refresh(row)
    return row


class TelegramBotClient:
    """Thin async wrapper around the official Telegram Bot HTTP API."""

    def __init__(self, token: str) -> None:
        self.token = token
        self._client: httpx.AsyncClient | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=f"{TELEGRAM_API_BASE}/bot{self.token}",
                timeout=35.0,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def get_me(self) -> dict[str, Any]:
        c = await self._http()
        r = await c.get("/getMe")
        r.raise_for_status()
        return r.json().get("result", {})

    async def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict[str, Any]]:
        c = await self._http()
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": json.dumps(["message"])}
        if offset is not None:
            params["offset"] = offset
        r = await c.get("/getUpdates", params=params, timeout=timeout + 10.0)
        if r.status_code == 409:
            raise RuntimeError(
                "Telegram getUpdates conflict (409): another bot instance is already polling this token."
            )
        r.raise_for_status()
        return r.json().get("result", [])

    async def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: int | None = None,
    ) -> int | None:
        c = await self._http()
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
            payload["allow_sending_without_reply"] = True
        r = await c.post("/sendMessage", json=payload)
        if r.status_code == 403:
            # User blocked bot or bot removed from chat
            raise PermissionError(f"Telegram 403 Forbidden for chat_id={chat_id}")
        r.raise_for_status()
        res = r.json().get("result") or {}
        return res.get("message_id")


class TelegramBotRunner:
    """Coordinates background live-match monitoring + interactive command polling."""

    def __init__(self, token: str | None = None, session_factory=SessionLocal) -> None:
        self.token = token if token is not None else settings.TELEGRAM_BOT_TOKEN
        self.session_factory = session_factory
        self.client: TelegramBotClient | None = TelegramBotClient(self.token) if self.token else None
        self._tasks: list[asyncio.Task] = []
        self._stop_event = asyncio.Event()
        self._update_offset: int | None = None
        self.bot_username: str | None = None
        self.started_at: float | None = None
        self.last_monitor_ok: float | None = None
        self.last_error: str | None = None

    @property
    def is_running(self) -> bool:
        return any(not t.done() for t in self._tasks)

    async def start(self) -> bool:
        if not self.client or not self.token:
            logger.info("Telegram bot disabled (TELEGRAM_BOT_TOKEN not set).")
            return False
        if self.is_running:
            return True
        self._stop_event.clear()
        try:
            me = await self.client.get_me()
            self.bot_username = me.get("username")
            logger.info("Telegram bot authenticated as @%s", self.bot_username or "unknown")
        except Exception as e:
            self.last_error = f"getMe failed: {e}"
            logger.error("Telegram bot failed to authenticate: %s", e)
            return False

        self.started_at = time.time()
        self._tasks = [
            asyncio.create_task(self._monitor_loop(), name="tg-monitor-loop"),
            asyncio.create_task(self._commands_loop(), name="tg-commands-loop"),
        ]
        return True

    async def stop(self) -> None:
        self._stop_event.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self.client:
            await self.client.close()

    def status_dict(self, db: Session) -> dict[str, Any]:
        sub_count = db.query(TelegramSubscriber).filter(TelegramSubscriber.active.is_(True)).count()
        sent_preds = (
            db.query(TelegramNotification)
            .filter(TelegramNotification.prediction_sent.is_(True))
            .count()
        )
        sent_results = (
            db.query(TelegramNotification)
            .filter(TelegramNotification.result_sent.is_(True))
            .count()
        )
        return {
            "enabled": bool(self.token and settings.TELEGRAM_BOT_ENABLED),
            "running": self.is_running,
            "bot_username": self.bot_username,
            "configured_chats": len(configured_chat_ids()),
            "active_subscribers": sub_count,
            "predictions_sent": sent_preds,
            "results_sent": sent_results,
            "poll_interval_sec": settings.TELEGRAM_POLL_INTERVAL_SEC,
            "last_error": self.last_error,
        }

    async def _broadcast(
        self,
        db: Session,
        text: str,
        *,
        reply_map: dict[str, int] | None = None,
    ) -> dict[str, int]:
        if not self.client:
            return {}
        sent_ids: dict[str, int] = {}
        targets = get_all_target_chat_ids(db)
        for cid in targets:
            reply_id = reply_map.get(cid) if reply_map else None
            try:
                msg_id = await self.client.send_message(cid, text, reply_to_message_id=reply_id)
                if msg_id is not None:
                    sent_ids[cid] = msg_id
            except PermissionError:
                logger.warning("Deactivating unreachable Telegram subscriber chat_id=%s", cid)
                sub = db.get(TelegramSubscriber, cid)
                if sub:
                    sub.active = False
                    db.commit()
            except Exception as e:
                logger.warning("Failed sending Telegram message to %s: %s", cid, e)
        return sent_ids

    async def _compute_or_load_live_baseline(
        self,
        db: Session,
        *,
        match_id: int,
        rad_team_id: int,
        dire_team_id: int,
        rad_picks: list[dict],
        dire_picks: list[dict],
        start_time: int | None,
    ) -> tuple[float, dict[str, Any], float, float, str]:
        """Return (prematch, pre_components, draft, combined, captured_stage) and freeze baseline."""
        cached = get_snapshot(db, match_id)
        if cached and (cached.frozen or cached.baseline_frozen) and cached.draft_probability is not None:
            pre = float(cached.prematch_probability)
            drf = float(cached.draft_probability)
            cmb = float(
                cached.combined_probability
                if cached.combined_probability is not None
                else round(combined_pre_draft(pre, drf), 4)
            )
            comps = {
                "rating_probability": cached.rating_probability,
                "form_probability": cached.form_probability,
                "h2h_probability": cached.h2h_probability,
            }
            return pre, comps, drf, cmb, (cached.captured_stage or "live")

        pre_res, draft_res = await asyncio.gather(
            prematch_win_probability(
                rad_team_id,
                dire_team_id,
                before_start_time=start_time,
                exclude_match_id=match_id,
            ),
            draft_win_probability(
                rad_picks,
                dire_picks,
                include_lineup_history=False,
                exclude_match_id=match_id,
                before_start_time=start_time,
            ),
        )
        pre = float(pre_res["radiant_win_probability"])
        comps = pre_res.get("components") or {}
        drf = float(draft_res["radiant_win_probability"])
        cmb = round(combined_pre_draft(pre, drf), 4)

        saved = save_baseline_snapshot(
            db,
            match_id=match_id,
            radiant_team_id=rad_team_id,
            dire_team_id=dire_team_id,
            start_time=start_time,
            prematch_probability=pre,
            pre_match_components=comps,
            draft_probability=drf,
            combined_probability=cmb,
            draft_breakdown={
                "radiant_pick_scores": draft_res.get("radiant_pick_scores", []),
                "dire_pick_scores": draft_res.get("dire_pick_scores", []),
                "radiant_pick_breakdown": draft_res.get("radiant_pick_breakdown", []),
                "dire_pick_breakdown": draft_res.get("dire_pick_breakdown", []),
                "draft_matchup_wr": draft_res.get("draft_matchup_wr"),
            },
            captured_stage="live",
        )
        return (
            float(saved.prematch_probability),
            comps,
            float(saved.draft_probability),
            float(saved.combined_probability),
            saved.captured_stage,
        )

    async def process_once(self) -> dict[str, int]:
        """Run one monitoring cycle: detect new 5x5 live drafts and settle finished alerts."""
        sent_preds = 0
        sent_results = 0

        with self.session_factory() as db:
            targets = get_all_target_chat_ids(db)
            if not targets:
                return {"predictions_sent": 0, "results_sent": 0}

            heroes_map: dict[str, Any] = {}
            try:
                heroes_map = await get_heroes_constants()
            except Exception as e:
                logger.warning("Could not load hero constants for Telegram bot: %s", e)

            # 1. Check live pro games for new complete 5v5 drafts
            try:
                live_games = await get_live_games()
            except Exception as e:
                self.last_error = f"get_live_games: {e}"
                logger.warning("Telegram monitor get_live_games failed: %s", e)
                live_games = []

            active_live_ids: set[int] = set()
            for g in live_games:
                if not isinstance(g, dict):
                    continue
                if g.get("deactivate_time"):
                    continue
                rad_tid = int(g.get("team_id_radiant") or 0)
                dire_tid = int(g.get("team_id_dire") or 0)
                if not rad_tid or not dire_tid:
                    continue
                try:
                    match_id = int(g.get("match_id") or 0)
                except (TypeError, ValueError):
                    continue
                if not match_id:
                    continue
                active_live_ids.add(match_id)

                notif = db.get(TelegramNotification, match_id)
                if notif and notif.prediction_sent:
                    continue

                rad_picks, dire_picks = _extract_live_picks(g)
                if len(rad_picks) < 5 or len(dire_picks) < 5:
                    continue

                start_ts = g.get("activate_time")
                try:
                    pre, comps, drf, cmb, stage = await self._compute_or_load_live_baseline(
                        db,
                        match_id=match_id,
                        rad_team_id=rad_tid,
                        dire_team_id=dire_tid,
                        rad_picks=rad_picks,
                        dire_picks=dire_picks,
                        start_time=int(start_ts) if start_ts else None,
                    )
                except Exception as e:
                    logger.warning("Prediction failed for live match %s: %s", match_id, e)
                    continue

                # Optional confidence threshold filter
                favored_conf = max(cmb, 1.0 - cmb)
                if favored_conf < settings.TELEGRAM_MIN_CONFIDENCE:
                    continue

                game_time = int(g.get("game_time") or 0)
                live_prob = None
                if game_time > 0:
                    lv = live_win_probability(
                        match_id=match_id,
                        game_time=game_time,
                        radiant_gold_lead=int(g.get("radiant_lead") or 0),
                        radiant_xp_lead=0,
                        towers_destroyed={},
                        player_items=[],
                        draft_probability=drf,
                        prematch_probability=pre,
                        db=db,
                    )
                    live_prob = lv["radiant_win_probability"]

                rad_name = g.get("team_name_radiant") or f"Team {rad_tid}"
                dire_name = g.get("team_name_dire") or f"Team {dire_tid}"
                league_name = g.get("league_name") or None

                text = format_prediction_message(
                    match_id=match_id,
                    radiant_name=rad_name,
                    dire_name=dire_name,
                    league_name=league_name,
                    prematch_prob=pre,
                    pre_components=comps,
                    draft_prob=drf,
                    combined_prob=cmb,
                    live_prob=live_prob,
                    game_time=game_time,
                    rad_picks=rad_picks,
                    dire_picks=dire_picks,
                    heroes_map=heroes_map,
                    captured_stage=stage,
                    gold_lead=int(g.get("radiant_lead") or 0),
                )
                sent_map = await self._broadcast(db, text)
                if sent_map:
                    row = notif or TelegramNotification(match_id=match_id)
                    row.prediction_sent = True
                    row.predicted_radiant_prob = cmb
                    row.radiant_name = rad_name
                    row.dire_name = dire_name
                    row.league_name = league_name
                    row.start_time = int(start_ts) if start_ts else None
                    row.sent_messages_json = json.dumps(sent_map)
                    if not notif:
                        db.add(row)
                    db.commit()
                    sent_preds += 1

            # 2. Check pending alerts for finished matches
            pending_rows = (
                db.query(TelegramNotification)
                .filter(
                    TelegramNotification.prediction_sent.is_(True),
                    TelegramNotification.result_sent.is_(False),
                )
                .all()
            )
            if pending_rows:
                pro_by_id: dict[int, dict[str, Any]] = {}
                try:
                    pro_list = await get_pro_matches()
                    for m in pro_list:
                        if isinstance(m, dict) and m.get("match_id"):
                            pro_by_id[int(m["match_id"])] = m
                except Exception as e:
                    logger.warning("Telegram monitor get_pro_matches failed: %s", e)

                direct_checks = 0
                now_ts = int(time.time())
                for row in pending_rows:
                    if row.match_id in active_live_ids:
                        continue
                    match_info = pro_by_id.get(row.match_id)
                    if match_info is None and direct_checks < 2:
                        # Fallback to /matches/{id} once a match disappears from /live
                        age = (now_ts - row.start_time) if row.start_time else 3600
                        if age >= 1200:
                            direct_checks += 1
                            try:
                                md = await get_match(row.match_id)
                                if isinstance(md, dict) and md.get("radiant_win") is not None:
                                    match_info = md
                            except Exception:
                                pass

                    if not match_info or match_info.get("radiant_win") is None:
                        continue

                    rad_win = bool(match_info["radiant_win"])
                    snap = get_snapshot(db, row.match_id)
                    if snap:
                        record_match_outcome(db, snap, rad_win, freeze=True)

                    stats = compute_accuracy_stats(db)
                    pred_prob = (
                        float(snap.combined_probability)
                        if snap and snap.combined_probability is not None
                        else float(row.predicted_radiant_prob or 0.5)
                    )
                    reply_map: dict[str, int] = {}
                    if row.sent_messages_json:
                        try:
                            reply_map = json.loads(row.sent_messages_json)
                        except json.JSONDecodeError:
                            reply_map = {}

                    res_text = format_result_message(
                        match_id=row.match_id,
                        radiant_name=row.radiant_name or match_info.get("radiant_name") or "Radiant",
                        dire_name=row.dire_name or match_info.get("dire_name") or "Dire",
                        league_name=row.league_name or match_info.get("league_name"),
                        radiant_win=rad_win,
                        radiant_score=match_info.get("radiant_score"),
                        dire_score=match_info.get("dire_score"),
                        duration=match_info.get("duration"),
                        predicted_rad_prob=pred_prob,
                        stats=stats,
                    )
                    await self._broadcast(db, res_text, reply_map=reply_map)
                    row.result_sent = True
                    db.commit()
                    sent_results += 1

        self.last_monitor_ok = time.time()
        self.last_error = None
        return {"predictions_sent": sent_preds, "results_sent": sent_results}

    async def handle_command(self, message: dict[str, Any]) -> None:
        if not self.client:
            return
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            return
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if not chat_id:
            return
        user = message.get("from") or {}
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()

        with self.session_factory() as db:
            if cmd == "/start":
                upsert_subscriber(
                    db,
                    chat_id=chat_id,
                    username=user.get("username"),
                    first_name=user.get("first_name"),
                    chat_type=chat.get("type") or "private",
                    active=True,
                )
                reply = (
                    "👋 <b>Вы подписаны на предикты Dota 2 Analyzer!</b>\n\n"
                    "Как только в про-матче появится полный драфт (5×5), я пришлю прогноз "
                    "с вероятностями и составами, а после окончания матча — итог и обновлённую статистику.\n\n"
                    "<b>Команды:</b>\n"
                    "/live — текущие live про-матчи\n"
                    "/stats — статистика точности бота\n"
                    "/predict &lt;match_id&gt; — разбор конкретного матча\n"
                    "/stop — отключить автоуведомления"
                )
                await self.client.send_message(chat_id, reply)
                return

            if cmd == "/stop":
                upsert_subscriber(
                    db,
                    chat_id=chat_id,
                    username=user.get("username"),
                    first_name=user.get("first_name"),
                    chat_type=chat.get("type") or "private",
                    active=False,
                )
                await self.client.send_message(
                    chat_id,
                    "🔕 Автоуведомления отключены. Чтобы снова включить, отправьте /start.",
                )
                return

            if cmd == "/help":
                await self.client.send_message(
                    chat_id,
                    "<b>Команды Dota 2 Analyzer Bot:</b>\n"
                    "/start — подписаться на авто-предикты\n"
                    "/stop — отписаться\n"
                    "/live — список текущих live про-матчей\n"
                    "/stats — точность модели (live-verified и архив)\n"
                    "/predict &lt;match_id&gt; — прогноз на конкретный матч",
                )
                return

            if cmd == "/stats":
                stats = compute_accuracy_stats(db)
                await self.client.send_message(chat_id, format_stats_message(stats))
                return

            if cmd == "/live":
                try:
                    games = await get_live_games()
                except Exception as e:
                    await self.client.send_message(
                        chat_id, f"⚠️ Не удалось получить live-матчи OpenDota: {_esc(e)}"
                    )
                    return
                pro_live = [
                    g
                    for g in games
                    if isinstance(g, dict)
                    and not g.get("deactivate_time")
                    and g.get("team_id_radiant")
                    and g.get("team_id_dire")
                ][:8]
                if not pro_live:
                    await self.client.send_message(chat_id, "Сейчас нет активных про-матчей в live.")
                    return
                lines = ["🎮 <b>Активные про-матчи (LIVE):</b>", ""]
                for g in pro_live:
                    mid = int(g["match_id"])
                    rn = g.get("team_name_radiant") or "Radiant"
                    dn = g.get("team_name_dire") or "Dire"
                    gt = _format_duration(g.get("game_time"))
                    lead = int(g.get("radiant_lead") or 0)
                    lead_str = _gold_lead_label(lead, rn, dn)
                    snap = get_snapshot(db, mid)
                    pred_line = ""
                    if snap and snap.combined_probability is not None:
                        cp = float(snap.combined_probability)
                        pred_line = f"\n  🎯 Итог: 🟢 {_pct(cp)} vs {_pct(1.0 - cp)} 🔴"
                    lines.append(
                        f"• 🟢 <b>{_esc(rn)}</b> vs 🔴 <b>{_esc(dn)}</b> ({gt}, {lead_str})"
                        f"{pred_line}\n"
                        f"  Разбор: <code>/predict {mid}</code>"
                    )
                await self.client.send_message(chat_id, "\n".join(lines))
                return

            if cmd == "/predict":
                if len(parts) < 2 or not parts[1].isdigit():
                    await self.client.send_message(
                        chat_id, "Использование: <code>/predict 9170465167</code>"
                    )
                    return
                match_id = int(parts[1])
                await self._send_on_demand_prediction(db, chat_id, match_id)

    async def _send_on_demand_prediction(self, db: Session, chat_id: str, match_id: int) -> None:
        assert self.client is not None
        try:
            heroes_map = await get_heroes_constants()
        except Exception:
            heroes_map = {}

        # Try live games first, then /matches/{id}
        live_game = None
        try:
            for g in await get_live_games():
                if isinstance(g, dict) and str(g.get("match_id")) == str(match_id):
                    live_game = g
                    break
        except Exception:
            pass

        if live_game:
            rad_picks, dire_picks = _extract_live_picks(live_game)
            rad_tid = int(live_game.get("team_id_radiant") or 0)
            dire_tid = int(live_game.get("team_id_dire") or 0)
            start_ts = live_game.get("activate_time")
            if len(rad_picks) >= 5 and len(dire_picks) >= 5 and rad_tid and dire_tid:
                pre, comps, drf, cmb, stage = await self._compute_or_load_live_baseline(
                    db,
                    match_id=match_id,
                    rad_team_id=rad_tid,
                    dire_team_id=dire_tid,
                    rad_picks=rad_picks,
                    dire_picks=dire_picks,
                    start_time=int(start_ts) if start_ts else None,
                )
            else:
                pre_res = await prematch_win_probability(rad_tid, dire_tid, exclude_match_id=match_id)
                pre = float(pre_res["radiant_win_probability"])
                comps = pre_res.get("components") or {}
                drf_res = await draft_win_probability(rad_picks, dire_picks, include_lineup_history=False)
                drf = float(drf_res["radiant_win_probability"])
                cmb = round(combined_pre_draft(pre, drf), 4)
                stage = "live"
            game_time = int(live_game.get("game_time") or 0)
            lv = (
                live_win_probability(
                    match_id=match_id,
                    game_time=game_time,
                    radiant_gold_lead=int(live_game.get("radiant_lead") or 0),
                    radiant_xp_lead=0,
                    towers_destroyed={},
                    player_items=[],
                    draft_probability=drf,
                    prematch_probability=pre,
                    db=db,
                )
                if game_time > 0
                else None
            )
            msg = format_prediction_message(
                match_id=match_id,
                radiant_name=live_game.get("team_name_radiant") or "Radiant",
                dire_name=live_game.get("team_name_dire") or "Dire",
                league_name=live_game.get("league_name"),
                prematch_prob=pre,
                pre_components=comps,
                draft_prob=drf,
                combined_prob=cmb,
                live_prob=lv["radiant_win_probability"] if lv else None,
                game_time=game_time,
                rad_picks=rad_picks,
                dire_picks=dire_picks,
                heroes_map=heroes_map,
                captured_stage=stage,
                gold_lead=int(live_game.get("radiant_lead") or 0),
            )
            await self.client.send_message(chat_id, msg)
            return

        # Finished / historical match
        try:
            md = await get_match(match_id)
        except Exception as e:
            await self.client.send_message(chat_id, f"⚠️ Матч <code>{match_id}</code> не найден: {_esc(e)}")
            return

        rad_picks, dire_picks = _extract_match_picks(md)
        rad_tid = int(md.get("radiant_team_id") or 0)
        dire_tid = int(md.get("dire_team_id") or 0)
        start_ts = md.get("start_time")
        rad_win = md.get("radiant_win")

        snap = get_snapshot(db, match_id)
        if snap and (snap.frozen or snap.baseline_frozen) and snap.draft_probability is not None:
            record_match_outcome(db, snap, rad_win, freeze=True)
            pre = float(snap.prematch_probability)
            comps = {
                "rating_probability": snap.rating_probability,
                "form_probability": snap.form_probability,
                "h2h_probability": snap.h2h_probability,
            }
            drf = float(snap.draft_probability)
            cmb = float(snap.combined_probability or round(combined_pre_draft(pre, drf), 4))
            stage = snap.captured_stage or "post_match"
        else:
            pre_res, drf_res = await asyncio.gather(
                prematch_win_probability(
                    rad_tid, dire_tid, before_start_time=start_ts, exclude_match_id=match_id
                ),
                draft_win_probability(
                    rad_picks,
                    dire_picks,
                    include_lineup_history=False,
                    exclude_match_id=match_id,
                    before_start_time=start_ts,
                    radiant_win=rad_win,
                ),
            )
            pre = float(pre_res["radiant_win_probability"])
            comps = pre_res.get("components") or {}
            drf = float(drf_res["radiant_win_probability"])
            cmb = round(combined_pre_draft(pre, drf), 4)
            stage = "post_match"
            if rad_tid and dire_tid and rad_win is not None:
                save_full_snapshot(
                    db,
                    match_id=match_id,
                    radiant_team_id=rad_tid,
                    dire_team_id=dire_tid,
                    start_time=start_ts,
                    response={
                        "pre_match_probability": pre,
                        "pre_match_components": comps,
                        "draft_probability": drf,
                        "combined_pre_draft_probability": cmb,
                        "final_win_probability": cmb,
                    },
                    radiant_win=bool(rad_win),
                    freeze=True,
                    captured_stage="post_match",
                )

        rad_name = (md.get("radiant_team") or {}).get("name") or "Radiant"
        dire_name = (md.get("dire_team") or {}).get("name") or "Dire"
        league_name = (md.get("league") or {}).get("name")
        msg = format_prediction_message(
            match_id=match_id,
            radiant_name=rad_name,
            dire_name=dire_name,
            league_name=league_name,
            prematch_prob=pre,
            pre_components=comps,
            draft_prob=drf,
            combined_prob=cmb,
            live_prob=None,
            game_time=None,
            rad_picks=rad_picks,
            dire_picks=dire_picks,
            heroes_map=heroes_map,
            captured_stage=stage,
        )
        await self.client.send_message(chat_id, msg)

    async def _monitor_loop(self) -> None:
        interval = max(20, int(settings.TELEGRAM_POLL_INTERVAL_SEC))
        while not self._stop_event.is_set():
            try:
                await self.process_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.last_error = str(e)
                logger.exception("Error in Telegram monitor loop: %s", e)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _commands_loop(self) -> None:
        assert self.client is not None
        while not self._stop_event.is_set():
            try:
                updates = await self.client.get_updates(offset=self._update_offset, timeout=25)
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        self._update_offset = uid + 1
                    msg = upd.get("message")
                    if isinstance(msg, dict):
                        await self.handle_command(msg)
            except asyncio.CancelledError:
                break
            except RuntimeError as e:
                # 409 conflict: pause longer to avoid spamming Telegram API
                self.last_error = str(e)
                logger.error("%s", e)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
            except Exception as e:
                self.last_error = str(e)
                logger.warning("Telegram getUpdates error: %s", e)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass


bot_runner = TelegramBotRunner()
