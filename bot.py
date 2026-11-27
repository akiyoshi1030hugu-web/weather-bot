"""気象情報Discord Bot:一次情報源(気象庁など)の新着を検知して、種類ごとのチャンネルへデータを送る。

解説や予想の練習の機能は持たず、データ(図・観測値)をそのまま届けることに徹する。
"""
import asyncio
import hashlib
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import aiohttp
import discord
import numpy as np
import pymupdf
from discord import app_commands
from discord.ext import tasks

import amedas_map
import extra_sources
import panels
import past
import ssi
from charts import ensure_font
import himawari_hsd as hsd
import typhoon as tcmod
import windprofiler as wpr
from archive import ARCHIVE_CHANNEL, TYPHOON_CHANNEL, Events
from images import IMAGE_PRODUCTS, JAPAN, MASK, ImageProduct, TileComposer, draw_grid, parse_utc, pick_latest
from mode import Mode, ModeWatcher
from sources import CHANNEL_LAYOUT, CHANNEL_RENAMES, PDF_SOURCES, USER_AGENT, WEATHER_MAPS, AsasSource, PdfSource

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("weather-bot")

JST = timezone(timedelta(hours=9))
TOKEN = os.environ.get("DISCORD_TOKEN", "")
GUILD_ID = int(os.environ.get("GUILD_ID", "0"))
POLL_MINUTES = int(os.getenv("POLL_MINUTES", "10"))
POST_ON_FIRST_RUN = os.getenv("POST_ON_FIRST_RUN", "0") == "1"
HISTORY_LIMIT = 30  # 再送防止のために確認する最近の投稿数
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
STATE_PATH = DATA_DIR / "state.json"
RENDER_ZOOM = float(os.getenv("RENDER_ZOOM", "2.0"))  # PDF→画像の拡大率(2.0で約144dpi、3.0で約216dpi)
MAX_FILE_BYTES = 9 * 1024 * 1024  # Discordの添付上限(10MB)より少し小さく
MAX_FILES_PER_MESSAGE = 10        # Discordの1メッセージあたりの添付数上限
WPR_CHANNEL = "ウィンドプロファイラ"


# ---------- 状態の保存(どこまで投稿したか) ----------
def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# 10月の版までにあった種類(これ以外の記録は、新しい版で増えた種類)
OLD_KEYS_PREFIX = ("kaisetsu_", "season_", "aupq35_", "aupq78_", "aupa20_", "aupa25_", "axfe578_", "fxfe",
                   "fxjp854_", "asas", "fsas24", "fsas48", "himawari_ir", "himawari_wv", "radar", "rasrf", "amedas")
STATE_VERSION = 3


def migrate_state(state: dict) -> None:
    """新しい版で増えた種類のうち、起動直後の巡回で「記録だけ」されて、まだ投稿していないものを覚える。"""
    if state.get("version", 0) >= STATE_VERSION:
        return
    skip = {"events", "tc", "case_history", "record_only", "version"}
    pending = set(state.get("record_only", []))
    for key in list(state):
        if key in skip or ":" in key or key.endswith(("_checked", "_retry")):
            continue
        if key in ("asas_far", "amedas_map") or not key.startswith(OLD_KEYS_PREFIX):
            pending.add(key)
    state["record_only"] = sorted(pending)
    state["version"] = STATE_VERSION


# ---------- PDF → PNG ----------
def render_pdf(pdf: bytes, pages: int, zoom: float = RENDER_ZOOM) -> list[bytes]:
    """pages=0 なら全ページを画像化する。128色パレットPNGにして送信量を削減する。"""
    from PIL import Image
    images = []
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        count = doc.page_count if pages <= 0 else min(pages, doc.page_count)
        for i in range(count):
            z = zoom
            while True:
                pix = doc[i].get_pixmap(matrix=pymupdf.Matrix(z, z))
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                q = img.quantize(colors=128, method=Image.Quantize.FASTOCTREE)
                buf = io.BytesIO()
                q.save(buf, "PNG", optimize=True)
                png = buf.getvalue()
                if len(png) <= MAX_FILE_BYTES or z <= 0.8:
                    break
                z *= 0.75
            images.append(png)
    return images


def make_batches(items: list[tuple[str, bytes]]) -> list[list[tuple[str, bytes]]]:
    """添付を「10個以内・合計9MB以内」のまとまりに分ける。"""
    batches, current, size = [], [], 0
    for name, data in items:
        if current and (len(current) >= MAX_FILES_PER_MESSAGE or size + len(data) > MAX_FILE_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append((name, data))
        size += len(data)
    if current:
        batches.append(current)
    return batches


def latest_file(files: list[str]) -> str:
    """ファイル名に含まれる日時(12〜14桁の数字)が最も新しいものを選ぶ。"""
    def stamp(name: str) -> str:
        found = re.findall(r"\d{12,14}", name)
        return max(found) if found else ""
    best = max(files, key=stamp)
    return best if stamp(best) else files[-1]


def to_jst_text(http_date: str | None) -> str:
    if not http_date:
        return "不明"
    return parsedate_to_datetime(http_date).astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def now_jst_text() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")


def time_text(t: datetime) -> str:
    return f"{t.astimezone(JST):%Y-%m-%d %H:%M} JST({t.astimezone(timezone.utc):%H:%M} UTC)"


# ---------- Bot本体 ----------
class WeatherBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.state = load_state()
        self.fresh = not self.state          # 初めて起動した(記録が何も無い)
        migrate_state(self.state)
        self.session: aiohttp.ClientSession | None = None
        self.lock = asyncio.Lock()
        self.fetch_all_mode = False   # /fetch_all の間は、初めて扱う図も投稿する
        self.events = Events(self.state)
        self.tc_info: dict[str, dict] = {}          # 台風ごとの最新の情報(進路図用)
        self._json_cache: dict[str, object] = {}    # 1回の巡回内で同じJSONを重複取得しないためのキャッシュ

    async def setup_hook(self) -> None:
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": USER_AGENT},
            timeout=aiohttp.ClientTimeout(total=90),
        )
        self.composer = TileComposer(self.session)
        self.mode = ModeWatcher(self.session)
        self.profiler = wpr.WindProfiler(self.session)
        self.typhoons = tcmod.TyphoonSource(self.session)
        self.amedas_map = amedas_map.AmedasMap(self.session)
        for i in range(len(past.CATEGORIES)):          # 過去データの選択画面(再起動後も押せるように)
            self.add_view(past.CategoryView(self, i))
        self.add_view(past.CaseView(self))
        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        try:
            await self.tree.sync(guild=guild)
        except discord.Forbidden:
            log.error(
                "スラッシュコマンドを登録できません(403 Missing Access)。"
                "GUILD_ID=%s が正しいサーバーIDか、Botが 'bot' と 'applications.commands' "
                "の両方のスコープで招待されているか確認してください。", GUILD_ID)
        self.poll.start()

    async def close(self) -> None:
        if self.session:
            await self.session.close()
        await super().close()

    def find_channel(self, name: str) -> discord.TextChannel | None:
        guild = self.get_guild(GUILD_ID)
        return discord.utils.get(guild.text_channels, name=name) if guild else None

    async def get_bytes(self, url: str) -> bytes:
        async with self.session.get(url) as r:
            r.raise_for_status()
            return await r.read()

    async def get_json_cached(self, url: str):
        if url not in self._json_cache:
            async with self.session.get(url) as r:
                r.raise_for_status()
                self._json_cache[url] = await r.json(content_type=None)
        return self._json_cache[url]

    async def fingerprint(self, url: str) -> tuple[str, str | None]:
        """ファイルが更新されたか判定するための値。HEADだけで済ませて負荷を減らす。"""
        async with self.session.head(url, allow_redirects=True) as r:
            r.raise_for_status()
            etag, lm = r.headers.get("ETag"), r.headers.get("Last-Modified")
        if etag or lm:
            return f"{etag}|{lm}", lm
        return hashlib.sha256(await self.get_bytes(url)).hexdigest(), None

    async def font(self):
        return await ensure_font(self.session)

    async def thread_of(self, thread_id: int):
        try:
            return self.get_channel(thread_id) or await self.fetch_channel(thread_id)
        except discord.HTTPException:
            return None

    # ----- 巡回 -----
    @tasks.loop(minutes=POLL_MINUTES)
    async def poll(self) -> None:
        await self.check_all()

    @poll.before_loop
    async def before_poll(self) -> None:
        await self.wait_until_ready()

    async def check_all(self) -> list[str]:
        async with self.lock:
            self._json_cache.clear()
            results = []
            for src in PDF_SOURCES:
                results.append(await self.safe(src.title + f"({src.note.splitlines()[-1]})", self.check_pdf(src)))
                await asyncio.sleep(2)  # 連続アクセスを避ける
            for wm in WEATHER_MAPS:
                results.append(await self.safe(wm.title, self.check_weather_map(wm)))
            results.append(await self.safe("投稿間隔の自動判定", self.update_mode()))
            results.append(await self.safe("台風", self.check_typhoons()))
            for product in IMAGE_PRODUCTS:
                results.append(await self.safe(product.title, self.check_image(product)))
                await asyncio.sleep(2)
            results.append(await self.safe("ひまわり B07・差分画像", self.check_hsd()))
            results.append(await self.safe("ウィンドプロファイラ", self.check_windprofiler()))
            results.append(await self.safe("アメダス天気図", self.check_amedas_map()))
            results.append(await self.safe("SSI分布", self.check_ssi()))
            results.append(await self.safe("月平均天気図", self.check_monthly()))
            results.append(await self.safe("沿岸波浪実況図", self.check_wave()))
            save_state(self.state)
            return results

    async def safe(self, label: str, coro) -> str:
        try:
            return f"{label}: {await coro}"
        except Exception as e:  # 1つ失敗しても他は続ける
            log.exception("取得失敗: %s", label)
            return f"{label}: ⚠️ エラー ({e})"

    @staticmethod
    def marker(key: str, value: str) -> str:
        """投稿を識別する印。添付ファイル名の先頭に付ける。"""
        return f"{key}-{hashlib.sha1(value.encode()).hexdigest()[:10]}"

    async def already_posted(self, channel, key: str, value: str) -> bool:
        """チャンネルの最近の投稿に、同じ内容(同じ印の添付)があるか。"""
        mark = self.marker(key, value)
        async for message in channel.history(limit=HISTORY_LIMIT):
            if message.author.id != self.user.id:
                continue
            if any(a.filename.startswith(mark) for a in message.attachments):
                return True
        return False

    async def skip_if_posted(self, channel, key: str, value: str) -> str | None:
        """すでに投稿済みなら記録して理由を返す。未投稿ならNone。"""
        if await self.already_posted(channel, key, value):
            self.state[key] = value
            return "投稿済み(チャンネルで確認したので再送しません)"
        return None

    async def archive_post(self, message, label: str) -> None:
        """記録中の事例(台風・大雨など)のスレッドに、投稿へのリンクを追加する。"""
        if message is None:
            return
        for ev in self.events.targets(getattr(message.channel, "name", "")):
            thread = await self.thread_of(ev["thread_id"])
            if thread is None:
                continue
            try:
                await thread
