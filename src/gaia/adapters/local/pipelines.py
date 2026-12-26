"""Local stand-in for Lakeflow Spark Declarative Pipelines (spec 12.11).

Runs a ``PipelineSpec`` on local Spark with the semantics GAIA relies on: dependency order, append
flows that only read new rows, AUTO CDC (SCD 1 and 2, change feed or snapshots, deletes, out-of-order
changes), Auto Loader over files, expectations (warn, drop, quarantine, fail), the full-refresh guard
and an event log shaped like the Databricks one. State lives under ``<data_dir>/_pipelines``."""

from __future__ import annotations

import json
import re
import shutil
import uuid
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gaia.adapters.local.engine import LocalSparkEngine
from gaia.domain.assets import AssetRef
from gaia.domain.connect import IngestRef
from gaia.domain.pipelines import (
    REF,
    Dataset,
    DeployedRef,
    Flow,
    FullRefreshRefused,
    PipelineEvent,
    PipelineSpec,
    UpdateStatus,
    ValidationResult,
    code_hash,
    written_for,
)

DELETE_COL = "_gaia_is_delete"
SPEC = ".gaia/spec.json"
LOCKED = re.compile(r"""['"]pipelines\.reset\.allowed['"]\s*=\s*['"]?false""", re.IGNORECASE)
SEQ_COL = "_gaia_snapshot_version"
START, END = "__START_AT", "__END_AT"
QUARANTINE_COLS = ("_gaia_failed_rules", "_gaia_update_id", "_gaia_quarantined_at")


class ExpectationFailed(RuntimeError):
    pass


def _file_of(code: dict[str, str], table: str) -> str:
    return next((v for k, v in code.items() if k.endswith(f"/{table}.sql")), "")


class LocalPipelineOps:
    def __init__(self, engine: LocalSparkEngine, root: str | Path | None = None) -> None:
        self.engine = engine
        self.spark = engine.spark
        self.root = Path(root) if root else engine.data_dir / "_pipelines"

    # -- PipelineOps -------------------------------------------------------------------------------
    def deploy(
        self, spec: PipelineSpec, files: dict[str, str], env: str, *, earlier: Collection[str] = ()
    ) -> DeployedRef:
        spec.order()  # refuse a spec with unknown references or cycles
        pid = f"local-{spec.pipeline_id}-{env}"
        d = self._dir(pid)
        d.mkdir(parents=True, exist_ok=True)
        # Databricks has only the files, so what is deployed is what they say, whatever ``spec`` says
        (d / "spec.json").write_text(files.get(SPEC) or spec.model_dump_json(by_alias=True, indent=1))
        others = []
        for path, f in self._in_folder(d):
            if path in files:
                continue
            if path in earlier and written_for(spec, f.read_text(errors="replace")):
                f.unlink()
            else:
                others.append(path)
        (d / "others.json").write_text(json.dumps(others))
        for name, text in files.items():
            p = d / "files" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return DeployedRef(
            pipeline_id=spec.pipeline_id,
            env=env,
            platform_id=pid,
            job_id=f"{pid}-job",
            code_hash=code_hash(files),
            spec_hash=spec.spec_hash(),
            others=others,
        )

    @staticmethod
    def _in_folder(d: Path) -> list[tuple[str, Path]]:
        return [(str(p.relative_to(d / "files")), p) for p in sorted((d / "files").rglob("*")) if p.is_file()]

    def current_spec(self, ref: DeployedRef) -> tuple[PipelineSpec, dict[str, str]]:
        d = self._dir(ref.platform_id)
        spec = PipelineSpec.model_validate_json((d / "spec.json").read_text())
        o = d / "others.json"
        idle = json.loads(o.read_text()) if o.exists() else []  # somebody else's files, which don't run
        files = {
            path: p.read_text(errors="replace")
            for path, p in self._in_folder(d)
            if not (path in idle and path.startswith("transformations/"))
        }
        return spec, files

    def find(self, spec: PipelineSpec, env: str) -> DeployedRef | None:
        pid = f"local-{spec.pipeline_id}-{env}"
        if not (self._dir(pid) / "spec.json").exists():
            return None
        deployed_spec, files = self.current_spec(
            DeployedRef(pipeline_id=spec.pipeline_id, env=env, platform_id=pid)
        )
        return DeployedRef(
            pipeline_id=spec.pipeline_id,
            env=env,
            platform_id=pid,
            job_id=f"{pid}-job",
            code_hash=code_hash(files),
            spec_hash=deployed_spec.spec_hash(),
        )

    def set_paused(self, ref: DeployedRef, paused: bool) -> None:
        (self._dir(ref.platform_id) / "paused").write_text("true" if paused else "false")

    def paused(self, ref: DeployedRef) -> bool:
        f = self._dir(ref.platform_id) / "paused"
        return f.exists() and f.read_text() == "true"

    def delete(self, ref: DeployedRef) -> None:
        shutil.rmtree(self._dir(ref.platform_id), ignore_errors=True)  # tables stay (purge is separate)

    def remove(self, ref: DeployedRef, catalog: str) -> str:
        if not (self._dir(ref.platform_id) / "spec.json").exists():
            return "gone"
        spec, _ = self.current_spec(ref)
        if spec.pipeline_id != ref.pipeline_id or spec.catalog.lower() != catalog.lower():
            return "not_ours"
        self.delete(ref)
        return "removed"

    # New systems (D-208). There is no real source here: the connections are a file an admin would have filled in,
    # and what would be created is kept to look at. No data is loaded.
    def connection_type(self, name: str) -> str | None:
        f = self.root / "connections.json"
        return json.loads(f.read_text()).get(name) if f.exists() else None

    def deploy_ingestion(self, system_id: str, resources: dict[str, Any]) -> IngestRef:
        d = self._dir(f"local-{system_id}")
        d.mkdir(parents=True, exist_ok=True)
        (d / "resources.json").write_text(json.dumps(resources, indent=1))
        return IngestRef(
            system_id=system_id,
            pipelines={n: f"local-{system_id}-{n}" for n in resources["pipelines"]},
            job_id=f"local-{system_id}-job",
        )

    def remove_ingestion(self, ref: IngestRef, catalog: str) -> str:
        d = self._dir(f"local-{ref.system_id}")
        if not d.exists():
            return "gone"
        shutil.rmtree(d)
        return "removed"

    def validate(self, ref: DeployedRef) -> ValidationResult:
        spec, _ = self.current_spec(ref)
        errors: list[str] = []
        try:
            order = spec.order()
        except ValueError as e:
            return ValidationResult(ok=False, errors=[str(e)])
        views: dict[str, str] = {}
        for d in order:
            try:
                df = self._validate_dataset(spec, d, views)
            except Exception as e:  # every problem is reported, not raised
                errors.append(f"{d.name}: {_short(e)}")
                continue
            name = f"_gv_{uuid.uuid4().hex[:8]}"
            df.limit(0).createOrReplaceTempView(name)
            views[d.name] = name
        return ValidationResult(ok=not errors, errors=errors, datasets=[d.name for d in order])

    def start_update(self, ref: DeployedRef, full_refresh: list[str] | None = None) -> str:
        spec, code = self.current_spec(ref)
        if spec.style == "sql_job" and full_refresh:
            raise FullRefreshRefused("SQL jobs merge into existing tables; there's no full refresh")
        full = [d.name for d in spec.published()] if full_refresh == ["*"] else list(full_refresh or [])
        blocked = [n for n in full if not spec.dataset(n).resettable()]
        # Databricks itself goes by the code of the table
        blocked += [n for n in full if n not in blocked and LOCKED.search(_file_of(code, n))]
        if blocked:
            raise FullRefreshRefused(
                f"full refresh isn't allowed for {', '.join(blocked)} (pipelines.reset.allowed)"
            )
        uid = uuid.uuid4().hex[:12]
        run = _Run(self, ref, spec, uid)
        status = UpdateStatus(update_id=uid, state="RUNNING", started_at=_now(), full_refresh=full)
        run.event(
            "create_update",
            message=f"update {uid} started",
            details={"full_refresh_selection": spec.with_asides(full)},
        )
        try:
            for name in full:
                self._reset(ref, spec, spec.dataset(name))
            for d in spec.order():
                run.dataset(d)
            for commit in run.commits:  # stream offsets move only when the update succeeds
                commit()
            status.state = "COMPLETED"
        except Exception as e:  # a failed update is a status, like on Databricks
            status.state, status.error = "FAILED", _short(e)
            run.event("update_progress", level="ERROR", message=status.error, details={"state": "FAILED"})
        status.ended_at = _now()
        if status.state == "COMPLETED":
            run.event("update_progress", message="update completed", details={"state": "COMPLETED"})
        run.flush(status)
        return uid

    def files(self, path: str) -> list[str]:
        d = self.volume_dir(path)
        return [str(f.relative_to(d)) for f in sorted(d.rglob("*")) if f.is_file()]

    def update_status(self, ref: DeployedRef, update_id: str) -> UpdateStatus:
        rows = json.loads(self._file(ref, "updates.json").read_text() or "{}")
        return UpdateStatus.model_validate(rows[update_id])

    def events(self, ref: DeployedRef, since: datetime | None = None) -> list[PipelineEvent]:
        f = self._file(ref, "events.jsonl")
        out = [PipelineEvent.model_validate_json(line) for line in f.read_text().splitlines() if line]
        return [e for e in out if since is None or e.timestamp > since]

    # -- helpers -----------------------------------------------------------------------------------
    def _dir(self, platform_id: str) -> Path:
        return self.root / platform_id

    def _file(self, ref: DeployedRef, name: str) -> Path:
        p = self._dir(ref.platform_id) / name
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")
        return p

    def checkpoint(self, ref: DeployedRef, dataset: str) -> Path:
        return self._dir(ref.platform_id) / "checkpoints" / dataset

    def _reset(self, ref: DeployedRef, spec: PipelineSpec, d: Dataset) -> None:
        shutil.rmtree(self.checkpoint(ref, d.name), ignore_errors=True)
        # Its streams may read through temp views; on Databricks those offsets belong to this table's flows.
        todo, seen = list(d.upstreams()), set()
        while todo:
            n = todo.pop()
            if n in seen or not any(x.name == n for x in spec.datasets):
                continue
            seen.add(n)
            up = spec.dataset(n)
            if up.kind == "temp_view":
                shutil.rmtree(self.checkpoint(ref, n), ignore_errors=True)
                todo += up.upstreams()
        for name in dict.fromkeys([*spec.with_asides([d.name]), d.quarantine_name()]):
            asset = self.asset(spec, name)
            if self.engine.table_exists(asset):
                self.spark.sql(f"DROP TABLE IF EXISTS {self.engine.table_name(asset)}")
                shutil.rmtree(self.engine.data_dir / asset.schema_ / f"{name}.parquet", ignore_errors=True)

    def asset(self, spec: PipelineSpec, name: str) -> AssetRef:
        return AssetRef(catalog=self.engine.catalog, schema_=spec.schema_, table=name)

    def resolve(
        self, spec: PipelineSpec, sql: str, views: dict[str, str], stream: Callable[[str], str] | None = None
    ) -> str:
        """Pipeline references -> temp views or local tables; drop the catalog prefix local Spark lacks.
        ``stream`` turns a streaming read of a table into a view of the rows it hasn't read yet."""

        def ref(m: re.Match[str]) -> str:
            name = m.group(2)
            if name in views:
                return views[name]
            table = self.engine.table_name(self.asset(spec, name))
            return stream(table) if m.group(1) and stream else table

        out = self.local_names(REF.sub(ref, sql))
        return re.sub(
            r"(?i)\bSTREAM\s*\(\s*([^()\s]+)\s*\)",
            lambda m: stream(m.group(1)) if stream else m.group(1),
            out,
        )

    def local_names(self, sql: str) -> str:
        cat = re.escape(self.engine.catalog)
        return re.sub(rf"(?i)(?<![\w.`])(?:`{cat}`|{cat})\.", "", sql)

    def volume_dir(self, path: str) -> Path:
        """``/Volumes/<catalog>/<schema>/<volume>/...`` -> ``<data_dir>/_volumes/<schema>/<volume>/...``."""
        p = Path(path)
        if p.exists():
            return p
        parts = [x for x in path.split("/") if x]
        if len(parts) >= 3 and parts[0] == "Volumes":
            return self.engine.data_dir.joinpath("_volumes", *parts[2:])
        return p

    def read_files(self, d: Dataset, files: list[Path]) -> Any:
        from pyspark.sql import functions as F

        reader = self.spark.read.option("header", "true").option("inferSchema", "true")
        df = reader.format(d.format).load([str(f) for f in files])
        if "_rescued_data" not in df.columns:  # schemaEvolutionMode => 'rescue'
            df = df.withColumn("_rescued_data", F.lit(None).cast("string"))
        return df.withColumn("_source_file", F.input_file_name()).withColumn(
            "_ingested_at", F.current_timestamp()
        )

    def _validate_dataset(self, spec: PipelineSpec, d: Dataset, views: dict[str, str]) -> Any:
        if d.kind == "files":
            files = sorted(f for f in self.volume_dir(d.path or "").glob(f"*.{d.format}"))
            if not files:
                raise ValueError(f"no {d.format} files yet in {d.path}")
            df = self.read_files(d, files[:1])
        elif d.flows:
            dfs = [self.spark.sql(self.resolve(spec, f.sql, views)) for f in d.flows]
            df = dfs[0]
            for other in dfs[1:]:
                df = df.unionByName(other, allowMissingColumns=True)
        else:
            df = self.spark.sql(self.resolve(spec, d.sql or "", views))
        cols = set(df.columns)
        missing = [c for c in [*d.keys, *([d.sequence_by] if d.sequence_by else [])] if c not in cols]
        if missing:
            raise ValueError(f"columns not in the source: {', '.join(missing)}")
        for e in d.expectations:
            df.selectExpr(e.expr)
        if d.delete_when:
            df.selectExpr(d.delete_when)
        if d.kind == "auto_cdc_snapshot" and d.delete_when:
            raise ValueError(
                "snapshot change capture has no APPLY AS DELETE WHEN: leave deleted rows out of the snapshot"
            )
        if d.kind == "auto_cdc" and not d.sequence_by:
            raise ValueError("AUTO CDC needs a SEQUENCE BY column")
        if d.kind == "merge_task" and not self.engine.table_exists(AssetRef.parse(d.target or "")):
            raise ValueError(f"the table it writes, {d.target}, doesn't exist")
        if d.kind == "auto_cdc_snapshot" and d.scd_type == 2 and SEQ_COL not in cols:
            df = df.withColumn(SEQ_COL, df[df.columns[0]].cast("bigint"))  # the version the target gets
        if d.kind in ("auto_cdc", "auto_cdc_snapshot"):
            df = df.drop(*[c for c in d.except_columns if c in cols])
            if d.scd_type == 2:  # history columns, typed like the sequence
                seq = df[SEQ_COL if d.kind == "auto_cdc_snapshot" else (d.sequence_by or SEQ_COL)]
                df = df.withColumn("__START_AT", seq).withColumn("__END_AT", seq)
        return df


class _Run:
    """One update: runs datasets in order, collecting events."""

    def __init__(self, ops: LocalPipelineOps, ref: DeployedRef, spec: PipelineSpec, uid: str) -> None:
        self.ops, self.ref, self.spec, self.uid = ops, ref, spec, uid
        self.spark = ops.spark
        self.views: dict[str, str] = {}
        self.events: list[PipelineEvent] = []
        self.commits: list[Callable[[], None]] = []

    def event(
        self,
        event_type: str,
        *,
        dataset: str | None = None,
        level: str = "INFO",
        message: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.events.append(
            PipelineEvent(
                id=uuid.uuid4().hex,
                timestamp=_now(),
                event_type=event_type,
                update_id=self.uid,
                dataset=dataset,
                level=level,
                message=message,
                details=details or {},
            )
        )

    def flush(self, status: UpdateStatus) -> None:
        f = self.ops._file(self.ref, "events.jsonl")
        with f.open("a") as fh:
            for e in self.events:
                fh.write(e.model_dump_json() + "\n")
        u = self.ops._file(self.ref, "updates.json")
        rows = json.loads(u.read_text() or "{}")
        rows[self.uid] = status.model_dump(mode="json")
        u.write_text(json.dumps(rows, indent=1))

    # -- datasets ----------------------------------------------------------------------------------
    def dataset(self, d: Dataset) -> None:
        if d.kind == "temp_view":
            df, dq = self.expect(d, self.sql(d.sql or "", self.ops.checkpoint(self.ref, d.name)))
            name = f"_gp_{uuid.uuid4().hex[:8]}"
            df.createOrReplaceTempView(name)
            self.views[d.name] = name
            self.progress(d, df.count(), dq=dq)
            return
        if d.kind == "materialized_view":
            df, dq = self.expect(d, self.sql(d.sql or ""))
            n = self.write(d.name, df, "table")
            self.progress(d, n, dq=dq)
        elif d.kind == "streaming_table":
            self.append_flows(d)
        elif d.kind == "files":
            self.files(d)
        elif d.kind in ("auto_cdc", "auto_cdc_snapshot"):
            self.auto_cdc(d)
        elif d.kind == "merge_task":
            self.merge_task(d)

    def merge_task(self, d: Dataset) -> None:
        """sql_job: the check task (blocking rules raise before anything is written), then the write."""
        df, dq = self.expect(d, self.sql(d.sql or ""))
        view = f"_gm_{uuid.uuid4().hex[:8]}"
        df.createOrReplaceTempView(view)
        cols = [c.name for c in self.spec.outputs.get(d.name, [])] or None
        mode = d.properties.get("gaia.write_mode", "merge")
        if mode == "append" and self.ops.engine.table_exists(AssetRef.parse(d.target or "")):
            # only the keys that aren't there yet, like the MERGE that runs on Databricks
            there = self.ops.engine.table_name(AssetRef.parse(d.target or ""))
            on = " AND ".join(f"t.`{k}` <=> s.`{k}`" for k in d.keys)
            df = self.spark.sql(
                f"SELECT s.* FROM {view} s LEFT ANTI JOIN {there} t ON {on}"
            ).localCheckpoint()
            df.createOrReplaceTempView(view)
        self.ops.engine.write_target(
            AssetRef.parse(d.target or ""), f"SELECT * FROM {view}", mode, d.keys, columns=cols
        )
        self.progress(d, df.count(), dq=dq)

    def sql(self, sql: str, cp: Path | None = None) -> Any:
        """``cp``: where this dataset or flow keeps its stream offsets."""

        def stream(table: str) -> str:
            assert cp is not None
            key = re.sub(r"\W+", "_", table).strip("_")
            df, commit = _new_rows(self.spark, self.spark.table(table), cp / key)
            self.commits.append(commit)
            view = f"_gs_{uuid.uuid4().hex[:8]}"
            df.createOrReplaceTempView(view)
            return view

        return self.spark.sql(self.ops.resolve(self.spec, sql, self.views, stream if cp else None))

    def append_flows(self, d: Dataset) -> None:
        flows = d.flows or [Flow(name=d.name, sql=d.sql or "")]
        total, dqs = 0, []
        for f in flows:
            df, dq = self.expect(d, self.sql(f.sql, self.ops.checkpoint(self.ref, d.name) / f.name))
            total += self.write(d.name, df, "append")
            dqs.append(dq)
        self.progress(d, total, dq=_merge_dq(dqs))

    def files(self, d: Dataset) -> None:
        cp = self.ops.checkpoint(self.ref, d.name)
        seen_f = cp / "files.json"
        seen = set(json.loads(seen_f.read_text())) if seen_f.exists() else set()
        files = sorted(
            f for f in self.ops.volume_dir(d.path or "").glob(f"*.{d.format}") if f.name not in seen
        )
        if not files:
            self.progress(d, 0)
            return
        df, dq = self.expect(d, self.ops.read_files(d, files))
        n = self.write(d.name, df, "append")
        cp.mkdir(parents=True, exist_ok=True)
        seen_f.write_text(json.dumps(sorted(seen | {f.name for f in files})))
        self.progress(d, n, dq=dq, extra={"files": [f.name for f in files]})

    def auto_cdc(self, d: Dataset) -> None:
        from pyspark.sql import functions as F

        cp = self.ops.checkpoint(self.ref, d.name)
        cp.mkdir(parents=True, exist_ok=True)
        if d.kind == "auto_cdc_snapshot":
            changes, dq = self.expect(d, self.sql(d.sql or ""))
            changes = _snapshot_changes(self.spark, changes, d.keys, cp)
            seq = SEQ_COL
        else:
            dfs = [self.sql(f.sql, cp / f.name) for f in d.flows]
            changes = dfs[0]
            for other in dfs[1:]:
                changes = changes.unionByName(other, allowMissingColumns=True)
            changes, dq = self.expect(d, changes)
            changes = changes.withColumn(
                DELETE_COL, F.coalesce(F.expr(d.delete_when), F.lit(False)) if d.delete_when else F.lit(False)
            )
            seq = d.sequence_by or ""
        log_path = cp / "log.parquet"
        if changes.count():
            old = self.spark.read.parquet(str(log_path)) if log_path.exists() else None
            log = changes if old is None else old.unionByName(changes, allowMissingColumns=True)
            tmp = cp / "log.tmp"
            log.write.mode("overwrite").parquet(str(tmp))
            shutil.rmtree(log_path, ignore_errors=True)
            tmp.rename(log_path)
        if not log_path.exists():
            self.progress(d, 0, dq=dq)
            return
        log = self.spark.read.parquet(str(log_path))
        before = self._count(d.name)
        target = _apply_cdc(self.spark, log, d, seq)
        n = self.write(d.name, target, "table")
        upserted = changes.filter(~F.col(DELETE_COL)).count()
        deleted = changes.filter(F.col(DELETE_COL)).count()
        self.progress(
            d,
            n,
            dq=dq,
            extra={"num_upserted_rows": upserted, "num_deleted_rows": deleted, "rows_before": before},
        )

    # -- expectations ------------------------------------------------------------------------------
    def expect(self, d: Dataset, df: Any) -> tuple[Any, dict[str, Any]]:
        """Apply the dataset's expectations; NULL results pass, as SQL CHECK constraints do."""
        from pyspark.sql import functions as F

        if not d.expectations:
            return df, {}
        flags = [f"_gx{i}" for i in range(len(d.expectations))]
        x = df
        for flag, e in zip(flags, d.expectations, strict=True):
            x = x.withColumn(flag, F.coalesce(F.expr(e.expr), F.lit(True)))
        x = x.localCheckpoint()
        counts = x.agg(*[F.sum(F.when(~F.col(f), 1).otherwise(0)).alias(f) for f in flags]).first()
        total = x.count()
        stats = []
        for flag, e in zip(flags, d.expectations, strict=True):
            failed = int(counts[flag] or 0)
            stats.append(
                {
                    "name": e.name,
                    "dataset": d.name,
                    "passed_records": total - failed,
                    "failed_records": failed,
                }
            )
            if failed and e.action == "fail":
                raise ExpectationFailed(
                    f"expectation {e.name} on {d.name} failed for {failed} row(s) (ON VIOLATION FAIL UPDATE)"
                )
        removing = [
            (f, e) for f, e in zip(flags, d.expectations, strict=True) if e.action in ("drop", "quarantine")
        ]
        bad = F.lit(False)
        for f, _ in removing:
            bad = bad | ~F.col(f)
        quarantine = [(f, e) for f, e in removing if e.action == "quarantine"]
        q_rows = 0
        if quarantine:
            qbad = F.lit(False)
            for f, _ in quarantine:
                qbad = qbad | ~F.col(f)
            failed_names = F.concat_ws(",", *[F.when(~F.col(f), F.lit(e.name)) for f, e in quarantine])
            q = (
                x.filter(qbad)
                .withColumn(QUARANTINE_COLS[0], failed_names)
                .withColumn(QUARANTINE_COLS[1], F.lit(self.uid))
                .withColumn(QUARANTINE_COLS[2], F.current_timestamp())
                .drop(*flags)
            )
            q_rows = self.write(d.quarantine_name(), q, "append") if q.take(1) else 0
            self.progress_named(d.quarantine_name(), q_rows)
        good = x.filter(~bad).drop(*flags)
        dropped = x.filter(bad).count()
        return good, {
            "dropped_records": int(dropped) - q_rows,
            "quarantined_records": q_rows,
            "expectations": stats,
        }

    # -- writes and events -------------------------------------------------------------------------
    def write(self, name: str, df: Any, mode: str) -> int:
        asset = self.ops.asset(self.spec, name)
        n = df.count()
        if mode == "append" and n == 0 and self.ops.engine.table_exists(asset):
            return 0
        view = f"_gw_{uuid.uuid4().hex[:8]}"
        df.createOrReplaceTempView(view)
        self.ops.engine.write_target(asset, f"SELECT * FROM {view}", mode, [])
        return n

    def _count(self, name: str) -> int:
        asset = self.ops.asset(self.spec, name)
        return (
            self.spark.table(self.ops.engine.table_name(asset)).count()
            if self.ops.engine.table_exists(asset)
            else 0
        )

    def progress(
        self, d: Dataset, rows: int, *, dq: dict[str, Any] | None = None, extra: dict[str, Any] | None = None
    ) -> None:
        metrics = {"num_output_rows": rows, **(extra or {})}
        details: dict[str, Any] = {"flow_progress": {"status": "COMPLETED", "metrics": metrics}}
        if dq:
            details["flow_progress"]["data_quality"] = {
                "dropped_records": dq.get("dropped_records", 0),
                "expectations": dq.get("expectations", []),
            }
        self.event("flow_progress", dataset=d.name, details=details)

    def progress_named(self, name: str, rows: int) -> None:
        self.event(
            "flow_progress",
            dataset=name,
            details={"flow_progress": {"status": "COMPLETED", "metrics": {"num_output_rows": rows}}},
        )


def _new_rows(spark: Any, df: Any, cp: Path) -> tuple[Any, Callable[[], None]]:
    """Rows a stream hasn't read yet (by a hash of the source row), and how to commit them as read."""
    from pyspark.sql import functions as F

    h = "_gaia_row_hash"
    x = df.withColumn(h, F.xxhash64(F.to_json(F.struct(*[F.col(c) for c in df.columns]))))
    seen_path = cp / "seen.parquet"
    if seen_path.exists():
        x = x.join(spark.read.parquet(str(seen_path)), h, "left_anti")
    x = x.localCheckpoint()

    def commit() -> None:
        if not x.take(1):
            return
        cp.mkdir(parents=True, exist_ok=True)
        new = x.select(h)
        all_seen = new if not seen_path.exists() else spark.read.parquet(str(seen_path)).unionByName(new)
        tmp = cp / "seen.tmp"
        all_seen.write.mode("overwrite").parquet(str(tmp))
        shutil.rmtree(seen_path, ignore_errors=True)
        tmp.rename(seen_path)

    return x.drop(h), commit


def _snapshot_changes(spark: Any, snap: Any, keys: list[str], cp: Path) -> Any:
    """Compare with the previous snapshot: new or changed rows are upserts, missing keys are deletes."""
    from pyspark.sql import functions as F

    meta = cp / "snapshot.json"
    version = (json.loads(meta.read_text())["version"] if meta.exists() else 0) + 1
    prev_path = cp / "snapshot.parquet"
    h = "_gaia_row_hash"
    cur = snap.withColumn(
        h, F.xxhash64(F.to_json(F.struct(*[F.col(c) for c in snap.columns])))
    ).localCheckpoint()
    if prev_path.exists():
        prev = spark.read.parquet(str(prev_path))
        upserts = cur.join(prev.select(h), h, "left_anti")
        gone = prev.join(cur.select(*keys), keys, "left_anti")
        deletes = gone.drop(h)
    else:
        upserts, deletes = cur, None
    changes = upserts.drop(h).withColumn(DELETE_COL, F.lit(False))
    if deletes is not None:
        changes = changes.unionByName(deletes.withColumn(DELETE_COL, F.lit(True)))
    changes = changes.withColumn(SEQ_COL, F.lit(version).cast("bigint")).localCheckpoint()
    changes.count()
    tmp = cp / "snapshot.tmp"
    cur.write.mode("overwrite").parquet(str(tmp))
    shutil.rmtree(prev_path, ignore_errors=True)
    tmp.rename(prev_path)
    meta.write_text(json.dumps({"version": version}))
    return changes


def _apply_cdc(spark: Any, log: Any, d: Dataset, seq: str) -> Any:
    """Target rows from the whole change log, so late changes land in the right place."""
    from pyspark.sql import Row
    from pyspark.sql.types import StructField, StructType

    internal = {DELETE_COL, SEQ_COL}
    drop = set(d.except_columns) | internal
    out_cols = [c for c in log.columns if c not in drop]
    if seq == SEQ_COL and d.scd_type == 1:
        out_cols = [c for c in out_cols if c != SEQ_COL]
    rows = sorted(
        (r.asDict() for r in log.collect()),
        key=lambda r: (tuple(str(r[k]) for k in d.keys), r[seq] is None, r[seq]),
    )
    by_key: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for r in rows:
        by_key.setdefault(tuple(r[k] for k in d.keys), []).append(r)
    seq_type = log.schema[seq].dataType
    fields = [log.schema[c] for c in out_cols]
    result: list[dict[str, Any]] = []
    if d.scd_type == 1:
        for changes in by_key.values():
            last = changes[-1]
            if not last[DELETE_COL]:
                result.append({c: last[c] for c in out_cols})
        schema = StructType(fields)
    else:
        tracked = [c for c in out_cols if c not in d.keys and c != seq and c not in d.track_history_except]
        for changes in by_key.values():
            current: dict[str, Any] | None = None
            for r in changes:
                if r[DELETE_COL]:
                    if current is not None:
                        current[END] = r[seq]
                        result.append(current)
                        current = None
                    continue
                if current is not None and all(current[c] == r[c] for c in tracked):
                    for c in out_cols:  # untracked columns update the current version in place
                        if c not in tracked and c != seq:
                            current[c] = r[c]
                    continue
                if current is not None:
                    current[END] = r[seq]
                    result.append(current)
                current = {**{c: r[c] for c in out_cols}, START: r[seq], END: None}
            if current is not None:
                result.append(current)
        schema = StructType([*fields, StructField(START, seq_type), StructField(END, seq_type)])
    names = schema.fieldNames()
    return spark.createDataFrame([Row(**{n: r.get(n) for n in names}) for r in result], schema)


def _merge_dq(dqs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"dropped_records": 0, "quarantined_records": 0, "expectations": []}
    by: dict[str, dict[str, Any]] = {}
    for dq in dqs:
        out["dropped_records"] += dq.get("dropped_records", 0)
        out["quarantined_records"] += dq.get("quarantined_records", 0)
        for e in dq.get("expectations", []):
            cur = by.setdefault(e["name"], {**e, "passed_records": 0, "failed_records": 0})
            cur["passed_records"] += e["passed_records"]
            cur["failed_records"] += e["failed_records"]
    out["expectations"] = list(by.values())
    return out if dqs and any(dqs) else {}


def _now() -> datetime:
    return datetime.now(UTC)


def _short(e: Exception) -> str:
    text = str(e).strip().splitlines()
    return (text[0] if text else type(e).__name__)[:500]
