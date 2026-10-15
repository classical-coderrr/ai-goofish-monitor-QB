"""003_processed_item_history 的固定 PostgreSQL DDL。"""

from __future__ import annotations

import hashlib

MIGRATION_ID = "003_processed_item_history"
MIGRATION_CHECKSUM = "ca28936f9fced064ab04215948b71f4333cb986e0b562c04b45e3304238b4ba8"

CREATE_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE public.processed_items (
        id uuid PRIMARY KEY,
        owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        item_id varchar(128) NOT NULL,
        first_processed_at timestamptz NOT NULL DEFAULT now(),
        last_processed_at timestamptz NOT NULL DEFAULT now(),
        reprocess_requested_at timestamptz,
        CONSTRAINT uq_processed_owner_item UNIQUE (owner_id, item_id)
    )""",
    "CREATE INDEX idx_processed_owner ON public.processed_items (owner_id)",
)

BACKFILL_STATEMENT = """
    INSERT INTO public.processed_items (id, owner_id, item_id, first_processed_at, last_processed_at)
    SELECT id, owner_id, item_id, COALESCE(crawled_at, now()), COALESCE(crawled_at, now())
    FROM public.monitoring_results
    WHERE owner_id IS NOT NULL AND item_id IS NOT NULL AND btrim(item_id) <> ''
    ON CONFLICT (owner_id, item_id) DO NOTHING
"""

V3_INDEXES = frozenset({"idx_processed_owner"})


def ddl_checksum() -> str:
    source = "\n-- next statement --\n".join((*CREATE_STATEMENTS, BACKFILL_STATEMENT))
    return hashlib.sha256(source.encode("utf-8")).hexdigest()
