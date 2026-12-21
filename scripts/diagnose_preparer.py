"""Read-only aggregates on prepared rankings: never titles, artists or plays."""

import json
import os
import sys
from datetime import UTC, datetime

sys.path.insert(0, os.getcwd())

from sqlalchemy import func, select  # noqa: E402

from app.database import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    GlobalExclusion,
    Play,
    RankingChange,
    RankingCount,
    RankingExclusion,
    RankingState,
)
from app.services.prepared_rankings import _applied, _revision  # noqa: E402

with SessionLocal() as db:
    now = datetime.now(UTC).replace(tzinfo=None)
    generations = db.execute(
        select(RankingCount.period, RankingCount.generation, func.count()).group_by(
            RankingCount.period, RankingCount.generation
        )
    ).all()
    states = {s.period: s for s in db.scalars(select(RankingState))}
    blacklist_revision = _revision(set(db.scalars(select(GlobalExclusion.id))))
    report = {
        "periods": {
            period: {
                "age_seconds": round((now - state.calculated_at).total_seconds()),
                "has_journal_position": state.change_id is not None,
                "blacklist_current": state.exclusion_revision == blacklist_revision,
                "blacklist_recorded": _revision(_applied(db, period)) == state.exclusion_revision,
                "published_rows": sum(
                    n for p, g, n in generations if p == period and g == state.generation
                ),
            }
            for period, state in states.items()
        },
        "orphan_rows": sum(
            n for p, g, n in generations if p not in states or states[p].generation != g
        ),
        "journal_entries": db.scalar(select(func.count()).select_from(RankingChange)),
        "global_exclusions": db.scalar(select(func.count()).select_from(GlobalExclusion)),
        "recorded_exclusions": db.scalar(select(func.count()).select_from(RankingExclusion)),
        "plays_without_identity": db.scalar(select(Play.id).where(Play.track_id.is_(None)).limit(1))
        is not None,
        "pages": db.connection().exec_driver_sql("PRAGMA page_count").scalar(),
        "free_pages": db.connection().exec_driver_sql("PRAGMA freelist_count").scalar(),
    }
    db.rollback()
print(json.dumps(report, indent=1))
