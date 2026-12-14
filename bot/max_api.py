from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

import aiohttp

log = logging.getLogger(__name__)


def build_attachments(
    buttons: Optional[List[List[Dict[str, str]]]] = None,
    media_tokens: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if media_tokens:
        for tok in media_tokens:
            t = (tok or "").strip()
            if t:
                out.append({"type": "image", "payload": {"token": t}})
    if buttons:
        rows: List[List[Dict[str, Any]]] = []
        for row in buttons:
            if not row:
                continue
            r: List[Dict[str, Any]] = []
            for btn in row:
                text = str(btn["text"])[:64]
                if "url" in btn and btn["url"]:
                    r.append({"type": "link", "text": text, "url": str(btn["url"])})
                else:
                    payload = str(btn.get("payload") or btn.get("callback_data") or "")
                    r.append({"type": "callback", "text": text, "payload": payload})
            if r:
                rows.append(r)
        if rows:
            out.append({"type": "inline_keyboard", "payload": {"buttons": rows}})
    return out


class MaxClient:
    """Async client for MAX Bot API (platform-api.max.ru)."""

    def __init__(self, token: str, base_url: str = "https://platform-api.max.ru") -> None:
        self.token = token.strip()
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Authorization": self.token,
            "Content-Type": "application/json",
        }

    def _target_params(self, chat_id: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        uid = str(user_id).strip() if user_id is not None else ""
        cid = str(chat_id).strip() if chat_id is not None else ""
        if uid:
            try:
                params["user_id"] = int(uid)
            except ValueError:
                params["user_id"] = uid
        elif cid:
            try:
                params["chat_id"] = int(cid)
            except ValueError:
                params["chat_id"] = cid
        return params

    async def get_me(self, session: aiohttp.ClientSession) -> Dict[str, Any]:
        url = f"{self.base_url}/me"
        async with session.get(url, headers=self.headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def get_subscriptions(self, session: aiohttp.ClientSession) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/subscriptions"
        async with session.get(url, headers=self.headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            data = await resp.json()
            return list(data.get("subscriptions") or [])

    async def register_webhook(
        self,
        session: aiohttp.ClientSession,
        webhook_url: str,
        secret: str = "",
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/subscriptions"
        body: Dict[str, Any] = {"url": webhook_url, "version": 1}
        if secret:
            body["secret"] = secret
        async with session.post(url, headers=self.headers, json=body, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            txt = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"Webhook register error {resp.status}: {txt}")
            return await resp.json() if txt else {}

    async def unsubscribe_all(self, session: aiohttp.ClientSession) -> None:
        subs = await self.get_subscriptions(session)
        for s in subs:
            sub_url = s.get("url")
            if not sub_url:
                continue
            url = f"{self.base_url}/subscriptions"
            async with session.delete(
                url,
                headers=self.headers,
                params={"url": sub_url},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status >= 400:
                    log.warning("Не удалось удалить старый webhook %s: HTTP %s", sub_url, resp.status)
                else:
                    log.info("Удалён webhook %s перед запуском polling", sub_url)

    async def get_updates(
        self,
        session: aiohttp.ClientSession,
        marker: Optional[int] = None,
        limit: int = 100,
        timeout: int = 30,
    ) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/updates"
        params: Dict[str, Any] = {"limit": limit, "timeout": timeout}
        if marker is not None:
            params["marker"] = marker
        client_timeout = aiohttp.ClientTimeout(total=timeout + 20, connect=15)
        for attempt in range(3):
            try:
                async with session.get(url, headers=self.headers, params=params, timeout=client_timeout) as resp:
                    if resp.status == 429:
                        await asyncio.sleep(3)
                        continue
                    resp.raise_for_status()
                    return await resp.json()
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                if attempt == 2:
                    return None
                await asyncio.sleep(1)
            except Exception as e:
                log.error("Ошибка get_updates: %s", e)
                await asyncio.sleep(3)
                return None
        return None

    async def send_message(
        self,
        session: aiohttp.ClientSession,
        chat_id: Optional[str],
        text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
        user_id: Optional[str] = None,
        media_tokens: Optional[List[str]] = None,
        parse_mode: Optional[str] = None,
        max_retries: int = 4,
    ) -> Optional[Dict[str, Any]]:
        params = self._target_params(chat_id=chat_id, user_id=user_id)
        if not params:
            log.error("send_message: пустой chat_id и user_id")
            return None
        body: Dict[str, Any] = {"text": text}
        if parse_mode:
            body["format"] = parse_mode
        att = build_attachments(buttons=buttons, media_tokens=media_tokens)
        if att:
            body["attachments"] = att

        url = f"{self.base_url}/messages"
        delay = 0.5
        for attempt in range(max_retries):
            try:
                async with session.post(
                    url,
                    headers=self.headers,
                    params=params,
                    json=body,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    txt = await resp.text()
                    if resp.status == 429:
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 8.0)
                        continue
                    if resp.status >= 400:
                        log.error("send_message HTTP %s: %s", resp.status, txt[:500])
                        return None
                    return await resp.json() if txt else {}
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("Exception send_message (попытка %s): %s", attempt + 1, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 6.0)
        return None

    async def edit_message(
        self,
        session: aiohttp.ClientSession,
        message_id: str,
        chat_id: Optional[str],
        text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
        parse_mode: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        mid = str(message_id or "").strip()
        if not mid:
            return None
        url = f"{self.base_url}/messages"
        params = {"message_id": mid}
        body: Dict[str, Any] = {"text": text}
        if parse_mode:
            body["format"] = parse_mode
        att = build_attachments(buttons=buttons)
        if att:
            body["attachments"] = att
        try:
            async with session.put(
                url,
                headers=self.headers,
                params=params,
                json=body,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                txt = await resp.text()
                if resp.status >= 400:
                    log.warning("edit_message HTTP %s: %s", resp.status, txt[:400])
                    return None
                return await resp.json() if txt else {}
        except Exception as e:
            log.warning("Exception edit_message: %s", e)
            return None

    async def answer_callback(
        self,
        session: aiohttp.ClientSession,
        callback_id: str,
        notification: Optional[str] = None,
        message: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        cid = str(callback_id or "").strip()
        if not cid:
            return None
        url = f"{self.base_url}/answers"
        params = {"callback_id": cid}
        body: Dict[str, Any] = {}
        if notification is not None:
            body["notification"] = notification
        if message is not None:
            body["message"] = message
        if not body:
            body["notification"] = "OK"
        try:
            async with session.post(
                url,
                headers=self.headers,
                params=params,
                json=body,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                txt = await resp.text()
                if resp.status >= 400:
                    log.warning("answer_callback HTTP %s: %s", resp.status, txt[:300])
                    return None
                return await resp.json() if txt else {}
        except Exception as e:
            log.warning("Exception answer_callback: %s", e)
            return None
