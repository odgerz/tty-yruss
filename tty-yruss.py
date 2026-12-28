#!/usr/bin/env python3
"""
tty-yruss.py — Konami's 1983 arcade classic Gyruss (360-degree radial
warp-tunnel shooter) in the terminal.  Zero external dependencies
(Python 3 stdlib + curses).

Gameplay (arcade-flavoured):
  * Your ship orbits the outer ring of a warp tunnel.  Left/Right (A/D)
    rotate counter-clockwise / clockwise; Up/Down (W/S) steer toward the
    top / bottom of the ring along the shortest arc, like the arcade
    8-way stick.  Shots fly inward toward the vanishing point.
  * Fighters warp in from the centre along spiral entry splines, settle
    into a rotating holding ring, then peel off in attack dives toward
    your orbit, firing plasma bolts.  Fighters are worth 100 while
    deploying or diving, 50 while holding; wiping out a whole wave during
    deployment scores 1,000 + 500 per previous wipe that stage.
  * Space stations (two escorts + a glowing Solar Satellite power-up, or
    three stations once you have Double Shot) drift out and orbit.  The
    power-up grants DOUBLE shot; stations score 1,000 / 1,500 / 2,000.
  * Asteroids (from stage 2) are indestructible and deflect shots
    (10 points per hit).  Paired satellites joined by a deadly energy
    beam drift outward (200 points each; killing one drops the beam).
    Laser generators on later warps spin and fire sweeping laser beams.
  * Journey: 2 WARPS TO NEPTUNE, then 3 warps each to URANUS, SATURN,
    JUPITER, MARS and EARTH; a planet arrival + CHANCE STAGE (bonus
    round, harmless enemies, 100 each + 10,000 for a perfect clear)
    follows every planet.  After Earth the loop repeats faster.
  * 3 lives, extra life at 30,000 and every 60,000 after.  Losing a ship
    reverts DOUBLE to SINGLE.

Controls:
  Left/Right, A/D    Orbit counter-clockwise / clockwise
  Up/Down, W/S       Steer toward the top / bottom of the ring
  Space / Z / Enter  Fire inward        F   Toggle auto-fire
  P  Pause     R  Reset to title     H / Tab  Show/hide STATS
  Q / Esc  Quit

Options: --demo (AI attract mode, never saved), --seed N, --lives N,
--start-stage N, --crt / --phosphor, --ascii, --no-color, --self-test.
"""

import argparse
import curses
import json
import locale
import math
import os
import random
import signal
import sys
import time

FPS = 60.0
FRAME_DT = 1.0 / FPS
TAU = math.tau

MIN_COLS = 64
MIN_ROWS = 22

TOP_SCORE_PATH = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share"),
    "tty-yruss", "top_score.json")

PLAYER_R = 0.93
HOLD_R = 0.36
FORM_SPEED = 0.014          # rad/frame holding ring rotation
STEP_ANGLE = 0.085          # rad per Left/Right key event
SEEK_SPEED = 0.075          # rad/frame for Up/Down steering
SHOT_SPEED = 0.040
MAX_VOLLEYS_SINGLE = 3
MAX_VOLLEYS_DOUBLE = 3
FIRE_COOLDOWN = 7
DOUBLE_SPREAD = 0.055
LASER_LEN = 0.30

PLANETS = [("NEPTUNE", 2), ("URANUS", 3), ("SATURN", 3),
           ("JUPITER", 3), ("MARS", 3), ("EARTH", 3)]

FIRST_EXTRA = 30000
EXTRA_STEP = 60000
EXTRA_LIFE_CAP = 999990
MAX_TOP_SCORE = 999_999_999
MAX_START_STAGE = 999
STATION_KILL_THRESHOLD = 4
STATION_FALLBACK = 60 * 8
DIVE_RETURN_CAP = 2


def norm_angle(a):
    return (a + math.pi) % TAU - math.pi


def ang_diff(a, b):
    """Signed smallest difference a - b in (-pi, pi]."""
    return norm_angle(a - b)


def polar_xy(r, th):
    return r * math.cos(th), r * math.sin(th)


def dist(r1, t1, r2, t2):
    x1, y1 = polar_xy(r1, t1)
    x2, y2 = polar_xy(r2, t2)
    return math.hypot(x1 - x2, y1 - y2)


def stage_info(stage):
    """Map an absolute combat stage index (0-based) to journey info.

    Returns dict(loop, planet, warps, planet_index, fast_intro).
    Loop 0: 2 stages to Neptune then 3 per planet (17 stages).
    Later loops: 3 fast stages to Neptune, then 3 per planet (18 stages).
    'warps' is the number shown in "N WARPS TO <planet>" (0 = planet reached
    when this stage is cleared).
    """
    if stage < 0:
        stage = 0
    per_loop0 = 17
    if stage < per_loop0:
        loop = 0
        s = stage
        counts = [2, 3, 3, 3, 3, 3]
    else:
        rest = stage - per_loop0
        loop = 1 + rest // 18
        s = rest % 18
        counts = [3, 3, 3, 3, 3, 3]
    acc = 0
    for i, c in enumerate(counts):
        if s < acc + c:
            within = s - acc           # 0-based index within this planet leg
            warps = c - within
            return {"loop": loop, "planet": PLANETS[i][0], "warps": warps,
                    "planet_index": i, "leg_len": c}
        acc += c
    raise AssertionError("unreachable")


def extra_life_threshold(n):
    """Score needed for the (n+1)-th extra life: 30000, 90000, 150000..."""
    return FIRST_EXTRA + EXTRA_STEP * n


# --------------------------------------------------------------------------
# Entities
# --------------------------------------------------------------------------

class Enemy:
    __slots__ = ("kind", "state", "r", "th", "t", "dur", "wave", "slot", "spin",
                 "entry_th", "turns", "fire_cd", "alive", "killed", "phase",
                 "base_th", "hp", "flash", "exit_dir", "chance", "loops")

    def __init__(self, kind, r, th, state="entry", wave=0):
        self.kind = kind
        self.state = state
        self.r = r
        self.th = th
        self.t = 0
        self.dur = 1
        self.wave = wave
        self.slot = 0.0
        self.spin = 1
        self.entry_th = th
        self.turns = 1.0
        self.fire_cd = 0
        self.alive = True
        self.killed = False
        self.phase = 0.0
        self.base_th = th
        self.hp = 1
        self.flash = 0
        self.exit_dir = 1
        self.chance = False
        self.loops = 0


class Shot:
    __slots__ = ("r", "th", "volley", "alive", "deflected", "vr")

    def __init__(self, r, th, volley):
        self.r = r
        self.th = th
        self.volley = volley
        self.alive = True
        self.deflected = False
        self.vr = -SHOT_SPEED


class Bolt:
    __slots__ = ("r", "th", "vr", "vth", "alive", "kind")

    def __init__(self, r, th, vr, vth=0.0, kind="plasma"):
        self.r = r
        self.th = th
        self.vr = vr
        self.vth = vth
        self.alive = True
        self.kind = kind


# --------------------------------------------------------------------------
# Game
# --------------------------------------------------------------------------

class Game:
    def __init__(self, lives=3, seed=None, top_score=0, start_stage=0, demo=False):
        self.rng = random.Random(seed)
        self.start_lives = lives
        self.lives = lives
        self.score = 0
        self.top_score = top_score
        self.demo = demo
        self.stage = start_stage
        self.loop_kills = 0
        self.double = False
        self.pending_double = False
        self.sparks = []       # [th, direction, age] energy bursts racing to the ship
        self.paused = False
        self.frame = 0
        self.extras_given = 0
        self.player_th = math.pi / 2
        self.seek_target = None
        self.fire_cd = 0
        self.autofire = False
        self.invuln = 0
        self.shots = []
        self.bolts = []
        self.enemies = []
        self.hazards = []      # asteroids, satellites(+beam), generators, fireballs
        self.explosions = []   # (r, th, timer, kind)
        self.floats = []       # (r, th, text, timer)
        self.stars = []
        for _ in range(90):
            self.stars.append([self.rng.random() ** 0.7, self.rng.random() * TAU,
                               self.rng.uniform(0.7, 1.3)])
        self.stats = {"kills": 0, "dives": 0, "wipes": 0, "stations": 0,
                      "chance_hits": 0, "deaths": 0, "shots": 0, "stages": 0}
        self.banner = None
        self.banner_timer = 0
        self.waves_spawned = 0
        self.waves_total = 4
        self.wave_size = 10
        self.wave_timer = 20
        self.wave_alive = {}
        self.wave_deploying = {}
        self.wipes = 0
        self.stations_spawned = False
        self.hazard_timer = 540
        self.asteroid_timer = 420
        self.form_time = 0
        self.leave_timer = 0
        self.speed_mul = 1.0
        self.stage_frame = 0
        self.phase = "ready"
        self.phase_timer = 0
        self.next_volley = 0
        self.begin_stage_intro()

    # ---- scoring -------------------------------------------------------
    def add_score(self, pts):
        if pts <= 0:
            return
        self.score += pts
        while self.score >= extra_life_threshold(self.extras_given):
            if extra_life_threshold(self.extras_given) > EXTRA_LIFE_CAP:
                break  # arcade stops score-based extra lives past 999,990
            self.extras_given += 1
            self.lives += 1
            self.floats.append([0.0, -math.pi / 2, "1UP", 90])
        if not self.demo and self.score > self.top_score:
            self.top_score = self.score

    # ---- stage flow ----------------------------------------------------
    @property
    def info(self):
        return stage_info(self.stage)

    def difficulty(self):
        info = self.info
        return info["loop"] * 1.0 + self.stage * 0.045

    def begin_stage_intro(self):
        info = self.info
        self.phase = "intro"
        self.phase_timer = 150
        self.banner = f"{info['warps']} WARP{'S' if info['warps'] != 1 else ''} TO {info['planet']}"
        self.clear_field()
        self.player_th = math.pi / 2

    def clear_field(self):
        self.shots.clear()
        self.bolts.clear()
        self.enemies.clear()
        self.hazards.clear()

    def begin_stage(self):
        self.phase = "play"
        self.banner = None
        self.clear_field()
        d = self.difficulty()
        self.wave_size = 10          # arcade: 4 groups of 10 fighters
        self.waves_total = 4
        self.bonus_wave = False
        self.waves_spawned = 0
        self.wave_timer = 20
        self.spawn_queue = []
        self.wave_alive = {}
        self.wave_deploying = {}
        self.wipes = 0
        self.stations_spawned = False
        self.station_timer = 0
        self.kills_since_deploy = 0
        self.deploy_kills = 0
        self.hazard_timer = 60 * 9
        self.asteroid_timer = int(60 * 7)
        self.form_time = 0
        self.leave_timer = 0
        self.speed_mul = 1.0 + d * 0.35
        self.stage_frame = 0

    def begin_arrival(self):
        info = self.info
        self.phase = "arrival"
        self.phase_timer = 170
        self.banner = f"{info['planet']} REACHED!"
        self.clear_field()

    def begin_chance(self):
        self.phase = "chance"
        self.banner = "CHANCE STAGE"
        self.banner_timer = 120
        self.clear_field()
        self.chance_total = 40
        self.chance_spawned = 0
        self.chance_killed = 0
        self.chance_timer = 60
        self.chance_wave = 0
        self.chance_done_timer = 0
        self.chance_wave_kills = {}
        self.chance_wave_cleared = set()
        self.chance_wave_bonus = 0
        self.player_th = math.pi / 2

    def finish_chance(self):
        if self.chance_killed >= self.chance_total:
            bonus = 10000
            self.banner = "PERFECT!  BONUS 10000"
        else:
            bonus = 100 * self.chance_killed
            self.banner = f"BONUS {bonus}"
        self.add_score(bonus)
        self.phase = "chance_end"
        self.phase_timer = 170
        self.clear_field()

    def advance_after_chance(self):
        self.stage += 1
        self.stats["stages"] += 1
        self.begin_stage_intro()

    def stage_cleared(self):
        self.collect_pending_double()
        if self.wipes == 0:
            # sector cleared without wiping a squadron during deployment
            self.add_score(1000)
            self.floats.append([0.3, -math.pi / 2, "1000", 60])
        self.stats["stages"] += 1
        info = self.info
        if info["warps"] <= 1:
            self.begin_arrival()
        else:
            self.stage += 1
            self.begin_stage_intro()

    # ---- player --------------------------------------------------------
    def rotate(self, direction):
        """direction -1 = counter-clockwise (screen), +1 = clockwise."""
        self.seek_target = None
        self.player_th = norm_angle(self.player_th + direction * STEP_ANGLE)

    def steer_to(self, target):
        self.seek_target = target

    def fire(self):
        if self.phase not in ("play", "chance", "intro"):
            return False
        if self.phase == "intro":
            return False
        if self.fire_cd > 0:
            return False
        volleys = {s.volley for s in self.shots if not s.deflected}
        limit = MAX_VOLLEYS_DOUBLE if self.double else MAX_VOLLEYS_SINGLE
        if len(volleys) >= limit:
            return False
        vid = self.next_volley
        self.next_volley += 1
        if self.double:
            self.shots.append(Shot(PLAYER_R - 0.04, norm_angle(self.player_th - DOUBLE_SPREAD), vid))
            self.shots.append(Shot(PLAYER_R - 0.04, norm_angle(self.player_th + DOUBLE_SPREAD), vid))
        else:
            self.shots.append(Shot(PLAYER_R - 0.04, self.player_th, vid))
        self.fire_cd = FIRE_COOLDOWN
        self.stats["shots"] += len(self.shots[-2:]) if self.double else 1
        return True

    def kill_player(self):
        if self.invuln > 0 or self.phase != "play":
            return False
        self.stats["deaths"] += 1
        self.explosions.append([PLAYER_R, self.player_th, 40, "player"])
        self.lives -= 1
        self.double = False
        self.pending_double = False
        self.sparks = []
        self.phase = "dying"
        self.phase_timer = 80
        return True

    def respawn(self):
        if self.lives <= 0:
            self.phase = "over"
            self.phase_timer = 0
            return
        self.player_th = math.pi / 2
        self.seek_target = None
        self.shots.clear()
        self.bolts.clear()
        # diving fighters settle back into the holding ring
        for e in self.enemies:
            if e.kind == "fighter" and e.state in ("dive", "return"):
                e.state = "form"
                e.r = HOLD_R
        self.invuln = 120
        self.phase = "play"

    # ---- spawning ------------------------------------------------------
    def spawn_wave(self):
        w = self.waves_spawned
        self.waves_spawned += 1
        n = self.wave_size
        spin = 1 if w % 2 == 0 else -1
        base = self.rng.random() * TAU
        for i in range(n):
            e = Enemy("fighter", 0.03, base, "queued", wave=w)
            e.spin = spin
            e.entry_th = base + spin * 0.0
            e.turns = self.rng.uniform(0.9, 1.3)
            e.slot = TAU * i / n + w * 0.2
            e.dur = int(95 / min(1.8, self.speed_mul))
            e.t = -i * 7
            self.enemies.append(e)
        self.wave_alive[w] = n
        self.wave_deploying[w] = n

    def spawn_stations(self):
        self.stations_spawned = True
        th = self.player_th          # trio appears in front of the player
        kinds = ["station", "pod" if not self.double else "station", "station"]
        for i, k in enumerate(kinds):
            e = Enemy(k, 0.05, th, "station_out")
            e.slot = (i - 1) * 0.16
            e.base_th = th
            e.dur = 110
            e.phase = self.rng.random() * TAU
            self.enemies.append(e)

    def spawn_asteroid(self):
        e = Enemy("asteroid", 0.04, self.player_th + self.rng.uniform(-0.5, 0.5) + self.rng.choice([-0.25, 0.25]), "hazard")
        e.spin = self.rng.choice([-1, 1])
        self.hazards.append(e)

    def spawn_satellites(self):
        th = self.rng.random() * TAU
        a = Enemy("satellite", 0.08, th - 0.28, "hazard")
        b = Enemy("satellite", 0.08, th + 0.28, "hazard")
        a.base_th = b.base_th = th
        a.slot, b.slot = -0.28, 0.28
        a.phase = id(b)  # link
        b.phase = id(a)
        self.hazards.extend([a, b])

    def spawn_lasers(self):
        """Paired rotating energy bars drifting outward from the centre."""
        th = self.rng.random() * TAU
        a = Enemy("laser", 0.10, th, "hazard")
        b = Enemy("laser", 0.10, norm_angle(th + math.pi), "hazard")
        a.spin = b.spin = self.rng.choice([-1, 1])
        a.dur = b.dur = 60 * 14
        self.hazards.extend([a, b])

    def spawn_generator(self):
        e = Enemy("generator", 0.05, self.rng.random() * TAU, "hazard")
        e.dur = 60 * 12
        e.fire_cd = 60
        e.spin = self.rng.choice([-1, 1])
        self.hazards.append(e)

    def spawn_chance_wave(self):
        w = self.chance_wave
        self.chance_wave += 1
        spin = 1 if w % 2 == 0 else -1
        base = self.rng.random() * TAU
        for i in range(10):
            e = Enemy("fighter", 0.03, base, "chance", wave=w)
            e.chance = True
            e.spin = spin
            e.turns = 0.8
            e.t = -i * 6
            e.dur = 150
            e.entry_th = base
            self.enemies.append(e)
            self.chance_spawned += 1

    # ---- simulation ----------------------------------------------------
    def step(self, fire_held=False):
        if self.paused:
            return
        self.frame += 1
        self.update_stars()
        for ex in self.explosions:
            ex[2] -= 1
        self.explosions = [ex for ex in self.explosions if ex[2] > 0]
        for fl in self.floats:
            fl[3] -= 1
        self.floats = [fl for fl in self.floats if fl[3] > 0]
        if self.banner_timer > 0:
            self.banner_timer -= 1

        if self.phase == "intro":
            self.phase_timer -= 1
            if self.phase_timer <= 0:
                self.begin_stage()
            return
        if self.phase == "arrival":
            self.phase_timer -= 1
            if self.phase_timer <= 0:
                self.begin_chance()
            return
        if self.phase == "chance_end":
            self.phase_timer -= 1
            if self.phase_timer <= 0:
                self.advance_after_chance()
            return
        if self.phase == "dying":
            self.phase_timer -= 1
            self.move_shots()
            if self.phase_timer <= 0:
                self.respawn()
            return
        if self.phase == "over":
            self.phase_timer += 1
            if self.demo and self.phase_timer > 150:
                self.restart_demo()
            return
        if self.phase == "chance":
            self.update_player(fire_held)
            self.step_chance()
            return
        if self.phase == "play":
            self.update_player(fire_held)
            self.step_play()

    def restart_demo(self):
        top = self.top_score
        lives = self.start_lives
        seed = self.rng.randrange(1 << 30)
        self.__init__(lives=lives, seed=seed, top_score=top, demo=True)

    def update_stars(self):
        for s in self.stars:
            s[0] += 0.006 * s[2] * (0.4 + s[0] * 1.6)
            if s[0] > 1.08:
                s[0] = 0.02 + self.rng.random() * 0.05
                s[1] = self.rng.random() * TAU
                s[2] = self.rng.uniform(0.7, 1.3)

    def update_player(self, fire_held=False):
        if self.seek_target is not None:
            d = ang_diff(self.seek_target, self.player_th)
            if abs(d) <= SEEK_SPEED:
                self.player_th = self.seek_target
                self.seek_target = None
            else:
                self.player_th = norm_angle(self.player_th + math.copysign(SEEK_SPEED, d))
        if self.fire_cd > 0:
            self.fire_cd -= 1
        if self.invuln > 0:
            self.invuln -= 1
        if (fire_held or self.autofire):
            self.fire()

    def move_shots(self):
        for s in self.shots:
            s.r += s.vr
            if s.deflected:
                if s.r > 1.05:
                    s.alive = False
            elif s.r <= 0.02:
                s.alive = False
        self.shots = [s for s in self.shots if s.alive]

    def step_play(self):
        self.stage_frame += 1
        d = self.speed_mul
        # waves
        if self.waves_spawned < self.waves_total:
            self.wave_timer -= 1
            if self.wave_timer <= 0:
                self.spawn_wave()
                self.wave_timer = int(60 * 7 / min(1.6, d))
        deployed_all = self.waves_spawned >= self.waves_total and not any(
            e.kind == "fighter" and e.state in ("queued", "entry") for e in self.enemies)

        fighters = [e for e in self.enemies if e.kind == "fighter"]
        if deployed_all:
            self.form_time += 1
            if not self.stations_spawned and (self.deploy_kills >= STATION_KILL_THRESHOLD
                                              or self.form_time > STATION_FALLBACK):
                self.spawn_stations()
            # divers
            dive_interval = max(35, int(110 / d))
            if self.form_time % dive_interval == 0:
                holders = [e for e in fighters if e.state == "form"]
                if holders:
                    e = self.rng.choice(holders)
                    e.state = "dive"
                    e.t = 0
                    e.dur = int(80 / min(1.7, d))
                    e.base_th = e.th
                    # dive toward where the player is heading
                    e.exit_dir = 1 if ang_diff(self.player_th, e.th) >= 0 else -1
                    e.fire_cd = int(e.dur * 0.45)
            # after a long time, fighters drift away one by one
            if self.form_time > 60 * 22:
                self.leave_timer -= 1
                if self.leave_timer <= 0:
                    holders = [e for e in fighters if e.state == "form"]
                    if holders:
                        holders[0].state = "leave"
                        holders[0].t = 0
                    self.leave_timer = 50

        # hazards schedule
        if self.stage >= 1 and deployed_all:
            self.asteroid_timer -= 1
            if self.asteroid_timer <= 0:
                self.spawn_asteroid()
                self.asteroid_timer = max(90, int(60 * 6 / d))
        if self.stage >= 2 and deployed_all:
            self.hazard_timer -= 1
            if self.hazard_timer <= 0:
                roll = self.rng.random()
                if self.stage >= 5 and roll < 0.34:
                    self.spawn_generator()
                elif self.stage >= 3 and roll < 0.67:
                    self.spawn_lasers()
                else:
                    self.spawn_satellites()
                self.hazard_timer = max(60 * 6, int(60 * 14 / d))

        self.update_enemies()
        self.update_hazards()
        self.update_sparks()
        self.move_shots()
        self.move_bolts()
        self.collisions()

        # stage end
        if self.phase == "play" and self.waves_spawned >= self.waves_total:
            if not any(e.kind == "fighter" for e in self.enemies):
                if not self.bonus_wave and self.waves_total == 4 and self.wipes >= 4:
                    # every deployment wave wiped: bonus 5th wave
                    self.bonus_wave = True
                    self.waves_total = 5
                    self.wave_timer = 40
                else:
                    self.stage_cleared()

    def update_enemies(self):
        form_rot = FORM_SPEED * (1 if (self.stage % 2 == 0) else -1)
        for e in self.enemies:
            e.t += 1
            if e.flash > 0:
                e.flash -= 1
            if e.state == "queued":
                if e.t >= 0:
                    e.state = "entry"
                    e.t = 0
                continue
            if e.state == "entry":
                u = min(1.0, e.t / max(1, e.dur))
                # spiral spline: ease-out radius, swirling angle
                ease = 1 - (1 - u) ** 2
                e.r = 0.03 + (HOLD_R - 0.03) * ease
                e.th = norm_angle(e.entry_th + e.spin * e.turns * TAU * (u ** 1.3) * 0.5 + e.slot * ease)
                if u >= 1.0:
                    e.state = "form"
                    e.t = 0
                    if e.wave in self.wave_deploying:
                        self.wave_deploying[e.wave] -= 1
                continue
            if e.state == "form":
                e.th = norm_angle(e.th + form_rot)
                e.r = HOLD_R + 0.025 * math.sin(e.t * 0.08 + e.slot)
                continue
            if e.state == "dive":
                u = e.t / max(1, e.dur)
                e.r = HOLD_R + (1.12 - HOLD_R) * (u ** 1.4)
                e.th = norm_angle(e.base_th + e.exit_dir * 0.9 * math.sin(u * math.pi * 0.8))
                if e.t == e.fire_cd:
                    self.bolts.append(Bolt(e.r, e.th, 0.016 * min(1.6, self.speed_mul)))
                if e.r >= 1.1:
                    if e.loops < DIVE_RETURN_CAP and self.form_time <= 60 * 22:
                        # missed the player: loop back toward the holding ring
                        e.loops += 1
                        e.state = "return"
                        e.t = 0
                    else:
                        e.alive = False
                        self.wave_alive[e.wave] = self.wave_alive.get(e.wave, 1) - 1
                continue
            if e.state == "return":
                e.r -= 0.016
                e.th = norm_angle(e.th + 0.025 * e.exit_dir)
                if e.r <= HOLD_R:
                    e.state = "form"
                    e.r = HOLD_R
                    e.t = 0
                continue
            if e.state == "leave":
                e.r += 0.012
                e.th = norm_angle(e.th + 0.03)
                if e.r > 1.1:
                    e.alive = False
                    self.wave_alive[e.wave] = self.wave_alive.get(e.wave, 1) - 1
                continue
            if e.state == "station_out":
                u = min(1.0, e.t / e.dur)
                e.r = 0.05 + 0.58 * u
                e.th = norm_angle(e.base_th + e.slot * u)
                if u >= 1.0:
                    e.state = "station_orbit"
                    e.t = 0
                continue
            if e.state == "station_orbit":
                e.base_th = norm_angle(e.base_th + 0.006)
                e.th = norm_angle(e.base_th + e.slot + 0.05 * math.sin(e.t * 0.07 + e.phase))
                e.r = 0.63 + 0.04 * math.cos(e.t * 0.09 + e.phase)
                if e.t % max(50, int(100 / self.speed_mul)) == 0 and e.kind == "station":
                    self.bolts.append(Bolt(e.r, e.th, 0.018 * min(1.6, self.speed_mul)))
                if e.t > 60 * 16:
                    e.state = "station_leave"
                continue
            if e.state == "station_leave":
                e.r += 0.01
                if e.r > 1.1:
                    e.alive = False
                continue
        self.enemies = [e for e in self.enemies if e.alive]

    def update_hazards(self):
        d = min(1.7, self.speed_mul)
        new = []
        ids = {id(h): h for h in self.hazards}
        for h in self.hazards:
            h.t += 1
            if h.kind == "asteroid":
                h.r += 0.009 * d
                h.th = norm_angle(h.th + 0.004 * h.spin)
                if h.r > 1.08:
                    h.alive = False
            elif h.kind == "satellite":
                h.r += 0.0055 * d
                h.base_th = norm_angle(h.base_th + 0.012)
                h.th = norm_angle(h.base_th + h.slot)
                if h.r > 1.08:
                    h.alive = False
            elif h.kind == "laser":
                h.r += 0.0045 * d
                h.th = norm_angle(h.th + 0.022 * h.spin)
                if h.r > 0.62 or h.t > h.dur:
                    h.alive = False
            elif h.kind == "generator":
                if h.r < 0.5:
                    h.r += 0.006
                h.th = norm_angle(h.th + 0.004 * h.spin)
                h.phase += 0.07 * h.spin
                h.fire_cd -= 1
                if h.fire_cd <= 0 and h.t < h.dur:
                    h.fire_cd = max(18, int(34 / d))
                    fb = Enemy("fireball", h.r, h.phase, "hazard")
                    fb.spin = h.spin
                    new.append(fb)
                if h.t > h.dur:
                    h.r -= 0.006
                    if h.r < 0.02:
                        h.alive = False
            elif h.kind == "fireball":
                h.r += 0.011 * d
                h.th = norm_angle(h.th + 0.02 * h.spin)
                if h.r > 1.08:
                    h.alive = False
        self.hazards.extend(new)
        self.hazards = [h for h in self.hazards if h.alive]

    def move_bolts(self):
        for b in self.bolts:
            b.r += b.vr
            b.th = norm_angle(b.th + b.vth)
            if b.r > 1.06 or b.r < 0:
                b.alive = False
        self.bolts = [b for b in self.bolts if b.alive]

    def beam_active(self, sat):
        if sat.kind != "satellite" or not sat.alive:
            return False
        for o in self.hazards:
            if o is not sat and o.kind == "satellite" and o.alive and abs(o.r - sat.r) < 0.05 \
                    and abs(ang_diff(o.base_th, sat.base_th)) < 0.01:
                return True
        return False

    def satellite_pairs(self):
        sats = [h for h in self.hazards if h.kind == "satellite" and h.alive]
        pairs = []
        used = set()
        for i, a in enumerate(sats):
            for b in sats[i + 1:]:
                if id(b) in used:
                    continue
                if abs(ang_diff(a.base_th, b.base_th)) < 0.01 and abs(a.r - b.r) < 0.05:
                    pairs.append((a, b))
                    used.add(id(a))
                    used.add(id(b))
                    break
        return pairs

    def kill_enemy(self, e):
        e.alive = False
        e.killed = True
        self.explosions.append([e.r, e.th, 14, "enemy"])
        if e.kind == "fighter":
            diving = e.state in ("dive", "entry", "queued", "leave")
            pts = 100 if diving else 50
            if e.state == "dive":
                self.stats["dives"] += 1
            self.add_score(pts)
            self.stats["kills"] += 1
            self.deploy_kills += 1
            w = e.wave
            if w in self.wave_alive:
                self.wave_alive[w] -= 1
            if e.state in ("entry", "queued") and w in self.wave_deploying:
                self.wave_deploying[w] -= 1
            # squadron wipe during deployment
            if e.state in ("entry", "queued"):
                members = [o for o in self.enemies if o.kind == "fighter" and o.wave == w and o.alive]
                if not members and self.wave_deploying.get(w, 0) >= 0 and \
                        all(o.state in ("entry", "queued") or not o.alive for o in self.enemies
                            if o.kind == "fighter" and o.wave == w):
                    bonus = 1000 + 500 * self.wipes
                    self.wipes += 1
                    self.stats["wipes"] += 1
                    self.add_score(bonus)
                    self.floats.append([e.r, e.th, str(bonus), 60])
        elif e.kind == "station":
            self.stats["stations"] += 1
            n = self.stats["stations"]
            pts = min(2000, 500 + 500 * n)
            self.add_score(pts)
            self.floats.append([e.r, e.th, str(pts), 50])
        elif e.kind == "pod":
            self.add_score(500)
            if not self.double and not self.pending_double:
                near = e.r >= PLAYER_R - 0.15 and abs(ang_diff(e.th, self.player_th)) < 0.2
                if near:
                    self.grant_double()
                else:
                    # two energy bursts race around the ring toward the ship
                    self.pending_double = True
                    self.sparks = [[e.th, 1, 0], [e.th, -1, 0]]

    def grant_double(self):
        self.pending_double = False
        self.sparks = []
        if not self.double:
            self.double = True
            self.floats.append([PLAYER_R - 0.15, self.player_th, "DOUBLE!", 70])

    def collect_pending_double(self):
        """Stage transition never loses an earned Double Shot still in flight."""
        if self.pending_double:
            self.grant_double()

    def update_sparks(self):
        if not self.sparks:
            return
        speed = 0.16
        for sp in self.sparks:
            sp[2] += 1
            if sp[1] > 0:
                remain = (self.player_th - sp[0]) % TAU
            else:
                remain = (sp[0] - self.player_th) % TAU
            if remain <= speed or remain > TAU - 0.02 or sp[2] > 60 * 4:
                self.grant_double()
                return
            sp[0] = norm_angle(sp[0] + sp[1] * speed)

    def collisions(self):
        # shots vs enemies / hazards
        for s in self.shots:
            if not s.alive or s.deflected:
                continue
            for e in self.enemies:
                if not e.alive or e.state == "queued":
                    continue
                if dist(s.r, s.th, e.r, e.th) < 0.065:
                    s.alive = False
                    self.kill_enemy(e)
                    break
            if not s.alive:
                continue
            for h in self.hazards:
                if not h.alive:
                    continue
                if h.kind == "asteroid":
                    if dist(s.r, s.th, h.r, h.th) < 0.07:
                        s.deflected = True
                        s.vr = SHOT_SPEED * 0.8
                        s.th = norm_angle(s.th + 0.35 * h.spin)
                        self.add_score(10)
                        h.flash = 6
                        break
                elif h.kind == "laser":
                    if self.laser_hits(h, s.r, s.th, 0.035):
                        s.alive = False
                        break
                elif h.kind in ("satellite", "generator", "fireball"):
                    if dist(s.r, s.th, h.r, h.th) < (0.075 if h.kind != "fireball" else 0.055):
                        s.alive = False
                        h.alive = False
                        self.explosions.append([h.r, h.th, 14, "enemy"])
                        self.add_score({"satellite": 200, "generator": 500, "fireball": 100}[h.kind])
                        break
            if not s.alive or s.deflected:
                continue
            # laser beams block shots
            for h in self.hazards:
                if h.kind == "laser" and h.alive and self.laser_hits(h, s.r, s.th, 0.03):
                    s.alive = False
                    break
        self.shots = [s for s in self.shots if s.alive]
        self.enemies = [e for e in self.enemies if e.alive]
        self.hazards = [h for h in self.hazards if h.alive]

        if self.invuln > 0:
            return
        pth = self.player_th
        pr = PLAYER_R
        for b in self.bolts:
            if b.alive and dist(b.r, b.th, pr, pth) < 0.06:
                b.alive = False
                if self.kill_player():
                    return
        for e in self.enemies:
            if e.alive and e.state not in ("queued",) and not (e.kind == "fighter" and e.state == "entry"):
                if dist(e.r, e.th, pr, pth) < 0.075:
                    e.alive = False
                    if e.kind == "fighter":
                        e.killed = True
                        if e.wave in self.wave_alive:
                            self.wave_alive[e.wave] -= 1
                    if self.kill_player():
                        return
        for h in self.hazards:
            if not h.alive:
                continue
            if h.kind == "laser":
                if self.laser_hits(h, pr, pth, 0.05):
                    if self.kill_player():
                        return
            elif dist(h.r, h.th, pr, pth) < 0.075:
                if self.kill_player():
                    return
        for a, b in self.satellite_pairs():
            # beam between the pair: same radius, angles between a.th and b.th
            rr = (a.r + b.r) / 2
            if abs(pr - rr) < 0.05:
                # player lies on the short arc between the pair?
                span = ang_diff(b.th, a.th)
                d1 = ang_diff(pth, a.th)
                if (span >= 0 and 0 <= d1 <= span) or (span < 0 and span <= d1 <= 0):
                    if self.kill_player():
                        return
        self.bolts = [b for b in self.bolts if b.alive]
        self.enemies = [e for e in self.enemies if e.alive]

    def laser_hits(self, h, r, th, tol):
        # laser bar: radial segment at angle h.th spanning h.r .. h.r + LASER_LEN
        if h.r - 0.02 <= r <= h.r + LASER_LEN + 0.02:
            arc = abs(ang_diff(th, h.th)) * max(r, 0.1)
            return arc < tol
        return False

    # ---- chance stage --------------------------------------------------
    def step_chance(self):
        if self.chance_spawned < self.chance_total:
            self.chance_timer -= 1
            if self.chance_timer <= 0:
                self.spawn_chance_wave()
                self.chance_timer = 130
        for e in self.enemies:
            e.t += 1
            if e.t < 0:
                continue
            u = e.t / e.dur
            e.r = 0.03 + 1.1 * u
            e.th = norm_angle(e.entry_th + e.spin * e.turns * TAU * 0.6 * u)
            if e.r > 1.08:
                e.alive = False
        self.move_shots()
        for s in self.shots:
            if not s.alive:
                continue
            for e in self.enemies:
                if e.alive and e.t >= 0 and dist(s.r, s.th, e.r, e.th) < 0.07:
                    s.alive = False
                    e.alive = False
                    self.chance_killed += 1
                    self.stats["chance_hits"] += 1
                    self.add_score(100)
                    self.explosions.append([e.r, e.th, 14, "enemy"])
                    wk = self.chance_wave_kills.get(e.wave, 0) + 1
                    self.chance_wave_kills[e.wave] = wk
                    if wk >= 10 and e.wave not in self.chance_wave_cleared:
                        self.chance_wave_cleared.add(e.wave)
                        self.chance_wave_bonus += 500
                        self.add_score(500)
                        self.floats.append([e.r, e.th, "500", 50])
                    break
        self.shots = [s for s in self.shots if s.alive]
        self.enemies = [e for e in self.enemies if e.alive]
        if self.chance_spawned >= self.chance_total and not self.enemies:
            self.finish_chance()


# --------------------------------------------------------------------------
# Demo AI
# --------------------------------------------------------------------------

def demo_ai(game):
    """Return (rotate_dir, seek, fire) for the attract-mode pilot."""
    if game.phase not in ("play", "chance"):
        return 0, None, False
    pth = game.player_th
    threats = []
    if game.phase == "play":
        for b in game.bolts:
            if b.r > 0.45:
                threats.append((b.r, b.th + b.vth * 10, 0.16))
        for e in game.enemies:
            if e.kind == "fighter" and e.state in ("dive", "leave") and e.r > 0.5:
                threats.append((e.r, e.th, 0.18))
            elif e.kind in ("station", "pod") and e.r > 0.5:
                threats.append((e.r * 0.8, e.th, 0.12))
        for h in game.hazards:
            if h.kind == "laser":
                if h.r < PLAYER_R < h.r + LASER_LEN + 0.1:
                    threats.append((PLAYER_R, h.th + 0.022 * h.spin * 12, 0.22))
            elif h.r > 0.4:
                threats.append((h.r, h.th, 0.2 if h.kind != "asteroid" else 0.17))
        for a, b in game.satellite_pairs():
            mid = a.th + ang_diff(b.th, a.th) / 2
            threats.append((a.r, mid, 0.35))
    danger = None
    best = 0.0
    for r, th, width in threats:
        d = ang_diff(th, pth)
        if abs(d) < width and r > best:
            best = r
            danger = d
    if danger is not None:
        direction = -1 if danger >= 0 else 1
        return direction, None, True
    # choose target
    targets = []
    for e in game.enemies:
        if e.state == "queued" or e.t < 0:
            continue
        pri = 0
        if e.kind == "pod":
            pri = 3
        elif e.kind == "fighter" and e.state == "dive":
            pri = 2
        elif e.kind == "station":
            pri = 2
        elif e.kind == "fighter":
            pri = 1
        targets.append((pri, e.r, e.th))
    for h in game.hazards:
        if h.kind in ("satellite", "generator", "fireball"):
            targets.append((2, h.r, h.th))
    if not targets:
        return 0, None, False
    targets.sort(key=lambda t: (-t[0], -t[1]))
    _, tr, tth = targets[0]
    d = ang_diff(tth, pth)
    tol = 0.05 if not game.double else 0.08
    if abs(d) <= tol:
        return 0, None, True
    return (1 if d > 0 else -1), None, abs(d) < 0.25


# --------------------------------------------------------------------------
# Top score
# --------------------------------------------------------------------------

def load_top_score() -> int:
    try:
        with open(TOP_SCORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            val = data.get("top_score", 0)
        else:
            val = data
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return 0
        if isinstance(val, float) and not math.isfinite(val):
            return 0
        return max(0, min(MAX_TOP_SCORE, int(val)))
    except Exception:
        return 0


def save_top_score(score: int) -> None:
    tmp = TOP_SCORE_PATH + ".tmp"
    try:
        os.makedirs(os.path.dirname(TOP_SCORE_PATH), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"top_score": int(score)}, f)
        os.replace(tmp, TOP_SCORE_PATH)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def safe_addstr(win, y, x, text, attr=0):
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x >= max_x:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    if x + len(text) >= max_x:
        text = text[: max_x - x - 1] if y == max_y - 1 else text[: max_x - x]
    if not text:
        return
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


PALETTE = {
    "player": ((255, 255, 120), curses.COLOR_YELLOW),
    "shot": ((255, 255, 255), curses.COLOR_WHITE),
    "star0": ((90, 90, 140), curses.COLOR_BLUE),
    "star1": ((170, 170, 220), curses.COLOR_WHITE),
    "star2": ((255, 255, 255), curses.COLOR_WHITE),
    "ring": ((60, 60, 110), curses.COLOR_BLUE),
    "fighter": ((80, 220, 255), curses.COLOR_CYAN),
    "diver": ((255, 90, 90), curses.COLOR_RED),
    "hold": ((255, 120, 255), curses.COLOR_MAGENTA),
    "station": ((120, 255, 120), curses.COLOR_GREEN),
    "pod": ((255, 240, 80), curses.COLOR_YELLOW),
    "asteroid": ((200, 170, 130), curses.COLOR_WHITE),
    "satellite": ((255, 160, 60), curses.COLOR_YELLOW),
    "beam": ((255, 80, 255), curses.COLOR_MAGENTA),
    "generator": ((255, 80, 80), curses.COLOR_RED),
    "fireball": ((255, 140, 40), curses.COLOR_RED),
    "bolt": ((255, 200, 255), curses.COLOR_MAGENTA),
    "boom": ((255, 220, 120), curses.COLOR_YELLOW),
    "chance": ((120, 255, 200), curses.COLOR_GREEN),
    "planet": ((120, 180, 255), curses.COLOR_CYAN),
    "hud": ((255, 255, 255), curses.COLOR_WHITE),
    "label": ((80, 220, 255), curses.COLOR_CYAN),
    "title": ((255, 230, 80), curses.COLOR_YELLOW),
    "dim": ((130, 130, 150), curses.COLOR_WHITE),
}

GLYPHS_U = {
    "fighter": "◆", "diver": "✦", "hold": "◇", "station": "▣", "pod": "◉",
    "asteroid": "●", "satellite": "◈", "beam": "≈", "generator": "✹",
    "fireball": "✸", "bolt": "•", "shot": "∙", "boom": "✺", "chance": "❖",
}
GLYPHS_A = {
    "fighter": "*", "diver": "X", "hold": "o", "station": "#", "pod": "@",
    "asteroid": "O", "satellite": "&", "beam": "~", "generator": "%",
    "fireball": "*", "bolt": ".", "shot": "'", "boom": "*", "chance": "+",
}


class Renderer:
    def __init__(self, ascii_only=False, no_color=False, crt=False):
        self.ascii = ascii_only
        self.crt = crt
        self.color = False
        self.attrs = {}
        if not no_color and curses.has_colors():
            try:
                curses.start_color()
                try:
                    curses.use_default_colors()
                    bg = -1
                except curses.error:
                    bg = curses.COLOR_BLACK
                c256 = curses.COLORS >= 256
                self.color = True
                for i, (name, (rgb, basic)) in enumerate(PALETTE.items()):
                    if crt:
                        if c256:
                            lum = sum(rgb) / 3
                            fg = 120 if lum > 200 else (41 if lum > 120 else 29)
                        else:
                            fg = curses.COLOR_GREEN
                        extra = curses.A_BOLD if sum(rgb) / 3 > 200 else (curses.A_DIM if sum(rgb) / 3 < 120 else 0)
                    elif c256:
                        fg = self.nearest_256(rgb)
                        extra = curses.A_BOLD if name in ("player", "title", "pod", "shot") else 0
                    else:
                        fg = basic
                        extra = curses.A_BOLD
                    try:
                        curses.init_pair(i + 1, fg, bg)
                    except curses.error:
                        pass
                    self.attrs[name] = curses.color_pair(i + 1) | extra
            except curses.error:
                self.color = False

    @staticmethod
    def nearest_256(rgb):
        if max(rgb) - min(rgb) < 12:
            g = round((sum(rgb) / 3 - 8) / 10)
            return 232 + max(0, min(23, g)) if sum(rgb) / 3 > 4 else 16
        q = [round(c / 255 * 5) for c in rgb]
        return 16 + 36 * q[0] + 6 * q[1] + q[2]

    def attr(self, name):
        if not self.color:
            return curses.A_BOLD if name in ("player", "title", "label", "pod") else (
                curses.A_DIM if name in ("dim", "ring", "star0") else 0)
        return self.attrs.get(name, 0)

    def glyph(self, name):
        table = GLYPHS_A if self.ascii else GLYPHS_U
        return table.get(name, "?")


class Canvas:
    def __init__(self, h, w):
        self.h = h
        self.w = w
        self.cells = [[None] * w for _ in range(h)]

    def put(self, y, x, ch, style, pri):
        if 0 <= y < self.h and 0 <= x < self.w:
            cur = self.cells[y][x]
            if cur is None or pri >= cur[2]:
                self.cells[y][x] = (ch, style, pri)


def geometry(rows, cols):
    hud_w = 22
    pw = cols - hud_w
    ph = rows
    cx = (pw - 1) / 2.0
    cy = (ph - 1) / 2.0
    ry = max(3.0, (ph - 2) / 2.0)
    rx = min((pw - 3) / 2.0, ry * 2.0)
    ry = min(ry, rx / 2.0)
    return pw, cx, cy, rx, ry


def project(cx, cy, rx, ry, r, th):
    return int(round(cy + r * ry * math.sin(th))), int(round(cx + r * rx * math.cos(th)))


def ship_glyph(th, ascii_only):
    # ship points inward: direction from ship to centre is th + pi
    a = norm_angle(th + math.pi)
    # screen direction: dx = cos(a) (in visual units), dy = sin(a)
    sector = int(round(a / (math.pi / 4))) % 8
    if ascii_only:
        return [">", "\\", "v", "/", "<", "\\", "^", "/"][sector]
    return ["▶", "◢", "▼", "◣", "◀", "◤", "▲", "◥"][sector]


def draw_scene(cv, rend, game, pw, cx, cy, rx, ry):
    asc = rend.ascii
    # orbit ring
    ring_ch = "." if asc else "·"
    steps = int(rx * 7)
    for i in range(steps):
        th = TAU * i / steps
        y, x = project(cx, cy, rx, ry, 1.0, th)
        cv.put(y, x, ring_ch, "ring", 0)
    # stars with radial streaks
    for s in game.stars:
        r, th = s[0], s[1]
        y, x = project(cx, cy, rx, ry, r, th)
        if r < 0.3:
            ch, st = ("." if asc else "·"), "star0"
        elif r < 0.7:
            ch, st = ("+" if asc else "∙"), "star1"
        else:
            ch, st = "*", "star2"
        cv.put(y, x, ch, st, 1)
        if r > 0.55:
            y2, x2 = project(cx, cy, rx, ry, r - 0.07 * s[2], th)
            if (y2, x2) != (y, x):
                cv.put(y2, x2, "." if asc else "·", "star0", 1)
    # centre vanishing point
    cv.put(int(round(cy)), int(round(cx)), "+" if asc else "✦", "star2", 2)

    for ex in game.explosions:
        y, x = project(cx, cy, rx, ry, ex[0], ex[1])
        t = ex[2]
        if ex[3] == "player":
            ch = "*" if t % 4 < 2 else ("#" if asc else "✹")
        else:
            ch = rend.glyph("boom") if t > 6 else "*"
        cv.put(y, x, ch, "boom", 6)
        if t > 8:
            for dth in (-0.12, 0.12):
                y2, x2 = project(cx, cy, rx, ry, ex[0], ex[1] + dth)
                cv.put(y2, x2, "*", "boom", 5)

    for e in game.enemies:
        if e.state == "queued" or e.t < 0:
            continue
        y, x = project(cx, cy, rx, ry, e.r, e.th)
        if e.chance:
            cv.put(y, x, rend.glyph("chance"), "chance", 4)
        elif e.kind == "fighter":
            if e.state == "dive":
                cv.put(y, x, rend.glyph("diver"), "diver", 4)
            elif e.state == "form":
                cv.put(y, x, rend.glyph("hold"), "hold", 4)
            else:
                cv.put(y, x, rend.glyph("fighter"), "fighter", 4)
        elif e.kind == "station":
            cv.put(y, x, rend.glyph("station"), "station", 4)
        elif e.kind == "pod":
            g = rend.glyph("pod")
            if (game.frame // 8) % 2:
                g = "@" if asc else "◎"
            cv.put(y, x, g, "pod", 5)

    for a, b in game.satellite_pairs():
        span = ang_diff(b.th, a.th)
        n = 10
        for i in range(1, n):
            th = a.th + span * i / n
            rr = a.r + (b.r - a.r) * i / n
            y, x = project(cx, cy, rx, ry, rr, th)
            cv.put(y, x, rend.glyph("beam") if (game.frame // 4 + i) % 2 else ("-" if asc else "~"), "beam", 3)

    for h in game.hazards:
        y, x = project(cx, cy, rx, ry, h.r, h.th)
        if h.kind == "laser":
            for k in range(7):
                rr = h.r + LASER_LEN * k / 6
                yy, xx = project(cx, cy, rx, ry, rr, h.th)
                ch = "=" if asc else ("━" if (game.frame // 3 + k) % 2 else "═")
                cv.put(yy, xx, ch, "beam", 4)
        elif h.kind == "asteroid":
            cv.put(y, x, rend.glyph("asteroid"), "asteroid", 4)
        elif h.kind == "satellite":
            cv.put(y, x, rend.glyph("satellite"), "satellite", 4)
        elif h.kind == "generator":
            cv.put(y, x, rend.glyph("generator"), "generator", 4)
        elif h.kind == "fireball":
            cv.put(y, x, rend.glyph("fireball"), "fireball", 4)

    for sp in getattr(game, "sparks", []):
        y, x = project(cx, cy, rx, ry, PLAYER_R, sp[0])
        ch = "*" if asc else ("✦" if (game.frame // 3 + sp[1]) % 2 else "✧")
        cv.put(y, x, ch, "pod", 7)
        y2, x2 = project(cx, cy, rx, ry, PLAYER_R, sp[0] - sp[1] * 0.06)
        cv.put(y2, x2, "." if asc else "·", "pod", 6)

    for b in game.bolts:
        y, x = project(cx, cy, rx, ry, b.r, b.th)
        cv.put(y, x, rend.glyph("bolt"), "bolt", 5)

    for s in game.shots:
        # short radial streak
        for k, rr in enumerate((s.r, s.r + 0.035)):
            y, x = project(cx, cy, rx, ry, rr, s.th)
            dx = math.cos(s.th) * 2
            dy = math.sin(s.th)
            if abs(dx) > abs(dy) * 1.5:
                ch = "-"
            elif abs(dy) > abs(dx) * 1.5:
                ch = "|"
            else:
                ch = "\\" if dx * dy > 0 else "/"
            if s.deflected:
                ch = "."
            cv.put(y, x, ch, "shot", 5 - k)

    if game.phase not in ("dying", "over") or (game.phase == "over" and False):
        if not (game.invuln > 0 and (game.frame // 4) % 2 == 0):
            y, x = project(cx, cy, rx, ry, PLAYER_R, game.player_th)
            cv.put(y, x, ship_glyph(game.player_th, asc), "player", 8)

    for fl in game.floats:
        y, x = project(cx, cy, rx, ry, max(fl[0], 0.2), fl[1])
        for i, ch in enumerate(fl[2]):
            cv.put(y, x + i - len(fl[2]) // 2, ch, "title", 9)


def draw_modal(cv, rend, cy, cx, lines, pw, rows):
    """Opaque bordered box so overlay text stands out over the frozen field."""
    asc = rend.ascii
    inner = max(len(t) for t in lines) + 4
    bw = inner + 2
    bh = len(lines) + 2
    x0 = int(round(cx - bw / 2.0))
    y0 = cy - bh // 2
    if asc:
        tl, tr, bl, br, hz, vt = "+", "+", "+", "+", "-", "|"
    else:
        tl, tr, bl, br, hz, vt = "┌", "┐", "└", "┘", "─", "│"
    for j in range(bh):
        y = y0 + j
        for i in range(bw):
            x = x0 + i
            if not (0 <= y < rows and 0 <= x < pw):
                continue
            if j == 0:
                ch = tl if i == 0 else (tr if i == bw - 1 else hz)
                st = "label"
            elif j == bh - 1:
                ch = bl if i == 0 else (br if i == bw - 1 else hz)
                st = "label"
            elif i == 0 or i == bw - 1:
                ch, st = vt, "label"
            else:
                k = j - 1
                text = lines[k]
                tx = 1 + (inner - len(text)) // 2
                if tx <= i < tx + len(text):
                    ch = text[i - tx]
                    st = "diver" if k == 0 else "hud"
                else:
                    ch, st = " ", "hud"
            cv.cells[y][x] = (ch, st, 30)


def center_text(cv, cy, cx, text, style, pri=10):
    y = int(round(cy))
    x = int(round(cx - len(text) / 2))
    for i, ch in enumerate(text):
        cv.put(y, x + i, ch, style, pri)


TITLE_ART = [
    "█▀▀▀ █   █ █▀▀▄ █   █ █▀▀▀ █▀▀▀",
    "█ ▀█ ▀▄▄▄▀ █▄▄▀ █   █ ▀▀▀█ ▀▀▀█",
    "▀▀▀▀   ▀   ▀  ▀  ▀▀▀  ▀▀▀▀ ▀▀▀▀",
]
TITLE_ASCII = [
    " ### #   # ###  #  #  ###  ###",
    "#    #   # #  # #  # #    #   ",
    "# ##  # #  ###  #  #  ##   ## ",
    "#  #   #   # #  #  #    #    #",
    " ###   #   #  #  ##  ###  ### ",
]


def render(scr, rend, game, ui, tick):
    rows, cols = scr.getmaxyx()
    scr.erase()
    if rows < MIN_ROWS or cols < MIN_COLS:
        msg = too_small_message(cols, rows)
        safe_addstr(scr, max(0, rows // 2), max(0, (cols - len(msg)) // 2), msg, rend.attr("label"))
        scr.refresh()
        return
    pw, cx, cy, rx, ry = geometry(rows, cols)
    cv = Canvas(rows, pw)
    if game is not None:
        draw_scene(cv, rend, game, pw, cx, cy, rx, ry)
    else:
        # title backdrop: animate a starfield stored in ui
        draw_title_backdrop(cv, rend, ui, cx, cy, rx, ry)

    overlay = []
    if game is None:
        art = TITLE_ASCII if rend.ascii else TITLE_ART
        top = int(cy) - len(art) - 1
        for i, line in enumerate(art):
            overlay.append((top + i, line, "title"))
        overlay.append((int(cy) + 1, "KONAMI 1983  -  WARP TUNNEL", "label"))
        overlay.append((int(cy) + 3, "PRESS ENTER TO START", "hud"))
        if ui.get("demo"):
            overlay.append((int(cy) + 4, "DEMO", "title"))
        overlay.append((int(cy) + 5, f"TOP {clamp_top(ui['top']):06d}", "dim"))
    else:
        if game.phase == "intro":
            overlay.append((int(cy) - 1, game.banner or "", "title"))
            overlay.append((int(cy) + 1, f"STAGE {game.stage + 1:02d}", "label"))
        elif game.phase == "arrival":
            overlay.append((int(cy) - 1, game.banner or "", "planet"))
            overlay.append((int(cy) + 1, "PREPARE FOR CHANCE STAGE", "hud"))
        elif game.phase == "chance":
            if game.banner_timer > 0:
                overlay.append((int(cy) - 2, "CHANCE STAGE", "title"))
        elif game.phase == "chance_end":
            overlay.append((int(cy) - 1, game.banner or "", "title"))
        modal = None
        if game.phase == "over":
            modal = ["GAME OVER", "", "PRESS ENTER"]
        if game.paused:
            overlay.append((int(cy), "PAUSED", "title"))
        if game.demo and game.phase != "over":
            overlay.append((0, " DEMO ", "title"))
    for y, text, st in overlay:
        x = int(round(cx - len(text) / 2))
        for i, ch in enumerate(text):
            if 0 <= y < rows and 0 <= x + i < pw:
                cv.cells[y][x + i] = (ch, st, 20)
    if game is not None and modal is not None:
        draw_modal(cv, rend, int(round(cy)), cx, modal, pw, rows)

    for y in range(rows):
        x = 0
        while x < pw:
            cell = cv.cells[y][x]
            if cell is None:
                x += 1
                continue
            st = cell[1]
            j = x
            buf = []
            while j < pw and cv.cells[y][j] is not None and cv.cells[y][j][1] == st:
                buf.append(cv.cells[y][j][0])
                j += 1
            safe_addstr(scr, y, x, "".join(buf), rend.attr(st))
            x = j

    draw_hud(scr, rend, game, ui, pw, rows, cols)
    scr.refresh()


def draw_title_backdrop(cv, rend, ui, cx, cy, rx, ry):
    stars = ui["stars"]
    asc = rend.ascii
    for s in stars:
        s[0] += 0.006 * s[2] * (0.4 + s[0] * 1.6)
        if s[0] > 1.08:
            s[0] = 0.02
            s[1] = random.random() * TAU
        y, x = project(cx, cy, rx, ry, s[0], s[1])
        cv.put(y, x, "*" if s[0] > 0.6 else ("." if asc else "·"), "star2" if s[0] > 0.6 else "star0", 1)
    steps = int(rx * 7)
    for i in range(steps):
        th = TAU * i / steps
        y, x = project(cx, cy, rx, ry, 1.0, th)
        cv.put(y, x, "." if asc else "·", "ring", 0)


def clamp_top(v):
    try:
        v = int(v)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(MAX_TOP_SCORE, v))


def hud_lines(game, ui, rows=None):
    info = stage_info(game.stage) if game is not None else stage_info(ui.get("start_stage", 0))
    score = game.score if game is not None else 0
    top = clamp_top(max(ui["top"], game.top_score if game is not None else 0))
    lines = []
    lines.append(("TTY-YRUSS", "title"))
    lines.append(("", "hud"))
    lines.append(("SCORE", "label"))
    lines.append((f"  {score:07d}", "hud"))
    lines.append(("TOP", "label"))
    lines.append((f"  {top:07d}", "hud"))
    lines.append(("", "hud"))
    stage_no = (game.stage if game is not None else ui.get("start_stage", 0)) + 1
    lines.append((f"STAGE {stage_no:02d}", "label"))
    if game is not None and game.phase in ("chance", "chance_end", "arrival"):
        lines.append((f"  {info['planet']}", "planet"))
        lines.append(("  CHANCE STAGE", "title"))
    else:
        lines.append((f"  {info['warps']} WARP{'S' if info['warps'] != 1 else ''}", "hud"))
        lines.append((f"  TO {info['planet']}", "planet"))
    if info["loop"]:
        lines.append((f"  LOOP {info['loop'] + 1}", "dim"))
    lines.append(("", "hud"))
    lives = game.lives if game is not None else ui.get("lives", 3)
    ship = "^" if ui.get("ascii") else "▲"
    lines.append(("LIVES", "label"))
    shown = max(0, lives)
    lines.append(("  " + " ".join([ship] * min(shown, 8)) + (f"+{shown - 8}" if shown > 8 else ""), "player"))
    lines.append(("WEAPON", "label"))
    lines.append(("  " + ("DOUBLE" if game is not None and game.double else "SINGLE"), "pod"))
    if game is not None and game.autofire:
        lines.append(("  AUTO-FIRE", "dim"))
    lines.append(("", "hud"))
    if ui.get("show_stats") and game is not None:
        st = game.stats
        lines.append(("STATS", "label"))
        lines.append((f"  KILLS  {st['kills']:4d}", "hud"))
        lines.append((f"  DIVES  {st['dives']:4d}", "hud"))
        lines.append((f"  WIPES  {st['wipes']:4d}", "hud"))
        lines.append((f"  SHOTS  {st['shots']:4d}", "hud"))
    else:
        lines.append(("CONTROLS", "label"))
        lines.append(("  <>/AD  ORBIT", "dim"))
        lines.append(("  ^v/WS  STEER", "dim"))
        lines.append(("  SPACE  FIRE", "dim"))
        lines.append(("  F      AUTO", "dim"))
        lines.append(("  P PAUSE R RESET", "dim"))
        lines.append(("  H/TAB STATS", "dim"))
        lines.append(("  Q/ESC QUIT", "dim"))
    if rows is not None and len(lines) > rows:
        lines = [ln for ln in lines if ln[0] != ""]
    if rows is not None and len(lines) > rows:
        # still too tall (loop + auto-fire): merge the last two control hints
        for i in range(len(lines) - 1):
            if lines[i][0] == "  H/TAB STATS" and lines[i + 1][0] == "  Q/ESC QUIT":
                lines[i:i + 2] = [("  H/TAB  Q/ESC", "dim")]
                break
    return lines


def draw_hud(scr, rend, game, ui, pw, rows, cols):
    ui = dict(ui)
    ui["ascii"] = rend.ascii
    sep = "|" if rend.ascii else "│"
    for y in range(rows):
        safe_addstr(scr, y, pw, sep, rend.attr("ring"))
    lines = hud_lines(game, ui, rows)
    for i, (text, st) in enumerate(lines):
        if i >= rows:
            break
        safe_addstr(scr, i, pw + 2, text[: cols - pw - 3], rend.attr(st))


def too_small_message(cols, rows):
    for msg in (f"Need {MIN_COLS}x{MIN_ROWS} (have {cols}x{rows})",
                f"Need {MIN_COLS}x{MIN_ROWS}",
                "TOO SMALL",
                "SMALL",
                "!"):
        if len(msg) < cols or (len(msg) <= cols and cols <= 2):
            return msg
    return "!"[:max(0, cols - 1)]


# --------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------

LEFT_KEYS = {curses.KEY_LEFT, ord("a"), ord("A")}
RIGHT_KEYS = {curses.KEY_RIGHT, ord("d"), ord("D")}
UP_KEYS = {curses.KEY_UP, ord("w"), ord("W")}
DOWN_KEYS = {curses.KEY_DOWN, ord("s"), ord("S")}
FIRE_KEYS = {ord(" "), ord("z"), ord("Z"), 10, 13, curses.KEY_ENTER}
SHIFT_TAB = getattr(curses, "KEY_BTAB", 353)
TAB_KEYS = {9, SHIFT_TAB}


def esc_delay():
    """Seconds to wait for the rest of an escape sequence (at least 250 ms)."""
    try:
        ms = int(os.environ.get("ESCDELAY", "250"))
    except ValueError:
        ms = 250
    if ms < 0:
        ms = 250
    return min(max(ms, 250), 1000) / 1000.0


def _getch_wait(scr, deadline):
    """getch(), polling until deadline for a delayed byte. -1 if nothing arrived."""
    while True:
        try:
            c = scr.getch()
        except curses.error:
            c = -1
        if c != -1:
            return c
        if deadline is None or time.monotonic() >= deadline:
            return -1
        time.sleep(0.002)


def read_escape(scr, wait=None):
    """Called after ESC was read. Returns a key code, None (ignore), or "quit".

    A lone ESC only means quit once no follow-up byte arrives within the
    escape delay, so escape sequences split across reads still work.
    """
    if wait is None:
        wait = esc_delay()
    deadline = time.monotonic() + wait if wait > 0 else None
    nxt = _getch_wait(scr, deadline)
    if nxt == -1:
        return "quit"
    if nxt == curses.KEY_RESIZE:
        return curses.KEY_RESIZE
    arrows = {ord("A"): curses.KEY_UP, ord("B"): curses.KEY_DOWN,
              ord("C"): curses.KEY_RIGHT, ord("D"): curses.KEY_LEFT}
    if nxt == ord("["):
        params = b""
        for _ in range(32):
            c = _getch_wait(scr, deadline)
            if c == -1:
                return None
            if c > 255 or c < 0:
                if c == curses.KEY_RESIZE:
                    return curses.KEY_RESIZE
                continue
            if 0x40 <= c <= 0x7E:
                if not params and c in arrows:
                    return arrows[c]
                if c == ord("Z") and params in (b"", b"1;2"):
                    return SHIFT_TAB
                return None
            params += bytes([c])
        return None
    if nxt == ord("O"):
        c = _getch_wait(scr, deadline)
        if c == curses.KEY_RESIZE:
            return curses.KEY_RESIZE
        return arrows.get(c)
    return None


def locale_ascii_only():
    """True when the locale codeset cannot show Unicode (e.g. LC_ALL=C)."""
    codeset = ""
    try:
        codeset = locale.nl_langinfo(locale.CODESET) or ""
    except (AttributeError, ValueError, locale.Error):
        codeset = ""
    if not codeset:
        try:
            codeset = locale.getpreferredencoding(False) or ""
        except Exception:
            codeset = ""
    return "utf" not in codeset.lower()


def no_color_requested(env=None):
    """no-color.org: any non-empty NO_COLOR disables colour; empty does not."""
    env = os.environ if env is None else env
    return bool(env.get("NO_COLOR"))


class QuitSignal(BaseException):
    """Raised by SIGHUP/SIGTERM so curses.wrapper and run() unwind cleanly."""


def _quit_signal(signum, frame):
    raise QuitSignal()


def run(scr, args):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    scr.keypad(True)
    scr.nodelay(True)
    ascii_only = args.ascii or locale_ascii_only()
    no_color = args.no_color or no_color_requested()
    rend = Renderer(ascii_only, no_color, crt=args.crt)
    top = load_top_score()
    saved_top = top
    demo = bool(args.demo)
    ui = {
        "top": top,
        "show_stats": False,
        "demo": demo,
        "lives": args.lives,
        "start_stage": args.start_stage,
        "stars": [[random.random(), random.random() * TAU, random.uniform(0.7, 1.3)] for _ in range(90)],
    }
    seed_counter = [0]

    def new_game():
        seed = args.seed
        if seed is not None:
            seed = seed + seed_counter[0]
        seed_counter[0] += 1
        return Game(lives=args.lives, seed=seed, top_score=top, start_stage=args.start_stage, demo=demo)

    game = new_game() if demo else None

    def persist():
        nonlocal saved_top, top
        if demo:
            return
        if game is not None:
            top = max(top, game.score)
        if top > saved_top:
            save_top_score(top)
            saved_top = top

    acc = 0.0
    last = time.monotonic()
    running = True
    old_handlers = {}
    for sig in (getattr(signal, "SIGHUP", None), getattr(signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            old_handlers[sig] = signal.signal(sig, _quit_signal)
        except (ValueError, OSError):
            pass
    try:
      try:
        while running:
            now = time.monotonic()
            acc += now - last
            last = now
            rows, cols = scr.getmaxyx()
            too_small = rows < MIN_ROWS or cols < MIN_COLS

            while True:
                try:
                    ch = scr.getch()
                except curses.error:
                    ch = -1
                if ch == -1:
                    break
                if ch == 27:
                    res = read_escape(scr)
                    if res == "quit":
                        running = False
                        break
                    if res is None:
                        continue
                    ch = res
                if ch == curses.KEY_RESIZE:
                    continue
                if ch in (ord("q"), ord("Q")):
                    running = False
                    break
                if ch in (ord("h"), ord("H")) or ch in TAB_KEYS:
                    ui["show_stats"] = not ui["show_stats"]
                    continue
                if too_small:
                    continue
                if ch in (ord("r"), ord("R")):
                    persist()
                    ui["top"] = top
                    game = new_game() if demo else None
                    continue
                if demo and ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                    # leave attract mode and start a fresh human game
                    demo = False
                    ui["demo"] = False
                    game = new_game()
                    acc = 0.0
                    continue
                if game is None:
                    if ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                        game = new_game()
                        acc = 0.0
                    continue
                if game.phase == "over" and not demo:
                    if ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                        persist()
                        ui["top"] = top
                        game = None
                    continue
                if ch in (ord("p"), ord("P")):
                    game.paused = not game.paused
                    continue
                if game.paused or demo:
                    continue
                if ch in LEFT_KEYS:
                    game.rotate(-1)
                elif ch in RIGHT_KEYS:
                    game.rotate(1)
                elif ch in UP_KEYS:
                    game.steer_to(-math.pi / 2)
                elif ch in DOWN_KEYS:
                    game.steer_to(math.pi / 2)
                elif ch in FIRE_KEYS:
                    if game.phase in ("play", "chance"):
                        game.fire()
                elif ch in (ord("f"), ord("F")):
                    game.autofire = not game.autofire

            if too_small:
                acc = 0.0
            steps = 0
            while acc >= FRAME_DT and steps < 8:
                acc -= FRAME_DT
                steps += 1
                if game is not None and not too_small:
                    if demo:
                        d, seek, fire = demo_ai(game)
                        if d and not game.paused and game.frame % 2 == 0:
                            game.rotate(d)
                        game.step(fire_held=fire)
                    else:
                        game.step()
            if steps >= 8:
                acc = 0.0

            if game is not None and not demo:
                top = max(top, game.score)
                ui["top"] = top
            render(scr, rend, game, ui, 0)
            time.sleep(0.002)
      except QuitSignal:
        running = False
    finally:
        persist()
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, TypeError):
                pass


def terminal_supported():
    try:
        return curses.tigetstr("cup") is not None
    except Exception:
        return True


# --------------------------------------------------------------------------
# Self-test
# --------------------------------------------------------------------------

class FakeScr:
    def __init__(self, keys):
        self.keys = list(keys)

    def getch(self):
        return self.keys.pop(0) if self.keys else -1


def self_test() -> int:
    global TOP_SCORE_PATH
    import subprocess
    import tempfile

    checks = 0

    def ok(cond, msg):
        nonlocal checks
        if not cond:
            raise AssertionError(msg)
        checks += 1

    # geometry
    ok(abs(norm_angle(3 * math.pi) + math.pi) < 1e-9 or abs(abs(norm_angle(3 * math.pi)) - math.pi) < 1e-9, "norm wraps")
    ok(abs(ang_diff(0.1, TAU - 0.1) - 0.2) < 1e-9, "ang_diff across wrap")
    ok(abs(ang_diff(-0.1, 0.1) + 0.2) < 1e-9, "ang_diff negative")
    g = Game(seed=1)
    g.player_th = math.pi - 0.01
    for _ in range(200):
        g.rotate(1)
    ok(-math.pi <= g.player_th < math.pi, "clockwise rotation stays wrapped")
    start = g.player_th
    g.rotate(-1)
    g.rotate(1)
    ok(abs(ang_diff(g.player_th, start)) < 1e-9, "CCW then CW returns")
    a0 = g.player_th
    g.rotate(-1)
    ok(ang_diff(g.player_th, a0) < 0, "Left rotates counter-clockwise")
    g.rotate(1)
    g.steer_to(-math.pi / 2)
    for _ in range(200):
        g.update_player()
    ok(abs(ang_diff(g.player_th, -math.pi / 2)) < 1e-9, "Up steers to top")
    g.steer_to(math.pi / 2)
    for _ in range(200):
        g.update_player()
    ok(abs(ang_diff(g.player_th, math.pi / 2)) < 1e-9, "Down steers to bottom")
    # shortest path: from just past bottom going to top
    g.player_th = math.pi / 2 + 0.3
    g.steer_to(-math.pi / 2)
    g.update_player()
    ok(g.player_th > math.pi / 2 + 0.3, "steer takes shortest arc")
    pw, cx, cy, rx, ry = geometry(24, 80)
    ok(abs(rx - 2 * ry) < 1e-6, "aspect correction 2:1")
    y_top, x_top = project(cx, cy, rx, ry, 1.0, -math.pi / 2)
    y_bot, x_bot = project(cx, cy, rx, ry, 1.0, math.pi / 2)
    y_r, x_r = project(cx, cy, rx, ry, 1.0, 0)
    ok(x_top == x_bot and y_top < y_bot, "top/bottom projection")
    ok(abs((x_r - cx) - 2 * (cy - y_top)) <= 1.5, "ring looks round")
    for th_i in range(16):
        ok(len(ship_glyph(th_i * TAU / 16, False)) == 1, "ship glyph")

    # progression
    expect = [(0, "NEPTUNE", 2), (1, "NEPTUNE", 1), (2, "URANUS", 3), (3, "URANUS", 2), (4, "URANUS", 1),
              (5, "SATURN", 3), (8, "JUPITER", 3), (11, "MARS", 3), (14, "EARTH", 3), (16, "EARTH", 1),
              (17, "NEPTUNE", 3), (19, "NEPTUNE", 1), (20, "URANUS", 3), (34, "EARTH", 1), (35, "NEPTUNE", 3)]
    for s, p, w in expect:
        info = stage_info(s)
        ok(info["planet"] == p and info["warps"] == w, f"stage {s} -> {p} {w}, got {info}")
    ok(stage_info(17)["loop"] == 1 and stage_info(35)["loop"] == 2, "loops counted")
    ok(stage_info(0)["loop"] == 0, "first loop")

    # stage flow
    g = Game(seed=2)
    ok(g.phase == "intro" and g.banner == "2 WARPS TO NEPTUNE", "intro banner")
    for _ in range(200):
        g.step()
    ok(g.phase == "play", "intro -> play")
    # clear stage by removing fighters
    guard = 0
    while g.phase == "play" and guard < 20000:
        for e in g.enemies:
            if e.kind == "fighter":
                e.alive = False
        if g.waves_spawned >= g.waves_total:
            g.enemies = [e for e in g.enemies if e.kind != "fighter"]
        g.invuln = 999
        g.step()
        guard += 1
    ok(g.stage == 1 and g.phase == "intro" and g.banner == "1 WARP TO NEPTUNE", f"stage advance {g.stage} {g.phase} {g.banner}")
    guard = 0
    while g.phase != "arrival" and guard < 20000:
        if g.phase == "play" and g.waves_spawned >= g.waves_total:
            g.enemies = [e for e in g.enemies if e.kind != "fighter"]
        g.invuln = 999
        g.step()
        guard += 1
    ok(g.phase == "arrival" and g.banner == "NEPTUNE REACHED!", "planet arrival")
    for _ in range(200):
        g.invuln = 999
        g.step()
    ok(g.phase == "chance", "arrival -> chance stage")
    # chance: kill everything
    guard = 0
    while g.phase == "chance" and guard < 5000:
        for e in g.enemies:
            e.alive = False
            g.chance_killed += 1
        g.enemies = []
        g.step()
        guard += 1
    ok(g.phase == "chance_end", "chance ends")
    ok(g.chance_killed == 40 and g.banner == "PERFECT!  BONUS 10000", f"perfect chance {g.chance_killed} {g.banner}")
    ok(g.score >= 10000, "chance perfect bonus 10000")
    for _ in range(200):
        g.step()
    ok(g.stage == 2 and g.banner == "3 WARPS TO URANUS", f"after chance -> Uranus {g.banner}")

    # imperfect chance
    g = Game(seed=3)
    g.stage = 1
    g.begin_chance()
    guard = 0
    while g.phase == "chance" and guard < 5000:
        g.step()
        guard += 1
    ok(g.phase == "chance_end" and g.chance_spawned == 40, "chance spawns 40")
    ok(g.banner == "BONUS 0", "missed all -> bonus 0")
    g2 = Game(seed=3)
    g2.begin_chance()
    g2.chance_spawned = 40
    g2.chance_killed = 10
    g2.enemies = []
    before = g2.score
    g2.finish_chance()
    ok(g2.score - before == 1000 and g2.banner == "BONUS 1000", "partial chance bonus")
    # chance enemies harmless
    g3 = Game(seed=4)
    g3.begin_chance()
    g3.spawn_chance_wave()
    for e in g3.enemies:
        e.r = PLAYER_R
        e.th = g3.player_th
        e.t = 50
    lv = g3.lives
    g3.step()
    ok(g3.lives == lv, "chance enemies harmless")
    # chance shot scores 100
    g3 = Game(seed=4)
    g3.begin_chance()
    e = Enemy("fighter", 0.5, 1.0, "chance")
    e.chance = True
    e.dur = 150
    e.turns = 0
    e.t = 60
    g3.enemies = [e]
    g3.shots = [Shot(0.03 + 1.1 * 61 / 150 + SHOT_SPEED, 1.0, 0)]
    before = g3.score
    g3.step_chance()
    ok(g3.score - before == 100 and g3.chance_killed == 1, "chance kill 100")

    # weapons
    g = Game(seed=5)
    g.phase = "play"
    ok(not g.double, "starts single")
    ok(g.fire() and len(g.shots) == 1, "single shot fires one")
    for _ in range(2):
        g.fire_cd = 0
        g.fire()
    g.fire_cd = 0
    ok(len({s.volley for s in g.shots}) == 3 and not g.fire(), "max 3 single shots on screen")
    ok(all(s.vr < 0 for s in g.shots), "shots travel inward")
    r0 = g.shots[0].r
    g.move_shots()
    ok(g.shots[0].r < r0, "shot radius decreases")
    g.shots = []
    g.double = True
    g.fire_cd = 0
    g.fire()
    ok(len(g.shots) == 2, "double shot fires two")
    g.invuln = 0
    g.lives = 3
    ok(g.kill_player(), "player dies")
    ok(not g.double, "death reverts to single")
    ok(g.lives == 2, "life lost")

    # pod grants double
    g = Game(seed=6)
    g.phase = "play"
    pod = Enemy("pod", 0.5, 0.3, "station_orbit")
    g.enemies = [pod]
    g.shots = [Shot(0.5, 0.3, 0)]
    g.collisions()
    ok(not g.double and g.pending_double and not pod.alive and len(g.sparks) == 2,
       "solar satellite launches two energy sparks toward double")
    for _ in range(200):
        g.update_sparks()
        if g.double:
            break
    ok(g.double and not g.sparks and not g.pending_double, "sparks reaching the ship grant double")
    st = Enemy("station", 0.5, 0.3, "station_orbit")
    g.enemies = [st]
    g.shots = [Shot(0.5, 0.3, 1)]
    before = g.score
    g.collisions()
    ok(g.score - before == 1000, f"first station 1000, got {g.score - before}")
    st = Enemy("station", 0.5, 0.3, "station_orbit")
    g.enemies = [st]
    g.shots = [Shot(0.5, 0.3, 2)]
    before = g.score
    g.collisions()
    ok(g.score - before == 1500, "second station 1500")
    st = Enemy("station", 0.5, 0.3, "station_orbit")
    g.enemies = [st]
    g.shots = [Shot(0.5, 0.3, 3)]
    before = g.score
    g.collisions()
    ok(g.score - before == 2000, "third station 2000")
    g.spawn_stations()
    ok(sum(1 for e in g.enemies if e.kind == "pod") == 0, "no pod when already double")
    g.double = False
    g.enemies = []
    g.spawn_stations()
    ok(sum(1 for e in g.enemies if e.kind == "pod") == 1 and len(g.enemies) == 3, "pod with two escorts")

    # fighter scoring + state machine
    g = Game(seed=7)
    g.phase = "play"
    g.begin_stage()
    g.spawn_wave()
    ok(len(g.enemies) == g.wave_size, "wave spawned")
    ok(all(e.state == "queued" for e in g.enemies), "wave queued")
    states = set()
    radii = []
    for _ in range(400):
        for e in g.enemies:
            e.t += 1
        g.update_enemies()
        for e in g.enemies:
            states.add(e.state)
        if g.enemies and g.enemies[0].state == "entry":
            radii.append(g.enemies[0].r)
    ok("entry" in states and "form" in states, f"entry -> formation {states}")
    ok(all(b >= a - 1e-9 for a, b in zip(radii, radii[1:])), "spiral entry moves outward")
    ok(all(e.state == "form" for e in g.enemies), "all in formation")
    ok(all(abs(e.r - HOLD_R) < 0.05 for e in g.enemies), "formation near centre ring")
    th_before = [e.th for e in g.enemies]
    g.update_enemies()
    ok(any(abs(ang_diff(a, b)) > 0 for a, b in zip(th_before, [e.th for e in g.enemies])), "holding ring rotates")
    e = g.enemies[0]
    e.state = "form"
    before = g.score
    g.shots = [Shot(e.r, e.th, 0)]
    g.collisions()
    ok(g.score - before == 50, "holding fighter 50")
    e = g.enemies[0]
    e.state = "dive"
    before = g.score
    g.shots = [Shot(e.r, e.th, 1)]
    g.collisions()
    ok(g.score - before == 100, "diving fighter 100")
    # dive moves outward
    e = g.enemies[0]
    e.state = "dive"
    e.t = 0
    e.dur = 80
    e.base_th = e.th
    rr = []
    for _ in range(40):
        g.update_enemies()
        if e.alive:
            rr.append(e.r)
    ok(len(rr) > 2 and rr[-1] > rr[0], "dive moves outward toward orbit")

    # squadron wipe
    g = Game(seed=8)
    g.begin_stage()
    g.phase = "play"
    g.spawn_wave()
    for e in g.enemies:
        e.state = "entry"
        e.t = 5
    before = g.score
    wave = list(g.enemies)
    for e in wave:
        g.shots = [Shot(e.r, e.th, 0)]
        g.collisions()
    ok(g.wipes == 1, "squadron wipe counted")
    ok(g.score - before == 100 * len(wave) + 1000, f"wipe bonus 1000, got {g.score - before}")
    g.spawn_wave()
    wave = [e for e in g.enemies if e.wave == 1]
    for e in wave:
        e.state = "entry"
    before = g.score
    for e in wave:
        g.shots = [Shot(e.r, e.th, 0)]
        g.collisions()
    ok(g.wipes == 2 and g.score - before == 100 * len(wave) + 1500, "second wipe +1500")

    # radial bullet misses when angle differs
    g = Game(seed=9)
    g.begin_stage()
    e = Enemy("fighter", 0.5, 0.0, "form")
    g.enemies = [e]
    g.shots = [Shot(0.5, 1.5, 0)]
    g.collisions()
    ok(e.alive, "shot at different angle misses")
    g.shots = [Shot(0.8, 0.0, 0)]
    g.collisions()
    ok(e.alive, "shot at different radius misses")

    # enemy bolt kills player
    g = Game(seed=10)
    g.begin_stage()
    g.phase = "play"
    g.player_th = 0.0
    g.bolts = [Bolt(PLAYER_R, 0.0, 0.01)]
    g.collisions()
    ok(g.phase == "dying" and g.lives == 2, "bolt kills player")
    g = Game(seed=10)
    g.begin_stage()
    g.phase = "play"
    g.invuln = 10
    g.bolts = [Bolt(PLAYER_R, g.player_th, 0.01)]
    g.collisions()
    ok(g.phase == "play", "invulnerable after respawn")
    # contact with diver
    g = Game(seed=11)
    g.begin_stage()
    g.phase = "play"
    e = Enemy("fighter", PLAYER_R, g.player_th, "dive")
    g.enemies = [e]
    g.collisions()
    ok(g.phase == "dying", "diver contact kills")
    # entering fighters harmless
    g = Game(seed=11)
    g.begin_stage()
    g.phase = "play"
    e = Enemy("fighter", PLAYER_R, g.player_th, "entry")
    g.enemies = [e]
    g.collisions()
    ok(g.phase == "play", "entering fighter harmless")

    # asteroids
    g = Game(seed=12)
    g.begin_stage()
    g.phase = "play"
    a = Enemy("asteroid", 0.5, 0.2, "hazard")
    a.spin = 1
    g.hazards = [a]
    g.shots = [Shot(0.5, 0.2, 0)]
    before = g.score
    g.collisions()
    ok(a.alive, "asteroid indestructible")
    ok(g.shots and g.shots[0].deflected and g.shots[0].vr > 0, "asteroid deflects shot outward")
    ok(g.score - before == 10, "asteroid hit scores 10")
    g.hazards = [a]
    a.r = PLAYER_R
    a.th = g.player_th
    g.collisions()
    ok(g.phase == "dying", "asteroid kills player")
    g = Game(seed=12)
    g.spawn_asteroid()
    r0 = g.hazards[0].r
    g.speed_mul = 1.0
    g.update_hazards()
    ok(g.hazards[0].r > r0, "asteroid drifts outward")

    # satellites and beam
    g = Game(seed=13)
    g.begin_stage()
    g.phase = "play"
    g.spawn_satellites()
    ok(len(g.hazards) == 2, "satellite pair")
    ok(len(g.satellite_pairs()) == 1, "beam active between pair")
    a, b = g.hazards
    a.r = b.r = PLAYER_R
    mid = a.th + ang_diff(b.th, a.th) / 2
    g.player_th = mid
    g.collisions()
    ok(g.phase == "dying", "beam kills player")
    g = Game(seed=13)
    g.begin_stage()
    g.phase = "play"
    g.spawn_satellites()
    a, b = g.hazards
    g.shots = [Shot(a.r, a.th, 0)]
    before = g.score
    g.collisions()
    ok(not a.alive and g.score - before == 200, "satellite 200")
    ok(len(g.satellite_pairs()) == 0, "killing one drops beam")

    # laser beams
    g = Game(seed=21)
    g.begin_stage()
    g.phase = "play"
    g.speed_mul = 1.0
    g.spawn_lasers()
    ok(len(g.hazards) == 2 and all(h.kind == "laser" for h in g.hazards), "paired laser bars")
    a, b = g.hazards
    ok(abs(abs(ang_diff(a.th, b.th)) - math.pi) < 1e-9, "laser bars opposite")
    r0, t0 = a.r, a.th
    g.update_hazards()
    ok(a.r > r0 and abs(ang_diff(a.th, t0)) > 0, "lasers drift outward and rotate")
    a.r = 0.5
    a.th = 0.0
    g.shots = [Shot(0.6, 0.0, 0)]
    g.collisions()
    ok(not g.shots, "laser blocks shots")
    g.shots = [Shot(0.6, 1.2, 0)]
    g.collisions()
    ok(len(g.shots) == 1, "shot away from laser passes")
    g.shots = []
    a.alive = True
    g.hazards = [a]
    a.r = PLAYER_R - 0.1
    a.th = g.player_th
    g.invuln = 0
    g.collisions()
    ok(g.phase == "dying", "laser kills player")
    g = Game(seed=21)
    g.speed_mul = 1.0
    g.spawn_lasers()
    for _ in range(60 * 20):
        g.update_hazards()
    ok(not any(h.kind == "laser" for h in g.hazards), "lasers eventually leave")

    # generator / fireballs
    g = Game(seed=14)
    g.begin_stage()
    g.phase = "play"
    g.speed_mul = 1.0
    g.spawn_generator()
    for _ in range(200):
        g.update_hazards()
    ok(any(h.kind == "fireball" for h in g.hazards), "generator emits fireballs")
    gen = [h for h in g.hazards if h.kind == "generator"][0]
    g.shots = [Shot(gen.r, gen.th, 0)]
    before = g.score
    g.collisions()
    ok(not gen.alive and g.score - before == 500, "generator destructible 500")

    # extra lives
    ok(extra_life_threshold(0) == 30000 and extra_life_threshold(1) == 90000 and extra_life_threshold(2) == 150000,
       "extra life thresholds")
    g = Game(seed=15, lives=3)
    g.add_score(29999)
    ok(g.lives == 3, "no extra before 30000")
    g.add_score(1)
    ok(g.lives == 4, "extra life at 30000")
    g.add_score(59999)
    ok(g.lives == 4, "no extra before 90000")
    g.add_score(1)
    ok(g.lives == 5, "extra life at 90000")
    g.add_score(60000)
    ok(g.lives == 6, "extra every 60000")
    g = Game(lives=5)
    ok(g.lives == 5, "--lives honoured")

    # game over
    g = Game(seed=16, lives=1)
    g.begin_stage()
    g.phase = "play"
    g.kill_player()
    for _ in range(100):
        g.step()
    ok(g.phase == "over", "game over at 0 lives")

    # pause
    g = Game(seed=17)
    g.paused = True
    f = g.frame
    g.step()
    ok(g.frame == f, "pause freezes")

    # determinism
    def run_sim(seed, n=3000):
        gg = Game(seed=seed, demo=True)
        for i in range(n):
            d, seek, fire = demo_ai(gg)
            if d:
                gg.rotate(d)
            gg.step(fire_held=fire)
        return gg.score, gg.stage, gg.lives, len(gg.enemies)
    r1 = run_sim(42)
    r2 = run_sim(42)
    ok(r1 == r2, f"seed deterministic {r1} {r2}")
    r3 = run_sim(43)
    ok(True, "other seed runs")
    ok(r1[0] > 0, f"demo AI scores ({r1})")
    long_run = run_sim(7, 60 * 60 * 6)
    ok(long_run[1] >= 1, f"demo AI progresses stages {long_run}")

    # demo never raises top
    g = Game(seed=1, demo=True, top_score=10)
    g.add_score(50000)
    ok(g.top_score == 10, "demo does not raise top score")
    g = Game(seed=1, top_score=10)
    g.add_score(50000)
    ok(g.top_score == 50000, "human raises top score")

    # long soak with random play
    g = Game(seed=99, lives=99)
    for i in range(60 * 60 * 10):
        if i % 3 == 0:
            g.rotate(1 if (i // 7) % 2 else -1)
        if i % 5 == 0:
            g.fire()
        if i % 400 == 0:
            g.steer_to(-math.pi / 2 if (i // 400) % 2 else math.pi / 2)
        g.step()
        if g.phase == "over":
            break
    ok(g.frame > 0, "soak test ran")

    # top score file
    old = TOP_SCORE_PATH
    with tempfile.TemporaryDirectory() as td:
        TOP_SCORE_PATH = os.path.join(td, "sub", "top_score.json")
        try:
            ok(load_top_score() == 0, "missing top score -> 0")
            save_top_score(12345)
            ok(load_top_score() == 12345, "save/load top score")
            for bad in ("{not json", "", "[1,2]", "null", '{"top_score": "abc"}', '{"top_score": true}',
                        '{"top_score": NaN}', "-5", '{"top_score": -20}'):
                with open(TOP_SCORE_PATH, "w") as f:
                    f.write(bad)
                v = load_top_score()
                ok(v == 0, f"corrupt top score {bad!r} -> 0, got {v}")
            with open(TOP_SCORE_PATH, "w") as f:
                f.write('{"top_score": 777}')
            ok(load_top_score() == 777, "valid after corruption")
            os.unlink(TOP_SCORE_PATH)
            os.mkdir(TOP_SCORE_PATH)
            save_top_score(5)
            ok(True, "save failure is harmless")
        finally:
            TOP_SCORE_PATH = old

    # read_escape
    K = curses.KEY_RESIZE
    ok(read_escape(FakeScr([])) == "quit", "bare ESC quits")
    ok(read_escape(FakeScr([ord("["), ord("A")])) == curses.KEY_UP, "CSI up")
    ok(read_escape(FakeScr([ord("["), ord("B")])) == curses.KEY_DOWN, "CSI down")
    ok(read_escape(FakeScr([ord("["), ord("C")])) == curses.KEY_RIGHT, "CSI right")
    ok(read_escape(FakeScr([ord("["), ord("D")])) == curses.KEY_LEFT, "CSI left")
    ok(read_escape(FakeScr([ord("["), ord("Z")])) == SHIFT_TAB, "Shift-Tab")
    ok(read_escape(FakeScr([ord("["), ord("1"), ord(";"), ord("2"), ord("Z")])) == SHIFT_TAB, "Shift-Tab 1;2Z")
    ok(read_escape(FakeScr([ord("["), K])) == K, "KEY_RESIZE mid-CSI")
    ok(read_escape(FakeScr([ord("["), ord("1"), K, ord("A")])) == K, "KEY_RESIZE mid params")
    ok(read_escape(FakeScr([K])) == K, "KEY_RESIZE after ESC")
    ok(read_escape(FakeScr([ord("O"), K])) == K, "KEY_RESIZE after SS3")
    ok(read_escape(FakeScr([ord("O"), ord("C")])) == curses.KEY_RIGHT, "SS3 right")
    ok(read_escape(FakeScr([ord("["), 999, ord("B")])) == curses.KEY_DOWN, "unknown >255 skipped")
    ok(read_escape(FakeScr([ord("["), ord("3"), ord("~")])) is None, "delete ignored")
    ok(read_escape(FakeScr([ord("[")])) is None, "truncated CSI")
    ok(read_escape(FakeScr([ord("x")])) is None, "alt-x ignored")
    rng = random.Random(5)
    for _ in range(300):
        seq = [rng.choice([ord("["), ord("O"), K, 600, ord("Z"), ord("A"), ord("1"), ord(";"), ord("~"), -1, 27])
               for _ in range(rng.randint(0, 6))]
        try:
            read_escape(FakeScr(seq))
        except Exception as ex:
            ok(False, f"fuzz crash {seq}: {ex}")
    ok(True, "read_escape fuzz survives")

    # CLI
    me = os.path.abspath(__file__)

    def cli(*args, env=None):
        e = dict(os.environ)
        e["TERM"] = "xterm"
        if env:
            e.update(env)
        return subprocess.run([sys.executable, "-B", me, *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e, timeout=60)

    r = cli("--self-test-nonexistent")
    ok(r.returncode == 2, "unknown flag rejected")
    r = cli("--lives", "0")
    ok(r.returncode == 2, "--lives 0 rejected")
    r = cli("--lives", "abc")
    ok(r.returncode == 2, "--lives abc rejected")
    r = cli("--start-stage", "-1")
    ok(r.returncode == 2, "negative start stage rejected")
    r = cli()
    ok(r.returncode == 1 and b"tty-yruss:" in r.stderr and b"\x1b" not in r.stdout, "non-TTY rejected cleanly")
    r = cli("--demo", env={"TERM": "dumb"})
    ok(r.returncode == 1 and b"\x1b" not in r.stdout, "TERM=dumb rejected cleanly")
    r = cli("--help")
    ok(r.returncode == 0 and b"--phosphor" in r.stdout, "--help works")
    p = build_parser()
    ok(p.parse_args(["--crt"]).crt and p.parse_args(["--phosphor"]).crt, "--crt/--phosphor aliases")
    ok(p.parse_args(["--ascii", "--no-color", "--demo", "--seed", "3"]).seed == 3, "flags parse")

    # too small message
    for c in range(1, 30):
        m = too_small_message(c, 5)
        ok(len(m) <= max(c, 1) or c == 1, f"too small message fits {c}")


    # ---- QA fixes ------------------------------------------------------
    class SlowScr:
        """Yields queued codes; an empty queue reads as -1 (nothing yet)."""
        def __init__(self, keys):
            self.keys = list(keys)

        def getch(self):
            return self.keys.pop(0) if self.keys else -1

    ok(esc_delay() >= 0.25, "escape delay at least 250ms")
    ok(read_escape(SlowScr([-1] * 6 + [ord("["), ord("A")]), wait=0.2) == curses.KEY_UP,
       "delayed ESC [ A is Up, not quit")
    ok(read_escape(SlowScr([-1] * 4 + [ord("O"), -1, -1, ord("D")]), wait=0.2) == curses.KEY_LEFT,
       "delayed SS3 left")
    ok(read_escape(SlowScr([-1] * 3 + [ord("["), -1, -1, ord("Z")]), wait=0.2) == SHIFT_TAB,
       "delayed Shift-Tab")
    ok(read_escape(SlowScr([-1] * 3 + [curses.KEY_RESIZE]), wait=0.2) == curses.KEY_RESIZE,
       "KEY_RESIZE during escape wait")
    t0 = time.monotonic()
    ok(read_escape(SlowScr([]), wait=0.06) == "quit", "lone ESC still quits after delay")
    ok(time.monotonic() - t0 >= 0.05, "lone ESC waited for the escape delay")
    ok(read_escape(SlowScr([-1] * 3 + [ord("[")]), wait=0.05) is None, "truncated delayed CSI ignored")

    # top score clamp
    old = TOP_SCORE_PATH
    with tempfile.TemporaryDirectory() as td:
        TOP_SCORE_PATH = os.path.join(td, "top_score.json")
        try:
            with open(TOP_SCORE_PATH, "w") as f:
                f.write('{"top_score": ' + "9" * 80 + "}")
            ok(load_top_score() == MAX_TOP_SCORE, "huge stored top score clamped on load")
        finally:
            TOP_SCORE_PATH = old
    ok(clamp_top(int("9" * 80)) == MAX_TOP_SCORE and clamp_top(-4) == 0 and clamp_top("x") == 0,
       "clamp_top bounds")
    ok(len(f"TOP {clamp_top(int('9' * 80)):06d}") <= 13, "title top score stays short")
    hl = hud_lines(None, {"top": int("9" * 80), "start_stage": 0, "lives": 3}, 24)
    ok(all(len(t) <= 19 for t, _ in hl), "HUD lines fit panel with huge top")

    # start-stage bound
    r = cli("--start-stage", "1000")
    ok(r.returncode == 2, "--start-stage 1000 rejected")
    r = cli("--start-stage", "999999999999999999999")
    ok(r.returncode == 2, "huge --start-stage rejected")
    ok(build_parser().parse_args(["--start-stage", "999"]).start_stage == 999, "--start-stage 999 accepted")

    # dead state removed
    src = open(me, encoding="utf-8").read()
    ok(("fire_" + "latch") not in src and ("ai_" + "cool") not in src, "dead state removed")
    g = Game(seed=30)
    g.begin_stage()
    d = Enemy("fighter", 0.8, 0.2, "dive")
    rt = Enemy("fighter", 0.8, 0.4, "return")
    g.enemies = [d, rt]
    g.respawn()
    ok(d.state == "form" and rt.state == "form", "respawn returns divers to formation")

    # NO_COLOR spec
    ok(not no_color_requested({}), "NO_COLOR unset keeps colour")
    ok(not no_color_requested({"NO_COLOR": ""}), "empty NO_COLOR keeps colour")
    ok(no_color_requested({"NO_COLOR": "1"}), "non-empty NO_COLOR disables colour")

    # locale codeset
    probe = ("import importlib.util,locale,sys;locale.setlocale(locale.LC_ALL,'');"
             "spec=importlib.util.spec_from_file_location('y',sys.argv[1]);"
             "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
             "print(m.locale_ascii_only())")
    env = dict(os.environ)
    env.update({"LC_ALL": "C", "TERM": "xterm"})
    rr = subprocess.run([sys.executable, "-B", "-c", probe, me],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=30)
    ok(rr.stdout.strip() == b"True", f"LC_ALL=C detected as ASCII, got {rr.stdout!r} {rr.stderr!r}")
    env["LC_ALL"] = "C.UTF-8"
    rr = subprocess.run([sys.executable, "-B", "-c", probe, me],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=30)
    ok(rr.stdout.strip() == b"False", f"C.UTF-8 keeps Unicode, got {rr.stdout!r}")

    # waves: 4 groups of 10
    for stg in (0, 6, 12):
        g = Game(seed=31, start_stage=stg)
        g.begin_stage()
        ok(g.wave_size == 10 and g.waves_total == 4, f"stage {stg}: 4 waves of 10")
        g.spawn_wave()
        ok(len(g.enemies) == 10, "wave has 10 fighters")

    def wipe_wave(g, w):
        wave = [e for e in g.enemies if e.kind == "fighter" and e.wave == w]
        for e in wave:
            e.state = "entry"
            g.shots = [Shot(e.r, e.th, 0)]
            g.collisions()

    g = Game(seed=32)
    g.begin_stage()
    g.phase = "play"
    for w in range(4):
        g.spawn_wave()
        wipe_wave(g, w)
    ok(g.wipes == 4, f"four deployment wipes, got {g.wipes}")
    g.invuln = 9999
    for _ in range(5):
        g.step()
    ok(g.bonus_wave and g.waves_total == 5 and g.phase == "play", "bonus 5th wave after clean deployment wipes")
    guard = 0
    while g.waves_spawned < 5 and guard < 600:
        g.step()
        guard += 1
    ok(g.waves_spawned == 5 and sum(1 for e in g.enemies if e.kind == "fighter") == 10, "bonus wave spawned 10")
    wipe_wave(g, 4)
    guard = 0
    while g.phase == "play" and guard < 600:
        g.step()
        guard += 1
    ok(g.phase != "play" and g.waves_total == 5, "no 6th wave after bonus wave")

    # sector clear bonus without a wipe
    g = Game(seed=33)
    g.begin_stage()
    g.phase = "play"
    g.waves_spawned = 4
    g.enemies = []
    before = g.score
    g.stage_cleared()
    ok(g.score - before == 1000, f"sector clear bonus 1000 without wipe, got {g.score - before}")
    g = Game(seed=33)
    g.begin_stage()
    g.wipes = 1
    before = g.score
    g.stage_cleared()
    ok(g.score - before == 0, "no sector bonus after a squadron wipe")

    # chance wave-clear bonus
    g = Game(seed=34)
    g.begin_chance()
    g.chance_spawned = 40
    wave = []
    for i in range(10):
        e = Enemy("fighter", 0.5, 0.1 * i, "chance", wave=0)
        e.chance = True
        e.t = 60
        e.dur = 150
        e.turns = 0
        e.spin = 0
        wave.append(e)
    g.enemies = wave
    before = g.score
    for e in wave:
        # shots move inward one step before the hit test
        g.shots = [Shot(e.r + 1.1 / e.dur + SHOT_SPEED, e.th, 0)]
        g.step_chance()
    ok(g.chance_killed == 10, f"chance wave killed {g.chance_killed}")
    # 10 hits x 100 + 500 wave-clear bonus + 1000 end-of-chance bonus (10 hits)
    ok(g.score - before == 1000 + 500 + 1000, f"chance wave clear bonus 500, got {g.score - before}")
    ok(g.chance_wave_bonus == 500, "chance wave bonus tracked")

    # solar satellite timing and placement
    g = Game(seed=35)
    g.begin_stage()
    g.phase = "play"
    g.waves_spawned = 4
    g.enemies = [Enemy("fighter", HOLD_R, 0.0, "form")]
    g.invuln = 99999
    for _ in range(60 * 5):
        g.step()
        if g.stations_spawned:
            break
    ok(not g.stations_spawned, "stations wait for kill threshold")
    g.deploy_kills = STATION_KILL_THRESHOLD
    g.step()
    trio = [e for e in g.enemies if e.kind in ("station", "pod")]
    ok(g.stations_spawned and len(trio) == 3, "stations spawn after kill threshold")
    ok(all(abs(ang_diff(e.base_th, g.player_th)) < 1e-9 for e in trio), "trio appears in front of player")
    g = Game(seed=36)
    g.begin_stage()
    g.phase = "play"
    g.waves_spawned = 4
    g.enemies = [Enemy("fighter", HOLD_R, 0.0, "form")]
    g.invuln = 99999
    n = 0
    while not g.stations_spawned and n < 60 * 12:
        g.step()
        n += 1
    ok(g.stations_spawned and n <= STATION_FALLBACK + 5, f"station timer fallback {n}")

    # pod near ship grants immediately
    g = Game(seed=37)
    g.begin_stage()
    g.phase = "play"
    pod = Enemy("pod", PLAYER_R - 0.05, g.player_th, "station_orbit")
    g.enemies = [pod]
    g.shots = [Shot(pod.r, pod.th, 0)]
    g.collisions()
    ok(g.double and not g.sparks, "pod hit at the ship grants double immediately")
    # pending double survives stage transition
    g = Game(seed=38)
    g.begin_stage()
    g.phase = "play"
    pod = Enemy("pod", 0.5, norm_angle(g.player_th + 1.5), "station_orbit")
    g.enemies = [pod]
    g.shots = [Shot(pod.r, pod.th, 0)]
    g.collisions()
    ok(g.pending_double and not g.double and len(g.sparks) == 2, "far pod sends sparks")
    dirs = sorted(sp[1] for sp in g.sparks)
    ok(dirs == [-1, 1], "sparks travel both ways around the ring")
    g.stage_cleared()
    ok(g.double and not g.pending_double, "stage transition keeps earned double")
    # death cancels pending
    g = Game(seed=39)
    g.begin_stage()
    g.phase = "play"
    g.pending_double = True
    g.sparks = [[0.0, 1, 0], [0.0, -1, 0]]
    g.invuln = 0
    g.kill_player()
    ok(not g.pending_double and not g.sparks and not g.double, "death cancels pending double")
    # sparks move along the ring
    g = Game(seed=40)
    g.player_th = 0.0
    g.pending_double = True
    g.sparks = [[math.pi, 1, 0], [math.pi, -1, 0]]
    g.update_sparks()
    ok(len(g.sparks) == 2 and not g.double, "sparks in flight")
    moved = [abs(ang_diff(sp[0], math.pi)) for sp in g.sparks]
    ok(all(m > 0 for m in moved), "sparks move")

    # divers loop back
    g = Game(seed=41)
    g.begin_stage()
    g.phase = "play"
    e = Enemy("fighter", 1.0, 0.3, "dive")
    e.dur = 5
    e.base_th = 0.3
    g.enemies = [e]
    g.form_time = 10
    for _ in range(40):
        g.update_enemies()
        if e.state == "return":
            break
    ok(e.alive and e.state == "return" and e.loops == 1, f"missed diver loops back, state {e.state}")
    for _ in range(200):
        g.update_enemies()
        if e.state == "form":
            break
    ok(e.state == "form" and abs(e.r - HOLD_R) < 0.05, "returning diver rejoins holding ring")
    e.loops = DIVE_RETURN_CAP
    e.state = "dive"
    e.t = 0
    e.dur = 5
    for _ in range(60):
        g.update_enemies()
        if not e.alive:
            break
    ok(not e.alive, "diver leaves after return cap")
    e2 = Enemy("fighter", 1.0, 0.3, "dive")
    e2.dur = 5
    e2.base_th = 0.3
    g.enemies = [e2]
    g.form_time = 60 * 23
    for _ in range(60):
        g.update_enemies()
        if not e2.alive:
            break
    ok(not e2.alive, "anti-stall timeout stops dive returns")

    # extra life cap
    g = Game(seed=42, lives=3)
    g.score = 989999
    g.extras_given = 16
    before_lives = g.lives
    g.add_score(1)   # reaches 990000
    ok(g.lives == before_lives + 1, "extra life at 990000")
    g.add_score(200000)
    ok(g.lives == before_lives + 1, "no score extra lives past 999990")

    # HUD fits 64x22
    for rows in (22, 24):
        for loop_stage in (0, 40):
            gg = Game(seed=1, start_stage=loop_stage)
            gg.autofire = True
            lines = hud_lines(gg, {"top": 0}, rows)
            ok(len(lines) <= rows, f"HUD fits {rows} rows ({len(lines)}) stage {loop_stage}")
            texts = [t for t, _ in lines]
            ok(any("Q/ESC" in t for t in texts), f"quit hint visible at {rows}")
            ok(all(len(t) <= 19 for t in texts), "HUD control text width fits")
    lines = hud_lines(None, {"top": 0, "start_stage": 0, "lives": 3}, 22)
    ok(len(lines) <= 22 and any("Q/ESC" in t for t, _ in lines), "title HUD fits 22 rows")

    # game over modal is opaque and bordered
    cv = Canvas(24, 58)
    for y in range(24):
        for x in range(58):
            cv.cells[y][x] = ("*", "star2", 1)

    class R:
        ascii = False
    draw_modal(cv, R(), 12, 29, ["GAME OVER", "", "PRESS ENTER"], 58, 24)
    rows_txt = ["".join(c[0] if c else " " for c in cv.cells[y]) for y in range(24)]
    ok(any("GAME OVER" in b for b in rows_txt), "modal text row")
    ok(any("┌" in b and "┐" in b for b in rows_txt) and any("└" in b and "┘" in b for b in rows_txt),
       "modal has border")
    ok(any("PRESS ENTER" in b for b in rows_txt), "modal prompt")


    print(f"self-test: {checks} checks passed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Konami Gyruss (1983) warp-tunnel shooter in the terminal (Python curses, zero dependencies).",
        epilog=(
            "Controls: Left/Right or A/D orbit CCW/CW; Up/Down or W/S steer to the top/bottom;\n"
            "Space/Z/Enter fire; F toggles auto-fire; P pause; R reset; H/Tab stats; Q/Esc quit.\n"
            "Terminals report key presses and auto-repeat, not releases, so holding a direction\n"
            "relies on your terminal's key repeat."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--demo", action="store_true", help="AI attract/demo mode (score never saved)")
    parser.add_argument("--seed", type=int, default=None, help="Random seed")
    parser.add_argument("--lives", type=int, default=3, metavar="N", help="Starting lives (default 3)")
    parser.add_argument("--start-stage", type=int, default=0, metavar="N", help="Starting stage index (0 = 2 WARPS TO NEPTUNE)")
    parser.add_argument("--ascii", action="store_true", help="ASCII-only glyphs")
    parser.add_argument("--no-color", action="store_true", help="Disable colors (also honors NO_COLOR)")
    parser.add_argument("--crt", "--phosphor", dest="crt", action="store_true",
                        help="Monochrome green phosphor CRT styling")
    parser.add_argument("--self-test", action="store_true", help="Run built-in tests and exit")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not 1 <= args.lives <= 99:
        parser.error("--lives must be between 1 and 99")
    if not 0 <= args.start_stage <= MAX_START_STAGE:
        parser.error(f"--start-stage must be between 0 and {MAX_START_STAGE}")
    if args.self_test:
        try:
            return self_test()
        except AssertionError as e:
            print(f"self-test FAILED: {e}", file=sys.stderr)
            return 1

    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        try:
            locale.setlocale(locale.LC_ALL, "C")
        except locale.Error:
            pass

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("tty-yruss: needs an interactive terminal (stdin/stdout is not a TTY)", file=sys.stderr)
        return 1
    term = os.environ.get("TERM", "")
    if term in ("", "dumb", "unknown"):
        print(f"tty-yruss: TERM={term!r} is not supported (no cursor addressing); use e.g. TERM=xterm",
              file=sys.stderr)
        return 1

    os.environ.setdefault("ESCDELAY", "250")
    try:
        try:
            curses.setupterm()
            supported = terminal_supported()
        except curses.error:
            supported = False
        if not supported:
            print(f"tty-yruss: TERM={term!r} is not supported (no cursor addressing); use e.g. TERM=xterm",
                  file=sys.stderr)
            return 1
        curses.wrapper(run, args)
    except (KeyboardInterrupt, QuitSignal):
        pass
    except curses.error as e:
        print(f"tty-yruss: terminal initialization failed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
