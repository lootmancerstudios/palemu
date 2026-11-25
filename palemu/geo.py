# SPDX-License-Identifier: GPL-3.0-or-later
"""Moving a virtual location the way a person or a car moves: the virtual location's engine.

A Mover has a true position, a heading (degrees clockwise from north) and a speed (m/s). Each
step it goes toward what it is told: a stick's direction (keys or a pad, north up) or the next
point of a route. It turns at a limited rate, so a new direction is a curve, never a snap; it
speeds up and slows down over a moment; it slows before a sharp corner and stops on the last point.

With natural movement on, small slow wanders are added: the speed a few per cent either way, the
heading a degree or so, and the reported position drifts a metre or two off the true one, with an
accuracy that changes, as a real GPS's does. Each is a mean-reverting random walk (an
Ornstein-Uhlenbeck process) eased through a low-pass, so it glides: the random walk alone is
never far off but moves in fits, which at ten steps a second shook the position faster than a
walk carries it.

Pure: no I/O and no clock. The session steps it (session/location.py).
"""
import math
import random
from typing import Optional

EARTH_R = 6371008.8                 # m, the mean radius
SPEEDS = {"walk": 1.4, "jog": 3.0, "bike": 5.5, "drive": 13.0}
MIN_SPEED, MAX_SPEED = 0.5, 40.0
MAX_LAT = 89.9
ARRIVED_M = 0.5                     # the last point is reached this close
RUN_FACTOR = 2.0                    # the run key


def wrap_lon(lon: float) -> float:
    return (lon + 180.0) % 360.0 - 180.0


def offset(lat: float, lon: float, north: float, east: float) -> tuple:
    """(lat, lon) that far from (lat, lon), in metres."""
    lat2 = lat + math.degrees(north / EARTH_R)
    lon2 = lon + math.degrees(east / (EARTH_R * max(math.cos(math.radians(lat)), 1e-6)))
    return max(-MAX_LAT, min(MAX_LAT, lat2)), wrap_lon(lon2)


def delta(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple:
    """(north, east) metres from the first point to the second: equirectangular, which is exact
    to centimetres over the distances a step or a route's leg covers. Across the date line too."""
    mid = math.radians((lat1 + lat2) / 2)
    return (math.radians(lat2 - lat1) * EARTH_R,
            math.radians(wrap_lon(lon2 - lon1)) * EARTH_R * math.cos(mid))


def distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return math.hypot(*delta(lat1, lon1, lat2, lon2))


def bearing(north: float, east: float) -> float:
    return math.degrees(math.atan2(east, north)) % 360.0


def path_length(points: list) -> float:
    """Metres along the points, each to the next."""
    return sum(distance(*a, *b) for a, b in zip(points, points[1:]))


def turn(a: float, b: float) -> float:
    """The signed turn from heading a to b, -180 to 180 degrees."""
    return (b - a + 180.0) % 360.0 - 180.0


def turn_rate(speed: float) -> float:
    """Degrees a second: quick on foot, slow in a car."""
    if speed <= 3.0:
        return 120.0
    if speed >= 13.0:
        return 40.0
    return 120.0 - (speed - 3.0) * 8.0


def accel(target: float) -> float:
    """m/s²: on foot, full speed in about half a second; a car takes a few seconds."""
    return max(1.5, min(3.0, target / 0.6))


class Wander:
    """A value that glides round zero: a random walk of std sigma that forgets its past over tau
    seconds, which the value follows over ease seconds (so it has no sudden moves)."""

    def __init__(self, sigma: float, tau: float, limit: float, ease: float):
        self.sigma, self.tau, self.limit, self.ease = sigma, tau, limit, ease
        self.aim = 0.0              # the random walk
        self.value = 0.0            # what follows it

    def step(self, dt: float, rng: random.Random) -> float:
        k = min(1.0, dt / self.tau)
        self.aim += -self.aim * k + self.sigma * math.sqrt(2 * k) * rng.gauss(0, 1)
        self.aim = max(-self.limit, min(self.limit, self.aim))
        self.value += (self.aim - self.value) * min(1.0, dt / self.ease)
        return self.value


class Mover:
    def __init__(self, lat: float, lon: float, rng: Optional[random.Random] = None):
        self.lat, self.lon = lat, lon
        self.heading = 0.0
        self.speed = 0.0
        self.base = SPEEDS["walk"]      # the chosen speed
        self.natural = True
        self.stick = (0.0, 0.0)         # (east, north), length up to 1
        self.run = False
        self.route = []                 # [(lat, lon)] still to go to, the next first
        self.done = []                  # the points passed, for loop and back-and-forth
        self.mode = "once"              # once | loop | bounce
        self.paused = False
        self.rng = rng or random.Random()
        self.w_speed = Wander(0.04, 10.0, 0.07, 3.0)        # a share of the speed
        self.w_heading = Wander(1.2, 8.0, 2.5, 3.0)         # degrees
        self.w_north = Wander(1.5, 30.0, 3.0, 6.0)          # metres off, as a GPS is
        self.w_east = Wander(1.5, 30.0, 3.0, 6.0)
        self.w_acc = Wander(1.2, 20.0, 2.5, 5.0)            # metres of accuracy

    # -- what it is told --------------------------------------------------------------------

    def jump(self, lat: float, lon: float) -> None:
        self.lat, self.lon = max(-MAX_LAT, min(MAX_LAT, lat)), wrap_lon(lon)
        self.speed = 0.0
        self.route, self.done = [], []

    def go(self, points: list, mode: str = "once") -> None:
        self.route = [(float(a), float(b)) for a, b in points]
        self.done = []
        self.mode = mode if mode in ("once", "loop", "bounce") else "once"
        self.paused = False

    def stop(self) -> None:
        self.route, self.done = [], []
        self.stick = (0.0, 0.0)

    def set_speed(self, mps: float) -> None:
        self.base = max(MIN_SPEED, min(MAX_SPEED, mps))

    def set_stick(self, east: float, north: float, run: bool = False) -> None:
        n = math.hypot(east, north)
        if n > 1:
            east, north = east / n, north / n
        self.stick, self.run = (east, north), run

    def remaining(self) -> float:
        """Metres still to go along the route (to its end, or this pass's in loop and bounce)."""
        total, at = 0.0, (self.lat, self.lon)
        for p in self.route:
            total += distance(*at, *p)
            at = p
        return total

    @property
    def moving(self) -> bool:
        return self.speed > 0.05 or self.stick != (0.0, 0.0) or (bool(self.route) and not self.paused)

    # -- a step -----------------------------------------------------------------------------

    def step(self, dt: float) -> None:
        heading, target = self._target()
        if self.natural and target > 0:
            target *= 1 + self.w_speed.step(dt, self.rng)
            heading = (heading + self.w_heading.step(dt, self.rng)) % 360.0
        if self.natural:
            self.w_north.step(dt, self.rng)
            self.w_east.step(dt, self.rng)
            self.w_acc.step(dt, self.rng)
        if heading is not None:
            if self.speed < 0.3:            # standing: face the way at once
                self.heading = heading
            else:
                most = turn_rate(self.speed) * dt
                self.heading = (self.heading + max(-most, min(most, turn(self.heading, heading)))) % 360.0
        a = accel(max(target, self.speed)) * dt
        self.speed = max(0.0, min(self.speed + a, target) if target >= self.speed else max(self.speed - a, target))
        if self.speed > 0:
            d = self.speed * dt
            h = math.radians(self.heading)
            self.lat, self.lon = offset(self.lat, self.lon, d * math.cos(h), d * math.sin(h))
        self._arrive()

    def _target(self) -> tuple:
        """(heading or None, speed) to go toward now."""
        east, north = self.stick
        if east or north:
            return bearing(north, east), self.base * math.hypot(east, north) * (RUN_FACTOR if self.run else 1)
        if not self.route or self.paused:
            return None, 0.0
        n, e = delta(self.lat, self.lon, *self.route[0])
        dist = math.hypot(n, e)
        target = self.base
        nxt = self._after()
        if nxt is not None:
            # slow before a sharp corner, within two seconds of it
            corner = abs(turn(bearing(n, e), bearing(*delta(*self.route[0], *nxt))))
            if dist < max(3.0, self.speed * 2):
                target *= max(0.4, math.cos(math.radians(corner) / 2))
        else:
            # the last point: slow so as to stop on it
            target = min(target, math.sqrt(2 * accel(self.base) * max(0.0, dist - ARRIVED_M / 2)))
        return bearing(n, e), target

    def _after(self) -> Optional[tuple]:
        """The point after the next one, if the route goes on."""
        if len(self.route) > 1:
            return self.route[1]
        if self.mode == "loop" and self.done:
            return self.done[0]
        if self.mode == "bounce" and self.done:
            return self.done[-1]
        return None

    def _arrive(self) -> None:
        if not self.route:
            return
        dist = distance(self.lat, self.lon, *self.route[0])
        last = self._after() is None
        # a corner is taken a little early (the turn makes the curve); the end exactly
        reach = ARRIVED_M if last else max(2.0, self.speed * 1.0)
        if dist > reach:
            return
        self.done.append(self.route.pop(0))
        if self.route:
            return
        if last:
            self.lat, self.lon = self.done[-1]
            self.speed = 0.0
            self.done = []
        elif self.mode == "loop":
            self.route, self.done = self.done, []
        elif self.mode == "bounce":
            # A B C reached: back by B to A, then on by B to C
            self.route, self.done = self.done[::-1][1:], [self.done[-1]]

    # -- what apps are told -----------------------------------------------------------------

    def reported(self) -> tuple:
        """(lat, lon, accuracy in metres) for Android."""
        if not self.natural:
            return self.lat, self.lon, 3.0
        lat, lon = offset(self.lat, self.lon, self.w_north.value, self.w_east.value)
        return lat, lon, round(max(3.0, min(8.0, 4.5 + self.w_acc.value)), 1)
