"""Copyright (C) 2021-2026 Katelynn Cadwallader.

This file is part of Kuma Kuma Bear, a Discord Bot.

Kuma Kuma Bear is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 3, or (at your option)
any later version.

Kuma Kuma Bear is distributed in the hope that it will be useful, but WITHOUT
ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public
License for more details.

You should have received a copy of the GNU General Public License
along with Kuma Kuma Bear; see the file COPYING.  If not, write to the Free
Software Foundation, 51 Franklin Street - Fifth Floor, Boston, MA
02110-1301, USA.

"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from configparser import ConfigParser
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Optional, TypedDict, Union, Unpack

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pixivapi import ContentType, Pixiv, PixivAPIError

from utils import KumaCog as Cog, KumaContainer, KumaLayoutView, PanelAccess

if TYPE_CHECKING:
    from collections.abc import Sequence
    from sqlite3 import Row

    from pixivapi._types import Illust, IllustsResponse, UserDetailResponse

    from kuma_kuma import Kuma_Kuma
    from utils import ContainerParams, KumaContext as Context
    from utils.ui import V

LOGGER: logging.Logger = logging.getLogger(__name__)

PIXIV_BASE_URL: str = "https://www.pixiv.net"
# Matches the artist ID in a profile URL, with or without a language segment. eg. `pixiv.net/en/users/11`
ARTIST_URL_REGEX: re.Pattern[str] = re.compile(r"pixiv\.net/(?:[a-z]{2}/)?users/(?P<USER_ID>\d+)")
# How many pages of a multi-page work we attach to a post, the rest get a count.
POST_PAGE_LIMIT: int = 4
# Discord allows 10 attachments per message, and `pixiv latest` attaches one page per work.
LATEST_LIMIT: int = 10
# Some works carry dozens of tags, so we only show the first few.
TAG_LIMIT: int = 10
# A `TextDisplay` stops rendering around 50 lines, passed to `from_content` as `max_lines`.
PAGE_LINE_LIMIT: int = 20
# discord.py's typing for a hybrid group leaves out `invoke_without_command`, so we pass it through a dict.
# Without it the group's own callback runs before every subcommand.
GROUP_KWARGS: dict[str, Any] = {"invoke_without_command": True}

PIXIV_WEBHOOK_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS pixiv_webhook (
    id INTEGER PRIMARY KEY NOT NULL,
    name TEXT COLLATE NOCASE NOT NULL UNIQUE,
    url TEXT NOT NULL UNIQUE,
    channel_id INTEGER NOT NULL,
    nsfw INTEGER NOT NULL DEFAULT 0
)"""

PIXIV_ARTIST_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS pixiv_artist (
    id INTEGER PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL UNIQUE,
    name TEXT NOT NULL,
    illust_webhook_id INTEGER,
    manga_webhook_id INTEGER,
    last_illust_id INTEGER,
    last_manga_id INTEGER,
    added_by INTEGER,
    added_at REAL NOT NULL,
    FOREIGN KEY (illust_webhook_id) REFERENCES pixiv_webhook(id),
    FOREIGN KEY (manga_webhook_id) REFERENCES pixiv_webhook(id)
)"""


class PixivContent(Enum):
    """Which of an artist's works a command applies to."""

    illust = "illust"
    manga = "manga"
    both = "both"

    @property
    def label(self) -> str:
        """The content as it reads in a reply, eg. `illusts and manga`."""
        if self is PixivContent.both:
            return "illusts and manga"
        if self is PixivContent.illust:
            return "illusts"
        return "manga"

    @property
    def has_illust(self) -> bool:
        """If the content includes illusts or not."""
        return self is not PixivContent.manga

    @property
    def has_manga(self) -> bool:
        """If the content includes manga or not."""
        return self is not PixivContent.illust


class PixivWebhook(TypedDict):
    id: int
    name: str
    url: str
    channel_id: int
    nsfw: bool


class PixivArtist(TypedDict):
    id: int
    user_id: int
    name: str
    illust_webhook_id: Optional[int]
    manga_webhook_id: Optional[int]
    last_illust_id: Optional[int]
    last_manga_id: Optional[int]
    added_by: Optional[int]
    added_at: float


def link_label(text: str) -> str:
    """Escape a masked link's label so brackets inside it do not close the link early.

    Parameters
    ----------
    text : :class:`str`
        The title or artist name being used as the label of a `[label](url)`.

    Returns
    -------
    :class:`str`
        The same string with `[` and `]` backslash escaped.

    """
    return text.replace("[", "\\[").replace("]", "\\]")


class PixivPostContainer(KumaContainer):
    """A Pixiv work, turned into a :class:`KumaContainer` with its first pages attached as images."""

    __slots__ = ("files", "illust")
    default_colour: ClassVar[discord.Colour] = discord.Colour(0x0096FA)
    """Pixiv's own blue."""

    view: KumaLayoutView

    def __init__(
        self,
        illust: Illust,
        files: Sequence[discord.File],
        *children: discord.ui.Item[V],
        **kwargs: Unpack[ContainerParams],
    ) -> None:
        self.illust: Illust = illust
        self.files: list[discord.File] = list(files)

        if kwargs.get("accent_color") is None and kwargs.get("accent_colour") is None:
            kwargs["accent_colour"] = self.default_colour

        super().__init__(*children, include_footer=True, **kwargs)

    async def populate(self) -> None:
        """Build the post body once mounted, then :meth:`~KumaContainer._prepare` adds the footer."""
        self.add_title(f"[{link_label(self.illust['title'])}]({PIXIV_BASE_URL}/artworks/{self.illust['id']})")
        self.add_item(self._details())

        tags: list[str] = []
        for tag in self.illust["tags"][:TAG_LIMIT]:
            if tag["translated_name"]:
                tags.append(f"#{discord.utils.escape_markdown(tag['name'])} ({discord.utils.escape_markdown(tag['translated_name'])})")
            else:
                tags.append(f"#{discord.utils.escape_markdown(tag['name'])}")
        if tags:
            self.add_item(discord.ui.TextDisplay(f"-# {' '.join(tags)}"))

        # Each page is an attachment, so the gallery points at it by file name.
        if self.files:
            self.add_item(
                discord.ui.MediaGallery(*[discord.MediaGalleryItem(media=f"attachment://{file.filename}") for file in self.files])
            )

        hidden: int = self.illust["page_count"] - len(self.files)
        if hidden > 0:
            self.add_item(discord.ui.TextDisplay(f"-# ...and {hidden} more on [Pixiv]({PIXIV_BASE_URL}/artworks/{self.illust['id']})."))

    def _details(self) -> discord.ui.TextDisplay:
        """The subtext line under the title, with the artist and the page count."""
        assert self.view.cog  # noqa: S101 # The cog always builds these views with itself attached.
        page_count: int = self.illust["page_count"]
        parts: list[str] = [
            (
                f"{self.view.cog.unicode.right_hook_arrow} [{link_label(self.illust['user']['name'])}]"
                f"({PIXIV_BASE_URL}/users/{self.illust['user']['id']})"
            ),
            f"{page_count} {'page' if page_count == 1 else 'pages'}",
        ]

        # Pixiv flagged the work as AI generated, so our tag leads the line.
        if self.illust.get("illust_ai_type") == 2:
            parts.insert(0, self.view.cog.emoji_table.ai_tag)

        return discord.ui.TextDisplay(f"-# {f' {self._middle_dot} '.join(parts)}")


class PixivFollower(Cog):
    """Pixiv Artist Follower.

    Checks the followed artists for new works every 15 minutes, and posts each one through a Discord
    webhook as a :class:`PixivPostContainer` with the images attached.
    - An artist's illusts and manga are followed separately, each with its own webhook.

    .. note::
        R-18 works only post to a webhook whose channel is age-restricted. An all-ages channel skips them.

    """

    pixiv: Optional[Pixiv]

    def __init__(self, bot: Kuma_Kuma) -> None:
        super().__init__(bot=bot)
        self.file_dir: Path = Path(__file__).parent
        self.pixiv = None

        # Seconds between each artist and between each post on a crawl, Pixiv publishes no budget.
        self.artist_delay: float = 5
        self.post_delay: float = 1

        # Kept for autocomplete and the crawl, refreshed after every edit.
        self.artists: list[PixivArtist] = []
        self.webhooks: list[PixivWebhook] = []

    async def cog_load(self) -> None:
        """Create the Sqlite tables if not present, then start the crawl loop once Pixiv is set up."""
        async with self.bot.pool.acquire() as conn:
            await conn.execute(PIXIV_WEBHOOK_SETUP_SQL)
            await conn.execute(PIXIV_ARTIST_SETUP_SQL)

        await self.refresh_cache()

        self.pixiv = self._ini_load()
        if self.pixiv is None:
            LOGGER.warning(
                "<%s.%s> | No Pixiv refresh token in `.local.ini`, the crawl loop won't start. | Section: %s",
                __class__.__name__,
                "cog_load",
                "PIXIV",
            )
            return

        if self.check_loop.is_running() is False:
            LOGGER.info("<%s.%s> | Starting our Crawl Loop | Interval: %s minutes", __class__.__name__, "cog_load", self.check_loop.minutes)
            self.check_loop.start()

    async def cog_unload(self) -> None:
        """Stop the crawl loop and close the Pixiv session."""
        if self.check_loop.is_running() is True:
            self.check_loop.cancel()
        if self.pixiv is not None:
            await self.pixiv.close()

    def _ini_load(self) -> Optional[Pixiv]:
        """Build the Pixiv client from the `[PIXIV]` section of `.local.ini`.

        Returns
        -------
        :class:`Optional[Pixiv]`
            The client, or `None` if `.local.ini` has no `REFRESH_TOKEN` yet.

        """
        setting_file: Path = self.file_dir.parent.joinpath(".local.ini")
        settings = ConfigParser()
        settings.read(setting_file.as_posix())
        # `from_ini` raises on a missing section or option, so we check for the token first.
        if not settings.get("PIXIV", "REFRESH_TOKEN", fallback=""):
            return None
        return Pixiv.from_ini(path=setting_file, section="PIXIV")

    async def refresh_cache(self) -> None:
        """Reload the artist and webhook lists that autocomplete and the crawl read from."""
        self.artists = await self._get_all_artists()
        self.webhooks = await self._get_all_webhooks()

    async def autocomplete_artist(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:  # noqa: ARG002
        """Autocomplete for the followed artists, by name or Pixiv ID."""
        return [
            app_commands.Choice(name=f"{artist['name']} ({artist['user_id']})"[:100], value=str(artist["user_id"]))
            for artist in self.artists
            if current.lower() in artist["name"].lower() or current in str(artist["user_id"])
        ][:25]

    async def autocomplete_webhook(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:  # noqa: ARG002
        """Autocomplete for the webhook name from the database."""
        return [
            app_commands.Choice(name=webhook["name"], value=webhook["name"])
            for webhook in self.webhooks
            if current.lower() in webhook["name"].lower()
        ][:25]

    def cached_webhook(self, webhook_id: Optional[int]) -> Optional[PixivWebhook]:
        """Get a webhook from our cached list by its row ID.

        Parameters
        ----------
        webhook_id : :class:`Optional[int]`
            The `pixiv_webhook` row ID, `None` for a content the artist isn't followed for.

        Returns
        -------
        :class:`Optional[PixivWebhook]`
            The webhook, otherwise `None`.

        """
        for webhook in self.webhooks:
            if webhook["id"] == webhook_id:
                return webhook
        return None

    @tasks.loop(minutes=15, reconnect=True)
    async def check_loop(self) -> None:
        """Check every followed artist for new works and post them."""
        if self.pixiv is None or not self.artists:
            return

        count: int = 0
        # A copy, so a command removing an artist mid crawl doesn't shift the list under us.
        for artist in list(self.artists):
            # One bad artist shouldn't stop the rest of the crawl.
            try:
                count += await self.check_artist(artist=artist)
            except Exception as e:  # noqa: BLE001
                LOGGER.warning(
                    "<%s.%s> | Failed to check the artist, moving on. | Artist: %s | Error: %s",
                    __class__.__name__,
                    "check_loop",
                    artist["user_id"],
                    repr(e),
                )

            await asyncio.sleep(self.artist_delay)

        LOGGER.debug("<%s.%s> | Finished the crawl. | Works sent: %s", __class__.__name__, "check_loop", count)

    @check_loop.before_loop
    async def before_check_loop(self) -> None:
        """Wait for the bot to be ready before starting the crawl."""
        await self.bot.wait_until_ready()

    async def check_artist(self, artist: PixivArtist) -> int:
        """Post an artist's new illusts and manga, each to its own webhook.

        Each content has its own tracker, saved after that content is checked, so a failure in the
        other content keeps that progress.

        Parameters
        ----------
        artist : :class:`PixivArtist`
            The artist to check, updated in place with the new name and trackers.

        Returns
        -------
        :class:`int`
            The number of works posted.

        """
        count: int = 0
        # Each content with its webhook and its tracker, a content without a webhook isn't followed.
        targets: list[tuple[ContentType, Optional[int], Optional[int]]] = [
            (ContentType.illust, artist["illust_webhook_id"], artist["last_illust_id"]),
            (ContentType.manga, artist["manga_webhook_id"], artist["last_manga_id"]),
        ]
        for content, webhook_id, tracker in targets:
            webhook: Optional[PixivWebhook] = self.cached_webhook(webhook_id=webhook_id)
            if webhook is None:
                continue

            try:
                posted, last_work_id = await self.post_new_works(artist=artist, content=content, webhook=webhook, last_work_id=tracker)
            except PixivAPIError as e:
                LOGGER.warning(
                    "<%s.%s> | Failed to get the artist's works, moving on. | Artist: %s | Content: %s | Error: %s",
                    __class__.__name__,
                    "check_artist",
                    artist["user_id"],
                    content.value,
                    repr(e),
                )
                continue

            count += posted
            if content is ContentType.illust:
                artist["last_illust_id"] = last_work_id
            else:
                artist["last_manga_id"] = last_work_id
            await self._update_artist_progress(artist=artist)

        return count

    async def post_new_works(
        self,
        artist: PixivArtist,
        content: ContentType,
        webhook: PixivWebhook,
        last_work_id: Optional[int],
    ) -> tuple[int, Optional[int]]:
        """Post an artist's works of one content newer than its tracker, oldest first.

        Pixiv work IDs only grow, so anything above `last_work_id` is new. A skipped work still moves
        the tracker forward, so it isn't looked at again.
        - A deleted or restricted work is skipped.
        - An R-18 work is skipped when the webhook's channel isn't age-restricted.
        - A failed download or send stops this content, so that work is tried again on the next crawl.

        Parameters
        ----------
        artist : :class:`PixivArtist`
            The artist to check, its name is refreshed in place.
        content : :class:`ContentType`
            The content to check, :attr:`ContentType.illust` or :attr:`ContentType.manga`.
        webhook : :class:`PixivWebhook`
            The webhook this content posts to.
        last_work_id : :class:`Optional[int]`
            The newest work already handled, `None` before this content's first check.

        Returns
        -------
        :class:`tuple[int, Optional[int]]`
            The number of works posted, and the new tracker for this content.

        Raises
        ------
        PixivAPIError
            If Pixiv refuses the request for the artist's works.

        """
        if self.pixiv is None:
            return 0, last_work_id

        res: IllustsResponse = await self.pixiv.user_illusts(artist["user_id"], content_type=content)
        if not res["illusts"]:
            # Nothing posted yet, so their first work is new.
            return 0, (0 if last_work_id is None else last_work_id)

        artist["name"] = res["illusts"][0]["user"]["name"]
        count: int = 0

        # Never set, so we start from their newest work instead of posting the whole page.
        if last_work_id is None:
            last_work_id = max(illust["id"] for illust in res["illusts"])
            works: list[Illust] = []
        else:
            works = sorted([illust for illust in res["illusts"] if illust["id"] > last_work_id], key=lambda illust: illust["id"])

        # Every work on the first page is new, so some older ones were missed between crawls.
        if works and len(works) == len(res["illusts"]) and res["next_url"] is not None:
            LOGGER.info(
                "<%s.%s> | The first page is all new, older works are skipped. | Artist: %s | Content: %s | Last Work: %s",
                __class__.__name__,
                "post_new_works",
                artist["user_id"],
                content.value,
                last_work_id,
            )

        allow_r18: bool = self.allows_r18(channel_id=webhook["channel_id"], nsfw=webhook["nsfw"])
        for illust in works:
            if illust["visible"] is False:
                LOGGER.debug("<%s.%s> | Work is not visible, skipping. | Work: %s", __class__.__name__, "post_new_works", illust["id"])

            elif illust["x_restrict"] > 0 and allow_r18 is False:
                LOGGER.debug(
                    "<%s.%s> | R-18 work for an all-ages channel, skipping. | Work: %s", __class__.__name__, "post_new_works", illust["id"]
                )

            else:
                files: list[discord.File] = await self.download_pages(illust=illust, limit=POST_PAGE_LIMIT)
                if not files:
                    break
                msg: Optional[discord.WebhookMessage] = await self.webhook_send(url=webhook["url"], illust=illust, files=files)
                if msg is None:
                    break
                count += 1
                await asyncio.sleep(self.post_delay)

            last_work_id = illust["id"]

        return count, last_work_id

    async def download_pages(self, illust: Illust, limit: int) -> list[discord.File]:
        """Download the first pages of a work as attachments.

        Uses the `large` size, which keeps a post under Discord's upload limit. Discord can't load an
        `i.pximg.net` URL itself, so every image is attached.

        Parameters
        ----------
        illust : :class:`Illust`
            The work to download.
        limit : :class:`int`
            The most pages to download.

        Returns
        -------
        :class:`list[discord.File]`
            The pages that downloaded, in page order. A page that fails to download is left out.

        """
        if self.pixiv is None:
            return []

        # A single page work has no `meta_pages`, its image is on the work itself.
        if illust["meta_pages"]:
            urls: list[str] = [page["image_urls"].get("large", page["image_urls"]["medium"]) for page in illust["meta_pages"][:limit]]
        else:
            urls = [illust["image_urls"].get("large", illust["image_urls"]["medium"])]

        files: list[discord.File] = []
        for indx, url in enumerate(iterable=urls):
            try:
                data: bytes = await self.pixiv.download(url)
            except PixivAPIError as e:
                LOGGER.warning(
                    "<%s.%s> | Failed to download a page. | Work: %s | URL: %s | Error: %s",
                    __class__.__name__,
                    "download_pages",
                    illust["id"],
                    url,
                    repr(e),
                )
                continue
            # Attachment names have to be unique in a message, so we name them by the work and page.
            suffix: str = Path(url.split(sep="?", maxsplit=1)[0]).suffix or ".jpg"
            files.append(discord.File(fp=io.BytesIO(data), filename=f"{illust['id']}_p{indx}{suffix}"))
        return files

    async def webhook_send(self, url: str, illust: Illust, files: list[discord.File]) -> Optional[discord.WebhookMessage]:
        """Send a work to a Discord webhook as a :class:`PixivPostContainer`.

        The post goes out under the artist's name, with mentions off since the title and tags are the artist's text.

        Parameters
        ----------
        url : :class:`str`
            The Webhook URL to use.
        illust : :class:`Illust`
            The work to post.
        files : :class:`list[discord.File]`
            The downloaded pages to attach, from :meth:`download_pages`.

        Returns
        -------
        :class:`Optional[discord.WebhookMessage]`
            The sent message if the webhook was sent successfully, otherwise `None`.

        """
        container: PixivPostContainer = PixivPostContainer(illust=illust, files=files)
        view: KumaLayoutView = await KumaLayoutView(cog=self, owner=self.bot.user, timeout=None).add_containers(container)

        # Discord refuses a webhook name with "discord" or "clyde" in it, so those artists post as Pixiv.
        username: str = illust["user"]["name"][:80]
        if "discord" in username.lower() or "clyde" in username.lower():
            username = "Pixiv"

        webhook: discord.Webhook = discord.Webhook.from_url(url=url, client=self.bot)
        try:
            return await webhook.send(
                view=view,
                files=files,
                username=username,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        except discord.NotFound:
            LOGGER.warning(
                "<%s.%s> | Webhook was deleted on Discord, removing it and unlinking its artists | URL: %s",
                __class__.__name__,
                "webhook_send",
                url,
            )
            await self._del_webhook(arg=url)
            await self.refresh_cache()
        except discord.HTTPException as e:
            LOGGER.warning("<%s.%s> | Webhook not sent | URL: %s | Error: %s", __class__.__name__, "webhook_send", url, e)
        except ValueError as e:
            LOGGER.warning("<%s.%s> | Webhook not sent | URL: %s | Error: %s", __class__.__name__, "webhook_send", url, e)
        return None

    def allows_r18(self, channel_id: int, nsfw: bool) -> bool:
        """If a webhook's channel is age-restricted or not.

        We read the channel from our cache, so a channel changed after `pixiv webhook add` is still caught.

        Parameters
        ----------
        channel_id : :class:`int`
            The channel the webhook posts to.
        nsfw : :class:`bool`
            The age-restriction stored when the webhook was added, used when the channel isn't in our cache.

        Returns
        -------
        :class:`bool`
            `True` if R-18 works can post to the channel.

        """
        channel: Optional[Union[discord.abc.GuildChannel, discord.Thread, discord.abc.PrivateChannel]] = self.bot.get_channel(channel_id)
        if channel is None:
            return nsfw
        return self.is_age_restricted(channel)

    @staticmethod
    def is_age_restricted(channel: object) -> bool:
        """If a channel is age-restricted or not.

        Parameters
        ----------
        channel : :class:`object`
            Any channel, DMs and partial channels count as all-ages.

        Returns
        -------
        :class:`bool`
            `True` if the channel is marked age-restricted.

        """
        if isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.ForumChannel, discord.Thread)):
            return channel.is_nsfw()
        return False

    @staticmethod
    def parse_artist(artist: str) -> Optional[int]:
        """Get the Pixiv artist ID from whatever was typed.

        Parameters
        ----------
        artist : :class:`str`
            An artist ID or a profile URL, eg. `https://www.pixiv.net/users/11`.

        Returns
        -------
        :class:`Optional[int]`
            The artist ID, or `None` if it isn't an ID or a profile URL.

        """
        cleaned: str = artist.strip()
        if cleaned.isdigit():
            return int(cleaned)
        match: Optional[re.Match[str]] = ARTIST_URL_REGEX.search(cleaned)
        return int(match.group("USER_ID")) if match is not None else None

    async def _get_artist(self, arg: str) -> Optional[Row]:
        """Lookup a Row in the Pixiv Artist Table.

        Parameters
        ----------
        arg : :class:`str`
            Supports an artist ID, profile URL or name.

        Returns
        -------
        :class:`Optional[Row]`
            The artist row, otherwise `None`.

        """
        user_id: Optional[int] = self.parse_artist(arg)
        async with self.bot.pool.acquire() as conn:
            if user_id is not None:
                return await conn.fetchone("""SELECT * FROM pixiv_artist WHERE user_id = ?""", user_id)
            return await conn.fetchone("""SELECT * FROM pixiv_artist WHERE name = ? COLLATE NOCASE""", arg.strip())

    async def _add_artist(
        self,
        user_id: int,
        name: str,
        illust_webhook_id: Optional[int],
        manga_webhook_id: Optional[int],
        last_illust_id: Optional[int],
        last_manga_id: Optional[int],
        added_by: int,
    ) -> Optional[Row]:
        """Add a Row to the Pixiv Artist Table.

        Parameters
        ----------
        user_id : :class:`int`
            The Pixiv artist ID.
        name : :class:`str`
            The artist's name on Pixiv.
        illust_webhook_id : :class:`Optional[int]`
            The `pixiv_webhook` row the artist's illusts post to, `None` to not follow them.
        manga_webhook_id : :class:`Optional[int]`
            The `pixiv_webhook` row the artist's manga post to, `None` to not follow them.
        last_illust_id : :class:`Optional[int]`
            The artist's newest illust, so only newer illusts get posted.
        last_manga_id : :class:`Optional[int]`
            The artist's newest manga, so only newer manga get posted.
        added_by : :class:`int`
            The Discord user who added the artist.

        Returns
        -------
        :class:`Optional[Row]`
            The new row, otherwise `None` if the artist already exists.

        """
        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone(
                """INSERT INTO pixiv_artist
                (user_id, name, illust_webhook_id, manga_webhook_id, last_illust_id, last_manga_id, added_by, added_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id) DO NOTHING RETURNING *""",
                user_id,
                name,
                illust_webhook_id,
                manga_webhook_id,
                last_illust_id,
                last_manga_id,
                added_by,
                discord.utils.utcnow().timestamp(),
            )

    async def _del_artist(self, user_id: int) -> int:
        """Delete a Row from the Pixiv Artist Table.

        Parameters
        ----------
        user_id : :class:`int`
            The Pixiv artist ID.

        Returns
        -------
        :class:`int`
            Row count.

        """
        async with self.bot.pool.acquire() as conn:
            cur = await conn.execute("""DELETE FROM pixiv_artist WHERE user_id = ?""", user_id)
            return cur.get_cursor().rowcount

    async def _update_artist_follows(
        self,
        user_id: int,
        illust_webhook_id: Optional[int],
        manga_webhook_id: Optional[int],
        last_illust_id: Optional[int],
        last_manga_id: Optional[int],
    ) -> Optional[Row]:
        """Update which webhook each of a Pixiv Artist Row's contents posts to, with their trackers.

        Parameters
        ----------
        user_id : :class:`int`
            The Pixiv artist ID.
        illust_webhook_id : :class:`Optional[int]`
            The `pixiv_webhook` row the artist's illusts post to, `None` to stop following them.
        manga_webhook_id : :class:`Optional[int]`
            The `pixiv_webhook` row the artist's manga post to, `None` to stop following them.
        last_illust_id : :class:`Optional[int]`
            The newest illust already handled, `None` to start at their newest on the next crawl.
        last_manga_id : :class:`Optional[int]`
            The newest manga already handled, `None` to start at their newest on the next crawl.

        Returns
        -------
        :class:`Optional[Row]`
            The updated row, otherwise `None`.

        """
        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone(
                """UPDATE pixiv_artist SET illust_webhook_id = ?, manga_webhook_id = ?, last_illust_id = ?, last_manga_id = ?
                WHERE user_id = ? RETURNING *""",
                illust_webhook_id,
                manga_webhook_id,
                last_illust_id,
                last_manga_id,
                user_id,
            )

    async def _update_artist_progress(self, artist: PixivArtist) -> None:
        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                """UPDATE pixiv_artist SET name = ?, last_illust_id = ?, last_manga_id = ? WHERE user_id = ?""",
                artist["name"],
                artist["last_illust_id"],
                artist["last_manga_id"],
                artist["user_id"],
            )

    async def _get_all_artists(self) -> list[PixivArtist]:
        """Gets all Pixiv Artist Table Rows.

        Returns
        -------
        :class:`list[PixivArtist]`
            Every followed artist, oldest added first, or an empty list.

        """
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall("""SELECT * FROM pixiv_artist ORDER BY id""")
        return [
            PixivArtist(
                id=row["id"],
                user_id=row["user_id"],
                name=row["name"],
                illust_webhook_id=row["illust_webhook_id"],
                manga_webhook_id=row["manga_webhook_id"],
                last_illust_id=row["last_illust_id"],
                last_manga_id=row["last_manga_id"],
                added_by=row["added_by"],
                added_at=row["added_at"],
            )
            for row in res
        ]

    async def _get_webhook(self, arg: Union[str, int, None]) -> Optional[Row]:
        """Lookup a Row in the Pixiv Webhook Table.

        Parameters
        ----------
        arg : :class:`Union[str, int, None]`
            Supports webhook name, id or url queries.

        Returns
        -------
        :class:`Optional[Row]`
            The webhook row, otherwise `None`.

        """
        if arg is None:
            return None
        async with self.bot.pool.acquire() as conn:
            if isinstance(arg, int):
                return await conn.fetchone("""SELECT * FROM pixiv_webhook WHERE id = ?""", arg)
            if arg.startswith("http"):
                return await conn.fetchone("""SELECT * FROM pixiv_webhook WHERE url = ?""", arg)
            return await conn.fetchone("""SELECT * FROM pixiv_webhook WHERE name = ?""", arg)

    async def _add_webhook(self, name: str, url: str, channel_id: int, nsfw: bool) -> Optional[Row]:
        """Add a Pixiv Webhook Row, or re-point an existing name at a new URL.

        The row keeps its `id` when re-pointed, so every artist mapped to that name follows it.

        Parameters
        ----------
        name : :class:`str`
            A string to represent the Webhook URL in the table.
        url : :class:`str`
            Discord webhook URL.
        channel_id : :class:`int`
            The channel the webhook posts to.
        nsfw : :class:`bool`
            If the channel is age-restricted or not.

        Returns
        -------
        :class:`Optional[Row]`
            The webhook row as stored.

        """
        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone(
                """INSERT INTO pixiv_webhook(name, url, channel_id, nsfw) VALUES(?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET url = excluded.url, channel_id = excluded.channel_id, nsfw = excluded.nsfw RETURNING *""",
                name,
                url,
                channel_id,
                nsfw,
            )

    async def _del_webhook(self, arg: Union[int, str]) -> Optional[int]:
        """Delete a Row matching the arg from the Pixiv Webhook Table.

        Unsets the `illust_webhook_id` and `manga_webhook_id` of any Pixiv Artist Rows using it.

        Parameters
        ----------
        arg : :class:`Union[int, str]`
            Supports Webhook ID, Name or URL.

        Returns
        -------
        :class:`Optional[int]`
            Row count, otherwise `None` if the Webhook does not exist.

        """
        res: Optional[Row] = await self._get_webhook(arg=arg)
        if res is None:
            return None
        async with self.bot.pool.acquire() as conn:
            await conn.execute("""UPDATE pixiv_artist SET illust_webhook_id = ? WHERE illust_webhook_id = ?""", None, res["id"])
            await conn.execute("""UPDATE pixiv_artist SET manga_webhook_id = ? WHERE manga_webhook_id = ?""", None, res["id"])
            cur = await conn.execute("""DELETE FROM pixiv_webhook WHERE id = ?""", res["id"])
            return cur.get_cursor().rowcount

    async def _get_all_webhooks(self) -> list[PixivWebhook]:
        """Gets all Pixiv Webhook Table Rows.

        Returns
        -------
        :class:`list[PixivWebhook]`
            Every webhook, or an empty list.

        """
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall("""SELECT * FROM pixiv_webhook ORDER BY id""")
        return [
            PixivWebhook(id=row["id"], name=row["name"], url=row["url"], channel_id=row["channel_id"], nsfw=bool(row["nsfw"]))
            for row in res
        ]

    async def _delete_discord_webhook(self, url: str) -> bool:
        """Delete a webhook on Discord by its URL, using the webhook's own token.

        Parameters
        ----------
        url : :class:`str`
            The webhook URL to delete.

        Returns
        -------
        :class:`bool`
            `True` when the webhook is gone (deleted or already absent), `False` on a failed delete.

        """
        webhook: discord.Webhook = discord.Webhook.from_url(url=url, client=self.bot)
        try:
            await webhook.delete(reason="Replaced by a new Pixiv webhook.", prefer_auth=False)
        except discord.NotFound:
            return True
        except discord.HTTPException as e:
            LOGGER.warning(
                "<%s.%s> | Couldn't delete the replaced webhook | URL: %s | Error: %s",
                __class__.__name__,
                "_delete_discord_webhook",
                url,
                e,
            )
            return False
        return True

    async def newest_work_id(self, user_id: int, content: ContentType) -> int:
        """Get the ID of an artist's newest work of one content.

        Parameters
        ----------
        user_id : :class:`int`
            The Pixiv artist ID.
        content : :class:`ContentType`
            The content to check, :attr:`ContentType.illust` or :attr:`ContentType.manga`.

        Returns
        -------
        :class:`int`
            The newest work's ID, or 0 if the artist has no works of that content, so their first work counts as new.

        Raises
        ------
        PixivAPIError
            If Pixiv refuses the request for the artist's works.

        """
        if self.pixiv is None:
            return 0
        res: IllustsResponse = await self.pixiv.user_illusts(user_id, content_type=content)
        return max((illust["id"] for illust in res["illusts"]), default=0)

    def _r18_note(self, channel_id: int, nsfw: bool) -> str:
        if self.allows_r18(channel_id=channel_id, nsfw=nsfw) is True:
            return ""
        return "\n-# That channel isn't age-restricted, so their R-18 works are skipped."

    @commands.hybrid_group(name="pixiv", help="Follow Pixiv artists and post their new works.", **GROUP_KWARGS)
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def pixiv_group(self, context: Context) -> discord.Message:
        """Follow Pixiv artists and post their new works."""
        return await self.pixiv_list(context)

    @pixiv_group.command(name="add", help="Follow a Pixiv artist and post their new works to a webhook.")
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(
        artist="The Pixiv artist ID or their profile URL, eg. https://www.pixiv.net/users/11",
        webhook="A database webhook name, leave it out to link them later with `/pixiv move`.",
        content="Which of their works to follow: illust, manga or both (default both).",
    )
    @app_commands.autocomplete(webhook=autocomplete_webhook)
    async def pixiv_add(
        self, context: Context, artist: str, webhook: Optional[str] = None, content: PixivContent = PixivContent.both
    ) -> discord.Message:
        """Follow a Pixiv artist, starting from their newest work so nothing floods the channel.

        Without a webhook the artist is saved unlinked, and `/pixiv move` links them later.

        """
        if self.pixiv is None:
            return await context.send(
                content=f"Pixiv isn't set up yet, it needs a refresh token in `.local.ini`. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

        user_id: Optional[int] = self.parse_artist(artist)
        if user_id is None:
            return await context.send(
                content=f"That doesn't look like a Pixiv artist ID or profile URL. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        wh_row: Optional[Row] = None
        if webhook is not None:
            wh_row = await self._get_webhook(arg=webhook)
            if wh_row is None:
                return await context.send(
                    content=f"I couldn't find a webhook named **{webhook}** in the database. {self.emoji_table.kuma_hmm}",
                    allowed_mentions=discord.AllowedMentions.none(),
                    delete_after=self.message_timeout,
                )

        if await self._get_artist(arg=str(user_id)) is not None:
            return await context.send(
                content=f"I'm already following `{user_id}`, use `/pixiv move` to change what I follow. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

        # Asking Pixiv can run past the 3s interaction window, so we defer first.
        await context.defer()
        try:
            detail: UserDetailResponse = await self.pixiv.user_detail(user_id)
            # Starting at their newest work means adding an artist doesn't flood the channel.
            # An unlinked artist gets theirs from `/pixiv move` instead.
            last_illust_id: Optional[int] = (
                await self.newest_work_id(user_id=user_id, content=ContentType.illust)
                if wh_row is not None and content.has_illust
                else None
            )
            last_manga_id: Optional[int] = (
                await self.newest_work_id(user_id=user_id, content=ContentType.manga) if wh_row is not None and content.has_manga else None
            )
        except PixivAPIError as e:
            return await context.send(
                content=f"Failed to get the Pixiv artist `{user_id}`. {self.emoji_table.kuma_sad}\n-# {e}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        name: str = detail["user"]["name"]
        res: Optional[Row] = await self._add_artist(
            user_id=user_id,
            name=name,
            illust_webhook_id=wh_row["id"] if wh_row is not None and content.has_illust else None,
            manga_webhook_id=wh_row["id"] if wh_row is not None and content.has_manga else None,
            last_illust_id=last_illust_id,
            last_manga_id=last_manga_id,
            added_by=context.author.id,
        )
        if res is None:
            return await context.send(
                content=f"Unable to add `{user_id}` to the database. {self.emoji_table.kuma_head_clench}",
                delete_after=self.message_timeout,
            )

        await self.refresh_cache()
        if wh_row is None:
            return await context.send(
                content=f"Added **{discord.utils.escape_markdown(name)}**, they won't post until you link them with `/pixiv move`. "
                f"{self.emoji_table.kuma_star_eye}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )
        return await context.send(
            content=f"Now following **{discord.utils.escape_markdown(name)}**'s {content.label} in **{wh_row['name']}**. "
            f"{self.emoji_table.kuma_star_eye}{self._r18_note(channel_id=wh_row['channel_id'], nsfw=bool(wh_row['nsfw']))}",
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=self.message_timeout,
        )

    @pixiv_group.command(name="remove", help="Stop following a Pixiv artist's illusts, manga or both.")
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(
        artist="The Pixiv artist ID, profile URL or name.",
        content="Which of their works to stop following: illust, manga or both (default both).",
    )
    @app_commands.autocomplete(artist=autocomplete_artist)
    async def pixiv_remove(self, context: Context, artist: str, content: PixivContent = PixivContent.both) -> discord.Message:
        """Stop following a Pixiv artist's illusts, manga or both."""
        row: Optional[Row] = await self._get_artist(arg=artist)
        if row is None:
            return await context.send(
                content=f"I'm not following `{artist}`. {self.emoji_table.kuma_shrug}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        name: str = discord.utils.escape_markdown(row["name"])
        illust_webhook_id: Optional[int] = None if content.has_illust else row["illust_webhook_id"]
        manga_webhook_id: Optional[int] = None if content.has_manga else row["manga_webhook_id"]

        # Nothing left to follow, so the artist goes.
        if illust_webhook_id is None and manga_webhook_id is None:
            await self._del_artist(user_id=row["user_id"])
            await self.refresh_cache()
            return await context.send(
                content=f"Stopped following **{name}**. {self.emoji_table.kuma_happy}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        if illust_webhook_id == row["illust_webhook_id"] and manga_webhook_id == row["manga_webhook_id"]:
            return await context.send(
                content=f"I'm not following **{name}**'s {content.label}. {self.emoji_table.kuma_shrug}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        await self._update_artist_follows(
            user_id=row["user_id"],
            illust_webhook_id=illust_webhook_id,
            manga_webhook_id=manga_webhook_id,
            last_illust_id=row["last_illust_id"],
            last_manga_id=row["last_manga_id"],
        )
        await self.refresh_cache()
        return await context.send(
            content=f"Stopped following **{name}**'s {content.label}. {self.emoji_table.kuma_happy}",
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=self.message_timeout,
        )

    @pixiv_group.command(name="move", help="Send a Pixiv artist's illusts, manga or both to another webhook.")
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(
        artist="The Pixiv artist ID, profile URL or name.",
        webhook="A database webhook name.",
        content="Which of their works go to the webhook: illust, manga or both (default both).",
    )
    @app_commands.autocomplete(artist=autocomplete_artist)
    @app_commands.autocomplete(webhook=autocomplete_webhook)
    async def pixiv_move(self, context: Context, artist: str, webhook: str, content: PixivContent = PixivContent.both) -> discord.Message:
        """Send a Pixiv artist's illusts, manga or both to another webhook, following them if we weren't."""
        row: Optional[Row] = await self._get_artist(arg=artist)
        if row is None:
            return await context.send(
                content=f"I'm not following `{artist}`, add them with `/pixiv add` first. {self.emoji_table.kuma_hmm}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        wh_row: Optional[Row] = await self._get_webhook(arg=webhook)
        if wh_row is None:
            return await context.send(
                content=f"I couldn't find a webhook named **{webhook}** in the database. {self.emoji_table.kuma_hmm}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        illust_webhook_id: Optional[int] = row["illust_webhook_id"]
        manga_webhook_id: Optional[int] = row["manga_webhook_id"]
        last_illust_id: Optional[int] = row["last_illust_id"]
        last_manga_id: Optional[int] = row["last_manga_id"]

        # A content we weren't following starts at their newest work on the next crawl.
        if content.has_illust is True:
            if illust_webhook_id is None:
                last_illust_id = None
            illust_webhook_id = wh_row["id"]
        if content.has_manga is True:
            if manga_webhook_id is None:
                last_manga_id = None
            manga_webhook_id = wh_row["id"]

        await self._update_artist_follows(
            user_id=row["user_id"],
            illust_webhook_id=illust_webhook_id,
            manga_webhook_id=manga_webhook_id,
            last_illust_id=last_illust_id,
            last_manga_id=last_manga_id,
        )
        await self.refresh_cache()
        return await context.send(
            content=f"Moved **{discord.utils.escape_markdown(row['name'])}**'s {content.label} to **{wh_row['name']}**. "
            f"{self.emoji_table.kuma_happy}{self._r18_note(channel_id=wh_row['channel_id'], nsfw=bool(wh_row['nsfw']))}",
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=self.message_timeout,
        )

    @pixiv_group.command(name="list", help="List the followed Pixiv artists.")
    @app_commands.describe(ephemeral="Hide the response so only you can see it (default True).")
    @app_commands.describe(access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).")
    async def pixiv_list(self, context: Context, ephemeral: bool = True, access: PanelAccess = PanelAccess.only_me) -> discord.Message:
        """List the followed Pixiv artists and their webhooks."""
        entries: list[str] = []
        for artist in self.artists:
            name: str = discord.utils.escape_markdown(artist["name"])
            targets: list[str] = []
            illust_webhook: Optional[PixivWebhook] = self.cached_webhook(webhook_id=artist["illust_webhook_id"])
            if illust_webhook is not None:
                targets.append(f"illusts `{illust_webhook['name']}`")
            manga_webhook: Optional[PixivWebhook] = self.cached_webhook(webhook_id=artist["manga_webhook_id"])
            if manga_webhook is not None:
                targets.append(f"manga `{manga_webhook['name']}`")

            if targets:
                entries.append(
                    f"\U00002705 - **{name}** (`{artist['user_id']}`) {self.unicode.right_arrow} "
                    f"{f' {self.unicode.middle_dot} '.join(targets)}"
                )
            else:
                entries.append(f"\U0000274c - **{name}** (`{artist['user_id']}`)")

        if not entries:
            return await context.send(
                content=f"I'm not following any Pixiv artists yet. {self.emoji_table.kuma_tear}",
                delete_after=self.message_timeout,
            )
        title: str = f"__Followed Pixiv Artists__ (total: {len(entries)})"
        owner: Optional[Union[discord.Member, discord.User, discord.ClientUser]] = access.owner(user=context.author, bot=self.bot)
        view: KumaLayoutView = await KumaLayoutView.from_content(
            entries, title=title, cog=self, owner=owner, timeout=None, max_lines=PAGE_LINE_LIMIT
        )
        return await context.send(view=view, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())

    @pixiv_group.command(name="info", help="Info about a followed Pixiv artist.")
    @app_commands.describe(artist="The Pixiv artist ID, profile URL or name.")
    @app_commands.autocomplete(artist=autocomplete_artist)
    async def pixiv_info(self, context: Context, artist: str) -> discord.Message:
        """Show the webhooks and progress of a followed Pixiv artist."""
        row: Optional[Row] = await self._get_artist(arg=artist)
        if row is None:
            return await context.send(
                content=f"I'm not following `{artist}`. {self.emoji_table.kuma_hmm}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        lines: list[str] = [
            f"### [{link_label(row['name'])}]({PIXIV_BASE_URL}/users/{row['user_id']}) {self.emoji_table.kuma_peak}",
            f"- **Artist ID:** `{row['user_id']}`",
        ]

        illust_row: Optional[Row] = await self._get_webhook(arg=row["illust_webhook_id"])
        if illust_row is not None:
            lines.append(f"- **Illusts:** `{illust_row['name']}` in <#{illust_row['channel_id']}>")
        else:
            lines.append("- **Illusts:** Not followed.")

        manga_row: Optional[Row] = await self._get_webhook(arg=row["manga_webhook_id"])
        if manga_row is not None:
            lines.append(f"- **Manga:** `{manga_row['name']}` in <#{manga_row['channel_id']}>")
        else:
            lines.append("- **Manga:** Not followed.")

        if row["last_illust_id"]:
            lines.append(f"- **Last Illust:** [{row['last_illust_id']}]({PIXIV_BASE_URL}/artworks/{row['last_illust_id']})")
        if row["last_manga_id"]:
            lines.append(f"- **Last Manga:** [{row['last_manga_id']}]({PIXIV_BASE_URL}/artworks/{row['last_manga_id']})")
        if row["added_by"] is not None:
            lines.append(f"- **Added By:** <@{row['added_by']}>")
        lines.append(f"- **Added:** {self.to_discord_timestamp(datetime.fromtimestamp(row['added_at'], tz=UTC), style='R')}")

        # The added by line is a mention, so we keep it from pinging anyone.
        return await context.send(
            content="\n".join(lines),
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=self.message_timeout,
        )

    @pixiv_group.command(name="latest", help="Show a Pixiv artist's newest works.")
    @app_commands.describe(
        artist="The Pixiv artist ID, profile URL or name.",
        count="The number of works to show, default is 3 and at most 10.",
        content="Which of their works to show: illust, manga or both (default both).",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    @app_commands.autocomplete(artist=autocomplete_artist)
    async def pixiv_latest(
        self,
        context: Context,
        artist: str,
        count: int = 3,
        content: PixivContent = PixivContent.both,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> discord.Message:
        """Show a Pixiv artist's newest works, one page each."""
        if self.pixiv is None:
            return await context.send(
                content=f"Pixiv isn't set up yet, it needs a refresh token in `.local.ini`. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

        # A followed artist can be found by name too, anyone else needs an ID or profile URL.
        row: Optional[Row] = await self._get_artist(arg=artist)
        user_id: Optional[int] = row["user_id"] if row is not None else self.parse_artist(artist)
        if user_id is None:
            return await context.send(
                content=f"That doesn't look like a Pixiv artist ID or profile URL. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        # Asking Pixiv and downloading the pages runs past the 3s interaction window, so we defer first.
        await context.defer(ephemeral=ephemeral)
        newest: list[Illust] = []
        try:
            if content.has_illust is True:
                newest.extend((await self.pixiv.user_illusts(user_id, content_type=ContentType.illust))["illusts"])
            if content.has_manga is True:
                newest.extend((await self.pixiv.user_illusts(user_id, content_type=ContentType.manga))["illusts"])
        except PixivAPIError as e:
            return await context.send(
                content=f"Failed to get the works of the Pixiv artist `{user_id}`. {self.emoji_table.kuma_sad}\n-# {e}",
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=self.message_timeout,
            )

        # Illusts and manga come from separate pages, so we merge them newest first by work ID.
        newest.sort(key=lambda illust: illust["id"], reverse=True)

        # R-18 works only show in an age-restricted channel.
        age_restricted: bool = self.is_age_restricted(context.channel)
        count = max(1, min(count, LATEST_LIMIT))
        works: list[Illust] = []
        skipped: int = 0
        for illust in newest:
            if len(works) >= count:
                break
            if illust["visible"] is False:
                continue
            if illust["x_restrict"] > 0 and age_restricted is False:
                skipped += 1
                continue
            works.append(illust)

        if not works and skipped > 0:
            return await context.send(
                content=f"No works I can show here, R-18 works only show in an age-restricted channel. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )
        if not works:
            return await context.send(
                content=f"I couldn't find any {content.label} for the Pixiv artist `{user_id}`. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

        containers: list[PixivPostContainer] = []
        files: list[discord.File] = []
        for illust in works:
            pages: list[discord.File] = await self.download_pages(illust=illust, limit=1)
            files.extend(pages)
            containers.append(PixivPostContainer(illust=illust, files=pages))

        owner: Optional[Union[discord.Member, discord.User, discord.ClientUser]] = access.owner(user=context.author, bot=self.bot)
        view: KumaLayoutView = await KumaLayoutView(cog=self, owner=owner).add_containers(containers)
        return await context.send(view=view, files=files, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())

    @pixiv_group.group(name="webhook", help="Manage the channels Pixiv works post to.", **GROUP_KWARGS)
    async def pixiv_webhook(self, context: Context) -> discord.Message:
        """Manage the channels Pixiv works post to."""
        return await self.pixiv_webhook_list(context)

    @pixiv_webhook.command(name="add", help="Create a bot-owned webhook in a channel for Pixiv works.")
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(
        name="A name for the webhook in the database, reuse a name to re-point it at a new channel.",
        channel="The channel to create the bot-owned webhook in.",
    )
    async def pixiv_webhook_add(self, context: Context, name: str, channel: discord.TextChannel) -> discord.Message:
        """Create a bot owned webhook in `channel` and store it under `name`."""
        # Remember the webhook we may be replacing so it can be removed afterward.
        previous: Optional[Row] = await self._get_webhook(arg=name)
        member: Optional[discord.Member] = context.author if isinstance(context.author, discord.Member) else None
        try:
            created: discord.Webhook = await self.create_webhook(
                channel,
                name=name,
                member=member,
                reason=f"Pixiv webhook created by {context.author}.",
            )
        except PermissionError as e:
            return await context.send(content=f"{e} {self.emoji_table.kuma_pout}", delete_after=self.message_timeout)
        except discord.HTTPException as e:
            return await context.send(
                content=f"I couldn't create a webhook in {channel.mention}... {self.emoji_table.kuma_crying}\n```\n{e}\n```",
                delete_after=self.message_timeout,
            )

        res: Optional[Row] = await self._add_webhook(name=name, url=created.url, channel_id=channel.id, nsfw=channel.is_nsfw())
        await self.refresh_cache()
        if res is None:
            return await context.send(
                content=f"Unable to store `{name}` in the database. {self.emoji_table.kuma_head_clench}",
                delete_after=self.message_timeout,
            )

        age: str = (
            "\n-# That channel is age-restricted, so R-18 works post there too."
            if channel.is_nsfw() is True
            else "\n-# That channel is all-ages, so R-18 works are skipped there."
        )

        # Replacing an existing name, so remove the old webhook it pointed at.
        if previous is not None and previous["url"] != res["url"]:
            removed: bool = await self._delete_discord_webhook(url=previous["url"])
            note: str = "and removed the old one" if removed else "but couldn't remove the old one"
            return await context.send(
                content=f"Re-pointed **{res['name']}** to {channel.mention} {note}. {self.emoji_table.kuma_star_eye}{age}",
                delete_after=self.message_timeout,
            )

        return await context.send(
            content=f"**{res['name']}** is set for {channel.mention}. {self.emoji_table.kuma_star_eye}{age}",
            delete_after=self.message_timeout,
        )

    @pixiv_webhook.command(name="remove", help="Remove a Pixiv webhook from the database.")
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(webhook="A database webhook name.")
    @app_commands.autocomplete(webhook=autocomplete_webhook)
    async def pixiv_webhook_remove(self, context: Context, webhook: str) -> discord.Message:
        """Remove a Pixiv webhook from the database, its artists are left unlinked."""
        res: Optional[int] = await self._del_webhook(arg=webhook)
        await self.refresh_cache()
        if not res:
            return await context.send(
                content=f"I couldn't find that webhook in the database. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )
        return await context.send(
            content=f"Removed **{webhook}** from the database. {self.emoji_table.kuma_chuckle}\n"
            "-# Its artists won't post until you `/pixiv move` them to another webhook.",
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=self.message_timeout,
        )

    @pixiv_webhook.command(name="list", help="List the Pixiv webhooks in the database.")
    async def pixiv_webhook_list(self, context: Context) -> discord.Message:
        """List the Pixiv webhooks and their channels."""
        if not self.webhooks:
            return await context.send(
                content=f"No Pixiv webhooks in the database yet. {self.emoji_table.kuma_tear}",
                delete_after=self.message_timeout,
            )

        entries: list[str] = []
        for webhook in self.webhooks:
            age: str = f" {self.unicode.no_one_under_eighteen}" if webhook["nsfw"] is True else ""
            entries.append(f"**{webhook['name']}** ({webhook['id']}) {self.unicode.right_arrow} <#{webhook['channel_id']}>{age}")
        title: str = f"__Pixiv Webhook List__ (total: {len(entries)})"
        view: KumaLayoutView = await KumaLayoutView.from_content(
            entries, title=title, cog=self, owner=context.author, timeout=None, max_lines=PAGE_LINE_LIMIT
        )
        return await context.send(view=view, ephemeral=True)


async def setup(bot: Kuma_Kuma) -> None:  # noqa: D103
    await bot.add_cog(PixivFollower(bot=bot))
