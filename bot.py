import os
import re
import sqlite3
import asyncio
import logging
from datetime import datetime, timezone, timedelta

import aiohttp
import discord
import feedparser

from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


# ============================================================
# BUSWATCH CONFIGURATION
# ============================================================

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))

# Railway Volume:
# DB_PATH=/data/buswatch.db
DB_PATH = os.getenv(
    "DB_PATH",
    "buswatch.db"
)

BUSTIMES_API = "https://bustimes.org/api"
GARAGES_URL = "https://www.londonbusroutes.net/garages.htm"

SCC_FEED = (
    "https://networkmanagementcc.blogspot.com/"
    "feeds/posts/default?alt=rss"
)

SCC_CHECK_SECONDS = 240

LIVE_REFRESH_SECONDS = 30
LIVE_TRACK_SECONDS = 600

MAX_PHOTOS_PER_VEHICLE = 4
MAX_ROUTE_VEHICLES = 10
MAX_SELECT_VEHICLES = 25


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format=(
        "%(asctime)s | %(levelname)s | %(message)s"
    )
)

log = logging.getLogger("BusWatch")


# ============================================================
# BOT SETUP
# ============================================================

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

http_session = None


# ============================================================
# DATABASE
# ============================================================

def get_db():
    """
    Opens the SQLite database.
    """

    directory = os.path.dirname(DB_PATH)

    if directory:
        os.makedirs(
            directory,
            exist_ok=True
        )

    connection = sqlite3.connect(
        DB_PATH
    )

    connection.row_factory = (
        sqlite3.Row
    )

    return connection


def init_database():
    """
    Creates all BusWatch database tables.
    """

    with get_db() as db:

        cursor = db.cursor()

        # Bot settings.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        # SCC posts already sent.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS posted_disruptions (
                post_id TEXT PRIMARY KEY,
                posted_at TEXT NOT NULL
            )
            """
        )

        # Vehicle photos.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS vehicle_photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_key TEXT NOT NULL,
                photo_url TEXT NOT NULL,
                filename TEXT,
                added_by TEXT,
                added_at TEXT NOT NULL
            )
            """
        )

        db.commit()

    log.info(
        "Database ready: %s",
        DB_PATH
    )


# ============================================================
# SETTINGS
# ============================================================

def get_setting(key):

    with get_db() as db:

        row = db.execute(
            """
            SELECT value
            FROM settings
            WHERE key = ?
            """,
            (key,)
        ).fetchone()

    if row:
        return row["value"]

    return None


def set_setting(
    key,
    value
):

    with get_db() as db:

        db.execute(
            """
            INSERT INTO settings (
                key,
                value
            )
            VALUES (?, ?)

            ON CONFLICT(key)
            DO UPDATE SET
                value = excluded.value
            """,
            (
                key,
                str(value)
            )
        )

        db.commit()


def get_disruptions_channel_id():

    value = get_setting(
        "disruptions_channel_id"
    )

    if not value:
        return None

    try:
        return int(value)

    except ValueError:
        return None


# ============================================================
# DISRUPTION DATABASE
# ============================================================

def disruption_already_posted(
    post_id
):

    with get_db() as db:

        row = db.execute(
            """
            SELECT post_id
            FROM posted_disruptions
            WHERE post_id = ?
            """,
            (post_id,)
        ).fetchone()

    return row is not None


def mark_disruption_posted(
    post_id
):

    with get_db() as db:

        db.execute(
            """
            INSERT OR IGNORE INTO
            posted_disruptions (
                post_id,
                posted_at
            )
            VALUES (?, ?)
            """,
            (
                post_id,
                datetime.now(
                    timezone.utc
                ).isoformat()
            )
        )

        # Keep the database tidy.
        db.execute(
            """
            DELETE FROM posted_disruptions
            WHERE post_id NOT IN (
                SELECT post_id
                FROM posted_disruptions
                ORDER BY posted_at DESC
                LIMIT 2000
            )
            """
        )

        db.commit()


# ============================================================
# TEXT / VEHICLE HELPERS
# ============================================================

def normalise_vehicle(
    value
):

    return re.sub(
        r"[^A-Z0-9]",
        "",
        str(value).upper()
    )


def clean_html(
    text
):

    if not text:
        return ""

    soup = BeautifulSoup(
        text,
        "html.parser"
    )

    return soup.get_text(
        "\n",
        strip=True
    )


def get_name(
    value,
    default="Unknown"
):

    if isinstance(
        value,
        dict
    ):

        return (
            value.get("name")
            or value.get("title")
            or value.get("code")
            or default
        )

    if isinstance(
        value,
        str
    ):
        return value or default

    return default


# ============================================================
# TIME HELPERS
# ============================================================

def parse_api_datetime(
    value
):

    if not value:
        return None

    try:

        value = str(value).replace(
            "Z",
            "+00:00"
        )

        parsed = datetime.fromisoformat(
            value
        )

        if parsed.tzinfo is None:

            parsed = parsed.replace(
                tzinfo=timezone.utc
            )

        return parsed

    except Exception:
        return None


def format_eta(
    value
):

    parsed = parse_api_datetime(
        value
    )

    if parsed is None:
        return None

    now = datetime.now(
        timezone.utc
    )

    seconds = (
        parsed.astimezone(timezone.utc)
        - now
    ).total_seconds()

    # Ignore stops significantly
    # in the past.
    if seconds < -60:
        return None

    minutes = round(
        seconds / 60
    )

    if minutes <= 0:
        return "Due"

    if minutes == 1:
        return "1 min"

    return f"{minutes} mins"


# ============================================================
# BUSTIMES API
# ============================================================

async def api_get(
    path,
    params=None
):

    if http_session is None:
        raise RuntimeError(
            "HTTP session is not ready."
        )

    url = (
        f"{BUSTIMES_API}/"
        f"{path.lstrip('/')}"
    )

    async with http_session.get(
        url,
        params=params,
        headers={
            "Accept": "application/json",
            "User-Agent": (
                "BusWatch Discord Bot"
            )
        }
    ) as response:

        if response.status != 200:

            text = await response.text()

            raise RuntimeError(
                f"API {response.status}: "
                f"{text[:300]}"
            )

        return await response.json()


def get_results(
    data
):

    if isinstance(
        data,
        list
    ):
        return data

    if isinstance(
        data,
        dict
    ):

        if isinstance(
            data.get("results"),
            list
        ):
            return data["results"]

        if isinstance(
            data.get("data"),
            list
        ):
            return data["data"]

    return []


# ============================================================
# VEHICLE LOOKUP
# ============================================================

async def find_vehicle(
    query
):

    query_clean = normalise_vehicle(
        query
    )

    attempts = [
        {"search": query},
        {"reg": query},
        {"fleet_number": query},
        {"fleet_code": query},
    ]

    for params in attempts:

        try:

            data = await api_get(
                "vehicles/",
                params=params
            )

            results = get_results(
                data
            )

            if not results:
                continue

            # Try exact match first.
            for vehicle in results:

                values = [

                    normalise_vehicle(
                        vehicle.get(
                            "reg",
                            ""
                        )
                    ),

                    normalise_vehicle(
                        vehicle.get(
                            "fleet_number",
                            ""
                        )
                    ),

                    normalise_vehicle(
                        vehicle.get(
                            "fleet_code",
                            ""
                        )
                    )
                ]

                if query_clean in values:
                    return vehicle

            return results[0]

        except Exception as error:

            log.warning(
                "Vehicle lookup failed: %s",
                error
            )

    return None


# ============================================================
# SERVICE LOOKUP
# ============================================================

async def find_service(
    route
):

    route = route.strip().upper()

    attempts = [
        {"line_name": route},
        {"search": route}
    ]

    for params in attempts:

        try:

            data = await api_get(
                "services/",
                params=params
            )

            results = get_results(
                data
            )

            for service in results:

                line_name = str(
                    service.get(
                        "line_name",
                        ""
                    )
                ).upper()

                if line_name == route:
                    return service

            if results:
                return results[0]

        except Exception as error:

            log.warning(
                "Service lookup failed: %s",
                error
            )

    return None


# ============================================================
# ROUTE VEHICLES
# ============================================================

async def get_route_journeys(
    route
):

    route = route.strip().upper()

    attempts = [
        {
            "route_name": route,
            "limit": 100
        },
        {
            "search": route,
            "limit": 100
        }
    ]

    results_found = []
    seen = set()

    for params in attempts:

        try:

            data = await api_get(
                "vehicle-journeys/",
                params=params
            )

            results = get_results(
                data
            )

            for journey in results:

                journey_route = str(
                    journey.get(
                        "route_name",
                        ""
                    )
                ).upper()

                if journey_route != route:
                    continue

                journey_id = str(
                    journey.get(
                        "id",
                        ""
                    )
                )

                if not journey_id:
                    continue

                if journey_id in seen:
                    continue

                seen.add(
                    journey_id
                )

                results_found.append(
                    journey
                )

        except Exception as error:

            log.warning(
                "Route journey lookup failed: %s",
                error
            )

    return results_found


# ============================================================
# JOURNEY LIVE DETAILS
# ============================================================

async def get_journey_details(
    journey_id
):

    try:

        return await api_get(
            f"vehicle-journeys/"
            f"{journey_id}/details/"
        )

    except Exception as error:

        log.debug(
            "Journey details failed "
            "%s: %s",
            journey_id,
            error
        )

        return None


async def get_next_stop_eta(
    journey
):

    journey_id = journey.get("id")

    if not journey_id:
        return (
            None,
            None
        )

    details = await get_journey_details(
        journey_id
    )

    if not details:
        return (
            None,
            None
        )

    trip = details.get("trip") or {}

    times = trip.get("times") or []

    for stop_time in times:

        stop = (
            stop_time.get("stop")
            or {}
        )

        stop_name = (
            stop.get("name")
            or "Unknown stop"
        )

        expected = (

            stop_time.get(
                "expected_arrival_time"
            )

            or stop_time.get(
                "expected_departure_time"
            )

            or stop_time.get(
                "aimed_arrival_time"
            )

            or stop_time.get(
                "aimed_departure_time"
            )
        )

        eta = format_eta(
            expected
        )

        if eta:

            return (
                stop_name,
                eta
            )

    return (
        None,
        None
    )


# ============================================================
# VEHICLE PHOTO DATABASE
# ============================================================

def get_vehicle_photos(
    vehicle
):

    keys = []

    for field in [
        "reg",
        "fleet_number",
        "fleet_code"
    ]:

        value = vehicle.get(
            field
        )

        if value:

            keys.append(
                normalise_vehicle(
                    value
                )
            )

    if not keys:
        return []

    placeholders = ",".join(
        "?"
        for _ in keys
    )

    query = f"""
        SELECT
            photo_url,
            filename,
            added_by,
            added_at
        FROM vehicle_photos
        WHERE vehicle_key IN (
            {placeholders}
        )
        ORDER BY id DESC
        LIMIT ?
    """

    with get_db() as db:

        rows = db.execute(
            query,
            (
                *keys,
                MAX_PHOTOS_PER_VEHICLE
            )
        ).fetchall()

    return [
        dict(row)
        for row in rows
    ]


def add_vehicle_photo(
    vehicle_key,
    photo_url,
    filename,
    added_by
):

    vehicle_key = normalise_vehicle(
        vehicle_key
    )

    with get_db() as db:

        db.execute(
            """
            INSERT INTO vehicle_photos (
                vehicle_key,
                photo_url,
                filename,
                added_by,
                added_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                vehicle_key,
                photo_url,
                filename,
                added_by,
                datetime.now(
                    timezone.utc
                ).isoformat()
            )
        )

        # Keep only the newest 4
        # images for each vehicle.
        db.execute(
            """
            DELETE FROM vehicle_photos
            WHERE vehicle_key = ?
            AND id NOT IN (
                SELECT id
                FROM vehicle_photos
                WHERE vehicle_key = ?
                ORDER BY id DESC
                LIMIT ?
            )
            """,
            (
                vehicle_key,
                vehicle_key,
                MAX_PHOTOS_PER_VEHICLE
            )
        )

        db.commit()

        count = db.execute(
            """
            SELECT COUNT(*)
            FROM vehicle_photos
            WHERE vehicle_key = ?
            """,
            (vehicle_key,)
        ).fetchone()[0]

    return count


# ============================================================
# GARAGE CACHE
# ============================================================

garage_cache = {
    "time": 0,
    "data": {}
}


async def load_garages():

    now = (
        asyncio.get_running_loop().time()
    )

    if (
        garage_cache["data"]
        and now - garage_cache["time"] < 3600
    ):
        return garage_cache["data"]

    async with http_session.get(
        GARAGES_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(compatible; BusWatch/1.0)"
            )
        }
    ) as response:

        response.raise_for_status()

        html = await response.text(
            errors="ignore"
        )

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    garages = {}

    for row in soup.find_all("tr"):

        cells = row.find_all(
            ["td", "th"]
        )

        values = [
            cell.get_text(
                " ",
                strip=True
            )
            for cell in cells
        ]

        if len(values) < 5:
            continue

        code = values[0].strip().upper()

        clean_code = code.strip(
            "()"
        )

        if not re.fullmatch(
            r"[A-Z]{1,3}",
            clean_code
        ):
            continue

        if clean_code in {
            "CODE",
            "PVR",
            "ROUTES"
        }:
            continue

        garages[clean_code] = {
            "code": clean_code,
            "name": (
                values[1]
                if len(values) > 1
                else "Unknown"
            ),
            "address": (
                values[2]
                if len(values) > 2
                else "Unknown"
            ),
            "routes": (
                values[3]
                if len(values) > 3
                else "Unknown"
            ),
            "pvr": (
                values[4]
                if len(values) > 4
                else "Unknown"
            ),
            "lbsl_code": (
                values[5]
                if len(values) > 5
                else clean_code
            )
        }

    garage_cache["time"] = now
    garage_cache["data"] = garages

    return garages


async def get_garage_info(
    code
):

    garages = await load_garages()

    return garages.get(
        code.upper().strip()
    )


# ============================================================
# VEHICLE EMBED
# ============================================================

def make_vehicle_embed(
    vehicle
):

    registration = (
        vehicle.get("reg")
        or "Unknown"
    )

    fleet_number = (
        vehicle.get("fleet_number")
        or vehicle.get("fleet_code")
        or "Unknown"
    )

    operator = get_name(
        vehicle.get("operator")
    )

    garage = get_name(
        vehicle.get("garage")
    )

    vehicle_type = get_name(
        vehicle.get("vehicle_type")
    )

    embed = discord.Embed(
        title=(
            f"🚌 {fleet_number} "
            f"({registration})"
        ),
        description=(
            f"**{vehicle_type}**\n\n"
            f"🏢 **Operator:** {operator}\n"
            f"🏭 **Garage:** {garage}"
        )
    )

    previous_reg = vehicle.get(
        "previous_reg"
    )

    if previous_reg:

        embed.add_field(
            name="Previous registration",
            value=str(
                previous_reg
            ),
            inline=True
        )

    branding = vehicle.get(
        "branding"
    )

    if branding:

        embed.add_field(
            name="Branding",
            value=str(branding),
            inline=True
        )

    embed.set_footer(
        text=(
            "BusWatch • Vehicle data "
            "from bustimes.org"
        )
    )

    return embed


# ============================================================
# PHOTO VIEW
# ============================================================

class PhotoView(
    discord.ui.View
):

    def __init__(
        self,
        photos
    ):

        super().__init__(
            timeout=300
        )

        self.photos = photos

        for index, photo in enumerate(
            photos,
            start=1
        ):

            button = discord.ui.Button(
                label=f"Image {index}",
                style=(
                    discord.ButtonStyle.secondary
                )
            )

            async def callback(
                interaction,
                selected_photo=photo
            ):

                embed = discord.Embed(
                    title=(
                        "🖼️ BusWatch "
                        "Vehicle Photo"
                    )
                )

                embed.set_image(
                    url=selected_photo[
                        "photo_url"
                    ]
                )

                if selected_photo.get(
                    "added_by"
                ):

                    embed.set_footer(
                        text=(
                            "Added by "
                            f"{selected_photo['added_by']}"
                        )
                    )

                await interaction.response.send_message(
                    embed=embed,
                    ephemeral=True
                )

            button.callback = callback

            self.add_item(button)


# ============================================================
# ROUTE VEHICLE SELECT
# ============================================================

class RouteVehicleSelect(
    discord.ui.Select
):

    def __init__(
        self,
        journeys
    ):

        self.journeys = {}

        options = []

        for index, journey in enumerate(
            journeys[:MAX_SELECT_VEHICLES]
        ):

            journey_id = str(
                journey.get(
                    "id",
                    index
                )
            )

            self.journeys[
                journey_id
            ] = journey

            vehicle = (
                journey.get("vehicle")
                or {}
            )

            fleet = (
                vehicle.get("fleet_code")
                or vehicle.get(
                    "fleet_number"
                )
                or "Unknown"
            )

            registration = (
                vehicle.get("reg")
                or "Unknown"
            )

            destination = (
                journey.get("destination")
                or "Unknown destination"
            )

            options.append(
                discord.SelectOption(
                    label=(
                        f"{fleet} "
                        f"({registration})"
                    )[:100],
                    description=(
                        f"→ {destination}"
                    )[:100],
                    value=journey_id
                )
            )

        super().__init__(
            placeholder=(
                "Select vehicle from results"
            ),
            options=options
        )

    async def callback(
        self,
        interaction
    ):

        journey = self.journeys[
            self.values[0]
        ]

        vehicle_data = (
            journey.get("vehicle")
            or {}
        )

        query = (
            vehicle_data.get("reg")
            or vehicle_data.get(
                "fleet_number"
            )
            or vehicle_data.get(
                "fleet_code"
            )
        )

        if not query:

            await interaction.response.send_message(
                "❌ Vehicle information "
                "is unavailable.",
                ephemeral=True
            )

            return

        await interaction.response.defer(
            ephemeral=True
        )

        vehicle = await find_vehicle(
            query
        )

        if not vehicle:
            vehicle = vehicle_data

        embed = make_vehicle_embed(
            vehicle
        )

        next_stop, eta = (
            await get_next_stop_eta(
                journey
            )
        )

        if next_stop:

            embed.add_field(
                name="Live journey",
                value=(
                    f"📍 **Next stop:** "
                    f"{next_stop}\n"
                    f"🕐 **ETA:** {eta}"
                ),
                inline=False
            )

        photos = get_vehicle_photos(
            vehicle
        )

        view = None

        if photos:

            embed.set_image(
                url=photos[0][
                    "photo_url"
                ]
            )

            view = PhotoView(
                photos
            )

        await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True
        )


# ============================================================
# ROUTE VIEW
# ============================================================

class RouteTrackingView(
    discord.ui.View
):

    def __init__(
        self,
        route,
        journeys
    ):

        super().__init__(
            timeout=LIVE_TRACK_SECONDS
        )

        self.route = route

        if journeys:

            self.add_item(
                RouteVehicleSelect(
                    journeys
                )
            )

    @discord.ui.button(
        label="Refresh now",
        emoji="🔄",
        style=discord.ButtonStyle.secondary
    )
    async def refresh_button(
        self,
        interaction,
        button
    ):

        await interaction.response.defer()

        service = await find_service(
            self.route
        )

        journeys = await get_route_journeys(
            self.route
        )

        embed = await build_route_embed(
            self.route,
            service,
            journeys
        )

        view = RouteTrackingView(
            self.route,
            journeys
        )

        await interaction.edit_original_response(
            embed=embed,
            view=view
        )


# ============================================================
# ROUTE EMBED
# ============================================================

async def build_route_embed(
    route,
    service,
    journeys,
    expires_at=None
):

    route = route.upper()

    operator = "Unknown"

    description = (
        "Live route information"
    )

    if service:

        operator_data = service.get(
            "operator"
        )

        if isinstance(
            operator_data,
            list
        ):

            operator = ", ".join(
                get_name(item)
                for item in operator_data
            )

        else:

            operator = get_name(
                operator_data
            )

        description = (
            service.get(
                "description"
            )
            or description
        )

    embed = discord.Embed(
        title=(
            f"🚌 Route {route} "
            "• Live Tracking"
        ),
        description=(
            f"**{operator}**\n\n"
            f"**{route}** — "
            f"{description}\n\n"
            "━━━━━━━━━━━━━━━━━━"
            f"\n**{len(journeys)} "
            "vehicles tracking** 🔴"
        )
    )

    if journeys:

        lines = []

        for journey in journeys[
            :MAX_ROUTE_VEHICLES
        ]:

            vehicle = (
                journey.get("vehicle")
                or {}
            )

            fleet = (
                vehicle.get("fleet_code")
                or vehicle.get(
                    "fleet_number"
                )
                or "Unknown"
            )

            registration = (
                vehicle.get("reg")
                or "Unknown"
            )

            destination = (
                journey.get("destination")
                or "Unknown destination"
            )

            line = (
                f"🚌 **{fleet} "
                f"({registration})**\n"
                f"→ {destination}"
            )

            next_stop, eta = (
                await get_next_stop_eta(
                    journey
                )
            )

            if next_stop:

                line += (
                    f"\n📍 {next_stop}"
                    f"\n🕐 Arriving in "
                    f"**{eta}**"
                )

            lines.append(line)

        value = "\n\n".join(
            lines
        )

        # Discord field limit.
        if len(value) > 1024:

            value = (
                value[:1020]
                + "..."
            )

        embed.add_field(
            name="Live vehicles",
            value=value,
            inline=False
        )

    else:

        embed.add_field(
            name="Live vehicles",
            value=(
                "No live vehicles were "
                "returned right now."
            ),
            inline=False
        )

    footer = (
        "BusWatch • Updates every "
        f"{LIVE_REFRESH_SECONDS} seconds"
    )

    if expires_at:

        remaining = max(
            0,
            int(
                (
                    expires_at
                    - datetime.now(
                        timezone.utc
                    )
                ).total_seconds()
                / 60
            )
        )

        footer += (
            f" • ~{remaining} mins "
            "remaining"
        )

    embed.set_footer(
        text=footer
    )

    return embed


# ============================================================
# LIVE ROUTE UPDATER
# ============================================================

async def update_route_for_10_minutes(
    message,
    route
):

    expires_at = (
        datetime.now(timezone.utc)
        + timedelta(
            seconds=LIVE_TRACK_SECONDS
        )
    )

    while (
        datetime.now(timezone.utc)
        < expires_at
    ):

        await asyncio.sleep(
            LIVE_REFRESH_SECONDS
        )

        try:

            service = await find_service(
                route
            )

            journeys = await get_route_journeys(
                route
            )

            embed = await build_route_embed(
                route,
                service,
                journeys,
                expires_at
            )

            view = RouteTrackingView(
                route,
                journeys
            )

            await message.edit(
                embed=embed,
                view=view
            )

        except discord.NotFound:
            return

        except Exception as error:

            log.warning(
                "Live route update failed: %s",
                error
            )

    try:

        service = await find_service(
            route
        )

        journeys = await get_route_journeys(
            route
        )

        embed = await build_route_embed(
            route,
            service,
            journeys
        )

        embed.set_footer(
            text=(
                "BusWatch • Live tracking "
                "ended after 10 minutes"
            )
        )

        view = RouteTrackingView(
            route,
            journeys
        )

        await message.edit(
            embed=embed,
            view=view
        )

    except Exception as error:

        log.warning(
            "Could not finish route "
            "tracking: %s",
            error
        )


# ============================================================
# /TRACK-ROUTE
# ============================================================

@bot.tree.command(
    name="track-route",
    description=(
        "Track a bus route live "
        "for 10 minutes"
    )
)
@app_commands.describe(
    route=(
        "Route number, for example "
        "U5, 119 or 341"
    )
)
async def track_route(
    interaction,
    route: str
):

    route = route.upper().strip()

    await interaction.response.defer(
        thinking=True
    )

    try:

        service = await find_service(
            route
        )

        journeys = await get_route_journeys(
            route
        )

        expires_at = (
            datetime.now(timezone.utc)
            + timedelta(
                seconds=LIVE_TRACK_SECONDS
            )
        )

        embed = await build_route_embed(
            route,
            service,
            journeys,
            expires_at
        )

        view = RouteTrackingView(
            route,
            journeys
        )

        message = await interaction.followup.send(
            embed=embed,
            view=view,
            wait=True
        )

        asyncio.create_task(
            update_route_for_10_minutes(
                message,
                route
            )
        )

    except Exception as error:

        log.exception(
            "Track route failed"
        )

        await interaction.followup.send(
            "❌ BusWatch couldn't load "
            "that route.",
            ephemeral=True
        )


# ============================================================
# /TRACK
# ============================================================

@bot.tree.command(
    name="track",
    description=(
        "Track a vehicle and "
        "show its information"
    )
)
@app_commands.describe(
    vehicle=(
        "Registration or fleet "
        "number, e.g. SN69ZRV"
    )
)
async def track(
    interaction,
    vehicle: str
):

    await interaction.response.defer(
        thinking=True
    )

    result = await find_vehicle(
        vehicle
    )

    if not result:

        await interaction.followup.send(
            f"❌ Couldn't find `{vehicle}`.",
            ephemeral=True
        )

        return

    embed = make_vehicle_embed(
        result
    )

    photos = get_vehicle_photos(
        result
    )

    view = None

    if photos:

        embed.set_image(
            url=photos[0][
                "photo_url"
            ]
        )

        embed.add_field(
            name="📸 Photos",
            value=(
                f"{len(photos)} saved "
                "photo(s)"
            ),
            inline=False
        )

        view = PhotoView(
            photos
        )

    await interaction.followup.send(
        embed=embed,
        view=view
    )


# ============================================================
# /VEHICLE-INFO
# ============================================================

@bot.tree.command(
    name="vehicle-info",
    description=(
        "Look up information about "
        "a bus"
    )
)
@app_commands.describe(
    vehicle=(
        "Registration or fleet number"
    )
)
async def vehicle_info(
    interaction,
    vehicle: str
):

    await interaction.response.defer(
        thinking=True
    )

    result = await find_vehicle(
        vehicle
    )

    if not result:

        await interaction.followup.send(
            f"❌ Couldn't find `{vehicle}`.",
            ephemeral=True
        )

        return

    embed = make_vehicle_embed(
        result
    )

    await interaction.followup.send(
        embed=embed
    )


# ============================================================
# /ADD-PHOTO
# ============================================================

@bot.tree.command(
    name="add-photo",
    description=(
        "Add a photo to a bus"
    )
)
@app_commands.describe(
    vehicle=(
        "Registration or fleet number"
    ),
    photo=(
        "Upload a photo of the bus"
    )
)
async def add_photo(
    interaction,
    vehicle: str,
    photo: discord.Attachment
):

    if (
        photo.content_type
        and not photo.content_type.startswith(
            "image/"
        )
    ):

        await interaction.response.send_message(
            "❌ Please upload an image.",
            ephemeral=True
        )

        return

    await interaction.response.defer(
        thinking=True,
        ephemeral=True
    )

    result = await find_vehicle(
        vehicle
    )

    if result:

        vehicle_key = (
            result.get("reg")
            or result.get(
                "fleet_number"
            )
            or result.get(
                "fleet_code"
            )
            or vehicle
        )

    else:

        vehicle_key = vehicle

    count = add_vehicle_photo(
        vehicle_key=vehicle_key,
        photo_url=photo.url,
        filename=photo.filename,
        added_by=str(
            interaction.user
        )
    )

    await interaction.followup.send(
        (
            f"✅ Photo added to "
            f"**{vehicle_key}**.\n"
            f"📸 **{count}/"
            f"{MAX_PHOTOS_PER_VEHICLE}** "
            "photos saved."
        ),
        ephemeral=True
    )


# ============================================================
# /GARAGE-INFO
# ============================================================

@bot.tree.command(
    name="garage-info",
    description=(
        "Look up a London bus garage"
    )
)
@app_commands.describe(
    garage=(
        "Garage code, e.g. DH, "
        "HT, AV or X"
    )
)
async def garage_info(
    interaction,
    garage: str
):

    await interaction.response.defer(
        thinking=True
    )

    try:

        info = await get_garage_info(
            garage
        )

        if not info:

            await interaction.followup.send(
                (
                    f"❌ Couldn't find garage "
                    f"`{garage.upper()}`."
                ),
                ephemeral=True
            )

            return

        embed = discord.Embed(
            title=(
                f"🏭 {info['code']} "
                f"— {info['name']}"
            )
        )

        embed.add_field(
            name="📍 Address",
            value=info["address"][:1024],
            inline=False
        )

        embed.add_field(
            name="🚌 London routes",
            value=info["routes"][:1024],
            inline=False
        )

        embed.add_field(
            name="📊 Route PVR",
            value=info["pvr"],
            inline=True
        )

        embed.add_field(
            name="🔖 LBSL code",
            value=info["lbsl_code"],
            inline=True
        )

        embed.set_footer(
            text=(
                "BusWatch • Garage data "
                "from London Bus Routes"
            )
        )

        await interaction.followup.send(
            embed=embed
        )

    except Exception as error:

        log.exception(
            "Garage lookup failed"
        )

        await interaction.followup.send(
            "❌ BusWatch couldn't load "
            "garage information.",
            ephemeral=True
        )


# ============================================================
# /SET-DISRUPTIONS-CHANNEL
# ============================================================

@bot.tree.command(
    name="set-disruptions-channel",
    description=(
        "Set where SCC diversion "
        "alerts are posted"
    )
)
@app_commands.checks.has_permissions(
    manage_guild=True
)
@app_commands.describe(
    channel=(
        "The channel for SCC alerts"
    )
)
async def set_disruptions_channel(
    interaction,
    channel: discord.TextChannel
):

    set_setting(
        "disruptions_channel_id",
        channel.id
    )

    await interaction.response.send_message(
        (
            "✅ **BusWatch disruptions "
            "channel set!**\n\n"
            f"🚨 SCC diversions will now "
            f"be posted in {channel.mention}."
        ),
        ephemeral=True
    )


# ============================================================
# SCC RSS
# ============================================================

async def fetch_scc_feed():

    async with http_session.get(
        SCC_FEED,
        headers={
            "User-Agent": (
                "BusWatch/1.0 "
                "(Discord Bus Bot)"
            )
        }
    ) as response:

        response.raise_for_status()

        content = await response.read()

    return feedparser.parse(
        content
    )


async def post_disruption(
    entry
):

    channel_id = (
        get_disruptions_channel_id()
    )

    if not channel_id:

        log.info(
            "No disruptions channel set."
        )

        return False

    channel = bot.get_channel(
        channel_id
    )

    if channel is None:

        try:

            channel = await bot.fetch_channel(
                channel_id
            )

        except Exception as error:

            log.warning(
                "Cannot find disruptions "
                "channel: %s",
                error
            )

            return False

    title = clean_html(
        entry.get(
            "title",
            "Bus Diversion"
        )
    )

    description = clean_html(
        entry.get(
            "summary",
            ""
        )
    )

    if len(description) > 4000:

        description = (
            description[:3997]
            + "..."
        )

    embed = discord.Embed(
        title=(
            f"🚨 {title[:250]}"
        ),
        description=(
            description
            or "No diversion details available."
        ),
        url=entry.get("link") or None,
        timestamp=datetime.now(
            timezone.utc
        )
    )

    published = entry.get(
        "published"
    )

    if published:

        embed.add_field(
            name="Published",
            value=published[:1024],
            inline=False
        )

    embed.set_footer(
        text=(
            "BusWatch • "
            "Network Management CC"
        )
    )

    try:

        await channel.send(
            embed=embed
        )

        return True

    except Exception as error:

        log.warning(
            "Could not post disruption: %s",
            error
        )

        return False


# ============================================================
# SCC CHECK EVERY 4 MINUTES
# ============================================================

@tasks.loop(
    seconds=SCC_CHECK_SECONDS
)
async def check_disruptions():

    try:

        # Don't fetch/post until a channel
        # has actually been configured.
        if not get_disruptions_channel_id():

            log.info(
                "SCC check skipped - "
                "no channel configured."
            )

            return

        feed = await fetch_scc_feed()

        entries = feed.entries

        if not entries:
            return

        # Process oldest first.
        new_entries = []

        for entry in reversed(entries):

            post_id = (
                entry.get("id")
                or entry.get("link")
            )

            if not post_id:
                continue

            if disruption_already_posted(
                post_id
            ):
                continue

            new_entries.append(
                (
                    post_id,
                    entry
                )
            )

        for post_id, entry in new_entries:

            success = await post_disruption(
                entry
            )

            if success:

                mark_disruption_posted(
                    post_id
                )

            await asyncio.sleep(1)

        log.info(
            "SCC check complete."
        )

    except Exception as error:

        log.exception(
            "SCC check failed: %s",
            error
        )


@check_disruptions.before_loop
async def before_scc_check():

    await bot.wait_until_ready()


# ============================================================
# ERROR HANDLING
# ============================================================

@set_disruptions_channel.error
async def set_disruptions_channel_error(
    interaction,
    error
):

    if isinstance(
        error,
        app_commands.MissingPermissions
    ):

        message = (
            "❌ You need the **Manage "
            "Server** permission to "
            "change the disruptions channel."
        )

    else:

        log.warning(
            "Command error: %s",
            error
        )

        message = (
            "❌ Something went wrong."
        )

    if interaction.response.is_done():

        await interaction.followup.send(
            message,
            ephemeral=True
        )

    else:

        await interaction.response.send_message(
            message,
            ephemeral=True
        )


# ============================================================
# BOT READY
# ============================================================

@bot.event
async def on_ready():

    log.info(
        "Logged in as %s",
        bot.user
    )

    try:

        if GUILD_ID:

            guild = discord.Object(
                id=GUILD_ID
            )

            bot.tree.copy_global_to(
                guild=guild
            )

            synced = await bot.tree.sync(
                guild=guild
            )

            log.info(
                "Synced %s commands "
                "to guild.",
                len(synced)
            )

        else:

            synced = await bot.tree.sync()

            log.info(
                "Synced %s global commands.",
                len(synced)
            )

    except Exception:

        log.exception(
            "Command sync failed"
        )

    if not check_disruptions.is_running():

        check_disruptions.start()

    log.info(
        "BusWatch is online."
    )

    log.info(
        "SCC checks every %s minutes.",
        SCC_CHECK_SECONDS // 60
    )


# ============================================================
# MAIN
# ============================================================

async def main():

    global http_session

    if not DISCORD_TOKEN:

        raise RuntimeError(
            "DISCORD_TOKEN is missing. "
            "Add it to Railway Variables."
        )

    init_database()

    timeout = aiohttp.ClientTimeout(
        total=30
    )

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as session:

        http_session = session

        await bot.start(
            DISCORD_TOKEN
        )


if __name__ == "__main__":

    try:

        asyncio.run(
            main()
        )

    except KeyboardInterrupt:

        log.info(
            "BusWatch stopped."
        )
