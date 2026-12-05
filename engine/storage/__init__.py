"""
Storage subsystem for ChanakyaTrade alerting, trade lifecycle, and persistence.
"""

from engine.storage.alert_repository import (
    AlertRepository,
    get_auto_alerts_file,
    AUTO_ALERTS_FILE,
)
from engine.storage.atomic_json import (
    append_jsonl_record,
    atomic_read_json,
    atomic_write_json,
    atomic_write_text,
)
from engine.storage.learning_store import (
    LearningSQLiteStore,
    get_learning_sqlite_store,
)
from engine.storage.parquet_query import (
    bundle_key_for_symbol,
    query_historical_bars_columnar,
    query_parquet_with_duckdb,
    query_tick_partitions,
    resolve_generation_files,
    scan_parquet_files,
    symbol_filter_candidates,
)

__all__ = [
    "AlertRepository",
    "get_auto_alerts_file",
    "AUTO_ALERTS_FILE",
    "atomic_read_json",
    "atomic_write_json",
    "atomic_write_text",
    "append_jsonl_record",
    "LearningSQLiteStore",
    "get_learning_sqlite_store",
    "bundle_key_for_symbol",
    "symbol_filter_candidates",
    "resolve_generation_files",
    "scan_parquet_files",
    "query_tick_partitions",
    "query_historical_bars_columnar",
    "query_parquet_with_duckdb",
]
