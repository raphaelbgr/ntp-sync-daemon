"""Main daemon loop with round-robin retry logic."""

import argparse
import logging
import signal
import sys
import time
from typing import Optional

from . import __version__
from .servers import NTP_SERVERS, server_pool
from .sync import query_ntp, set_system_time

logger = logging.getLogger("ntp-sync")

# Minimum offset threshold (ms) to bother adjusting the clock
MIN_OFFSET_MS = 10.0

# Pause between failed servers within one cycle (the pool-wide retry_delay
# still applies after every server failed)
SERVER_GAP_S = 1.0

# Wait loop: chunk length, wall-clock jump threshold, resume detection factor
WAIT_CHUNK_S = 5.0
JUMP_THRESHOLD_S = 2.0
RESUME_CHUNK_FACTOR = 3.0


def setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )
    root = logging.getLogger("ntp-sync")
    root.setLevel(level)
    root.addHandler(handler)


def sync_once(
    pool_iter,
    retry_delay: float,
    dry_run: bool,
) -> bool:
    """Try each server in round-robin until one succeeds.

    Tries up to len(NTP_SERVERS) servers before giving up for this cycle.
    Returns True if sync succeeded.
    """
    attempts = len(NTP_SERVERS)
    for _ in range(attempts):
        server = next(pool_iter)
        try:
            offset = query_ntp(server)
            offset_ms = abs(offset) * 1000

            if offset_ms < MIN_OFFSET_MS:
                logger.info(
                    "Clock is accurate (offset=%.2fms from %s), no adjustment needed",
                    offset_ms,
                    server,
                )
                return True

            if dry_run:
                logger.info(
                    "[DRY RUN] Would adjust by %.6fs (%.2fms) from %s",
                    offset,
                    offset_ms,
                    server,
                )
            else:
                set_system_time(offset)
                logger.info(
                    "Synced from %s (offset was %.2fms)", server, offset_ms
                )
                try:
                    residual = query_ntp(server)
                    logger.info(
                        "post-sync residual offset %.2fms from %s",
                        residual * 1000,
                        server,
                    )
                except Exception as e:
                    logger.warning(
                        "post-sync residual check against %s failed: %s", server, e
                    )
            return True

        except Exception as e:
            logger.warning("Failed to sync from %s: %s", server, e)
            time.sleep(SERVER_GAP_S)

    return False


def wait_for_next_sync(interval: float, is_running) -> Optional[str]:
    """Wait up to `interval` seconds; return early on a clock jump or resume.

    Returns "jump" / "resume" when ended early for that reason, else None.
    Elapsed time is measured on the monotonic clock.
    """
    start = time.monotonic()
    # wall - monotonic is constant unless the wall clock is stepped (or the
    # machine sleeps on a monotonic clock that does not count sleep)
    skew0 = time.time() - time.monotonic()
    while is_running():
        remaining = interval - (time.monotonic() - start)
        if remaining <= 0:
            return None
        chunk = min(WAIT_CHUNK_S, remaining)
        before = time.monotonic()
        time.sleep(chunk)
        after = time.monotonic()
        wall_shift = (time.time() - after) - skew0
        if abs(wall_shift) > JUMP_THRESHOLD_S:
            logger.info(
                "clock jump detected (wall moved %.1fs vs monotonic) — syncing now",
                wall_shift,
            )
            return "jump"
        took = after - before
        if took > RESUME_CHUNK_FACTOR * chunk:
            logger.info("resume detected (chunk took %.1fs) — syncing now", took)
            return "resume"
    return None


def run_daemon(
    interval: float,
    retry_delay: float,
    dry_run: bool,
) -> None:
    """Main daemon loop. Syncs on start, then every `interval` seconds."""
    pool_iter = server_pool()
    running = True

    def handle_signal(signum, frame):
        nonlocal running
        logger.info("Received signal %d, shutting down...", signum)
        running = False

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    logger.info(
        "ntp-sync-daemon v%s started | interval=%ds retry=%ds dry_run=%s",
        __version__,
        interval,
        retry_delay,
        dry_run,
    )

    while running:
        success = sync_once(pool_iter, retry_delay, dry_run)

        if not success:
            logger.error(
                "All %d servers failed. Retrying in %ds...",
                len(NTP_SERVERS),
                retry_delay,
            )
            time.sleep(retry_delay)
            continue

        # Sleep in small chunks so we can respond to signals; ends early on
        # a clock jump or a resume from sleep
        wait_for_next_sync(interval, lambda: running)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ntp-sync-daemon",
        description="Cross-platform NTP time sync daemon with round-robin redundancy",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=3600,
        help="Sync interval in seconds (default: 3600 = 1 hour)",
    )
    parser.add_argument(
        "--retry-delay",
        type=int,
        default=30,
        help="Delay between retries on failure in seconds (default: 30)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Query servers but don't adjust system clock",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.verbose)
    run_daemon(
        interval=args.interval,
        retry_delay=args.retry_delay,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
