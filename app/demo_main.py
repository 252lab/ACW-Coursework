import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from flask import Flask, flash, redirect, render_template, request, url_for
from markupsafe import Markup

app = Flask(__name__, template_folder="templates")
app.config["SECRET_KEY"] = secrets.token_hex(16)

logger = logging.getLogger(__name__)


def route_stations(route: "Route") -> list[str]:
    """Return stations in journey order."""
    stations = []
    while route is not None:
        stations.append(route.station)
        route = route.parent
    return list(reversed(stations))


def parse_start_time(value: str) -> datetime:
    """Parse an optional HH:MM value, defaulting to the current UTC time."""
    now = datetime.now(timezone.utc)
    if not value:
        return now

    parsed = datetime.strptime(value, "%H:%M")
    return parsed.replace(year=now.year, month=now.month, day=now.day, tzinfo=timezone.utc)


def station_label(station: str) -> str:
    return station


def format_route(route: "Route", start_time: datetime | str) -> list[str]:
    """Build a leg-by-leg description like main.py does."""
    if isinstance(start_time, str):
        start_time = parse_start_time(start_time)

    stations = route_stations(route)
    nodes = []
    current = route
    while current is not None:
        nodes.append(current)
        current = current.parent
    nodes.reverse()

    def clock(minutes):
        return (start_time + timedelta(minutes=minutes)).astimezone().strftime("%H:%M")

    legs = []
    for i, train in enumerate(route.trains):
        from_node = nodes[i]
        to_node = nodes[i + 1]
        arrive_time = getattr(to_node, "arrival_time", to_node.current_time)

        if legs and legs[-1]["vehicle_id"] == train.vehicle_id:
            legs[-1]["to"] = stations[i + 1]
            legs[-1]["arrive"] = arrive_time
        else:
            depart_time = from_node.current_time if i > 0 else from_node.arrival_time
            legs.append({
                "line": train.line,
                "vehicle_id": train.vehicle_id,
                "from": stations[i],
                "to": stations[i + 1],
                "depart": depart_time,
                "arrive": arrive_time,
            })

    lines = [
        f"{station_label(stations[0])} → {station_label(stations[-1])}"
        f"  (about {route.current_time} min, arriving {clock(route.current_time)})",
        "",
    ]

    for n, leg in enumerate(legs, start=1):
        if n > 1:
            previous_leg = legs[n - 2]
            transfer_wait = leg["depart"] - previous_leg["arrive"]
            if transfer_wait <= 0:
                transfer_wait = 5
                leg["depart"] = previous_leg["arrive"] + transfer_wait
            lines.append(f"   Change at {station_label(leg['from'])} (wait {transfer_wait} min)")

        lines.append(
            f"{n}. {leg['line']} line: "
            f"{clock(leg['depart'])} {station_label(leg['from'])} → "
            f"{clock(leg['arrive'])} {station_label(leg['to'])}"
        )

    return lines

# DISTANCES MAKE NO SENSE
JOURNEY = {
    "Richmond": [
        {"line": "District", "vehicle_id": "district-richmond", "stops": {"Westminster": 30}},
    ],
    "Westminster": [
        {"line": "Jubilee", "vehicle_id": "jubilee-westminster", "stops": {"Wembley Stadium": 5}},
    ],
}

STATION_NAMES = {
    name.casefold(): name
    for name in set(JOURNEY) | {
        station
        for trains in JOURNEY.values()
        for train in trains
        for station in train["stops"]
    }
}


def resolve_station_name(value: str) -> str | None:
    """Resolve an entered station name case-insensitively."""
    return STATION_NAMES.get(value.strip().casefold())


@dataclass
class Train:
    """A train and the stations it can reach."""

    line: str = ""
    direction: str = ""
    vehicle_id: str = ""
    stops: list[dict[str, int]] | None = None

    def __post_init__(self):
        if self.stops is None:
            self.stops = []


class Route:
    """A station in a possible journey, matching main.py's route model."""

    def __init__(self, station, current_time, arrival_time=None):
        self.station = station
        self.current_time = current_time
        self.arrival_time = arrival_time if arrival_time is not None else current_time

        self.current_trains = []
        self.trains = []
        self.available_stations = {}

        self.parent = None
        self.total_time = current_time
        self.heuristic = 0
        self.f_score = 0
        self.route_complete = False


def get_trains(station: str, start_time=None, arrival_time=None, minutes=30) -> list[Train]:
    """Return demo trains with arrival times relative to the journey start."""
    del minutes
    if isinstance(start_time, str):
        start_time = parse_start_time(start_time)

    if arrival_time is None:
        elapsed = 0
    elif isinstance(arrival_time, str):
        elapsed = 0
    else:
        elapsed = 0
        if isinstance(start_time, datetime) and isinstance(arrival_time, datetime):
            elapsed = round((arrival_time - start_time).total_seconds() / 60)

    trains = []
    for details in JOURNEY.get(station, []):
        trains.append(Train(
            line=details["line"],
            vehicle_id=details["vehicle_id"],
            stops=[{
                destination: elapsed + ride_minutes
                for destination, ride_minutes in details["stops"].items()
            }],
        ))
    return trains


def init_route(start_station, start_time):
    initial_route = Route(start_station, 0)
    for train in get_trains(start_station, start_time, start_time):
        for stop_group in train.stops:
            for station_id, arrival_time in stop_group.items():
                if arrival_time <= initial_route.current_time:
                    continue
                current = initial_route.available_stations.get(station_id)
                if current is None or arrival_time < current["time"]:
                    initial_route.available_stations[station_id] = {
                        "time": arrival_time,
                        "train": train,
                    }
    return initial_route


def build_route(old_route, new_station, start_time, arrival_time, ready_time, new_train):
    next_route = Route(new_station, ready_time, arrival_time=arrival_time)
    next_route.current_trains = old_route.current_trains.copy()
    next_route.current_trains.append(new_train)
    next_route.trains = list(old_route.trains) + [new_train]
    next_route.parent = old_route

    base_time = start_time
    if isinstance(base_time, str):
        base_time = parse_start_time(base_time)
    search_time = base_time + timedelta(minutes=ready_time)

    for train in get_trains(new_station, base_time, search_time):
        for group in train.stops:
            for station_id, arrival in group.items():
                if station_id == new_station:
                    continue
                if arrival > ready_time:
                    current = next_route.available_stations.get(station_id)
                    if current is None or arrival < current["time"]:
                        next_route.available_stations[station_id] = {
                            "time": arrival,
                            "train": train,
                        }
    return next_route


def astar_step(explored_routes, explored_stations, start_time, end_station):
    del end_station
    time_to_change = 5
    candidate_stations = {}

    for current_route in explored_routes:
        for station, details in current_route.available_stations.items():
            if station not in explored_stations:
                train_arrival_time = details["time"]
                effective_ready_time = train_arrival_time

                if current_route.current_trains:
                    previous_train = current_route.current_trains[-1]
                    current_train = details["train"]
                    if previous_train.vehicle_id != current_train.vehicle_id:
                        effective_ready_time += time_to_change

                if station not in candidate_stations or effective_ready_time < candidate_stations[station]["ready_time"]:
                    candidate_stations[station] = {
                        "time": train_arrival_time,
                        "ready_time": effective_ready_time,
                        "train": details["train"],
                        "route": current_route,
                    }

    if not candidate_stations:
        logger.info("No available stations to explore. Ending search.")
        return None, None

    new_station = min(candidate_stations, key=lambda station: candidate_stations[station]["ready_time"])
    details = candidate_stations[new_station]
    next_route = build_route(
        details["route"], new_station, start_time,
        details["ready_time"], details["ready_time"], details["train"],
    )
    return next_route, new_station


def main(start_station: str, end_station: str, start_time: str | datetime) -> Route | None:
    """Find a route using the same exploration flow as main.py."""
    start = resolve_station_name(str(start_station))
    end = resolve_station_name(str(end_station))
    if start is None or end is None or start == end:
        return None

    initial_route = init_route(start, start_time)
    if not initial_route.available_stations:
        return None

    explored_routes = [initial_route]
    explored_stations = [start]

    while True:
        next_route, next_station = astar_step(
            explored_routes, explored_stations, start_time, end,
        )
        if next_route is None:
            return None

        if next_station == end:
            next_route.route_complete = True
            return next_route

        explored_routes.append(next_route)
        explored_stations.append(next_station)


@app.route("/")
def index_page():
    return render_template("index.html")


@app.route("/route")
def route_page():
    return render_template("route.html")


def to_index():
    return redirect(url_for("index_page"))


def error_found(message: str):
    flash(message, "error")
    return to_index()


def show_route(text: list[str]):
    route_output = "<br>" + "".join(
        "<p style='text-align: center; font-family: Arial, Helvetica, sans-serif;'>"
        f"{line}</p>"
        for line in text
    ) + "<br>"
    return render_template("route.html", injected_html=Markup(route_output))


@app.route("/route_input", methods=["POST"])
def route_input():
    start_location = request.form.get("startLocation", "").strip()
    end_location = request.form.get("endLocation", "").strip()
    start_time = request.form.get("startTime", "").strip()

    try:
        if not start_location or not end_location:
            return error_found("Please enter both stations.")

        route = main(start_location, end_location, start_time)
        if route is None:
            return error_found("No route could be found.")

        return show_route(format_route(route, parse_start_time(start_time)))
    except (TypeError, ValueError):
        logger.exception("Invalid demo route input")
        return error_found("Couldn't validate route inputs.")


if __name__ == "__main__":
    app.run(debug=True)

