import argparse
import asyncio
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import yaml

from scraper import db
from scraper import stats as stats_report
from scraper.adapters import ADAPTERS
from scraper.adapters.base import STATEFUL_ATS
from scraper.digest.alerts import send_due as send_alerts
from scraper.discovery import discover
from scraper.domains import resolve_domains
from scraper.groups import GROUPS_FILE, apply_groups, load_groups
from scraper.http import BLOCKED_STATUSES, BREAKER_TRIPS, Fetcher
from scraper.models import Company, CompanyOutcome
from scraper.pipeline import poll

DEFAULT_SEED = Path("data/companies.seed.yml")

# Multi-tenant systems whose tenant host and site live in workday_host / workday_site.
HOSTED_ATS = {
    "workday", "eightfold", "eightfold_v2", "oraclehcm", "icims", "jibe", "talentbrew", "avature",
    "successfactors", "phenom",
}  # fmt: skip


def load_seeds(path: Path) -> list[dict[str, Any]]:
    seeds = yaml.safe_load(path.read_text()) or []
    for s in seeds:
        if s.get("ats") not in ADAPTERS or not s.get("slug") or not s.get("name"):
            raise ValueError(f"bad seed entry (ats={s.get('ats')}): {s}")
        if s["ats"] in HOSTED_ATS and not (s.get("workday_host") and s.get("workday_site")):
            raise ValueError(f"{s['ats']} seed needs workday_host and workday_site: {s}")
    return seeds


def _connect() -> psycopg.Connection:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    try:
        return db.connect(dsn)
    except (psycopg.Error, ValueError) as e:
        # Never echo the message: psycopg can quote parts of the URL, including the password,
        # and Actions logs are public. GitHub only masks the exact secret, not fragments.
        raise SystemExit(
            f"could not connect to the database ({type(e).__name__}); check DATABASE_URL"
        ) from None


async def _poll_all(companies: list[Company]) -> list[CompanyOutcome]:
    async with Fetcher() as fetcher:
        return await asyncio.gather(*(poll(fetcher, c) for c in companies))


def _print_outcomes(outcomes: list[CompanyOutcome]) -> None:
    for o in outcomes:
        c = o.company
        if not o.ok:
            print(f"✗ {c.ats}/{c.slug}: {o.error}")
            continue
        print(
            f"✓ {c.ats}/{c.slug}: {len(o.seen_ids)} postings, {len(o.jobs)} CA/US tech internships"
        )
        for j in o.jobs:
            pay = f"{j.pay.currency} {j.pay.hourly_min:g}-{j.pay.hourly_max:g}/h" if j.pay else "-"
            print(
                f"    [{j.location.country}] {j.raw.title} | {j.raw.location_raw} | {j.term or '-'}"
                f" | {pay} | visa={j.visa_status} {j.visa_signals} | {j.flags}"
            )


def cmd_migrate(_: argparse.Namespace) -> int:
    applied = db.migrate(_connect())
    print(f"applied: {applied or 'nothing (up to date)'}")
    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    seeds = load_seeds(args.path)
    if args.verify:
        companies = [
            Company(
                id=0,
                name=s["name"],
                ats=s["ats"],
                slug=s["slug"],
                workday_host=s.get("workday_host"),
                workday_site=s.get("workday_site"),
            )
            for s in seeds
        ]
        outcomes = asyncio.run(_poll_all(companies))
        _print_outcomes(outcomes)
        failed = [o.company.slug for o in outcomes if not o.ok]
        print(f"\n{len(seeds) - len(failed)}/{len(seeds)} boards OK. Failed: {failed or 'none'}")
        return 1 if failed else 0
    print(f"upserted {db.upsert_companies(_connect(), seeds)} companies")
    return 0


def cmd_discover(_: argparse.Namespace) -> int:
    async def go(conn: psycopg.Connection) -> tuple[int, int]:
        async with Fetcher() as fetcher:
            added = await discover(fetcher, conn)
            return added, await resolve_domains(fetcher, conn)

    added, domains = asyncio.run(go(_connect()))
    print(f"discovered {added} new companies; found {domains} company websites")
    return 0


def cmd_domains(args: argparse.Namespace) -> int:
    async def go(conn: psycopg.Connection) -> int:
        async with Fetcher() as fetcher:
            return await resolve_domains(fetcher, conn, limit=args.limit, recheck=args.recheck)

    print(f"found {asyncio.run(go(_connect()))} company websites")
    return 0


def cmd_groups(args: argparse.Namespace) -> int:
    n = apply_groups(_connect(), load_groups(args.file))
    print(f"{n} companies in at least one group")
    return 0


def cmd_maintenance(args: argparse.Namespace) -> int:
    conn = _connect()
    now = datetime.now(UTC)
    db.retier(conn, now)
    pruned = db.prune(conn, now)
    args.stats_path.write_text(stats_report.render(db.stats(conn, now), now))
    print(f"retiered, pruned {pruned} old runs, wrote {args.stats_path}")
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    from datetime import timedelta

    from scraper.digest.build import render
    from scraper.digest.select import load_config, select_jobs
    from scraper.digest.send import SendError, send_email

    conn = _connect()
    now = datetime.now(UTC)
    # Start where the previous digest left off, so a late cron neither skips nor repeats jobs.
    last = db.last_digest_at(conn)
    if args.hours is not None:
        since = now - timedelta(hours=args.hours)
    else:
        since = max(last, now - timedelta(hours=72)) if last else now - timedelta(hours=24)
    regions = select_jobs(conn, since, load_config(args.config))
    subject, html, text = render(regions, db.health(conn, now), now)
    if args.out:
        args.out.write_text(html)
    if args.dry_run:
        print(subject)
        return 0
    try:
        send_email(subject, html, text, os.environ)
    except SendError as e:
        print(f"digest not sent: {e}")
        return 1
    db.record_run(
        conn, workflow="digest", source="digest", started_at=now, finished_at=datetime.now(UTC),
        companies_polled=0, jobs_seen=0, jobs_new=0, jobs_closed=0, errors=0, error_samples=[],
    )  # fmt: skip
    print(f"digest sent: {subject}")
    return 0


def _looks_blocked(o: CompanyOutcome) -> bool:
    error = o.error or ""
    return o.status in BLOCKED_STATUSES or "invalid JSON" in error or "keeps blocking us" in error


def _ats_health(outcomes: list[CompanyOutcome]) -> tuple[set[str], set[str]]:
    """(ATSes that mostly blocked us this pass, ATSes that answered fine): same rule as the
    per-pass breaker in scraper.http."""
    by_ats: dict[str, list[CompanyOutcome]] = {}
    for o in outcomes:
        by_ats.setdefault(o.company.ats, []).append(o)
    blocked, healthy = set(), set()
    for ats, group in by_ats.items():
        bad = sum(_looks_blocked(o) for o in group)
        if bad >= BREAKER_TRIPS and bad * 2 >= len(group):
            blocked.add(ats)
        elif any(o.ok for o in group):
            healthy.add(ats)
    return blocked, healthy


def _print_slowest(outcomes: list[CompanyOutcome], n: int = 5) -> None:
    slowest = sorted(outcomes, key=lambda o: o.seconds, reverse=True)[:n]
    print(
        "slowest: "
        + ", ".join(f"{o.company.ats}/{o.company.slug} {o.seconds:.1f}s" for o in slowest)
    )


def _run_once(args: argparse.Namespace) -> int:
    started = datetime.now(UTC)
    if args.dry_run and args.company and args.ats:
        company = Company(id=0, name=args.company, ats=args.ats, slug=args.company)
        _print_outcomes(asyncio.run(_poll_all([company])))
        return 0

    conn = _connect()
    try:
        return _poll_and_write(conn, args, started)
    finally:
        conn.close()


def _poll_and_write(conn: psycopg.Connection, args: argparse.Namespace, started: datetime) -> int:
    ats = [args.ats] if args.ats else list(ADAPTERS)
    if args.sweep:
        companies = db.get_sweep_companies(conn, ats=ats, now=started, limit=args.limit)
    elif args.lane:
        companies = db.get_lane_companies(
            conn, lane=args.lane, ats=ats, now=started, limit=args.limit
        )
    else:
        companies = db.get_companies(
            conn, ats=ats, tier=args.tier, slug=args.company, limit=args.limit
        )
    for c in companies:
        if c.ats in STATEFUL_ATS:
            c.known_ids, c.checked_ids = db.load_known(conn, c)
    outcomes = asyncio.run(_poll_all(companies))
    if args.dry_run:
        _print_outcomes(outcomes)
        _print_slowest(outcomes)
        return 0

    new = closed = seen = 0
    errors: list[dict[str, Any]] = []
    # Most boards are unchanged on most polls: write them together (egress is per round trip).
    rest = outcomes
    if batch := [o for o in outcomes if db.batchable(o)]:
        try:
            stats = db.ingest_unchanged(conn, batch, datetime.now(UTC))
            closed, seen = stats.closed, stats.seen
            rest = [o for o in outcomes if not db.batchable(o)]
        except Exception as e:  # fall back to writing them one by one
            print(f"batched write failed ({type(e).__name__}): writing companies one by one")
    for o in rest:
        try:
            stats = db.ingest(conn, o, datetime.now(UTC))
        except Exception as e:  # one bad company must not stop the run
            errors.append({"company": o.company.slug, "error": f"ingest {type(e).__name__}: {e}"})
            continue
        new, closed, seen = new + stats.new, closed + stats.closed, seen + stats.seen
        if not o.ok:
            errors.append({"company": o.company.slug, "error": o.error})

    blocked, healthy = _ats_health(outcomes)
    db.record_ats_health(conn, blocked=blocked, healthy=healthy, now=datetime.now(UTC))
    for a in sorted(blocked):
        print(f"  ⏸ {a} is mostly blocking us: resting it (30 min, doubling while it lasts)")
    db.record_run(
        conn,
        workflow="scrape-sweep" if args.sweep else f"scrape-{args.lane or args.tier or 'manual'}",
        source="ats",
        started_at=started,
        finished_at=datetime.now(UTC),
        companies_polled=len(outcomes),
        jobs_seen=seen,
        jobs_new=new,
        jobs_closed=closed,
        errors=len(errors),
        error_samples=errors,
    )
    print(f"polled={len(outcomes)} seen={seen} new={new} closed={closed} errors={len(errors)}")
    try:
        if alerted := send_alerts(conn, os.environ, datetime.now(UTC)):
            print(f"🔔 priority alert sent for {alerted} job(s)")
    except psycopg.Error as e:  # alerts must never fail the scrape
        print(f"priority alerts skipped ({type(e).__name__})")
    slowest = sorted(outcomes, key=lambda o: o.seconds, reverse=True)[:5]
    print(
        "slowest: "
        + ", ".join(f"{o.company.ats}/{o.company.slug} {o.seconds:.1f}s" for o in slowest)
    )
    for e in errors[:10]:
        print(f"  ✗ {e['company']}: {e['error']}")
    # Fail the workflow only when everything failed (systemic problem, e.g. DB or network down).
    return 1 if outcomes and len(errors) == len(outcomes) else 0


def run_loop(
    once: Callable[[], int],
    loop_seconds: float,
    every_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run `once` every `every_seconds` until `loop_seconds` have passed.

    GitHub's cron fires every few hours on a quiet repo, so a workflow polls on its own clock
    instead. A cycle that crashes or exits with a message is reported and the loop carries on;
    the exit code is a failure only if every cycle failed.
    """
    deadline = clock() + loop_seconds
    results: list[int] = []
    while True:
        started = clock()
        try:
            results.append(once())
        except SystemExit as e:  # e.g. "could not connect to the database" (already sanitized)
            print(f"cycle failed: {e}")
            results.append(1)
        except Exception as e:
            print(f"cycle failed: {type(e).__name__}")
            results.append(1)
        next_start = started + every_seconds
        if next_start >= deadline:
            break
        sleep(max(0.0, next_start - clock()))
    return 0 if 0 in results else 1


def cmd_run(args: argparse.Namespace) -> int:
    if not args.loop_minutes:
        return _run_once(args)
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    # One connection for the whole loop: each new one costs ~4 KB of TLS handshake egress.
    held: list[psycopg.Connection] = []

    def once() -> int:
        if args.dry_run and args.company and args.ats:
            return _run_once(args)
        if held:
            try:
                held[0].execute("select 1")
            except psycopg.Error:  # dropped while idle between cycles: reconnect
                held.pop().close()
        if not held:
            held.append(_connect())
        try:
            return _poll_and_write(held[0], args, datetime.now(UTC))
        except psycopg.Error:
            held.pop().close()
            raise

    try:
        return run_loop(once, args.loop_minutes * 60, args.every_seconds)
    finally:
        for conn in held:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scraper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("migrate", help="apply supabase/migrations to DATABASE_URL")

    seed = sub.add_parser("seed", help="upsert companies from a seed file")
    seed.add_argument("path", nargs="?", type=Path, default=DEFAULT_SEED)
    seed.add_argument("--verify", action="store_true", help="only check each board responds")

    maint = sub.add_parser("maintenance", help="re-tier, prune, write STATS.md")
    maint.add_argument("--stats-path", type=Path, default=Path("STATS.md"))

    dig = sub.add_parser("digest", help="email the daily digest of new internships")
    dig.add_argument(
        "--hours", type=int, help="look back this many hours instead of since the last digest"
    )
    dig.add_argument("--config", type=Path, default=Path("digest.config.yml"))
    dig.add_argument("--dry-run", action="store_true", help="render only; send nothing")
    dig.add_argument("--out", type=Path, help="also write the HTML here")

    sub.add_parser("discover", help="add companies found in the Simplify lists")
    domains = sub.add_parser(
        "domains", help="look up websites (for logos) of companies without one"
    )
    domains.add_argument("--limit", type=int, default=2000)
    domains.add_argument(
        "--recheck", action="store_true", help="also retry companies an earlier lookup missed"
    )

    groups = sub.add_parser("groups", help="apply data/company_groups.yml to the companies")
    groups.add_argument("--file", type=Path, default=GROUPS_FILE)

    run = sub.add_parser("run", help="poll companies and write jobs")
    run.add_argument("--tier", choices=["hot", "warm", "cold"])
    run.add_argument("--lane", choices=db.LANES, help="poll one lane of the hot tier")
    run.add_argument("--company", help="only this slug")
    run.add_argument(
        "--sweep",
        action="store_true",
        help="poll warm/cold companies, aggregators and failing hot companies",
    )
    run.add_argument(
        "--loop-minutes", type=int, help="keep polling every --every-seconds for this long"
    )
    run.add_argument("--every-seconds", type=int, default=300)
    run.add_argument("--ats", choices=sorted(ADAPTERS))
    run.add_argument("--limit", type=int, default=2000)
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="print instead of writing; with --company and --ats needs no database",
    )

    args = parser.parse_args(argv)
    handlers = {
        "migrate": cmd_migrate,
        "seed": cmd_seed,
        "run": cmd_run,
        "discover": cmd_discover,
        "domains": cmd_domains,
        "groups": cmd_groups,
        "maintenance": cmd_maintenance,
        "digest": cmd_digest,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
