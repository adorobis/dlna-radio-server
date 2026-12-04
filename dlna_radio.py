"""A tiny DLNA media server for internet radio streams.

It lists the stations of a YAML file as a UPnP/DLNA MediaServer, so renderers
that browse servers themselves (Yamaha MusicCast's "Server" input) can play
them and store them as favourites.

The codec of each stream is detected with ffprobe. Codecs the renderers play
(DLNA_RADIO_PASSTHROUGH, default mp3) are passed through untouched, anything
else (e.g. HE-AAC, which MusicCast can't decode) is transcoded to MP3 by
ffmpeg. A station can force either way with ``transcode: true|false``.

Players listening to the same station share one ffmpeg (and one connection to
the source). The last DLNA_RADIO_BUFFER seconds are kept and sent at once to a
player that joins, so its buffer starts full.

Configuration (environment):
    DLNA_RADIO_CONFIG       stations file (default /config/stations.yaml)
    DLNA_RADIO_PORT         HTTP port (default 8357)
    DLNA_RADIO_HOST         IP to announce (default: the host's outgoing IP)
    DLNA_RADIO_BITRATE      MP3 bitrate when transcoding (default 256k)
    DLNA_RADIO_PASSTHROUGH  codecs served as they are (default mp3; also: flac)
    DLNA_RADIO_FOLDER       name of the folder with the stations (default Stacje)
    DLNA_RADIO_BUFFER       seconds of audio a player gets at once when it starts
                            (default 8; it then plays that much behind live)
    DLNA_RADIO_LINGER       seconds a station's source stays open after the last
                            player stops (default 30)
    DLNA_RADIO_DEBUG        1 for debug logging

Stations file:
    name: Radio            # server name shown on the renderers
    stations:
      - name: My station
        url: https://example.com/stream
        logo: https://...  # optional
        id: my-station     # optional, keeps favourites when the name changes
        transcode: true    # optional: true = always MP3, false = never

The file is re-read when it changes; no restart is needed. Stations can also
be added and removed on the server's web page (http://<ip>:<port>/).

http://<ip>:<port>/status.json lists the players listening right now (keyed by
IP) with the station, its URL and the format of the source and the output.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
from email.utils import formatdate
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import signal
import socket
import struct
import time
from typing import Any
import uuid
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

import aiohttp
from aiohttp import web
import yaml

_LOGGER = logging.getLogger("dlna_radio")

CONFIG = Path(os.environ.get("DLNA_RADIO_CONFIG", "/config/stations.yaml"))
PORT = int(os.environ.get("DLNA_RADIO_PORT", "8357"))
BITRATE = os.environ.get("DLNA_RADIO_BITRATE", "256k")
SSDP_GROUP = "239.255.255.250"
SSDP_PORT = 1900
MAX_AGE = 1800
SERVER = "Linux UPnP/1.0 dlna-radio/1.1"
CHUNK = 64 * 1024
MAX_FAILURES = 6
CODEC_TTL = 6 * 3600
FOLDER = "stations"
FOLDER_TITLE = os.environ.get("DLNA_RADIO_FOLDER", "Stacje")
# Seconds of audio kept per station and sent at once to a player that starts
# listening, so it has a reserve against network hiccups and clock drift.
BUFFER = float(os.environ.get("DLNA_RADIO_BUFFER", "8"))
# Seconds the source stays open after the last player stops.
LINGER = float(os.environ.get("DLNA_RADIO_LINGER", "30"))
STALL = 10  # restart ffmpeg when it sends nothing for this long
WRITE_TIMEOUT = 30  # drop a player that takes no data for this long
MAX_PENDING = 8_000_000  # bytes queued for a player that isn't reading
PASSTHROUGH = {c.strip() for c in os.environ.get("DLNA_RADIO_PASSTHROUGH", "mp3").lower().split(",") if c.strip()}

DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaServer:1"
CDS = "urn:schemas-upnp-org:service:ContentDirectory:1"
CMS = "urn:schemas-upnp-org:service:ConnectionManager:1"
# Live stream: no seeking (OP=00), streaming transfer mode.
_FLAGS = "DLNA.ORG_OP=00;DLNA.ORG_CI={ci};DLNA.ORG_FLAGS=01700000000000000000000000000000"
# Codec -> (ffmpeg muxer, file extension, MIME, DLNA profile or None) when
# passed through. Anything else is transcoded to MP3.
FORMATS = {
    "mp3": ("mp3", "mp3", "audio/mpeg", "MP3"),
    "flac": ("flac", "flac", "audio/flac", None),
}
MP3 = FORMATS["mp3"]
SOURCE_PROTOCOLS = ",".join(f"http-get:*:{f[2]}:*" for f in FORMATS.values())


def local_ip() -> str:
    """Return the IP to announce."""
    if host := os.environ.get("DLNA_RADIO_HOST"):
        return host
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((SSDP_GROUP, SSDP_PORT))  # no traffic, picks the route
        return sock.getsockname()[0]


# ------------------------------------------------------------------ stations


class Stations:
    """The stations file, re-read when it changes."""

    def __init__(self) -> None:
        self.name = "Radio"
        self.stations: dict[str, dict[str, Any]] = {}
        self.update_id = 0
        self._mtime: float | None = None

    def load(self) -> None:
        try:
            mtime = CONFIG.stat().st_mtime
        except FileNotFoundError:
            if self._mtime is not None or not self.update_id:
                _LOGGER.warning("%s not found, no stations", CONFIG)
                self.stations, self._mtime = {}, None
                self.update_id += 1
            return
        if mtime == self._mtime:
            return
        try:
            data = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as err:
            _LOGGER.error("Can't read %s: %s", CONFIG, err)
            return
        stations: dict[str, dict[str, Any]] = {}
        for entry in data.get("stations") or []:
            if not isinstance(entry, dict) or not entry.get("name") or not entry.get("url"):
                _LOGGER.warning("Skipping station without name or url: %r", entry)
                continue
            name = str(entry["name"])
            sid = str(entry.get("id") or station_id(name))
            transcode = entry.get("transcode")
            stations[sid] = {
                "name": name,
                "url": str(entry["url"]),
                "logo": str(entry.get("logo") or ""),
                "transcode": transcode if isinstance(transcode, bool) else None,
                "id": str(entry["id"]) if entry.get("id") else "",
            }
        self.name = str(data.get("name") or "Radio")
        self.stations, self._mtime = stations, mtime
        self.update_id += 1
        _LOGGER.info("Loaded %d station(s): %s", len(stations), ", ".join(s["name"] for s in stations.values()))

    def save(self) -> None:
        """Write the stations back (after a change on the web page)."""
        entries = []
        for st in self.stations.values():
            entry: dict[str, Any] = {"name": st["name"], "url": st["url"]}
            for key in ("logo", "id"):
                if st.get(key):
                    entry[key] = st[key]
            if st.get("transcode") is not None:
                entry["transcode"] = st["transcode"]
            entries.append(entry)
        text = yaml.safe_dump({"name": self.name, "stations": entries}, allow_unicode=True, sort_keys=False)
        tmp = CONFIG.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(CONFIG)
        self._mtime = None
        self.load()


def station_id(name: str) -> str:
    """Return the stable object ID of a station without an explicit id."""
    return "s" + hashlib.sha1(name.encode()).hexdigest()[:10]


STATIONS = Stations()
# Player IP -> what it is listening to (served at /status.json).
LISTENERS: dict[str, dict[str, Any]] = {}
_tasks: set[asyncio.Task] = set()


def background(coro: Any) -> None:
    """Run a coroutine in the background, keeping a reference to it."""
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


_probes: dict[str, tuple[dict[str, Any], float]] = {}


async def probe(url: str) -> dict[str, Any]:
    """Return the audio format of a stream (cached), {} if unknown.

    Keys: codec, profile, sample_rate, channels, channel_layout, bitrate
    (kbit/s, from icy-br or estimated by ffprobe), icy_name, icy_genre.
    """
    cached = _probes.get(url)
    if cached and time.monotonic() - cached[1] < CODEC_TTL:
        return cached[0]
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-rw_timeout", "15000000", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,profile,sample_rate,channels,channel_layout,bit_rate"
        ":format=bit_rate:format_tags=icy-br,icy-name,icy-genre",
        "-of", "json", url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {}
    try:
        data = json.loads(out or b"{}")
    except ValueError:
        return {}
    streams = data.get("streams") or [{}]
    audio, fmt = streams[0], data.get("format") or {}
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    if not audio.get("codec_name"):
        return {}
    bitrate = _int(str(tags.get("icy-br", "")).split(",")[0])
    if not bitrate and (bps := _int(audio.get("bit_rate")) or _int(fmt.get("bit_rate"))):
        bitrate = round(bps / 1000)
    info = {
        "codec": audio["codec_name"],
        "profile": audio.get("profile"),
        "sample_rate": _int(audio.get("sample_rate")),
        "channels": audio.get("channels"),
        "channel_layout": audio.get("channel_layout"),
        "bitrate": bitrate,
        "icy_name": tags.get("icy-name") or None,
        "icy_genre": tags.get("icy-genre") or None,
    }
    _probes[url] = (info, time.monotonic())
    return info


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def describe(info: dict[str, Any]) -> str:
    """Return a short description of a probed format, e.g. 'HE-AAC 128 kb/s 44.1 kHz stereo'."""
    if not info.get("codec"):
        return ""
    profile = info.get("profile")
    parts = [profile if profile and profile.upper() != "LC" else info["codec"].upper()]
    if info.get("bitrate"):
        parts.append(f"{info['bitrate']} kb/s")
    if info.get("sample_rate"):
        parts.append(f"{info['sample_rate'] / 1000:g} kHz")
    if info.get("channel_layout"):
        parts.append(info["channel_layout"])
    return " ".join(parts)


async def codec_of(url: str) -> str | None:
    """Return the audio codec of a stream, None if unknown."""
    return (await probe(url)).get("codec")


async def output_of(station: dict[str, Any]) -> tuple[bool, tuple[str, str, str, str | None]]:
    """Return (pass through, (muxer, extension, MIME, DLNA profile))."""
    if station.get("transcode") is True:
        return False, MP3
    codec = await codec_of(station["url"])
    if station.get("transcode") is False or (codec in PASSTHROUGH and codec in FORMATS):
        return True, FORMATS.get(codec or "", MP3)
    return False, MP3


def protocol_info(fmt: tuple[str, str, str, str | None]) -> str:
    """Return the DLNA protocolInfo of a live stream in this format."""
    pn = f"DLNA.ORG_PN={fmt[3]};" if fmt[3] else ""
    return f"http-get:*:{fmt[2]}:{pn}{_FLAGS.format(ci=0)}"


# ------------------------------------------------------------------- streams


_MP3_BITRATES = {
    1: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_MP3_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _mp3_frame_len(data: bytes, pos: int) -> int | None:
    """Return the length of the MPEG layer III frame at pos, None if there is none."""
    if pos + 4 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xE0 != 0xE0:
        return None
    version, layer = (data[pos + 1] >> 3) & 3, (data[pos + 1] >> 1) & 3
    bitrate_idx, rate_idx = data[pos + 2] >> 4, (data[pos + 2] >> 2) & 3
    if version == 1 or layer != 1 or bitrate_idx in (0, 15) or rate_idx == 3:
        return None
    bitrate = _MP3_BITRATES[1 if version == 3 else 2][bitrate_idx] * 1000
    rate = _MP3_RATES[version][rate_idx]
    return (144 if version == 3 else 72) * bitrate // rate + ((data[pos + 2] >> 1) & 1)


def frame_start(muxer: str, data: bytes) -> int | None:
    """Return the offset of the first whole frame in data, None if there is none."""
    if muxer == "mp3":
        for pos in range(len(data) - 3):
            size = _mp3_frame_len(data, pos)
            # A real frame is followed by another one (or by the end of the data).
            if size and (pos + size >= len(data) - 3 or _mp3_frame_len(data, pos + size)):
                return pos
        return None
    if muxer == "flac":
        found = [i for i in (data.find(b"\xff\xf8"), data.find(b"\xff\xf9")) if i >= 0]
        return min(found) if found else None
    return 0


def flac_header_len(data: bytes | bytearray) -> int | None:
    """Return the length of the FLAC stream header (fLaC + metadata), None if incomplete."""
    if len(data) < 4:
        return None
    if data[:4] != b"fLaC":
        return 0
    pos = 4
    while pos + 4 <= len(data):
        last, size = data[pos] & 0x80, int.from_bytes(data[pos + 1 : pos + 4], "big")
        pos += 4 + size
        if last:
            return pos if pos <= len(data) else None
    return None


class Listener:
    """The data waiting to be sent to one player."""

    def __init__(self) -> None:
        self.chunks: collections.deque[bytes] = collections.deque()
        self.pending = 0
        self.ready = asyncio.Event()
        self.closed: str | None = None  # why the stream ended

    def push(self, data: bytes) -> None:
        if self.closed:
            return
        self.chunks.append(data)
        self.pending += len(data)
        if self.pending > MAX_PENDING:
            self.close("player not reading")
        self.ready.set()

    def take(self) -> bytes:
        data = b"".join(self.chunks)
        self.chunks.clear()
        self.pending = 0
        return data

    def close(self, reason: str) -> None:
        self.closed = self.closed or reason
        self.ready.set()


class Broadcast:
    """One ffmpeg reading a station, shared by all players listening to it.

    The last BUFFER seconds of output are kept and sent at once to a player
    that joins, so it starts with a full buffer instead of an empty one.
    """

    def __init__(self, key: tuple, station: dict[str, Any], args: list[str], muxer: str, kbps: int | None) -> None:
        self.key, self.station, self.args, self.muxer = key, station, args, muxer
        # Bytes per second of output, to keep BUFFER seconds of audio even when
        # the source sends a burst faster than real time. Unknown: by time.
        self.rate = kbps * 125 if kbps else None
        self.listeners: set[Listener] = set()
        self.buffer: collections.deque[tuple[float, bytes]] = collections.deque()
        self.size = 0
        self.header = b""  # FLAC stream header, sent first to every player
        self.restarts = 0
        self._linger: asyncio.TimerHandle | None = None
        self.task = asyncio.get_running_loop().create_task(self.run())

    @property
    def buffered(self) -> float:
        """Seconds of audio in the buffer."""
        if self.rate:
            return self.size / self.rate
        return time.monotonic() - self.buffer[0][0] if self.buffer else 0.0

    def join(self) -> tuple[Listener, int]:
        """Add a player; return it and the number of buffered bytes it gets at once."""
        if self._linger:
            self._linger.cancel()
            self._linger = None
        listener = Listener()
        data = b"".join(chunk for _, chunk in self.buffer)
        start = frame_start(self.muxer, data) if data else None
        burst = data[start:] if start is not None else b""
        if self.header or burst:
            listener.push(self.header + burst)
        self.listeners.add(listener)
        return listener, len(burst)

    def leave(self, listener: Listener) -> None:
        self.listeners.discard(listener)
        if not self.listeners and not self.task.done():
            # Keep the source open a little, so a player that reconnects (or
            # another one) starts at once with a full buffer.
            self._linger = asyncio.get_running_loop().call_later(LINGER, self._expire)

    def _expire(self) -> None:
        if not self.listeners:
            _LOGGER.info("%s: no players left, closing the source", self.station["name"])
            self.task.cancel()

    def _feed(self, chunk: bytes) -> None:
        now = time.monotonic()
        self.buffer.append((now, chunk))
        self.size += len(chunk)
        while self.buffer and (
            self.size - len(self.buffer[0][1]) >= BUFFER * self.rate if self.rate else now - self.buffer[0][0] > BUFFER
        ):
            self.size -= len(self.buffer.popleft()[1])
        for listener in self.listeners:
            listener.push(chunk)

    async def run(self) -> None:
        """Run ffmpeg, restarting it when the source drops or stalls."""
        name = self.station["name"]
        failures = 0
        try:
            while failures < MAX_FAILURES:
                proc = await asyncio.create_subprocess_exec(
                    *self.args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                assert proc.stdout and proc.stderr
                tail: collections.deque[str] = collections.deque(maxlen=3)
                errors = asyncio.get_running_loop().create_task(self._log_stderr(proc.stderr, tail))
                header = bytearray() if self.muxer == "flac" else None
                sent, reason = 0, ""
                try:
                    while True:
                        try:
                            chunk = await asyncio.wait_for(proc.stdout.read(CHUNK), STALL)
                        except TimeoutError:
                            reason = f"no audio for {STALL:g} s"
                            break
                        if not chunk:
                            break
                        sent += len(chunk)
                        if sent > 2_000_000:
                            failures = 0
                        if header is not None:
                            header += chunk
                            if (size := flac_header_len(header)) is None and len(header) < 1_000_000:
                                continue
                            self.header = bytes(header[: size or 0])
                            for listener in self.listeners:
                                listener.push(self.header)
                            chunk, header = bytes(header[size or 0 :]), None
                            if not chunk:
                                continue
                        self._feed(chunk)
                finally:
                    if proc.returncode is None:
                        proc.kill()
                    await proc.wait()
                    with contextlib.suppress(Exception):
                        await errors
                failures += 1
                self.restarts += 1
                # Don't give a joining player audio from before the gap.
                self.buffer.clear()
                self.size = 0
                _LOGGER.warning(
                    "%s: source ended (%s), restarting (%d)", name, reason or (tail and tail[-1]) or "no error", failures
                )
                await asyncio.sleep(min(2 * (failures - 1), 10))
            _LOGGER.error("%s: giving up after %d restarts", name, MAX_FAILURES)
        finally:
            for listener in self.listeners:
                listener.close("source gone")
            if BROADCASTS.get(self.key) is self:
                del BROADCASTS[self.key]

    async def _log_stderr(self, stream: asyncio.StreamReader, tail: collections.deque[str]) -> None:
        """Log ffmpeg's messages as they come (they show reconnects and decoding errors)."""
        while line := await stream.readline():
            if text := line.decode(errors="replace").strip():
                tail.append(text[-300:])
                _LOGGER.warning("%s: ffmpeg: %s", self.station["name"], text[-300:])


BROADCASTS: dict[tuple, Broadcast] = {}


async def stream(request: web.Request) -> web.StreamResponse:
    """Serve a station, sharing one ffmpeg between the players listening to it."""
    STATIONS.load()
    sid = request.match_info["name"].rpartition(".")[0]
    station = STATIONS.stations.get(sid)
    if not station:
        raise web.HTTPNotFound
    _LOGGER.debug("%s %s from %s: %s", request.method, request.path, request.remote, dict(request.headers))
    copy, fmt = await output_of(station)
    headers = {
        "Content-Type": fmt[2],
        "transferMode.dlna.org": "Streaming",
        "contentFeatures.dlna.org": protocol_info(fmt).split(":", 3)[3],
        "Cache-Control": "no-cache",
    }
    if request.method == "HEAD":
        return web.Response(headers=headers)
    source = await probe(station["url"])
    codec = source.get("codec")
    _LOGGER.info(
        "%s: playing to %s (%s)",
        station["name"], request.remote, f"{codec}, as is" if copy else f"{codec} → MP3 {BITRATE}",
    )  # fmt: skip
    listener = {
        "station": station["name"],
        "id": sid,
        "url": station["url"],
        "source": {**source, "summary": describe(source)},
        "transcoded": not copy,
        "output": {"codec": fmt[1], "mime": fmt[2], "bitrate": None if copy else _kbps(BITRATE)},
        "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    remote = request.remote or "?"
    LISTENERS[remote] = listener
    args = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "10", "-rw_timeout", str(int(STALL * 1_000_000)),
        "-i", station["url"], "-vn", "-map", "0:a:0", "-map_metadata", "-1",
        *(["-c:a", "copy"] if copy else ["-c:a", "libmp3lame", "-b:a", BITRATE]),
        # A plain frame stream: no ID3 tag, no Xing header (wrong for live).
        *(["-id3v2_version", "0", "-write_xing", "0"] if fmt[0] == "mp3" else []),
        "-f", fmt[0], "pipe:1",
    ]  # fmt: skip
    key = (sid, tuple(args))
    if not (broadcast := BROADCASTS.get(key)):
        kbps = source.get("bitrate") if copy else _kbps(BITRATE)
        broadcast = BROADCASTS[key] = Broadcast(key, station, args, fmt[0], kbps)
    player, burst = broadcast.join()
    listener["buffer_bytes"] = burst
    response = web.StreamResponse(headers=headers)
    started, sent, reason = time.monotonic(), 0, "source gone"
    try:
        await response.prepare(request)
        while True:
            await player.ready.wait()
            player.ready.clear()
            if player.closed and player.closed != "source gone":
                reason = player.closed
                break
            if data := player.take():
                await asyncio.wait_for(response.write(data), WRITE_TIMEOUT)
                sent += len(data)
            elif player.closed:
                break
    except (ConnectionError, TimeoutError) as err:
        reason = "stopped listening" if isinstance(err, ConnectionError) else "write timed out"
    finally:
        broadcast.leave(player)
        _LOGGER.info(
            "%s: %s %s after %d s, %.1f MB (started with %d kB buffered)",
            station["name"], remote, reason, time.monotonic() - started, sent / 1e6, burst // 1000,
        )  # fmt: skip
        # A newer request from the same player may have replaced this one.
        if LISTENERS.get(remote) is listener:
            del LISTENERS[remote]
    return response


def _kbps(value: str) -> int | None:
    """Return an ffmpeg bitrate like '256k' in kbit/s."""
    value = value.strip().lower()
    if value.endswith("k"):
        return _int(value[:-1])
    return round(n / 1000) if (n := _int(value)) else None


async def status(_request: web.Request) -> web.Response:
    """Return what is being played to whom, keyed by the player's IP."""
    streams = [
        {"station": b.station["name"], "id": b.key[0], "players": len(b.listeners),
         "buffered_seconds": round(b.buffered, 1), "restarts": b.restarts}
        for b in BROADCASTS.values()
    ]  # fmt: skip
    return web.json_response(
        {"server": STATIONS.name, "players": LISTENERS, "streams": streams},
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


# ---------------------------------------------------------------------- UPnP


class Server:
    """Device description, ContentDirectory and ConnectionManager."""

    def __init__(self, ip: str) -> None:
        self.ip = ip
        self.base = f"http://{ip}:{PORT}"
        name = STATIONS.name
        self.udn = "uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"dlna-radio:{name}"))
        self.session: aiohttp.ClientSession | None = None

    def description(self, _request: web.Request) -> web.Response:
        services = "".join(
            f"<service><serviceType>{st}</serviceType><serviceId>urn:upnp-org:serviceId:{sid}</serviceId>"
            f"<SCPDURL>/{key}.xml</SCPDURL><controlURL>/ctl/{key}</controlURL>"
            f"<eventSubURL>/evt/{key}</eventSubURL></service>"
            for st, sid, key in ((CDS, "ContentDirectory", "cds"), (CMS, "ConnectionManager", "cms"))
        )
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">'
            "<specVersion><major>1</major><minor>0</minor></specVersion><device>"
            f"<deviceType>{DEVICE_TYPE}</deviceType><dlna:X_DLNADOC>DMS-1.50</dlna:X_DLNADOC>"
            f"<friendlyName>{escape(STATIONS.name)}</friendlyName>"
            "<manufacturer>dlna-radio</manufacturer><modelName>dlna-radio</modelName>"
            "<modelNumber>1</modelNumber><modelDescription>Internet radio as a DLNA server</modelDescription>"
            f"<UDN>{self.udn}</UDN><presentationURL>{self.base}/</presentationURL>"
            f"<serviceList>{services}</serviceList></device></root>"
        )
        return web.Response(text=xml, content_type="text/xml", charset="utf-8")

    @staticmethod
    def scpd(request: web.Request) -> web.Response:
        key = request.match_info["svc"]
        if key not in SCPD:
            raise web.HTTPNotFound
        return web.Response(text=SCPD[key], content_type="text/xml", charset="utf-8")

    async def control(self, request: web.Request) -> web.Response:
        svc = request.match_info["svc"]
        action = request.headers.get("SOAPACTION", "").strip('"').rpartition("#")[2]
        args: dict[str, str] = {}
        with contextlib.suppress(ET.ParseError):
            root = ET.fromstring(await request.read())
            for el in root.iter():
                if el.tag.rpartition("}")[2] == action:
                    args = {c.tag.rpartition("}")[2]: (c.text or "") for c in el}
        STATIONS.load()
        _LOGGER.debug("%s %s %s from %s", svc, action, args, request.remote)
        service = CDS if svc == "cds" else CMS
        if svc == "cds" and action == "Browse":
            out = await self.browse(args)
        elif svc == "cds" and action == "GetSystemUpdateID":
            out = {"Id": str(STATIONS.update_id)}
        elif svc == "cds" and action == "GetSearchCapabilities":
            out = {"SearchCaps": ""}
        elif svc == "cds" and action == "GetSortCapabilities":
            out = {"SortCaps": ""}
        elif svc == "cms" and action == "GetProtocolInfo":
            out = {"Source": SOURCE_PROTOCOLS, "Sink": ""}
        elif svc == "cms" and action == "GetCurrentConnectionIDs":
            out = {"ConnectionIDs": "0"}
        elif svc == "cms" and action == "GetCurrentConnectionInfo":
            out = {
                "RcsID": "-1", "AVTransportID": "-1", "ProtocolInfo": "", "PeerConnectionManager": "",
                "PeerConnectionID": "-1", "Direction": "Output", "Status": "OK",
            }  # fmt: skip
        else:
            return soap_fault(401, "Invalid Action")
        body = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in out.items())
        return soap(f'<u:{action}Response xmlns:u="{service}">{body}</u:{action}Response>')

    async def browse(self, args: dict[str, str]) -> dict[str, str]:
        object_id = args.get("ObjectID", "0")
        flag = args.get("BrowseFlag", "BrowseDirectChildren")
        start = int(args.get("StartingIndex") or 0)
        count = int(args.get("RequestedCount") or 0)
        stations = STATIONS.stations
        # Stations live in one folder under the root: MusicCast favourites
        # remember a folder and a position, and don't work for root items.
        if flag == "BrowseMetadata":
            if object_id in ("0", FOLDER):
                entries = [self._container(object_id)]
            elif object_id in stations:
                entries = [await self._item(object_id, stations[object_id])]
            else:
                entries = []
            total = len(entries)
        elif object_id == "0":
            total = 1
            entries = [self._container(FOLDER)] if start == 0 else []
        else:
            sids = list(stations) if object_id == FOLDER else []
            total = len(sids)
            page = sids[start : start + count] if count else sids[start:]
            entries = list(await asyncio.gather(*(self._item(sid, stations[sid]) for sid in page)))
        didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/">' + "".join(entries) + "</DIDL-Lite>"
        )
        return {
            "Result": didl,
            "NumberReturned": str(len(entries)),
            "TotalMatches": str(total),
            "UpdateID": str(STATIONS.update_id),
        }

    @staticmethod
    def _container(object_id: str) -> str:
        if object_id == "0":
            parent, count, title = "-1", 1, STATIONS.name
        else:
            parent, count, title = "0", len(STATIONS.stations), FOLDER_TITLE
        return (
            f'<container id="{object_id}" parentID="{parent}" restricted="1" searchable="0" '
            f'childCount="{count}"><dc:title>{escape(title)}</dc:title>'
            "<upnp:class>object.container.storageFolder</upnp:class></container>"
        )

    async def _item(self, sid: str, station: dict[str, Any]) -> str:
        _, fmt = await output_of(station)
        art = (
            f'<upnp:albumArtURI dlna:profileID="JPEG_TN">{escape(station["logo"])}</upnp:albumArtURI>' if station["logo"] else ""
        )
        return (
            f'<item id={quoteattr(sid)} parentID="{FOLDER}" restricted="1">'
            f"<dc:title>{escape(station['name'])}</dc:title>"
            "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
            f"<upnp:album>{escape(STATIONS.name)}</upnp:album>{art}"
            f'<res protocolInfo="{protocol_info(fmt)}">{self.base}/stream/{sid}.{fmt[1]}</res></item>'
        )

    async def subscribe(self, request: web.Request) -> web.Response:
        """Accept event subscriptions and send the initial event."""
        timeout = {"TIMEOUT": f"Second-{MAX_AGE}"}
        if request.method == "UNSUBSCRIBE":
            return web.Response()
        if sid := request.headers.get("SID"):  # renewal
            return web.Response(headers={"SID": sid, **timeout, "SERVER": SERVER})
        callback = request.headers.get("CALLBACK", "").strip("<>").split("><")[0]
        sid = f"uuid:{uuid.uuid4()}"
        if callback and request.match_info["svc"] == "cds":
            background(self._notify(callback, sid))
        return web.Response(headers={"SID": sid, **timeout, "SERVER": SERVER})

    async def _notify(self, callback: str, sid: str) -> None:
        await asyncio.sleep(0.5)
        body = (
            '<?xml version="1.0"?><e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
            f"<e:property><SystemUpdateID>{STATIONS.update_id}</SystemUpdateID></e:property>"
            "<e:property><ContainerUpdateIDs></ContainerUpdateIDs></e:property></e:propertyset>"
        )
        assert self.session
        with contextlib.suppress(aiohttp.ClientError, TimeoutError):
            await self.session.request(
                "NOTIFY",
                callback,
                data=body.encode(),
                headers={"Content-Type": 'text/xml; charset="utf-8"', "NT": "upnp:event",
                         "NTS": "upnp:propchange", "SID": sid, "SEQ": "0"},
                timeout=aiohttp.ClientTimeout(total=5),
            )  # fmt: skip

    @staticmethod
    async def index(_request: web.Request) -> web.Response:
        """A page to list, add and remove stations."""
        STATIONS.load()
        rows = []
        for sid, st in STATIONS.stations.items():
            copy, fmt = await output_of(st)
            source = describe(await probe(st["url"])) or "?"
            how = f"{source}, bez zmian" if copy else f"{source} → MP3 {BITRATE}"
            rows.append(
                f"<tr><td>{escape(st['name'])}</td><td><code>{escape(st['url'])}</code></td>"
                f"<td>{escape(how)}</td><td><a href='/stream/{sid}.{fmt[1]}'>odtwórz</a></td>"
                "<td><form method=post onsubmit=\"return confirm('Usunąć?')\">"
                f"<input type=hidden name=action value=delete><input type=hidden name=id value={quoteattr(sid)}>"
                "<button>usuń</button></form></td></tr>"
            )
        page = f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{escape(STATIONS.name)}</title>
<style>
body{{font:15px system-ui,sans-serif;margin:16px;max-width:1000px;color:#222;background:#fff}}
table{{border-collapse:collapse;width:100%}}td,th{{padding:6px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}}
code{{word-break:break-all;font-size:12px}}input[type=text],input[type=url]{{width:100%;box-sizing:border-box;padding:6px}}
label{{display:block;margin:8px 0}}button{{padding:6px 12px}}
@media (prefers-color-scheme:dark){{body{{background:#121212;color:#ddd}}td,th{{border-color:#333}}a{{color:#8ab4f8}}}}
</style>
<h1>{escape(STATIONS.name)}</h1>
<p>Serwer DLNA: stacje są widoczne na głośnikach (wejście Server). Strumienie, których
odtwarzacze nie obsługują ({escape(", ".join(sorted(PASSTHROUGH)))} idą bez zmian),
są przerabiane na MP3 {BITRATE}.</p>
<table><tr><th>Nazwa</th><th>Adres</th><th>Format</th><th></th><th></th></tr>{"".join(rows)}</table>
<h2>Dodaj strumień</h2>
<form method=post><input type=hidden name=action value=add>
<label>Nazwa <input type=text name=name required></label>
<label>Adres strumienia <input type=url name=url required></label>
<label>Logo (opcjonalnie) <input type=url name=logo></label>
<label>Transkodowanie <select name=transcode><option value="">automatycznie</option>
<option value="true">zawsze do MP3</option><option value="false">nigdy</option></select></label>
<button>Dodaj</button></form>"""
        return web.Response(text=page, content_type="text/html")

    @staticmethod
    async def edit(request: web.Request) -> web.Response:
        """Add or remove a station from the web page."""
        form = await request.post()
        STATIONS.load()
        action = form.get("action")
        if action == "add" and form.get("name") and form.get("url"):
            name, url = str(form["name"]).strip(), str(form["url"]).strip()
            transcode = {"true": True, "false": False}.get(str(form.get("transcode", "")))
            sid = station_id(name)
            STATIONS.stations[sid] = {
                "name": name, "url": url, "logo": str(form.get("logo") or "").strip(),
                "transcode": transcode, "id": "",
            }  # fmt: skip
            _LOGGER.info("Added station %s", name)
            background(codec_of(url))
        elif action == "delete" and str(form.get("id")) in STATIONS.stations:
            _LOGGER.info("Removed station %s", STATIONS.stations.pop(str(form["id"]))["name"])
        else:
            raise web.HTTPBadRequest
        STATIONS.save()
        raise web.HTTPSeeOther("/")


def soap(body: str) -> web.Response:
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<s:Body>{body}</s:Body></s:Envelope>"
    )
    return web.Response(text=xml, content_type="text/xml", charset="utf-8", headers={"EXT": "", "SERVER": SERVER})


def soap_fault(code: int, text: str) -> web.Response:
    response = soap(
        "<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring><detail>"
        f'<UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>{code}</errorCode>'
        f"<errorDescription>{text}</errorDescription></UPnPError></detail></s:Fault>"
    )
    response.set_status(500)
    return response


def _scpd(actions: dict[str, list[tuple[str, str, str]]], variables: list[tuple[str, str, bool]]) -> str:
    acts = "".join(
        f"<action><name>{name}</name><argumentList>"
        + "".join(
            f"<argument><name>{a}</name><direction>{d}</direction><relatedStateVariable>{v}</relatedStateVariable></argument>"
            for a, d, v in args
        )
        + "</argumentList></action>"
        for name, args in actions.items()
    )
    vars_ = "".join(
        f'<stateVariable sendEvents="{"yes" if ev else "no"}"><name>{n}</name><dataType>{t}</dataType></stateVariable>'
        for n, t, ev in variables
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?><scpd xmlns="urn:schemas-upnp-org:service-1-0">'
        "<specVersion><major>1</major><minor>0</minor></specVersion>"
        f"<actionList>{acts}</actionList><serviceStateTable>{vars_}</serviceStateTable></scpd>"
    )


SCPD = {
    "cds": _scpd(
        {
            "Browse": [
                ("ObjectID", "in", "A_ARG_TYPE_ObjectID"),
                ("BrowseFlag", "in", "A_ARG_TYPE_BrowseFlag"),
                ("Filter", "in", "A_ARG_TYPE_Filter"),
                ("StartingIndex", "in", "A_ARG_TYPE_Index"),
                ("RequestedCount", "in", "A_ARG_TYPE_Count"),
                ("SortCriteria", "in", "A_ARG_TYPE_SortCriteria"),
                ("Result", "out", "A_ARG_TYPE_Result"),
                ("NumberReturned", "out", "A_ARG_TYPE_Count"),
                ("TotalMatches", "out", "A_ARG_TYPE_Count"),
                ("UpdateID", "out", "A_ARG_TYPE_UpdateID"),
            ],
            "GetSearchCapabilities": [("SearchCaps", "out", "SearchCapabilities")],
            "GetSortCapabilities": [("SortCaps", "out", "SortCapabilities")],
            "GetSystemUpdateID": [("Id", "out", "SystemUpdateID")],
        },
        [
            ("A_ARG_TYPE_ObjectID", "string", False),
            ("A_ARG_TYPE_BrowseFlag", "string", False),
            ("A_ARG_TYPE_Filter", "string", False),
            ("A_ARG_TYPE_Index", "ui4", False),
            ("A_ARG_TYPE_Count", "ui4", False),
            ("A_ARG_TYPE_SortCriteria", "string", False),
            ("A_ARG_TYPE_Result", "string", False),
            ("A_ARG_TYPE_UpdateID", "ui4", False),
            ("SearchCapabilities", "string", False),
            ("SortCapabilities", "string", False),
            ("SystemUpdateID", "ui4", True),
            ("ContainerUpdateIDs", "string", True),
        ],
    ),
    "cms": _scpd(
        {
            "GetProtocolInfo": [("Source", "out", "SourceProtocolInfo"), ("Sink", "out", "SinkProtocolInfo")],
            "GetCurrentConnectionIDs": [("ConnectionIDs", "out", "CurrentConnectionIDs")],
            "GetCurrentConnectionInfo": [
                ("ConnectionID", "in", "A_ARG_TYPE_ConnectionID"),
                ("RcsID", "out", "A_ARG_TYPE_RcsID"),
                ("AVTransportID", "out", "A_ARG_TYPE_AVTransportID"),
                ("ProtocolInfo", "out", "A_ARG_TYPE_ProtocolInfo"),
                ("PeerConnectionManager", "out", "A_ARG_TYPE_ConnectionManager"),
                ("PeerConnectionID", "out", "A_ARG_TYPE_ConnectionID"),
                ("Direction", "out", "A_ARG_TYPE_Direction"),
                ("Status", "out", "A_ARG_TYPE_ConnectionStatus"),
            ],
        },
        [
            ("SourceProtocolInfo", "string", True),
            ("SinkProtocolInfo", "string", True),
            ("CurrentConnectionIDs", "string", True),
            ("A_ARG_TYPE_ConnectionID", "i4", False),
            ("A_ARG_TYPE_RcsID", "i4", False),
            ("A_ARG_TYPE_AVTransportID", "i4", False),
            ("A_ARG_TYPE_ProtocolInfo", "string", False),
            ("A_ARG_TYPE_ConnectionManager", "string", False),
            ("A_ARG_TYPE_Direction", "string", False),
            ("A_ARG_TYPE_ConnectionStatus", "string", False),
        ],
    ),
}


# ---------------------------------------------------------------------- SSDP


class SSDP(asyncio.DatagramProtocol):
    """Answer M-SEARCH and announce the server."""

    def __init__(self, server: Server) -> None:
        self.server = server
        self.location = f"{server.base}/description.xml"
        udn = server.udn
        self.targets = {
            "upnp:rootdevice": f"{udn}::upnp:rootdevice",
            udn: udn,
            DEVICE_TYPE: f"{udn}::{DEVICE_TYPE}",
            CDS: f"{udn}::{CDS}",
            CMS: f"{udn}::{CMS}",
        }
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data.startswith(b"M-SEARCH"):
            return
        headers = {}
        for line in data.decode(errors="replace").split("\r\n")[1:]:
            key, _, value = line.partition(":")
            headers[key.strip().upper()] = value.strip()
        st = headers.get("ST", "")
        if st == "ssdp:all":
            targets = list(self.targets.items())
        elif st in self.targets:
            targets = [(st, self.targets[st])]
        else:
            return
        try:
            mx = max(0.0, min(float(headers.get("MX", "1")), 3.0))
        except ValueError:
            mx = 1.0
        _LOGGER.debug("M-SEARCH %s from %s", st, addr[0])
        asyncio.get_running_loop().call_later(random.uniform(0, mx * 0.8), self._reply, targets, addr)

    def _reply(self, targets: list[tuple[str, str]], addr: tuple[str, int]) -> None:
        for st, usn in targets:
            msg = (
                "HTTP/1.1 200 OK\r\n"
                f"CACHE-CONTROL: max-age={MAX_AGE}\r\n"
                f"DATE: {formatdate(usegmt=True)}\r\n"
                "EXT:\r\n"
                f"LOCATION: {self.location}\r\n"
                f"SERVER: {SERVER}\r\n"
                f"ST: {st}\r\n"
                f"USN: {usn}\r\n\r\n"
            )
            if self.transport:
                self.transport.sendto(msg.encode(), addr)

    def notify(self, nts: str) -> None:
        if not self.transport:
            return
        for nt, usn in self.targets.items():
            msg = (
                "NOTIFY * HTTP/1.1\r\n"
                f"HOST: {SSDP_GROUP}:{SSDP_PORT}\r\n"
                f"CACHE-CONTROL: max-age={MAX_AGE}\r\n"
                f"LOCATION: {self.location}\r\n"
                f"NT: {nt}\r\n"
                f"NTS: {nts}\r\n"
                f"SERVER: {SERVER}\r\n"
                f"USN: {usn}\r\n\r\n"
            )
            self.transport.sendto(msg.encode(), (SSDP_GROUP, SSDP_PORT))


def ssdp_socket(ip: str) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    with contextlib.suppress(AttributeError, OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("", SSDP_PORT))
    sock.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_ADD_MEMBERSHIP,
        struct.pack("4s4s", socket.inet_aton(SSDP_GROUP), socket.inet_aton(ip)),
    )
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
    sock.setblocking(False)
    return sock


# ---------------------------------------------------------------------- main


async def main() -> None:
    logging.basicConfig(
        level=logging.DEBUG if os.environ.get("DLNA_RADIO_DEBUG") == "1" else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    STATIONS.load()
    ip = local_ip()
    server = Server(ip)
    server.session = aiohttp.ClientSession()

    app = web.Application()
    app.router.add_get("/", server.index)
    app.router.add_get("/status.json", status)
    app.router.add_get("/description.xml", server.description)
    app.router.add_get("/{svc}.xml", server.scpd)
    app.router.add_post("/ctl/{svc}", server.control)
    app.router.add_route("SUBSCRIBE", "/evt/{svc}", server.subscribe)
    app.router.add_route("UNSUBSCRIBE", "/evt/{svc}", server.subscribe)
    app.router.add_post("/", server.edit)
    app.router.add_route("GET", "/stream/{name}", stream)
    app.router.add_route("HEAD", "/stream/{name}", stream)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    loop = asyncio.get_running_loop()
    transport, ssdp = await loop.create_datagram_endpoint(lambda: SSDP(server), sock=ssdp_socket(ip))
    _LOGGER.info("%s (%s) at %s/description.xml", STATIONS.name, server.udn, server.base)

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    # Probe the codecs in the background, so the first play starts quickly.
    for station in list(STATIONS.stations.values()):
        background(codec_of(station["url"]))
    while not stop.is_set():
        ssdp.notify("ssdp:alive")
        await asyncio.sleep(0.3)
        ssdp.notify("ssdp:alive")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), MAX_AGE / 3)
    ssdp.notify("ssdp:byebye")
    transport.close()
    await runner.cleanup()
    await server.session.close()


if __name__ == "__main__":
    asyncio.run(main())
