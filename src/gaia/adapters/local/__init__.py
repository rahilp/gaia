"""Local adapters: SQLite state, local Spark over Parquet, simulated catalog. For tests and demos."""

from gaia.adapters.local.context import LocalContextCollector, LocalPublisher, LocalRuntime
from gaia.adapters.local.platform import LocalPlatform
from gaia.adapters.local.state import SQLiteStateStore

__all__ = ["LocalContextCollector", "LocalPlatform", "LocalPublisher", "LocalRuntime", "SQLiteStateStore"]
