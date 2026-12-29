from __future__ import annotations

import json
import re
import threading
from urllib.parse import parse_qs, urlparse

from core.downloader import (
    _noop_log,
    _run_subprocess,
    get_cookie_file_path,
    get_youtube_runtime_args,
    get_yt_dlp_executable,
    shorten_error,
    summarize_download_error,
)
from core.models import TrackInfo
from core.spotify_parser import sanitize_folder_name


YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}
_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")
_VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TITLE_NOISE_PATTERN = re.compile(
    r"\s*[(\[](official\s*(music\s*)?(video|audio|lyric(s)?|visualizer)|"
    r"clipe\s*oficial|v[ií]deo\s*oficial|[aá]udio\s*oficial|letra|lyric(s)?|"
    r"hd|4k|full\s*hd|ao\s*vivo|live|dvd|ac[uú]stico)[)\]]",
    re.IGNORECASE,
)


def extract_url_from_text(text: str) -> str:
    clean = str(text or "").strip().strip('"').strip("'")
    match = _URL_PATTERN.search(clean)
    return match.group(0).rstrip(").,;") if match else clean


def is_youtube_url(raw_input: str) -> bool:
    candidate = extract_url_from_text(raw_input)
    hostname = (urlparse(candidate).hostname or "").lower()
    return hostname in YOUTUBE_HOSTS or hostname.endswith(".youtube.com")


def normalize_youtube_url(raw_input: str) -> str:
    url = extract_url_from_text(raw_input)
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    list_ids = params.get("list") or []
    if list_ids and list_ids[0] and not list_ids[0].startswith("RD"):
        return f"https://www.youtube.com/playlist?list={list_ids[0]}"
    return url


def extract_youtube_video_id(url_or_id: str) -> str | None:
    value = str(url_or_id or "").strip()
    if _VIDEO_ID_PATTERN.match(value):
        return value
    parsed = urlparse(value)
    hostname = (parsed.hostname or "").lower()
    if hostname.endswith("youtu.be"):
        segment = parsed.path.strip("/").split("/", 1)[0]
        if _VIDEO_ID_PATTERN.match(segment):
            return segment
    v_ids = parse_qs(parsed.query).get("v") or []
    if v_ids and _VIDEO_ID_PATTERN.match(v_ids[0]):
        return v_ids[0]
    match = re.search(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})", parsed.path or "")
    return match.group(1) if match else None


def build_youtube_thumbnail_url(video_id: str | None) -> str | None:
    if not video_id:
        return None
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def parse_youtube_artist_and_title(raw_title: str, raw_channel: str = "") -> tuple[str, str]:
    clean_channel = re.sub(r"\s*-\s*Topic$", "", str(raw_channel or ""), flags=re.IGNORECASE).strip()
    clean_title = re.sub(r"\s+", " ", _TITLE_NOISE_PATTERN.sub("", str(raw_title or ""))).strip(" -|•")

    for sep in (" - ", " – ", " — ", " | "):
        if sep in clean_title:
            left, right = clean_title.split(sep, 1)
            left, right = left.strip(), right.strip()
            if left and right:
                return left, right

    return clean_channel or "YouTube", clean_title or str(raw_title or "").strip()


def extract_youtube_collection(
    raw_url: str,
    log=None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str, list[TrackInfo]]:
    """
    Extrai (tipo, nome_pasta, lista_de_TrackInfo_com_source_url) de uma
    playlist, album ou video publico do YouTube / YouTube Music.
    """
    log = log or _noop_log
    yt_dlp_path = get_yt_dlp_executable()
    if not yt_dlp_path:
        raise ValueError("yt-dlp.exe nao foi encontrado. Reinstale o app ou instale o yt-dlp no ambiente.")

    target_url = normalize_youtube_url(raw_url)
    cookie_file = get_cookie_file_path()
    cookie_modes = [cookie_file, None] if cookie_file else [None]
    last_error = "Nao foi possivel ler os dados do YouTube."

    for cookie_path in cookie_modes:
        if cancel_event and cancel_event.is_set():
            raise ValueError("Download cancelado pelo usuario.")

        cmd = [
            str(yt_dlp_path),
            *get_youtube_runtime_args(),
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--skip-download",
        ]
        if cookie_path:
            cmd.extend(["--cookies", str(cookie_path)])
        cmd.append(target_url)

        log("Conectando ao YouTube...")
        result = _run_subprocess(
            cmd,
            timeout=120,
            cancel_event=cancel_event,
        )
        if result is None or (cancel_event and cancel_event.is_set()):
            raise ValueError("Download cancelado pelo usuario.")

        stdout_text = (result.stdout or "").strip()
        stderr_text = (result.stderr or "").strip()
        if result.returncode == 0 and stdout_text:
            json_line = next((line for line in stdout_text.splitlines() if line.strip().startswith("{")), None)
            if not json_line:
                raise ValueError("Resposta JSON vazia do yt-dlp ao ler o YouTube.")
            try:
                root = json.loads(json_line)
            except json.JSONDecodeError as error:
                raise ValueError(f"Erro ao interpretar dados do YouTube: {error}") from error

            entries = root.get("entries")
            if isinstance(entries, list):
                raw_name = str(root.get("title") or "YouTube Playlist").strip()
                playlist_name = sanitize_folder_name(raw_name)
                total = len(entries)
                tracks: list[TrackInfo] = []
                for idx, item in enumerate(entries, start=1):
                    if not isinstance(item, dict):
                        continue
                    raw_title = str(item.get("title") or "").strip()
                    if not raw_title or raw_title in {"[Private video]", "[Deleted video]"}:
                        continue
                    video_id = str(item.get("id") or "").strip() or extract_youtube_video_id(str(item.get("url") or ""))
                    video_url = (
                        str(item.get("webpage_url") or "").strip()
                        or str(item.get("original_url") or "").strip()
                        or (f"https://www.youtube.com/watch?v={video_id}" if video_id else str(item.get("url") or "").strip())
                    )
                    if not video_url:
                        continue
                    channel = str(item.get("channel") or item.get("uploader") or root.get("uploader") or "")
                    artist, title = parse_youtube_artist_and_title(raw_title, channel)
                    tracks.append(
                        TrackInfo(
                            title=title,
                            artist=artist,
                            album=playlist_name,
                            track_number=idx,
                            track_total=total,
                            cover_url=build_youtube_thumbnail_url(video_id),
                            source_url=video_url,
                        )
                    )
                if not tracks:
                    raise ValueError("Nenhum video disponivel encontrado nesta playlist do YouTube.")
                return "playlist", playlist_name, tracks

            raw_title = str(root.get("title") or "").strip()
            if not raw_title:
                raise ValueError("Nao foi possivel obter o titulo do video do YouTube.")
            video_id = str(root.get("id") or "").strip() or extract_youtube_video_id(target_url)
            video_url = (
                str(root.get("webpage_url") or "").strip()
                or (f"https://www.youtube.com/watch?v={video_id}" if video_id else target_url)
            )
            channel = str(root.get("channel") or root.get("uploader") or "")
            artist, title = parse_youtube_artist_and_title(raw_title, channel)
            return (
                "track",
                "Avulsas",
                [
                    TrackInfo(
                        title=title,
                        artist=artist,
                        cover_url=build_youtube_thumbnail_url(video_id),
                        source_url=video_url,
                    )
                ],
            )

        last_error = stderr_text or stdout_text or f"yt-dlp retornou codigo {result.returncode}."
        if cookie_path and None in cookie_modes:
            log("  Falha com cookies ao ler YouTube; repetindo sem cookies.")

    raise ValueError(summarize_download_error(shorten_error(last_error), bool(cookie_file)))
