"""Copyright (C) 2021-2025 Katelynn Cadwallader.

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
import hashlib
import html
import io
import json
import logging
import re
import struct
import sys
import time
from configparser import ConfigParser
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, Optional, Self, TypedDict, Union, Unpack

import asyncpraw
import asyncprawcore
import asyncprawcore.exceptions
import discord
import tzlocal
from aiohttp import ClientError
from discord import Color, app_commands
from discord.ext import commands, tasks
from fake_useragent import UserAgent
from PIL import Image, ImageFilter
from PIL._util import DeferredError  # No public API to check for a deferred/broken image.
from PIL.Image import Resampling

from utils import KumaCog as Cog, KumaContainer, KumaLayoutView, PanelAccess
from utils.ai_detect import AI_SCORE, ClaudeDetector, MetadataDetector, load_chain
from utils.danbooru import DANBOORU_URL, artist_names, load_danbooru

# Optional compiled helper for the edge comparisons.
# Without it we fall back to hash only duplicate detection.
try:
    import xy_binfind
except ImportError:
    xy_binfind = None

# Optional perceptual hash helper, it still matches an image the Reddit CDN re-encoded.
# Without it we fall back to hash and edge duplicate detection.
try:
    import imagehash as _imagehash
except ImportError:
    _imagehash = None

if TYPE_CHECKING:
    from collections.abc import Sequence
    from sqlite3 import Row

    from aiohttp import ClientResponse
    from asyncpraw.models import Subreddit
    from asyncpraw.reddit import Submission

    from kuma_kuma import Kuma_Kuma
    from utils import ContainerParams, KumaContext as Context
    from utils._types import DanbooruMatch, DanbooruPost, DetectorVerdict
    from utils.ai_detect import DetectorChain
    from utils.danbooru import Danbooru
    from utils.ui import V

LOGGER: logging.Logger = logging.getLogger(__name__)

REDDIT_BASE_URL = "https://www.reddit.com"
# Keeps a long Reddit title from taking over the post.
TITLE_LIMIT: int = 256
# A `TextDisplay` stops rendering around 50 lines, so pages of short lines need a line cap too.
# Passed to `from_content` as `max_lines`.
PAGE_LINE_LIMIT: int = 20
# Unused since the crawler posts remote URLs instead of attachments, see `media_filename`.
# IMAGE_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
# The `custom_id` for the crawler gallery buttons, the trailing digits are the page to render.
# Each button carries its own page, so a page turn still works after a restart. See `on_gallery_page`.
GALLERY_PAGE_PREFIX: str = "RS::PAGE::"
GALLERY_PAGE_REGEX: re.Pattern[str] = re.compile(r"RS::PAGE::(?P<POSITION>\d+)")
# How long a sent gallery stays pageable before `prune_galleries` drops its rows.
GALLERY_MAX_AGE_DAYS: int = 30
# Post flairs that mark an image as AI generated, lowercase. We match the whole flair,
# a word match would tag the character flair "Ai Hoshino" too.
AI_FLAIRS: frozenset[str] = frozenset({"ai", "ai-generated", "ai generated", "ai art"})
# Danbooru's original takes the place of Reddit's copy when it has more pixels, see `image_report`.
# These keep us to a file Discord can show.
ORIGINAL_SUFFIXES: frozenset[str] = frozenset({"jpg", "jpeg", "png", "webp"})
ORIGINAL_MAX_BYTES: int = 10_000_000
# The crawler features `crawler_settings` can turn off, and what we call each one in a reply.
FEATURE_NAMES: dict[str, str] = {"ai_detect": "AI detection", "danbooru": "Danbooru lookup", "original": "Danbooru originals"}
# Danbooru's one letter ratings, spelled out.
DANBOORU_RATINGS: dict[str, str] = {"g": "General", "s": "Sensitive", "q": "Questionable", "e": "Explicit"}

SUBREDDIT_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS subreddit (
    id INTEGER PRIMARY KEY NOT NULL,
    name TEXT COLLATE NOCASE NOT NULL UNIQUE,
    webhook_id INTEGER,
    ai_detect INTEGER NOT NULL DEFAULT 1,
    danbooru INTEGER NOT NULL DEFAULT 1,
    crawl_runs INTEGER NOT NULL DEFAULT 0,
    last_crawl REAL,
    FOREIGN KEY (webhook_id) references webhook(id)
)"""
# The columns `subreddit` gained after its first release, an older table gets each one in `cog_load`.
SUBREDDIT_ADDED_COLUMNS: dict[str, str] = {
    "ai_detect": "INTEGER NOT NULL DEFAULT 1",
    "danbooru": "INTEGER NOT NULL DEFAULT 1",
    "crawl_runs": "INTEGER NOT NULL DEFAULT 0",
    "last_crawl": "REAL",
}
# How many crawl runs each subreddit has had and when the last was, counted from the stored runs.
# Run once when `crawl_runs` is added, before `prune_metrics` drops the runs that saw nothing.
CRAWL_RUNS_BACKFILL_SQL = """
UPDATE subreddit SET
    crawl_runs = (SELECT COUNT(*) FROM crawler_metrics WHERE crawler_metrics.subreddit = subreddit.name),
    last_crawl = (SELECT MAX(run_at) FROM crawler_metrics WHERE crawler_metrics.subreddit = subreddit.name)"""
# A crawl run that saw no posts is not stored any more, and the old ones go a batch per crawl loop.
METRICS_PRUNE_BATCH: int = 500_000

SETTING_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS crawler_setting (
    name TEXT PRIMARY KEY NOT NULL,
    enabled INTEGER NOT NULL
)"""

WEBHOOK_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS webhook (
    id INTEGER PRIMARY KEY NOT NULL,
    name TEXT COLLATE NOCASE NOT NULL UNIQUE,
    url TEXT NOT NULL UNIQUE
)"""

METRICS_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS crawler_metrics (
    id INTEGER PRIMARY KEY NOT NULL,
    subreddit TEXT NOT NULL,
    run_at REAL NOT NULL,
    posts_seen INTEGER DEFAULT 0,
    images_found INTEGER DEFAULT 0,
    duplicates_skipped INTEGER DEFAULT 0,
    webhooks_sent INTEGER DEFAULT 0
)"""
# Holds each column `crawler_stats` reads, the summary then never has to open the table's millions of rows.
# An index on the subreddit and run time alone made the summary slower.
METRICS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS crawler_metrics_subreddit ON crawler_metrics (
    subreddit,
    run_at,
    posts_seen,
    images_found,
    duplicates_skipped,
    webhooks_sent
)"""


GALLERY_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS gallery_page (
    id INTEGER PRIMARY KEY NOT NULL,
    message_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    subreddit TEXT NOT NULL,
    title TEXT NOT NULL,
    permalink TEXT NOT NULL,
    created REAL NOT NULL,
    media_url TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    first_post_url TEXT,
    previous_post_url TEXT,
    ai_flair INTEGER NOT NULL DEFAULT 0,
    ai_score REAL,
    artist TEXT,
    source_url TEXT,
    UNIQUE (message_id, position)
)"""
# The columns `gallery_page` gained after its first release, an older table gets each one in `cog_load`.
GALLERY_ADDED_COLUMNS: dict[str, str] = {
    "ai_flair": "INTEGER NOT NULL DEFAULT 0",
    "ai_score": "REAL",
    "artist": "TEXT",
    "source_url": "TEXT",
}

IMAGE_REPORT_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS image_report (
    id INTEGER PRIMARY KEY NOT NULL,
    checked_at REAL NOT NULL,
    subreddit TEXT NOT NULL,
    author TEXT,
    flair TEXT,
    permalink TEXT NOT NULL,
    image_url TEXT NOT NULL,
    ai_flair INTEGER NOT NULL DEFAULT 0,
    danbooru_post_id INTEGER,
    danbooru_score REAL,
    artist TEXT,
    detector TEXT,
    ai_score REAL,
    reason TEXT,
    cost REAL NOT NULL DEFAULT 0
)"""


class Webhook(TypedDict):
    name: str
    url: str
    id: int


class GalleryPageRow(TypedDict):
    """One page of a sent crawler gallery, used to rebuild its :class:`RedditPostContainer`."""

    message_id: int
    position: int
    subreddit: str
    title: str
    permalink: str
    created: float
    media_url: str
    width: Optional[int]
    height: Optional[int]
    first_post_url: Optional[str]
    previous_post_url: Optional[str]
    ai_flair: int
    ai_score: Optional[float]
    artist: Optional[str]
    source_url: Optional[str]


class JSONTyped(TypedDict):
    url_list: list[str]
    last_check: float
    hash_list: list[str]
    phash_list: NotRequired[list[str]]
    last_message_jump: NotRequired[dict[str, str]]


class ImageInfo:
    """Resolution and edge-comparison result for a downloaded image."""

    __slots__ = ("edge_res", "height", "width")

    def __init__(self, width: int = 0, height: int = 0, edge_res: bool = True) -> None:
        self.width: int = width
        self.height: int = height
        self.edge_res: bool = edge_res


class ImageReport(TypedDict):
    """What we found out about an image before posting it, see :meth:`RedditImageCrawler.image_report`."""

    media: str
    "The image to show. Danbooru's original when it is bigger than Reddit's copy."
    img_info: ImageInfo
    artist: Optional[str]
    "The artist as Danbooru names them, None when the image is not on Danbooru."
    source_url: Optional[str]
    "The Danbooru post the image was found as."
    ai_score: Optional[float]
    "How likely the image is AI generated from 0 to 1, None when no detector was asked or none could say."


class CrawlerSettings(TypedDict):
    """The crawler features that can be turned off while the bot runs, see :meth:`RedditImageCrawler.crawler_settings`."""

    ai_detect: bool
    "Ask the AI detectors about an image Danbooru does not have."
    danbooru: bool
    "Look each image up on Danbooru."
    original: bool
    "Show Danbooru's original in place of Reddit's copy when it is bigger."


class SubRedditTable(TypedDict):
    subreddit: str
    webhook_url: str
    webhook_name: str
    ai_detect: bool
    "`False` turns AI detection off for this subreddit alone."
    danbooru: bool
    "`False` turns the Danbooru lookup off for this subreddit alone."


class ImageComparison:
    """Compares two PIL Images edge maps to determine if they are "similar".

    Attributes
    ----------
    match_percent : :class:`int`
        This is the percentage base match value, results must be this or higher. Defaults to 90%.
    line_detect : :class:`int`
        This is the 0-255 value we use to determine if the pixel is a "line". Defaults to 128.
    sample_percent : :class:`int`
        This is the % of edge cords to use for comparison. Defaults to 10%.
    sample_dimensions : :class:`tuple[int, int]`
        This is the default resolution to scale all images down to (or up). Defaults to (500, 500).

    """

    def __init__(self) -> None:
        self._match_percent: int = 90
        self._line_detect: int = 128
        self._sample_percent: int = 10
        self._sample_dimensions: tuple[int, int] = (500, 500)
        self._etime: float = 0.0
        self._p_match: int = 0

    @property
    def results(self) -> str:
        """Get the recent results from `compare()` showing the time taken and the percentage of a match.

        Returns
        -------
        :class:`str`
            Results of the most recent compare.

        """
        return f"Time taken {self._etime:.2f} seconds, with a {self._p_match}% match."

    @property
    def match_percent(self) -> int:
        """The percentage base match value, results must be this or higher. Defaults to 90%."""
        return self._match_percent

    @property
    def line_detect(self) -> int:
        """The 0-255 value we use to determine if the pixel is a "line". Defaults to 128."""
        return self._line_detect

    @property
    def sample_percent(self) -> int:
        """The % of edge cords to use for comparison. Defaults to 10%."""
        return self._sample_percent

    @property
    def sample_dimensions(self) -> tuple[int, int]:
        """The default resolution to scale all images down to (or up). Defaults to (500, 500)."""
        return self._sample_dimensions

    def set_match_percent(self, percent: int = 90) -> None:
        """Sets the percentage required of match's to be considered a duplicate.

        Parameters
        ----------
        percent : :class:`int`, optional
            0-100 Percent value, by default 90.

        Raises
        ------
        ValueError
            Value out of bounds.

        """
        if percent > 100 or percent < 0:
            msg = "You must provide a value no greater than 100 and no less than 0."
            raise ValueError(msg)
        self._match_percent = percent

    def set_line_detect(self, line_value: int = 128) -> None:
        """Sets the value to consider a "pixel" value to be considered an edge/line.

        Parameters
        ----------
        line_value : :class:`int`, optional
            0-255 Pixel value, by default 128.

        Raises
        ------
        ValueError
            Value out of bounds.

        """
        if line_value > 255 or line_value < 0:
            msg = "You must provide a value no greater than 255 and no less than 0."
            raise ValueError(msg)
        self._line_detect = line_value

    def set_sample_percent(self, percent: int = 10) -> None:
        """Sets the percentage of Edge (X,Y) cords to use when comparing images. Images will have 10000+/- edges found.

        eg. `(10000 * .01) = 100` points checked.

        Parameters
        ----------
        percent : :class:`int`, optional
            0-100 Percent value, by default 10.

        Raises
        ------
        ValueError
            Value out of bounds.

        """
        if percent > 100 or percent < 0:
            msg = "You must provide a value no greater than 100 and no less than 0."
            raise ValueError(msg)
        self._sample_percent = percent

    def set_sample_resolution(self, dimensions: tuple[int, int] = (500, 500)) -> None:
        """Set the image dimensions to scale down images for like comparisons and pixel edge detection.

        .. note::
            A lower resolution speeds the process, and a fixed dimension value keeps all images
            lined up when doing array comparisons.

        Parameters
        ----------
        dimensions : :class:`tuple[int, int]`, optional
            The dimensions to scale images to, by default (500, 500).

        Raises
        ------
        ValueError
            Value out of bounds.

        """
        for value in dimensions:
            if value < 0:
                msg = "You must provide a value greater than 0."
                raise ValueError(msg)
        self._sample_dimensions = dimensions

    def _convert(self, image: Image.Image) -> Image.Image:
        """Converts the image to Grayscale `("L")` mode.

        Parameters
        ----------
        image : :class:`Image.Image`
            PIL Image.

        Returns
        -------
        :class:`Image.Image`
            PIL Image.

        """
        if image.mode == "L":
            return image
        if image.mode == "P" and "transparency" in image.info:
            image = image.convert("RGBA")
        return image.convert("L")

    def _filter(self, image: Image.Image, img_filter: type[ImageFilter.Filter] = ImageFilter.FIND_EDGES) -> Image.Image:
        """Applies the filter provided to the image and returns the results.

        Parameters
        ----------
        image : :class:`Image.Image`
            PIL Image.
        img_filter : :class:`ImageFilter.Filter`, optional
            PIL Image Filter, by default ImageFilter.FIND_EDGES.

        Returns
        -------
        :class:`Image.Image`
            Filtered PIL Image.

        """
        return image.filter(filter=img_filter)

    def _image_resize(
        self,
        source: Image.Image,
        comparison: Optional[Image.Image] = None,
        sampling: Resampling = Resampling.BICUBIC,
        scale_percent: int = 50,
        image_size: Optional[tuple[int, int]] = (500, 500),
    ) -> tuple[Image.Image, Optional[Image.Image]]:
        """Resizes the source image and resizes the comparison image to the same resolution as the source.

        `**THIS MUST BE BEFORE _filter or it will saturate the white.**`

        This can be run solo; to resize the `source` parameter.

        Parameters
        ----------
        source : :class:`Image.Image`
            PIL Image.
        comparison : :class:`Optional[Image.Image]`, optional
            PIL Image, the image to scale down, by default `None`.
        sampling : :class:`Resampling`, optional
            PIL Resampling, by default Resampling.BICUBIC.
        scale_percent : :class:`int`, optional
            The percentage to resize the image when `image_size` is `None`, by default 50.
        image_size : :class:`Optional[tuple[int, int]]`, optional
            The dimensions to scale the image down (or up) to, set to `None` to use source image dimensions, by default (500, 500).

        Returns
        -------
        :class:`tuple[Image.Image, Optional[Image.Image]]`
            Resized PIL Images.

        """
        if image_size is None:
            dimensions: tuple[int, int] = (
                int(source.height * (scale_percent / 100)),
                int(source.width * (scale_percent / 100)),
            )
        else:
            dimensions = image_size

        source = source.resize(size=dimensions, resample=sampling)
        if comparison is not None:
            comparison = comparison.resize(size=dimensions, resample=sampling)
            return source, comparison
        return source, None

    def _edge_detect(self, image: Image.Image) -> Optional[list[tuple[int, int]]]:
        """Retrieves all our pixel data of the Image.

        Then iterates from 0,0 looking for a pixel value above or equal to our `line_detect` value.
        When a pixel value high enough has been found it is added to our array.

        Parameters
        ----------
        image : :class:`Image.Image`
            PIL Image.

        Returns
        -------
        :class:`Optional[list[tuple[int, int]]]`
            List of (X,Y) cords.

        Raises
        ------
        RuntimeError
            We ran into an error handling getdata().
        ValueError
            We failed to get any data from the image.

        """
        edges: list[tuple[int, int]] = []

        pixels = image.getdata()
        if isinstance(pixels, DeferredError):
            msg = f"We ran into an error handling the image. | {pixels.ex}"
            raise RuntimeError(msg)  # noqa: TRY004
        if pixels is None:
            msg = "We failed to get any data from the image."
            raise ValueError(msg)
        for x in range(len(pixels)):
            if pixels[x] >= self._line_detect:
                edges.append((int(x % image.width), int(x / image.width)))  # noqa: PERF401

        return edges

    def _pixel_comparison(self, image: Image.Image, cords: tuple[int, int]) -> bool:
        """Uses (X,Y) cords to check a pixel if its above or equal to our `line_detect` value.

        Parameters
        ----------
        image : :class:`Image.Image`
            PIL Image.
        cords : :class:`tuple[int, int]`
            X,Y coordinates.

        Returns
        -------
        :class:`bool`
            `True` if the pixel value is higher than our `line_detect` value else `False`.

        Raises
        ------
        ValueError
            Coordinate value out of bounds.

        """
        if cords[0] >= image.width or cords[0] < 0:
            msg = f"You provided a X value that is out of bounds. Value: {cords[0]} - Limit: {image.width}"
            raise ValueError(msg)
        if cords[1] >= image.height or cords[1] < 0:
            msg = f"You provided a Y value that is out of bounds. Value: {cords[1]} - Limit: {image.height}"
            raise ValueError(msg)
        res = image.getpixel(cords)
        return isinstance(res, int) and res >= self._line_detect

    def _pixel_nearmatch(self, image: Image.Image, cords: tuple[int, int], distance: int = 3) -> bool:
        """Will search a radius around (X,Y) cords.

        Based upon the provided distance value looking for a pixel value above our `line_detect` value.

        Parameters
        ----------
        image : :class:`Image.Image`
            PIL Image.
        cords : :class:`tuple[int, int]`
            X,Y coordinates.
        distance : :class:`int`, optional
            Radius from (X,Y), by default 3.

        Returns
        -------
        :class:`bool`
            `True` if the pixel value is higher than our `line_detect` value else `False`.

        """
        for y in range(-distance, distance + 1):
            res_y: int = cords[1] + y
            if res_y >= image.height or res_y < 0:
                continue

            for x in range(-distance, distance + 1):
                res_x: int = cords[0] + x
                if res_x >= image.width or res_x < 0:
                    continue

                res = image.getpixel((res_x, res_y))
                if isinstance(res, int) and res >= self._line_detect:
                    return True

        return False

    def compare(self, source: Image.Image, comparison: Image.Image, resize_dimensions: Optional[tuple[int, int]] = (500, 500)) -> bool:
        """Automates the edge detection of our source image against our comparison image to see if the images are "similar".

        Parameters
        ----------
        source : :class:`Image.Image`
            PIL Image.
        comparison : :class:`Image.Image`
            PIL Image.
        resize_dimensions : :class:`Optional[tuple[int, int]]`, optional
            The dimensions to scale the image down (or up) to, set to `None` to use source image dimensions, by default (500, 500).

        Returns
        -------
        :class:`bool`
            `True` if the resulting image has enough matches over our `match_percent`.

        """
        results_array: list[bool] = []
        stime: float = time.time()

        # We need to convert both images to GrayScale and run PIL Find Edges filter.
        source = self._convert(image=source)
        comparison = self._convert(image=comparison)

        # We need to make our source and comparison image match resolutions.
        # We also scale them down to help processing speed.
        res_source, res_comparison = self._image_resize(source=source, comparison=comparison, image_size=resize_dimensions)
        if res_comparison is not None:
            source = self._filter(image=res_source)
            comparison = self._filter(image=res_comparison)

        # We find all our edges, append any matches above our pixel threshold; otherwise we attempt to do a near match search.
        # After we have looked at both options; we append our bool result into our array and decide if the matches are above the threshold.
        edges: Optional[list[tuple[int, int]]] = self._edge_detect(image=source)
        if edges is None or len(edges) == 0:
            return False

        step: int = int(len(edges) / (len(edges) * (self._sample_percent / 100)))
        for pixel in range(0, len(edges), step):
            res: bool = self._pixel_comparison(image=comparison, cords=edges[pixel])
            if res is False:
                res = self._pixel_nearmatch(image=comparison, cords=edges[pixel])
            results_array.append(res)

        self._p_match = int((sum(results_array) / len(results_array)) * 100)
        self._etime = time.time() - stime
        return self._p_match >= self._match_percent


# TODO: Improve the filtering; still making mistakes.
def link_label(text: str) -> str:
    """Escape a masked link's label so brackets inside it do not close the link early.

    Reddit titles are full of `[OC]` and `[Serious]` tags, and an unescaped `]` ends the label early.

    Parameters
    ----------
    text : :class:`str`
        The title, or any other string being used as the label of a `[label](url)`.

    Returns
    -------
    :class:`str`
        The same string with `[` and `]` backslash escaped.

    """
    return text.replace("[", "\\[").replace("]", "\\]")


# Unused since the crawler posts remote URLs instead of attachments.
# def media_filename(img_url: str) -> str:
#     # A media gallery item is served off the attachment's name, so it needs a real extension.
#     suffix: str = Path(img_url.split(sep="?", maxsplit=1)[0]).suffix.lower()
#     return f"image{suffix}" if suffix in IMAGE_SUFFIXES else "image.png"


class RedditPostContainer(KumaContainer):
    """Everything from a Reddit Post, turned into a re-usable :class:`RedditPostContainer` object that supports pagination."""

    __slots__ = (
        "ai_flair",
        "ai_score",
        "artist",
        "created",
        "first_post_url",
        "img_info",
        "media",
        "permalink",
        "previous_post_url",
        "source_url",
        "sub",
        "title",
    )
    default_color: Color = discord.Color.orange()
    """Default to :class:`discord.Color.orange()`."""

    view: KumaLayoutView

    def __init__(
        self,
        sub: str,
        title: str,
        permalink: str,
        created: datetime,
        media: str,
        img_info: Optional[ImageInfo] = None,
        first_post_url: Optional[str] = None,
        previous_post_url: Optional[str] = None,
        ai_flair: bool = False,
        ai_score: Optional[float] = None,
        artist: Optional[str] = None,
        source_url: Optional[str] = None,
        *children: discord.ui.Item[V],
        **kwargs: Unpack[ContainerParams],
    ) -> None:
        self.sub: str = sub
        self.title: str = title
        self.permalink: str = permalink
        self.media: str = media
        self.created: datetime = created
        self.img_info: Optional[ImageInfo] = img_info
        self.first_post_url: Optional[str] = first_post_url
        self.previous_post_url: Optional[str] = previous_post_url
        self.ai_flair: bool = ai_flair
        self.ai_score: Optional[float] = ai_score
        self.artist: Optional[str] = artist
        self.source_url: Optional[str] = source_url

        if kwargs.get("accent_color") is None and kwargs.get("accent_colour") is None:
            kwargs["accent_color"] = self.default_color

        super().__init__(*children, include_footer=True, **kwargs)

    async def populate(self) -> None:
        """Build the post body once mounted, then :meth:`~KumaContainer._prepare` adds the footer."""
        self.add_title(f"[{link_label(self.title[:TITLE_LIMIT])}]({self.permalink})")
        self.add_item(self._details())
        links: Optional[discord.ui.TextDisplay] = self._links()

        if links is not None:
            self.add_item(links)

        self.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(self.media)))

    def _details(self) -> discord.ui.TextDisplay:
        """The subtext line under the title, with the subreddit, the post age and the image size."""
        assert self.view.cog  # noqa: S101 | We know
        parts: list[str] = [
            f"{self.view.cog.unicode.right_hook_arrow} [/r/{self.sub}]({REDDIT_BASE_URL}/r/{self.sub}/new/)",
            f"<t:{int(self.created.timestamp())}:R>",
        ]

        if self.img_info is not None and self.img_info.width and self.img_info.height:
            parts.append(f"{self.img_info.width}x{self.img_info.height}")

        # Danbooru knows who drew it, the name links to the Danbooru post.
        if self.artist is not None and self.source_url is not None:
            parts.append(f"Art by [{link_label(self.artist)}]({self.source_url})")

        # The poster flaired it as AI, so our tag leads the line.
        if self.ai_flair is True:
            parts.insert(0, self.view.cog.emoji_table.ai_tag)
        # A detector called it AI, the tag says how sure the detector was.
        elif self.ai_score is not None and self.ai_score > AI_SCORE:
            parts.insert(0, f"{self.view.cog.emoji_table.ai_tag} {self.ai_score:.0%}")

        return discord.ui.TextDisplay(f"-# {f' {self._middle_dot} '.join(parts)}")

    def _links(self) -> Optional[discord.ui.TextDisplay]:
        """The jump links back through the day's posts.

        Returns
        -------
        :class:`Optional[discord.ui.TextDisplay]`
            The links line, or `None` if the crawler hasn't sent any posts yet.
            - A :class:`discord.ui.TextDisplay` can't carry empty content.

        """
        links: list[str] = []
        if self.first_post_url is not None:
            links.append(f"[First of the day]({self.first_post_url})")
        if self.previous_post_url is not None:
            links.append(f"[Previous post]({self.previous_post_url})")
        if not links:
            return None
        return discord.ui.TextDisplay(f" {self._middle_dot} ".join(links))

    def paginator_footer(self) -> Self:
        """Label gallery pagination as *Image*."""
        count: str = f"{self.view_pos + 1}/{self.view.c_length}"
        return self.add_item(discord.ui.TextDisplay(content=f"-# Image {count} {self._middle_dot} Kuma Kuma Bear"))

    @classmethod
    def from_row(cls, row: GalleryPageRow) -> RedditPostContainer:
        """Rebuild a page from its stored `gallery_page` row.

        Parameters
        ----------
        row : :class:`GalleryPageRow`
            The stored page, as returned by :meth:`RedditImageCrawler.get_gallery_pages`.

        Returns
        -------
        :class:`RedditPostContainer`
            The rebuilt page.

        """
        img_info: Optional[ImageInfo] = None
        if row["width"] and row["height"]:
            # The stored dimensions are display only, edge_res is a duplicate check result we don't store.
            img_info = ImageInfo(width=row["width"], height=row["height"], edge_res=False)

        return cls(
            sub=row["subreddit"],
            title=row["title"],
            permalink=row["permalink"],
            created=datetime.fromtimestamp(row["created"], tz=UTC),
            media=row["media_url"],
            img_info=img_info,
            first_post_url=row["first_post_url"],
            previous_post_url=row["previous_post_url"],
            ai_flair=bool(row["ai_flair"]),
            ai_score=row["ai_score"],
            artist=row["artist"],
            source_url=row["source_url"],
        )

    @classmethod
    def from_submission(
        cls,
        *,
        sub: str,
        submission: Submission,
        media: str,
        img_info: Optional[ImageInfo] = None,
        first_post_url: Optional[str] = None,
        previous_post_url: Optional[str] = None,
        ai_score: Optional[float] = None,
        artist: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> RedditPostContainer:
        """Build the render data from an asyncpraw Submission.

        Parameters
        ----------
        sub : :class:`str`
            The subreddit name the submission belongs to, without the leading `/r/`.
        submission : :class:`Submission`
            The asyncpraw Submission; provides the title, permalink and creation timestamp.
        media : :class:`str`
            The image to show, as a remote URL.
        img_info : :class:`Optional[ImageInfo]`, optional
            The resolution information of the image, by default `None`.
        first_post_url : :class:`Optional[str]`, optional
            A jump link to the first post sent today for this subreddit, by default `None`.
        previous_post_url : :class:`Optional[str]`, optional
            A jump link to the previous Discord message sent for this subreddit, by default `None`.
        ai_score : :class:`Optional[float]`, optional
            How likely a detector thinks the image is AI generated from 0 to 1, by default `None`.
        artist : :class:`Optional[str]`, optional
            The artist as Danbooru names them, by default `None`.
        source_url : :class:`Optional[str]`, optional
            The Danbooru post the image was found as, by default `None`.

        Returns
        -------
        :class:`RedditPostContainer`
            The populated render data.

        """
        return cls(
            sub=sub,
            title=submission.title,
            permalink=f"{REDDIT_BASE_URL}{submission.permalink}",
            created=submission.created_datetime,
            media=media,
            img_info=img_info,
            first_post_url=first_post_url,
            previous_post_url=previous_post_url,
            ai_flair=(submission.link_flair_text or "").strip().lower() in AI_FLAIRS,
            ai_score=ai_score,
            artist=artist,
            source_url=source_url,
        )


class RedditGalleryView(KumaLayoutView):
    """A crawler gallery whose page turns outlive the bot process.

    Pages are rebuilt from the `gallery_page` table by :meth:`RedditImageCrawler.on_gallery_page`,
    so a restart does not break an old post.

    .. note::
        The navigation buttons are plain :class:`discord.ui.Button` with no callback. Each one carries
        its page in its `custom_id` and the cog's listener does the work. A :class:`NavButton` callback
        would handle the click a second time.

    """

    async def page_turn(self, interaction: discord.Interaction, step: int) -> None:  # noqa: ARG002
        """Not used, :meth:`RedditImageCrawler.on_gallery_page` handles page turns for this view.

        The inherited version expects :class:`NavButton` state this view never builds, so it would raise.

        Parameters
        ----------
        interaction : :class:`discord.Interaction`
            The component interaction; unused.
        step : :class:`int`
            The offset that would have been applied; unused.

        """
        LOGGER.warning("<%s.%s> | Page turns are handled by the cog listener.", __class__.__name__, "page_turn")

    def navigation_row(self) -> discord.ui.ActionRow[KumaLayoutView]:
        """Build the paging row, each button names the page it renders in its `custom_id`.

        Returns
        -------
        :class:`discord.ui.ActionRow`
            The row holding the paging buttons.

        """
        return discord.ui.ActionRow(
            discord.ui.Button(
                style=discord.ButtonStyle.blurple,
                label="Previous",
                emoji="\U00002b05",
                disabled=self.indx == 0,
                custom_id=f"{GALLERY_PAGE_PREFIX}{max(self.indx - 1, 0)}",
            ),
            discord.ui.Button(
                style=discord.ButtonStyle.blurple,
                label="Next",
                emoji="\U000027a1",
                disabled=self.indx == self.c_length - 1,
                custom_id=f"{GALLERY_PAGE_PREFIX}{min(self.indx + 1, self.c_length - 1)}",
            ),
        )


class RedditImageCrawler(Cog):
    """Reddit Subreddit Image Crawler.

    Periodically crawls configured subreddits for new image submissions,
    filters out duplicates via sha256 hashing and (optionally) pixel edge comparison,
    then delivers each post as a :class:`RedditPostContainer` through its mapped Discord webhook.
    """

    _reddit: asyncpraw.Reddit

    def __init__(self, bot: Kuma_Kuma) -> None:
        super().__init__(bot=bot)
        self.file_dir: Path = Path(__file__).parent

        self.interrupt_loop: bool = False
        self.delay_loop: float = 1

        # Used to keep track of edits to the DB to prevent un-needed DB lookups on submissions.
        self.recent_edit: bool = False

        # Image hash and URL storage.
        self.json: Path = self.file_dir.joinpath("reddit.json")
        self.url_list: set[str] = set()  # Recently sent URLs.
        self.hash_list: set[str] = set()  # Recently hashed images.
        self.phash_list: set[str] = set()  # Perceptual hashes for encoding-agnostic dedupe.
        self.url_prefixes: tuple[str, ...] = ("http://", "https://")

        # Edge Detection comparison.
        self.array_bin: Path = self.file_dir.joinpath("reddit_array.bin")
        self.pixel_cords_array: list[bytes] = []
        self.image_comp: ImageComparison = ImageComparison()

        # This is how many posts in each subreddit the script will look back.
        # By default the subreddit script looks at subreddits in `NEW` listing order.
        self.submission_limit: int = 30
        self.subreddits: list[SubRedditTable] = []
        self.webhooks: list[Webhook] = []

        self.last_check: datetime = datetime.now(tz=UTC)

        # Tracks the first post sent per subreddit each day for the post jump links.
        self.daily_first_post: dict[str, tuple[date, str]] = {}
        # Tracks the last Discord message sent per subreddit for the post jump links.
        self.last_message_jump: dict[str, str] = {}

        # This forces the timezone to change based upon your OS for better readability in logs.
        # This script uses `UTC` for functionality purposes.
        self.system_tz: tzinfo = tzlocal.get_localzone()

        # Purely used to fill out the user_agent parameter of PRAW.
        self.sys_os: str = sys.platform.title()
        # Used on our aiohttp session, some image hosts reject the default aiohttp agent.
        self.user_agent: str = UserAgent().chrome

        # Default value; change in `reddit_cog.ini`.
        self.user_name: str = "Reddit Crawler"

        # The Danbooru lookup and the AI detectors are optional, `_ini_load` builds them.
        self.danbooru: Optional[Danbooru] = None
        self.detectors: Optional[DetectorChain] = None
        # What is turned on, `_load_settings` reads the saved values over these.
        self.settings: CrawlerSettings = {"ai_detect": True, "danbooru": True, "original": True}

    def crawler_webhook_ids(self) -> set[int]:
        """The Discord IDs of the webhooks the crawler posts through.

        The database stores a webhook's URL and row ID, neither of which is the snowflake a message
        carries in `Message.webhook_id`. The ID is the second to last path segment of the URL, so we
        read it from there.

        Returns
        -------
        :class:`set[int]`
            Every webhook ID the crawler knows about; empty when none are configured.

        """
        ids: set[int] = set()
        for webhook in self.webhooks:
            segments: list[str] = webhook["url"].rstrip("/").split("/")
            if len(segments) >= 2 and segments[-2].isdigit():
                ids.add(int(segments[-2]))
        return ids

    async def cog_load(self) -> None:
        """Creates the Sqlite tables if not present.

        Gets settings from `reddit_cog.ini`.

        Creates `reddit.json` if not present and gets our URL and Hash lists.

        Creates our subreddit list and starts the scrape loop.
        """
        async with self.bot.pool.acquire() as conn:
            await conn.execute(SUBREDDIT_SETUP_SQL)
            await conn.execute(WEBHOOK_SETUP_SQL)
            await conn.execute(METRICS_SETUP_SQL)
            await conn.execute(METRICS_INDEX_SQL)
            await conn.execute(GALLERY_SETUP_SQL)
            await conn.execute(IMAGE_REPORT_SETUP_SQL)
            await conn.execute(SETTING_SETUP_SQL)
            # A table made before a column was added gets it here.
            for table, added in (("gallery_page", GALLERY_ADDED_COLUMNS), ("subreddit", SUBREDDIT_ADDED_COLUMNS)):
                columns: list[Row] = await conn.fetchall(f"""PRAGMA table_info({table})""")
                known: set[str] = {column["name"] for column in columns}
                for name, kind in added.items():
                    if name not in known:
                        await conn.execute(f"""ALTER TABLE {table} ADD COLUMN {name} {kind}""")
                        LOGGER.info(
                            "<%s.%s> | Added a missing column. | Table: %s | Column: %s", __class__.__name__, "cog_load", table, name
                        )

                # The run counts start from the runs we have stored. This waits for the loop, it fills in `last_crawl` too.
                if "crawl_runs" in added and "crawl_runs" not in known:
                    await conn.execute(CRAWL_RUNS_BACKFILL_SQL)

        # self._sessions = aiohttp.ClientSession(headers={"User-Agent": self.user_agent})

        # Grab our PRAW settings.
        await self._ini_load()
        await self._load_settings()
        # Grab our hash/url DB.
        try:
            self.last_check = self.json_load()
        except (OSError, json.JSONDecodeError, KeyError, ValueError) as e:
            LOGGER.warning("<%s.%s> | Failed to load %s, using the current time | Error: %s", __class__.__name__, "cog_load", self.json, e)
            self.last_check = datetime.now(tz=UTC)

        self.subreddits = await self._get_all_subreddits()

        if xy_binfind is None:
            LOGGER.warning(
                "<%s.%s> | `xy_binfind` is not installed, edge comparison is disabled and we only use sha256 hashing.",
                __class__.__name__,
                "cog_load",
            )
        else:
            # Load our array data.
            await self.read_array()

        if self.check_loop.is_running() is False:
            LOGGER.info(
                "<%s.%s> | Starting our Crawler Loop | Interval: %s minutes", __class__.__name__, "cog_load", self.check_loop.minutes
            )
            self.check_loop.start()

    async def cog_unload(self) -> None:
        """Saves our URL and hash lists.

        Stops our scrape loop if running and closes any open connections.
        """
        self.json_save()
        if xy_binfind is not None:
            await self.save_array()
        await self._reddit.close()
        if self.check_loop.is_running() is True:
            self.check_loop.cancel()

    async def _ini_load(self) -> None:
        """Gets the Reddit login information and additional settings from `.local.ini`.

        Raises
        ------
        FileNotFoundError
            If `.local.ini` does not exist in the extensions directory.

        """
        _setting_file: Path = self.file_dir.parent.joinpath(".local.ini")
        if _setting_file.is_file() is False:
            msg = f"Failed to load `{_setting_file}`; the file does not exist."
            raise FileNotFoundError(msg)

        settings = ConfigParser(converters={"list": lambda setting: [value.strip() for value in setting.split(",")]})
        settings.read(_setting_file.as_posix())
        # PRAW SETTINGS
        _reddit_secret: str = settings.get("REDDIT", "secret")
        _reddit_client_id: str = settings.get("REDDIT", "client_id")
        _reddit_username: str = settings.get("REDDIT", "username")
        _reddit_password: str = settings.get("REDDIT", "password")

        # CONFIG
        # _temp_name: str = settings.get("CONFIG", "username")
        # if len(_temp_name):
        #     self.user_name = _temp_name

        self._reddit = asyncpraw.Reddit(
            client_id=_reddit_client_id,
            client_secret=_reddit_secret,
            password=_reddit_password,
            user_agent=f"{self.sys_os}:kuma_kuma.reddit_is:v2 (by /u/{_reddit_username})",
            username=_reddit_username,
        )

        # Each stays `None` without its keys, and the crawler posts as it did before.
        self.danbooru = load_danbooru(settings=settings, session=self.bot.session)
        self.detectors = load_chain(settings=settings, session=self.bot.session)
        # The default for a feature nobody has changed with `crawler_settings` yet.
        self.settings["original"] = settings.getboolean("DANBOORU", "use_original", fallback=True)

    async def _load_settings(self) -> None:
        """Read the saved feature toggles over :attr:`settings`."""
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall("""SELECT name, enabled FROM crawler_setting""")

        for row in res:
            if row["name"] in self.settings:
                self.settings[row["name"]] = bool(row["enabled"])

    async def _set_setting(self, name: Literal["ai_detect", "danbooru", "original"], enabled: bool) -> None:
        """Turn a feature on or off for every subreddit, and keep it that way after a restart."""
        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO crawler_setting (name, enabled) VALUES(?, ?)
                ON CONFLICT(name) DO UPDATE SET enabled = excluded.enabled""",
                name,
                enabled,
            )
        self.settings[name] = enabled

    def json_load(self) -> datetime:
        """Loads our last_check, url_list, hash_list and phash_list from `reddit.json`.

        Otherwise creates the file and sets our initial last_check time.

        Returns
        -------
        :class:`datetime`
            The last check value from the json file, otherwise the current time.

        """
        last_check: datetime = datetime.now(tz=UTC)

        if self.json.is_file() is False:
            self.json_save()
            return last_check

        with self.json.open() as jfile:
            data: JSONTyped = json.load(jfile)

        if "last_check" in data:
            last_check = datetime.fromtimestamp(data["last_check"], tz=UTC)

        if "url_list" in data:
            self.url_list = set(data["url_list"])

        if "hash_list" in data:
            self.hash_list = set(data["hash_list"])

        if "phash_list" in data:
            self.phash_list = set(data["phash_list"])

        if "last_message_jump" in data:
            self.last_message_jump = dict(data["last_message_jump"])

        return last_check

    def json_save(self) -> None:
        """Saves our last_check, url_list, hash_list and phash_list to `reddit.json`.

        We generate an upper limit of the lists based upon the number of subreddits times the submission search limit;
        this allows for configuration changes without having to re-scale the limit of the lists.
        """
        limiter: int = (len(self.subreddits) * self.submission_limit) * 3

        # Sets don't support slicing, so we pop arbitrary entries when over the limit.
        while len(self.url_list) > limiter:
            self.url_list.pop()

        while len(self.hash_list) > limiter:
            self.hash_list.pop()

        while len(self.phash_list) > limiter:
            self.phash_list.pop()

        data: JSONTyped = {
            "last_check": self.last_check.timestamp(),
            "url_list": list(self.url_list),
            "hash_list": list(self.hash_list),
            "phash_list": list(self.phash_list),
            "last_message_jump": self.last_message_jump,
        }
        with self.json.open("w") as jfile:
            json.dump(data, jfile)

    async def autocomplete_subreddit(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:  # noqa: ARG002
        """Autocomplete for the subreddit name from the database."""
        return [
            app_commands.Choice(name=subreddit["subreddit"], value=subreddit["subreddit"])
            for subreddit in self.subreddits
            if current.lower() in subreddit["subreddit"].lower()
        ][:25]

    async def autocomplete_webhook(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:  # noqa: ARG002
        """Autocomplete for the webhook name from the database."""
        return [
            app_commands.Choice(name=webhook["name"], value=webhook["name"])
            for webhook in self.webhooks
            if current.lower() in webhook["name"].lower()
        ][:25]

    @tasks.loop(minutes=5, reconnect=True)
    async def check_loop(self) -> None:
        """Crawl subreddits for new images and refresh autocomplete data."""
        # Helps keep our Autocomplete up to date. Beats calling it every time the slash command runs.
        if self.recent_edit is True:
            self.subreddits = await self._get_all_subreddits()
            self.webhooks = await self._get_all_webhooks()
            self.recent_edit = False

        if len(self.subreddits) == 0:
            LOGGER.warning("<%s.%s> | No Subreddits found...", __class__.__name__, "check_loop")
            return

        try:
            count: int = await self.subreddit_media_handler(last_check=self.last_check)

        except Exception as e:
            count = 0
            LOGGER.exception("<%s.%s> | Exception in the media handler.", __class__.__name__, "check_loop", exc_info=e)

        self.last_check = datetime.now(tz=UTC)
        self.json_save()
        if xy_binfind is not None:
            await self.save_array()

        pruned: int = await self.prune_galleries()
        if pruned:
            LOGGER.debug("<%s.%s> | Pruned %s stale gallery page(s).", __class__.__name__, "check_loop", pruned)

        pruned = await self.prune_metrics()
        if pruned:
            LOGGER.info("<%s.%s> | Pruned %s crawl run(s) that saw no posts.", __class__.__name__, "check_loop", pruned)

        if count >= 1:
            LOGGER.debug("<%s.%s> | Finished sending %s %s.", __class__.__name__, "check_loop", count, "Images" if count > 1 else "Image")
        else:
            LOGGER.debug("<%s.%s> | No new Images to send.", __class__.__name__, "check_loop")

    @check_loop.before_loop
    async def before_check_loop(self) -> None:
        """Wait for the bot to be ready before starting the crawler."""
        await self.bot.wait_until_ready()

    @commands.Cog.listener("on_interaction")
    async def on_gallery_page(self, interaction: discord.Interaction) -> None:
        """Turn a crawler gallery to the page named by the pressed button's `custom_id`.

        The pages are read back from the database, so an old post still turns after a restart.

        .. note::
            Anyone who can see the post can turn it, and the turn edits the message for everyone.
            This listener bypasses :meth:`KumaLayoutView.interaction_check`, so any gate on who may
            page belongs here.

        Parameters
        ----------
        interaction : :class:`discord.Interaction`
            The component interaction; ignored unless its `custom_id` matches :attr:`GALLERY_PAGE_REGEX`.

        """
        if interaction.type is not discord.InteractionType.component or interaction.message is None:
            return

        custom_id: str = str((interaction.data or {}).get("custom_id", ""))
        match: Optional[re.Match[str]] = GALLERY_PAGE_REGEX.fullmatch(custom_id)
        if match is None:
            return

        rows: list[GalleryPageRow] = await self.get_gallery_pages(message_id=interaction.message.id)
        if not rows:
            await interaction.response.send_message(
                content=f"That gallery is too old for me to page through anymore. {self.emoji_table.kuma_tear}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return

        containers: list[RedditPostContainer] = [RedditPostContainer.from_row(row) for row in rows]
        view: RedditGalleryView = await RedditGalleryView(cog=self, owner=self.bot.user, timeout=None).add_containers(
            containers,
            position=int(match.group("POSITION")),
        )
        await interaction.response.edit_message(view=view)

    async def _get_subreddit(self, name: str) -> Optional[Row]:
        """Get a Row from the Subreddit Table.

        Parameters
        ----------
        name : :class:`str`
            Name of the Subreddit.

        Returns
        -------
        :class:`Optional[Row]`
            Row['id', 'name', 'webhook_id'], otherwise `None`.

        """
        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone("""SELECT id, name, webhook_id FROM subreddit WHERE name = ?""", name)

    async def _add_subreddit(self, name: str) -> Optional[Row]:
        """Add a Row to the Subreddit Table.

        Parameters
        ----------
        name : :class:`str`
            Name of the Subreddit.

        Returns
        -------
        :class:`Optional[Row]`
            Row['id', 'name', 'webhook_id'], otherwise `None` if the Subreddit already exists.

        """
        res: Optional[Row] = await self._get_subreddit(name=name)
        if res is not None:
            return None
        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone("""INSERT INTO subreddit(name) VALUES(?) ON CONFLICT(name) DO NOTHING RETURNING *""", name)

    async def _del_subreddit(self, name: str) -> Optional[int]:
        """Delete a Row from the Subreddit Table.

        Parameters
        ----------
        name : :class:`str`
            Name of the Subreddit.

        Returns
        -------
        :class:`Optional[int]`
            Row count, otherwise `None` if the Subreddit does not exist.

        """
        res: Optional[Row] = await self._get_subreddit(name=name)
        if res is None:
            return None
        async with self.bot.pool.acquire() as conn:
            cur = await conn.execute("""DELETE FROM subreddit WHERE name = ?""", name)
            return cur.get_cursor().rowcount

    async def _get_all_subreddit_names(self) -> list[str]:
        """Gets all Subreddit names from the Subreddit Table.

        Returns
        -------
        :class:`list[str]`
            A list of Subreddit names; empty if no entries exist.

        """
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall("""SELECT name FROM subreddit""")
            return [entry["name"] for entry in res]

    async def _get_all_subreddits(self) -> list[SubRedditTable]:
        """Gets all Row entries of the Subreddit Table with their mapped webhook info.

        Returns
        -------
        :class:`list[SubRedditTable]`
            An empty list if no entries are in the Subreddit table.

        """
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall(
                """SELECT s.name AS subreddit, COALESCE(w.url, '') AS webhook_url, COALESCE(w.name, '') AS webhook_name,
                s.ai_detect, s.danbooru
                FROM subreddit s LEFT JOIN webhook w ON s.webhook_id = w.id""",
            )
        return [
            SubRedditTable(
                subreddit=row["subreddit"],
                webhook_url=row["webhook_url"],
                webhook_name=row["webhook_name"],
                ai_detect=bool(row["ai_detect"]),
                danbooru=bool(row["danbooru"]),
            )
            for row in res
        ]

    async def _update_subreddit(self, name: str, webhook: Union[int, str]) -> Optional[Row]:
        """Update a Subreddit Row `webhook_id` value.

        Parameters
        ----------
        name : :class:`str`
            Name of the Subreddit.
        webhook : :class:`Union[int, str]`
            Webhook name, url, ID or the string "none" to unset.

        Returns
        -------
        :class:`Optional[Row]`
            Row['id', 'name', 'webhook_id'], otherwise `None`.

        """
        res: Optional[Row] = await self._get_subreddit(name=name)
        if res is None:
            return None

        webhook_id: Optional[int] = None
        if not (isinstance(webhook, str) and webhook.lower() == "none"):
            wh_res: Optional[Row] = await self._get_webhook(arg=webhook)
            if wh_res is None:
                return None
            webhook_id = wh_res["id"]

        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone("""UPDATE subreddit SET webhook_id = ? WHERE name = ? RETURNING *""", webhook_id, name)

    async def _set_subreddit_feature(self, name: str, feature: Literal["ai_detect", "danbooru"], enabled: bool) -> Optional[Row]:
        """Turn a feature on or off for one subreddit.

        Parameters
        ----------
        name : :class:`str`
            Name of the Subreddit.
        feature : :class:`Literal["ai_detect", "danbooru"]`
            The feature to change.
        enabled : :class:`bool`
            If the feature runs for the subreddit or not.

        Returns
        -------
        :class:`Optional[Row]`
            The updated Row, `None` if the subreddit is not in the database.

        """
        async with self.bot.pool.acquire() as conn:
            if feature == "ai_detect":
                return await conn.fetchone("""UPDATE subreddit SET ai_detect = ? WHERE name = ? RETURNING *""", enabled, name)
            return await conn.fetchone("""UPDATE subreddit SET danbooru = ? WHERE name = ? RETURNING *""", enabled, name)

    async def _get_webhook(self, arg: Union[str, int, None]) -> Optional[Row]:
        """Lookup a Row in the Webhook Table.

        Parameters
        ----------
        arg : :class:`Union[str, int, None]`
            Supports webhook name, id or url queries.

        Returns
        -------
        :class:`Optional[Row]`
            Row['name', 'id', 'url'], otherwise `None`.

        """
        if arg is None:
            return None
        async with self.bot.pool.acquire() as conn:
            if isinstance(arg, int):
                return await conn.fetchone("""SELECT name, id, url FROM webhook WHERE id = ?""", arg)
            if arg.startswith("http"):
                return await conn.fetchone("""SELECT name, id, url FROM webhook WHERE url = ?""", arg)
            return await conn.fetchone("""SELECT name, id, url FROM webhook WHERE name = ?""", arg)

    async def _add_webhook(self, name: str, url: str) -> Optional[Row]:
        """Add a Webhook Row, or re-point an existing name at a new URL.

        An existing `url` is returned as is. A new `url` is inserted, or replaces the URL of an
        existing `name`. The row keeps its `id`, so every Subreddit mapped to that name follows it.

        Parameters
        ----------
        name : :class:`str`
            A string to represent the Webhook URL in the table.
        url : :class:`str`
            Discord webhook URL.

        Returns
        -------
        :class:`Optional[Row]`
            Row['id', 'name', 'url'] as stored, or the existing row if `url` was already present.

        """
        # The webhook URL is already stored, possibly under another name, so leave it be.
        # The INSERT below would also trip the UNIQUE(url) constraint.
        res: Optional[Row] = await self._get_webhook(arg=url)
        if res is not None:
            return res
        # A new URL, so insert it or point an existing name at it.
        # The row keeps its id, so any mapped subreddits keep their link.
        async with self.bot.pool.acquire() as conn:
            return await conn.fetchone(
                """INSERT INTO webhook(name, url) VALUES(?, ?)
                   ON CONFLICT(name) DO UPDATE SET url = excluded.url RETURNING *""",
                name,
                url,
            )

    async def _del_webhook(self, arg: Union[int, str]) -> Optional[int]:
        """Delete a Row matching the arg from the Webhook Table.

        Converts string numbers into `ints` if they are digits and
        unsets the `webhook_id` of any Subreddit Rows using it.

        Parameters
        ----------
        arg : :class:`Union[int, str]`
            Supports Webhook ID, Name or URL.

        Returns
        -------
        :class:`Optional[int]`
            Row count, otherwise `None` if the Webhook does not exist.

        """
        if isinstance(arg, str) and arg.isdigit():
            arg = int(arg)
        res: Optional[Row] = await self._get_webhook(arg=arg)
        if res is None:
            return None
        async with self.bot.pool.acquire() as conn:
            await conn.execute("""UPDATE subreddit SET webhook_id = ? WHERE webhook_id = ?""", None, res["id"])
            cur = await conn.execute("""DELETE FROM webhook WHERE id = ?""", res["id"])
            return cur.get_cursor().rowcount

    async def _get_all_webhooks(self) -> list[Webhook]:
        """Gets all Webhook Table Rows.

        Returns
        -------
        :class:`list[Webhook]`
            Structured as `[{"name": str, "url": str, "id": int}]`; empty if no entries exist.

        """
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall("""SELECT name, id, url FROM webhook""")
            return [Webhook(name=entry["name"], url=entry["url"], id=entry["id"]) for entry in res]

    async def _add_gallery_pages(self, message_id: int, containers: Sequence[RedditPostContainer]) -> None:
        """Store a sent gallery's pages so they can be rebuilt after a restart.

        Parameters
        ----------
        message_id : :class:`int`
            The Discord message the gallery was sent as.
        containers : :class:`Sequence[RedditPostContainer]`
            The gallery pages, in display order.

        """
        rows: list[tuple[object, ...]] = [
            (
                message_id,
                position,
                container.sub,
                container.title,
                container.permalink,
                container.created.timestamp(),
                container.media,
                None if container.img_info is None else container.img_info.width,
                None if container.img_info is None else container.img_info.height,
                container.first_post_url,
                container.previous_post_url,
                container.ai_flair,
                container.ai_score,
                container.artist,
                container.source_url,
            )
            for position, container in enumerate(containers)
        ]
        async with self.bot.pool.acquire() as conn:
            await conn.executemany(
                """INSERT INTO gallery_page
                (message_id, position, subreddit, title, permalink, created, media_url, width, height, first_post_url, previous_post_url,
                ai_flair, ai_score, artist, source_url)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(message_id, position) DO NOTHING""",
                rows,
            )

    async def get_gallery_pages(self, message_id: int) -> list[GalleryPageRow]:
        """Gets a sent gallery's stored pages in display order.

        Parameters
        ----------
        message_id : :class:`int`
            The Discord message the gallery was sent as.

        Returns
        -------
        :class:`list[GalleryPageRow]`
            The pages; empty when the gallery is unknown or has been pruned.

        """
        async with self.bot.pool.acquire() as conn:
            res: list[Row] = await conn.fetchall(
                """SELECT message_id, position, subreddit, title, permalink, created, media_url, width, height,
                first_post_url, previous_post_url, ai_flair, ai_score, artist, source_url
                FROM gallery_page WHERE message_id = ? ORDER BY position""",
                message_id,
            )
        return [
            GalleryPageRow(
                message_id=row["message_id"],
                position=row["position"],
                subreddit=row["subreddit"],
                title=row["title"],
                permalink=row["permalink"],
                created=row["created"],
                media_url=row["media_url"],
                width=row["width"],
                height=row["height"],
                first_post_url=row["first_post_url"],
                previous_post_url=row["previous_post_url"],
                ai_flair=row["ai_flair"],
                ai_score=row["ai_score"],
                artist=row["artist"],
                source_url=row["source_url"],
            )
            for row in res
        ]

    async def prune_galleries(self) -> int:
        """Drop stored pages for galleries older than :attr:`GALLERY_MAX_AGE_DAYS`.

        A snowflake sorts by creation time, so we compare the cutoff against `message_id` directly.

        Returns
        -------
        :class:`int`
            The number of rows removed.

        """
        cutoff: datetime = datetime.now(tz=UTC) - timedelta(days=GALLERY_MAX_AGE_DAYS)
        async with self.bot.pool.acquire() as conn:
            cur = await conn.execute("""DELETE FROM gallery_page WHERE message_id < ?""", discord.utils.time_snowflake(cutoff))
            return cur.get_cursor().rowcount

    async def prune_metrics(self) -> int:
        """Drop stored crawl runs that saw no posts, up to :attr:`METRICS_PRUNE_BATCH` at a time.

        A run like that is all zeros, so the totals in `crawler_stats` stay the same.
        The run count and the last run are kept on the `subreddit` table.

        Returns
        -------
        :class:`int`
            The number of rows removed.

        """
        async with self.bot.pool.acquire() as conn:
            cur = await conn.execute(
                """DELETE FROM crawler_metrics WHERE id IN (
                    SELECT id FROM crawler_metrics
                    WHERE posts_seen = 0 AND images_found = 0 AND duplicates_skipped = 0 AND webhooks_sent = 0
                    LIMIT ?)""",
                METRICS_PRUNE_BATCH,
            )
            return cur.get_cursor().rowcount

    async def process_subreddit_submissions(
        self,
        sub: str,
        order_type: Literal["New", "Hot", "Top"],
        count: Optional[int] = None,
        last_check: Optional[datetime] = None,
        retry: bool = True,
    ) -> list[tuple[Submission, str]]:
        """Gets a Subreddits Submissions in the provided listing order and returns any image urls found.

        Parameters
        ----------
        sub : :class:`str`
            The subreddit to check. Do not include the `/r/`. eg `NoStupidQuestions`.
        order_type : :class:`str`
            The subreddit listing order; either `New`, `Hot` or `Top`.
        count : :class:`Optional[int]`, optional
            The number of submissions to look back through, by default `submission_limit` (30).
        last_check : :class:`Optional[datetime]`, optional
            Ignore submissions created before this time, by default `None`.
        retry : :class:`bool`, optional
            If we wait out a Reddit rate limit and try the subreddit once more or not, by default True.

        Returns
        -------
        :class:`list[tuple[Submission, str]]`
            A list of Submission and image url pairs.

        """
        img_url_to_send: list[tuple[Submission, str]] = []

        if count is None:
            count = self.submission_limit

        try:
            # If by some miracle a subreddit is removed or
            # no longer accessible for any reason this handles the redirect with useful information.

            cur_subreddit: Subreddit = await self._reddit.subreddit(display_name=sub, fetch=True)
            # limit - controls how far back to go (true limit is 100 entries).
            if order_type.lower() == "new":
                res = cur_subreddit.new(limit=count)
            elif order_type.lower() == "hot":
                res = cur_subreddit.hot(limit=count)
            elif order_type.lower() == "top":
                res = cur_subreddit.top(limit=count)
            else:
                return img_url_to_send

            # asyncpraw listings are lazy, the request fires during iteration and not on `.new()`.
            # So a network timeout surfaces in this loop, and it has to stay in the try.
            async for submission in res:
                post_time: datetime = submission.created_datetime
                if last_check is not None and post_time < last_check:
                    continue

                LOGGER.debug(
                    "<%s.%s> | Checking subreddit %s submission title: %s | url: %s | post_time: %s | last_check: %s",
                    __class__.__name__,
                    "process_subreddit_submissions",
                    sub,
                    submission.title,
                    submission.url,
                    post_time.astimezone(self.system_tz).ctime(),
                    last_check.astimezone(self.system_tz).ctime() if last_check is not None else "None",
                )
                if hasattr(submission, "url") and submission.url.lower().find("gallery") != -1:
                    LOGGER.debug(
                        "<%s.%s> | %s -> Found a gallery url, getting the image urls.",
                        __class__.__name__,
                        "process_subreddit_submissions",
                        submission.title,
                    )
                    img_url_to_send.extend([(submission, entry) for entry in await self.convert_gallery_submissions(submission=submission)])

                # Usually submissions with multiple images will be using this `attr`.
                elif hasattr(submission, "media_metadata"):
                    LOGGER.debug(
                        "<%s.%s> | %s -> Found a media_metadata attribute.",
                        __class__.__name__,
                        "process_subreddit_submissions",
                        submission.title,
                    )
                    img_url_to_send.extend([(submission, entry) for entry in await self.get_media_metadata_urls(submission=submission)])

                elif hasattr(submission, "url_overridden_by_dest"):
                    LOGGER.debug(
                        "<%s.%s> | %s -> Has attribute url_overridden_by_dest, getting the url.",
                        __class__.__name__,
                        "process_subreddit_submissions",
                        submission.title,
                    )
                    if submission.url_overridden_by_dest.startswith(self.url_prefixes):
                        img_url_to_send.append((submission, submission.url_overridden_by_dest))

        except asyncprawcore.exceptions.Redirect:
            LOGGER.warning(
                "<%s.%s> | Failed to fetch /r/%s | Order: %s | Count: %s",
                __class__.__name__,
                "process_subreddit_submissions",
                sub,
                order_type,
                count,
            )
            return img_url_to_send

        except asyncprawcore.exceptions.NotFound as e:
            LOGGER.warning(
                "<%s.%s> | /r/%s returned a 404 (banned, private, or no longer exists). | Order: %s | Count: %s | Error: %s",
                __class__.__name__,
                "process_subreddit_submissions",
                sub,
                order_type,
                count,
                e,
            )
            return img_url_to_send

        except asyncprawcore.exceptions.ServerError as e:
            # Reddit side 5xx (500/502/503).
            LOGGER.warning(
                "<%s.%s> | Reddit returned a <ServerError> while paging /r/%s, returning %s partial result(s). | Error: %s",
                __class__.__name__,
                "process_subreddit_submissions",
                sub,
                len(img_url_to_send),
                e,
            )
            return img_url_to_send

        except asyncprawcore.exceptions.TooManyRequests as e:
            # Reddit's rate limit is shared with anything else using our Reddit app.
            # We wait it out and retry once, since `check_loop` moves `last_check` forward even if we skip this subreddit.
            wait: float = min(float(e.retry_after or e.response.headers.get("x-ratelimit-reset", 60)), 600)
            LOGGER.warning(
                "<%s.%s> | Reddit rate limited us while paging /r/%s, waiting %s seconds. | Retry: %s | Error: %s",
                __class__.__name__,
                "process_subreddit_submissions",
                sub,
                wait,
                retry,
                e,
            )
            await asyncio.sleep(wait)
            if retry is True:
                return await self.process_subreddit_submissions(
                    sub=sub, order_type=order_type, count=count, last_check=last_check, retry=False
                )
            return img_url_to_send

        except asyncprawcore.exceptions.RequestException as e:
            # Transient DNS/network/timeout.
            LOGGER.warning(
                "<%s.%s> | Connection failed while paging /r/%s, returning %s partial result(s). | Error: %s",
                __class__.__name__,
                "process_subreddit_submissions",
                sub,
                len(img_url_to_send),
                e,
            )
            return img_url_to_send

        return img_url_to_send

    async def _add_image_report(
        self,
        sub: str,
        submission: Submission,
        img_url: str,
        match: Optional[DanbooruMatch],
        verdict: Optional[DetectorVerdict],
    ) -> None:
        """Keep what Danbooru and the detectors said about an image, with who posted it."""
        post: Optional[DanbooruPost] = None if match is None else match["post"]
        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO image_report
                (checked_at, subreddit, author, flair, permalink, image_url, ai_flair, danbooru_post_id, danbooru_score, artist,
                detector, ai_score, reason, cost)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                time.time(),
                sub,
                None if submission.author is None else submission.author.name,
                submission.link_flair_text,
                f"{REDDIT_BASE_URL}{submission.permalink}",
                img_url,
                (submission.link_flair_text or "").strip().lower() in AI_FLAIRS,
                None if post is None else post["id"],
                None if match is None else match["score"],
                None if post is None else post["tag_string_artist"],
                None if verdict is None else verdict["service"],
                None if verdict is None else verdict["score"],
                None if verdict is None else verdict["reason"],
                0.0 if verdict is None else verdict["cost"],
            )

    async def image_report(
        self,
        sub: str,
        submission: Submission,
        img_url: str,
        img_data: bytes,
        img_info: ImageInfo,
        *,
        danbooru: bool = True,
        ai_detect: bool = True,
    ) -> ImageReport:
        """Look an image up on Danbooru and ask the AI detectors about it, before we post it.

        - Danbooru is asked first. A match gives us the artist, and the original file when it is bigger.
        - A match Danbooru tagged `ai-generated` is reported as AI.
        - The detectors are only asked when Danbooru has no match and the poster did not flair the post as AI.
        - With the lookup and the detectors turned off or not set up, the report is the image as Reddit gave it to us.

        Parameters
        ----------
        sub : :class:`str`
            The subreddit name the submission belongs to, without the leading `/r/`.
        submission : :class:`Submission`
            The asyncpraw Submission the image came from.
        img_url : :class:`str`
            Web URL for the image.
        img_data : :class:`bytes`
            The downloaded image.
        img_info : :class:`ImageInfo`
            The resolution information of the downloaded image.
        danbooru : :class:`bool`, optional
            If we look the image up on Danbooru or not, by default True.
        ai_detect : :class:`bool`, optional
            If we ask the AI detectors about the image or not, by default True.

        Returns
        -------
        :class:`ImageReport`
            What to show for the image. A failed lookup or detector leaves its part of the report empty.

        """
        report: ImageReport = {"media": img_url, "img_info": img_info, "artist": None, "source_url": None, "ai_score": None}
        # Turned off, or not set up in `.local.ini`.
        lookup: Optional[Danbooru] = self.danbooru if danbooru is True else None
        chain: Optional[DetectorChain] = self.detectors if ai_detect is True else None
        if lookup is None and chain is None:
            return report
        ai_flair: bool = (submission.link_flair_text or "").strip().lower() in AI_FLAIRS
        match: Optional[DanbooruMatch] = None
        verdict: Optional[DetectorVerdict] = None
        # Bypass the response cache, a cached request would hold our keys.
        # The try has to sit inside `disabled()`, it has no finally. An exception through it leaves the bot's cache off.
        async with self.bot.session.disabled():
            try:
                if lookup is not None:
                    match = await lookup.find_source(url=img_url)
                # Danbooru bans AI art. A match is a person's work, or a post tagged as AI.
                if match is None and ai_flair is False and chain is not None:
                    verdict = await chain.check(url=img_url, image=img_data)
            except Exception as e:  # noqa: BLE001 # Whatever goes wrong in here, the post still goes out.
                LOGGER.warning(
                    "<%s.%s> | Failed to check the image. | URL: %s | Error: %s", __class__.__name__, "image_report", img_url, repr(e)
                )

        if match is not None:
            post: DanbooruPost = match["post"]
            report["artist"] = ", ".join(artist_names(post=post)) or None
            report["source_url"] = f"{DANBOORU_URL}/posts/{post['id']}"
            # The AI posts Danbooru lets in are tagged, the tag is our verdict.
            if "ai-generated" in post["tag_string_meta"].split():
                verdict = {"service": "danbooru", "score": 1.0, "reason": "Tagged ai-generated on Danbooru.", "seconds": 0.0, "cost": 0.0}
            original: Optional[str] = post.get("file_url")
            if (
                self.settings["original"] is True
                and original is not None
                and post["file_ext"] in ORIGINAL_SUFFIXES
                and post["file_size"] <= ORIGINAL_MAX_BYTES
                and img_info.width * img_info.height > 0
                and post["image_width"] * post["image_height"] > img_info.width * img_info.height
            ):
                report["media"] = original
                # The stored dimensions are display only, edge_res is a duplicate check result we already used.
                report["img_info"] = ImageInfo(width=post["image_width"], height=post["image_height"], edge_res=False)

        if verdict is not None:
            report["ai_score"] = verdict["score"]
        await self._add_image_report(sub=sub, submission=submission, img_url=img_url, match=match, verdict=verdict)
        return report

    async def subreddit_media_handler(self, last_check: datetime) -> int:
        """Iterates through the subreddits Submissions and sends any new images through their mapped webhooks.

        Parameters
        ----------
        last_check : :class:`datetime`
            Ignore submissions created before this time.

        Returns
        -------
        :class:`int`
            The number of images sent.

        """
        count: int = 0
        dup_count: int = 0

        LOGGER.debug(
            "<%s.%s> | Starting... | Delay %s | # of subreddits %s",
            __class__.__name__,
            "subreddit_media_handler",
            self.delay_loop,
            len(self.subreddits),
        )
        # We check self.subreddits in `check_loop`.
        for entry in self.subreddits:
            sub: str = entry["subreddit"]
            webhook_url: str = entry["webhook_url"]
            LOGGER.debug("<%s.%s> | Looking @ %s with %s", __class__.__name__, "subreddit_media_handler", sub, webhook_url)
            if not webhook_url:
                LOGGER.debug("<%s.%s> | No Webhook URL for %s, skipping...", __class__.__name__, "subreddit_media_handler", sub)
                continue

            if self.interrupt_loop is True:
                self.interrupt_loop = False
                LOGGER.warning(
                    "<%s.%s> | The Media Handler loop was interrupted. | Subreddit: %s | Images sent: %s",
                    __class__.__name__,
                    "subreddit_media_handler",
                    sub,
                    count,
                )
                return count

            res: int = await self.check_subreddit(subreddit=sub, retry=True)
            if res == 503:
                LOGGER.warning(
                    "<%s.%s> | Reddit API unreachable, aborting this run.",
                    __class__.__name__,
                    "subreddit_media_handler",
                )
                return count
            # Still rate limited after waiting once, the subreddit is fine so we move on to the next one.
            if res == 429:
                LOGGER.warning(
                    "<%s.%s> | Reddit is still rate limiting us, skipping /r/%s this run.",
                    __class__.__name__,
                    "subreddit_media_handler",
                    sub,
                )
                continue
            if res != 200:
                LOGGER.warning(
                    "<%s.%s> | Failed to find the subreddit /r/%s, skipping entry. | Status code: %s",
                    __class__.__name__,
                    "subreddit_media_handler",
                    sub,
                    res,
                )
                continue

            submissions: list[tuple[Submission, str]] = await self.process_subreddit_submissions(
                sub=sub,
                last_check=last_check,
                order_type="New",
            )
            LOGGER.debug(
                "<%s.%s> | # of possible image submissions %s",
                __class__.__name__,
                "subreddit_media_handler",
                len(submissions),
            )

            # Metrics.
            sub_images: int = 0
            sub_dups: int = 0
            sub_sent: int = 0

            # A feature runs for this subreddit when it is on for the crawler and the subreddit has not turned it off.
            use_danbooru: bool = self.settings["danbooru"] and entry["danbooru"]
            use_detectors: bool = self.settings["ai_detect"] and entry["ai_detect"]

            # Each entry is (submission, remote_url, image_bytes, image_info).
            survivors: list[tuple[Submission, str, bytes, ImageInfo]] = []

            for submission, img_url in submissions:
                if img_url in self.url_list:
                    dup_count += 1
                    sub_dups += 1
                    continue

                if img_url.lower().find("gifs") != -1:
                    LOGGER.debug("<%s.%s> | Found a gif URL -> %s", __class__.__name__, "subreddit_media_handler", img_url)
                    continue

                img_res: Union[ClientResponse, Literal[False]] = await self.get_url_req(img_url=img_url)
                if img_res is False:
                    continue

                img_data: Optional[bytes] = await self.read_url_req(req=img_res, img_url=img_url)
                if img_data is None:
                    continue
                sub_images += 1

                LOGGER.debug("<%s.%s> | Checking the hash of %s", __class__.__name__, "subreddit_media_handler", img_url)
                hash_res: bool = await self.hash_process(data=img_data)
                phash_res: bool = False
                # ImageInfo defaults edge_res to True, only the edge comparison flips it to False.
                img_info: ImageInfo = ImageInfo()

                # Short-circuit the expensive checks once a cheaper stage confirms a duplicate.
                if not hash_res:
                    phash_res = await self.phash_process(img_data=img_data)
                    if not phash_res:
                        img_info = await self.partial_edge_comparison(img_url=img_url, img_data=img_data)

                if hash_res or phash_res or img_info.edge_res:
                    dup_count += 1
                    sub_dups += 1
                    LOGGER.debug(
                        "<%s.%s> | Duplicate check failed | hash - %s | phash - %s | edge - %s",
                        __class__.__name__,
                        "subreddit_media_handler",
                        hash_res,
                        phash_res,
                        img_info.edge_res,
                    )
                    continue

                self.url_list.add(img_url)
                count += 1
                sub_sent += 1
                survivors.append((submission, img_url, img_data, img_info))

            # Turn the list into a mapping.
            # - dict{reddit submission permalink : (Submission, img_url, img_data, img_info)}
            groups: dict[str, list[tuple[Submission, str, bytes, ImageInfo]]] = {}
            for item in survivors:
                if item[0].permalink not in groups:
                    groups[item[0].permalink] = []
                groups[item[0].permalink].append(item)

            for images in groups.values():
                submission = images[0][0]
                first_post: Optional[tuple[date, str]] = self.daily_first_post.get(sub)

                if len(images) == 1:
                    # Single image, sent as one post.
                    _, img_url, img_data, img_info = images[0]
                    report: ImageReport = await self.image_report(
                        sub=sub,
                        submission=submission,
                        img_url=img_url,
                        img_data=img_data,
                        img_info=img_info,
                        danbooru=use_danbooru,
                        ai_detect=use_detectors,
                    )
                    post_container: RedditPostContainer = RedditPostContainer.from_submission(
                        sub=sub,
                        submission=submission,
                        media=report["media"],
                        img_info=report["img_info"],
                        first_post_url=(None if first_post is None else first_post[1]),
                        previous_post_url=self.last_message_jump.get(sub),
                        ai_score=report["ai_score"],
                        artist=report["artist"],
                        source_url=report["source_url"],
                    )
                    container_view: KumaLayoutView = await KumaLayoutView(cog=self, owner=self.bot.user, timeout=None).add_containers(
                        post_container
                    )
                    msg: Optional[discord.WebhookMessage] = await self.webhook_send(url=webhook_url, view=container_view)
                else:
                    # Gallery, its pages are stored so a page turn can rebuild the view.
                    gallery_posts: list[RedditPostContainer] = []
                    for _, img_url, img_data, img_info in images:
                        report = await self.image_report(
                            sub=sub,
                            submission=submission,
                            img_url=img_url,
                            img_data=img_data,
                            img_info=img_info,
                            danbooru=use_danbooru,
                            ai_detect=use_detectors,
                        )
                        gallery_posts.append(
                            RedditPostContainer.from_submission(
                                sub=sub,
                                submission=submission,
                                media=report["media"],
                                img_info=report["img_info"],
                                first_post_url=(None if first_post is None else first_post[1]),
                                previous_post_url=self.last_message_jump.get(sub),
                                ai_score=report["ai_score"],
                                artist=report["artist"],
                                source_url=report["source_url"],
                            )
                        )
                    container_view = await RedditGalleryView(cog=self, owner=self.bot.user, timeout=None).add_containers(gallery_posts)
                    msg = await self.webhook_send(url=webhook_url, view=container_view)
                    if msg is not None:
                        await self._add_gallery_pages(message_id=msg.id, containers=gallery_posts)

                if msg is not None:
                    today: date = datetime.now(tz=UTC).date()
                    self.last_message_jump[sub] = msg.jump_url
                    if first_post is None or first_post[0] != today:
                        self.daily_first_post[sub] = (today, msg.jump_url)

                # Soft buffer delay between sends to prevent rate limiting.
                await asyncio.sleep(delay=self.delay_loop)

            # Count the run on the subreddit, and store its metrics when it saw a post.
            # Nearly every run sees nothing, a row for each one is what filled the table with millions of zeros.
            async with self.bot.pool.acquire() as conn:
                await conn.execute(
                    """UPDATE subreddit SET crawl_runs = crawl_runs + 1, last_crawl = ? WHERE name = ?""",
                    time.time(),
                    sub,
                )
                if submissions:
                    await conn.execute(
                        """INSERT INTO crawler_metrics (subreddit, run_at, posts_seen, images_found, duplicates_skipped, webhooks_sent)
                        VALUES (?, ?, ?, ?, ?, ?)""",
                        sub,
                        time.time(),
                        len(submissions),
                        sub_images,
                        sub_dups,
                        sub_sent,
                    )

        LOGGER.debug(
            "<%s.%s> | Ending... | Images sent: %s | Duplicates skipped: %s",
            __class__.__name__,
            "subreddit_media_handler",
            count,
            dup_count,
        )
        return count

    async def partial_edge_comparison(self, img_url: str, img_data: bytes) -> ImageInfo:
        """Converts the image via PIL and gets the edges as a binary string.

        We take a partial of the edges binary string and see if the blobs exist in `pixel_cords_array`.
        If a partial match is found; we run `full_edge_comparison`. If no full match is found; we add the edges to `pixel_cords_array`.

        .. note::
            If `xy_binfind` is not installed the edge comparison is skipped and only the image dimensions are resolved.

        Parameters
        ----------
        img_url : :class:`str`
            Web url to the Image, used for logging.
        img_data : :class:`bytes`
            Image data to check.

        Returns
        -------
        :class:`ImageInfo`
            An `ImageInfo` instance to access the image properties and edge results.

        """
        img_info: ImageInfo = ImageInfo()
        stime: float = time.time()
        source: Image.Image = Image.open(fp=io.BytesIO(initial_bytes=img_data))
        img_info.width = source.width
        img_info.height = source.height

        if xy_binfind is None:
            img_info.edge_res = False
            return img_info

        source = self.image_comp._convert(image=source)  # noqa: SLF001
        res_image: tuple[Image.Image, Optional[Image.Image]] = self.image_comp._image_resize(source=source)  # noqa: SLF001
        source = self.image_comp._filter(image=res_image[0])  # noqa: SLF001
        edges: Optional[list[tuple[int, int]]] = self.image_comp._edge_detect(image=source)  # noqa: SLF001
        if edges is None or len(edges) == 0:
            LOGGER.warning("<%s.%s> | Found no edges for url -> %s", __class__.__name__, "partial_edge_comparison", img_url)
            img_info.edge_res = False
            return img_info

        b_edges: bytes = xy_binfind.struct_pack(edges=edges)
        # Thresholds are counted in cords, not bytes.
        # The blob starts with a 4 byte uint32 count of uint16 values, and 2 values (x, y) make one cord.
        # eg. 500 cords * 10% sample = 50 to check, 90% of 50 = 45 must match, so failcount = 5
        num_coords: int = struct.unpack("<I", b_edges[:4])[0] // 2
        match_req: int = int(num_coords / self.image_comp.sample_percent)
        min_match_req: int = int((match_req * self.image_comp.match_percent) / 100)
        for array in self.pixel_cords_array:
            sample: int = xy_binfind.find(haystack=array, needles=b_edges, skip=40, failcount=(match_req - min_match_req))
            if sample == -1:
                # No partial match in this array, so check the next one.
                continue
            LOGGER.debug(
                "<%s.%s> | Running full edge comparison on %s | %s",
                __class__.__name__,
                "partial_edge_comparison",
                img_url,
                len(b_edges),
            )
            if await self.full_edge_comparison(array=array, edges=b_edges) is True:
                LOGGER.debug(
                    "<%s.%s> | Edge comparison found a duplicate in %.2f seconds. | URL: %s ",
                    __class__.__name__,
                    "partial_edge_comparison",
                    time.time() - stime,
                    img_url,
                )
                return img_info

        self.pixel_cords_array.append(b_edges)
        img_info.edge_res = False
        return img_info

    async def full_edge_comparison(self, array: bytes, edges: bytes) -> bool:
        """Similar to `partial_edge_comparison` but we use the full list of the image edges against our array.

        Parameters
        ----------
        array : :class:`bytes`
            A binary representation of pixel cords.
        edges : :class:`bytes`
            A binary representation of pixel cords.

        Returns
        -------
        :class:`bool`
            `True` if the binary blob is in the array, otherwise `False`.

        """
        if xy_binfind is None:
            return False
        # Allow (100 - match_percent)% of cords to fail before aborting.
        # Counted in cords, same as `partial_edge_comparison`.
        num_coords: int = struct.unpack("<I", edges[:4])[0] // 2
        allowed_fail: int = int(num_coords * (100 - self.image_comp.match_percent) / 100)
        return xy_binfind.find(haystack=array, needles=edges, failcount=allowed_fail) != -1

    async def get_media_metadata_urls(self, submission: Submission) -> list[str]:
        """Checks the Submission object for the "media_metadata" attribute.

        Validates it is a dictionary and iterates through the url keys returning a list of urls to send.

        Parameters
        ----------
        submission : :class:`Submission`
            The subreddit Submission.

        Returns
        -------
        :class:`list[str]`
            Image urls.

        """
        _urls: list[str] = []
        res = getattr(submission, "media_metadata", None)
        if isinstance(res, dict):
            for img in res.values():
                # example {'status': 'valid', 'e': 'Image', 'm': 'image/jpg', 'p': [lists of random resolution images], 's': See below..}
                # This allows us to only get Images.
                if "e" in img and img["e"] == "Image":
                    # example 's': {'y': 2340, 'x': 1080, 'u': 'https://preview.redd.it/...'}, 'id': '0u8xnxknijha1'}
                    # Reddit hands these urls back HTML escaped (`&amp;` in the query string), which 404s the fetch.
                    _urls.append(html.unescape(img["s"]["u"]))  # noqa: PERF401
        return _urls

    async def convert_gallery_submissions(self, submission: Submission) -> list[str]:
        """Takes a gallery url Submission object and checks its `__dict__` attribute.

        If it contains the "media_metadata" key we need to get all the urls,
        just nested in another dictionary under "crosspost_parent_list".
        We use a setattr to add `__dict__["crosspost_parent_list"][0]["media_metadata"]`
        as an attribute to the Submission as `Submission.media_metadata`.

        Parameters
        ----------
        submission : :class:`Submission`
            The subreddit Submission.

        Returns
        -------
        :class:`list[str]`
            A list of image urls found inside the `Gallery`.

        """
        _urls: list[str] = []
        if hasattr(submission, "url") and submission.url.lower().find("gallery") != -1:
            res: dict = submission.__dict__
            if "crosspost_parent_list" in res:
                parents: list = res["crosspost_parent_list"]
                # The parent list can be empty, and the first parent may not have `media_metadata`.
                if len(parents) > 0 and "media_metadata" in parents[0]:
                    data: dict = parents[0]["media_metadata"]
                    # Spoof the attribute from the __dict__ key so get_media_metadata_urls() can read it.
                    setattr(submission, "media_metadata", data)  # noqa: B010
                    _urls = await self.get_media_metadata_urls(submission=submission)

            # Edge case; some gallery's apparently have a proper "media_metadata" url.
            elif hasattr(submission, "media_metadata"):
                _urls = await self.get_media_metadata_urls(submission=submission)
        return _urls

    async def get_url_req(self, img_url: str, ignore_validation: bool = False) -> Union[ClientResponse, Literal[False]]:
        """Calls a `.get()` method to get the image data.

        Parameters
        ----------
        img_url : :class:`str`
            Web URL for the image.
        ignore_validation : :class:`bool`, optional
            Ignore header check on web request for `image`, by default `False`.

        Returns
        -------
        :class:`Union[ClientResponse, Literal[False]]`
            Returns a `ClientResponse` if the url returns a status code between `200-299`. Otherwise `False`,
            including when the request itself fails (dropped connection, DNS, timeout).

        """
        # Bypass the response cache, image blobs bloat the SQLite backend.
        # A host dropping the connection only costs us this one image, not the rest of the crawl.
        # The try has to sit inside `disabled()`, it has no finally, so an exception through it leaves the bot's cache off.
        async with self.bot.session.disabled():
            try:
                req: ClientResponse = await self.bot.session.get(url=img_url)
            except (ClientError, TimeoutError) as e:
                LOGGER.warning("<%s.%s> | Request failed for %s | Error: %s", __class__.__name__, "get_url_req", img_url, repr(e))
                return False

        if not 200 <= req.status < 300:
            LOGGER.error("<%s.%s> | Unable to handle %s || status code: %s", __class__.__name__, "get_url_req", img_url, req.status)
            return False

        # Ignore all further validation as we just want the web request.
        if ignore_validation is True:
            return req

        if "Content-Type" not in req.headers:
            LOGGER.error("<%s.%s> | Unable to find the Content-Type for %s", __class__.__name__, "get_url_req", img_url)
            return False

        if "image" in req.headers["Content-Type"]:
            return req

        LOGGER.warning("<%s.%s> | URL: %s is not an image.", __class__.__name__, "get_url_req", img_url)
        LOGGER.debug("<%s.%s> | URL: %s | Req Headers: %s", __class__.__name__, "get_url_req", img_url, req.headers)
        return False

    async def read_url_req(self, req: ClientResponse, img_url: str) -> Optional[bytes]:
        """Read the body of a response from `get_url_req`.

        The body streams after the headers, so the host can still drop us mid download.

        Parameters
        ----------
        req : :class:`ClientResponse`
            The response returned by `get_url_req`.
        img_url : :class:`str`
            Web URL for the image, used for logging.

        Returns
        -------
        :class:`Optional[bytes]`
            The image data, or `None` if the read failed.

        """
        try:
            return await req.read()
        except (ClientError, TimeoutError) as e:
            LOGGER.warning(
                "<%s.%s> | Failed to read the image body for %s | Error: %s", __class__.__name__, "read_url_req", img_url, repr(e)
            )
            return None

    async def save_array(self) -> None:
        """Saves the list of bytes to `reddit_array.bin`.

        We truncate the list depending on the length of subreddits and submission limits.
        """
        limiter: int = (len(self.subreddits) * self.submission_limit) * 3
        while len(self.pixel_cords_array) > limiter:
            self.pixel_cords_array.pop(0)

        data: bytes = b"".join(self.pixel_cords_array)
        LOGGER.debug("<%s.%s> | Writing our Pixel Array to `reddit_array.bin` | bytes %s", __class__.__name__, "save_array", len(data))
        await asyncio.to_thread(self.array_bin.write_bytes, data)

    async def read_array(self) -> None:
        """Reads from `reddit_array.bin`.

        Makes the file if it doesn't exist in `file_dir`.
        """
        if self.array_bin.is_file() is False:
            self.array_bin.touch()

        data: bytes = await asyncio.to_thread(self.array_bin.read_bytes)
        LOGGER.debug("<%s.%s> | Loading array from file | bytes %s", __class__.__name__, "read_array", len(data))
        # We unpack our array len; each entry is prefixed with a 4 byte count,
        # we *2 to account for 2 bytes per value stored, 2 values go into a single tuple().
        self.pixel_cords_array = []
        total_pos: int = 0
        while total_pos < len(data):
            cord_len: int = struct.unpack("<I", data[total_pos : total_pos + 4])[0] * 2
            # We increment total_pos +4 to pass our array len blob.
            self.pixel_cords_array.append(data[total_pos : total_pos + cord_len + 4])
            total_pos += cord_len + 4
        LOGGER.debug(
            "<%s.%s> | Reading our Array File... | total entries %s", __class__.__name__, "read_array", len(self.pixel_cords_array)
        )

    async def hash_process(self, data: bytes) -> bool:
        """Checks the sha256 of the supplied image data against our `hash_list`.

        Parameters
        ----------
        data : :class:`bytes`
            The image data.

        Returns
        -------
        :class:`bool`
            `False` if the sha256 results DO NOT exist in `hash_list`, otherwise `True`.

        """
        my_hash: str = hashlib.sha256(string=data).hexdigest()
        if my_hash not in self.hash_list:
            self.hash_list.add(my_hash)
            return False
        return True

    async def phash_process(self, img_data: bytes) -> bool:
        """Checks the perceptual hash of the supplied image against our `phash_list`.

        Unlike `hash_process`, this still matches the same image after the Reddit CDN re-encodes it
        or changes its quality.

        .. note::
            If `imagehash` is not installed the perceptual check is skipped and returns `False`.

        Parameters
        ----------
        img_data : :class:`bytes`
            The image data.

        Returns
        -------
        :class:`bool`
            `False` if no perceptually-similar hash exists in `phash_list`, otherwise `True`.

        """
        if _imagehash is None:
            return False
        img: Image.Image = Image.open(fp=io.BytesIO(initial_bytes=img_data))
        my_phash: str = str(_imagehash.phash(img))
        if my_phash not in self.phash_list:
            self.phash_list.add(my_phash)
            return False
        return True

    async def webhook_send(
        self,
        url: str,
        content: Optional[str] = None,
        view: Optional[KumaLayoutView] = None,
        # img_url: Optional[str] = None,
    ) -> Optional[discord.WebhookMessage]:
        """Sends the content or view to the Discord Webhook url provided.

        Parameters
        ----------
        url : :class:`str`
            The Webhook URL to use.
        content : :class:`Optional[str]`, optional
            The message content to send to the url, by default `None`.
        view : :class:`Optional[KumaLayoutView]`, optional
            The Components V2 view to send to the url, by default `None`.

        Returns
        -------
        :class:`Optional[discord.WebhookMessage]`
            The sent message if the webhook was sent successfully, otherwise `None`.

        """
        webhook: discord.Webhook = discord.Webhook.from_url(url=url, client=self.bot)
        try:
            if view is not None:
                # return await webhook.send(view=view, files=view.files, username=self.user_name, wait=True)
                return await webhook.send(view=view, username=self.user_name, wait=True)
            if content is not None:
                return await webhook.send(content=content, username=self.user_name, wait=True)
        except discord.NotFound:
            LOGGER.warning(
                "<%s.%s> | Webhook was deleted on Discord, removing it and unlinking its subreddits | URL: %s",
                __class__.__name__,
                "webhook_send",
                url,
            )
            await self._del_webhook(arg=url)
            self.recent_edit = True
        except discord.HTTPException as e:
            # 413 Payload Too Large - retry with the remote URL instead of the file attachment.
            # if e.status == 413 and view is not None and img_url is not None:
            #     LOGGER.warning(
            #         "<%s.%s> | 413 Payload Too Large; retrying with remote URL. | %s",
            #         __class__.__name__,
            #         "webhook_send",
            #         img_url,
            #     )
            #     view.use_remote_media(img_url)
            #     try:
            #         return await webhook.send(view=view, username=self.user_name, wait=True)
            #     except (discord.HTTPException, ValueError) as retry_e:
            #         LOGGER.warning("<%s.%s> | Retry also failed. | %s", __class__.__name__, "webhook_send", retry_e)
            # else:
            # TODO: Replace a hand made webhook on a 50035 instead of only warning.
            # A 50035 here means the bot doesn't own the webhook, so Discord refuses the gallery buttons.
            # Re-running `add_crawler_webhook` with a channel replaces it.
            LOGGER.warning("<%s.%s> | Webhook not sent | URL: %s | Error: %s", __class__.__name__, "webhook_send", url, e)
        except ValueError as e:
            LOGGER.warning("<%s.%s> | Webhook not sent | URL: %s | Error: %s", __class__.__name__, "webhook_send", url, e)
        return None

    async def _delete_discord_webhook(self, url: str) -> bool:
        """Delete a webhook on Discord by its URL, using the webhook's own token.

        The stored URL carries the token, so we don't need `Manage Webhooks` to delete it.
        A webhook that is already gone counts as deleted.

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
            await webhook.delete(reason="Replaced by a bot-owned Reddit crawler webhook.", prefer_auth=False)
        except discord.NotFound:
            return True  # already gone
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

    async def _webhook_channel(self, url: str, guild: discord.Guild) -> Optional[discord.TextChannel]:
        """Resolve the text channel a stored webhook posts to, or `None` when it cannot be determined.

        The stored URL carries the webhook id and token but not its channel, so the webhook is
        fetched with its own token to read the channel id back.

        Parameters
        ----------
        url : :class:`str`
            The stored webhook URL.
        guild : :class:`discord.Guild`
            The guild the channel is expected to live in.

        Returns
        -------
        :class:`Optional[discord.TextChannel]`
            The channel, or `None` if the fetch failed or it is not a text channel in `guild`.

        """
        webhook: discord.Webhook = discord.Webhook.from_url(url=url, client=self.bot)
        try:
            fetched: discord.Webhook = await webhook.fetch(prefer_auth=False)
        except discord.HTTPException as e:
            LOGGER.warning(
                "<%s.%s> | Couldn't fetch the webhook to resolve its channel | URL: %s | Error: %s",
                __class__.__name__,
                "_webhook_channel",
                url,
                e,
            )
            return None
        channel: Optional[discord.abc.GuildChannel] = guild.get_channel(fetched.channel_id) if fetched.channel_id is not None else None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _nsfw_link_check(
        self, *, sub: str, webhook_url: str, guild: Optional[discord.Guild]
    ) -> tuple[Optional[discord.TextChannel], bool]:
        """Check whether linking `sub` to the webhook's channel is age safe.

        A link is unsafe when the subreddit is flagged over-18 on Reddit and the webhook's channel is
        not age-restricted. If we can't check the subreddit or the channel, the link is allowed but
        flagged as unverified so the caller can warn about it.

        Parameters
        ----------
        sub : :class:`str`
            The subreddit being linked.
        webhook_url : :class:`str`
            The stored webhook URL whose channel is checked.
        guild : :class:`Optional[discord.Guild]`
            The invoking guild; `None` outside a guild.

        Returns
        -------
        :class:`tuple[Optional[discord.TextChannel], bool]`
            The channel to refuse the link for, or `None` to allow it.
            - Paired with `True` if the subreddit or the channel couldn't be checked.

        """
        if guild is None:
            return None, False
        try:
            cur_subreddit: Subreddit = await self._reddit.subreddit(display_name=sub, fetch=True)
        except Exception as e:  # noqa: BLE001
            # We can't tell if it's over-18, so allow the link but flag it as unverified.
            LOGGER.warning(
                "<%s.%s> | Unable to check if the subreddit is over-18 | Sub: %s | Error: %s",
                __class__.__name__,
                "_nsfw_link_check",
                sub,
                e,
            )
            return None, True

        over18: bool = bool(getattr(cur_subreddit, "over18", False))
        if over18 is False:
            return None, False
        channel: Optional[discord.TextChannel] = await self._webhook_channel(url=webhook_url, guild=guild)
        if channel is None:
            return None, True
        if channel.is_nsfw() is False:
            return channel, False
        return None, False

    @staticmethod
    def normalize_subreddit(subreddit: str) -> str:
        """Reduces whatever was typed to a bare subreddit name.

        Parameters
        ----------
        subreddit : :class:`str`
            What the user typed.

        Returns
        -------
        :class:`str`
            The subreddit name, with no scheme, host, `r/` prefix or trailing path.

        """
        cleaned: str = subreddit.strip().rstrip("/")
        # Everything after the last `r/` is the name plus whatever path followed it.
        _, marker, tail = cleaned.rpartition("r/")
        if marker:
            cleaned = tail
        return cleaned.split("/")[0].split("?")[0]

    async def check_subreddit(self, subreddit: str, retry: bool = False) -> int:
        """Attempts a `HEAD` request of the passed in subreddit.

        Parameters
        ----------
        subreddit : :class:`str`
            The subreddit to check. Do not include the `/r/`. eg `NoStupidQuestions`.
        retry : :class:`bool`, optional
            If we wait out a Reddit rate limit and check once more or not, by default False.
            - The crawler passes True. A command leaves it False so whoever ran it gets an answer straight away.

        Returns
        -------
        :class:`int`
            The HTTP status code.
            - 200 = "Found Subreddit"
            - 404 = "Not Found"
            - 400 = "Any Exception"
            - 429 = "Rate limited by Reddit"
            - 503 = "Connection/DNS failure"

        """
        results: list[Subreddit] = []
        try:
            async for entry in self._reddit.subreddits.search_by_name(subreddit, exact=True):
                results.append(entry)  # noqa: PERF401 - You cannot use extend on a Generator
            if results:
                return 200

        except asyncprawcore.exceptions.NotFound:
            LOGGER.exception("<%s.%s> | Failed to find Subreddit. | Sub: %s", __class__.__name__, "check_subreddit", subreddit)
            return 404

        except asyncprawcore.exceptions.ServerError as e:
            # Reddit side 5xx, asyncprawcore already retried it.
            # The API is likely down, so we return a 503 to abort the whole run.
            LOGGER.warning(
                "<%s.%s> | Reddit server error checking /r/%s, aborting this cycle. | Error: %s",
                __class__.__name__,
                "check_subreddit",
                subreddit,
                e,
            )
            return 503

        except asyncprawcore.exceptions.TooManyRequests as e:
            # Same shared rate limit as `process_subreddit_submissions`, we wait it out and check once more.
            if retry is False:
                LOGGER.warning(
                    "<%s.%s> | Reddit rate limited us. | Sub: %s | Error: %s", __class__.__name__, "check_subreddit", subreddit, e
                )
                return 429

            wait: float = min(float(e.retry_after or e.response.headers.get("x-ratelimit-reset", 60)), 600)
            LOGGER.warning(
                "<%s.%s> | Reddit rate limited us checking /r/%s, waiting %s seconds. | Error: %s",
                __class__.__name__,
                "check_subreddit",
                subreddit,
                wait,
                e,
            )
            await asyncio.sleep(wait)
            return await self.check_subreddit(subreddit=subreddit)

        except asyncprawcore.exceptions.RequestException as e:
            LOGGER.warning(
                "<%s.%s> | Connection failed (DNS/network). | Sub: %s | Error: %s",
                __class__.__name__,
                "check_subreddit",
                subreddit,
                e,
            )
            return 503

        except Exception:
            LOGGER.exception("<%s.%s> | Unexpected error checking subreddit. | Sub: %s", __class__.__name__, "check_subreddit", subreddit)
            return 400
        return 400

    async def _compare_urls(self, url_one: str, url_two: str) -> bool:
        """Takes two Image URLs and turns them into PIL Images for comparison.

        See `self.image_comp`.

        Parameters
        ----------
        url_one : :class:`str`
            Image url.
        url_two : :class:`str`
            Image url.

        Returns
        -------
        :class:`bool`
            Returns `True` if both images were fetched and compared, otherwise `False`.

        """
        res_one: Union[ClientResponse, Literal[False]] = await self.get_url_req(img_url=url_one)
        res_two: Union[ClientResponse, Literal[False]] = await self.get_url_req(img_url=url_two)
        if res_one is False or res_two is False:
            return False

        data_one: Optional[bytes] = await self.read_url_req(req=res_one, img_url=url_one)
        data_two: Optional[bytes] = await self.read_url_req(req=res_two, img_url=url_two)
        if data_one is None or data_two is None:
            return False

        img_one: Image.Image = Image.open(fp=io.BytesIO(data_one))
        img_two: Image.Image = Image.open(fp=io.BytesIO(data_two))
        self.image_comp.compare(source=img_one, comparison=img_two)
        return True

    @commands.hybrid_command(help="Retrieves a subreddits X number of Submissions")
    @app_commands.describe(sub="The subreddit name.")
    @app_commands.describe(count="The number of submissions to retrieve, default is 5.")
    @app_commands.describe(order_type="Either `New, Hot or Top`")
    @app_commands.describe(ephemeral="Hide the response so only you can see it (default True).")
    @app_commands.describe(access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).")
    @app_commands.autocomplete(sub=autocomplete_subreddit)
    # @app_commands.autocomplete(order_type=autocomplete_submission_type)
    async def get_subreddit(
        self,
        context: Context,
        sub: str,
        order_type: Literal["New", "Hot", "Top"] = "New",
        count: app_commands.Range[int, 0, 100] = 5,
        timeout: Optional[float] = 180.0,  # noqa: ASYNC109
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> discord.Message:
        # Fetching the subreddit runs past the 3s interaction window, so we defer first.
        # Otherwise `context.send` fails with `Unknown interaction` (10062).
        await context.defer(ephemeral=ephemeral)

        sub = self.normalize_subreddit(sub)
        status: int = await self.check_subreddit(subreddit=sub)
        if status != 200:
            return await context.send(
                content=f"Unable to find the subreddit `/r/{sub}`.\n *Status code: {status}* {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        res: list[tuple[Submission, str]] = await self.process_subreddit_submissions(sub=sub, order_type=order_type, count=count)
        if not res:
            return await context.send(
                content=f"No submissions found for `/r/{sub}`. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        posts: list[RedditPostContainer] = [
            RedditPostContainer.from_submission(sub=sub, submission=submission, media=url) for submission, url in res
        ]
        owner: Optional[Union[discord.Member, discord.User, discord.ClientUser]] = access.owner(user=context.author, bot=self.bot)
        view: KumaLayoutView = await KumaLayoutView(cog=self, owner=owner, timeout=timeout).add_containers(posts)
        return await context.send(view=view, ephemeral=ephemeral)

    @commands.hybrid_command(help="Add a subreddit to the DB", aliases=["rsadd", "rsa"])
    @app_commands.describe(
        sub="The subreddit name or full url https://www.reddit.com/r/subreddit_here",
        webhook="A database webhook name to link on creation.",
    )
    @app_commands.autocomplete(webhook=autocomplete_webhook)
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def add_subreddit(self, context: Context, sub: str, webhook: Optional[str] = None) -> discord.Message:
        """Add a subreddit to the database, optionally linking a webhook on creation."""
        # A pasted URL is allowed, so we reduce it to the subreddit name first.
        sub = self.normalize_subreddit(sub)
        display_sub: str = f"/r/{sub}"
        status: int = await self.check_subreddit(subreddit=sub)
        if status != 200:
            return await context.send(
                content=f"Unable to find the subreddit `{display_sub}`.\n *Status code: {status}* - {self.emoji_table.kuma_rawr}",
                delete_after=self.message_timeout,
            )

        res: Optional[Row] = await self._add_subreddit(name=sub)
        if res is None:
            return await context.send(
                content=f"Unable to add `{display_sub}` to the database. {self.emoji_table.kuma_head_clench}",
                delete_after=self.message_timeout,
            )

        self.recent_edit = True

        if webhook is None:
            return await context.send(
                content=f"Added `{display_sub}` to our database. {self.emoji_table.kuma_star_eye}",
                delete_after=self.message_timeout,
            )

        # Link the webhook by its database name, it has to be added first with `/add_crawler_webhook`.
        wh_row: Optional[Row] = await self._get_webhook(arg=webhook)
        if wh_row is None:
            return await context.send(
                content=f"Added `{display_sub}` but I couldn't find a webhook named **{webhook}** to link. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        # Don't let an NSFW subreddit land in a channel that isn't age-restricted.
        blocked, unverified = await self._nsfw_link_check(sub=sub, webhook_url=wh_row["url"], guild=context.guild)
        if blocked is not None:
            return await context.send(
                content=f"Added `{display_sub}`, but I won't link it: it's marked **NSFW** and {blocked.mention} "
                f"isn't age-restricted. {self.emoji_table.kuma_shy}",
                delete_after=self.message_timeout,
            )

        await self._update_subreddit(name=sub, webhook=wh_row["url"])
        # Linked either way, but flag it if we couldn't check the age-restriction.
        caveat: str = (
            f"\n-# I couldn't check `{display_sub}` against the linked channel's age-restriction, so double-check it." if unverified else ""
        )
        return await context.send(
            content=f"Added `{display_sub}` and linked it to **{webhook}**. {self.emoji_table.kuma_star_eye}{caveat}",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(help="Remove a subreddit from the DB", aliases=["rsdel", "rsd"])
    @app_commands.describe(sub="The sub Reddit name.")
    @app_commands.autocomplete(sub=autocomplete_subreddit)
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def del_subreddit(self, context: Context, sub: str) -> None:
        """Remove a subreddit from the database."""
        sub = self.normalize_subreddit(sub)
        row: Optional[Row] = await self._get_subreddit(name=sub)
        if row is None:
            await context.send(
                content=f"I couldn't find `/r/{sub}` in the database. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )
            return

        webhook: Optional[Row] = await self._get_webhook(arg=row["webhook_id"]) if row["webhook_id"] else None

        await self._del_subreddit(name=sub)
        self.recent_edit = True

        webhook_info: str = f"\n> Was linked to webhook: `{webhook['name']}`" if webhook else ""
        await context.send(
            content=f"Removed `/r/{sub}` from the database. {self.emoji_table.kuma_happy}{webhook_info}",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(help="Update a subreddit with a Webhook from the database", aliases=["rsupdate", "rsu"])
    @app_commands.describe(sub="The sub Reddit name.")
    @app_commands.describe(webhook="A database webhook name.")
    @app_commands.autocomplete(sub=autocomplete_subreddit)
    @app_commands.autocomplete(webhook=autocomplete_webhook)
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def update_subreddit(self, context: Context, sub: str, webhook: str) -> discord.Message:
        """Link a subreddit to a webhook from the database."""
        sub = self.normalize_subreddit(sub)
        if await self._get_subreddit(name=sub) is None:
            return await context.send(
                content=f"I don't have `/r/{sub}` in my database; add it with `/add_subreddit` first. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        wh_row: Optional[Row] = await self._get_webhook(arg=webhook)
        if wh_row is None:
            return await context.send(
                content=f"I couldn't find a webhook named **{webhook}** in the database. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        # Don't let an NSFW subreddit land in a channel that isn't age-restricted.
        blocked, unverified = await self._nsfw_link_check(sub=sub, webhook_url=wh_row["url"], guild=context.guild)
        if blocked is not None:
            return await context.send(
                content=f"`/r/{sub}` is marked **NSFW** but {blocked.mention} isn't age-restricted, so "
                f"I'm not linking those... {self.emoji_table.kuma_shy}",
                delete_after=self.message_timeout,
            )

        await self._update_subreddit(name=sub, webhook=wh_row["url"])
        self.recent_edit = True
        # Linked either way, but flag it if we couldn't check the age-restriction.
        caveat: str = (
            f"\n-# I couldn't check `/r/{sub}` against the linked channel's age-restriction, so double-check it." if unverified else ""
        )
        return await context.send(
            content=f"Updated `/r/{sub}` in our database. {self.emoji_table.kuma_happy}{caveat}",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(help="List of subreddits", aliases=["rslist", "rsl"])
    @app_commands.describe(ephemeral="Hide the response so only you can see it (default True).")
    @app_commands.describe(access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).")
    async def list_subreddit(self, context: Context, ephemeral: bool = True, access: PanelAccess = PanelAccess.only_me) -> discord.Message:
        """List all subreddits and their linked webhooks."""
        res: list[SubRedditTable] = await self._get_all_subreddits()
        entries: list[str] = []
        for entry in res:
            if entry["webhook_name"]:
                entries.append(f"\U00002705 - **/r/**`{entry['subreddit']}` {self.unicode.right_arrow} `{entry['webhook_name']}`")
            else:
                entries.append(f"\U0000274c - **/r/**`{entry['subreddit']}`")

        if not entries:
            return await context.send(
                content=f"No subreddits in the database yet. {self.emoji_table.kuma_tear}",
                delete_after=self.message_timeout,
            )
        title: str = f"__Current Subreddit List__ (total: {len(entries)})"
        owner: Optional[Union[discord.Member, discord.User, discord.ClientUser]] = access.owner(user=context.author, bot=self.bot)
        view: KumaLayoutView = await KumaLayoutView.from_content(
            entries, title=title, cog=self, owner=owner, timeout=None, max_lines=PAGE_LINE_LIMIT
        )
        return await context.send(view=view, ephemeral=ephemeral)

    @commands.hybrid_command(help="Info about a subreddit", aliases=["rsinfo", "rsi"])
    @app_commands.describe(sub="The sub Reddit name.")
    @app_commands.autocomplete(sub=autocomplete_subreddit)
    async def info_subreddit(self, context: Context, sub: str) -> discord.Message:
        """Show the webhook info for a subreddit."""
        sub = self.normalize_subreddit(sub)
        res: Optional[Row] = await self._get_subreddit(name=sub)
        if res is None:
            return await context.send(
                content=f"I couldn't find `/r/{sub}` in the database. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        wh_res: Optional[Row] = await self._get_webhook(arg=res["webhook_id"])
        if wh_res is not None:
            return await context.send(
                content=f"**Info on /r/`{sub}`** {self.emoji_table.kuma_peak}\n> __Webhook Name__: {wh_res['name']}\n> __Webhook ID__: {wh_res['id']}\n> {wh_res['url']}",  # noqa: E501
                delete_after=self.message_timeout,
            )
        return await context.send(
            content=f"**Info on /r/`{sub}`** {self.emoji_table.kuma_tea}\n> `No webhook associated with this subreddit`",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(
        help="Create a bot-owned crawler webhook in a channel.",
        aliases=["rswhadd", "rswha"],
    )
    @app_commands.describe(
        webhook_name="A name for the webhook in the database; reuse a name to re-point it at a new channel.",
        channel="The channel to create the bot-owned webhook in.",
    )
    @commands.has_guild_permissions(manage_webhooks=True)
    @app_commands.default_permissions(manage_webhooks=True)
    async def add_crawler_webhook(
        self,
        context: Context,
        webhook_name: str,
        channel: discord.TextChannel,
    ) -> discord.Message:
        """Create a bot owned crawler webhook in `channel` and store it under `webhook_name`.

        .. note::
            The crawler only uses webhooks it made itself, because only a webhook the bot owns can
            send the gallery paging buttons.

        """
        # Remember the mapping we may be replacing so its old webhook can be removed afterward.
        previous: Optional[Row] = await self._get_webhook(arg=webhook_name)
        member: Optional[discord.Member] = context.author if isinstance(context.author, discord.Member) else None
        try:
            created: discord.Webhook = await self.create_webhook(
                channel,
                name=webhook_name,
                member=member,
                reason=f"Reddit crawler webhook created by {context.author}.",
            )
        except PermissionError as e:
            return await context.send(content=f"{e} {self.emoji_table.kuma_pout}", delete_after=self.message_timeout)
        except discord.HTTPException as e:
            return await context.send(
                content=f"I couldn't create a webhook in {channel.mention}... {self.emoji_table.kuma_crying}\n```\n{e}\n```",
                delete_after=self.message_timeout,
            )

        res: Optional[Row] = await self._add_webhook(name=webhook_name, url=created.url)
        self.recent_edit = True
        if res is None:
            return await context.send(
                content=f"Unable to store `{webhook_name}` in the database. {self.emoji_table.kuma_head_clench}",
                delete_after=self.message_timeout,
            )

        # Replacing an existing name, so remove the old webhook it pointed at.
        if previous is not None and previous["url"] != res["url"]:
            removed: bool = await self._delete_discord_webhook(url=previous["url"])
            note: str = "and removed the old one" if removed else "but couldn't remove the old one"
            return await context.send(
                content=f"Re-pointed **{res['name']}** to {channel.mention} {note}. {self.emoji_table.kuma_star_eye}\n> `{res['url']}`",
                delete_after=self.message_timeout,
            )

        return await context.send(
            content=f"**{res['name']}** is set for {channel.mention}. {self.emoji_table.kuma_star_eye}\n> `{res['url']}`",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(help="Remove a webhook from the database.", aliases=["rswhdel", "rswhd"])
    @app_commands.autocomplete(webhook=autocomplete_webhook)
    @commands.has_guild_permissions(manage_webhooks=True)
    @app_commands.default_permissions(manage_webhooks=True)
    async def del_webhook(self, context: Context, webhook: str) -> None:
        """Remove a webhook from the database."""
        res: Optional[int] = await self._del_webhook(arg=webhook)
        self.recent_edit = True
        if res:
            await context.send(
                content=f"Removed **{webhook}** from the database. {self.emoji_table.kuma_chuckle}",
                delete_after=self.message_timeout,
            )
        else:
            await context.send(
                content=f"I couldn't find that webhook in the database. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

    @commands.hybrid_command(help="List all webhook in the database.", aliases=["rswhlist", "rswhl"])
    @commands.has_guild_permissions(manage_webhooks=True)
    @app_commands.default_permissions(manage_webhooks=True)
    async def list_webhook(self, context: Context) -> discord.Message:
        """List all webhooks in the database."""
        if not self.webhooks:
            return await context.send(
                content=f"No webhooks in the database yet. {self.emoji_table.kuma_tear}",
                delete_after=self.message_timeout,
            )
        entries: list[str] = [f"**{entry['name']}** ({entry['id']})\n> `{entry['url']}`" for entry in self.webhooks]
        title: str = f"__Current Webhook List__ (total: {len(entries)})"
        # Webhook URLs are sensitive, so this stays owner-gated and ephemeral.
        view: KumaLayoutView = await KumaLayoutView.from_content(
            entries, title=title, cog=self, owner=context.author, timeout=None, max_lines=PAGE_LINE_LIMIT
        )
        return await context.send(view=view, ephemeral=True)

    @commands.hybrid_command(help="Start/Stop the Crawler loop", aliases=["rsloop"])
    @commands.has_guild_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def scrape_loop(self, context: Context, util: Literal["start", "stop", "restart"]) -> discord.Message:
        """Start, stop or restart the crawler loop."""
        if util == "start":
            if self.check_loop.is_running() is True:
                status = f"already running. {self.emoji_table.kuma_chuckle}"
            else:
                self.check_loop.start()
                status = f"starting up! {self.emoji_table.kuma_wow}"

        elif util == "stop":
            if self.check_loop.is_running() is True:
                self.interrupt_loop = True
                self.check_loop.cancel()
                status = f"stopping. {self.emoji_table.kuma_tea}"
            else:
                status = f"not currently running. {self.emoji_table.kuma_shrug}"

        else:
            self.check_loop.cancel()
            self.check_loop.start()
            status = f"restarting! {self.emoji_table.kuma_rawr}"

        return await context.send(content=f"The Crawler loop is {status}", delete_after=self.message_timeout)

    @commands.hybrid_command(help="Sha256 comparison of two URLs", aliases=["sha256", "hash"])
    async def hash_comparison(self, context: Context, url_one: str, url_two: Optional[str] = None) -> discord.Message:
        """Compare two image URLs by their SHA-256 hash, or show the hash of one."""
        res: Union[ClientResponse, Literal[False]] = await self.get_url_req(img_url=url_one)
        data_one: Optional[bytes] = None if res is False else await self.read_url_req(req=res, img_url=url_one)
        if data_one is None:
            return await context.send(
                content=f"Unable to hash the URL provided. {self.emoji_table.kuma_sad}",
                delete_after=self.message_timeout,
            )
        hash_one: str = hashlib.sha256(string=data_one).hexdigest()

        if url_two is None:
            return await context.send(content=f"Hash: `{hash_one}` {self.emoji_table.kuma_peak}", delete_after=self.message_timeout)

        res_two: Union[ClientResponse, Literal[False]] = await self.get_url_req(img_url=url_two)
        data_two: Optional[bytes] = None if res_two is False else await self.read_url_req(req=res_two, img_url=url_two)
        if data_two is None:
            return await context.send(
                content=f"Unable to hash the second URL provided. {self.emoji_table.kuma_sad}",
                delete_after=self.message_timeout,
            )
        hash_two: str = hashlib.sha256(string=data_two).hexdigest()

        if hash_one == hash_two:
            return await context.send(content=f"The images match! {self.emoji_table.kuma_heart}", delete_after=self.message_timeout)
        return await context.send(
            content=f"The images do not match. {self.emoji_table.kuma_hmm}\n> `{hash_one}`\n> `{hash_two}`",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(help="Edge comparison of two URLs", aliases=["edge"])
    async def edge_comparison(self, context: Context, url_one: str, url_two: str) -> discord.Message:
        """Compare two image URLs by pixel edge detection."""
        # The results are kept from the last comparison, so don't show them if this one never ran.
        if await self._compare_urls(url_one=url_one, url_two=url_two) is False:
            return await context.send(
                content=f"Unable to compare the URLs provided. {self.emoji_table.kuma_sad}",
                delete_after=self.message_timeout,
            )

        return await context.send(
            content=f"**URL One**: {url_one}\n**URL Two**: {url_two}\n**Results:** {self.image_comp.results} {self.emoji_table.kuma_wow}",
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(help="View crawler metrics for subreddits", aliases=["rsstats", "rsmetrics"])
    @app_commands.describe(sub="Filter to a specific subreddit (optional).")
    @app_commands.describe(ephemeral="Hide the response so only you can see it (default True).")
    @app_commands.describe(access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).")
    @app_commands.autocomplete(sub=autocomplete_subreddit)
    async def crawler_stats(
        self,
        context: Context,
        sub: Optional[str] = None,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> discord.Message:
        """Show crawler metrics, optionally filtered to one subreddit."""
        # The summary reads every crawl run we have stored, and that takes longer than Discord waits for a reply.
        await context.defer(ephemeral=ephemeral)
        if sub:
            sub = self.normalize_subreddit(sub)

        async with self.bot.pool.acquire() as conn:
            if sub:
                rows: list[Row] = await conn.fetchall(
                    """SELECT subreddit, run_at, posts_seen, images_found, duplicates_skipped, webhooks_sent
                    FROM crawler_metrics WHERE subreddit = ? ORDER BY run_at DESC LIMIT 15""",
                    sub,
                )
            else:
                # The run count and the last run come off the subreddit, the stored runs are only the ones that saw a post.
                # A subreddit we no longer crawl has no row there, and the second half lists it from its stored runs.
                rows = await conn.fetchall(
                    """SELECT s.name AS subreddit, COALESCE(SUM(m.posts_seen), 0) AS posts_seen,
                    COALESCE(SUM(m.images_found), 0) AS images_found, COALESCE(SUM(m.duplicates_skipped), 0) AS duplicates_skipped,
                    COALESCE(SUM(m.webhooks_sent), 0) AS webhooks_sent, s.crawl_runs AS runs, COALESCE(s.last_crawl, 0) AS last_run
                    FROM subreddit s LEFT JOIN crawler_metrics m ON s.name = m.subreddit
                    WHERE s.crawl_runs > 0 GROUP BY s.name
                    UNION ALL
                    SELECT m.subreddit, SUM(m.posts_seen), SUM(m.images_found), SUM(m.duplicates_skipped), SUM(m.webhooks_sent),
                    COUNT(*), MAX(m.run_at)
                    FROM crawler_metrics m WHERE NOT EXISTS (SELECT 1 FROM subreddit s WHERE s.name = m.subreddit)
                    GROUP BY m.subreddit ORDER BY last_run DESC""",
                )

        if not rows:
            return await context.send(
                content=f"No crawler metrics recorded yet. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

        owner: Optional[Union[discord.Member, discord.User, discord.ClientUser]] = access.owner(user=context.author, bot=self.bot)

        if sub:
            # Per subreddit detail, one page per crawl run.
            pages: list[str] = [
                (
                    f"### /r/{row['subreddit']} {self.unicode.middle_dot} <t:{int(row['run_at'])}:f>\n"
                    f"- **Posts Seen:** {row['posts_seen']}\n"
                    f"- **Images Found:** {row['images_found']}\n"
                    f"- **Duplicates:** {row['duplicates_skipped']}\n"
                    f"- **Sent:** {row['webhooks_sent']}"
                )
                for row in rows
            ]
            containers: list[KumaContainer] = [
                KumaContainer(include_footer=True).add_title(f"/r/{sub} {self.unicode.middle_dot} Crawl Runs").add_text(entry)
                for entry in pages
            ]
            view: KumaLayoutView = await KumaLayoutView(cog=self, owner=owner, timeout=None).add_containers(containers)
            return await context.send(view=view, ephemeral=ephemeral)

        # Summary view, one page per subreddit.
        pages = [
            (
                f"### /r/{row['subreddit']}\n"
                f"- **Total Runs:** {row['runs']}\n"
                f"- **Posts Seen:** {row['posts_seen']}\n"
                f"- **Images Found:** {row['images_found']}\n"
                f"- **Duplicates:** {row['duplicates_skipped']}\n"
                f"- **Sent:** {row['webhooks_sent']}\n"
                f"- **Last Run:** <t:{int(row['last_run'])}:R>"
            )
            for row in rows
        ]
        containers = [KumaContainer(include_footer=True).add_title("__Crawler Metrics__").add_text(entry) for entry in pages]
        view = await KumaLayoutView(cog=self, owner=owner, timeout=None).add_containers(containers)
        return await context.send(view=view, ephemeral=ephemeral)

    @commands.hybrid_command(help="Show or change the crawler's AI detection and Danbooru settings", aliases=["rssettings", "rsset"])
    @app_commands.describe(feature="The feature to change, leave it empty to see the settings.")
    @app_commands.describe(enabled="Turn the feature on or off.")
    @app_commands.describe(sub="Only change the feature for this subreddit.")
    @app_commands.autocomplete(sub=autocomplete_subreddit)
    @commands.is_owner()
    @app_commands.default_permissions(administrator=True)
    async def crawler_settings(
        self,
        context: Context,
        feature: Optional[Literal["ai_detect", "danbooru", "original"]] = None,
        enabled: Optional[bool] = None,
        sub: Optional[str] = None,
    ) -> discord.Message:
        """Show the crawler's feature settings, or turn a feature on or off for the crawler or a single subreddit."""
        if sub is not None:
            sub = self.normalize_subreddit(sub)

        if feature is not None and enabled is not None:
            label: str = FEATURE_NAMES[feature]
            state: str = "on" if enabled is True else "off"
            # The keys live in `.local.ini`, a setting can't make up for a missing one.
            missing: bool = self.danbooru is None if feature != "ai_detect" else self.detectors is None
            caveat: str = (
                "\n-# It isn't set up in `.local.ini` yet, so nothing will run until it is." if enabled is True and missing else ""
            )

            if sub is None:
                await self._set_setting(name=feature, enabled=enabled)
                return await context.send(
                    content=f"**{label}** is now **{state}** for the crawler. {self.emoji_table.kuma_happy}{caveat}",
                    delete_after=self.message_timeout,
                )

            if feature == "original":
                return await context.send(
                    content=f"**{label}** is set for the whole crawler, leave `sub` empty. {self.emoji_table.kuma_hmm}",
                    delete_after=self.message_timeout,
                )

            if await self._set_subreddit_feature(name=sub, feature=feature, enabled=enabled) is None:
                return await context.send(
                    content=f"I couldn't find `/r/{sub}` in the database. {self.emoji_table.kuma_hmm}",
                    delete_after=self.message_timeout,
                )

            self.recent_edit = True
            return await context.send(
                content=f"**{label}** is now **{state}** for `/r/{sub}`. {self.emoji_table.kuma_happy}{caveat}",
                delete_after=self.message_timeout,
            )

        # Nothing to change, so we show where everything stands.
        lines: list[str] = []
        for name, label in FEATURE_NAMES.items():
            mark: str = "\U00002705" if self.settings[name] is True else "\U0000274c"
            lines.append(f"{mark} **{label}** `{name}`")
            if name == "ai_detect" and self.detectors is not None:
                screen: str = ""
                if isinstance(self.detectors.screen, ClaudeDetector):
                    screen = f"`{self.detectors.screen.model}` looks first, then "
                lines.append(f"> {screen}{', '.join(f'`{detector.name}`' for detector in self.detectors.detectors)}")
            elif (name == "ai_detect" and self.detectors is None) or (name != "ai_detect" and self.danbooru is None):
                lines.append("> Not set up in `.local.ini`.")

        skipped: list[str] = []
        for entry in await self._get_all_subreddits():
            off: list[str] = [FEATURE_NAMES[name] for name in ("ai_detect", "danbooru") if entry[name] is False]
            if off:
                skipped.append(f"- `/r/{entry['subreddit']}`: {', '.join(off)}")

        if skipped:
            lines.append("### Turned off per subreddit")
            lines.extend(skipped)

        week_ago: float = time.time() - timedelta(days=7).total_seconds()
        async with self.bot.pool.acquire() as conn:
            res: Optional[Row] = await conn.fetchone(
                """SELECT COUNT(*) AS checked, COUNT(danbooru_post_id) AS found, SUM(ai_score > ?) AS tagged, SUM(cost) AS cost
                FROM image_report WHERE checked_at > ?""",
                AI_SCORE,
                week_ago,
            )

        if res is not None and res["checked"]:
            lines.append("### The last 7 days")
            lines.append(f"- **Images checked:** {res['checked']}")
            lines.append(f"- **Found on Danbooru:** {res['found']}")
            lines.append(f"- **Tagged AI:** {res['tagged'] or 0}")
            lines.append(f"- **Spent:** ${res['cost'] or 0:.2f}")

        lines.append("-# Change one with `/crawler_settings feature enabled`, add `sub` for a single subreddit.")
        container: KumaContainer = KumaContainer(include_footer=True).add_title("__Crawler Settings__").add_text("\n".join(lines))
        view: KumaLayoutView = await KumaLayoutView(cog=self, owner=context.author, timeout=None).add_containers(container)
        return await context.send(view=view, ephemeral=True)

    @commands.hybrid_command(help="Find an image on Danbooru, or check if it is AI", aliases=["rssauce", "danbooru"])
    @commands.cooldown(rate=1, per=10, type=commands.BucketType.user)
    @app_commands.describe(url="A direct link to the image.")
    @app_commands.describe(image="Or upload the image here.")
    @app_commands.describe(ephemeral="Hide the response so only you can see it (default True).")
    async def sauce(
        self,
        context: Context,
        url: Optional[str] = None,
        image: Optional[discord.Attachment] = None,
        ephemeral: bool = True,
    ) -> discord.Message:
        """Look an image up on Danbooru and show its artist, source and original size.

        - An image Danbooru doesn't have is checked for AI. We read the file for a generator's marks first, they are free.
        - The detectors are only asked when the file has no marks.

        .. note::
            The picture comes from `url`, the `image` upload, or the first attachment of the message being replied to.
            The crawler's settings don't apply here. We need the Danbooru login, and the detectors `.local.ini` has keys for.

        """
        if self.danbooru is None:
            return await context.send(
                content=f"I don't have a Danbooru login in `.local.ini`, so I can't look anything up. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )

        if url is None and image is not None:
            url = image.url
        # A reply to a message with an image works too.
        replied = None if context.message.reference is None else context.message.reference.resolved
        if url is None and isinstance(replied, discord.Message) and replied.attachments:
            url = replied.attachments[0].url

        if url is None or url.startswith(self.url_prefixes) is False:
            return await context.send(
                content=f"I need a direct link to an image, an upload or a reply to one. {self.emoji_table.kuma_hmm}",
                delete_after=self.message_timeout,
            )

        # Danbooru downloads the image itself, which can take a few seconds.
        await context.defer(ephemeral=ephemeral)
        match: Optional[DanbooruMatch] = None
        verdict: Optional[DetectorVerdict] = None
        # Bypass the response cache, a cached request would hold our login.
        # The try has to sit inside `disabled()`, it has no finally. An exception through it leaves the bot's cache off.
        async with self.bot.session.disabled():
            try:
                match = await self.danbooru.find_source(url=url)
                # Danbooru has no match. We look for a generator's marks in the file, then ask the detectors.
                if match is None:
                    data: Optional[bytes] = await self.get_request(url=url)
                    if data is not None:
                        verdict = await MetadataDetector(session=self.bot.session).check(url=url, image=data)
                        if verdict["score"] is None and self.detectors is not None:
                            verdict = await self.detectors.check(url=url, image=data)
            except Exception as e:  # noqa: BLE001 # We answer "not found" either way.
                LOGGER.warning("<%s.%s> | Failed to check the image. | URL: %s | Error: %s", __class__.__name__, "sauce", url, repr(e))

        if match is None:
            # Nobody could say, eg. the download failed or we have no detector keys.
            if verdict is None or verdict["score"] is None:
                return await context.send(
                    content=f"I couldn't find that image on Danbooru, and I can't tell if it is AI. {self.emoji_table.kuma_tear}",
                    delete_after=self.message_timeout,
                )

            lines: list[str] = ["- **Danbooru:** No match."]
            if verdict["score"] > AI_SCORE:
                lines.append(f"- **AI:** {self.emoji_table.ai_tag} {verdict['score']:.0%} likely.")
            else:
                lines.append(f"- **AI:** It looks like a person's work, {verdict['score']:.0%} likely AI.")
            # A Claude model says what it saw, the metadata check says which mark it found.
            if verdict["reason"]:
                lines.append(f"- **Why:** {verdict['reason']}")
            lines.append(f"-# Checked by `{verdict['service']}`. A detector can be wrong.")
            container: KumaContainer = KumaContainer(include_footer=True).add_title("__AI Check__").add_text("\n".join(lines))
            view: KumaLayoutView = await KumaLayoutView(cog=self, owner=context.author, timeout=None).add_containers(container)
            return await context.send(view=view, ephemeral=ephemeral)

        post: DanbooruPost = match["post"]
        post_url: str = f"{DANBOORU_URL}/posts/{post['id']}"
        lines: list[str] = [f"- **Match:** {match['score']:.0f}%"]
        # Danbooru joins several names with a space and the words of a name with an underscore.
        artists: list[str] = artist_names(post=post)
        characters: list[str] = [name.replace("_", " ") for name in post["tag_string_character"].split()]
        series: list[str] = [name.replace("_", " ") for name in post["tag_string_copyright"].split()]
        if artists:
            lines.append(f"- **Artist:** {', '.join(artists)}")
        if characters:
            lines.append(f"- **Characters:** {', '.join(characters[:5])}")
        if series:
            lines.append(f"- **From:** {', '.join(series[:3])}")

        lines.append(
            f"- **Size:** {post['image_width']}x{post['image_height']} `{post['file_ext']}`, {post['file_size'] / 1_000_000:.1f} MB"
        )
        lines.append(f"- **Rating:** {DANBOORU_RATINGS.get(post['rating'], post['rating'])}")
        # Danbooru bans AI art, the posts it lets in anyway are tagged.
        tags: list[str] = post["tag_string_meta"].split()
        if "ai-generated" in tags:
            lines.append(f"- **AI:** {self.emoji_table.ai_tag} Tagged AI generated on Danbooru.")
        elif "ai-assisted" in tags:
            lines.append(f"- **AI:** {self.emoji_table.ai_tag} Tagged AI assisted on Danbooru.")
        else:
            lines.append("- **AI:** No, Danbooru doesn't take AI art.")
        # A Pixiv source is usually the bare file, which Pixiv won't serve to a browser, so we link the artwork page.
        if post["pixiv_id"] is not None:
            lines.append(f"- **Source:** [Pixiv](https://www.pixiv.net/artworks/{post['pixiv_id']})")
        elif post["source"].startswith(self.url_prefixes):
            lines.append(f"- **Source:** [{link_label(post['source'].split('/')[2])}]({post['source']})")

        container: KumaContainer = KumaContainer(include_footer=True).add_title(f"[Danbooru #{post['id']}]({post_url})")
        # Anything past "Sensitive" only shows in an age-restricted channel.
        is_nsfw = getattr(context.channel, "is_nsfw", None)
        adult: bool = post["rating"] in ("q", "e")
        shown: Optional[str] = post.get("large_file_url") or post.get("file_url")
        if shown is None:
            lines.append("-# Danbooru doesn't share this file with my account.")
        elif adult is True and (is_nsfw is None or is_nsfw() is False):
            lines.append("-# I'm not showing the image here, this channel isn't age-restricted.")
            shown = None

        container.add_text("\n".join(lines))
        if shown is not None:
            container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(shown)))

        view: KumaLayoutView = await KumaLayoutView(cog=self, owner=context.author, timeout=None).add_containers(container)
        return await context.send(view=view, ephemeral=ephemeral)


async def setup(bot: Kuma_Kuma) -> None:  # noqa: D103
    await bot.add_cog(RedditImageCrawler(bot=bot))
