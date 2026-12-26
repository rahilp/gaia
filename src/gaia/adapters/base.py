"""Adapter protocols. Shared logic talks only to these; each platform implements them.

The contract test suite in ``tests/contract`` runs against every implementation.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from gaia.domain.assets import AssetRef, Lineage, Scope, TableSchema
from gaia.domain.connect import IngestRef
from gaia.domain.governance import Control, Grant, TableState
from gaia.domain.pipelines import (
    DeployedRef,
    PipelineEvent,
    PipelineSpec,
    UpdateStatus,
    ValidationResult,
)

Row = dict[str, Any]


@dataclass(frozen=True)
class ById:
    """A value for ``StateStore.update`` that differs per row: ``values`` by what ``column`` holds. The update's
    ``where`` must keep to rows whose ``column`` is one of them."""

    column: str
    values: Mapping[str, Any]


NTH = "_gaia_nth"  # numbers the rows of one group while ``select_window`` picks the newest


def without_nth(rows: Sequence[Row]) -> list[Row]:
    return [{k: v for k, v in r.items() if k != NTH} for r in rows]


@runtime_checkable
class StateStore(Protocol):
    """GAIA's own tables. ``where`` maps column -> value; a list or tuple value means IN."""

    dialect: str

    def execute_script(self, sql: str) -> None: ...

    def insert(self, table: str, rows: Sequence[Row]) -> None: ...

    def insert_if_absent(self, table: str, row: Row, key: Sequence[str]) -> bool:
        """Insert ``row`` unless a row with its ``key`` values is there already, as one statement: of two
        writers at the same moment, one row goes in (D-242). True when this call's row is the one there. (A
        row that is the same in every column can't be told from it, and counts.)"""
        ...

    def insert_absent(self, table: str, rows: Sequence[Row], key: Sequence[str]) -> list[bool]:
        """``insert_if_absent`` for many rows with different keys, in one statement per batch: for each row, in
        order, whether it is the one there. On a SQL warehouse a statement takes about a second (D-246)."""
        ...

    def select(
        self,
        table: str,
        where: Row | None = None,
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[Row]: ...

    def update(self, table: str, values: Row, where: Row) -> int:
        """Rows changed, or -1 when the platform can't say. A value may be ``ById``."""
        ...

    def delete(self, table: str, where: Row) -> int: ...

    def create_or_replace_view(self, name: str, select_sql: str) -> None: ...

    def table_exists(self, name: str) -> bool: ...

    def qualified(self, name: str) -> str:
        """The SQL name of a GAIA table (``catalog.schema.table`` on Databricks)."""
        ...


@dataclass(frozen=True)
class WriteResult:
    """What a mapping write did (D-130): row counts and the table version, where the engine knows them."""

    mode: str
    created: bool | None = None
    rows_written: int | None = None
    rows_inserted: int | None = None
    rows_updated: int | None = None
    rows_deleted: int | None = None
    rows_after: int | None = None
    version_before: int | None = None
    version_after: int | None = None
    operation: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass(frozen=True)
class PlatformChange:
    """One change to a platform object, from its history (D-137)."""

    actor: str | None
    at: str | None
    kind: str  # comment | tag | metric_view | other
    source: str  # local_audit | delta_history:column | delta_history:table | uc_audit:table
    scope: str = "table"  # column | table


@runtime_checkable
class Engine(Protocol):
    """Runs read-only Spark SQL against customer data (profiling, dry runs, validation)."""

    def sql(self, query: str) -> list[Row]: ...

    def table_name(self, asset: AssetRef) -> str:
        """SQL identifier to use for ``asset`` inside generated queries."""
        ...

    def table_exists(self, asset: AssetRef) -> bool: ...

    def write_target(
        self,
        target: AssetRef,
        select_sql: str,
        mode: str,
        keys: list[str],
        *,
        columns: list[str] | None = None,
        create_columns: list[str] | None = None,
        batch: str | None = None,
    ) -> WriteResult | None:
        """Create or update a mapping target from ``select_sql`` (``mode``: view, table, merge on ``keys``, or
        append). ``columns`` names the columns written, so an existing table may have more; ``create_columns``
        are column definitions for a table that must be created before it's loaded (an identity column).
        ``batch`` names an append, so that ``load_finished`` finds it again.

        GAIA writes customer data only here, for an approved mapping artifact (spec 10.4), and in
        ``write_view``, for approved corrections.
        """
        ...

    def load_started(self, target: AssetRef) -> Row:
        """What to keep about an existing table before an append, for ``load_finished``."""
        ...

    def load_finished(self, target: AssetRef, batch: str, started: Row) -> bool:
        """Whether the append ``batch`` is in the table, though Gaia never recorded how it ended. ``started``: what
        ``load_started`` said before it, with ``exists`` (the table was there) and ``at`` (when it began)."""
        ...

    def write_view(self, target: AssetRef, select_sql: str, *, comment: str = "") -> bool:
        """Create the view ``target``, or change what it selects and keep who may read it. True when it was
        created. Used for the corrected copy of a table (D-209); the caller checks the name is GAIA's to use."""
        ...


@dataclass(frozen=True)
class QueryRecord:
    statement_text: str
    executed_by: str | None = None
    start_time: str | None = None


@runtime_checkable
class ContextCollector(Protocol):
    def list_assets(self, scope: Scope) -> list[AssetRef]: ...

    def describe(self, asset: AssetRef) -> TableSchema: ...

    def lineage(self, asset: AssetRef, hops: int = 1) -> Lineage: ...

    def query_history(self, asset: AssetRef, days: int) -> list[QueryRecord]:
        """Raw statements that reference ``asset``. Parsing into usage is shared code."""
        ...

    def neighbors(self, asset: AssetRef) -> list[AssetRef]: ...

    def primary_key(self, asset: AssetRef) -> list[str]:
        """Columns of the table's (informational) primary key, in key order; empty if it has none."""
        ...

    def foreign_keys(self, asset: AssetRef) -> list[tuple[str, list[str], str, list[str]]]:
        """The table's declared foreign keys: (constraint name, columns, referenced table, its columns)."""
        ...


@runtime_checkable
class Publisher(Protocol):
    """Writes approved items into the platform catalog and reads them back for drift."""

    def set_column_comment(self, asset: AssetRef, column: str, text: str) -> None: ...

    def get_column_comment(self, asset: AssetRef, column: str) -> str | None: ...

    def set_column_comments(self, asset: AssetRef, texts: dict[str, str]) -> dict[str, Exception]:
        """Several columns of one table together; the ones that failed and why."""
        ...

    def get_column_comments(self, asset: AssetRef) -> dict[str, str]:
        """Lower-case column name -> its comment, for the columns that have one."""
        ...

    def set_table_comment(self, asset: AssetRef, text: str) -> None: ...

    def get_table_comment(self, asset: AssetRef) -> str | None: ...

    def set_column_tags(self, asset: AssetRef, column: str, tags: dict[str, str]) -> None: ...

    def unset_column_tags(self, asset: AssetRef, column: str, tags: list[str]) -> None: ...

    def get_column_tags(self, asset: AssetRef, column: str) -> dict[str, str]: ...

    # Primary and foreign keys (D-166): informational constraints, never RELY
    def get_primary_key(self, asset: AssetRef) -> tuple[str | None, list[str]]:
        """(constraint name, columns), or (None, []). Raises when the catalog can't be read."""
        ...

    def nullable_columns(self, asset: AssetRef, columns: list[str]) -> list[str]: ...

    def set_not_null(self, asset: AssetRef, column: str, on: bool) -> None: ...

    def add_primary_key(self, asset: AssetRef, name: str, columns: list[str]) -> None: ...

    def add_foreign_key(
        self, asset: AssetRef, name: str, columns: list[str], ref: AssetRef, ref_columns: list[str]
    ) -> None: ...

    def drop_constraint(self, asset: AssetRef, name: str) -> None:
        """``DROP CONSTRAINT ... RESTRICT``: refused while a foreign key still points at a primary key."""
        ...

    # Unity Catalog metric views (Semantics, spec 11.6)
    def create_metric_view(self, view: AssetRef, yaml_text: str) -> None:
        """``CREATE OR REPLACE VIEW <view> WITH METRICS LANGUAGE YAML AS $$<yaml>$$``."""
        ...

    def get_metric_view(self, view: AssetRef) -> str | None:
        """The view's YAML as it is now on the platform, or None if it doesn't exist."""
        ...

    def drop_metric_view(self, view: AssetRef) -> None:
        """``DROP VIEW IF EXISTS``: used when the last KPI on a view is retired."""
        ...

    def list_metric_views(self) -> list[AssetRef]: ...

    def measure_value(self, view: AssetRef, measure: str) -> Any:
        """``SELECT MEASURE(`measure`) FROM view``: the measure with no dimensions."""
        ...

    def last_changed_by(self, asset: AssetRef, column: str | None = None) -> str | None:
        """Best effort: who last changed this object (audit log). ``None`` when unknown."""
        ...


@runtime_checkable
class Runtime(Protocol):
    """Job runtime helpers: identity of the job and triggering other jobs."""

    def current_principal(self) -> str: ...

    def last_run(self, job_name: str) -> dict[str, Any] | None:
        """The job's run that is going, or else its newest: run_id, state (queued, running, done or failed),
        started_at and detail. None when unknown."""
        ...

    def trigger_job(
        self, job_name: str, params: dict[str, str] | None = None, *, strict: bool = False
    ) -> str | None: ...


@runtime_checkable
class PipelineOps(Protocol):
    """Pipelines module (spec 12.11). Called only after the matching approval is recorded."""

    def deploy(
        self, spec: PipelineSpec, files: dict[str, str], env: str, *, earlier: Collection[str] = ()
    ) -> DeployedRef:
        """``earlier``: the files of every version of this pipeline. Those that ``files`` doesn't have are deleted,
        when Gaia wrote them. Any other file is left alone, doesn't run, and is named in the ref's ``others``."""
        ...

    def validate(self, ref: DeployedRef) -> ValidationResult: ...  # validate-only update

    def start_update(self, ref: DeployedRef, full_refresh: list[str] | None = None) -> str: ...

    def files(self, path: str) -> list[str]:
        """The files in a volume folder and its folders, by their path below it. Raises when it can't be read."""
        ...

    def update_status(self, ref: DeployedRef, update_id: str) -> UpdateStatus: ...

    def events(self, ref: DeployedRef, since: datetime | None = None) -> list[PipelineEvent]: ...

    def current_spec(self, ref: DeployedRef) -> tuple[PipelineSpec, dict[str, str]]: ...  # for drift

    def delete(self, ref: DeployedRef) -> None: ...

    def remove(self, ref: DeployedRef, catalog: str) -> str:
        """Demo reset (D-195): take a deployed pipeline away with its job and files, only if it still carries
        GAIA's tag for ``ref`` and publishes to ``catalog``. "removed", "gone" or "not_ours"."""
        ...

    def find(
        self, spec: PipelineSpec, env: str
    ) -> DeployedRef | None: ...  # one deployed by someone else's CI

    def set_paused(self, ref: DeployedRef, paused: bool) -> None: ...  # the scheduled job, not the pipeline

    def connection_type(self, name: str) -> str | None:
        """The type of a Unity Catalog connection, None when Gaia can't see one. Nothing else of it is read."""
        ...

    def deploy_ingestion(self, system_id: str, resources: dict[str, Any]) -> IngestRef:
        """Create or update the ingestion pipelines and the job of an approved system (D-208)."""
        ...

    def remove_ingestion(self, ref: IngestRef, catalog: str) -> str:
        """Demo reset: like ``remove``, for what ``deploy_ingestion`` made."""
        ...


@runtime_checkable
class GovernanceOps(Protocol):
    """Governance module (D-170): reads and changes who may see data. ``apply`` runs only after the security
    role approved exactly the statements it is given."""

    def states(self, assets: list[AssetRef]) -> tuple[dict[str, TableState], dict[str, str]]:
        """Live state by lower-case asset id, and why the others couldn't be read. Never a partial state: a
        part that can't be read makes the table an error (policies may be None = unknown). No grants."""
        ...

    def grants(self, asset: AssetRef) -> list[Grant]: ...

    def statements(self, control: Control, state: TableState) -> list[str]:
        """The exact SQL for ``control`` on a table in ``state``."""
        ...

    def apply(self, control: Control, statements: list[str]) -> None: ...


class GitOps(Protocol):
    """The customer's repository, for promotion with ``prod_deploy: git`` (spec 12.8). Branches only:
    never a push to the release branch."""

    def open_pull_request(
        self,
        branch: str,
        base: str,
        files: dict[str, str],
        title: str,
        body: str,
        *,
        delete: Collection[str] = (),
    ) -> str: ...  # the pull request URL

    def pull_request_state(self, url: str) -> tuple[str, str | None]: ...  # (open|merged|closed, merge sha)

    def files_at(self, ref: str, folder: str) -> dict[str, str]: ...  # path under folder -> text


@runtime_checkable
class GenieOps(Protocol):
    """A Genie space written from approved work and scored with its benchmark questions (D-188). ``space`` is
    the space's configuration as Databricks exports it (``serialized_space``, version 2)."""

    def create(self, *, title: str, description: str, space: dict[str, Any], parent_path: str = "") -> str:
        """Create the space and return its id."""
        ...

    def update(self, space_id: str, *, title: str, description: str, space: dict[str, Any]) -> bool:
        """Replace the space's configuration. False when the space is gone (deleted or in the trash)."""
        ...

    def url(self, space_id: str) -> str: ...

    def share(self, space_id: str, groups: list[str], users: list[str] | None = None) -> None:
        """Let these groups and people ask the space questions. It adds to who can; it takes nobody's access
        away, and it gives no access to any table."""
        ...

    def start_check(self, space_id: str) -> str:
        """Ask Genie every benchmark question in the space; returns the run's id. Doesn't wait."""
        ...

    def check(self, space_id: str, run_id: str) -> dict[str, Any]:
        """``{"done": bool, "status", "questions", "correct", "needs_review", "results"}``. ``results`` (once
        done) is one ``{"question", "verdict", "sql"}`` per question: Genie's SQL, never a result value."""
        ...

    def find_written(self, written_by: str) -> list[dict[str, Any]]:
        """Demo reset (D-195): the spaces whose description starts with ``written_by``, whether or not GAIA's own
        records know them: ``{"space_id", "title", "tables"}``, with every table and metric view they read."""
        ...

    def trash(self, space_id: str, *, written_by: str) -> str:
        """Demo reset (D-195): move the space to the trash, only if its description still holds ``written_by``.
        "trashed", "gone" or "not_ours"."""
        ...
