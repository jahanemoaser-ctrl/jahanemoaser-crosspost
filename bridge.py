import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

import requests


LOG = logging.getLogger("crosspost")
MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MEDIA_FIELDS = {
    "video": ("sendVideo", "video", "video.mp4"),
    "document": ("sendDocument", "document", "file.bin"),
    "audio": ("sendAudio", "audio", "audio.mp3"),
    "voice": ("sendVoice", "voice", "voice.ogg"),
    "video_note": ("sendVideoNote", "video_note", "video-note.mp4"),
    "animation": ("sendAnimation", "animation", "animation.mp4"),
    "sticker": ("sendSticker", "sticker", "sticker.webp"),
}


class ApiError(RuntimeError):
    pass


class DeliveryStore:
    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS delivery "
            "(update_id INTEGER PRIMARY KEY, bale_done INTEGER NOT NULL DEFAULT 0, "
            "eitaa_done INTEGER NOT NULL DEFAULT 0)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self.connection.commit()

    def offset(self) -> int | None:
        row = self.connection.execute(
            "SELECT value FROM state WHERE key='offset'"
        ).fetchone()
        return int(row[0]) if row else None

    def ensure_update(self, update_id: int) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO delivery(update_id) VALUES (?)", (update_id,)
        )
        self.connection.commit()

    def is_done(self, update_id: int, target: str) -> bool:
        if target not in ("bale", "eitaa"):
            raise ValueError("Unknown delivery target")
        row = self.connection.execute(
            f"SELECT {target}_done FROM delivery WHERE update_id=?", (update_id,)
        ).fetchone()
        return bool(row and row[0])

    def mark_done(self, update_id: int, target: str) -> None:
        if target not in ("bale", "eitaa"):
            raise ValueError("Unknown delivery target")
        self.connection.execute(
            f"UPDATE delivery SET {target}_done=1 WHERE update_id=?", (update_id,)
        )
        self.connection.commit()

    def commit_offset(self, offset: int) -> None:
        self.connection.execute(
            "INSERT INTO state(key, value) VALUES ('offset', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(offset),),
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()


def chat_matches(chat: dict[str, Any], configured: str) -> bool:
    configured = configured.strip()
    if configured.startswith("@"):
        return (chat.get("username") or "").casefold() == configured[1:].casefold()
    return str(chat.get("id", "")) == configured


def message_content(message: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None, str]:
    text = message.get("text")
    if text is not None:
        return "text", text, None, ""

    caption = message.get("caption", "")
    photos = message.get("photo")
    if photos:
        return "photo", caption, photos[-1], "image.jpg"

    for field, (method, _, fallback_name) in MEDIA_FIELDS.items():
        media = message.get(field)
        if media:
            return field, caption, media, media.get("file_name", fallback_name)

    raise ApiError("Unsupported or empty Telegram channel post")


def safe_filename(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1].replace("\r", "").replace("\n", "") or "file.bin"


def api_result(response: requests.Response, service: str) -> dict[str, Any]:
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise ApiError(f"{service} returned non-JSON response") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        description = payload.get("description", "unknown API error") if isinstance(payload, dict) else "invalid API response"
        raise ApiError(f"{service} rejected request: {description}")
    return payload.get("result") or {}


class Crossposter:
    def __init__(self) -> None:
        self.telegram_token = required("TELEGRAM_BOT_TOKEN")
        self.bale_token = required("BALE_BOT_TOKEN")
        self.eitaa_token = required("EITAA_BOT_TOKEN")
        self.source_chat = required("TELEGRAM_CHANNEL")
        self.bale_chat = required("BALE_CHAT_ID")
        self.eitaa_chat = required("EITAA_CHAT_ID")
        self.telegram_base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
        self.bale_base = os.getenv("BALE_API_BASE", "https://tapi.bale.ai").rstrip("/")
        self.eitaa_base = os.getenv("EITAA_API_BASE", "https://eitaayar.ir/api").rstrip("/")
        self.db = DeliveryStore(os.getenv("DELIVERY_DB", "/data/state.sqlite3"))
        self.session = requests.Session()

    def telegram_call(self, method: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self.telegram_base}/bot{self.telegram_token}/{method}"
        response = self.session.post(url, timeout=(10, 40), **kwargs)
        return api_result(response, "Telegram")

    def target_url(self, service: str, token: str, method: str) -> str:
        base = self.bale_base if service == "Bale" else self.eitaa_base
        prefix = f"{base}/bot{token}" if service == "Bale" else f"{base}/{token}"
        return f"{prefix}/{method}"

    def send_text(self, service: str, text: str) -> None:
        token = self.bale_token if service == "Bale" else self.eitaa_token
        chat = self.bale_chat if service == "Bale" else self.eitaa_chat
        method = "sendMessage"
        response = self.session.post(
            self.target_url(service, token, method),
            data={"chat_id": chat, "text": text},
            timeout=(10, 60),
        )
        api_result(response, service)

    def send_media(
        self, service: str, kind: str, caption: str, path: str, filename: str, mime: str
    ) -> None:
        token = self.bale_token if service == "Bale" else self.eitaa_token
        chat = self.bale_chat if service == "Bale" else self.eitaa_chat
        if service == "Eitaa":
            method, field = "sendFile", "file"
        elif kind == "photo":
            method, field = "sendPhoto", "photo"
        else:
            method, field, _ = MEDIA_FIELDS[kind]
            field = kind

        with open(path, "rb") as media_file:
            response = self.session.post(
                self.target_url(service, token, method),
                data={"chat_id": chat, "caption": caption},
                files={field: (filename, media_file, mime)},
                timeout=(10, 180),
            )
        api_result(response, service)

    def download_media(self, file_id: str, path: str) -> tuple[str, str, int]:
        metadata = self.telegram_call("getFile", json={"file_id": file_id})
        file_path = metadata.get("file_path")
        if not file_path:
            raise ApiError("Telegram getFile returned no file_path")
        declared_size = int(metadata.get("file_size", 0))
        if declared_size > MAX_TELEGRAM_FILE_BYTES:
            raise ApiError(
                f"Telegram file exceeds the hosted Bot API download limit "
                f"({declared_size} bytes; limit {MAX_TELEGRAM_FILE_BYTES})"
            )

        url = f"{self.telegram_base}/file/bot{self.telegram_token}/{file_path}"
        total = 0
        with self.session.get(url, stream=True, timeout=(10, 120)) as response:
            response.raise_for_status()
            with open(path, "wb") as output:
                for chunk in response.iter_content(CHUNK_SIZE):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_TELEGRAM_FILE_BYTES:
                        raise ApiError("Telegram file exceeds the hosted Bot API download limit")
                    output.write(chunk)
        if total == 0:
            raise ApiError("Telegram returned an empty media file")
        return file_path, "application/octet-stream", total

    def publish(self, update: dict[str, Any]) -> None:
        update_id = int(update["update_id"])
        message = update.get("channel_post")
        if not message or not chat_matches(message.get("chat", {}), self.source_chat):
            return

        kind, text, media, filename = message_content(message)
        self.db.ensure_update(update_id)
        if media is None:
            for target in ("Bale", "Eitaa"):
                key = target.lower()
                if not self.db.is_done(update_id, key):
                    self.send_text(target, text)
                    self.db.mark_done(update_id, key)
            LOG.info("Published text update %s", update_id)
            return

        mime = media.get("mime_type", "image/jpeg" if kind == "photo" else "application/octet-stream")
        filename = safe_filename(filename)
        with tempfile.TemporaryDirectory(prefix="crosspost-") as temp_dir:
            local_path = os.path.join(temp_dir, filename)
            telegram_path, downloaded_mime, _ = self.download_media(media["file_id"], local_path)
            if kind == "photo":
                mime = "image/jpeg"
            elif mime == "application/octet-stream":
                suffix = Path(telegram_path).suffix
                mime = "video/mp4" if kind == "video" and suffix == ".mp4" else mime
            for target in ("Bale", "Eitaa"):
                key = target.lower()
                if not self.db.is_done(update_id, key):
                    self.send_media(target, kind, text, local_path, filename, mime or downloaded_mime)
                    self.db.mark_done(update_id, key)
        LOG.info("Published %s update %s", kind, update_id)

    def run(self) -> None:
        offset = self.db.offset()
        LOG.info("Cross-post bridge is running for %s", self.source_chat)
        while True:
            try:
                params: dict[str, Any] = {
                    "timeout": 30,
                    "allowed_updates": ["channel_post"],
                }
                if offset is not None:
                    params["offset"] = offset
                updates = self.telegram_call("getUpdates", json=params)
                for update in updates:
                    update_id = int(update["update_id"])
                    try:
                        self.publish(update)
                        offset = update_id + 1
                        self.db.commit_offset(offset)
                    except Exception as exc:
                        LOG.error("Update %s was not fully delivered: %s", update_id, redact(str(exc), self.tokens()))
                        time.sleep(5)
                        break
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                LOG.error("Telegram polling failed: %s", redact(str(exc), self.tokens()))
                time.sleep(5)

    def tokens(self) -> tuple[str, ...]:
        return self.telegram_token, self.bale_token, self.eitaa_token


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Required environment variable {name} is missing")
    return value


def redact(message: str, tokens: tuple[str, ...]) -> str:
    for token in tokens:
        if token:
            message = message.replace(token, "[redacted]")
    return message


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    bridge = Crossposter()
    try:
        bridge.run()
    except KeyboardInterrupt:
        LOG.info("Stopping cross-post bridge")
    finally:
        bridge.db.close()
        bridge.session.close()


if __name__ == "__main__":
    main()
