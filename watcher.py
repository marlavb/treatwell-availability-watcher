#!/usr/bin/env python3
"""Poll Treatwell availability and notify about newly open appointments."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
import tomllib


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.toml"
STATE_PATH = ROOT / "state.json"
LOG_PATH = ROOT / "watcher.log"
BOOKING_BASE_URL = "https://www.treatwell.nl/availability"
SALON_URL = "https://www.treatwell.nl/salon/de-artiesten-amsterdam/"
MINIMUM_CHECK_INTERVAL = timedelta(minutes=15)
REQUEST_TIMEOUT_SECONDS = 25
REQUEST_RETRIES = 3
REQUEST_PAUSE_SECONDS = 1.5

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.6.2 Safari/605.1.15"
)
REQUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
    "User-Agent": USER_AGENT,
    "Referer": SALON_URL,
}


class WatcherError(Exception):
    """An expected operational or response-format error."""


class ScriptCollector(HTMLParser):
    """Collect script elements without scraping rendered page text."""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self._current = {"id": dict(attrs).get("id") or "", "text": ""}
            self.scripts.append(self._current)

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script":
            self._current = None


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()],
    )


def load_config() -> dict[str, Any]:
    try:
        with CONFIG_PATH.open("rb") as config_file:
            config = tomllib.load(config_file)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise WatcherError(f"Kan config.toml niet lezen: {exc}") from exc

    environment_fields = {
        "VENUE_ID": "venue_id",
        "MENU_ITEM_ID": "menu_item_id",
        "OPTION_ID": "option_id",
        "TREATMENT_NAME": "treatment_name",
        "CUTOFF_DATE": "cutoff_date",
        "TIMEZONE": "timezone",
    }
    for environment_name, config_name in environment_fields.items():
        if os.environ.get(environment_name):
            config[config_name] = os.environ[environment_name].strip()
    if os.environ.get("PREFERRED_WEEKDAYS"):
        try:
            config["preferred_weekdays"] = [
                int(value.strip()) for value in os.environ["PREFERRED_WEEKDAYS"].split(",") if value.strip()
            ]
        except ValueError as exc:
            raise WatcherError("PREFERRED_WEEKDAYS moet een kommagescheiden lijst met dag-nummers zijn") from exc
    if os.environ.get("PREFERRED_TIMES"):
        config["preferred_times"] = [
            value.strip() for value in os.environ["PREFERRED_TIMES"].split(",") if value.strip()
        ]

    required = ("venue_id", "menu_item_id", "option_id", "cutoff_date")
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise WatcherError(f"Ontbrekende configuratievelden: {', '.join(missing)}")
    try:
        date.fromisoformat(str(config["cutoff_date"]))
    except ValueError as exc:
        raise WatcherError("cutoff_date moet YYYY-MM-DD zijn") from exc

    config["ntfy_topic"] = os.environ.get("NTFY_TOPIC", config.get("ntfy_topic", "")).strip()
    return config


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {"schema_version": 1, "last_check_at": None, "notified_slots": {}, "broken_alerted": False}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WatcherError(f"Kan state.json niet lezen: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise WatcherError("Onverwacht state.json-formaat; controleer het bestand")
    if not isinstance(state.get("notified_slots"), dict):
        raise WatcherError("state.json bevat geen geldige notified_slots-map")
    return state


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=STATE_PATH.parent, delete=False
    ) as temporary:
        json.dump(state, temporary, ensure_ascii=False, indent=2)
        temporary.write("\n")
        temporary_path = Path(temporary.name)
    temporary_path.replace(STATE_PATH)


def make_booking_url(config: dict[str, Any], booking_date: date) -> str:
    proposed_services = json.dumps(
        [{"menuItemId": str(config["menu_item_id"]), "optionIds": [str(config["option_id"])]}],
        separators=(",", ":"),
    )
    query = urlencode(
        {
            "venueId": str(config["venue_id"]),
            "proposedServices": proposed_services,
            "date": booking_date.isoformat(),
        }
    )
    return f"{BOOKING_BASE_URL}?{query}"


def parse_global_state(html: str) -> dict[str, Any]:
    parser = ScriptCollector()
    parser.feed(html)
    script = next((item["text"] for item in parser.scripts if item["id"] == "global-state"), None)
    if not script:
        raise WatcherError("Geen ingebedde global-state gevonden (pagina gewijzigd of WAF-challenge)")
    start, end = script.find("{"), script.rfind("}")
    if start < 0 or end < start:
        raise WatcherError("global-state bevat geen parsebare JSON")
    try:
        payload = json.loads(script[start : end + 1])
    except json.JSONDecodeError as exc:
        raise WatcherError(f"global-state JSON is ongeldig: {exc}") from exc
    if not isinstance(payload, dict):
        raise WatcherError("global-state heeft een onverwacht formaat")
    return payload


def fetch_page(config: dict[str, Any], requested_date: date) -> dict[str, Any]:
    url = make_booking_url(config, requested_date)
    last_error: Exception | None = None
    for attempt in range(REQUEST_RETRIES):
        try:
            response = requests.get(url, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
            logging.info("Availability request voor %s: HTTP %s", requested_date, response.status_code)
            if response.status_code in (403, 202):
                raise WatcherError(f"HTTP {response.status_code}; mogelijk blokkeert de WAF de request")
            response.raise_for_status()
            return parse_global_state(response.text)
        except (requests.RequestException, WatcherError) as exc:
            last_error = exc
            if attempt + 1 < REQUEST_RETRIES:
                delay = 2**attempt
                logging.warning("Request mislukt (%s); retry over %s s", exc, delay)
                time.sleep(delay)
    raise WatcherError(f"Availability-request mislukt na {REQUEST_RETRIES} pogingen: {last_error}")


def validate_and_read_days(
    payload: dict[str, Any], config: dict[str, Any], requested_date: date, cutoff_date: date
) -> tuple[dict[str, list[str]], date]:
    if payload.get("serverError") is True:
        raise WatcherError("Treatwell markeert de availability-response als serverError")
    venue = payload.get("venue")
    if not isinstance(venue, dict) or str(venue.get("id")) != str(config["venue_id"]):
        raise WatcherError("Venue-ID in de response ontbreekt of komt niet overeen")
    availability = payload.get("availability")
    if not isinstance(availability, dict) or not isinstance(availability.get("days"), dict):
        raise WatcherError("$.availability.days ontbreekt of heeft een onverwacht formaat")
    try:
        first_included = date.fromisoformat(availability["firstIncludedDate"])
        last_included = date.fromisoformat(availability["lastIncludedDate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise WatcherError("availability.firstIncludedDate/lastIncludedDate ontbreekt of is ongeldig") from exc
    if first_included > requested_date or last_included < requested_date:
        raise WatcherError("Availability-response dekt de aangevraagde datum niet")

    days = availability["days"]
    segment_end = min(last_included, cutoff_date - timedelta(days=1))
    current: dict[str, list[str]] = {}
    cursor = requested_date
    while cursor <= segment_end:
        key = cursor.isoformat()
        day_data = days.get(key)
        if not isinstance(day_data, dict) or day_data.get("date") != key:
            raise WatcherError(f"Verwachte datum ontbreekt in $.availability.days: {key}")
        if not isinstance(day_data.get("isAvailable"), bool) or not isinstance(day_data.get("times"), list):
            raise WatcherError(f"Onverwachte dagstructuur voor {key}")
        times: set[str] = set()
        for slot in day_data["times"]:
            if not isinstance(slot, dict) or not isinstance(slot.get("startTime"), str):
                raise WatcherError(f"Onverwachte tijdslotstructuur voor {key}")
            try:
                datetime_time.fromisoformat(slot["startTime"])
            except ValueError as exc:
                raise WatcherError(f"Ongeldige startTime voor {key}: {slot['startTime']}") from exc
            times.add(slot["startTime"])
        if day_data["isAvailable"] != bool(times):
            raise WatcherError(f"isAvailable/times spreken elkaar tegen voor {key}")
        current[key] = sorted(times)
        cursor += timedelta(days=1)
    return current, segment_end


def preferred_times_for_day(
    times: list[str], booking_date: date, config: dict[str, Any], now: datetime
) -> list[str]:
    weekdays = config.get("preferred_weekdays", [])
    preferred_times = config.get("preferred_times", [])
    if weekdays and booking_date.weekday() not in weekdays:
        return []
    filtered = [slot for slot in times if not preferred_times or slot in preferred_times]
    if booking_date == now.date():
        current_time = now.time().replace(tzinfo=None)
        filtered = [slot for slot in filtered if datetime_time.fromisoformat(slot) > current_time]
    return filtered


def collect_slots(config: dict[str, Any], today: date, now: datetime) -> dict[str, list[str]]:
    cutoff_date = date.fromisoformat(str(config["cutoff_date"]))
    if today >= cutoff_date:
        return {}
    collected: dict[str, list[str]] = {}
    cursor = today
    while cursor < cutoff_date:
        payload = fetch_page(config, cursor)
        raw_slots, segment_end = validate_and_read_days(payload, config, cursor, cutoff_date)
        for date_text, times in raw_slots.items():
            booking_date = date.fromisoformat(date_text)
            collected[date_text] = preferred_times_for_day(times, booking_date, config, now)
        cursor = segment_end + timedelta(days=1)
        if cursor < cutoff_date:
            logging.info("Response dekt tot %s; vervolg vanaf %s", segment_end, cursor)
            time.sleep(REQUEST_PAUSE_SECONDS)
    return collected


def escape_applescript(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def notify_macos(title: str, message: str) -> bool:
    if sys.platform != "darwin" or os.environ.get("ENABLE_MACOS_NOTIFICATIONS", "true").lower() in ("0", "false", "no"):
        logging.info("macOS-notificatie uitgeschakeld of niet beschikbaar op dit platform")
        return False
    script = (
        f'display notification "{escape_applescript(message)}" '
        f'with title "{escape_applescript(title)}" sound name "Glass"'
    )
    try:
        subprocess.run(["osascript", "-e", script], check=True, capture_output=True, text=True, timeout=15)
        logging.info("macOS-notificatie verzonden")
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        logging.error("macOS-notificatie mislukt: %s", exc)
        return False


def notify_ntfy(title: str, message: str, click_url: str, topic: str) -> bool:
    if not topic:
        logging.warning("NTFY_TOPIC/config.ntfy_topic ontbreekt; pushmelding overgeslagen")
        return False
    url = f"https://ntfy.sh/{topic}"
    headers = {"Title": title, "Priority": "high", "Click": click_url}
    for attempt in range(REQUEST_RETRIES):
        try:
            response = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            logging.info("ntfy-push verzonden")
            return True
        except requests.RequestException as exc:
            if attempt + 1 == REQUEST_RETRIES:
                # Do not log request exceptions: they may include the topic-bearing URL.
                logging.error("ntfy-push mislukt na %s pogingen (%s)", REQUEST_RETRIES, type(exc).__name__)
                return False
            delay = 2**attempt
            logging.warning("ntfy-push mislukt (%s); retry over %s s", type(exc).__name__, delay)
            time.sleep(delay)
    return False


def send_notification(title: str, message: str, click_url: str, config: dict[str, Any]) -> tuple[bool, bool]:
    macos_ok = notify_macos(title, message)
    ntfy_ok = notify_ntfy(title, message, click_url, config["ntfy_topic"])
    return macos_ok, ntfy_ok


def notify_broken_once(state: dict[str, Any], config: dict[str, Any], error: Exception) -> None:
    logging.exception("Watcher-check mislukt: %s", error)
    if state.get("broken_alerted"):
        logging.error("Foutmelding was al verstuurd; geen dubbele watcher-kapot-melding")
        return
    title = "Treatwell watcher"
    message = "Watcher kapot, check log"
    send_notification(title, message, SALON_URL, config)
    state["broken_alerted"] = True
    save_state(state)


def check_once(config: dict[str, Any], *, ignore_cooldown: bool = False) -> int:
    state = load_state()
    now = datetime.now(ZoneInfo(str(config.get("timezone", "Europe/Amsterdam"))))
    last_check = state.get("last_check_at")
    if last_check and not ignore_cooldown:
        try:
            previous = datetime.fromisoformat(last_check)
        except (TypeError, ValueError) as exc:
            raise WatcherError("last_check_at in state.json is ongeldig") from exc
        if now - previous.astimezone(now.tzinfo) < MINIMUM_CHECK_INTERVAL:
            print("Check overgeslagen: minder dan 15 minuten sinds de vorige check.")
            logging.info("Check overgeslagen door 15-minutencooldown")
            return 0

    state["last_check_at"] = now.isoformat()
    save_state(state)
    cutoff_date = date.fromisoformat(str(config["cutoff_date"]))
    try:
        current_slots = collect_slots(config, now.date(), now)
        state["broken_alerted"] = False
    except Exception as exc:  # noqa: BLE001 - response/schema failures must produce one alert.
        notify_broken_once(state, config, exc)
        return 1

    print(f"Beschikbaarheid vóór {cutoff_date.isoformat()}:")
    found = {day: slots for day, slots in current_slots.items() if slots}
    if not found:
        print(f"Geen vrije plekken vóór {cutoff_date.isoformat()}.")
    for day, slots in sorted(found.items()):
        print(f"  {day}: {', '.join(slots)}")

    prior_notified = state.get("notified_slots", {})
    next_notified: dict[str, list[str]] = {}
    for day, slots in current_slots.items():
        still_active_and_notified = sorted(set(slots) & set(prior_notified.get(day, [])))
        newly_available = sorted(set(slots) - set(still_active_and_notified))
        if newly_available:
            booking_date = date.fromisoformat(day)
            times_text = ", ".join(newly_available)
            message = f"Nieuwe vrije plek op {booking_date.strftime('%d-%m-%Y')}: {times_text}."
            click_url = make_booking_url(config, booking_date)
            macos_ok, ntfy_ok = send_notification(
                "Treatwell: plek vrijgekomen", message, click_url, config
            )
            if macos_ok or ntfy_ok:
                still_active_and_notified = sorted(set(still_active_and_notified) | set(newly_available))
            else:
                logging.error("Geen notificatiekanaal heeft de melding voor %s bevestigd", day)
        if still_active_and_notified:
            next_notified[day] = still_active_and_notified
    state["notified_slots"] = next_notified
    save_state(state)
    return 0


def test_notifications(config: dict[str, Any]) -> int:
    title = "Treatwell watcher test"
    message = "Testmelding: macOS en ntfy zijn geconfigureerd."
    macos_ok, ntfy_ok = send_notification(title, message, SALON_URL, config)
    print(f"macOS-notificatie: {'OK' if macos_ok else 'MISLUKT'}")
    print(f"ntfy-push: {'OK' if ntfy_ok else 'MISLUKT'}")
    return 0 if macos_ok and ntfy_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Meld nieuwe Treatwell-plekken vóór de ingestelde datum.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Voer één beschikbaarheidscheck uit (standaard).")
    mode.add_argument("--test-notify", action="store_true", help="Test macOS- en ntfy-notificaties.")
    args = parser.parse_args()
    configure_logging()
    try:
        config = load_config()
        if args.test_notify:
            return test_notifications(config)
        return check_once(config)
    except WatcherError as exc:
        logging.error("%s", exc)
        print(f"Fout: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())