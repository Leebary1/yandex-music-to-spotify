# -*- coding: utf-8 -*-
"""Локальный перенос публичного плейлиста Яндекс Музыки в Spotify.

Яндекс: только публичный playlist.jsx, без логина/пароля/токена.
Spotify: официальный OAuth Authorization Code + PKCE, без Client Secret.
Токены Spotify хранятся только в памяти текущего запуска приложения.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Optional

import requests
from PyQt6.QtCore import QThread, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QColor, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "Yandex2Spotify 1.4.3"
SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8888/callback"
SPOTIFY_AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API = "https://api.spotify.com/v1"
YANDEX_API = "https://api.music.yandex.ru"


@dataclass
class Song:
    title: str
    artists: str
    duration_ms: Optional[int] = None
    yandex_id: Optional[str] = None
    spotify_name: str = "Не найдено"
    spotify_artists: str = ""
    spotify_uri: Optional[str] = None
    spotify_url: Optional[str] = None
    score: float = 0.0
    searched: bool = False
    selected: Optional[bool] = None
    liked: bool = False

    @property
    def display_yandex(self) -> str:
        return f"{self.artists} — {self.title}" if self.artists else self.title

    @property
    def display_spotify(self) -> str:
        if self.spotify_uri:
            return f"{self.spotify_artists} — {self.spotify_name}" if self.spotify_artists else self.spotify_name
        return "Не найдено" if self.searched else "Ожидает проверки"


class TransferError(Exception):
    pass


def parse_yandex_owner_kind(raw: str) -> tuple[str, str]:
    """Extract the public playlist owner and kind from an iframe or playlist URL."""
    text = raw.strip()
    if not text:
        raise TransferError("Вставь ссылку или iframe-код плейлиста Яндекс Музыки.")

    owner_match = re.search(r"[?&]owner=(\d+)", text)
    kinds_match = re.search(r"[?&]kinds=(\d+)", text)
    if owner_match and kinds_match:
        return owner_match.group(1), kinds_match.group(1)

    embed_match = re.search(r"music\.yandex\.(?:ru|com)/iframe/playlist/(\d+)/([0-9]+)", text)
    if embed_match:
        return embed_match.group(1), embed_match.group(2)

    legacy_match = re.search(r"/users/([^/?#]+)/playlists/([0-9]+)", text)
    if legacy_match:
        return legacy_match.group(1), legacy_match.group(2)

    raise TransferError(
        "Не удалось определить ID владельца и плейлиста. "
        "Вставь iframe-ссылку вида "
        "https://music.yandex.ru/iframe/playlist/1551739559/3 "
        "или адрес /users/USER/playlists/ID."
    )


def _yandex_headers(page_url: str) -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
        "Origin": "https://music.yandex.ru",
        "Referer": page_url,
        "X-Requested-With": "XMLHttpRequest",
        "X-Retpath-Y": page_url,
        "x-request-id": secrets.token_hex(16),
        "x-yandex-music-client": "YandexMusicWebNext/1.0.0",
        "x-yandex-music-without-invocation-info": "1",
    }


def _unwrap_yandex_result(data: Any) -> Any:
    """Accept both flat and invocationInfo-wrapped Yandex API responses."""
    current = data
    for _ in range(3):
        if isinstance(current, dict) and "result" in current:
            current = current["result"]
            continue
        if isinstance(current, dict) and "data" in current and not current.get("tracks"):
            current = current["data"]
            continue
        break
    return current


def _track_from_yandex(track: dict[str, Any]) -> Optional[Song]:
    title = str(track.get("title") or "").strip()
    if not title:
        return None
    artists_raw = track.get("artists") or []
    artist_names = []
    for artist in artists_raw:
        if isinstance(artist, dict) and artist.get("name"):
            artist_names.append(str(artist["name"]).strip())
        elif isinstance(artist, str) and artist.strip():
            artist_names.append(artist.strip())
    duration = track.get("durationMs") or track.get("duration_ms")
    return Song(
        title=title,
        artists=", ".join(artist_names),
        duration_ms=duration if isinstance(duration, int) else None,
        yandex_id=str(track.get("id")) if track.get("id") is not None else None,
    )


def _extract_track_objects(data: Any) -> list[dict[str, Any]]:
    data = _unwrap_yandex_result(data)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("tracks", "track", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                return [value]
    return []


def _fetch_yandex_track_metadata(
    session: requests.Session,
    entries: list[dict[str, Any]],
    headers: dict[str, str],
) -> list[Song]:
    """Expand compact playlist entries into full track metadata via POST /tracks."""
    ready: dict[str, Song] = {}
    ids_to_fetch: list[tuple[str, Optional[str]]] = []

    for entry in entries:
        nested = entry.get("track") if isinstance(entry.get("track"), dict) else entry
        song = _track_from_yandex(nested)
        track_id = nested.get("id")
        if track_id is None:
            continue
        key = str(track_id)
        if song:
            ready[key] = song
        else:
            album_id = nested.get("albumId")
            if album_id is None:
                albums = nested.get("albums") or []
                if albums and isinstance(albums[0], dict):
                    album_id = albums[0].get("id")
            ids_to_fetch.append((key, str(album_id) if album_id is not None else None))

    # The current public playlist endpoint may return only id/albumId pairs.
    # The current web API expands these using multipart POST /tracks.
    for offset in range(0, len(ids_to_fetch), 50):
        batch = ids_to_fetch[offset : offset + 50]
        multipart = []
        for track_id, album_id in batch:
            value = f"{track_id}:{album_id}" if album_id else track_id
            multipart.append(("trackIds", (None, value)))
        try:
            response = session.post(
                f"{YANDEX_API}/tracks",
                files=multipart,
                headers=headers,
                timeout=45,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise TransferError(
                "Не удалось получить информацию о композициях из Яндекс Музыки. "
                "Проверь подключение к интернету и попробуй ещё раз.\n\n"
                f"Технические данные: {type(exc).__name__}: {exc}"
            ) from exc
        except ValueError as exc:
            raise TransferError(
                "Яндекс вернул не JSON при запросе сведений о композициях. "
                "Возможно, доступ к API ограничен сетью или регионом."
            ) from exc

        for track in _extract_track_objects(payload):
            song = _track_from_yandex(track)
            if song and song.yandex_id:
                ready[song.yandex_id] = song

    # Preserve playlist order (including repeated entries).
    songs: list[Song] = []
    for entry in entries:
        nested = entry.get("track") if isinstance(entry.get("track"), dict) else entry
        track_id = nested.get("id")
        if track_id is not None and str(track_id) in ready:
            songs.append(ready[str(track_id)])
    return songs


def load_yandex_playlist(raw_url: str) -> tuple[str, list[Song]]:
    # Prefer the share UUID (e.g. /playlists/lk.<uuid>): it is the supported
    # cookieless route for public liked playlists. A bare iframe URL remains
    # supported as a fallback through /users/{uid}/playlists/{kind}.
    uuid_match = re.search(r"/playlists/((?:lk|pl|ch)\.[0-9a-fA-F-]{20,})", raw_url)
    if uuid_match:
        playlist_key = uuid_match.group(1)
        page_url = f"https://music.yandex.ru/playlists/{playlist_key}"
        url = f"{YANDEX_API}/playlist/{urllib.parse.quote(playlist_key, safe='.') }"
    else:
        owner, kind = parse_yandex_owner_kind(raw_url)
        page_url = f"https://music.yandex.ru/iframe/playlist/{owner}/{kind}"
        url = (
            f"{YANDEX_API}/users/{urllib.parse.quote(owner, safe='')}/"
            f"playlists/{urllib.parse.quote(kind, safe='')}"
        )

    params = {"resumeStream": "false", "richTracks": "false"}
    headers = _yandex_headers(page_url)
    session = requests.Session()

    try:
        response = session.get(url, params=params, headers=headers, timeout=35)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise TransferError(
            "Не удалось загрузить публичный плейлист Яндекс Музыки.\n\n"
            "Проверь интернет-соединение и убедись, что плейлист открывается без входа в аккаунт. "
            "Для избранного используй ссылку вида /playlists/lk.<uuid>.\n\n"
            f"Технические данные: {type(exc).__name__}: {exc}"
        ) from exc

    try:
        data = response.json()
    except ValueError as exc:
        content_type = response.headers.get("Content-Type", "не указан")
        snippet = response.text[:220].replace("\n", " ").replace("\r", " ")
        raise TransferError(
            "Яндекс вернул веб-страницу вместо списка песен.\n\n"
            "Возможно, запрос к API временно ограничен сетью или регионом. Проверь, "
            "открывается ли плейлист в браузере, и попробуй позже.\n\n"
            f"Технические данные: HTTP {response.status_code}; Content-Type: {content_type}; "
            f"URL: {response.url}\nФрагмент ответа: {snippet}"
        ) from exc

    playlist = _unwrap_yandex_result(data)
    if isinstance(playlist, dict) and isinstance(playlist.get("playlist"), dict):
        playlist = playlist["playlist"]
    if not isinstance(playlist, dict):
        raise TransferError(
            "Не удалось прочитать данные плейлиста Яндекс Музыки.\n\n"
            "Ответ API имеет неизвестный формат. Попробуй загрузить плейлист позже.\n"
            "Технические данные: JSON response does not contain a playlist object."
        )

    title = str(playlist.get("title") or "Плейлист Яндекс Музыки")
    entries = playlist.get("tracks")
    if not isinstance(entries, list):
        raise TransferError(
            "Плейлист найден, но список композиций получить не удалось.\n\n"
            "Возможно, этот тип плейлиста сейчас не поддерживается API Яндекс Музыки.\n"
            "Технические данные: playlist response has no tracks array."
        )

    songs = _fetch_yandex_track_metadata(session, entries, headers)
    if not songs:
        raise TransferError(
            "Плейлист найден, но Яндекс не вернул данные песен.\n\n"
            "Попробуй ещё раз. Если ошибка повторится, сохрани технические данные из журнала."
        )
    return title, songs

def normalize_text(value: str) -> str:
    value = value.casefold().replace("ё", "е")
    value = re.sub(r"\([^)]*\)|\[[^]]*\]", " ", value)
    value = re.sub(r"\b(feat\.?|ft\.?|featuring)\b.*$", " ", value)
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def similarity(a: str, b: str) -> float:
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def spotify_match_score(song: Song, candidate: dict[str, Any]) -> float:
    cand_name = str(candidate.get("name") or "")
    cand_artists = ", ".join(
        a.get("name", "") for a in candidate.get("artists", []) if isinstance(a, dict)
    )
    title_score = similarity(song.title, cand_name)
    artist_score = similarity(song.artists, cand_artists) if song.artists and cand_artists else 0.5
    score = 0.68 * title_score + 0.32 * artist_score

    # Slightly prefer the same duration, when both services provide it.
    cand_duration = candidate.get("duration_ms")
    if song.duration_ms and isinstance(cand_duration, int) and song.duration_ms > 0:
        diff = abs(song.duration_ms - cand_duration)
        if diff <= 2500:
            score += 0.04
        elif diff > 15000:
            score -= 0.08
    return max(0.0, min(1.0, score))


# ---------- Persistent local search state ----------


def playlist_source_key(raw_url: str) -> str:
    """Stable key for one Yandex playlist; never contains account credentials."""
    text = raw_url.strip()
    uuid_match = re.search(r"/playlists/((?:lk|pl|ch)\.[0-9a-fA-F-]{20,})", text)
    if uuid_match:
        return "uuid:" + uuid_match.group(1).lower()
    owner, kind = parse_yandex_owner_kind(text)
    return f"legacy:{owner}:{kind}"


def track_state_keys(songs: list[Song]) -> list[str]:
    """Stable per-row keys, including occurrence count to handle duplicate tracks."""
    seen: dict[str, int] = {}
    result: list[str] = []
    for song in songs:
        base = "|".join((
            str(song.yandex_id or ""),
            normalize_text(song.title),
            normalize_text(song.artists),
        ))
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        raw = f"{base}|occurrence:{occurrence}"
        result.append(hashlib.sha256(raw.encode("utf-8")).hexdigest())
    return result


class TransferStateStore:
    """SQLite checkpoint store in the user's local application-data folder."""

    def __init__(self) -> None:
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
        self.directory = base / "YandexSpotifyTransfer"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / "transfer_state.sqlite3"
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(str(self.db_path), timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS playlist_state (
                    source_key TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    playlist_title TEXT NOT NULL,
                    total_tracks INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS track_state (
                    source_key TEXT NOT NULL,
                    track_key TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    artists TEXT NOT NULL,
                    duration_ms INTEGER,
                    yandex_id TEXT,
                    spotify_name TEXT NOT NULL,
                    spotify_artists TEXT NOT NULL,
                    spotify_uri TEXT,
                    spotify_url TEXT,
                    score REAL NOT NULL,
                    searched INTEGER NOT NULL,
                    selected INTEGER,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (source_key, track_key)
                )
            """)
            con.execute("CREATE INDEX IF NOT EXISTS idx_track_state_position ON track_state(source_key, position)")
            # Migration from v1.3: store whether each Spotify track was saved to Liked Songs.
            columns = {row["name"] for row in con.execute("PRAGMA table_info(track_state)").fetchall()}
            if "liked" not in columns:
                con.execute("ALTER TABLE track_state ADD COLUMN liked INTEGER NOT NULL DEFAULT 0")

    def prepare_playlist(self, source_key: str, source_url: str, title: str, total: int) -> int:
        with self._connect() as con:
            con.execute(
                """INSERT INTO playlist_state(source_key, source_url, playlist_title, total_tracks, updated_at)
                   VALUES(?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(source_key) DO UPDATE SET
                     source_url=excluded.source_url,
                     playlist_title=excluded.playlist_title,
                     total_tracks=excluded.total_tracks,
                     updated_at=CURRENT_TIMESTAMP""",
                (source_key, source_url, title, total),
            )
            row = con.execute(
                "SELECT COUNT(*) AS n FROM track_state WHERE source_key=? AND searched=1",
                (source_key,),
            ).fetchone()
            return int(row["n"] if row else 0)

    def restore_songs(self, source_key: str, songs: list[Song]) -> int:
        keys = track_state_keys(songs)
        restored = 0
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM track_state WHERE source_key=?",
                (source_key,),
            ).fetchall()
        by_key = {row["track_key"]: row for row in rows}
        for song, key in zip(songs, keys):
            row = by_key.get(key)
            if row is None:
                continue
            song.searched = bool(row["searched"])
            song.spotify_name = row["spotify_name"] or "Не найдено"
            song.spotify_artists = row["spotify_artists"] or ""
            song.spotify_uri = row["spotify_uri"]
            song.spotify_url = row["spotify_url"]
            song.score = float(row["score"] or 0.0)
            song.selected = None if row["selected"] is None else bool(row["selected"])
            song.liked = bool(row["liked"]) if "liked" in row.keys() else False
            if song.searched:
                restored += 1
        return restored

    def save_track(self, source_key: str, songs: list[Song], position: int, song: Song) -> None:
        keys = track_state_keys(songs)
        if position < 0 or position >= len(keys):
            return
        key = keys[position]
        with self._connect() as con:
            con.execute(
                """INSERT INTO track_state(
                       source_key, track_key, position, title, artists, duration_ms, yandex_id,
                       spotify_name, spotify_artists, spotify_uri, spotify_url, score, searched, selected, liked, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(source_key, track_key) DO UPDATE SET
                       position=excluded.position,
                       title=excluded.title,
                       artists=excluded.artists,
                       duration_ms=excluded.duration_ms,
                       yandex_id=excluded.yandex_id,
                       spotify_name=excluded.spotify_name,
                       spotify_artists=excluded.spotify_artists,
                       spotify_uri=excluded.spotify_uri,
                       spotify_url=excluded.spotify_url,
                       score=excluded.score,
                       searched=excluded.searched,
                       selected=excluded.selected,
                       liked=excluded.liked,
                       updated_at=CURRENT_TIMESTAMP""",
                (
                    source_key, key, position, song.title, song.artists, song.duration_ms,
                    song.yandex_id, song.spotify_name, song.spotify_artists, song.spotify_uri,
                    song.spotify_url, float(song.score), int(song.searched),
                    None if song.selected is None else int(song.selected), int(song.liked),
                ),
            )

    def save_searched_snapshot(self, source_key: str, songs: list[Song]) -> None:
        for position, song in enumerate(songs):
            if song.searched:
                self.save_track(source_key, songs, position, song)

    def save_liked_positions(self, source_key: str, songs: list[Song], positions: list[int]) -> None:
        """Checkpoint a successfully saved batch without rewriting other track fields."""
        keys = track_state_keys(songs)
        rows = [
            (source_key, keys[position])
            for position in positions
            if 0 <= position < len(keys)
        ]
        if not rows:
            return
        with self._connect() as con:
            con.executemany(
                "UPDATE track_state SET liked=1, updated_at=CURRENT_TIMESTAMP WHERE source_key=? AND track_key=?",
                rows,
            )


def _format_retry_after(seconds: Optional[float]) -> str:
    """Return a compact, user-friendly duration while retaining exact seconds elsewhere."""
    if seconds is None or seconds < 0:
        return ""
    total = int(round(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч.")
    if minutes and not days:
        parts.append(f"{minutes} мин.")
    return " ".join(parts) or "меньше минуты"


class SpotifyClient:
    """Thin Spotify Web API client. Tokens remain in RAM only."""

    def __init__(self, client_id: str):
        self.client_id = client_id.strip()
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.expires_at = 0.0
        self.session = requests.Session()
        # Spotify calculates its app-wide rate limit over a rolling 30-second window.
        self.min_request_interval = 1.35
        self.last_request_started_at = 0.0
        self.wait_callback = None

    def set_tokens(self, token_data: dict[str, Any]) -> None:
        self.access_token = token_data.get("access_token")
        if token_data.get("refresh_token"):
            self.refresh_token = token_data["refresh_token"]
        self.expires_at = time.time() + int(token_data.get("expires_in", 3600)) - 60

    def refresh_if_needed(self) -> None:
        if self.access_token and time.time() < self.expires_at:
            return
        if not self.refresh_token:
            raise TransferError(
                "Сеанс Spotify завершился. Нажми «Подключить Spotify» и подтверди доступ ещё раз.\n\n"
                "Технические данные: OAuth refresh token is unavailable."
            )
        try:
            response = self.session.post(
                SPOTIFY_TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                },
                timeout=20,
            )
            if not response.ok:
                raise TransferError(
                    "Не удалось обновить сеанс Spotify. Подключи аккаунт повторно.\n\n"
                    f"Технические данные: HTTP {response.status_code}; {response.text[:400]}"
                )
            self.set_tokens(response.json())
        except requests.RequestException as exc:
            raise TransferError(
                "Не удалось обновить сеанс Spotify. Проверь интернет-соединение и подключи аккаунт повторно.\n\n"
                f"Технические данные: {type(exc).__name__}: {exc}"
            ) from exc

    def _notify_wait(self, message: str) -> None:
        callback = self.wait_callback
        if callable(callback):
            try:
                callback(message)
            except Exception:
                pass

    @staticmethod
    def _retry_after_seconds(response: requests.Response) -> Optional[float]:
        value = response.headers.get("Retry-After")
        if not value:
            return None
        try:
            return max(0.0, float(value.strip()))
        except (TypeError, ValueError):
            return None

    def api_request(self, method: str, path: str, *, params=None, json_body=None) -> dict[str, Any]:
        self.refresh_if_needed()
        url = path if path.startswith("https://") else SPOTIFY_API + path
        last_429_detail = ""

        for attempt in range(6):
            elapsed = time.monotonic() - self.last_request_started_at
            pacing_wait = self.min_request_interval - elapsed
            if pacing_wait > 0:
                time.sleep(pacing_wait)

            headers = {"Authorization": f"Bearer {self.access_token}"}
            if json_body is not None:
                headers["Content-Type"] = "application/json"
            self.last_request_started_at = time.monotonic()
            try:
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=30,
                )
            except requests.RequestException as exc:
                raise TransferError(
                    "Не удалось связаться со Spotify. Проверь интернет-соединение и попробуй ещё раз.\n\n"
                    f"Технические данные: {type(exc).__name__}: {exc}"
                ) from exc

            if response.status_code == 401 and self.refresh_token:
                self.expires_at = 0
                self.refresh_if_needed()
                continue

            if response.status_code == 429:
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                error_obj = body.get("error", {}) if isinstance(body, dict) else {}
                reason = str(error_obj.get("reason") or "").upper() if isinstance(error_obj, dict) else ""
                api_message = str(error_obj.get("message") or "Too many requests") if isinstance(error_obj, dict) else "Too many requests"
                retry_after = self._retry_after_seconds(response)
                retry_text = (
                    f"\nRetry-After: {retry_after:g} сек."
                    if retry_after is not None else "\nSpotify не прислал заголовок Retry-After."
                )

                if reason == "QUOTA_EXCEEDED":
                    retry_human = _format_retry_after(retry_after)
                    retry_line = (
                        f"Retry-After: {retry_after:g} сек."
                        + (f" (примерно {retry_human})" if retry_human else "")
                        if retry_after is not None
                        else "Retry-After: заголовок не получен"
                    )
                    raise TransferError(
                        "Spotify приостановил запросы: исчерпана квота приложения.\n\n"
                        "Что это значит:\n"
                        "Spotify вернул HTTP 429 (reason=QUOTA_EXCEEDED). Это ограничение квоты "
                        "Development Mode, а не ошибка авторизации. Увеличение паузы между запросами "
                        "не снимает такое ограничение.\n\n"
                        "Что делать:\n"
                        "1. Открой Spotify Developer Dashboard и проверь статус и квоты приложения.\n"
                        "2. Дождись времени, указанного Spotify в Retry-After.\n"
                        "3. Затем загрузи тот же плейлист и нажми «Продолжить поиск». Уже проверенные "
                        "композиции будут пропущены.\n\n"
                        "Результаты предыдущих проверок сохранены на этом компьютере.\n\n"
                        "Технические данные:\n"
                        f"HTTP 429 | reason=QUOTA_EXCEEDED | {api_message}\n{retry_line}"
                    )

                wait_seconds = (
                    min(5 * (2 ** attempt), 120)
                    if retry_after is None else retry_after
                )
                last_429_detail = f"{api_message}{retry_text}"
                if attempt >= 5:
                    break
                if wait_seconds > 300:
                    raise TransferError(
                        "Spotify временно ограничил частоту запросов (HTTP 429).\n\n"
                        f"Повторять запросы сейчас не буду. Подожди примерно {wait_seconds / 60:.1f} мин., "
                        "затем продолжи операцию. Сохранённые результаты не потеряются.\n\n"
                        f"Технические данные: HTTP 429 | {last_429_detail}"
                    )

                self._notify_wait(
                    f"Spotify просит подождать {wait_seconds:.0f} сек. Продолжу автоматически."
                )
                time.sleep(max(wait_seconds, 1.0) + 0.5)
                continue

            if not response.ok:
                detail = response.text[:700]
                if response.status_code == 403:
                    detail += (
                        "\n\nПроверь, выдал ли Spotify нужное разрешение. Для Liked Songs требуется "
                        "user-library-modify; для работы с приватными плейлистами — playlist-modify-private. "
                        "При необходимости нажми «Подключить Spotify» и подтверди доступ повторно. "
                        "Также проверь требования Development Mode для своего приложения."
                    )
                raise TransferError(
                    f"Spotify отклонил запрос (HTTP {response.status_code}).\n\n"
                    "Проверь подключение аккаунта и разрешения приложения.\n\n"
                    f"Технические данные: HTTP {response.status_code}\n{detail}"
                )
            if not response.text.strip():
                return {}
            try:
                return response.json()
            except ValueError:
                return {}

        raise TransferError(
            "Spotify продолжает ограничивать запросы (HTTP 429). Автоматические повторы остановлены.\n\n"
            "Подожди, затем возобнови операцию. Уже сохранённый прогресс останется на компьютере.\n\n"
            "Технические данные: HTTP 429 | " + (last_429_detail or "ответ Spotify не получен")
        )

    def search_track(self, song: Song) -> Optional[dict[str, Any]]:
        q = f'track:"{song.title}"'
        if song.artists:
            q += f' artist:"{song.artists.split(",")[0]}"'
        data = self.api_request("GET", "/search", params={"q": q, "type": "track", "limit": 10})
        items = data.get("tracks", {}).get("items", [])
        if not items:
            return None
        ranked = sorted(items, key=lambda x: spotify_match_score(song, x), reverse=True)
        return ranked[0]

    def create_private_playlist(self, name: str, description: str) -> dict[str, Any]:
        return self.api_request(
            "POST",
            "/me/playlists",
            json_body={"name": name, "description": description, "public": False, "collaborative": False},
        )

    def add_tracks(self, playlist_id: str, uris: list[str]) -> None:
        # Spotify playlist item endpoint accepts up to 100 items per request.
        for start in range(0, len(uris), 100):
            batch = uris[start : start + 100]
            self.api_request(
                "POST",
                f"/playlists/{playlist_id}/items",
                json_body={"uris": batch},
            )

    def save_tracks_to_library(self, uris: list[str]) -> None:
        """Save tracks to the current user's Liked Songs using the current library API."""
        # PUT /me/library accepts at most 40 Spotify URIs per request.
        for start in range(0, len(uris), 40):
            batch = uris[start : start + 40]
            self.api_request(
                "PUT",
                "/me/library",
                params={"uris": ",".join(batch)},
            )


# ---------- OAuth PKCE ----------

class OAuthCallbackHandler(BaseHTTPRequestHandler):
    callback_data: dict[str, str] = {}
    callback_event: Optional[threading.Event] = None
    expected_state: str = ""

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        received_state = query.get("state", [""])[0]
        code = query.get("code", [""])[0]
        error = query.get("error", [""])[0]

        handler_cls = type(self)
        if received_state != handler_cls.expected_state:
            handler_cls.callback_data = {
                "error": "Spotify не подтвердил запрос авторизации. Повтори подключение.\n\n"
                "Технические данные: OAuth state mismatch."
            }
        elif error:
            handler_cls.callback_data = {
                "error": f"Spotify не предоставил доступ к аккаунту. Повтори подключение, если хочешь продолжить.\n\n"
                f"Технические данные: OAuth error={error}"
            }
        elif code:
            handler_cls.callback_data = {"code": code}
        else:
            handler_cls.callback_data = {
                "error": "Spotify не вернул данные для завершения авторизации. Попробуй подключиться ещё раз.\n\n"
                "Технические данные: OAuth authorization code is missing."
            }

        body = (
            "<!doctype html><html lang='ru'><meta charset='utf-8'>"
            "<title>Spotify</title><body style='font:16px Arial;max-width:650px;margin:60px auto;padding:20px'>"
            "<h2>Авторизация Spotify завершена</h2>"
            "<p>Можно вернуться в приложение. Это окно браузера можно закрыть.</p></body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if handler_cls.callback_event:
            handler_cls.callback_event.set()

    def log_message(self, *_args):
        pass


class AuthWorker(QThread):
    success = pyqtSignal(dict)
    failed = pyqtSignal(str)
    info = pyqtSignal(str)

    def __init__(self, client_id: str, parent=None):
        super().__init__(parent)
        self.client_id = client_id.strip()

    def run(self):
        if not self.client_id:
            self.failed.emit("Сначала вставь Client ID из Spotify Developer Dashboard.")
            return
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state = secrets.token_urlsafe(24)
        event = threading.Event()

        OAuthCallbackHandler.callback_data = {}
        OAuthCallbackHandler.callback_event = event
        OAuthCallbackHandler.expected_state = state
        try:
            server = HTTPServer(("127.0.0.1", 8888), OAuthCallbackHandler)
        except OSError as exc:
            self.failed.emit(
                "Не удалось запустить локальный адрес авторизации Spotify (127.0.0.1:8888).\n\n"
                "Возможно, этот порт уже занят другой программой. Закрой её и повтори подключение.\n\n"
                f"Технические данные: {type(exc).__name__}: {exc}"
            )
            return

        server.timeout = 0.5
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": SPOTIFY_REDIRECT_URI,
            "scope": "playlist-modify-private user-library-modify",
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        auth_url = SPOTIFY_AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)
        self.info.emit("Подтверди доступ в открывшемся окне Spotify.")
        webbrowser.open(auth_url)

        try:
            if not event.wait(240):
                self.failed.emit(
                    "Авторизация Spotify не завершена за 4 минуты. Нажми «Подключить Spotify» и попробуй ещё раз.\n\n"
                    "Технические данные: OAuth callback timeout (240 s)."
                )
                return
            callback_data = OAuthCallbackHandler.callback_data
            if callback_data.get("error"):
                self.failed.emit(callback_data["error"])
                return
            code = callback_data.get("code")
            if not code:
                self.failed.emit(
                    "Не удалось завершить авторизацию Spotify. Попробуй подключить аккаунт ещё раз.\n\n"
                    "Технические данные: OAuth authorization code is missing."
                )
                return

            token_response = requests.post(
                SPOTIFY_TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": SPOTIFY_REDIRECT_URI,
                    "code_verifier": verifier,
                },
                timeout=25,
            )
            if not token_response.ok:
                self.failed.emit(
                    "Spotify не завершил авторизацию. Проверь настройки приложения и Redirect URI.\n\n"
                    f"Технические данные: HTTP {token_response.status_code}\n{token_response.text[:700]}"
                )
                return
            self.success.emit(token_response.json())
        except requests.RequestException as exc:
            self.failed.emit(
                "Не удалось завершить подключение к Spotify. Проверь интернет-соединение и попробуй ещё раз.\n\n"
                f"Технические данные: {type(exc).__name__}: {exc}"
            )
        finally:
            server.shutdown()
            server.server_close()


# ---------- Background workers ----------

class LoadWorker(QThread):
    loaded = pyqtSignal(str, object)
    failed = pyqtSignal(str)

    def __init__(self, url: str, parent=None):
        super().__init__(parent)
        self.url = url

    def run(self):
        try:
            title, songs = load_yandex_playlist(self.url)
            self.loaded.emit(title, songs)
        except Exception as exc:
            self.failed.emit(str(exc))


class SearchWorker(QThread):
    progress = pyqtSignal(int, int, str)
    checkpoint = pyqtSignal(int, object)
    wait_message = pyqtSignal(str)
    finished_results = pyqtSignal(object)
    partial_failed = pyqtSignal(object, str)
    failed = pyqtSignal(str)

    def __init__(self, client: SpotifyClient, songs: list[Song], parent=None):
        super().__init__(parent)
        self.client = client
        self.songs = songs

    def run(self):
        results: list[Song] = []
        total = len(self.songs)
        self.client.wait_callback = self.wait_message.emit
        current_index = 0
        try:
            for index, original in enumerate(self.songs, 1):
                current_index = index
                if self.isInterruptionRequested():
                    return

                if original.searched:
                    # Already restored from SQLite: skip API call and leave its saved row untouched.
                    results.append(original)
                    self.progress.emit(index, total, original.display_yandex)
                    continue

                song = Song(
                    title=original.title,
                    artists=original.artists,
                    duration_ms=original.duration_ms,
                    yandex_id=original.yandex_id,
                    spotify_name=original.spotify_name,
                    spotify_artists=original.spotify_artists,
                    spotify_uri=original.spotify_uri,
                    spotify_url=original.spotify_url,
                    score=original.score,
                    searched=False,
                    selected=original.selected,
                    liked=original.liked,
                )
                candidate = self.client.search_track(song)
                if candidate:
                    song.spotify_name = str(candidate.get("name") or "")
                    song.spotify_artists = ", ".join(
                        a.get("name", "") for a in candidate.get("artists", []) if isinstance(a, dict)
                    )
                    song.spotify_uri = candidate.get("uri")
                    song.spotify_url = candidate.get("external_urls", {}).get("spotify")
                    song.score = spotify_match_score(song, candidate)
                song.searched = True
                if song.selected is None:
                    song.selected = bool(song.spotify_uri and song.score >= 0.72)
                results.append(song)
                # Save a checkpoint immediately after each completed lookup.
                self.checkpoint.emit(index - 1, song)
                self.progress.emit(index, total, song.display_yandex)

            self.finished_results.emit(results)
        except Exception as exc:
            remaining = self.songs[current_index - 1:] if current_index else self.songs[:]
            combined = results + remaining
            if results:
                self.partial_failed.emit(combined, str(exc))
            else:
                self.failed.emit(str(exc))
        finally:
            self.client.wait_callback = None


class LikeWorker(QThread):
    """Save all matched (not already checkpointed) tracks to Spotify Liked Songs."""

    progress = pyqtSignal(int, int, str)
    checkpoint = pyqtSignal(object)
    done = pyqtSignal(int, int)
    partial_failed = pyqtSignal(int, int, str)

    def __init__(self, client: SpotifyClient, songs: list[Song], parent=None):
        super().__init__(parent)
        self.client = client
        self.songs = songs

    def run(self):
        # A URI may occur more than once in a source playlist. Save each distinct URI once,
        # then mark every occurrence as completed in the local state database.
        uri_positions: dict[str, list[int]] = {}
        for index, song in enumerate(self.songs):
            if song.spotify_uri and not song.liked:
                uri_positions.setdefault(song.spotify_uri, []).append(index)
        unique_uris = list(uri_positions)
        total = len(unique_uris)
        processed = 0
        saved_rows = 0

        def wait_message(message: str):
            self.progress.emit(processed, total, message)

        self.client.wait_callback = wait_message
        try:
            for start in range(0, total, 40):
                if self.isInterruptionRequested():
                    raise TransferError("Добавление лайков остановлено. Уже завершённые партии сохранены.")
                batch = unique_uris[start : start + 40]
                self.client.save_tracks_to_library(batch)
                positions = [pos for uri in batch for pos in uri_positions[uri]]
                saved_rows += len(positions)
                processed += len(batch)
                self.checkpoint.emit(positions)
                self.progress.emit(processed, total, f"Добавлено в Liked Songs: {processed}/{total} уникальных треков")
            self.done.emit(saved_rows, total)
        except Exception as exc:
            self.partial_failed.emit(saved_rows, total, str(exc))
        finally:
            self.client.wait_callback = None


class CreateWorker(QThread):
    done = pyqtSignal(str, int)
    failed = pyqtSignal(str)
    progress = pyqtSignal(str)

    def __init__(self, client: SpotifyClient, playlist_name: str, songs: list[Song], parent=None):
        super().__init__(parent)
        self.client = client
        self.playlist_name = playlist_name
        self.songs = songs

    def run(self):
        try:
            self.progress.emit("Создаю приватный плейлист в Spotify…")
            playlist = self.client.create_private_playlist(
                self.playlist_name,
                "Перенесено из публичного плейлиста Яндекс Музыки локальным приложением.",
            )
            playlist_id = playlist.get("id")
            if not playlist_id:
                raise TransferError("Spotify создал ответ без ID плейлиста.")
            uris = [s.spotify_uri for s in self.songs if s.spotify_uri]
            for start in range(0, len(uris), 100):
                if self.isInterruptionRequested():
                    raise TransferError("Операция остановлена. Плейлист уже создан; часть песен могла добавиться.")
                self.progress.emit(f"Добавляю песни: {min(start + 100, len(uris))} из {len(uris)}…")
                self.client.add_tracks(playlist_id, uris[start : start + 100])
            playlist_url = playlist.get("external_urls", {}).get("spotify", f"https://open.spotify.com/playlist/{playlist_id}")
            self.done.emit(playlist_url, len(uris))
        except Exception as exc:
            self.failed.emit(str(exc))


# ---------- GUI ----------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.app_dir = Path(__file__).resolve().parent
        self.icon_path = self.app_dir / "assets" / "yandex2spotify.ico"
        self.logo_path = self.app_dir / "assets" / "yandex2spotify_logo.png"
        if self.icon_path.is_file():
            self.setWindowIcon(QIcon(str(self.icon_path)))
        self.resize(1180, 790)
        self.setMinimumSize(980, 650)
        self.songs: list[Song] = []
        self.spotify: Optional[SpotifyClient] = None
        self.workers: list[QThread] = []
        self.state_store = TransferStateStore()
        self.active_source_key: Optional[str] = None
        self.active_source_url: str = ""
        self._build_ui()
        self._refresh_buttons()

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)

        # Brand header: the same artwork is used in the title bar and in the app.
        header = QHBoxLayout()
        header.setSpacing(14)
        logo_label = QLabel()
        logo_label.setFixedSize(76, 76)
        logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo_pixmap = QPixmap(str(self.logo_path)) if self.logo_path.is_file() else QPixmap()
        if not logo_pixmap.isNull():
            logo_label.setPixmap(
                logo_pixmap.scaled(
                    76,
                    76,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            logo_label.setText("Y2S")
            logo_label.setStyleSheet(
                "font-size: 20px; font-weight: 800; color: #1ed760; "
                "border: 2px solid #1db954; border-radius: 14px;"
            )
        header.addWidget(logo_label, 0, Qt.AlignmentFlag.AlignVCenter)

        brand_text = QVBoxLayout()
        brand_text.setSpacing(4)
        title = QLabel("Yandex2Spotify")
        title.setObjectName("mainTitle")
        subtitle = QLabel("Перенос музыки из Яндекс Музыки в Spotify")
        subtitle.setObjectName("subTitle")
        brand_text.addWidget(title)
        brand_text.addWidget(subtitle)
        header.addLayout(brand_text)
        header.addStretch(1)
        root.addLayout(header)

        # Source section
        source_box = QWidget()
        source_grid = QGridLayout(source_box)
        source_grid.setContentsMargins(0, 0, 0, 0)
        source_grid.addWidget(self._section_label("1. Публичный плейлист Яндекс Музыки"), 0, 0, 1, 3)
        self.yandex_url = QLineEdit("https://music.yandex.ru/playlists/lk.7f205d43-9274-4c16-9034-1d050dead070")
        self.yandex_url.setPlaceholderText("Вставь ссылку или iframe-код публичного плейлиста")
        self.load_button = QPushButton("Загрузить треки")
        self.load_button.setObjectName("primaryButton")
        self.load_button.clicked.connect(self.load_yandex)
        source_grid.addWidget(self.yandex_url, 1, 0, 1, 2)
        source_grid.addWidget(self.load_button, 1, 2)
        source_grid.addWidget(QLabel("Для твоего избранного подставлена публичная ссылка с UUID. Вход в Яндекс не требуется."), 2, 0, 1, 3)
        root.addWidget(source_box)

        # Spotify section
        spotify_box = QWidget()
        spotify_grid = QGridLayout(spotify_box)
        spotify_grid.setContentsMargins(0, 0, 0, 0)
        spotify_grid.addWidget(self._section_label("2. Подключение Spotify"), 0, 0, 1, 4)
        self.client_id = QLineEdit()
        self.client_id.setPlaceholderText("Вставь Spotify Client ID (не Client Secret)")
        self.client_id.setEchoMode(QLineEdit.EchoMode.Normal)
        self.connect_button = QPushButton("Подключить Spotify")
        self.connect_button.clicked.connect(self.connect_spotify)
        self.spotify_status = QLabel("Не подключён")
        self.spotify_status.setObjectName("statusMuted")
        self.help_button = QPushButton("Как получить Client ID")
        self.help_button.clicked.connect(self.show_setup_help)
        spotify_grid.addWidget(self.client_id, 1, 0, 1, 2)
        spotify_grid.addWidget(self.connect_button, 1, 2)
        spotify_grid.addWidget(self.help_button, 1, 3)
        spotify_grid.addWidget(self.spotify_status, 2, 0, 1, 4)
        root.addWidget(spotify_box)

        # Playlist settings + actions
        settings = QHBoxLayout()
        settings.addWidget(QLabel("Название нового плейлиста:"))
        self.playlist_name = QLineEdit("Мне нравится — Яндекс Музыка")
        settings.addWidget(self.playlist_name, 1)
        self.private_checkbox = QCheckBox("Приватный плейлист")
        self.private_checkbox.setChecked(True)
        self.private_checkbox.setEnabled(False)
        settings.addWidget(self.private_checkbox)
        root.addLayout(settings)

        # Table
        table_head = QHBoxLayout()
        table_head.addWidget(self._section_label("3. Сверка композиций"), 1)
        self.count_label = QLabel("Пока нет загруженных треков")
        self.count_label.setObjectName("statusMuted")
        table_head.addWidget(self.count_label)
        root.addLayout(table_head)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["№", "Добавить", "Яндекс Музыка", "Совпадение в Spotify", "Совпадение", "Liked Songs"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.itemChanged.connect(self.on_table_item_changed)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        # Action row
        actions = QHBoxLayout()
        self.search_button = QPushButton("Найти композиции в Spotify")
        self.search_button.setObjectName("primaryButton")
        self.search_button.clicked.connect(self.search_spotify)
        self.select_all_button = QPushButton("Выбрать все")
        self.select_all_button.clicked.connect(lambda: self.set_all_checks(True))
        self.select_good_button = QPushButton("Выбрать точные совпадения")
        self.select_good_button.clicked.connect(self.select_confident)
        self.deselect_button = QPushButton("Снять выбор")
        self.deselect_button.clicked.connect(lambda: self.set_all_checks(False))
        self.create_button = QPushButton("Создать плейлист в Spotify")
        self.create_button.setObjectName("successButton")
        self.create_button.clicked.connect(self.create_playlist)
        self.like_button = QPushButton("♥ Поставить лайк найденным")
        self.like_button.setObjectName("successButton")
        self.like_button.clicked.connect(self.like_found_tracks)
        actions.addWidget(self.search_button)
        actions.addWidget(self.select_all_button)
        actions.addWidget(self.select_good_button)
        actions.addWidget(self.deselect_button)
        actions.addStretch(1)
        actions.addWidget(self.like_button)
        actions.addWidget(self.create_button)
        root.addLayout(actions)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setTextVisible(True)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(86)
        self.log.setPlaceholderText("Здесь будут сообщения о ходе переноса.")
        root.addWidget(self.progress)
        root.addWidget(self.log)

        self.setStyleSheet("""
            QMainWindow, QWidget { background: #17191f; color: #e8eaf0; font-size: 13px; }
            QLabel#mainTitle { font-size: 23px; font-weight: 700; color: #ffffff; }
            QLabel#subTitle { color: #a4a9b5; margin-bottom: 5px; }
            QLabel#sectionLabel { font-size: 15px; font-weight: 650; color: #f4f5f8; }
            QLabel#statusMuted { color: #a4a9b5; }
            QLineEdit { background: #222630; border: 1px solid #3a4150; border-radius: 7px; padding: 9px; color: #fff; }
            QLineEdit:focus { border: 1px solid #1db954; }
            QPushButton { background: #303642; color: #f3f4f6; border: 0; border-radius: 7px; padding: 9px 13px; font-weight: 600; }
            QPushButton:hover { background: #414958; }
            QPushButton:disabled { background: #292e37; color: #737b89; }
            QPushButton#primaryButton { background: #246a49; }
            QPushButton#primaryButton:hover { background: #2d8058; }
            QPushButton#successButton { background: #1db954; color: #0c1710; }
            QPushButton#successButton:hover { background: #31d16d; }
            QTableWidget { background: #20242d; alternate-background-color: #252a35; border: 1px solid #353c49; border-radius: 7px; gridline-color: #353c49; }
            QHeaderView::section { background: #2b303b; color: #dce0e8; padding: 8px; border: 0; font-weight: 650; }
            QTableWidget::item { padding: 5px; }
            QProgressBar { background: #252a35; border: 1px solid #3a4150; border-radius: 6px; height: 15px; text-align: center; }
            QProgressBar::chunk { background: #1db954; border-radius: 5px; }
            QTextEdit { background: #20242d; border: 1px solid #353c49; border-radius: 7px; padding: 5px; color: #b7c0cc; }
            QCheckBox { spacing: 6px; }
        """)
        self.log_message("Программа готова. Результаты поиска и лайков сохраняются автоматически.")

    def _section_label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("sectionLabel")
        return label

    def log_message(self, message: str):
        self.log.append(message)

    def _add_worker(self, worker: QThread):
        self.workers.append(worker)
        worker.finished.connect(lambda: self.workers.remove(worker) if worker in self.workers else None)

    def _refresh_buttons(self):
        loaded = bool(self.songs)
        connected = self.spotify is not None and bool(self.spotify.access_token)
        self.search_button.setEnabled(loaded and connected and any(not s.searched for s in self.songs))
        self.search_button.setText("Продолжить поиск" if any(s.searched for s in self.songs) else "Найти композиции в Spotify")
        has_matches = any(s.spotify_uri for s in self.songs)
        self.create_button.setEnabled(connected and has_matches)
        self.like_button.setEnabled(connected and any(s.spotify_uri and not s.liked for s in self.songs))
        self.select_all_button.setEnabled(bool(self.table.rowCount()))
        self.select_good_button.setEnabled(bool(self.table.rowCount()))
        self.deselect_button.setEnabled(bool(self.table.rowCount()))

    def set_busy(self, busy: bool, label: str = ""):
        self.load_button.setEnabled(not busy)
        self.connect_button.setEnabled(not busy)
        self.search_button.setEnabled(not busy and bool(self.songs) and self.spotify is not None and any(not s.searched for s in self.songs))
        self.create_button.setEnabled(not busy and self.spotify is not None and any(s.spotify_uri for s in self.songs))
        self.like_button.setEnabled(not busy and self.spotify is not None and any(s.spotify_uri and not s.liked for s in self.songs))
        self.progress.setVisible(busy)
        if busy:
            self.progress.setRange(0, 0)
            if label:
                self.log_message(label)

    def load_yandex(self):
        self.set_busy(True, "Загружаю плейлист Яндекс Музыки…")
        worker = LoadWorker(self.yandex_url.text().strip(), self)
        worker.loaded.connect(self.on_yandex_loaded)
        worker.failed.connect(self.on_worker_failed)
        worker.finished.connect(lambda: self.set_busy(False))
        self._add_worker(worker)
        worker.start()

    def on_yandex_loaded(self, title: str, songs: list[Song]):
        self.active_source_url = self.yandex_url.text().strip()
        try:
            self.active_source_key = playlist_source_key(self.active_source_url)
        except Exception as exc:
            self.on_worker_failed(f"Не удалось определить ID плейлиста для сохранения прогресса: {exc}")
            return

        self.state_store.prepare_playlist(self.active_source_key, self.active_source_url, title, len(songs))
        restored = self.state_store.restore_songs(self.active_source_key, songs)
        self.songs = songs
        self.playlist_name.setText(f"{title} — из Яндекс Музыки")
        self.populate_table(songs)
        self.update_count_label()
        self.log_message(f"Загружено песен: {len(songs)}. Плейлист: «{title}».")
        if restored:
            self.log_message(f"Прогресс восстановлен: {restored} из {len(songs)} песен уже проверено. Продолжение — с непроверенных.")
        else:
            self.log_message("Сохранённых результатов нет. Начинаем новый поиск.")
        self._refresh_buttons()

    def connect_spotify(self):
        client_id = self.client_id.text().strip()
        if not client_id:
            QMessageBox.information(self, "Нужен Client ID", "Сначала создай Spotify-приложение и вставь сюда его Client ID.")
            return
        self.set_busy(True, "Подключаю Spotify…")
        self._auth_client_id = client_id
        worker = AuthWorker(client_id, self)
        worker.info.connect(self.log_message)
        worker.success.connect(self.on_spotify_connected)
        worker.failed.connect(self.on_worker_failed)
        worker.finished.connect(lambda: self.set_busy(False))
        self._add_worker(worker)
        worker.start()

    def on_spotify_connected(self, token_data: dict):
        self.spotify = SpotifyClient(self._auth_client_id)
        self.spotify.set_tokens(token_data)
        self.spotify_status.setText("Spotify подключён")
        self.spotify_status.setStyleSheet("color: #42cf7c;")
        self.log_message("Spotify подключён успешно.")
        self._refresh_buttons()

    def search_spotify(self):
        if not self.spotify or not self.songs:
            return
        self.set_busy(True, "Ищу совпадения в Spotify…")
        self.progress.setRange(0, len(self.songs))
        worker = SearchWorker(self.spotify, self.songs, self)
        worker.progress.connect(self.on_search_progress)
        worker.checkpoint.connect(self.on_search_checkpoint)
        worker.wait_message.connect(self.log_message)
        worker.finished_results.connect(self.on_search_complete)
        worker.partial_failed.connect(self.on_search_partial_failed)
        worker.failed.connect(self.on_worker_failed)
        worker.finished.connect(lambda: self.set_busy(False))
        self._add_worker(worker)
        worker.start()

    def update_count_label(self):
        if not self.songs:
            self.count_label.setText("Пока нет загруженных треков")
            return
        checked = sum(1 for song in self.songs if song.searched)
        found = sum(1 for song in self.songs if song.spotify_uri)
        liked = sum(1 for song in self.songs if song.liked)
        remaining = len(self.songs) - checked
        self.count_label.setText(
            f"Проверено: {checked}/{len(self.songs)} • найдено: {found} • лайкнуто: {liked} • осталось: {remaining}"
        )

    def on_search_checkpoint(self, position: int, song: Song):
        if position < 0 or position >= len(self.songs):
            return
        self.songs[position] = song
        if self.active_source_key:
            self.state_store.save_track(self.active_source_key, self.songs, position, song)
        self.update_count_label()

    def on_search_progress(self, current: int, total: int, track_name: str):
        self.progress.setRange(0, total)
        self.progress.setValue(current)
        self.progress.setFormat(f"Поиск: {current}/{total}")
        # Detailed per-track output is intentionally omitted; the progress bar and
        # counter above the table already show the current search position.

    def on_search_complete(self, results: list[Song]):
        self.songs = results
        if self.active_source_key:
            self.state_store.save_searched_snapshot(self.active_source_key, results)
        self.populate_table(results)
        self.update_count_label()
        found = sum(1 for song in results if song.spotify_uri)
        not_found = sum(1 for song in results if song.searched and not song.spotify_uri)
        checked = sum(1 for song in results if song.searched)
        self.log_message(f"Поиск завершён: проверено {checked}, найдено {found}, не найдено {not_found}.")
        self._refresh_buttons()

    def on_search_partial_failed(self, results: list[Song], message: str):
        self.songs = results
        if self.active_source_key:
            self.state_store.save_searched_snapshot(self.active_source_key, results)
        self.populate_table(results)
        self.update_count_label()
        found = sum(1 for song in results if song.spotify_uri)
        completed = sum(1 for song in results if song.searched)
        self.log_message(
            f"Поиск приостановлен: проверено {completed}, найдено {found}. Прогресс сохранён."
        )
        QMessageBox.warning(
            self,
            "Поиск приостановлен",
            message + "\n\nЧто дальше: закрой программу и дождись снятия ограничения. Затем загрузи тот же плейлист и нажми «Продолжить поиск». Уже проверенные песни будут пропущены."
        )
        self._refresh_buttons()

    def populate_table(self, songs: list[Song]):
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(songs))
            for row, song in enumerate(songs):
                number = QTableWidgetItem(str(row + 1))
                number.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, 0, number)

                if song.selected is None:
                    song.selected = bool(song.spotify_uri and song.score >= 0.72)
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
                check.setCheckState(Qt.CheckState.Checked if song.selected else Qt.CheckState.Unchecked)
                self.table.setItem(row, 1, check)

                yandex_item = QTableWidgetItem(song.display_yandex)
                yandex_item.setToolTip(song.display_yandex)
                self.table.setItem(row, 2, yandex_item)

                spotify_item = QTableWidgetItem(song.display_spotify)
                spotify_item.setToolTip(song.spotify_url or song.display_spotify)
                if song.spotify_uri:
                    spotify_item.setForeground(QColor("#42cf7c") if song.score >= 0.72 else QColor("#f0c75e"))
                self.table.setItem(row, 3, spotify_item)

                score = f"{song.score * 100:.0f}%" if song.spotify_uri else ("—" if song.searched else "не проверено")
                score_item = QTableWidgetItem(score)
                score_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, 4, score_item)

                liked_item = QTableWidgetItem("♥ В медиатеке" if song.liked else "—")
                liked_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if song.liked:
                    liked_item.setForeground(QColor("#42cf7c"))
                self.table.setItem(row, 5, liked_item)
        finally:
            self.table.blockSignals(False)
        self._refresh_buttons()

    def on_table_item_changed(self, item: QTableWidgetItem):
        if item.column() != 1:
            return
        row = item.row()
        if row < 0 or row >= len(self.songs):
            return
        song = self.songs[row]
        song.selected = item.checkState() == Qt.CheckState.Checked
        if self.active_source_key:
            self.state_store.save_track(self.active_source_key, self.songs, row, song)

    def set_all_checks(self, checked: bool):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 1)
            if item:
                item.setCheckState(state)

    def select_confident(self):
        for row, song in enumerate(self.songs):
            item = self.table.item(row, 1)
            if item:
                item.setCheckState(Qt.CheckState.Checked if song.spotify_uri and song.score >= 0.85 else Qt.CheckState.Unchecked)

    def like_found_tracks(self):
        if not self.spotify:
            QMessageBox.information(self, "Нужен Spotify", "Сначала подключи Spotify.")
            return
        pending = [song for song in self.songs if song.spotify_uri and not song.liked]
        if not pending:
            QMessageBox.information(self, "Нет новых треков", "Все найденные композиции уже отмечены как добавленные в Liked Songs.")
            return
        unique_count = len({song.spotify_uri for song in pending})
        answer = QMessageBox.question(
            self,
            "Добавить найденные песни в Liked Songs",
            f"Будет добавлено в твои Любимые треки Spotify до {unique_count} уникальных композиций "
            f"(найдено строк плейлиста: {len(pending)}).\n\n"
            "Операция изменит твою музыкальную библиотеку Spotify. Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.set_busy(True, f"Добавляю {unique_count} найденных композиций в Liked Songs…")
        self.progress.setRange(0, max(unique_count, 1))
        worker = LikeWorker(self.spotify, list(self.songs), self)
        worker.progress.connect(self.on_like_progress)
        worker.checkpoint.connect(self.on_like_checkpoint)
        worker.done.connect(self.on_like_complete)
        worker.partial_failed.connect(self.on_like_partial_failed)
        worker.finished.connect(lambda: self.set_busy(False))
        self._add_worker(worker)
        worker.start()

    def on_like_progress(self, current: int, total: int, message: str):
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(min(current, total))
        self.progress.setFormat(f"Liked Songs: {current}/{total}")
        if message:
            self.log_message(message)

    def on_like_checkpoint(self, positions):
        positions = [int(pos) for pos in positions]
        for position in positions:
            if 0 <= position < len(self.songs):
                self.songs[position].liked = True
        if self.active_source_key:
            self.state_store.save_liked_positions(self.active_source_key, self.songs, positions)
        for position in positions:
            if 0 <= position < self.table.rowCount():
                item = QTableWidgetItem("♥ В медиатеке")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setForeground(QColor("#42cf7c"))
                self.table.setItem(position, 5, item)
        self.update_count_label()
        self._refresh_buttons()

    def on_like_complete(self, saved_rows: int, unique_count: int):
        self.log_message(f"Готово: в Liked Songs добавлено {unique_count} уникальных песен.")
        QMessageBox.information(
            self,
            "Лайки добавлены",
            f"Добавлено в Liked Songs: {unique_count} уникальных песен.\n"
            f"Строк плейлиста отмечено: {saved_rows}.",
        )
        self._refresh_buttons()

    def on_like_partial_failed(self, saved_rows: int, total_unique: int, message: str):
        self.log_message(
            f"Добавление лайков приостановлено. Добавлено: {saved_rows} строк; "
            f"уникальных песен в очереди: {total_unique}. Прогресс сохранён."
        )
        QMessageBox.warning(
            self,
            "Добавление лайков приостановлено",
            message + "\n\nУже добавленные песни сохранены. После снятия ограничения снова нажми "
            "«Поставить лайк найденным» — завершённые партии будут пропущены.",
        )
        self._refresh_buttons()

    def create_playlist(self):
        if not self.spotify:
            return
        selected = []
        for row, song in enumerate(self.songs):
            item = self.table.item(row, 1)
            if item and item.checkState() == Qt.CheckState.Checked and song.spotify_uri:
                selected.append(song)
        if not selected:
            QMessageBox.information(self, "Нет выбранных песен", "Отметь галочками найденные композиции, которые нужно перенести.")
            return
        name = self.playlist_name.text().strip()
        if not name:
            QMessageBox.warning(self, "Название плейлиста", "Введи название нового плейлиста.")
            return
        answer = QMessageBox.question(
            self,
            "Подтверждение переноса",
            f"Будет создан приватный плейлист Spotify «{name}» и добавлено песен: {len(selected)}.\n\nПродолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.set_busy(True, f"Создаю плейлист ({len(selected)} песен)…")
        worker = CreateWorker(self.spotify, name, selected, self)
        worker.progress.connect(self.log_message)
        worker.done.connect(self.on_playlist_created)
        worker.failed.connect(self.on_worker_failed)
        worker.finished.connect(lambda: self.set_busy(False))
        self._add_worker(worker)
        worker.start()

    def on_playlist_created(self, url: str, count: int):
        self.log_message(f"Плейлист создан. Добавлено песен: {count}.")
        box = QMessageBox(self)
        box.setWindowTitle("Перенос завершён")
        box.setText(f"Создан приватный плейлист. Добавлено песен: {count}.")
        box.setInformativeText(url)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()
        webbrowser.open(url)

    def on_worker_failed(self, message: str):
        first_line = message.splitlines()[0].strip() if message.splitlines() else "Неизвестная ошибка"
        self.log_message(f"Ошибка: {first_line}")
        QMessageBox.critical(self, "Не удалось выполнить операцию", message)
        self._refresh_buttons()

    def show_setup_help(self):
        text = (
            "Как получить Spotify Client ID\n\n"
            "1. Открой https://developer.spotify.com/dashboard и войди в свой аккаунт Spotify. "
            "Нажми Create app.\n\n"
            "2. Заполни обязательные поля:\n"
            "   • App name: Yandex to Spotify Transfer\n"
            "   • App description: A desktop app for transferring playlists from Yandex Music to Spotify.\n"
            "   Это примеры — название и описание можно выбрать самостоятельно.\n\n"
            "3. В разделе Which API/SDKs are you planning to use? отметь только Web API. "
            "Остальные пункты не нужны. Прими Developer Terms of Service и создай приложение.\n\n"
            "4. Открой созданное приложение → Settings (или Edit Settings). "
            "В поле Redirect URIs добавь адрес ниже — без пробелов и изменений:\n"
            f"   {SPOTIFY_REDIRECT_URI}\n"
            "Нажми Save. Адрес должен совпадать с указанным в программе.\n\n"
            "5. Вернись на страницу приложения. Найди Client ID и скопируй его в поле «Подключение Spotify» в этой программе. "
            "Client ID — это идентификатор приложения, а не ссылка на твой профиль.\n\n"
            "Client Secret вводить не нужно: программа использует OAuth PKCE.\n\n"
            "После нажатия «Подключить Spotify» откроется официальная страница входа. "
            "Проверь запрашиваемые разрешения и подтверди доступ."
        )
        QMessageBox.information(self, "Как настроить Spotify", text)

    def closeEvent(self, event):  # noqa: N802
        # Do not destroy a QThread while it is still running.
        running = [worker for worker in self.workers if worker.isRunning()]
        if running:
            QMessageBox.information(
                self,
                "Операция ещё выполняется",
                "Сначала дождись завершения текущей операции, затем закрой программу.",
            )
            event.ignore()
            return
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    icon_path = Path(__file__).resolve().parent / "assets" / "yandex2spotify.ico"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    app.setFont(QFont("Segoe UI", 10))
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
