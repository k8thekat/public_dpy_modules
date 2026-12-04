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

__author__ = "k8thekat"
__license__ = "GNU"
__version__ = "3.0.0"

import asyncio
import logging
import math
import sqlite3
import time
from configparser import ConfigParser
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, NotRequired, Optional, TypedDict, Union, Unpack

import discord
from a_sonarr_radarr import (
    DiskSpace,
    Episode,
    Health,
    MonitorType,
    QualityProfile,
    QueueRecord,
    RadarrAPI,
    RootFolder,
    Series,
    SeriesStatus,
    SignalRAction,
    SignalRMessage,
    SonarrAPI,
    SonarrError,
    SonarrValidationError,
    SystemStatus,
    to_size,
)
from discord import app_commands

from utils import KumaCog as Cog, KumaEmojiTable, KumaLayoutView, PanelAccess, ToggleButton, UnicodeTable

if TYPE_CHECKING:
    from asqlite import Pool

    from kuma_kuma import Kuma_Kuma
    from utils import SelectParams

LOGGER: logging.Logger = logging.getLogger(__name__)

PANEL_TIMEOUT: float = 300.0
# The first library request after an instance has sat idle takes about 30 seconds on the NAS, right at the wrapper's
# default limit. This is the limit we give the client instead.
ARR_TIMEOUT: float = 90.0
# The status, profile and folder requests answer in milliseconds, so start-up only waits this long for them.
CONNECT_TIMEOUT: float = 30.0
# How many times `_warm_up` tries for the library before it starts the listener without it, and the wait between tries.
WARM_ATTEMPTS: int = 5
WARM_RETRY_DELAY: float = 60.0

# Who a panel belongs to; the invoker, the bot for a public panel, or `None` for a preview.
OwnerTypeAlias = Optional[Union[discord.Member, discord.User, discord.ClientUser]]

# 5 rows a page keeps us under Discord's 40 component cap and the 4000 character limit.
# Each row is a Section, TextDisplay and Thumbnail, and discord.py won't check the characters for us.
LIBRARY_PER_PAGE: int = 5

# Overviews from TVDB/TMDB can run several paragraphs, so we cut them short to keep the stats visible.
OVERVIEW_LIMIT: int = 300
QUEUE_LIMIT: int = 8
PROGRESS_WIDTH: int = 12


# region --- Sonarr constants ---

# Matches Sonarr's own colours. Green is still airing, grey has ended and gold hasn't started yet.
SERIES_STATUS_ACCENTS: dict[str, discord.Colour] = {
    SeriesStatus.continuing.value: discord.Colour.from_str("#4CAF50"),
    SeriesStatus.ended.value: discord.Colour.from_str("#607D8B"),
    SeriesStatus.upcoming.value: discord.Colour.from_str("#FFB300"),
    SeriesStatus.deleted.value: discord.Colour.from_str("#B71C1C"),
}

# The dot shown beside a status, in the colour of its accent. A status with no dot shows only its name.
SERIES_STATUS_MARKERS: dict[str, str] = {
    SeriesStatus.continuing.value: KumaEmojiTable.arr_continuing,
    SeriesStatus.ended.value: KumaEmojiTable.arr_ended,
    SeriesStatus.upcoming.value: KumaEmojiTable.arr_upcoming,
}

# The monitor options worth showing in Discord, the full enum has 13 of them.
MONITOR_CHOICES: tuple[tuple[MonitorType, str, str], ...] = (
    (MonitorType.all, "All episodes", "Every episode, aired or not."),
    (MonitorType.future, "Future episodes", "Only episodes that have not aired yet."),
    (MonitorType.missing, "Missing episodes", "Aired episodes with no file."),
    (MonitorType.first_season, "First season", "Pilot season only, to try it out."),
    (MonitorType.latest_season, "Latest season", "Just the current season."),
    (MonitorType.none, "Nothing", "Add it, but do not download anything."),
)
# endregion

# region --- Radarr constants ---

# Same idea for Radarr. Green is released, gold is in theaters and blue is announced.
MOVIE_STATUS_ACCENTS: dict[str, discord.Colour] = {
    "released": discord.Colour.from_str("#4CAF50"),
    "inCinemas": discord.Colour.from_str("#FFB300"),
    "announced": discord.Colour.from_str("#2196F3"),
    "deleted": discord.Colour.from_str("#B71C1C"),
    "tba": discord.Colour.from_str("#9E9E9E"),
}

# Radarr has no icons of its own for these, so a status borrows the Sonarr dot of the same colour.
MOVIE_STATUS_MARKERS: dict[str, str] = {
    "released": KumaEmojiTable.arr_continuing,
    "inCinemas": KumaEmojiTable.arr_upcoming,
    "tba": KumaEmojiTable.arr_ended,
}

# Radarr's `minimumAvailability` choices for when a movie is eligible for grabbing.
AVAILABILITY_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("released", "Released", "After physical or digital release."),
    ("inCinemas", "In Cinemas", "When it reaches theaters."),
    ("announced", "Announced", "As soon as it is announced."),
)

# `inCinemas` title-cases to `Incinemas`, so we just use a lookup table.
MOVIE_STATUS_DISPLAY: dict[str, str] = {
    "released": "Released",
    "inCinemas": "In Cinemas",
    "announced": "Announced",
    "deleted": "Deleted",
    "tba": "TBA",
}
# endregion

# The logo on each "Open in ..." link button, by service name.
SERVICE_LOGOS: dict[str, str] = {"Sonarr": KumaEmojiTable.sonarr_logo, "Radarr": KumaEmojiTable.radarr_logo}

# Shared accent for a lookup result that is not yet added to either library.
UNADDED_ACCENT: discord.Colour = discord.Colour.from_str("#5865F2")

# Accent for the notification panels, kept separate from the status colours.
NOTIFICATION_ACCENT: discord.Colour = discord.Colour.from_str("#00BCD4")

# Event toggle descriptions shown in the settings panel.
EVENT_TOGGLES: tuple[tuple[str, str, str], ...] = (
    ("media_added", "Media added", "Series or movie appears in the library."),
    ("media_removed", "Media removed", "Series or movie is removed from the library."),
    ("file_imported", "File imported", "Episode or movie file lands on disk."),
    ("grab", "Grab", "A download is picked up from the indexer."),
    ("upgrade", "Upgrade", "A higher quality file replaces the existing one."),
    ("health_warning", "Health warnings", "Instance reports an error or warning."),
)

# Fallback thumbnail for media without a poster, we send it as an attachment with the panel.
NO_POSTER_PATH: Path = Path(__file__).parent.parent / "resources" / "no_poster.png"

NOTIFICATION_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS arr_notifications (
    service TEXT PRIMARY KEY NOT NULL,
    channel_id INTEGER NOT NULL,
    media_added INTEGER NOT NULL DEFAULT 1,
    media_removed INTEGER NOT NULL DEFAULT 0,
    file_imported INTEGER NOT NULL DEFAULT 1,
    grab INTEGER NOT NULL DEFAULT 0,
    upgrade INTEGER NOT NULL DEFAULT 0,
    health_warning INTEGER NOT NULL DEFAULT 0,
    notification_style INTEGER NOT NULL DEFAULT 0)
"""

ACCESS_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS arr_access (
    user_id INTEGER PRIMARY KEY NOT NULL,
    user_name TEXT NOT NULL)
"""


async def _is_trusted(interaction: discord.Interaction[Kuma_Kuma]) -> bool:
    """Restricts a command to trusted users (`bot.owner_ids`)."""
    return interaction.user.id in interaction.client.owner_ids


async def _has_access(interaction: discord.Interaction[Kuma_Kuma]) -> bool:
    """Allow trusted users and anyone in the cached access list."""
    if interaction.user.id in interaction.client.owner_ids:
        return True

    if interaction.user.id in ArrCog._access_users:  # noqa: SLF001 # module-level check, no self
        return True

    LOGGER.info(
        "<%s.%s> | Refused | User: %s | Command: %s",
        "_has_access",
        "check",
        interaction.user.id,
        interaction.command.qualified_name if interaction.command else "unknown",
    )
    return False


# region --- Settings ---


class ArrSettings(NamedTuple):
    """One `[SONARR]` or `[RADARR]` section from `.local.ini`."""

    url: str
    api_key: str
    url_base: str


class NotificationStyle(Enum):
    """Notification panel layout sent for media events."""

    full = 0
    card = 1


class NotificationDB(TypedDict):
    service: str
    channel_id: int
    media_added: int
    media_removed: int
    file_imported: int
    grab: int
    upgrade: int
    health_warning: int
    notification_style: int


class NotificationSettings:
    """A service's notification preferences, as stored in the `arr_notifications` table."""

    service: str
    "The INI section name, `SONARR` or `RADARR`."
    channel_id: int
    media_added: bool
    media_removed: bool
    file_imported: bool
    grab: bool
    upgrade: bool
    health_warning: bool
    notification_style: NotificationStyle
    pool: Pool

    __slots__: tuple[str, ...] = (
        "channel_id",
        "file_imported",
        "grab",
        "health_warning",
        "media_added",
        "media_removed",
        "notification_style",
        "pool",
        "service",
        "upgrade",
    )

    def __init__(self, pool: Pool, **data: Unpack[NotificationDB]) -> None:
        self.pool = pool

        for key, value in data.items():
            if key == "notification_style":
                try:
                    self.notification_style = NotificationStyle(value)
                except ValueError:
                    LOGGER.warning("<%s.%s> | Unknown notification style, using full. | Value: %s", __class__.__name__, "__init__", value)
                    self.notification_style = NotificationStyle.full

            elif key in ("service", "channel_id"):
                setattr(self, key, value)

            # The event toggles are stored as 0/1.
            else:
                setattr(self, key, bool(value))

    def __repr__(self) -> str:
        return (
            f"{__class__.__name__}: {self.service}\n- Channel ID: {self.channel_id} | Style: {self.notification_style.name}"
            f"\n- Added: {self.media_added} | Removed: {self.media_removed} | Imported: {self.file_imported}"
            f"\n- Grab: {self.grab} | Upgrade: {self.upgrade} | Health: {self.health_warning}"
        )

    def __str__(self) -> str:
        return self.__repr__()

    @staticmethod
    async def setup_table(pool: Pool) -> None:
        """Create the `arr_notifications` table if it does not exist."""
        async with pool.acquire() as conn:
            await conn.execute(NOTIFICATION_SETUP_SQL)

    @classmethod
    async def get_settings(cls, pool: Pool, service: str) -> Optional[NotificationSettings]:
        """Get the saved notification settings for a service.

        Parameters
        ----------
        pool : :class:`Pool`
            The database connection pool.
        service : :class:`str`
            The INI section name, `SONARR` or `RADARR`.

        Returns
        -------
        :class:`Optional[NotificationSettings]`
            The settings, or `None` if no channel has been set for this service yet.

        """
        async with pool.acquire() as conn:
            res: Optional[NotificationDB] = await conn.fetchone(
                """SELECT * FROM arr_notifications WHERE service = ?""",
                service,
            )  # type: ignore[assignment] # SELECT * matches NotificationDB.

        if res is None:
            return None

        return cls(pool, **res)

    @classmethod
    async def add_or_update_channel(cls, pool: Pool, service: str, channel_id: int) -> NotificationSettings:
        """Add a service's notification settings, or move them to a new channel if they exist.

        A new row picks up the schema defaults for every toggle, and an existing row keeps its toggles.

        Parameters
        ----------
        pool : :class:`Pool`
            The database connection pool.
        service : :class:`str`
            The INI section name, `SONARR` or `RADARR`.
        channel_id : :class:`int`
            The channel notifications get posted to.

        Returns
        -------
        :class:`NotificationSettings`
            The saved settings.

        """
        LOGGER.debug(
            "<%s.%s> | Setting notification channel | Service: %s | Channel ID: %s",
            __class__.__name__,
            "add_or_update_channel",
            service,
            channel_id,
        )
        async with pool.acquire() as conn:
            res: NotificationDB = await conn.fetchone(
                """INSERT INTO arr_notifications(service, channel_id) VALUES(?, ?)
                   ON CONFLICT(service) DO UPDATE SET channel_id = excluded.channel_id
                   RETURNING *""",
                service,
                channel_id,
            )  # type: ignore[assignment] # RETURNING * matches NotificationDB.

        return cls(pool, **res)

    async def update(self) -> None:
        """Updates the Database with current object parameters."""
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """UPDATE arr_notifications
                       SET channel_id = ?, media_added = ?, media_removed = ?, file_imported = ?,
                           grab = ?, upgrade = ?, health_warning = ?, notification_style = ?
                       WHERE service = ?""",
                    self.channel_id,
                    int(self.media_added),
                    int(self.media_removed),
                    int(self.file_imported),
                    int(self.grab),
                    int(self.upgrade),
                    int(self.health_warning),
                    self.notification_style.value,
                    self.service,
                )
        except sqlite3.DatabaseError:
            LOGGER.exception("<%s.%s> | Failed to update notification settings. | Service: %s", __class__.__name__, "update", self.service)

    async def delete(self) -> None:
        """Removes this service's notification settings from the Database."""
        try:
            async with self.pool.acquire() as conn:
                await conn.execute("""DELETE FROM arr_notifications WHERE service = ?""", self.service)
        except sqlite3.DatabaseError:
            LOGGER.exception("<%s.%s> | Failed to delete notification settings. | Service: %s", __class__.__name__, "delete", self.service)


def load_arr_settings(section: str) -> Optional[ArrSettings]:
    """Read credentials for one *arr service out of `.local.ini`.

    Read here rather than through :class:`KumaConfig`, so that an instance nobody has configured yet
    disables one cog instead of stopping the bot from starting.

    Parameters
    ----------
    section : :class:`str`
        The INI section name, e.g. `'SONARR'` or `'RADARR'`.

    Returns
    -------
    :class:`Optional[ArrSettings]`
        The parsed credentials, or `None` when the section or a key is missing.

    """
    path: Path = Path(__file__).parent.parent.joinpath(".local.ini")
    if path.is_file() is False:
        return None

    settings: ConfigParser = ConfigParser()
    settings.read(filenames=path.as_posix())
    url: Optional[str] = settings.get(section=section, option="url", fallback=None)
    api_key: Optional[str] = settings.get(section=section, option="api_key", fallback=None)
    if not url or not api_key:
        return None

    url_base: str = settings.get(section=section, option="url_base", fallback="")
    return ArrSettings(url=url, api_key=api_key, url_base=url_base)


# endregion


# region --- Shared helpers ---


def truncate(text: Optional[str], limit: int = OVERVIEW_LIMIT) -> str:
    """Returns `text` cut to `limit`, broken on a word rather than mid-syllable."""
    if not text:
        return "-# No overview."

    body: str = " ".join(text.split())
    if len(body) <= limit:
        return body

    return f"{body[:limit].rsplit(' ', 1)[0]} ..."


# TODO: Moved to the Panel.
def progress_bar(percent: float, width: int = PROGRESS_WIDTH) -> str:
    """Returns a filled bar for a percentage."""
    filled: int = round((max(0.0, min(100.0, percent)) / 100) * width)
    return f"{UnicodeTable.black_rectangle * filled}{UnicodeTable.white_rectangle * (width - filled)}"


def accent_for_series(series: Series) -> discord.Colour:
    """Returns the container accent that matches a series' status."""
    if series.in_library is False:
        return UNADDED_ACCENT

    return SERIES_STATUS_ACCENTS.get(str(series.status), discord.Colour.blurple())


def accent_for_movie(movie: Series) -> discord.Colour:
    """Returns the container accent that matches a movie's status."""
    if movie.in_library is False:
        return UNADDED_ACCENT

    return MOVIE_STATUS_ACCENTS.get(str(movie.status), discord.Colour.blurple())


def movie_status_label(movie: Series) -> str:
    """Returns the display name for a Radarr movie's status."""
    return MOVIE_STATUS_DISPLAY.get(str(movie.status), str(movie.status).title())


def movie_web_url(movie: Series, base_url: str) -> Optional[str]:
    """Returns the movie's page in the Radarr web UI."""
    return f"{base_url.rstrip('/')}/movie/{movie.title_slug}" if movie.title_slug else None


def movie_tmdb_url(movie: Series) -> Optional[str]:
    """Returns the TMDB page for a Radarr movie."""
    tmdb_id: int = movie._raw.get("tmdbId", 0)  # noqa: SLF001
    return f"https://www.themoviedb.org/movie/{tmdb_id}" if tmdb_id else None


def movie_studio(movie: Series) -> Optional[str]:
    """Returns the studio name from a Radarr movie payload."""
    return movie._raw.get("studio") or movie.network  # noqa: SLF001


# endregion


# region --- Shared UI components ---


class ArrSelect(discord.ui.Select):
    """Base single-choice select for the Arr panels, each subclass handles the pick in `callback`.

    .. warning::
        Must be placed inside a :class:`discord.ui.ActionRow`. A select added directly to a
        `Container` serialises fine but Discord responds with a 400.

    """

    def __init__(self, **kwargs: Unpack[SelectParams]) -> None:
        # Discord refuses a select with no options, so an empty one gets a greyed out placeholder.
        if len(kwargs["options"]) == 0:
            kwargs["options"] = [discord.SelectOption(label="Nothing to pick")]
            kwargs["disabled"] = True

        kwargs["min_values"] = 1
        kwargs["max_values"] = 1
        super().__init__(**kwargs)


class NotePanel(discord.ui.LayoutView):
    """Static panel that just shows a note, no buttons."""

    def __init__(self, *, note: str) -> None:
        super().__init__(timeout=None)
        container: discord.ui.Container = discord.ui.Container(accent_colour=discord.Colour.from_str("#607D8B"))
        container.add_item(discord.ui.TextDisplay(note))
        self.add_item(container)


# endregion


# region --- Base cog ---


class ArrCog(Cog):
    """Base cog for Sonarr and Radarr.

    Holds the API client, connection lifecycle, error reporting, and shared command bodies. Subclasses
    set the service-specific class variables and hold the decorated commands, since discord.py binds
    `@group.command` when the class is defined.

    """

    # Subclass configuration.

    service_name: ClassVar[str]
    """`'Sonarr'` or `'Radarr'`, for labels and messages."""

    ini_section: ClassVar[str]
    """The INI heading that holds this service's credentials."""

    external_db: ClassVar[str]
    """`'TVDB'` for Sonarr, `'TMDB'` for Radarr."""

    client_cls: ClassVar[type[SonarrAPI]]
    """The API class to construct."""

    # Shared access list. Both cogs read and write the same dict.
    _access_users: ClassVar[dict[int, str]] = {}

    def __init__(self, bot: Kuma_Kuma) -> None:
        super().__init__(bot=bot)
        self.settings: Optional[ArrSettings] = load_arr_settings(section=self.ini_section)
        self._client: Optional[SonarrAPI] = None
        self._warm_task: Optional[asyncio.Task[None]] = None
        self.profiles: list[QualityProfile] = []
        self.folders: list[RootFolder] = []
        self.notifications: Optional[NotificationSettings] = None

    # Properties.

    @property
    def api(self) -> SonarrAPI:
        """Returns the active API client.

        Raises
        ------
        RuntimeError
            The cog loaded without credentials. Every command checks :attr:`configured` first.

        """
        if self._client is None:
            msg: str = f"The {self.service_name} client is not configured."
            raise RuntimeError(msg)

        return self._client

    @property
    def configured(self) -> bool:
        """Whether `.local.ini` had a usable section for this service."""
        return self._client is not None

    @property
    def base_url(self) -> str:
        """Returns the instance root, for the link buttons."""
        return self._client.base_url if self._client is not None else ""

    @property
    def default_profile_id(self) -> int:
        """Returns the quality profile an add starts on."""
        return self.profiles[0].id if len(self.profiles) > 0 else 1

    @property
    def default_folder_path(self) -> str:
        """Returns the root folder an add starts on."""
        return self.folders[0].path if len(self.folders) > 0 else ""

    # Lifecycle.

    async def cog_load(self) -> None:
        """Connect, then warm the library and attach the event listener in the background.

        If the instance is down at startup we log a warning and carry on. :meth:`_warm_up` still starts the
        listener, which reconnects on its own once the instance is back.

        """
        # Access and notification tables, then our saved settings.
        await self._load_access(pool=self.bot.pool)
        await NotificationSettings.setup_table(pool=self.bot.pool)
        self.notifications = await NotificationSettings.get_settings(pool=self.bot.pool, service=self.ini_section)

        # API client.
        if self.settings is None:
            LOGGER.warning(
                "<%s.%s> | No [%s] section in .local.ini; commands will refuse.",
                __class__.__name__,
                "cog_load",
                self.ini_section,
            )
            return

        client: SonarrAPI = self.client_cls(
            base_url=self.settings.url,
            api_key=self.settings.api_key,
            session=self.bot.session,
            url_base=self.settings.url_base,
            timeout=ARR_TIMEOUT,
        )
        # Always store the client so commands work once the instance comes back up.
        self._client = client

        try:
            async with asyncio.timeout(delay=CONNECT_TIMEOUT):
                status: SystemStatus = await client.connect()
                self.profiles = await client.quality_profiles()
                self.folders = await client.root_folders()
        except (SonarrError, TimeoutError) as e:
            LOGGER.warning(
                "<%s.%s> | %s unreachable at load | Reason: %s",
                __class__.__name__,
                "cog_load",
                self.service_name,
                e.error_reason if isinstance(e, SonarrError) else f"No answer after {CONNECT_TIMEOUT}s.",
            )
        else:
            LOGGER.info(
                "<%s.%s> | Ready | Version: %s | Profiles: %s",
                __class__.__name__,
                "cog_load",
                status.version,
                len(self.profiles),
            )

        # The library can take half a minute, and a failed load used to leave the listener off until a restart.
        # Both happen in a task now, so the bot finishes starting and the listener always comes up.
        self._warm_task = asyncio.create_task(self._warm_up(client=client))

    async def _warm_up(self, client: SonarrAPI) -> None:
        """Load the library, then start the hub listener.

        - The library is tried :data:`WARM_ATTEMPTS` times. The listener wants it first, to tell a new entry from one
          it has not seen yet.
        - The listener starts whether or not the library loaded, and reconnects on its own once the instance is back.
        - If the instance was down at load, the quality profiles and root folders are picked up here.

        Parameters
        ----------
        client : :class:`SonarrAPI`
            The client :meth:`cog_load` built.

        """
        for attempt in range(1, WARM_ATTEMPTS + 1):
            try:
                if not self.profiles:
                    self.profiles = await client.quality_profiles()
                    self.folders = await client.root_folders()

                await client.library()
                break
            except SonarrError as e:
                LOGGER.warning(
                    "<%s.%s> | %s library not loaded yet | Attempt: %s of %s | Reason: %s",
                    __class__.__name__,
                    "_warm_up",
                    self.service_name,
                    attempt,
                    WARM_ATTEMPTS,
                    e.error_reason,
                )
                if attempt < WARM_ATTEMPTS:
                    await asyncio.sleep(delay=WARM_RETRY_DELAY)

        await client.listen(callback=self._on_hub_event)

    async def cog_unload(self) -> None:
        """Stops the listener, otherwise a reload leaves a websocket writing into a dead cog."""
        # The warm up may still be waiting on the library. Left alone it would start a listener on the client we close below.
        if self._warm_task is not None:
            self._warm_task.cancel()
            self._warm_task = None

        if self._client is not None:
            await self._client.close()
            self._client = None

    # Access list management.

    @classmethod
    async def _load_access(cls, pool: Pool) -> None:
        """Create the table if needed and populate the ClassVar from the database."""
        async with pool.acquire() as conn:
            await conn.execute(ACCESS_SETUP_SQL)
            rows = await conn.fetchall("""SELECT user_id, user_name FROM arr_access""")

        cls._access_users = {row["user_id"]: row["user_name"] for row in rows}
        LOGGER.info("<%s.%s> | Loaded | Users: %s", cls.__name__, "_load_access", len(cls._access_users))

    @classmethod
    async def _grant_access(cls, pool: Pool, user_id: int, user_name: str) -> bool:
        """Insert a user into the database and the cached dict.

        Returns
        -------
        :class:`bool`
            `True` if the user was added, `False` if they already had access.

        """
        if user_id in cls._access_users:
            return False

        async with pool.acquire() as conn:
            await conn.execute("""INSERT OR IGNORE INTO arr_access(user_id, user_name) VALUES(?, ?)""", user_id, user_name)

        cls._access_users[user_id] = user_name
        LOGGER.info("<%s.%s> | Granted | User: %s (%s)", cls.__name__, "_grant_access", user_name, user_id)
        return True

    @classmethod
    async def _revoke_access(cls, pool: Pool, user_id: int) -> Optional[str]:
        """Remove a user from the database and the cached dict.

        Returns
        -------
        :class:`Optional[str]`
            The removed user's display name, or `None` if they weren't in the list.

        """
        removed_name: Optional[str] = cls._access_users.pop(user_id, None)
        if removed_name is None:
            return None

        async with pool.acquire() as conn:
            await conn.execute("""DELETE FROM arr_access WHERE user_id = ?""", user_id)

        LOGGER.info("<%s.%s> | Revoked | User: %s (%s)", cls.__name__, "_revoke_access", removed_name, user_id)
        return removed_name

    async def autocomp_access(
        self,
        interaction: discord.Interaction,  # noqa: ARG002 # discord.py's callback signature
        current: str,
    ) -> list[app_commands.Choice[str]]:
        """Suggest access-listed users by name, for the revoke autocomplete."""
        choices: list[app_commands.Choice[str]] = [
            app_commands.Choice(name=name, value=str(user_id))
            for user_id, name in self._access_users.items()
            if current.lower() in name.lower()
        ]
        return choices[:25]

    async def open_access_list(self, interaction: discord.Interaction) -> None:
        """Show every user on the access list."""
        emoji_table: KumaEmojiTable = self.emoji_table
        access: dict[int, str] = self._access_users
        if len(access) == 0:
            await interaction.response.send_message(
                content=f"The access list is empty. {emoji_table.kuma_shrug}",
                ephemeral=True,
            )
            return

        lines: list[str] = [f"**Access List** ({len(access)})"]
        lines.extend(f"- <@{user_id}> {self.unicode.middle_dot} `{name}`" for user_id, name in access.items())

        await interaction.response.send_message(
            content="\n".join(lines),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def open_access_grant(self, interaction: discord.Interaction, user: discord.User) -> None:
        """Grant a user access to Sonarr/Radarr commands."""
        emoji_table: KumaEmojiTable = self.emoji_table
        added: bool = await self._grant_access(pool=self.bot.pool, user_id=user.id, user_name=user.display_name)

        if added is True:
            await interaction.response.send_message(
                content=f"{emoji_table.kuma_happy} Granted access to **{user.display_name}**.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                content=f"**{user.display_name}** already has access. {emoji_table.kuma_shrug}",
                ephemeral=True,
            )

    async def open_access_revoke(self, interaction: discord.Interaction, user_id: str) -> None:
        """Revoke a user's access to Sonarr/Radarr commands."""
        emoji_table: KumaEmojiTable = self.emoji_table

        if not user_id.isdigit():
            await interaction.response.send_message(
                content=f"That doesn't look like a valid user. {emoji_table.kuma_sad}",
                ephemeral=True,
            )
            return

        removed_name: Optional[str] = await self._revoke_access(pool=self.bot.pool, user_id=int(user_id))

        if removed_name is not None:
            await interaction.response.send_message(
                content=f"{emoji_table.kuma_happy} Revoked access for **{removed_name}**.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                content=f"That user wasn't on the access list. {emoji_table.kuma_shrug}",
                ephemeral=True,
            )

    # Error handling.

    async def report(self, interaction: discord.Interaction, error: SonarrError, *, deferred: bool = False) -> None:
        """Send a Kuma-styled ephemeral reply for a wrapper error."""
        emoji_table: KumaEmojiTable = self.emoji_table
        name: str = self.service_name
        arrow: str = self.unicode.right_triangle_arrow

        # Pick the reply based on what kind of error we got.
        if isinstance(error, SonarrValidationError):
            note: str = f"{name} refused that {arrow} {error.summary} {emoji_table.kuma_pout}"
        elif error.status_code == 0:
            # If the SignalR socket is still connected the service is up and the REST API is just busy.
            # Tell them to retry instead of saying we can't reach it.
            if self.configured is True and self.api.listening is True:
                note = (
                    f"{name} is running but too busy to answer right now, try again in a moment. "
                    f"{emoji_table.kuma_tea}\n-# {error.error_reason}"
                )
            else:
                note = f"I couldn't reach {name}. {emoji_table.kuma_sad}\n-# {error.error_reason}"
        else:
            note = f"{name} answered `{error.status_code}` {arrow} {error.error_reason} {emoji_table.kuma_sad}"

        LOGGER.warning(
            "<%s.%s> | Reported | Status: %s | Reason: %s",
            __class__.__name__,
            "report",
            error.status_code,
            error.error_reason,
        )

        # If we already responded we have to use the followup.
        if deferred is True or interaction.response.is_done() is True:
            await interaction.followup.send(content=note, ephemeral=True)
        else:
            await interaction.response.send_message(content=note, ephemeral=True)

    async def guard(self, interaction: discord.Interaction) -> bool:
        """Checks the cog is configured and sends an ephemeral hint if it isn't."""
        if self.configured is True:
            return True

        await interaction.response.send_message(
            content=(
                f"{self.service_name} isn't set up yet. {self.emoji_table.kuma_shrug}\n"
                f"-# Add a `[{self.ini_section}]` section to `.local.ini` with `url` and `api_key`, then reload this cog."
            ),
            ephemeral=True,
        )
        return False

    # Panels, each service overrides these to build its own panel type.

    def detail_panel(self, *, owner: OwnerTypeAlias, media: Series, note: Optional[str] = None) -> DetailPanel:
        """Returns this service's :class:`DetailPanel`. Override per service."""
        raise NotImplementedError

    def add_panel(self, *, owner: OwnerTypeAlias, term: str, results: list[Series], chosen: Optional[Series] = None) -> AddPanel:
        """Returns this service's :class:`AddPanel`. Override per service."""
        raise NotImplementedError

    def status_panel(
        self,
        *,
        owner: OwnerTypeAlias,
        status: SystemStatus,
        queue: list[QueueRecord],
        warnings: list[Health],
        mounts: list[DiskSpace],
        library: list[Series],
    ) -> StatusPanel:
        """Returns this service's :class:`StatusPanel`. Override per service."""
        raise NotImplementedError

    async def build_status(self, owner: OwnerTypeAlias) -> StatusPanel:
        """Fetch all status data and return the built :class:`StatusPanel`."""
        return self.status_panel(
            owner=owner,
            status=await self.api.system_status(),
            queue=await self.api.queue(),
            warnings=await self.api.health(),
            mounts=await self.api.disk_space(),
            library=await self.api.library(),
        )

    # Shared helpers.

    async def autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:  # noqa: ARG002 # discord.py's callback signature
        """Suggests library items by title, served from the cache so it's fine on every keystroke."""
        if self.configured is False:
            return []

        try:
            matches: list[Series] = await self.api.find(term=current)
        except SonarrError:
            return []

        return [app_commands.Choice(name=entry.display_title[:100], value=str(entry.id)) for entry in matches[:25]]

    async def resolve(self, interaction: discord.Interaction, term: str) -> Optional[Series]:
        """Resolve an autocomplete value or typed title to a media item.

        Users can submit free text instead of picking a choice, so a title search backs up the id lookup.

        """
        # Autocomplete hands us the id, so try that first.
        if term.isdigit():
            found: Optional[Series] = await self.api.get_series(series_id=int(term))
            if found is not None:
                return found

        # Otherwise it's free text, search by title.
        matches: list[Series] = await self.api.find(term=term, limit=1)
        if len(matches) > 0:
            return matches[0]

        await interaction.response.send_message(
            content=f"I couldn't find **{term}** in the library. {self.emoji_table.kuma_sad}",
            ephemeral=True,
        )
        return None

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """Handles :class:`~discord.app_commands.CheckFailure` quietly and re-raises everything else."""
        if isinstance(error, app_commands.CheckFailure):
            note: str = f"That command isn't available right now. {self.emoji_table.kuma_shrug}"

            if interaction.response.is_done() is True:
                await interaction.followup.send(content=note, ephemeral=True)
            else:
                await interaction.response.send_message(content=note, ephemeral=True)

            return

        raise error

    # Notifications.

    async def _notification_channel(self, channel_id: int) -> Optional[discord.abc.Messageable]:
        """Resolve a saved channel id to something sendable, from the cache or a fetch.

        Returns `None` when the id no longer maps to a messageable channel, so a caller can skip the
        send instead of the framework raising on a category or forum channel.

        """
        channel = self.bot.get_channel(channel_id)
        # Not cached, so fetch it.
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)

        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def _on_hub_event(self, name: SignalRMessage, action: SignalRAction, resource: dict[str, Any]) -> None:
        """SignalR subscriber callback that sends a notification when media is added or imported.

        The library applies cache updates before calling subscribers, so by the time this fires
        the media is already in `_series_cache` and a lookup is a dict read.

        """
        notifications: Optional[NotificationSettings] = self.notifications
        LOGGER.debug(
            "<%s.%s> | Hub event | Name: %s | Action: %s | Channel: %s",
            __class__.__name__,
            "_on_hub_event",
            name,
            action,
            notifications.channel_id if notifications is not None else None,
        )

        if notifications is None:
            return

        event: Optional[str] = None
        media: Optional[Series] = None
        # Populated for Sonarr file events so the panel can name the episode(s) the file backs.
        episodes: list[Episode] = []

        # Media added to the library.
        if action is SignalRAction.created and name in {SignalRMessage.series, SignalRMessage.movie}:
            if notifications.media_added is False:
                return

            media = Series(data=resource)  # type: ignore[arg-type] # hub sends a full SeriesPayload
            noun: str = "Series" if name is SignalRMessage.series else "Movie"
            event = f"{self.emoji_table.arr_add} {noun} added to {self.service_name}"

        # Media removed from the library.
        elif action is SignalRAction.deleted and name in {SignalRMessage.series, SignalRMessage.movie}:
            if notifications.media_removed is False:
                return

            media = Series(data=resource)  # type: ignore[arg-type]
            noun = "Series" if name is SignalRMessage.series else "Movie"
            event = f"{self.emoji_table.arr_remove} {noun} removed from {self.service_name}"

        # File imported (episode or movie file landed on disk).
        elif action is SignalRAction.created and name in {SignalRMessage.episode_file, SignalRMessage.movie_file}:
            if notifications.file_imported is False:
                return

            # The resource is just the file, so we grab the parent from our cache.
            parent_key: str = "seriesId" if name is SignalRMessage.episode_file else "movieId"
            parent_id: int = resource.get(parent_key, 0)
            if parent_id:
                media = self.api._series_cache.get(parent_id)  # noqa: SLF001 # _series_cache is the library's escape hatch
            if media is None:
                return

            noun = "Episode" if name is SignalRMessage.episode_file else "Movie"
            event = f"{self.emoji_table.arr_download} {noun} file imported"

            # Only Sonarr has episodes, Radarr never gets the `episode_file` message.
            if name is SignalRMessage.episode_file:
                episodes = await self._episodes_for_file(series_id=parent_id, file_id=resource.get("id", 0))

        # File upgraded (better quality replaced the existing file).
        elif action is SignalRAction.updated and name in {SignalRMessage.episode_file, SignalRMessage.movie_file}:
            if notifications.upgrade is False:
                return

            parent_key = "seriesId" if name is SignalRMessage.episode_file else "movieId"
            parent_id = resource.get(parent_key, 0)
            if parent_id:
                media = self.api._series_cache.get(parent_id)  # noqa: SLF001
            if media is None:
                return

            noun = "Episode" if name is SignalRMessage.episode_file else "Movie"
            event = f"{self.emoji_table.arr_quality} {noun} file upgraded"

            if name is SignalRMessage.episode_file:
                episodes = await self._episodes_for_file(series_id=parent_id, file_id=resource.get("id", 0))

        # Grab (download started).
        elif action is SignalRAction.created and name is SignalRMessage.queue:
            if notifications.grab is False:
                return

            # Queue resources only have a title and no full series payload, so we send plain text.
            title: str = resource.get("title", "Unknown")

            try:
                channel: Optional[discord.abc.Messageable] = await self._notification_channel(notifications.channel_id)
                if channel is not None:
                    await channel.send(
                        content=f"{self.emoji_table.kuma_peak} **{self.service_name} Grab** {self.unicode.right_triangle_arrow} {title}",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except Exception:
                LOGGER.exception(
                    "<%s.%s> | Failed to send grab notification | Channel: %s",
                    __class__.__name__,
                    "_on_hub_event",
                    notifications.channel_id,
                )

            return

        # Health warning.
        elif name is SignalRMessage.health and action is SignalRAction.created:
            if notifications.health_warning is False:
                return

            source: str = resource.get("source", "Unknown")
            message: str = resource.get("message", "No details.")
            is_error: bool = resource.get("type", "").lower() == "error"
            marker: str = self.emoji_table.kuma_shock if is_error is True else self.emoji_table.kuma_hmm
            # Health events have no media attached, so this one is plain text too.
            note: str = f"{marker} **{self.service_name} Health** {self.unicode.right_triangle_arrow} **{source}**\n-# {message[:300]}"

            try:
                channel: Optional[discord.abc.Messageable] = await self._notification_channel(notifications.channel_id)
                if channel is not None:
                    await channel.send(content=note, allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                LOGGER.exception(
                    "<%s.%s> | Failed to send health notification | Channel: %s",
                    __class__.__name__,
                    "_on_hub_event",
                    notifications.channel_id,
                )

            return

        if event is None or media is None:
            return

        try:
            channel: Optional[discord.abc.Messageable] = await self._notification_channel(notifications.channel_id)
            if channel is not None:
                if notifications.notification_style is NotificationStyle.card:
                    panel: Union[NotificationPanel, NotificationCardPanel] = NotificationCardPanel(
                        cog=self,
                        media=media,
                        event=event,
                        episodes=episodes,
                    )
                else:
                    panel = NotificationPanel(cog=self, media=media, event=event, episodes=episodes)

                await channel.send(view=panel, files=panel.files)
        except Exception:
            LOGGER.exception(
                "<%s.%s> | Failed to send notification | Channel: %s | Title: %s",
                __class__.__name__,
                "_on_hub_event",
                notifications.channel_id,
                media.title,
            )

    async def _episodes_for_file(self, series_id: int, file_id: int) -> list[Episode]:
        """Return the episode(s) an imported file backs, matched on the episode file id.

        The `episodefile` hub resource names the file but not its episodes, so this reads the series'
        episodes and keeps the ones linked to the file. Failures return an empty list since a
        listener callback shouldn't raise.

        """
        if not series_id or not file_id:
            return []

        try:
            # One fetch per imported file. A season pack means a few small calls, but a cached episode
            # list would be stale by the next import anyway.
            episodes: list[Episode] = await self.api.episodes(series_id=series_id)
        except SonarrError:
            LOGGER.debug(
                "<%s.%s> | Episode lookup failed | Series: %s | File: %s",
                __class__.__name__,
                "_episodes_for_file",
                series_id,
                file_id,
            )
            return []

        return [episode for episode in episodes if episode.episode_file_id == file_id]

    async def _cmd_notifications(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel],
        style: Optional[NotificationStyle],
    ) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        # A channel argument sets or moves the target before opening the panel.
        if channel is not None:
            self.notifications = await NotificationSettings.add_or_update_channel(
                pool=self.bot.pool,
                service=self.ini_section,
                channel_id=channel.id,
            )

        if style is not None and self.notifications is not None:
            self.notifications.notification_style = style
            await self.notifications.update()

        await interaction.response.send_message(
            view=NotificationSettingsPanel(cog=self, owner=interaction.user),
            ephemeral=True,
        )

    # Command bodies.
    # discord.py binds `@group.command` when the class is defined, so the decorators have to live on
    # the Sonarr/Radarr cogs. These hold the shared logic each command calls into.

    async def _cmd_list(
        self,
        interaction: discord.Interaction,
        filter_by: Optional[str] = None,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        await interaction.response.defer(ephemeral=ephemeral)

        try:
            entries: list[Series] = await self.api.find(term=filter_by, limit=500) if filter_by else await self.api.library()
        except SonarrError as e:
            await self.report(interaction=interaction, error=e, deferred=True)
            return

        owner: OwnerTypeAlias = access.owner(user=interaction.user, bot=self.bot)
        await interaction.followup.send(view=ListingPanel(cog=self, owner=owner, entries=entries), ephemeral=ephemeral)

    async def _cmd_info(
        self,
        interaction: discord.Interaction,
        term: str,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        try:
            found: Optional[Series] = await self.resolve(interaction=interaction, term=term)
        except SonarrError as e:
            await self.report(interaction=interaction, error=e)
            return

        if found is None:
            return

        owner: OwnerTypeAlias = access.owner(user=interaction.user, bot=self.bot)
        await interaction.response.send_message(
            view=self.detail_panel(owner=owner, media=found),
            ephemeral=ephemeral,
        )

    async def _cmd_search(
        self,
        interaction: discord.Interaction,
        term: str,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        await interaction.response.defer(ephemeral=ephemeral)

        try:
            results: list[Series] = await self.api.lookup(term=term)
        except SonarrError as e:
            await self.report(interaction=interaction, error=e, deferred=True)
            return

        # Nothing found, let them know.
        if len(results) == 0:
            await interaction.followup.send(
                content=f"{self.external_db} has nothing for **{term}**. {self.emoji_table.kuma_sad}",
                ephemeral=ephemeral,
            )
            return

        owner: OwnerTypeAlias = access.owner(user=interaction.user, bot=self.bot)
        await interaction.followup.send(
            view=SearchPanel(cog=self, owner=owner, term=term, results=results),
            ephemeral=ephemeral,
        )

    async def _cmd_add(self, interaction: discord.Interaction, term: str) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        await interaction.response.defer(ephemeral=True)

        try:
            results: list[Series] = await self.api.lookup(term=term)
        except SonarrError as e:
            await self.report(interaction=interaction, error=e, deferred=True)
            return

        # Nothing found, let them know.
        if len(results) == 0:
            await interaction.followup.send(
                content=f"{self.external_db} has nothing for **{term}**. {self.emoji_table.kuma_sad}",
                ephemeral=True,
            )
            return

        # An id term usually gives one result, so we open it already chosen and save a click.
        chosen: Optional[Series] = results[0] if len(results) == 1 else None
        await interaction.followup.send(
            view=self.add_panel(owner=interaction.user, term=term, results=results, chosen=chosen),
            ephemeral=True,
        )

    async def _cmd_remove(self, interaction: discord.Interaction, term: str) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        try:
            found: Optional[Series] = await self.resolve(interaction=interaction, term=term)
        except SonarrError as e:
            await self.report(interaction=interaction, error=e)
            return

        if found is None:
            return

        await interaction.response.send_message(
            view=RemovePanel(cog=self, owner=interaction.user, media=found),
            ephemeral=True,
        )

    async def _cmd_status(
        self,
        interaction: discord.Interaction,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        if await self.guard(interaction=interaction) is False:
            return

        await interaction.response.defer(ephemeral=ephemeral)

        try:
            panel: StatusPanel = await self.build_status(owner=access.owner(user=interaction.user, bot=self.bot))
        except SonarrError as e:
            await self.report(interaction=interaction, error=e, deferred=True)
            return

        await interaction.followup.send(view=panel, ephemeral=ephemeral)


# endregion


# region --- Panels ---


class ArrPanel(KumaLayoutView):
    """Base panel for every Sonarr and Radarr view in this cog.

    :class:`KumaLayoutView` handles the owner gate, this adds helpers that branch on the service type
    so each panel works the same for Sonarr and Radarr.

    """

    cog: ArrCog  # pyright: ignore[reportIncompatibleVariableOverride]
    "The parent Sonarr or Radarr cog."

    def __init__(self, *, cog: ArrCog, owner: OwnerTypeAlias) -> None:
        super().__init__(cog=cog, owner=owner, timeout=PANEL_TIMEOUT)

    # Properties.

    @property
    def is_sonarr(self) -> bool:
        """Whether this panel is driving a Sonarr instance."""
        return isinstance(self.cog, SonarrCog)

    @property
    def service_name(self) -> str:
        """`'Sonarr'` or `'Radarr'`, for labels and messages."""
        return self.cog.service_name

    @property
    def api(self) -> SonarrAPI:
        """The active API client from the cog."""
        return self.cog.api

    @property
    def external_name(self) -> str:
        """`'TVDB'` for Sonarr, `'TMDB'` for Radarr."""
        return self.cog.external_db

    # Media display helpers.

    def accent(self, media: Series) -> discord.Colour:
        """Returns the container accent for a media item."""
        if self.is_sonarr is True:
            return accent_for_series(series=media)

        return accent_for_movie(movie=media)

    def status_label(self, media: Series) -> str:
        """Returns the human-readable status string for a media item."""
        if self.is_sonarr is True:
            return str(media.status).title() or "Unknown"

        return movie_status_label(movie=media) or "Unknown"

    def status_display(self, media: Series) -> str:
        """Returns the status with its coloured dot in front, for text that renders an emoji.

        .. note::
            A select option's description shows an emoji as raw text, use :meth:`status_label` there.

        """
        markers: dict[str, str] = SERIES_STATUS_MARKERS if self.is_sonarr is True else MOVIE_STATUS_MARKERS
        marker: Optional[str] = markers.get(str(media.status))
        label: str = self.status_label(media=media)
        return label if marker is None else f"{marker} {label}"

    def monitor_marker(self, media: Series) -> str:
        """Returns the bookmark icon for whether a media item is monitored."""
        return self.cog.emoji_table.arr_monitored if media.monitored is True else self.cog.emoji_table.arr_unmonitored

    def web_url(self, media: Series) -> Optional[str]:
        """Returns the URL to this item's page inside the *arr web UI."""
        if self.is_sonarr is True:
            return media.web_url(self.cog.base_url)

        return movie_web_url(movie=media, base_url=self.cog.base_url)

    def external_url(self, media: Series) -> Optional[str]:
        """Returns the TVDB or TMDB page for this item."""
        if self.is_sonarr is True:
            return media.tvdb_url

        return movie_tmdb_url(movie=media)

    def studio_or_network(self, media: Series) -> Optional[str]:
        """Returns the network (Sonarr) or studio (Radarr) for a media item."""
        if self.is_sonarr is True:
            return media.network

        return movie_studio(movie=media)

    # Layout helpers.

    def art(self, media: Series) -> Optional[discord.ui.MediaGallery]:
        """Returns the wide backdrop when one exists.

        Only `remoteUrl` art is usable; the local path on the *arr host needs the API key
        and Discord fetches these itself with no way to attach one.

        """
        backdrop: Optional[str] = media.fanart or media.banner
        if backdrop is None:
            return None

        return discord.ui.MediaGallery(discord.MediaGalleryItem(media=backdrop, description=f"{media.title} artwork"))

    def poster(self, media: Series) -> discord.ui.Item:
        """Returns the poster thumbnail for a section accessory, or a disabled button fallback.

        .. note::
            A `Section` accessory only takes a button or a thumbnail, which is why the fallback
            is a disabled button.

        """
        poster_url: Optional[str] = media.poster
        if poster_url is not None:
            return discord.ui.Thumbnail(media=poster_url, description=f"{media.title} poster")

        return discord.ui.Button(label="Details", disabled=True)

    def links(self, media: Series) -> str:
        """Returns the external-id link line for a media item."""
        middle_dot: str = self.cog.unicode.middle_dot
        parts: list[str] = []
        web_url: Optional[str] = self.web_url(media=media)
        if web_url is not None:
            parts.append(f"[{self.service_name}]({web_url})")

        external: Optional[str] = self.external_url(media=media)
        if external is not None:
            parts.append(f"[{self.external_name}]({external})")
        if media.imdb_url is not None:
            parts.append(f"[IMDb]({media.imdb_url})")

        return f"-# {f' {middle_dot} '.join(parts)}" if len(parts) > 0 else ""

    # API helpers.

    async def search_media(self, media_id: int) -> None:
        """Queue a search for a media item on the *arr instance."""
        api: SonarrAPI = self.cog.api
        if isinstance(api, RadarrAPI):
            await api.search_movie(movie_id=media_id)
        else:
            await api.search_series(series_id=media_id)

    async def refresh_media(self, media_id: int) -> None:
        """Refresh metadata and rescan the folder for a media item."""
        api: SonarrAPI = self.cog.api
        if isinstance(api, RadarrAPI):
            await api.refresh_movie(movie_id=media_id)
        else:
            await api.refresh_series(series_id=media_id)

    # Transition helpers.

    def _build_detail(self, media: Series, *, note: Optional[str] = None) -> DetailPanel:
        """Construct the right :class:`DetailPanel` subclass for this panel's service."""
        return self.cog.detail_panel(owner=self.owner, media=media, note=note)


# region --- Detail panels ---


class DetailPanel(ArrPanel):
    """Full detail view for a single media item.

    The layout is shared and each service overrides :meth:`details` for its own stats.

    """

    def __init__(
        self,
        *,
        cog: ArrCog,
        owner: OwnerTypeAlias,
        media: Series,
        note: Optional[str] = None,
    ) -> None:
        super().__init__(cog=cog, owner=owner)
        self.media: Series = media

        container: discord.ui.Container = discord.ui.Container(accent_colour=self.accent(media=media))
        # Backdrop art up top, if we have one.
        backdrop: Optional[discord.ui.MediaGallery] = self.art(media=media)
        if backdrop is not None:
            container.add_item(backdrop)

        # Title, then the overview beside the poster and our stats under it.
        container.add_item(discord.ui.TextDisplay(f"## {media.display_title}\n-# {self.headline()}"))
        container.add_item(discord.ui.Section(truncate(text=media.overview), accessory=self.poster(media=media)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(self.details()))

        # Links out to the *arr and TVDB/TMDB/IMDb pages.
        link_line: str = self.links(media=media)
        if link_line:
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(link_line))

        # Result of the last button press, like "Search queued".
        if note is not None:
            container.add_item(discord.ui.TextDisplay(f"-# {note}"))

        container.add_item(self.actions())
        self.add_item(container)

    def headline(self) -> str:
        """Returns the subtitle line under the title."""
        media: Series = self.media
        middle_dot: str = self.cog.unicode.middle_dot
        parts: list[str] = [self.status_display(media=media)]
        source: Optional[str] = self.studio_or_network(media=media)
        if source:
            parts.append(source)
        if media.certification:
            parts.append(media.certification)
        if media.runtime:
            parts.append(f"{media.runtime}m")

        if media.in_library is False:
            parts.append("**not in your library**")
        elif media.monitored is False:
            parts.append(f"{self.monitor_marker(media=media)} unmonitored")
        else:
            parts.append(f"{self.monitor_marker(media=media)} monitored")

        return f" {middle_dot} ".join(parts)

    def details(self) -> str:
        """Returns the stats block. Override per service."""
        raise NotImplementedError

    def actions(self) -> discord.ui.ActionRow:
        return DetailActions(media=self.media, service_name=self.service_name, web_url=self.web_url(media=self.media))

    # Button handlers.

    async def queue_search(self, interaction: discord.Interaction) -> None:
        """Queue a search and refresh the panel."""
        try:
            await self.search_media(media_id=self.media.id)
            note: str = f"{self.cog.emoji_table.arr_search} Search queued"
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e)
            return

        # Pull the updated record, or fall back to what we have.
        refreshed: Series = await self.api.get_series(series_id=self.media.id) or self.media
        await interaction.response.edit_message(view=self._build_detail(media=refreshed, note=note))

    async def queue_refresh(self, interaction: discord.Interaction) -> None:
        """Queue a metadata refresh and rebuild the panel."""
        try:
            await self.refresh_media(media_id=self.media.id)
            note: str = f"{self.cog.emoji_table.arr_refresh} Refresh queued"
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e)
            return

        # Pull the updated record, or fall back to what we have.
        refreshed: Series = await self.api.get_series(series_id=self.media.id) or self.media
        await interaction.response.edit_message(view=self._build_detail(media=refreshed, note=note))

    async def open_remove(self, interaction: discord.Interaction) -> None:
        """Open the :class:`RemovePanel` for this item."""
        await interaction.response.edit_message(view=RemovePanel(cog=self.cog, owner=self.owner, media=self.media))

    async def open_add(self, interaction: discord.Interaction) -> None:
        """Open the :class:`AddPanel` with this item pre-selected."""
        add_view: AddPanel = self.cog.add_panel(
            owner=self.owner,
            term=self.media.display_title,
            results=[self.media],
            chosen=self.media,
        )
        await interaction.response.edit_message(view=add_view)


class SeriesDetailPanel(DetailPanel):
    """Sonarr detail panel with episode progress, seasons, and airing schedule."""

    def details(self) -> str:
        """Returns the episode stats block."""
        media: Series = self.media
        middle_dot: str = self.cog.unicode.middle_dot
        arrow: str = self.cog.unicode.right_triangle_arrow
        lines: list[str] = []

        if media.in_library is True:
            lines.append(
                f"- **Episodes** {arrow} {progress_bar(percent=media.percent_of_episodes)} "
                f"{media.episode_file_count}/{media.episode_count} ({media.percent_of_episodes:.0f}%)",
            )
            emoji_table: KumaEmojiTable = self.cog.emoji_table
            lines.append(f"- **On disk** {arrow} {emoji_table.arr_disk} {media.size_display} across {media.season_count} seasons")

            if media.missing_episode_count:
                lines.append(
                    f"- **Missing** {arrow} {emoji_table.arr_missing} {media.missing_episode_count} episodes",
                )
        else:
            lines.append(f"- **Seasons** {arrow} {media.season_count}")

        # Next episode if one is scheduled, otherwise when the last one aired.
        if media.next_airing is not None:
            lines.append(f"- **Next episode** {arrow} {self.cog.to_discord_timestamp(time=media.next_airing, style='R')}")
        elif media.previous_airing is not None:
            lines.append(f"- **Last aired** {arrow} {self.cog.to_discord_timestamp(time=media.previous_airing, style='R')}")

        if media.rating is not None:
            lines.append(f"- **Rating** {arrow} {media.rating:.1f} {self.cog.unicode.star} ({media.rating_votes:,} votes)")
        if len(media.genres) > 0:
            lines.append(f"- **Genres** {arrow} {f' {middle_dot} '.join(media.genres[:5])}")

        return "\n".join(lines)


class MovieDetailPanel(DetailPanel):
    """Radarr detail panel with file status, release date, and added date."""

    def details(self) -> str:
        """Returns the movie stats block."""
        media: Series = self.media
        middle_dot: str = self.cog.unicode.middle_dot
        arrow: str = self.cog.unicode.right_triangle_arrow
        lines: list[str] = []

        # File status only matters if we have the movie.
        if media.in_library is True:
            if media.has_file is True:
                lines.append(f"- **File** {arrow} {self.cog.emoji_table.arr_disk} {media.size_display}")
            else:
                lines.append(f"- **File** {arrow} {self.cog.emoji_table.arr_missing} Not downloaded")

        if media.added is not None and media.in_library is True:
            lines.append(f"- **Added** {arrow} {self.cog.to_discord_timestamp(time=media.added, style='R')}")
        if media.first_aired is not None:
            lines.append(f"- **Released** {arrow} {self.cog.to_discord_timestamp(time=media.first_aired, style='D')}")
        if media.rating is not None:
            lines.append(f"- **Rating** {arrow} {media.rating:.1f} {self.cog.unicode.star} ({media.rating_votes:,} votes)")
        if len(media.genres) > 0:
            lines.append(f"- **Genres** {arrow} {f' {middle_dot} '.join(media.genres[:5])}")

        return "\n".join(lines)


# endregion

# region --- Listing panels ---


# TODO: Page through KumaContainer pages on KumaLayoutView instead of rebuilding the panel on every turn.
#       Each page carries its own select and the Reload button, so the nav row has to hold those too.
class ListingPanel(ArrPanel):
    """Paginated library listing with poster thumbnails per row."""

    def __init__(self, *, cog: ArrCog, owner: OwnerTypeAlias, entries: list[Series], page: int = 0) -> None:
        super().__init__(cog=cog, owner=owner)
        self.entries: list[Series] = entries
        self.pages: int = max(1, math.ceil(len(entries) / LIBRARY_PER_PAGE))
        self.page: int = max(0, min(page, self.pages - 1))

        # Slice out the entries for the current page.
        start: int = self.page * LIBRARY_PER_PAGE
        self.window: list[Series] = entries[start : start + LIBRARY_PER_PAGE]

        container: discord.ui.Container = discord.ui.Container(accent_colour=discord.Colour.blurple())
        container.add_item(discord.ui.TextDisplay(f"## {SERVICE_LOGOS[self.service_name]} {self.service_name} Library"))
        container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))

        if len(self.window) == 0:
            container.add_item(discord.ui.TextDisplay("-# Nothing in the library yet."))

        for media in self.window:
            container.add_item(discord.ui.Section(self.row(media=media), accessory=self.poster(media=media)))

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {self.summary()}"))

        # Select to open one of the items on this page.
        if len(self.window) > 0:
            picker: discord.ui.ActionRow = discord.ui.ActionRow()
            picker.add_item(
                LibrarySelect(
                    view=self,
                    placeholder=f"Open a {'series' if self.is_sonarr is True else 'movie'}...",
                    options=[
                        discord.SelectOption(
                            label=media.display_title[:100],
                            value=str(media.id),
                            description=f"{self.status_label(media=media)} {self.cog.unicode.middle_dot} {media.size_display}"[:100],
                        )
                        for media in self.window
                    ],
                ),
            )
            container.add_item(picker)

        self.add_item(container)
        # Nav buttons sit outside the container since they act on the panel, not the listing.
        self.add_item(self.navigation())

    def row(self, media: Series) -> str:
        """Returns the two-line summary beside a media item's poster."""
        middle_dot: str = self.cog.unicode.middle_dot
        monitor_state: str = "" if media.monitored is True else " (unmonitored)"

        if self.is_sonarr is True:
            detail: str = (
                f"{progress_bar(percent=media.percent_of_episodes, width=8)} {media.episode_file_count}/{media.episode_count} "
                f"{middle_dot} {media.size_display} {middle_dot} {self.status_display(media=media)}{monitor_state}"
            )
        else:
            file_marker: str = self.cog.emoji_table.arr_disk if media.has_file is True else self.cog.emoji_table.arr_missing
            detail = f"{file_marker} {media.size_display} {middle_dot} {self.status_display(media=media)}{monitor_state}"

        return f"{self.monitor_marker(media=media)} **{media.display_title}**\n-# {detail}"

    def summary(self) -> str:
        """Returns the totals line under the listing."""
        middle_dot: str = self.cog.unicode.middle_dot
        total_size: int = sum(entry.size_on_disk for entry in self.entries)
        page: str = f" {middle_dot} page {self.page + 1} of {self.pages}" if self.pages > 1 else ""

        # Sonarr counts missing episodes, Radarr counts missing movies.
        if self.is_sonarr is True:
            missing: int = sum(entry.missing_episode_count for entry in self.entries)
            return f"{len(self.entries)} series {middle_dot} {to_size(total_size)} {middle_dot} {missing} episodes missing{page}"

        missing = sum(1 for entry in self.entries if entry.monitored is True and entry.has_file is False)
        return f"{len(self.entries)} movies {middle_dot} {to_size(total_size)} {middle_dot} {missing} missing{page}"

    def navigation(self) -> discord.ui.ActionRow:
        return ListingNavigation(page=self.page, pages=self.pages)

    # Button / select handlers.

    async def open_item(self, interaction: discord.Interaction, value: str) -> None:
        """Open the detail panel for the selected library item."""
        media: Optional[Series] = await self.api.get_series(series_id=int(value))
        if media is None:
            await interaction.response.send_message(
                content=f"{self.service_name} no longer has that one. {self.cog.emoji_table.kuma_shrug}",
                ephemeral=True,
            )
            return

        await interaction.response.edit_message(view=self._build_detail(media=media))

    async def prev_page(self, interaction: discord.Interaction) -> None:
        """Navigate to the previous page."""
        await interaction.response.edit_message(
            view=ListingPanel(cog=self.cog, owner=self.owner, entries=self.entries, page=self.page - 1),
        )

    async def next_page(self, interaction: discord.Interaction) -> None:
        """Navigate to the next page."""
        await interaction.response.edit_message(
            view=ListingPanel(cog=self.cog, owner=self.owner, entries=self.entries, page=self.page + 1),
        )

    async def reload(self, interaction: discord.Interaction) -> None:
        """Re-fetch the library and rebuild the panel."""
        try:
            entries: list[Series] = await self.api.library(force=True)
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e)
            return

        await interaction.response.edit_message(
            view=ListingPanel(cog=self.cog, owner=self.owner, entries=entries, page=self.page),
        )


# endregion

# region --- Add panels ---


class AddPanelParams(TypedDict):
    """Constructor keyword arguments shared by every :class:`AddPanel`, each subclass adds its own setting."""

    cog: ArrCog
    owner: OwnerTypeAlias
    term: str
    results: list[Series]
    chosen: NotRequired[Optional[Series]]
    profile_id: NotRequired[Optional[int]]
    folder_path: NotRequired[Optional[str]]


class AddPanel(ArrPanel):
    """Add-to-library panel with search results and settings selects.

    Two states in one view: nothing chosen yet, or a result selected with profile/folder/setting
    selects visible. Picking a different result rebuilds the panel.

    .. note::
        Subclasses set their service-specific setting (`monitor` or `availability`) **before**
        calling `super().__init__`, because the layout calls :meth:`setting_row`.

    """

    def __init__(
        self,
        *,
        cog: ArrCog,
        owner: OwnerTypeAlias,
        term: str,
        results: list[Series],
        chosen: Optional[Series] = None,
        profile_id: Optional[int] = None,
        folder_path: Optional[str] = None,
    ) -> None:
        super().__init__(cog=cog, owner=owner)
        self.term: str = term
        self.results: list[Series] = results
        self.chosen: Optional[Series] = chosen
        self.profile_id: int = profile_id if profile_id is not None else cog.default_profile_id
        self.folder_path: str = folder_path if folder_path is not None else cog.default_folder_path

        accent_colour: discord.Colour = self.accent(media=chosen) if chosen is not None else UNADDED_ACCENT
        container: discord.ui.Container = discord.ui.Container(accent_colour=accent_colour)

        # Show the chosen result, otherwise just a header with the result count.
        if chosen is not None:
            backdrop: Optional[discord.ui.MediaGallery] = self.art(media=chosen)
            if backdrop is not None:
                container.add_item(backdrop)

            container.add_item(discord.ui.TextDisplay(f"## {chosen.display_title}\n-# {self.headline(media=chosen)}"))
            container.add_item(discord.ui.Section(truncate(text=chosen.overview), accessory=self.poster(media=chosen)))
            link_line: str = self.links(media=chosen)
            if link_line:
                container.add_item(discord.ui.TextDisplay(link_line))
        else:
            noun: str = "series" if self.is_sonarr is True else "movie"
            container.add_item(
                discord.ui.TextDisplay(f"## {cog.emoji_table.arr_add} Add a {noun}\n-# {len(results)} results for `{term}`"),
            )

        container.add_item(discord.ui.Separator())
        container.add_item(self.results_row())

        # Only need the add settings if it isn't in the library already.
        if chosen is not None and chosen.in_library is False:
            container.add_item(self.profile_row())
            container.add_item(self.folder_row())
            container.add_item(self.setting_row())

        container.add_item(self.actions())
        self.add_item(container)

    def headline(self, media: Series) -> str:
        """Returns the subtitle line for a chosen result."""
        middle_dot: str = self.cog.unicode.middle_dot
        parts: list[str] = [self.status_display(media=media)]
        source: Optional[str] = self.studio_or_network(media=media)
        if source:
            parts.append(source)

        if self.is_sonarr is True:
            parts.append(f"{media.season_count} seasons")
        elif media.year:
            parts.append(str(media.year))

        if media.rating is not None:
            parts.append(f"{media.rating:.1f} {self.cog.unicode.star}")
        if media.in_library is True:
            parts.append("**already in your library**")

        return f" {middle_dot} ".join(parts)

    def results_row(self) -> discord.ui.ActionRow:
        row: discord.ui.ActionRow = discord.ui.ActionRow()

        if self.is_sonarr is True:
            options: list[discord.SelectOption] = [
                discord.SelectOption(
                    label=media.display_title[:100],
                    value=str(index),
                    description=("Already added" if media.in_library is True else f"TVDB {media.tvdb_id}")[:100],
                    default=self.chosen is not None and media.tvdb_id == self.chosen.tvdb_id,
                )
                for index, media in enumerate(self.results)
            ]
        else:
            tmdb_key: str = "tmdbId"
            options = [
                discord.SelectOption(
                    label=media.display_title[:100],
                    value=str(index),
                    description=("Already added" if media.in_library is True else f"TMDB {media._raw.get(tmdb_key, 'N/A')}")[:100],  # noqa: SLF001
                    default=self.chosen is not None and media._raw.get(tmdb_key, 0) == self.chosen._raw.get(tmdb_key, -1),  # noqa: SLF001
                )
                for index, media in enumerate(self.results)
            ]

        row.add_item(AddResultSelect(view=self, placeholder="Pick a result...", options=options))
        return row

    def profile_row(self) -> discord.ui.ActionRow:
        row: discord.ui.ActionRow = discord.ui.ActionRow()
        row.add_item(
            ProfileSelect(
                view=self,
                placeholder="Quality profile...",
                options=[
                    discord.SelectOption(
                        label=profile.name[:100],
                        value=str(profile.id),
                        emoji=self.cog.emoji_table.arr_quality,
                        default=profile.id == self.profile_id,
                    )
                    for profile in self.cog.profiles[:25]
                ],
            ),
        )
        return row

    def folder_row(self) -> discord.ui.ActionRow:
        row: discord.ui.ActionRow = discord.ui.ActionRow()
        row.add_item(
            FolderSelect(
                view=self,
                placeholder="Root folder...",
                options=[
                    discord.SelectOption(
                        label=folder.path[:100],
                        value=folder.path,
                        description=f"{folder.free_space_display} free"[:100],
                        emoji=self.cog.emoji_table.arr_folder,
                        default=folder.path == self.folder_path,
                    )
                    for folder in self.cog.folders[:25]
                ],
            ),
        )
        return row

    def setting_row(self) -> discord.ui.ActionRow:
        """Returns the service-specific setting select. Override per subclass."""
        raise NotImplementedError

    def actions(self) -> discord.ui.ActionRow:
        return AddActions(chosen=self.chosen)

    def _rebuild(self, *, chosen: Optional[Series], profile_id: int, folder_path: str) -> AddPanel:
        """Rebuild with updated values. Subclass adds its own setting kwarg."""
        raise NotImplementedError

    async def perform_add(self, interaction: discord.Interaction) -> None:
        """Add the chosen result to the library. Override per subclass."""
        raise NotImplementedError

    # Button / select handlers.

    async def cancel(self, interaction: discord.Interaction) -> None:
        """Dismiss the add panel without adding."""
        self.stop()
        await interaction.response.edit_message(view=NotePanel(note="Nothing added."))

    async def open_chosen(self, interaction: discord.Interaction) -> None:
        """Open the detail panel for the chosen item already in the library."""
        if self.chosen is None:
            return

        media: Optional[Series] = await self.api.get_series(series_id=self.chosen.id)
        if media is not None:
            await interaction.response.edit_message(view=self._build_detail(media=media))

    async def choose_result(self, interaction: discord.Interaction, value: str) -> None:
        """Apply the selected search result and rebuild."""
        chosen: Series = self.results[int(value)]
        await interaction.response.edit_message(
            view=self._rebuild(chosen=chosen, profile_id=self.profile_id, folder_path=self.folder_path),
        )

    async def set_profile(self, interaction: discord.Interaction, value: str) -> None:
        """Apply the selected quality profile and rebuild."""
        await interaction.response.edit_message(
            view=self._rebuild(chosen=self.chosen, profile_id=int(value), folder_path=self.folder_path),
        )

    async def set_folder(self, interaction: discord.Interaction, value: str) -> None:
        """Apply the selected root folder and rebuild."""
        await interaction.response.edit_message(
            view=self._rebuild(chosen=self.chosen, profile_id=self.profile_id, folder_path=value),
        )


class SeriesAddPanel(AddPanel):
    """Sonarr add panel with :attr:`monitor` type selection."""

    def __init__(self, *, monitor: MonitorType = MonitorType.all, **kwargs: Unpack[AddPanelParams]) -> None:
        self.monitor: MonitorType = monitor
        super().__init__(**kwargs)

    def setting_row(self) -> discord.ui.ActionRow:
        row: discord.ui.ActionRow = discord.ui.ActionRow()
        row.add_item(
            MonitorSelect(
                view=self,
                placeholder="What to monitor...",
                options=[
                    discord.SelectOption(label=label, value=monitor.value, description=description, default=monitor is self.monitor)
                    for monitor, label, description in MONITOR_CHOICES
                ],
            ),
        )
        return row

    async def set_monitor(self, interaction: discord.Interaction, value: str) -> None:
        """Apply the chosen monitor type and rebuild."""
        self.monitor = MonitorType(value)
        await interaction.response.edit_message(
            view=self._rebuild(chosen=self.chosen, profile_id=self.profile_id, folder_path=self.folder_path),
        )

    def _rebuild(self, *, chosen: Optional[Series], profile_id: int, folder_path: str) -> SeriesAddPanel:
        return SeriesAddPanel(
            cog=self.cog,
            owner=self.owner,
            term=self.term,
            results=self.results,
            chosen=chosen,
            profile_id=profile_id,
            folder_path=folder_path,
            monitor=self.monitor,
        )

    async def perform_add(self, interaction: discord.Interaction) -> None:
        """Add the chosen series to Sonarr."""
        if self.chosen is None:
            return

        await interaction.response.defer()

        try:
            added: Series = await self.cog.api.add_series(
                self.chosen,
                quality_profile_id=self.profile_id,
                root_folder_path=self.folder_path,
                monitor=self.monitor,
                search_for_missing=self.monitor is not MonitorType.none,
            )
        except SonarrValidationError as e:
            await interaction.followup.send(
                content=f"Sonarr said no {self.cog.unicode.right_triangle_arrow} {e.summary} {self.cog.emoji_table.kuma_pout}",
                ephemeral=True,
            )
            return
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e, deferred=True)
            return

        # Added, so stop the panel and swap to the detail view.
        self.stop()
        note: str = f"Added to `{self.folder_path}` {self.cog.unicode.middle_dot} monitoring **{self.monitor.value}**"
        LOGGER.info("<%s.%s> | Added | Title: %s | Id: %s", __class__.__name__, "perform_add", added.title, added.id)
        await interaction.edit_original_response(view=self._build_detail(media=added, note=note))


class MovieAddPanel(AddPanel):
    """Radarr add panel with :attr:`availability` selection."""

    def __init__(self, *, availability: str = "released", **kwargs: Unpack[AddPanelParams]) -> None:
        self.availability: str = availability
        super().__init__(**kwargs)

    def setting_row(self) -> discord.ui.ActionRow:
        row: discord.ui.ActionRow = discord.ui.ActionRow()
        row.add_item(
            AvailabilitySelect(
                view=self,
                placeholder="Minimum availability...",
                options=[
                    discord.SelectOption(
                        label=label,
                        value=availability_value,
                        description=description,
                        default=availability_value == self.availability,
                    )
                    for availability_value, label, description in AVAILABILITY_CHOICES
                ],
            ),
        )
        return row

    async def set_availability(self, interaction: discord.Interaction, value: str) -> None:
        """Apply the chosen availability and rebuild."""
        self.availability = value
        await interaction.response.edit_message(
            view=self._rebuild(chosen=self.chosen, profile_id=self.profile_id, folder_path=self.folder_path),
        )

    def _rebuild(self, *, chosen: Optional[Series], profile_id: int, folder_path: str) -> MovieAddPanel:
        return MovieAddPanel(
            cog=self.cog,
            owner=self.owner,
            term=self.term,
            results=self.results,
            chosen=chosen,
            profile_id=profile_id,
            folder_path=folder_path,
            availability=self.availability,
        )

    async def perform_add(self, interaction: discord.Interaction) -> None:
        """Add the chosen movie to Radarr."""
        if self.chosen is None:
            return

        api: SonarrAPI = self.cog.api
        assert isinstance(api, RadarrAPI)  # noqa: S101 # type-narrowing; MovieAddPanel is Radarr-only
        await interaction.response.defer()

        try:
            added: Series = await api.add_movie(
                self.chosen,
                quality_profile_id=self.profile_id,
                root_folder_path=self.folder_path,
                minimum_availability=self.availability,
                search_for_movie=True,
            )
        except SonarrValidationError as e:
            await interaction.followup.send(
                content=f"Radarr said no {self.cog.unicode.right_triangle_arrow} {e.summary} {self.cog.emoji_table.kuma_pout}",
                ephemeral=True,
            )
            return
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e, deferred=True)
            return

        # Added, so stop the panel and swap to the detail view.
        self.stop()
        availability_label: str = MOVIE_STATUS_DISPLAY.get(self.availability, self.availability)
        note: str = f"Added to `{self.folder_path}` {self.cog.unicode.middle_dot} availability **{availability_label}**"
        LOGGER.info("<%s.%s> | Added | Title: %s | Id: %s", __class__.__name__, "perform_add", added.title, added.id)
        await interaction.edit_original_response(view=self._build_detail(media=added, note=note))


# endregion

# region --- Remove panel ---


class RemovePanel(ArrPanel):
    """Removal confirmation panel with a delete-files toggle."""

    def __init__(
        self,
        *,
        cog: ArrCog,
        owner: OwnerTypeAlias,
        media: Series,
        delete_files: bool = False,
        expires_at: Optional[float] = None,
    ) -> None:
        super().__init__(cog=cog, owner=owner)
        self.media: Series = media
        self.delete_files: bool = delete_files
        # `View.timeout` restarts on every button press, so we carry our own deadline across re-renders.
        self.expires_at: float = expires_at if expires_at is not None else time.time() + PANEL_TIMEOUT

        container: discord.ui.Container = discord.ui.Container(accent_colour=discord.Colour.from_str("#B71C1C"))
        container.add_item(discord.ui.TextDisplay(f"## {cog.emoji_table.arr_remove} Remove {media.display_title}?"))
        container.add_item(discord.ui.Section(self.removal_summary(), accessory=self.poster(media=media)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# This expires <t:{int(self.expires_at)}:R>"))
        container.add_item(self.actions())
        self.add_item(container)

    @property
    def expired(self) -> bool:
        """Whether the confirmation has passed its deadline."""
        return time.time() >= self.expires_at

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Rejects expired or wrong-user interactions."""
        if await super().interaction_check(interaction=interaction) is False:
            return False

        # Past the deadline, close it out instead of removing anything.
        if self.expired is True:
            self.stop()
            await interaction.response.edit_message(
                view=NotePanel(note="That removal expired without an answer."),
            )
            return False

        return True

    def removal_summary(self) -> str:
        """Returns the description of what removal will do."""
        media: Series = self.media
        lines: list[str] = [f"-# {media.path}" if media.path else "-# No path on disk."]

        if self.delete_files is True:
            if self.is_sonarr is True:
                lines.append(
                    f"**{media.size_display}** across {media.episode_file_count} files "
                    f"**will be deleted.** {self.cog.emoji_table.arr_missing}",
                )
            else:
                lines.append(f"**{media.size_display}** **will be deleted.** {self.cog.emoji_table.arr_missing}")
        else:
            lines.append(f"The entry is removed; **{media.size_display}** of files stay on disk.")

        return "\n".join(lines)

    def actions(self) -> discord.ui.ActionRow:
        return RemoveActions(delete_files=self.delete_files, emoji_table=self.cog.emoji_table)

    # Button handlers.

    async def toggle_files(self, interaction: discord.Interaction) -> None:
        """Flip the delete-files switch and rebuild."""
        await interaction.response.edit_message(
            view=RemovePanel(
                cog=self.cog,
                owner=self.owner,
                media=self.media,
                delete_files=not self.delete_files,
                expires_at=self.expires_at,
            ),
        )

    async def confirm_remove(self, interaction: discord.Interaction) -> None:
        """Delete the media item and show the outcome."""
        await interaction.response.defer()

        try:
            # `delete_series` works for movies too, the library routes it by id.
            await self.api.delete_series(series_id=self.media.id, delete_files=self.delete_files)
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e, deferred=True)
            return

        # Done, lock the panel and tell them what happened.
        self.stop()
        middle_dot: str = self.cog.unicode.middle_dot
        files_note: str = "and its files were deleted" if self.delete_files is True else "the files were left on disk"
        LOGGER.info(
            "<%s.%s> | Removed | Title: %s | Files deleted: %s",
            __class__.__name__,
            "confirm_remove",
            self.media.title,
            self.delete_files,
        )
        await interaction.edit_original_response(
            view=NotePanel(note=f"Removed **{self.media.display_title}** {middle_dot} {files_note}."),
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        """Cancel removal and return to the detail panel."""
        self.stop()
        await interaction.response.edit_message(
            view=self._build_detail(media=self.media, note="Kept."),
        )


# endregion

# region --- Status panels ---


class StatusPanel(ArrPanel):
    """Instance status panel with queue, health, disk space, and version.

    :meth:`library_block` is overridden per service for episode vs. movie counting.

    """

    def __init__(
        self,
        *,
        cog: ArrCog,
        owner: OwnerTypeAlias,
        status: SystemStatus,
        queue: list[QueueRecord],
        warnings: list[Health],
        mounts: list[DiskSpace],
        library: list[Series],
    ) -> None:
        super().__init__(cog=cog, owner=owner)
        self.status: SystemStatus = status

        # Red when something needs a person, amber when a download is stuck, green otherwise.
        errors: bool = any(warning.is_error for warning in warnings)
        stalled: bool = any(record.stalled for record in queue)

        if errors is True:
            accent_colour: discord.Colour = discord.Colour.from_str("#B71C1C")
        elif stalled is True or len(warnings) > 0:
            accent_colour = discord.Colour.from_str("#FFB300")
        else:
            accent_colour = discord.Colour.from_str("#4CAF50")

        container: discord.ui.Container = discord.ui.Container(accent_colour=accent_colour)
        container.add_item(discord.ui.TextDisplay(f"## {SERVICE_LOGOS[self.service_name]} {status.instance_name}\n-# {self.headline()}"))
        container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))
        container.add_item(discord.ui.TextDisplay(self.queue_block(queue=queue)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(self.library_block(library=library, mounts=mounts)))

        # Health warnings only show up when there are some.
        if len(warnings) > 0:
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(self.health_block(warnings=warnings)))

        container.add_item(StatusActions(service_name=self.service_name, base_url=cog.base_url))
        self.add_item(container)

    def headline(self) -> str:
        """Returns the version and event-listener status line."""
        middle_dot: str = self.cog.unicode.middle_dot
        listening: str = "live" if self.cog.api.listening is True else "polling"
        parts: list[str] = [f"v{self.status.version}", self.status.branch]

        if self.status.is_docker is True:
            parts.append("docker")

        parts.append(f"events {listening}")

        if self.status.start_time is not None:
            parts.append(f"up since {self.cog.to_discord_timestamp(time=self.status.start_time, style='R')}")

        return f" {middle_dot} ".join(parts)

    def queue_block(self, queue: list[QueueRecord]) -> str:
        """Returns the active download queue block."""
        if len(queue) == 0:
            return f"### {self.cog.emoji_table.arr_download} Queue\n-# Nothing downloading."

        middle_dot: str = self.cog.unicode.middle_dot
        lines: list[str] = [f"### {self.cog.emoji_table.arr_download} Queue {middle_dot} {len(queue)} items"]

        # One entry per download, stalled ones get the warning icon.
        for record in queue[:QUEUE_LIMIT]:
            marker: str = f" {self.cog.emoji_table.arr_missing}" if record.stalled is True else ""
            eta: str = ""
            if record.estimated_completion_time is not None and record.stalled is False:
                eta = f" {middle_dot} {self.cog.to_discord_timestamp(time=record.estimated_completion_time, style='R')}"

            lines.append(f"- **{record.title[:70]}**{marker}")
            lines.append(
                f"  -# {progress_bar(percent=record.progress, width=10)} {record.progress:.0f}% {middle_dot} {record.size_display}{eta}",
            )

        if len(queue) > QUEUE_LIMIT:
            lines.append(f"-# ...and {len(queue) - QUEUE_LIMIT} more.")

        return "\n".join(lines)

    def library_block(self, library: list[Series], mounts: list[DiskSpace]) -> str:
        """Returns the library totals and disk space. Override per service."""
        raise NotImplementedError

    def health_block(self, warnings: list[Health]) -> str:
        """Returns the health warnings block."""
        emoji_table: KumaEmojiTable = self.cog.emoji_table
        arrow: str = self.cog.unicode.right_triangle_arrow
        lines: list[str] = [f"### {emoji_table.arr_missing} Health"]

        for warning in warnings[:5]:
            level: str = "Error" if warning.is_error is True else "Warning"
            lines.append(f"- **{warning.source}** ({level}) {arrow} {warning.message[:150]}")

        return "\n".join(lines)

    # Button handler.

    async def reload(self, interaction: discord.Interaction) -> None:
        """Re-fetch status data and rebuild the panel."""
        await interaction.response.defer()

        try:
            panel: StatusPanel = await self.cog.build_status(owner=self.owner)
        except SonarrError as e:
            await self.cog.report(interaction=interaction, error=e, deferred=True)
            return

        await interaction.edit_original_response(view=panel)


class SeriesStatusPanel(StatusPanel):
    """Sonarr status panel with episode and continuing series counts."""

    def library_block(self, library: list[Series], mounts: list[DiskSpace]) -> str:
        """Returns episode-based library totals and disk space."""
        emoji_table: KumaEmojiTable = self.cog.emoji_table
        middle_dot: str = self.cog.unicode.middle_dot
        arrow: str = self.cog.unicode.right_triangle_arrow
        missing: int = sum(series.missing_episode_count for series in library)
        continuing: int = sum(1 for series in library if series.continuing is True)
        lines: list[str] = [
            "### Library",
            f"- **Series** {arrow} {len(library)} ({continuing} continuing)",
            f"- **Episodes** {arrow} {sum(series.episode_file_count for series in library):,} on disk {middle_dot} {missing:,} missing",
            f"- **Size** {arrow} {emoji_table.arr_disk} {to_size(sum(series.size_on_disk for series in library))}",
        ]
        lines.extend(
            f"- **{mount.path}** {arrow} {emoji_table.arr_folder} {mount.free_space_display} free of {mount.total_space_display} "
            f"({mount.used_percent:.0f}% used)"
            for mount in mounts[:3]
        )
        return "\n".join(lines)


class MovieStatusPanel(StatusPanel):
    """Radarr status panel with movie file counts and monitored gaps."""

    def library_block(self, library: list[Series], mounts: list[DiskSpace]) -> str:
        """Returns movie-based library totals and disk space."""
        emoji_table: KumaEmojiTable = self.cog.emoji_table
        arrow: str = self.cog.unicode.right_triangle_arrow
        on_disk: int = sum(1 for movie in library if movie.has_file is True)
        missing: int = sum(1 for movie in library if movie.monitored is True and movie.has_file is False)
        lines: list[str] = [
            "### Library",
            f"- **Movies** {arrow} {len(library)} ({on_disk} on disk)",
            f"- **Missing** {arrow} {emoji_table.arr_missing} {missing:,} monitored without a file",
            f"- **Size** {arrow} {emoji_table.arr_disk} {to_size(sum(movie.size_on_disk for movie in library))}",
        ]
        lines.extend(
            f"- **{mount.path}** {arrow} {emoji_table.arr_folder} {mount.free_space_display} free of {mount.total_space_display} "
            f"({mount.used_percent:.0f}% used)"
            for mount in mounts[:3]
        )
        return "\n".join(lines)


# endregion

# region --- Search panel ---


# TODO: Page through KumaContainer pages on KumaLayoutView instead of rebuilding the panel on every turn.
#       Each page carries its own select and the Close button, so the nav row has to hold those too.
class SearchPanel(ArrPanel):
    """Paginated search results panel."""

    def __init__(
        self,
        *,
        cog: ArrCog,
        owner: OwnerTypeAlias,
        term: str,
        results: list[Series],
        page: int = 0,
    ) -> None:
        super().__init__(cog=cog, owner=owner)
        self.term: str = term
        self.results: list[Series] = results
        self.pages: int = max(1, math.ceil(len(results) / LIBRARY_PER_PAGE))
        self.page: int = max(0, min(page, self.pages - 1))

        # Slice out the results for the current page.
        start: int = self.page * LIBRARY_PER_PAGE
        self.window: list[Series] = results[start : start + LIBRARY_PER_PAGE]

        container: discord.ui.Container = discord.ui.Container(accent_colour=UNADDED_ACCENT)
        container.add_item(
            discord.ui.TextDisplay(
                f"## {cog.emoji_table.arr_search} Search results\n-# {len(results)} results for `{term}` {self.page_label()}",
            ),
        )
        container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))

        if len(self.window) == 0:
            container.add_item(discord.ui.TextDisplay("-# No results."))

        for media in self.window:
            container.add_item(discord.ui.Section(self.row(media=media), accessory=self.poster(media=media)))

        # Select to open one of the results on this page.
        if len(self.window) > 0:
            picker: discord.ui.ActionRow = discord.ui.ActionRow()
            picker.add_item(
                SearchResultSelect(
                    view=self,
                    placeholder="Open a result...",
                    options=[
                        discord.SelectOption(
                            label=media.display_title[:100],
                            value=str(index + start),
                            description=self.option_detail(media=media)[:100],
                        )
                        for index, media in enumerate(self.window)
                    ],
                ),
            )
            container.add_item(picker)

        self.add_item(container)
        self.add_item(self.navigation())

    def page_label(self) -> str:
        """Returns the page indicator for multi-page results."""
        middle_dot: str = self.cog.unicode.middle_dot
        return f"{middle_dot} page {self.page + 1} of {self.pages}" if self.pages > 1 else ""

    def row(self, media: Series) -> str:
        """Returns the two-line summary beside a result's poster."""
        middle_dot: str = self.cog.unicode.middle_dot
        parts: list[str] = [self.status_display(media=media)]

        if self.is_sonarr is True:
            if media.network:
                parts.append(media.network)

            parts.append(f"{media.season_count} seasons")
        else:
            studio: Optional[str] = movie_studio(movie=media)
            if studio:
                parts.append(studio)
            if media.year:
                parts.append(str(media.year))

        if media.in_library is True:
            parts.append("in library")

        detail: str = f" {middle_dot} ".join(parts)
        return f"**{media.display_title}**\n-# {detail}"

    def option_detail(self, media: Series) -> str:
        """Returns the description line for a select option."""
        if media.in_library is True:
            return "Already in library"
        if self.is_sonarr is True:
            return f"TVDB {media.tvdb_id}" if media.tvdb_id else self.status_label(media=media)

        tmdb_id: int = media._raw.get("tmdbId", 0)  # noqa: SLF001
        return f"TMDB {tmdb_id}" if tmdb_id else self.status_label(media=media)

    def navigation(self) -> discord.ui.ActionRow:
        return SearchNavigation(page=self.page, pages=self.pages)

    # Button / select handlers.

    async def close(self, interaction: discord.Interaction) -> None:
        """Dismiss the search panel."""
        self.stop()
        await interaction.response.edit_message(view=NotePanel(note="Search closed."))

    async def open_result(self, interaction: discord.Interaction, value: str) -> None:
        """Open the detail panel for a selected search result."""
        media: Series = self.results[int(value)]
        # If already in the library, fetch the full record for accurate stats.
        if media.in_library is True:
            refreshed: Optional[Series] = await self.api.get_series(series_id=media.id)
            if refreshed is not None:
                media = refreshed

        await interaction.response.edit_message(view=self._build_detail(media=media))

    async def prev_page(self, interaction: discord.Interaction) -> None:
        """Navigate to the previous page."""
        await interaction.response.edit_message(
            view=SearchPanel(cog=self.cog, owner=self.owner, term=self.term, results=self.results, page=self.page - 1),
        )

    async def next_page(self, interaction: discord.Interaction) -> None:
        """Navigate to the next page."""
        await interaction.response.edit_message(
            view=SearchPanel(cog=self.cog, owner=self.owner, term=self.term, results=self.results, page=self.page + 1),
        )


# endregion

# region --- Notification panel ---


class NotificationPanel(discord.ui.LayoutView):
    """Non-interactive announcement sent to a channel when media is added or imported.

    No `timeout` needed since there is nothing interactive on it.

    .. note::
        Send :attr:`files` with the view, media without a poster points at an attachment.

    """

    def __init__(
        self,
        *,
        cog: ArrCog,
        media: Series,
        event: str,
        episodes: Optional[list[Episode]] = None,
    ) -> None:
        super().__init__(timeout=None)
        self.files: list[discord.File] = []

        accent: discord.Colour = NOTIFICATION_ACCENT
        if media.in_library is True:
            accent = accent_for_series(series=media) if isinstance(cog, SonarrCog) else accent_for_movie(movie=media)

        container: discord.ui.Container = discord.ui.Container(accent_colour=accent)

        # Artwork.
        backdrop: Optional[str] = media.fanart or media.banner
        if backdrop is not None:
            container.add_item(
                discord.ui.MediaGallery(discord.MediaGalleryItem(media=backdrop, description=f"{media.title} artwork")),
            )

        # Header.
        container.add_item(discord.ui.TextDisplay(f"## {media.display_title}\n-# {event}"))

        # Episode details. A Sonarr import or upgrade can cover more than one episode.
        if episodes:
            detail: list[str] = [f"**{episode.code}** {cog.unicode.middle_dot} {episode.title}" for episode in episodes]
            quality: Optional[str] = next((episode.file.quality for episode in episodes if episode.file is not None), None)
            if quality is not None:
                detail.append(f"-# {quality}")

            container.add_item(discord.ui.TextDisplay("\n".join(detail)))

        # Poster + overview. A Section accessory has to be a button or a thumbnail.
        poster: Optional[str] = media.poster
        if poster is not None:
            accessory: discord.ui.Item = discord.ui.Thumbnail(media=poster, description=f"{media.title} poster")
        else:
            self.files.append(discord.File(NO_POSTER_PATH, filename="no_poster.png"))
            accessory = discord.ui.Thumbnail(media="attachment://no_poster.png", description="No poster available")

        container.add_item(discord.ui.Section(truncate(text=media.overview), accessory=accessory))

        # Link button.
        if isinstance(cog, SonarrCog):
            web_url: Optional[str] = media.web_url(cog.base_url)
            label: str = "Sonarr"
        else:
            web_url = movie_web_url(movie=media, base_url=cog.base_url)
            label = "Radarr"

        if web_url is not None:
            row: discord.ui.ActionRow = discord.ui.ActionRow()
            row.add_item(
                discord.ui.Button(label=f"Open in {label}", emoji=SERVICE_LOGOS[label], style=discord.ButtonStyle.link, url=web_url),
            )
            container.add_item(row)

        self.add_item(container)


class NotificationCardPanel(discord.ui.LayoutView):
    """Compact horizontal card variant of :class:`NotificationPanel`.

    Same data in a single :class:`~discord.ui.Section` with a poster thumbnail, without the
    backdrop, overview or link button.

    The :attr:`files` list must be forwarded when sending so any `attachment://` thumbnails resolve::

        panel: NotificationCardPanel = NotificationCardPanel(cog=self, media=media, event=event)
        await channel.send(view=panel, files=panel.files)

    """

    def __init__(
        self,
        *,
        cog: ArrCog,
        media: Series,
        event: str,
        episodes: Optional[list[Episode]] = None,
    ) -> None:
        super().__init__(timeout=None)
        self.files: list[discord.File] = []

        accent: discord.Colour = NOTIFICATION_ACCENT
        if media.in_library is True:
            accent = accent_for_series(series=media) if isinstance(cog, SonarrCog) else accent_for_movie(movie=media)

        # Title and event line, then the episodes if there are any.
        middle_dot: str = cog.unicode.middle_dot
        lines: list[str] = [f"**{media.display_title}**", f"-# {event}"]

        if episodes:
            episode_parts: list[str] = [f"**{episode.code}** {middle_dot} {episode.title}" for episode in episodes]
            quality: Optional[str] = next((episode.file.quality for episode in episodes if episode.file is not None), None)
            if quality is not None:
                episode_parts.append(quality)

            lines.append(f"-# {f' {middle_dot} '.join(episode_parts)}")

        # Poster thumbnail, or our fallback image.
        poster: Optional[str] = media.poster
        if poster is not None:
            accessory: discord.ui.Item = discord.ui.Thumbnail(media=poster, description=f"{media.title} poster")
        else:
            self.files.append(discord.File(NO_POSTER_PATH, filename="no_poster.png"))
            accessory = discord.ui.Thumbnail(media="attachment://no_poster.png", description="No poster available")

        container: discord.ui.Container = discord.ui.Container(accent_colour=accent)
        container.add_item(discord.ui.Section("\n".join(lines), accessory=accessory))
        self.add_item(container)


class NotificationSettingsPanel(ArrPanel):
    """Toggle panel for choosing which SignalR events post to the notification channel."""

    def __init__(self, *, cog: ArrCog, owner: OwnerTypeAlias) -> None:
        super().__init__(cog=cog, owner=owner)
        notifications: Optional[NotificationSettings] = cog.notifications

        container: discord.ui.Container = discord.ui.Container(accent_colour=NOTIFICATION_ACCENT)
        container.add_item(
            discord.ui.TextDisplay(f"## {SERVICE_LOGOS[cog.service_name]} {cog.service_name} Notifications"),
        )

        # Channel status.
        if notifications is not None:
            channel = cog.bot.get_channel(notifications.channel_id)
            # DM channels don't have a `mention`, so we fall back to the raw id.
            channel_label: str = (
                channel.mention if isinstance(channel, (discord.abc.GuildChannel, discord.Thread)) else f"`{notifications.channel_id}`"
            )
            container.add_item(discord.ui.TextDisplay(f"-# Posting to {channel_label}"))
        else:
            command_name: str = "sonarr" if isinstance(cog, SonarrCog) else "radarr"
            container.add_item(discord.ui.TextDisplay(f"-# No channel set. Use `/{command_name} notifications #channel` to pick one."))

        # Layout style indicator.
        style_label: str = (
            "Full panel" if notifications is None or notifications.notification_style is NotificationStyle.full else "Compact card"
        )
        container.add_item(discord.ui.TextDisplay(f"-# Layout: **{style_label}**"))

        container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))

        # Event toggles, each section gets its own on/off button.
        for field, label, description in EVENT_TOGGLES:
            enabled: bool = getattr(notifications, field) if notifications is not None else False
            toggle: EventToggle = EventToggle(field=field, enabled=enabled, disabled=notifications is None)
            container.add_item(discord.ui.Section(f"**{label}**\n-# {description}", accessory=toggle))

        container.add_item(discord.ui.Separator())

        container.add_item(NotificationActions(disabled=notifications is None))

        self.add_item(container)

    async def disable_all(self, interaction: discord.Interaction) -> None:
        """Clear the notification settings entirely."""
        if self.cog.notifications is not None:
            await self.cog.notifications.delete()
            self.cog.notifications = None

        await interaction.response.edit_message(
            view=NotificationSettingsPanel(cog=self.cog, owner=self.owner),
        )


# endregion
# endregion


# region --- Panel rows and selects ---


class DetailActions(discord.ui.ActionRow[DetailPanel]):
    """Search, Refresh and Remove for a library item, or Add for one that isn't in the library yet."""

    view: DetailPanel

    def __init__(self, *, media: Series, service_name: str, web_url: Optional[str]) -> None:
        super().__init__()

        # Buttons that don't apply to this item are removed, not just disabled.
        if media.in_library is True:
            self.remove_item(self.add_callback)
        else:
            self.remove_item(self.search_callback)
            self.remove_item(self.refresh_callback)
            self.remove_item(self.remove_callback)

        if web_url is not None:
            self.add_item(
                discord.ui.Button(
                    label=f"Open in {service_name}",
                    emoji=SERVICE_LOGOS.get(service_name),
                    style=discord.ButtonStyle.link,
                    url=web_url,
                ),
            )

    @discord.ui.button(label="Search", emoji=KumaEmojiTable.arr_search)
    async def search_callback(self, interaction: discord.Interaction, item: discord.ui.Button[DetailPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "search_callback")
        await self.view.queue_search(interaction=interaction)

    @discord.ui.button(label="Refresh", emoji=KumaEmojiTable.arr_refresh)
    async def refresh_callback(self, interaction: discord.Interaction, item: discord.ui.Button[DetailPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "refresh_callback")
        await self.view.queue_refresh(interaction=interaction)

    @discord.ui.button(label="Remove", emoji=KumaEmojiTable.arr_remove, style=discord.ButtonStyle.danger)
    async def remove_callback(self, interaction: discord.Interaction, item: discord.ui.Button[DetailPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "remove_callback")
        await self.view.open_remove(interaction=interaction)

    @discord.ui.button(label="Add", emoji=KumaEmojiTable.arr_add, style=discord.ButtonStyle.success)
    async def add_callback(self, interaction: discord.Interaction, item: discord.ui.Button[DetailPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "add_callback")
        await self.view.open_add(interaction=interaction)


class PageRow(discord.ui.ActionRow[Union[ListingPanel, SearchPanel]]):
    """Prev and Next for the paged Arr panels, subclasses add their own button after them."""

    view: Union[ListingPanel, SearchPanel]

    def __init__(self, *, page: int, pages: int) -> None:
        super().__init__()

        # A single page has nothing to turn to.
        if pages <= 1:
            self.remove_item(self.prev_callback)
            self.remove_item(self.next_callback)
        else:
            self.prev_callback.disabled = page == 0
            self.next_callback.disabled = page >= pages - 1

    @discord.ui.button(label="Prev")
    async def prev_callback(self, interaction: discord.Interaction, item: discord.ui.Button[ListingPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "prev_callback")
        await self.view.prev_page(interaction=interaction)

    @discord.ui.button(label="Next")
    async def next_callback(self, interaction: discord.Interaction, item: discord.ui.Button[ListingPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "next_callback")
        await self.view.next_page(interaction=interaction)


class ListingNavigation(PageRow):
    """Paging plus Reload for the library listing."""

    view: ListingPanel  # pyright: ignore[reportIncompatibleVariableOverride]

    @discord.ui.button(label="Reload", emoji=KumaEmojiTable.arr_refresh)
    async def reload_callback(self, interaction: discord.Interaction, item: discord.ui.Button[ListingPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "reload_callback")
        await self.view.reload(interaction=interaction)


class SearchNavigation(PageRow):
    """Paging plus Close for the search results."""

    view: SearchPanel  # pyright: ignore[reportIncompatibleVariableOverride]

    @discord.ui.button(label="Close")
    async def close_callback(self, interaction: discord.Interaction, item: discord.ui.Button[SearchPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "close_callback")
        await self.view.close(interaction=interaction)


class AddActions(discord.ui.ActionRow[AddPanel]):
    """Add, Open it and Cancel for the add panel."""

    view: AddPanel

    def __init__(self, *, chosen: Optional[Series]) -> None:
        super().__init__()

        # Nothing to add until a result is picked, or when it is already in the library.
        self.add_callback.disabled = chosen is None or chosen.in_library is True

        # Open it is only for a result that is already in the library.
        if chosen is None or chosen.in_library is False:
            self.remove_item(self.open_callback)

    @discord.ui.button(label="Add", emoji=KumaEmojiTable.arr_add, style=discord.ButtonStyle.success)
    async def add_callback(self, interaction: discord.Interaction, item: discord.ui.Button[AddPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "add_callback")
        await self.view.perform_add(interaction=interaction)

    @discord.ui.button(label="Open it", emoji=KumaEmojiTable.arr_search)
    async def open_callback(self, interaction: discord.Interaction, item: discord.ui.Button[AddPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "open_callback")
        await self.view.open_chosen(interaction=interaction)

    @discord.ui.button(label="Cancel")
    async def cancel_callback(self, interaction: discord.Interaction, item: discord.ui.Button[AddPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "cancel_callback")
        await self.view.cancel(interaction=interaction)


class RemoveActions(discord.ui.ActionRow[RemovePanel]):
    """The delete-files switch, Remove and Cancel for the removal confirmation."""

    view: RemovePanel

    def __init__(self, *, delete_files: bool, emoji_table: KumaEmojiTable) -> None:
        super().__init__()

        # The files button shows what will happen to them.
        if delete_files is True:
            self.files_callback.label = "Delete files"
            self.files_callback.emoji = emoji_table.arr_remove
            self.files_callback.style = discord.ButtonStyle.danger
        else:
            self.files_callback.emoji = emoji_table.arr_disk

    @discord.ui.button(label="Keep files")
    async def files_callback(self, interaction: discord.Interaction, item: discord.ui.Button[RemovePanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "files_callback")
        await self.view.toggle_files(interaction=interaction)

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger)
    async def remove_callback(self, interaction: discord.Interaction, item: discord.ui.Button[RemovePanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "remove_callback")
        await self.view.confirm_remove(interaction=interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.success)
    async def cancel_callback(self, interaction: discord.Interaction, item: discord.ui.Button[RemovePanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "cancel_callback")
        await self.view.cancel(interaction=interaction)


class StatusActions(discord.ui.ActionRow[StatusPanel]):
    """Refresh, plus a link out to the instance."""

    view: StatusPanel

    def __init__(self, *, service_name: str, base_url: str) -> None:
        super().__init__()
        self.add_item(
            discord.ui.Button(
                label=f"Open in {service_name}",
                emoji=SERVICE_LOGOS.get(service_name),
                style=discord.ButtonStyle.link,
                url=base_url,
            ),
        )

    @discord.ui.button(label="Refresh", emoji=KumaEmojiTable.arr_refresh)
    async def refresh_callback(self, interaction: discord.Interaction, item: discord.ui.Button[StatusPanel]) -> None:  # noqa: ARG002
        LOGGER.debug("<%s.%s>", __class__.__name__, "refresh_callback")
        await self.view.reload(interaction=interaction)


class NotificationActions(discord.ui.ActionRow[NotificationSettingsPanel]):
    """Turns notifications off for the service entirely."""

    view: NotificationSettingsPanel

    def __init__(self, *, disabled: bool) -> None:
        super().__init__()
        self.disable_callback.disabled = disabled

    @discord.ui.button(label="Disable notifications", style=discord.ButtonStyle.danger)
    async def disable_callback(
        self,
        interaction: discord.Interaction,
        item: discord.ui.Button[NotificationSettingsPanel],  # noqa: ARG002
    ) -> None:
        LOGGER.debug("<%s.%s>", __class__.__name__, "disable_callback")
        await self.view.disable_all(interaction=interaction)


class EventToggle(ToggleButton):
    """On/off for one notification event, saved straight to the service's settings."""

    view: NotificationSettingsPanel  # pyright: ignore[reportIncompatibleVariableOverride]

    def __init__(self, *, field: str, enabled: bool, disabled: bool) -> None:
        super().__init__(enabled=enabled, disabled=disabled)
        self.field: str = field

    async def toggled(self, interaction: discord.Interaction, enabled: bool) -> None:
        notifications: Optional[NotificationSettings] = self.view.cog.notifications
        # Someone cleared the settings from another panel, so rebuild to show that.
        if notifications is None:
            await interaction.response.edit_message(view=NotificationSettingsPanel(cog=self.view.cog, owner=self.view.owner))
            return

        setattr(notifications, self.field, enabled)
        await notifications.update()


class LibrarySelect(ArrSelect):
    _view: ListingPanel

    def __init__(self, view: ListingPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.open_item(interaction=interaction, value=self.values[0])


class SearchResultSelect(ArrSelect):
    _view: SearchPanel

    def __init__(self, view: SearchPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.open_result(interaction=interaction, value=self.values[0])


class AddResultSelect(ArrSelect):
    _view: AddPanel

    def __init__(self, view: AddPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.choose_result(interaction=interaction, value=self.values[0])


class ProfileSelect(ArrSelect):
    _view: AddPanel

    def __init__(self, view: AddPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.set_profile(interaction=interaction, value=self.values[0])


class FolderSelect(ArrSelect):
    _view: AddPanel

    def __init__(self, view: AddPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.set_folder(interaction=interaction, value=self.values[0])


class MonitorSelect(ArrSelect):
    _view: SeriesAddPanel

    def __init__(self, view: SeriesAddPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.set_monitor(interaction=interaction, value=self.values[0])


class AvailabilitySelect(ArrSelect):
    _view: MovieAddPanel

    def __init__(self, view: MovieAddPanel, **kwargs: Unpack[SelectParams]) -> None:
        super().__init__(**kwargs)
        self._view = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._view.set_availability(interaction=interaction, value=self.values[0])


# endregion


# region --- Sonarr cog ---


class SonarrCog(ArrCog, name="Sonarr"):
    """Sonarr cog. Reads are served from the :class:`SonarrAPI` cache kept current by SignalR."""

    service_name: ClassVar[str] = "Sonarr"
    ini_section: ClassVar[str] = "SONARR"
    external_db: ClassVar[str] = "TVDB"
    client_cls: ClassVar[type[SonarrAPI]] = SonarrAPI

    sonarr_group = app_commands.Group(name="sonarr", description="Manage the Sonarr library.", guild_only=False)

    def detail_panel(self, *, owner: OwnerTypeAlias, media: Series, note: Optional[str] = None) -> DetailPanel:
        return SeriesDetailPanel(cog=self, owner=owner, media=media, note=note)

    def add_panel(self, *, owner: OwnerTypeAlias, term: str, results: list[Series], chosen: Optional[Series] = None) -> AddPanel:
        return SeriesAddPanel(cog=self, owner=owner, term=term, results=results, chosen=chosen)

    def status_panel(
        self,
        *,
        owner: OwnerTypeAlias,
        status: SystemStatus,
        queue: list[QueueRecord],
        warnings: list[Health],
        mounts: list[DiskSpace],
        library: list[Series],
    ) -> StatusPanel:
        return SeriesStatusPanel(cog=self, owner=owner, status=status, queue=queue, warnings=warnings, mounts=mounts, library=library)

    @sonarr_group.command(name="list", description="Show the Sonarr library.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        filter_by="Only show series whose title contains this.",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    async def sonarr_list(
        self,
        interaction: discord.Interaction,
        filter_by: Optional[str] = None,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Opens the library panel."""
        await self._cmd_list(interaction=interaction, filter_by=filter_by, ephemeral=ephemeral, access=access)

    @sonarr_group.command(name="info", description="Everything Sonarr knows about one series.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        series="Start typing a title from your library.",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    @app_commands.autocomplete(series=ArrCog.autocomplete)
    async def sonarr_info(
        self,
        interaction: discord.Interaction,
        series: str,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Opens the detail panel for one series."""
        await self._cmd_info(interaction=interaction, term=series, ephemeral=ephemeral, access=access)

    @sonarr_group.command(name="search", description="Search TVDB and browse results.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        term="A title, or an id term such as tvdb:121361.",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    async def sonarr_search(
        self,
        interaction: discord.Interaction,
        term: str,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Looks the term up and opens the paginated search panel."""
        await self._cmd_search(interaction=interaction, term=term, ephemeral=ephemeral, access=access)

    @sonarr_group.command(name="add", description="Search TVDB and add a series to Sonarr.")
    @app_commands.check(_has_access)
    @app_commands.describe(term="A title, or an id term such as tvdb:121361.")
    async def sonarr_add(self, interaction: discord.Interaction, term: str) -> None:
        """Looks the term up and opens the add panel."""
        await self._cmd_add(interaction=interaction, term=term)

    @sonarr_group.command(name="remove", description="Remove a series from Sonarr.")
    @app_commands.check(_has_access)
    @app_commands.describe(series="Start typing a title from your library.")
    @app_commands.autocomplete(series=ArrCog.autocomplete)
    async def sonarr_remove(self, interaction: discord.Interaction, series: str) -> None:
        """Opens the removal confirmation."""
        await self._cmd_remove(interaction=interaction, term=series)

    @sonarr_group.command(name="status", description="What Sonarr is downloading, and how it is doing.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    async def sonarr_status(
        self,
        interaction: discord.Interaction,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Opens the instance status panel."""
        await self._cmd_status(interaction=interaction, ephemeral=ephemeral, access=access)

    @sonarr_group.command(name="notifications", description="Configure Sonarr notification events and channel.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        channel="Set or move the notification channel. Omit to open the settings panel.",
        style="Notification layout: full panel with artwork, or a compact card.",
    )
    async def sonarr_notifications(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        style: Optional[NotificationStyle] = None,
    ) -> None:
        """Open the notification settings panel."""
        await self._cmd_notifications(interaction=interaction, channel=channel, style=style)

    sonarr_access_group = app_commands.Group(name="access", description="Manage who can use Sonarr/Radarr commands.", parent=sonarr_group)

    @sonarr_access_group.command(name="list", description="Show who has access to Sonarr/Radarr commands.")
    @app_commands.check(_is_trusted)
    async def sonarr_access_list(self, interaction: discord.Interaction) -> None:
        """List every user on the shared access list."""
        await self.open_access_list(interaction=interaction)

    @sonarr_access_group.command(name="add", description="Grant a user access to Sonarr/Radarr commands.")
    @app_commands.check(_is_trusted)
    @app_commands.describe(user="The user to grant access to.")
    async def sonarr_access_add(self, interaction: discord.Interaction, user: discord.User) -> None:
        """Add a user to the access list."""
        await self.open_access_grant(interaction=interaction, user=user)

    @sonarr_access_group.command(name="remove", description="Revoke a user's access to Sonarr/Radarr commands.")
    @app_commands.check(_is_trusted)
    @app_commands.describe(user="The user to revoke access from.")
    @app_commands.autocomplete(user=ArrCog.autocomp_access)
    async def sonarr_access_remove(self, interaction: discord.Interaction, user: str) -> None:
        """Remove a user from the access list."""
        await self.open_access_revoke(interaction=interaction, user_id=user)


# endregion


# region --- Radarr cog ---


class RadarrCog(ArrCog, name="Radarr"):
    """Radarr cog. Reads are served from the :class:`RadarrAPI` cache kept current by SignalR."""

    service_name: ClassVar[str] = "Radarr"
    ini_section: ClassVar[str] = "RADARR"
    external_db: ClassVar[str] = "TMDB"
    client_cls: ClassVar[type[SonarrAPI]] = RadarrAPI

    radarr_group = app_commands.Group(name="radarr", description="Manage the Radarr library.", guild_only=False)

    def detail_panel(self, *, owner: OwnerTypeAlias, media: Series, note: Optional[str] = None) -> DetailPanel:
        return MovieDetailPanel(cog=self, owner=owner, media=media, note=note)

    def add_panel(self, *, owner: OwnerTypeAlias, term: str, results: list[Series], chosen: Optional[Series] = None) -> AddPanel:
        return MovieAddPanel(cog=self, owner=owner, term=term, results=results, chosen=chosen)

    def status_panel(
        self,
        *,
        owner: OwnerTypeAlias,
        status: SystemStatus,
        queue: list[QueueRecord],
        warnings: list[Health],
        mounts: list[DiskSpace],
        library: list[Series],
    ) -> StatusPanel:
        return MovieStatusPanel(cog=self, owner=owner, status=status, queue=queue, warnings=warnings, mounts=mounts, library=library)

    @radarr_group.command(name="list", description="Show the Radarr library.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        filter_by="Only show movies whose title contains this.",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    async def radarr_list(
        self,
        interaction: discord.Interaction,
        filter_by: Optional[str] = None,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Opens the library panel."""
        await self._cmd_list(interaction=interaction, filter_by=filter_by, ephemeral=ephemeral, access=access)

    @radarr_group.command(name="info", description="Everything Radarr knows about one movie.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        movie="Start typing a title from your library.",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    @app_commands.autocomplete(movie=ArrCog.autocomplete)
    async def radarr_info(
        self,
        interaction: discord.Interaction,
        movie: str,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Opens the detail panel for one movie."""
        await self._cmd_info(interaction=interaction, term=movie, ephemeral=ephemeral, access=access)

    @radarr_group.command(name="search", description="Search TMDB and browse results.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        term="A title, or an id term such as tmdb:550.",
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    async def radarr_search(
        self,
        interaction: discord.Interaction,
        term: str,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Looks the term up and opens the paginated search panel."""
        await self._cmd_search(interaction=interaction, term=term, ephemeral=ephemeral, access=access)

    @radarr_group.command(name="add", description="Search TMDB and add a movie to Radarr.")
    @app_commands.check(_has_access)
    @app_commands.describe(term="A title, or an id term such as tmdb:550.")
    async def radarr_add(self, interaction: discord.Interaction, term: str) -> None:
        """Looks the term up and opens the add panel."""
        await self._cmd_add(interaction=interaction, term=term)

    @radarr_group.command(name="remove", description="Remove a movie from Radarr.")
    @app_commands.check(_has_access)
    @app_commands.describe(movie="Start typing a title from your library.")
    @app_commands.autocomplete(movie=ArrCog.autocomplete)
    async def radarr_remove(self, interaction: discord.Interaction, movie: str) -> None:
        """Opens the removal confirmation."""
        await self._cmd_remove(interaction=interaction, term=movie)

    @radarr_group.command(name="status", description="What Radarr is downloading, and how it is doing.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        ephemeral="Hide the response so only you can see it (default True).",
        access="Who can use the buttons: Public (anyone), Preview (no one), or Only Me (default).",
    )
    async def radarr_status(
        self,
        interaction: discord.Interaction,
        ephemeral: bool = True,
        access: PanelAccess = PanelAccess.only_me,
    ) -> None:
        """Opens the instance status panel."""
        await self._cmd_status(interaction=interaction, ephemeral=ephemeral, access=access)

    @radarr_group.command(name="notifications", description="Configure Radarr notification events and channel.")
    @app_commands.check(_has_access)
    @app_commands.describe(
        channel="Set or move the notification channel. Omit to open the settings panel.",
        style="Notification layout: full panel with artwork, or a compact card.",
    )
    async def radarr_notifications(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        style: Optional[NotificationStyle] = None,
    ) -> None:
        """Open the notification settings panel."""
        await self._cmd_notifications(interaction=interaction, channel=channel, style=style)

    radarr_access_group = app_commands.Group(name="access", description="Manage who can use Sonarr/Radarr commands.", parent=radarr_group)

    @radarr_access_group.command(name="list", description="Show who has access to Sonarr/Radarr commands.")
    @app_commands.check(_is_trusted)
    async def radarr_access_list(self, interaction: discord.Interaction) -> None:
        """List every user on the shared access list."""
        await self.open_access_list(interaction=interaction)

    @radarr_access_group.command(name="add", description="Grant a user access to Sonarr/Radarr commands.")
    @app_commands.check(_is_trusted)
    @app_commands.describe(user="The user to grant access to.")
    async def radarr_access_add(self, interaction: discord.Interaction, user: discord.User) -> None:
        """Add a user to the access list."""
        await self.open_access_grant(interaction=interaction, user=user)

    @radarr_access_group.command(name="remove", description="Revoke a user's access to Sonarr/Radarr commands.")
    @app_commands.check(_is_trusted)
    @app_commands.describe(user="The user to revoke access from.")
    @app_commands.autocomplete(user=ArrCog.autocomp_access)
    async def radarr_access_remove(self, interaction: discord.Interaction, user: str) -> None:
        """Remove a user from the access list."""
        await self.open_access_revoke(interaction=interaction, user_id=user)


# endregion


async def setup(bot: Kuma_Kuma) -> None:  # noqa: D103 # docstring
    await bot.add_cog(SonarrCog(bot=bot))
    await bot.add_cog(RadarrCog(bot=bot))
