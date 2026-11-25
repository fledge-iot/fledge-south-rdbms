#!/usr/bin/env python3
"""Feed simulated process_readings rows to a SQL Server for fledge-south-rdbms.

Writes one row per asset every N seconds (default 10) for Line1/Line2/Line3,
matching the query:

    SELECT timestamp AS FLEDGE_TS, asset AS FLEDGE_ASSET, temperature, pressure, flow_rate
    FROM   process_readings
    WHERE  timestamp > {start} AND timestamp <= {end}

Timestamps are naive **local** wall-clock, whole seconds, matching how most
plant historians store them. Set the plugin's Source Timezone to the same zone
(e.g. America/New_York) so it localizes them correctly and generates its
{start}/{end} binds in the same wall-clock space. Use --timezone to write some
other zone, or --utc for naive UTC.

All three assets share a tick's timestamp, so each poll yields three readings
stamped identically with different asset names.

Credentials come from the environment or the command line; nothing is stored in
this file.

    export SIM_PASSWORD='...'
    ./simulate_process_readings.py --host sqlserver.example.com --database fledge-test \\
        --user fledge_writer --create-table

Ctrl-C to stop.
"""
from __future__ import annotations

import argparse
import math
import os
import random
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pyodbc

ASSETS = ("Line1", "Line2", "Line3")

# `timestamp` is a SQL Server type keyword (a deprecated synonym for
# rowversion), so the column name is bracketed everywhere it appears in DDL.
# It is fine unquoted in the plugin's SELECT, which is why the query above works.
DDL = """
IF OBJECT_ID('dbo.process_readings', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.process_readings (
        id          INT IDENTITY(1,1) PRIMARY KEY,
        [timestamp] DATETIME2(0) NOT NULL,
        asset       NVARCHAR(50) NOT NULL,
        temperature      FLOAT NULL,
        pressure      FLOAT NULL,
        flow_rate      FLOAT NULL
    );
    CREATE INDEX ix_process_readings_timestamp ON dbo.process_readings ([timestamp]);
END
"""

INSERT = (
    "INSERT INTO dbo.process_readings ([timestamp], asset, temperature, pressure, flow_rate) "
    "VALUES (?, ?, ?, ?, ?)"
)


def connection_string(args: argparse.Namespace, password: str) -> str:
    return (
        f"DRIVER={{{args.driver}}};SERVER={args.host},{args.port};"
        f"DATABASE={args.database};UID={args.user};PWD={password};"
        f"Encrypt={'yes' if args.encrypt else 'no'};"
        f"TrustServerCertificate={'yes' if args.trust_cert else 'no'}"
    )


def process_values(asset_index: int, epoch: int, null_rate: float) -> "tuple":
    """Plausible temperature, pressure and flow rate for one asset at one instant.

    Smooth sine bases at different periods plus a little noise, offset per asset
    so the lines do not sit on top of each other in a trend.
    """
    def value(period: int, base: float, amplitude: float) -> "float | None":
        if null_rate and random.random() < null_rate:
            return None  # the plugin omits the datapoint rather than sending null
        phase = asset_index * 17
        return round(
            base
            + amplitude * math.sin(2 * math.pi * (epoch + phase) / period)
            + random.uniform(-0.4, 0.4),
            3,
        )

    return (
        value(300, 65.0 + asset_index * 5, 6.0),     # temperature
        value(180, 250.0 + asset_index * 8, 20.0),   # pressure
        value(600, 47.5 + asset_index * 2, 4.0),     # flow_rate
    )


def resolve_zone(name: "str | None", use_utc: bool):
    """The zone to stamp rows in: explicit name, UTC, or this host's local zone.

    Preferring the IANA name over the current fixed offset matters for a
    long-running process: a fixed offset would keep writing EDT timestamps after
    the November change and silently drift an hour.
    """
    if use_utc:
        return timezone.utc
    if name:
        return ZoneInfo(name)
    for candidate in (os.environ.get("TZ"), _system_zone_name()):
        if candidate:
            try:
                return ZoneInfo(candidate)
            except ZoneInfoNotFoundError:
                pass
    # Last resort: the offset in force right now, with no DST rules.
    return datetime.now().astimezone().tzinfo


def _system_zone_name() -> "str | None":
    try:
        with open("/etc/timezone", encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def tick(zone) -> "tuple[datetime, int]":
    """Naive wall-clock 'now' in ``zone``, plus the true epoch seconds.

    The column is a naive DATETIME - it stores wall-clock with no offset, which
    is exactly what the plugin's Source Timezone then interprets. The epoch is
    taken from the aware value, so the generated waveforms stay continuous even
    across a DST change where the stored wall-clock jumps.
    """
    now = datetime.now(zone).replace(microsecond=0)
    return now.replace(tzinfo=None), int(now.timestamp())


def connect(args: argparse.Namespace, password: str) -> pyodbc.Connection:
    conn = pyodbc.connect(connection_string(args, password), autocommit=True, timeout=10)
    if args.create_table:
        conn.cursor().execute(DDL)
    return conn


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=os.environ.get("SIM_HOST", "localhost"))
    parser.add_argument("--port", default=os.environ.get("SIM_PORT", "1433"))
    parser.add_argument("--database", default=os.environ.get("SIM_DATABASE", "fledge-test"))
    parser.add_argument("--user", default=os.environ.get("SIM_USER", "sa"))
    parser.add_argument("--password", default=os.environ.get("SIM_PASSWORD"),
                        help="defaults to $SIM_PASSWORD")
    parser.add_argument("--driver", default=os.environ.get(
        "SIM_DRIVER", "ODBC Driver 18 for SQL Server"))
    parser.add_argument("--interval", type=float, default=10.0,
                        help="seconds between ticks (default: 10)")
    parser.add_argument("--count", type=int, default=0,
                        help="stop after N ticks (default: run until Ctrl-C)")
    parser.add_argument("--null-rate", type=float, default=0.0,
                        help="fraction of values sent as NULL, 0..1 (default: 0)")
    parser.add_argument("--encrypt", action="store_true", help="Encrypt=yes")
    parser.add_argument("--trust-cert", action="store_true", default=True,
                        help="TrustServerCertificate=yes (default; dev only)")
    parser.add_argument("--create-table", action="store_true",
                        help="create dbo.process_readings and its index if absent")
    parser.add_argument("--timezone", default=os.environ.get("SIM_TIMEZONE"),
                        help="IANA zone to stamp rows in (default: this host's local zone). "
                             "Must match the plugin's Source Timezone.")
    parser.add_argument("--utc", action="store_true",
                        help="stamp rows in naive UTC instead of local time")
    args = parser.parse_args()

    try:
        zone = resolve_zone(args.timezone, args.utc)
    except ZoneInfoNotFoundError as exc:
        parser.error(f"unknown timezone {args.timezone!r}: {exc}")

    password = args.password
    if not password:
        parser.error("no password: pass --password or set $SIM_PASSWORD")

    try:
        conn = connect(args, password)
    except pyodbc.Error as exc:
        print(f"connect failed: {exc}", file=sys.stderr)
        return 1
    zone_label = getattr(zone, "key", str(zone))
    print(f"connected to {args.host},{args.port}/{args.database}; "
          f"writing {len(ASSETS)} rows every {args.interval:g}s "
          f"stamped in {zone_label}. Ctrl-C to stop.")

    ticks = 0
    try:
        while True:
            # Align to the wall clock so timestamps land on tidy boundaries and
            # drift does not accumulate over a long run.
            time.sleep(max(0.0, args.interval - (time.time() % args.interval)))

            stamp, epoch = tick(zone)
            rows = [
                (stamp, asset) + process_values(index, epoch, args.null_rate)
                for index, asset in enumerate(ASSETS)
            ]

            try:
                cursor = conn.cursor()
                cursor.executemany(INSERT, rows)
                cursor.close()
            except pyodbc.Error as exc:
                # Survive a restart or a brief network blip rather than dying at
                # 3am and leaving a gap in the data.
                print(f"{stamp}  write failed ({exc}); reconnecting", file=sys.stderr)
                try:
                    conn.close()
                except pyodbc.Error:
                    pass
                time.sleep(2)
                try:
                    conn = connect(args, password)
                except pyodbc.Error as reconnect_exc:
                    print(f"reconnect failed: {reconnect_exc}", file=sys.stderr)
                continue

            ticks += 1
            print(f"{stamp}  " + "  ".join(
                f"{asset}={row[2]}/{row[3]}/{row[4]}" for asset, row in zip(ASSETS, rows)))

            if args.count and ticks >= args.count:
                return 0
    except KeyboardInterrupt:
        print(f"\nstopped after {ticks} ticks ({ticks * len(ASSETS)} rows).")
        return 0
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - best-effort close on the way out
            pass


if __name__ == "__main__":
    sys.exit(main())
