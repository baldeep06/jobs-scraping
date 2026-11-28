from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from scraper.adapters.base import AGGREGATOR_ATS, BIGTECH_ATS, FAST_ATS
from scraper.dedupe import (
    CLOSE_AFTER_MISSES,
    REPOST_WINDOW,
    ClosurePlan,
    Decision,
    ExistingSource,
    FingerprintMatch,
    OpenJob,
    classify,
    plan_closures,
)
from scraper.models import Company, CompanyOutcome, EnrichedJob

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "supabase" / "migrations"
INACTIVE_AFTER_404S = 5
INACTIVE_AFTER = "24 hours"  # and the 404 streak must span at least this long


def connect(dsn: str) -> psycopg.Connection:
    # autocommit: every write goes through an explicit `with conn.transaction()` block.
    # prepare_threshold=None: Supabase's pooler doesn't support prepared statements.
    return psycopg.connect(dsn, autocommit=True, prepare_threshold=None, row_factory=dict_row)


def migrate(conn: psycopg.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    conn.execute(
        "create table if not exists schema_migrations "
        "(name text primary key, applied_at timestamptz not null default now())"
    )
    conn.execute("alter table schema_migrations enable row level security")
    applied = {r["name"] for r in conn.execute("select name from schema_migrations")}
    done = []
    for path in sorted(migrations_dir.glob("*.sql")):
        if path.name in applied:
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute("insert into schema_migrations (name) values (%s)", (path.name,))
        done.append(path.name)
    return done


def upsert_companies(conn: psycopg.Connection, seeds: list[dict[str, Any]]) -> int:
    """Insert/refresh seed companies. `disabled: true` switches a company off: inactive, not
    curated, its open jobs closed (removing the seed line alone would change nothing)."""
    with conn.transaction():
        for s in seeds:
            disabled = bool(s.get("disabled", False))
            hot = bool(s.get("hot", False)) and not disabled
            conn.execute(
                """insert into companies (name, ats, slug, domain, workday_host, workday_site,
                                          curated_hot, tier)
                   values (%(name)s, %(ats)s, %(slug)s, %(domain)s, %(workday_host)s,
                           %(workday_site)s, %(hot)s,
                           case when %(disabled)s then 'inactive'
                                when %(hot)s then 'hot' else 'warm' end)
                   on conflict (ats, slug) do update set
                     name = excluded.name,
                     -- a seed line without a website keeps the one the lookup found
                     domain = coalesce(excluded.domain, companies.domain),
                     has_logo = case when excluded.domain is distinct from companies.domain
                                      and excluded.domain is not null then null
                                     else companies.has_logo end,
                     logo_host = case when excluded.domain is distinct from companies.domain
                                       and excluded.domain is not null then null
                                      else companies.logo_host end,
                     workday_host = excluded.workday_host,
                     workday_site = excluded.workday_site,
                     curated_hot = excluded.curated_hot,
                     -- re-seeding a curated company reactivates it; disabling switches it off
                     tier = case when %(disabled)s then 'inactive'
                                 when excluded.curated_hot then 'hot'
                                 else companies.tier end,
                     consecutive_404s = case when excluded.curated_hot then 0
                                             else companies.consecutive_404s end,
                     first_404_at = case when excluded.curated_hot then null
                                         else companies.first_404_at end""",
                {
                    "name": s["name"],
                    "ats": s["ats"],
                    "slug": s["slug"],
                    "domain": s.get("domain"),
                    "workday_host": s.get("workday_host"),
                    "workday_site": s.get("workday_site"),
                    "hot": hot,
                    "disabled": disabled,
                },
            )
            if disabled:
                conn.execute(
                    """update jobs set status = 'closed', closed_at = now(), updated_at = now()
                       where status = 'open' and company_id in
                         (select id from companies where ats = %s and slug = %s)""",
                    (s["ats"], s["slug"]),
                )
    return len(seeds)


def get_companies(
    conn: psycopg.Connection,
    *,
    ats: list[str],
    tier: str | None = None,
    slug: str | None = None,
    limit: int = 1000,
) -> list[Company]:
    rows = conn.execute(
        """select id, name, ats, slug, job_ids_hash, jobs_hash, workday_host, workday_site
           from companies
           where ats = any(%(ats)s) and tier <> 'inactive'
             and (%(tier)s::text is null or tier = %(tier)s)
             and (%(slug)s::text is null or slug = %(slug)s)
           order by last_polled_at nulls first, id
           limit %(limit)s""",
        {"ats": ats, "tier": tier, "slug": slug, "limit": limit},
    ).fetchall()
    return [Company(**r) for r in rows]


@dataclass
class IngestStats:
    new: int = 0
    closed: int = 0
    seen: int = 0


def _job_fields(job: EnrichedJob) -> dict[str, Any]:
    pay, loc = job.pay, job.location
    return {
        "title": job.raw.title,
        "normalized_title": job.normalized_title,
        "category": job.category,
        "term": job.term,
        "duration_months": job.duration_months,
        "location_raw": job.raw.location_raw,
        "locations": Jsonb([x.model_dump() for x in loc.locations]),
        "country": loc.country,
        "work_mode": loc.work_mode,
        "location_unclear": loc.location_unclear,
        "pay_min": pay.min if pay else None,
        "pay_max": pay.max if pay else None,
        "pay_currency": pay.currency if pay else None,
        "pay_period": pay.period if pay else None,
        "pay_hourly_min": pay.hourly_min if pay else None,
        "pay_hourly_max": pay.hourly_max if pay else None,
        "pay_raw": pay.raw if pay else None,
        "visa_signals": job.visa_signals,
        "visa_status": job.visa_status,
        "flags": job.flags,
        "evidence": Jsonb(job.evidence),
        "fingerprint": job.fingerprint,
        "title_key": job.title_key,
        "desc_hash": job.desc_hash,
        "best_url": job.raw.url,
    }


# Must match the keys returned by _job_fields().
_FIELD_NAMES = [
    "title", "normalized_title", "category", "term", "duration_months", "location_raw",
    "locations", "country", "work_mode", "location_unclear", "pay_min", "pay_max",
    "pay_currency", "pay_period", "pay_hourly_min", "pay_hourly_max", "pay_raw",
    "visa_signals", "visa_status", "flags", "evidence", "fingerprint", "title_key", "desc_hash",
    "best_url",
]  # fmt: skip


def _insert_job(conn: psycopg.Connection, job: EnrichedJob, d: Decision, now: datetime) -> str:
    params = _job_fields(job) | {
        "company_id": job.company_id,
        "now": now,
        "posted": job.raw.source_posted_at,
        "freshness": d.freshness,
        "repost_of": d.repost_of,
        "repost_count": d.repost_count,
    }
    cols = ", ".join(_FIELD_NAMES)
    vals = ", ".join(f"%({c})s" for c in _FIELD_NAMES)
    row = conn.execute(
        f"""insert into jobs ({cols}, company_id, first_seen_at, last_seen_at, updated_at,
                              source_posted_at, freshness, repost_of, repost_count)
            values ({vals}, %(company_id)s, %(now)s, %(now)s, %(now)s,
                    %(posted)s, %(freshness)s, %(repost_of)s, %(repost_count)s)
            returning id""",
        params,
    ).fetchone()
    return str(row["id"])


def _update_job(
    conn: psycopg.Connection, job_id: str, job: EnrichedJob, d: Decision, now: datetime
) -> None:
    sets = ", ".join(f"{c} = %({c})s" for c in _FIELD_NAMES)
    conn.execute(
        f"""update jobs set {sets},
               last_seen_at = %(now)s, updated_at = %(now)s, miss_count = 0,
               source_posted_at = coalesce(%(posted)s, source_posted_at),
               freshness = coalesce(%(freshness)s, freshness),
               status = case when %(reopen)s then 'open' else status end,
               closed_at = case when %(reopen)s then null else closed_at end
            where id = %(id)s""",
        _job_fields(job)
        | {
            "now": now,
            "posted": job.raw.source_posted_at,
            "id": job_id,
            "freshness": d.freshness,
            "reopen": d.action == "reopen",
        },
    )


def _upsert_source(
    conn: psycopg.Connection, job_id: str, company_id: int, job: EnrichedJob, now: datetime
) -> None:
    raw = job.raw
    conn.execute(
        """insert into job_sources (job_id, company_id, source, source_job_id, url,
                                    source_posted_at, first_seen_at, last_seen_at)
           values (%(job)s, %(cid)s, %(src)s, %(sid)s, %(url)s, %(posted)s, %(now)s, %(now)s)
           on conflict (source, source_job_id) do update set
             last_seen_at = excluded.last_seen_at, url = excluded.url,
             source_posted_at = coalesce(excluded.source_posted_at, job_sources.source_posted_at)""",
        {
            "job": job_id,
            "cid": company_id,
            "src": raw.source,
            "sid": raw.source_job_id,
            "url": raw.url,
            "posted": raw.source_posted_at,
            "now": now,
        },
    )


def _find_match(
    conn: psycopg.Connection, company_id: int, job: EnrichedJob, seen: list[str], now: datetime
) -> FingerprintMatch | None:
    """The stored job this posting most likely duplicates or reposts.

    An exact fingerprint (title + locations) matches open or closed jobs. A fuzzy match needs
    the same title words (title_key) *and* either the same description body or an overlapping
    location, in a compatible country; either signal alone is too generic (many teams share a
    title, many roles share a template). It may hit a closed job, or an open one whose every
    source id is missing from this poll (the old posting is on its way out and the new id
    continues it). Two open postings that are both still listed are different openings.
    """
    keys = [loc.key() for loc in job.location.locations]
    row = conn.execute(
        """select id, status, last_seen_at, repost_count, term from jobs
           where company_id = %(cid)s and (
             fingerprint = %(fp)s
             or (
               %(tk)s::text is not null and title_key = %(tk)s
               and (country = %(country)s or 'BOTH' in (country, %(country)s)
                    or 'UNKNOWN' in (country, %(country)s))
               and (status = 'closed'
                    or (status = 'open' and not exists (
                          select 1 from job_sources js
                          where js.job_id = jobs.id and js.source_job_id = any(%(seen)s))))
               and ((%(dh)s::text is not null and desc_hash = %(dh)s)
                    or exists (select 1 from jsonb_array_elements(jobs.locations) l
                               where lower(coalesce(l->>'city', '')) || '|'
                                     || coalesce(l->>'region', '') || '|' || (l->>'country')
                                     = any(%(keys)s))
                    or (jsonb_array_length(jobs.locations) = 0 and %(nokeys)s))))
           order by (fingerprint = %(fp)s and status = 'open') desc,
                    (last_seen_at >= %(cutoff)s) desc,
                    (term is not distinct from %(term)s) desc,
                    (fingerprint = %(fp)s) desc,
                    last_seen_at desc
           limit 1""",
        {
            "cid": company_id,
            "fp": job.fingerprint,
            "country": job.location.country,
            "dh": job.desc_hash,
            "tk": job.title_key,
            "term": job.term,
            "seen": seen,
            "keys": keys,
            "nokeys": not keys,
            "cutoff": now - REPOST_WINDOW,
        },
    ).fetchone()
    if not row:
        return None
    return FingerprintMatch(
        str(row["id"]), row["status"], row["last_seen_at"], row["repost_count"], row["term"]
    )


def _ingest_job(
    conn: psycopg.Connection,
    company: Company,
    job: EnrichedJob,
    now: datetime,
    baseline: bool = False,
    seen: list[str] | None = None,
) -> bool:
    """Returns True if a new jobs row was created."""
    raw = job.raw
    row = conn.execute(
        """select js.job_id, j.status, j.first_seen_at, js.source_posted_at
           from job_sources js join jobs j on j.id = js.job_id
           where js.source = %s and js.source_job_id = %s""",
        (raw.source, raw.source_job_id),
    ).fetchone()
    existing = None
    if row:
        existing = ExistingSource(
            str(row["job_id"]), row["status"], row["first_seen_at"], row["source_posted_at"]
        )
    match = None
    if existing is None:
        match = _find_match(conn, company.id, job, seen or [], now)

    d = classify(
        existing, raw.source_posted_at, match, now, incoming_term=job.term, baseline=baseline
    )
    if d.action == "insert":
        job_id = _insert_job(conn, job, d, now)
        _upsert_source(conn, job_id, company.id, job, now)
        return True
    if d.action == "attach":
        conn.execute(
            "update jobs set last_seen_at = %s, miss_count = 0 where id = %s", (now, d.job_id)
        )
        _upsert_source(conn, d.job_id, company.id, job, now)
        return False
    _update_job(conn, d.job_id, job, d, now)
    _upsert_source(conn, d.job_id, company.id, job, now)
    return False


def _open_jobs(conn: psycopg.Connection, company_id: int, source: str) -> list[OpenJob]:
    rows = conn.execute(
        """select j.id, j.miss_count, array_agg(js.source_job_id) as ids
           from jobs j join job_sources js on js.job_id = j.id
           where j.status = 'open' and js.company_id = %s and js.source = %s
           group by j.id, j.miss_count""",
        (company_id, source),
    ).fetchall()
    return [OpenJob(str(r["id"]), r["miss_count"], frozenset(r["ids"])) for r in rows]


def _apply_closures(conn: psycopg.Connection, plan: ClosurePlan, now: datetime) -> None:
    if plan.reset:
        conn.execute("update jobs set miss_count = 0 where id = any(%s::uuid[])", (plan.reset,))
    if plan.increment:
        conn.execute(
            "update jobs set miss_count = miss_count + 1 where id = any(%s::uuid[])",
            (plan.increment,),
        )
    if plan.close:
        conn.execute(
            """update jobs set status = 'closed', closed_at = %s, miss_count = miss_count + 1,
                               updated_at = %s
               where id = any(%s::uuid[])""",
            (now, now, plan.close),
        )


def _touch_seen(
    conn: psycopg.Connection, company_id: int, source: str, seen: list[str], now: datetime
) -> None:
    params = {"now": now, "cid": company_id, "src": source, "seen": seen}
    conn.execute(
        """update jobs set last_seen_at = %(now)s, miss_count = 0
           where status = 'open' and id in (
             select job_id from job_sources
             where company_id = %(cid)s and source = %(src)s and source_job_id = any(%(seen)s))""",
        params,
    )
    conn.execute(
        """update job_sources set last_seen_at = %(now)s
           where company_id = %(cid)s and source = %(src)s and source_job_id = any(%(seen)s)""",
        params,
    )


# last_seen_at only feeds the 120-day repost window, so an unchanged board refreshes it at most
# this often instead of rewriting every open job on every poll (that write traffic is what used
# up the free plan's egress quota).
SEEN_REFRESH = timedelta(hours=6)


def batchable(outcome: CompanyOutcome) -> bool:
    """A board whose internships are unchanged, with nothing else to record: ingest_unchanged
    can write it."""
    return (
        outcome.ok
        and (outcome.unchanged or outcome.interns_unchanged)
        and not (outcome.pending_ids or outcome.rejected_ids or outcome.forgotten_ids)
    )


def ingest_unchanged(
    conn: psycopg.Connection, outcomes: list[CompanyOutcome], now: datetime
) -> IngestStats:
    """Write many unchanged boards (see batchable) in three statements, not ~8 per company.

    Same effect as ingest() for each: seen jobs stay open (miss_count reset), jobs missing from
    the board count a miss and close at CLOSE_AFTER_MISSES, the company's poll is recorded.
    """
    stats = IngestStats(seen=sum(len(o.seen_ids) for o in outcomes))
    if not outcomes:
        return stats
    seen = [(o.company.id, o.company.ats, sid) for o in outcomes for sid in sorted(o.seen_ids)]
    # Same rule as ingest(): an empty or invalid/truncated board counts no misses.
    judged = [
        o
        for o in outcomes
        if (o.seen_ids or o.confirmed_empty) and not o.invalid and not o.truncated
    ]
    params = {
        "now": now,
        "stale": now - SEEN_REFRESH,
        "s_cid": [s[0] for s in seen],
        "s_src": [s[1] for s in seen],
        "s_sid": [s[2] for s in seen],
        "c_cid": [o.company.id for o in judged],
        "c_src": [o.company.ats for o in judged],
        "cids": [o.company.id for o in outcomes],
        "hashes": [o.ids_hash for o in outcomes],
        "interns": [bool(o.jobs) for o in outcomes],
        "close_after": CLOSE_AFTER_MISSES,
    }
    seen_cte = """s(cid, src, sid) as (
        select * from unnest(%(s_cid)s::bigint[], %(s_src)s::text[], %(s_sid)s::text[]))"""
    with conn.transaction():
        conn.execute(
            f"""with {seen_cte},
               touched as (
                 update job_sources js set last_seen_at = %(now)s from s
                 where js.company_id = s.cid and js.source = s.src and js.source_job_id = s.sid
                   and js.last_seen_at < %(stale)s)
               update jobs j set last_seen_at = %(now)s, miss_count = 0
               from job_sources js join s on js.company_id = s.cid and js.source = s.src
                                         and js.source_job_id = s.sid
               where j.id = js.job_id and j.status = 'open'
                 and (j.last_seen_at < %(stale)s or j.miss_count <> 0)""",
            params,
        )
        if judged:
            row = conn.execute(
                f"""with {seen_cte},
                   c(cid, src) as (select * from unnest(%(c_cid)s::bigint[], %(c_src)s::text[])),
                   missing as (
                     select js.job_id from job_sources js
                     join c on js.company_id = c.cid and js.source = c.src
                     left join s on s.cid = js.company_id and s.src = js.source
                                and s.sid = js.source_job_id
                     group by js.job_id, js.company_id
                     having bool_and(s.sid is null)),
                   hit as (
                     update jobs j set
                       miss_count = j.miss_count + 1,
                       status = case when j.miss_count + 1 >= %(close_after)s then 'closed'
                                     else j.status end,
                       closed_at = case when j.miss_count + 1 >= %(close_after)s then %(now)s
                                        else j.closed_at end,
                       updated_at = case when j.miss_count + 1 >= %(close_after)s then %(now)s
                                         else j.updated_at end
                     where j.status = 'open' and j.id in (select job_id from missing)
                     returning j.status)
                   select count(*) filter (where status = 'closed') as closed from hit""",
                params,
            ).fetchone()
            stats.closed = row["closed"]
        conn.execute(
            """update companies co set last_polled_at = %(now)s, last_success_at = %(now)s,
                 fail_count = 0, consecutive_404s = 0, first_404_at = null,
                 job_ids_hash = coalesce(o.hash, co.job_ids_hash),
                 last_intern_seen_at = case when o.interns then %(now)s
                                            else co.last_intern_seen_at end,
                 tier = case when o.interns and co.tier in ('warm', 'cold') then 'hot'
                             else co.tier end
               from (select u.cid, u.hash,
                            u.interns or exists (select 1 from jobs where company_id = u.cid
                                                                    and status = 'open') as interns
                     from unnest(%(cids)s::bigint[], %(hashes)s::text[], %(interns)s::bool[])
                          u(cid, hash, interns)) o
               where co.id = o.cid""",
            params,
        )
    return stats


def ingest(conn: psycopg.Connection, outcome: CompanyOutcome, now: datetime) -> IngestStats:
    """Write one company's poll result in a single transaction."""
    company = outcome.company
    if batchable(outcome):
        return ingest_unchanged(conn, [outcome], now)
    with conn.transaction():
        if not outcome.ok:
            is_404 = outcome.status == 404
            row = conn.execute(
                """update companies set last_polled_at = %(now)s, fail_count = fail_count + 1,
                     consecutive_404s = case when %(is_404)s then consecutive_404s + 1 else 0 end,
                     first_404_at = case when %(is_404)s then coalesce(first_404_at, %(now)s)
                                         end,
                     tier = case when %(is_404)s and consecutive_404s + 1 >= %(limit)s
                                      and %(now)s - coalesce(first_404_at, %(now)s)
                                          >= %(window)s::interval
                                 then 'inactive' else tier end
                   where id = %(id)s
                   returning tier""",
                {
                    "now": now,
                    "is_404": is_404,
                    "limit": INACTIVE_AFTER_404S,
                    "window": INACTIVE_AFTER,
                    "id": company.id,
                },
            ).fetchone()
            stats = IngestStats()
            if row and row["tier"] == "inactive":
                # The board is gone: its jobs will never be polled again, so close them.
                closed = conn.execute(
                    """update jobs set status = 'closed', closed_at = %s, updated_at = %s
                       where company_id = %s and status = 'open'""",
                    (now, now, company.id),
                )
                stats.closed = closed.rowcount
            return stats

        source = company.ats
        stats = IngestStats(seen=len(outcome.seen_ids))
        if outcome.unchanged:
            _touch_seen(conn, company.id, source, sorted(outcome.seen_ids), now)
        else:
            baseline = bool(
                conn.execute(
                    "select last_success_at is null as b from companies where id = %s",
                    (company.id,),
                ).fetchone()["b"]
            )
            seen = sorted(outcome.seen_ids)
            stats.new = sum(
                _ingest_job(conn, company, job, now, baseline, seen) for job in outcome.jobs
            )

        if outcome.rejected_ids:
            conn.execute(
                """insert into checked_postings (source, source_job_id)
                   select %s, unnest(%s::text[]) on conflict do nothing""",
                (source, sorted(outcome.rejected_ids)),
            )
        if outcome.forgotten_ids:
            conn.execute(
                "delete from checked_postings where source = %s and source_job_id = any(%s)",
                (source, sorted(outcome.forgotten_ids)),
            )
        # An empty board or records that failed validation look like an upstream glitch or an
        # API change, not like every job being taken down: count no misses for this poll.
        if (
            (outcome.seen_ids or outcome.confirmed_empty)
            and not outcome.invalid
            and not outcome.truncated
        ):
            enriched = (
                None
                if outcome.unchanged
                else {j.raw.source_job_id for j in outcome.jobs} | outcome.pending_ids
            )
            if outcome.pending_ids:
                _touch_seen(conn, company.id, source, sorted(outcome.pending_ids), now)
            plan = plan_closures(_open_jobs(conn, company.id, source), outcome.seen_ids, enriched)
            _apply_closures(conn, plan, now)
            stats.closed = len(plan.close)

        # "Has internships" is about what is open now, not only what changed in this poll.
        has_open = conn.execute(
            "select exists (select 1 from jobs where company_id = %s and status = 'open') as e",
            (company.id,),
        ).fetchone()["e"]
        conn.execute(
            """update companies set last_polled_at = %(now)s, last_success_at = %(now)s,
                 fail_count = 0, consecutive_404s = 0, first_404_at = null,
                 job_ids_hash = %(hash)s,
                 jobs_hash = case when %(unchanged)s then jobs_hash else %(jobs_hash)s end,
                 last_intern_seen_at = case when %(interns)s then %(now)s
                                            else last_intern_seen_at end,
                 tier = case when %(interns)s and tier in ('warm', 'cold') then 'hot'
                             else tier end
               where id = %(id)s""",
            {
                "now": now,
                "hash": outcome.ids_hash,
                "jobs_hash": outcome.jobs_hash,
                "unchanged": outcome.unchanged,
                "interns": bool(outcome.jobs) or has_open,
                "id": company.id,
            },
        )
    return stats


def record_run(
    conn: psycopg.Connection,
    *,
    workflow: str,
    source: str,
    started_at: datetime,
    finished_at: datetime,
    companies_polled: int,
    jobs_seen: int,
    jobs_new: int,
    jobs_closed: int,
    errors: int,
    error_samples: list[dict[str, Any]],
) -> None:
    conn.execute(
        """insert into scrape_runs (workflow, source, started_at, finished_at, companies_polled,
                                    jobs_seen, jobs_new, jobs_closed, errors, error_samples)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            workflow,
            source,
            started_at,
            finished_at,
            companies_polled,
            jobs_seen,
            jobs_new,
            jobs_closed,
            errors,
            Jsonb(error_samples[:20]),
        ),  # fmt: skip
    )


def discover_companies(conn: psycopg.Connection, seeds: list[dict[str, Any]]) -> int:
    """Insert boards we don't know yet as warm companies. Never touches existing rows."""
    added = 0
    with conn.transaction():
        for s in seeds:
            cur = conn.execute(
                """insert into companies (name, ats, slug, workday_host, workday_site,
                                          tier, discovered_from)
                   values (%(name)s, %(ats)s, %(slug)s, %(workday_host)s, %(workday_site)s,
                           'warm', 'simplify')
                   on conflict (ats, slug) do nothing""",
                {
                    "name": s["name"],
                    "ats": s["ats"],
                    "slug": s["slug"],
                    "workday_host": s.get("workday_host"),
                    "workday_site": s.get("workday_site"),
                },
            )
            added += cur.rowcount
    return added


def get_state_sha(conn: psycopg.Connection, source: str) -> str | None:
    row = conn.execute(
        "select last_commit_sha from source_state where source = %s", (source,)
    ).fetchone()
    return row["last_commit_sha"] if row else None


def set_state_sha(conn: psycopg.Connection, source: str, sha: str) -> None:
    conn.execute(
        """insert into source_state (source, last_commit_sha) values (%s, %s)
           on conflict (source) do update set last_commit_sha = excluded.last_commit_sha""",
        (source, sha),
    )


HOT_WINDOW = "30 days"
COLD_AFTER = "90 days"
COLD_REPOLL = "6 hours"


def retier(conn: psycopg.Connection, now: datetime) -> None:
    """hot = curated or an intern posting in the last 30 days; cold = none in 90; else warm."""
    conn.execute(
        """update companies set tier = case
             when curated_hot or last_intern_seen_at >= %(now)s - %(hot)s::interval then 'hot'
             when coalesce(last_intern_seen_at, created_at) < %(now)s - %(cold)s::interval
               then 'cold'
             else 'warm' end
           where tier <> 'inactive'""",
        {"now": now, "hot": HOT_WINDOW, "cold": COLD_AFTER},
    )


LANES = ("express", "fast", "heavy")
FAILING_AFTER = 3  # failures in a row before a company drops to the sweep until it recovers

_LANE_WHERE = {
    # curated companies every minute (except big-tech sites)
    "express": "curated_hot and ats <> all(%(bigtech)s)",
    # other hot companies on one-request boards every 2 minutes
    "fast": "not curated_hot and ats = any(%(fast)s)",
    # everything else that is hot every 5 minutes
    "heavy": "(not curated_hot and ats <> all(%(fast)s)) or (curated_hot and ats = any(%(bigtech)s))",
}


# Workday has blocked GitHub's runners before: each tenant at most every 15 minutes, which also
# spreads the tenants evenly over the 5-minute heavy passes.
WORKDAY_MIN_INTERVAL = "15 minutes"
COOLDOWN_FIRST = 1800  # seconds an ATS rests the first time it mostly blocks us
COOLDOWN_MAX = 6 * 3600  # doubling each time it keeps blocking, up to this


def ats_cooldowns(conn: psycopg.Connection, now: datetime) -> set[str]:
    """ATSes resting after blocking us (see record_ats_health)."""
    return {
        r["source"].removeprefix("ats:")
        for r in conn.execute(
            "select source from source_state where source like 'ats:%%' and cooldown_until > %s",
            (now,),
        )
    }


def record_ats_health(
    conn: psycopg.Connection, *, blocked: set[str], healthy: set[str], now: datetime
) -> None:
    """Rest a blocking ATS (30 min, then doubling up to 6 h); reset one that answered fine."""
    for ats in sorted(blocked):
        conn.execute(
            """insert into source_state (source, backoff_seconds, cooldown_until)
               values (%(src)s, %(first)s, %(now)s + make_interval(secs => %(first)s))
               on conflict (source) do update set
                 backoff_seconds = least(greatest(source_state.backoff_seconds * 2, %(first)s),
                                         %(max)s),
                 cooldown_until = %(now)s + make_interval(
                   secs => least(greatest(source_state.backoff_seconds * 2, %(first)s), %(max)s))""",
            {"src": f"ats:{ats}", "first": COOLDOWN_FIRST, "max": COOLDOWN_MAX, "now": now},
        )
    if healthy:
        conn.execute(
            """update source_state set backoff_seconds = 0, cooldown_until = null
               where source = any(%s)""",
            ([f"ats:{a}" for a in sorted(healthy)],),
        )


def get_lane_companies(
    conn: psycopg.Connection, *, lane: str, ats: list[str], now: datetime, limit: int = 2000
) -> list[Company]:
    rows = conn.execute(
        f"""select id, name, ats, slug, job_ids_hash, jobs_hash, workday_host, workday_site
            from companies
            where ats = any(%(ats)s) and tier = 'hot' and fail_count < %(failing)s
              and ats <> all(%(aggregators)s) and ats <> all(%(cooling)s)
              and (ats <> 'workday' or last_polled_at is null
                   or last_polled_at <= %(now)s - %(workday_every)s::interval)
              and ({_LANE_WHERE[lane]})
            order by last_polled_at nulls first, id
            limit %(limit)s""",
        {
            "ats": ats,
            "now": now,
            "workday_every": WORKDAY_MIN_INTERVAL,
            "cooling": sorted(ats_cooldowns(conn, now)),
            "failing": FAILING_AFTER,
            "aggregators": sorted(AGGREGATOR_ATS),
            "bigtech": sorted(BIGTECH_ATS),
            "fast": sorted(FAST_ATS),
            "limit": limit,
        },
    ).fetchall()
    return [Company(**r) for r in rows]


def get_sweep_companies(
    conn: psycopg.Connection, *, ats: list[str], now: datetime, limit: int = 500
) -> list[Company]:
    """Warm companies, cold ones due a re-poll, and the hot ones no lane takes: aggregators and
    companies that keep failing (they return to their lane once a poll succeeds)."""
    rows = conn.execute(
        """select id, name, ats, slug, job_ids_hash, jobs_hash, workday_host, workday_site
           from companies
           where ats = any(%(ats)s) and ats <> all(%(cooling)s)
             and (tier = 'warm'
                  or (tier = 'cold' and (last_polled_at is null
                                         or last_polled_at < %(now)s - %(repoll)s::interval))
                  or (tier = 'hot' and (ats = any(%(aggregators)s)
                                        or fail_count >= %(failing)s)))
           order by last_polled_at nulls first, id
           limit %(limit)s""",
        {
            "ats": ats,
            "now": now,
            "cooling": sorted(ats_cooldowns(conn, now)),
            "repoll": COLD_REPOLL,
            "aggregators": sorted(AGGREGATOR_ATS),
            "failing": FAILING_AFTER,
            "limit": limit,
        },
    ).fetchall()
    return [Company(**r) for r in rows]


RUN_RETENTION = "30 days"


def prune(conn: psycopg.Connection, now: datetime) -> int:
    cur = conn.execute(
        "delete from scrape_runs where finished_at < %s - %s::interval", (now, RUN_RETENTION)
    )
    return cur.rowcount


def _counts(conn: psycopg.Connection, sql: str) -> dict[str, int]:
    return {r["k"]: r["n"] for r in conn.execute(sql).fetchall()}


def stats(conn: psycopg.Connection, now: datetime) -> dict[str, Any]:
    last = conn.execute(
        "select workflow, finished_at from scrape_runs order by finished_at desc limit 1"
    ).fetchone()
    return {
        "companies_by_tier": _counts(
            conn, "select tier as k, count(*) as n from companies group by 1 order by 1"
        ),
        "companies_by_ats": _counts(
            conn, "select ats as k, count(*) as n from companies group by 1 order by 1"
        ),
        "open_jobs_by_country": _counts(
            conn,
            "select country as k, count(*) as n from jobs where status = 'open' "
            "group by 1 order by 1",
        ),
        "last_run": last,
    }


# Minutes without a successful run => degraded (same as web/lib/health.ts).
HEALTH_WINDOWS = {"scrape-express": 10, "scrape-fast": 15, "scrape-heavy": 30, "scrape-sweep": 120}


def health(conn: psycopg.Connection, now: datetime) -> list[dict[str, Any]]:
    rows = {
        r["workflow"]: r
        for r in conn.execute(
            """select distinct on (workflow) workflow, finished_at, errors from scrape_runs
               where workflow = any(%s)
                 and not (companies_polled > 0 and errors >= companies_polled)  -- all failed
               order by workflow, finished_at desc""",
            (list(HEALTH_WINDOWS),),
        )
    }
    out = []
    for workflow, window in HEALTH_WINDOWS.items():
        row = rows.get(workflow)
        last = row["finished_at"] if row else None
        stale = last is None or (now - last).total_seconds() > window * 60
        out.append(
            {
                "workflow": workflow,
                "last_finished_at": last,
                "window_minutes": window,
                "degraded": stale,
                "errors": row["errors"] if row else 0,
            }
        )
    return out


def last_digest_at(conn: psycopg.Connection) -> datetime | None:
    row = conn.execute(
        "select max(finished_at) as t from scrape_runs where workflow = 'digest'"
    ).fetchone()
    return row["t"] if row else None


def load_known(conn: psycopg.Connection, company: Company) -> tuple[set[str], set[str]]:
    """For sites that need one request per posting: (ids of our open internships, ids of
    pages we already opened and rejected). Both let the adapter skip re-reading them."""
    open_ids = {
        r["source_job_id"]
        for r in conn.execute(
            """select js.source_job_id from job_sources js join jobs j on j.id = js.job_id
               where js.company_id = %s and js.source = %s and j.status = 'open'""",
            (company.id, company.ats),
        )
    }
    checked = {
        r["source_job_id"]
        for r in conn.execute(
            "select source_job_id from checked_postings where source = %s", (company.ats,)
        )
    }
    return open_ids, checked
