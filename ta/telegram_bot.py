"""Approve or reject MT5 trade proposals from Telegram with one tap.

Runs a background long-poll on getUpdates, so no public URL or webhook is needed: it works on a home PC.
Only button taps from TELEGRAM_CHAT_ID are accepted. Every approval still goes through all the hard limits.
"""
from __future__ import annotations

import logging
import threading

import requests

from .config import env

log = logging.getLogger("telegram")


class TelegramButtons:
    def __init__(self, live, session: requests.Session | None = None):
        self.live = live
        self.http = session or requests.Session()
        self.token, self.chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        # Other features hook in here. Telegram allows only one getUpdates poller per bot token.
        #   commands:  "update" -> fn(text) -> reply str | None   (matches "/update" or "update ...")
        #   callbacks: "xy"     -> fn(callback_query) -> answer str   (callback_data "xy:...")
        self.commands: dict = {}
        self.callbacks: dict = {}

    def register_command(self, name: str, fn) -> None:
        self.commands[name.lower().lstrip("/")] = fn

    def register_callback(self, prefix: str, fn) -> None:
        self.callbacks[prefix] = fn

    def send(self, text: str) -> None:
        self._call("sendMessage", chat_id=self.chat, text=text[:4000], disable_web_page_preview=True)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat)

    def _call(self, method: str, http_timeout: float = 15, **body):
        r = self.http.post(f"https://api.telegram.org/bot{self.token}/{method}", json=body, timeout=http_timeout)
        if r.status_code == 409:
            raise RuntimeError("This bot has a webhook set, so taps can't be read here. "
                               f"Remove it: https://api.telegram.org/bot<token>/deleteWebhook")
        r.raise_for_status()
        return r.json().get("result")

    # ------------------------------------------------------------ offset
    def _offset(self) -> int | None:
        v = self.live._get("telegram_offset")
        return int(v) if v else None

    def _skip_backlog(self) -> None:
        """First run: ignore anything tapped before Tradebuddy was listening."""
        if self._offset() is None:
            last = self._call("getUpdates", offset=-1, timeout=0) or []
            self.live._set("telegram_offset", str(last[-1]["update_id"] + 1 if last else 0))

    # ------------------------------------------------------------ handling
    def _handle_message(self, m: dict) -> None:
        if str((m.get("chat") or {}).get("id", "")) != str(self.chat):
            return
        text = (m.get("text") or "").strip()
        word = text.split(maxsplit=1)[0].lstrip("/").split("@")[0].lower() if text else ""
        fn = self.commands.get(word)
        if fn:
            reply = fn(text)
            if reply:
                self.send(reply)

    def handle(self, update: dict) -> None:
        if update.get("message"):
            return self._handle_message(update["message"])
        q = update.get("callback_query")
        if not q:
            return
        chat = str(((q.get("message") or {}).get("chat") or {}).get("id", ""))
        if chat != str(self.chat):
            self._call("answerCallbackQuery", callback_query_id=q["id"], text="Not allowed from this chat")
            log.warning("ignored a button tap from chat %s", chat)
            return
        prefix = (q.get("data") or "").split(":", 1)[0]
        if prefix in self.callbacks:
            self._call("answerCallbackQuery", callback_query_id=q["id"], text=str(self.callbacks[prefix](q) or "")[:190])
            return
        parts = (q.get("data") or "").split(":")
        if len(parts) != 3 or parts[0] != "tb" or parts[1] not in ("a", "r") or not parts[2].isdigit():
            self._call("answerCallbackQuery", callback_query_id=q["id"])
            return
        pid = int(parts[2])
        try:
            if parts[1] == "a":
                p = self.live.approve(pid)
                result = f"{p['status'].upper()}" + (f": {p['status_note']}" if p.get("status_note") else "")
                if p["status"] == "filled":
                    result = f"FILLED {p['side'].upper()} {p['fill_volume']} {p['mt5_symbol']} at {p['fill_price']}"
            else:
                self.live.reject(pid)
                result = "Rejected"
        except Exception as e:  # noqa: BLE001  (expired, already decided, MT5 down ...)
            result = f"Not sent: {e}"
        self._call("answerCallbackQuery", callback_query_id=q["id"], text=result[:190])
        msg = q.get("message") or {}
        if msg.get("message_id"):
            self._call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                       text=f"{msg.get('text', '')}\n\n→ {result}"[:4000])   # no reply_markup = buttons removed

    def poll_once(self, wait: int = 25) -> int:
        updates = self._call("getUpdates", http_timeout=wait + 10, offset=self._offset(), timeout=wait,
                             allowed_updates=["callback_query", "message"]) or []
        for u in updates:
            # move the offset first, so a tap is never handled twice even if handling fails
            self.live._set("telegram_offset", str(u["update_id"] + 1))
            try:
                self.handle(u)
            except Exception as e:  # noqa: BLE001
                log.warning("button tap failed: %s", e)
        return len(updates)

    def _loop(self) -> None:
        try:
            self._skip_backlog()
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram buttons off: %s", e)
            return
        log.info("listening for Telegram Approve/Reject taps")
        while not self.stop.is_set():
            try:
                self.poll_once()
            except RuntimeError as e:          # webhook conflict: no point retrying
                log.warning("%s", e)
                return
            except Exception as e:  # noqa: BLE001  (network blip, PC asleep ...)
                log.warning("Telegram poll failed, retrying in 15 s: %s", e)
                self.stop.wait(15)

    def start(self) -> bool:
        if not self.configured:
            return False
        self.thread = threading.Thread(target=self._loop, name="telegram-buttons", daemon=True)
        self.thread.start()
        return True
