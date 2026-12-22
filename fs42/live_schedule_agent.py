import datetime
import logging
import multiprocessing
import signal
import time
from queue import Empty, Full
from fs42.schedule_maintenance_lock import ScheduleMaintenanceLock

REQUEST_COOLDOWN = 10 * 60
FIRST_PLAY_FALLBACK = 60
CHECK_INTERVAL = 60 * 60
PRUNE_AGE = datetime.timedelta(hours=48)
REQUESTED_MAX_DAYS = 3
BUILD_LOCK_TIMEOUT = 15 * 60
REQUEST_QUEUE_LIMIT = 64

TRIGGER_DELTAS = {
    "day": datetime.timedelta(days=1),
    "week": datetime.timedelta(weeks=1),
    "month": datetime.timedelta(days=30),
}


def schedule_agent_settings(server_conf):
    """Preserve explicit top-ups; enable daily coverage for opt-in Live TV."""
    configured = server_conf.get("schedule_agent")
    if configured:
        return configured
    if server_conf.get("live_tv", {}).get("enabled", False):
        return {"amount_to_add": "day", "trigger_add_at": "day"}
    return None


class LiveScheduleAgent:
    """Handle for a schedule agent process, independent of MPV/display."""

    def __init__(self, schedule_agent_conf=None, db_path=None, ensure_current=False,
                 request_only=False):
        # A fresh interpreter avoids inheriting the web/physical player's
        # process-local StationManager caches and open descriptors.
        ctx = multiprocessing.get_context("spawn")
        self._request_only = request_only
        self._queue = ctx.Queue(maxsize=REQUEST_QUEUE_LIMIT if request_only else 0)
        self._first_play_sent = False
        self._process = ctx.Process(
            target=run_schedule_agent,
            args=(self._queue, schedule_agent_conf, db_path, ensure_current, request_only),
            daemon=True,
        )
        self._process.start()

    def request_build(self, network_name):
        message = ("build", network_name, time.monotonic())
        if self._request_only:
            if not self.is_alive():
                return False
            try:
                self._queue.put_nowait(message)
            except Full:
                return False
            return True
        self._queue.put(message)

    def is_alive(self):
        return self._process.is_alive()

    def first_play(self):
        if not self._first_play_sent:
            self._first_play_sent = True
            self._queue.put(("first_play",))

    def stop(self):
        if self._process.is_alive():
            try:
                self._queue.put(("stop",), timeout=1)
            except Full:
                pass  # bounded shutdown below terminates a busy worker
        self._process.join(timeout=5)
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(timeout=5)
        if self._process.is_alive():
            self._process.kill()
            self._process.join()
        # There may be unconsumed requests if a busy worker needed termination.
        self._queue.cancel_join_thread()
        self._queue.close()


def run_schedule_agent(queue, schedule_agent_conf, db_path=None, ensure_current=False,
                       request_only=False):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    lease = ScheduleMaintenanceLock(db_path) if db_path and not request_only else None
    parent = multiprocessing.parent_process()
    try:
        ScheduleAgentWorker(schedule_agent_conf, maintenance_lock=lease,
                            ensure_current=ensure_current, request_only=request_only).run(
            queue, parent_alive=parent.is_alive if parent else None)
    finally:
        if lease is not None:
            lease.close()


class ScheduleAgentWorker:

    def __init__(self, schedule_agent_conf=None, clock=time.monotonic,
                 maintenance_lock=None, ensure_current=False, request_only=False):
        self._l = logging.getLogger("ScheduleAgent")
        self._clock = clock
        self._topup_amount = None
        self._trigger_at = None
        self._trigger_delta = None
        if schedule_agent_conf:
            self._topup_amount = schedule_agent_conf["amount_to_add"]
            self._trigger_at = schedule_agent_conf["trigger_add_at"]
            self._trigger_delta = TRIGGER_DELTAS[self._trigger_at]
        self._started = clock()
        self._first_play = False
        self._last_check = None
        self._requested = []
        self._topups = []
        self._last_build = {}
        self._warned = set()
        self._stopped = False
        self._maintenance_lock = maintenance_lock
        self._request_only = request_only
        self._maintenance_owner = maintenance_lock is None and not request_only
        self._ensure_current = ensure_current

    def run(self, queue, parent_alive=None):
        if self._topup_amount:
            self._l.info(f"Schedule agent started - top-ups add a {self._topup_amount} when a schedule is within a {self._trigger_at} of ending")
        else:
            self._l.info("Schedule agent started - top-ups not configured, schedules are only built when a channel runs out")
        while not self._stopped and (parent_alive is None or parent_alive()):
            self._drain(queue)
            if self._stopped:
                break
            if (not self._request_only and not self._maintenance_owner
                    and self._maintenance_lock.acquire()):
                self._maintenance_owner = True
                self._l.info("Acquired periodic schedule maintenance ownership")
            if self.has_work():
                self.step()
            else:
                try:
                    self.handle_message(queue.get(timeout=1))
                except Empty:
                    pass
        self._l.info("Schedule agent stopped")

    def _drain(self, queue):
        # In the request-only backend, process a bounded batch rather than
        # letting continuous submissions starve builds. Keep pending jobs
        # bounded as well; the resolver will retry if coverage remains absent.
        drained = 0
        while not self._request_only or (
                drained < REQUEST_QUEUE_LIMIT and len(self._requested) < REQUEST_QUEUE_LIMIT):
            try:
                self.handle_message(queue.get_nowait())
                drained += 1
            except Empty:
                return

    def handle_message(self, message):
        match message[0]:
            case "build":
                self._request(message[1], message[2])
            case "first_play":
                self._first_play = True
            case "stop":
                self._stopped = True

    def _request(self, network_name, sent_at):
        if network_name in self._requested:
            return
        finished = self._last_build.get(network_name)
        if finished is not None:
            if sent_at < finished:
                # sent while that build was still running
                return
            if self._clock() - finished < REQUEST_COOLDOWN:
                if network_name not in self._warned:
                    self._warned.add(network_name)
                    self._l.error(
                        f"Built a schedule for {network_name} but it still has nothing to play - "
                        f"will try again in {REQUEST_COOLDOWN // 60} minutes"
                    )
                return
        self._requested.append(network_name)

    def _topups_unlocked(self):
        return self._first_play or self._clock() - self._started >= FIRST_PLAY_FALLBACK

    def _check_due(self):
        if not self._maintenance_owner or not self._topups_unlocked():
            return False
        return self._last_check is None or self._clock() - self._last_check >= CHECK_INTERVAL

    def has_work(self):
        return bool(self._requested or self._topups or self._check_due())

    def step(self):
        if self._requested:
            self._build_requested(self._requested.pop(0))
        elif self._topups:
            self._build_topup(self._topups.pop(0))
        elif self._check_due():
            self._last_check = self._clock()
            try:
                self.refresh_stations()
                self.prune()
                if self._topup_amount:
                    self._topups = self.stations_needing_topup()
            except Exception:
                self._l.exception("Schedule maintenance check failed; will retry")

    def refresh_stations(self):
        # Real workers refresh persisted station settings before periodic scans.
        if self._maintenance_lock is not None or self._request_only:
            from fs42.station_manager import StationManager
            # Keep the main configuration (especially db_path and its lease)
            # fixed until restart, but pick up station additions/edits.
            StationManager().load_json_stations()

    def _build_requested(self, network_name):
        if self._request_only:
            try:
                self.refresh_stations()
                station = self.lookup_station(network_name)
            except Exception:
                self._l.error("Unable to refresh station settings for schedule request")
                self._last_build[network_name] = self._clock()
                return
        else:
            station = self.lookup_station(network_name)
        if not station or not station.get("_has_schedule", False):
            return
        if self._maintenance_owner:
            self.prune()
        self._l.info(f"Building schedule for {network_name} - requested by playback")
        try:
            self.build_until_now(station)
            self._l.info(f"Finished building schedule for {network_name}")
        except Exception as e:
            self._l.error(f"Failed to build schedule for {network_name}: {e}")
        finally:
            self._last_build[network_name] = self._clock()
            self._warned.discard(network_name)

    def _build_topup(self, station):
        network_name = station["network_name"]
        self._l.info(f"Topping up schedule for {network_name} by a {self._topup_amount}")
        try:
            self.build_amount(station, self._topup_amount)
            self._l.info(f"Finished topping up schedule for {network_name}")
        except Exception as e:
            self._l.error(f"Failed to top up schedule for {network_name}: {e}")

    def lookup_station(self, network_name):
        from fs42.station_manager import StationManager

        return StationManager().station_by_name(network_name)

    def build_until_now(self, station):
        from fs42.build_lock import station_build_lock
        from fs42.liquid_api import LiquidAPI
        from fs42.liquid_schedule import LiquidSchedule

        with station_build_lock(station["network_name"], timeout=BUILD_LOCK_TIMEOUT):
            schedule = None
            target = datetime.datetime.now() + datetime.timedelta(hours=1)
            for _ in range(REQUESTED_MAX_DAYS):
                (_, end) = LiquidAPI.get_extents(station)
                if end is not None and end > target:
                    if schedule is None:
                        self._l.info(f"{station['network_name']} was built by another build while we waited")
                    return
                schedule = schedule or LiquidSchedule(station)
                schedule.add_days(1)

    def build_amount(self, station, amount):
        from fs42.build_lock import station_build_lock
        from fs42.liquid_api import LiquidAPI
        from fs42.liquid_schedule import LiquidSchedule

        with station_build_lock(station["network_name"], timeout=BUILD_LOCK_TIMEOUT):
            (_, end) = LiquidAPI.get_extents(station)
            if self._ensure_current and (end is None or end <= datetime.datetime.now()):
                # A long outage may leave an expired schedule. Reuse the
                # bounded catch-up routine before applying normal top-ups.
                self.build_until_now(station)
                (_, end) = LiquidAPI.get_extents(station)
            if end is not None and end >= datetime.datetime.now() + self._trigger_delta:
                self._l.info(f"{station['network_name']} was topped up by another build while we waited")
                return
            LiquidSchedule(station).add_amount(amount)

    def stations_needing_topup(self):
        from fs42.liquid_api import LiquidAPI
        from fs42.station_manager import StationManager

        threshold = datetime.datetime.now() + self._trigger_delta
        needs_build = []
        for station in StationManager().stations:
            if not station.get("_has_schedule", False):
                continue
            (_, end) = LiquidAPI.get_extents(station)
            if end is None or end < threshold:
                self._l.info(f"{station['network_name']} schedule ends at {end}, threshold is {threshold} - needs top-up")
                needs_build.append(station)
        return needs_build

    def prune(self):
        from fs42.liquid_api import LiquidAPI

        cutoff = datetime.datetime.now() - PRUNE_AGE
        try:
            removed = LiquidAPI.prune_blocks(cutoff)
            if removed:
                self._l.info(f"Pruned {removed} schedule block(s) that ended before {cutoff}")
        except Exception as e:
            self._l.error(f"Failed to prune old schedule blocks: {e}")
