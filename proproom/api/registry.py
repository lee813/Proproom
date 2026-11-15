"""Operation registry (handover §8): one list of typed operations; CLI, HTTP and MCP are generated from it.

Each operation declares input/output JSON Schema, whether it has side effects (=> accepts idempotency_key),
and which MCP tool group exposes it.

Per AGENTS.md:
- api/registry.py only maps operation arguments to core calls and shapes the results.
- Pipelines (fetch, add, import, link, pull, index) live in proproom/core/.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from .. import __version__
from ..core import analysis, db, delivery, eval, fetch, hardware, importer, indexing, jobs, ops, plugins, pull, repair, search, share, store
from ..core.bootstrap import Booted
from ..core.plugins import PluginManager
from ..sdk import SDK_VERSION
from ..sdk.errors import not_implemented

Handler = Callable[["OpContext", dict[str, Any]], dict[str, Any]]


@dataclass
class OpContext:
    booted: Booted
    actor: str = "cli"
    plugin_manager: PluginManager | None = None

    def pm(self) -> PluginManager:
        if self.plugin_manager is None:
            inst_id = ""
            conn = db.connect(self.booted.home.db, readonly=True)
            try:
                row = conn.execute("SELECT value FROM instance WHERE key='instance_id'").fetchone()
                if row:
                    inst_id = row["value"]
            finally:
                conn.close()
            pm = PluginManager(self.booted.home, inst_id)
            pm.load_all()
            self.plugin_manager = pm
        return self.plugin_manager


@dataclass
class Operation:
    name: str
    summary: str
    input: dict[str, Any] = field(default_factory=lambda: obj())
    output: dict[str, Any] = field(default_factory=lambda: obj())
    side_effects: bool = False
    mcp: Literal["default", "admin", None] = None
    handler: Handler | None = None

    @property
    def implemented(self) -> bool:
        return self.handler is not None

    def schema(self) -> dict[str, Any]:
        inp = self.input
        if self.side_effects:
            inp = {**inp, "properties": {**inp.get("properties", {}), "idempotency_key": {"type": "string"}}}
        return {
            "name": self.name,
            "summary": self.summary,
            "input": inp,
            "output": self.output,
            "side_effects": self.side_effects,
            "mcp": self.mcp,
            "implemented": self.implemented,
        }

    def __call__(self, ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
        if self.handler is None:
            raise not_implemented(self.name)
        return self.handler(ctx, args)


def obj(required: list[str] | None = None, **props: Any) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


S = {"type": "string"}
I = {"type": "integer"}
B = {"type": "boolean"}
SL = {"type": "array", "items": S}
IL = {"type": "array", "items": I}
JOB = obj(job_id=S, state=S, progress={"type": "object"})


# ───────────────────────── handlers ─────────────────────────

def _capabilities(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    b = ctx.booted
    conn = db.connect(b.home.db, readonly=True)
    try:
        inst = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM instance")}
        spaces = [dict(r) for r in conn.execute(
            "SELECT id, model, revision, dim, metric, vec_table, active FROM embedding_space")]
        vec = conn.execute("SELECT vec_version()").fetchone()[0]
        sqlite_version = conn.execute("SELECT sqlite_version()").fetchone()[0]
        unresolved_recoveries = ops.unresolved_recoveries(conn)
        pm = ctx.pm()
        analysis_backlog = analysis.backlog(conn, pm)
    finally:
        conn.close()

    loaded_plugins = [
        {"name": p.name, "version": p.version, "types": p.types, "origin": p.origin, "status": p.manifest.get("plugin", {}).get("status") or p.manifest.get("status", "ready")}
        for p in pm.plugins.values()
    ]
    sources = [p.name for p in pm.plugins.values() if "source" in p.types]

    embedder_loaded = False
    for p in pm.plugins.values():
        p_inst = getattr(p, "instance", p)
        if "embedder" in getattr(p, "types", []) or hasattr(p_inst, "embed"):
            if getattr(p_inst, "_model", None) is not None:
                embedder_loaded = True
                break

    public_url = b.config["server"]["public_url"] or None
    warnings = [] if public_url else ["public_url_unknown"]
    if hardware.gpu_lost():
        warnings.append("gpu_lost")
    return {
        "version": __version__,
        "sdk": SDK_VERSION,
        "instance_id": inst.get("instance_id"),
        "schema_version": int(inst.get("schema_version", 0)),
        "policy_version": b.policy_version,
        "home": str(b.home.root),
        "home_source": b.home.source,
        "public_url": public_url,
        "warnings": warnings,
        "unresolved_recoveries": unresolved_recoveries,
        "sqlite": sqlite_version,
        "sqlite_vec": vec,
        "hardware": hardware.detect(),
        "models": {"embedding": {"configured": b.config["embedding"]["model"], "loaded": embedder_loaded, "spaces": spaces}},
        "sources": sources,
        "plugins": loaded_plugins,
        "plugins_rejected": pm.rejected,
        "analysis_backlog": analysis_backlog,
        "operations": [op.schema() for op in REGISTRY.values()] if args.get("schemas", True) else sorted(REGISTRY),
    }


def _db_status(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    conn = db.connect(ctx.booted.home.db, readonly=True)
    try:
        virtual = [r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE sql LIKE 'CREATE VIRTUAL%'")]
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")
            if not any(r[0].startswith(v + "_") for v in virtual)]
        counts = {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                  for t in ("asset", "blob", "representation", "provenance", "usage", "policy")}
        return {
            "path": str(ctx.booted.home.db),
            "user_version": db.user_version(conn),
            "latest": db.latest_version(),
            "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
            "integrity": conn.execute("PRAGMA quick_check").fetchone()[0],
            "counts": counts,
            "tables": tables,
        }
    finally:
        conn.close()


def _search(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return search.search(ctx, args)


def _index(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return indexing.index_representations(ctx, args)


def _eval(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return eval.run_evaluation(ctx, args)


def _repair(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return repair.repair_library(ctx, args)


def _remote(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return fetch.remote(ctx, args)


def _fetch(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return fetch.fetch(ctx, args)


def _fetch_many(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return fetch.fetch_many(ctx, args)


def _add(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return store.add(ctx, args)


def _link(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return delivery.link(ctx, args)


def _link_many(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return delivery.link_many(ctx, args)


def _credits(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return delivery.credits(ctx, args)


def _share(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return share.share(ctx, args)


def _share_feedback(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return share.share_feedback(ctx, args)


def _share_revoke(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return share.share_revoke(ctx, args)


def _job(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return jobs.execute_job_op(ctx, args)


def _pull(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return pull.pull(ctx, args)


def _verify(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return store.verify(ctx, args)


def _import_project(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return importer.import_project(ctx, args)


def _plugin_list(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return plugins.plugin_list(ctx, args)


def _plugin_reload(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return plugins.plugin_reload(ctx, args)


def _plugin_new(ctx: OpContext, args: dict[str, Any]) -> dict[str, Any]:
    return plugins.plugin_new(ctx, args)


# ───────────────────────── registry ─────────────────────────
_OPS = [
    Operation("capabilities", "Sources, modalities, model state, plugins and every operation's schema.",
              input=obj(schemas=B), mcp="default", handler=_capabilities),
    Operation("db_status", "Schema version, integrity check and row counts.", mcp="admin", handler=_db_status),
    Operation("search", "Hybrid local search (vector + FTS, RRF). Returns a selection_id and optional sheet.",
              input=obj(["query"], query=S, kind=SL, license=S, anchor=S, entity=S, fits=S, min_edge=I,
                        exclude_used_in=S, include_quotation=B, sheet=B, explain=B, k=I, cursor=S),
              output=obj(selection_id=S, items={"type": "array"}, score_type=S, next_cursor=S, sheet=S),
              mcp="default", handler=_search),
    Operation("index", "Index representations into active embedding space.", input=obj(), output=JOB,
              side_effects=True, mcp="admin", handler=_index),
    Operation("eval", "Run recall@10 and nDCG@10 evaluation against queries.yaml (§14).",
              input=obj(spec=S), output=obj(queries_count=I, modes={"type": "object"}), mcp="admin", handler=_eval),
    Operation("repair", "Repair library inconsistencies (§15/Task 7: MIME sniffing, quoted pages, stuck jobs, orphaned provenance).",
              mcp="admin", side_effects=True, handler=_repair),
    Operation("remote", "Search a remote source; candidates only, nothing is stored.",
              input=obj(["source", "query"], source=S, query=S, kind=SL, sheet=B, cursor=S),
              output=obj(selection_id=S, items={"type": "array"}, next_cursor=S), mcp="default", handler=_remote),
    Operation("fetch", "Resolve -> rights check -> download -> ingest one remote candidate.",
              input=obj(selection_id=S, pick=IL, source=S, external_id=S, revision=S, options={"type": "object"}, max_bytes=I), side_effects=True, mcp="default", handler=_fetch),
    Operation("fetch_many", "Batch fetch; per-item success/failure.", input=obj(items={"type": "array"}),
              side_effects=True, handler=_fetch_many),
    Operation("add", "Ingest local files (own work / manual).", input=obj(["paths"], paths=SL, basis=S, title=S, source=S, tags=SL),
              side_effects=True, handler=_add),
    Operation("link", "Deliver picks to a project; --plan previews, then execute by plan id.",
              input=obj(selection_id=S, pick=IL, assets=SL, project=S, plan=B, plan_id=S, link_mode=S, cut=S),
              side_effects=True, mcp="default", handler=_link),
    Operation("link_many", "Batch link; per-item success/failure.", input=obj(items={"type": "array"}),
              side_effects=True, handler=_link_many),
    Operation("credits", "Attribution for a project, grouped by basis, from delivery-time snapshots.",
              input=obj(["project"], project=S, exporter=S), mcp="default", handler=_credits),
    Operation("share", "Create a share link for assets or a selection.",
              input=obj(assets=SL, selection_id=S, title=S, note=S, expires=S),
              output=obj(token=S, url=S, warnings=SL), side_effects=True, mcp="default", handler=_share),
    Operation("share_feedback", "Read want/reject verdicts and comments from a share.",
              input=obj(["share"], share=S), mcp="default", handler=_share_feedback),
    Operation("share_revoke", "Revoke a share link.", input=obj(["share"], share=S), side_effects=True, handler=_share_revoke),
    Operation("job", "get / cancel / pause / resume a long-running job.",
              input=obj(["action", "job_id"], action={"enum": ["get", "cancel", "pause", "resume"]}, job_id=S),
              output=JOB, mcp="default", handler=_job),
    Operation("pull", "Bulk pull from a server-side spec file or inline jobs as a background job with a byte budget.",
              input=obj(["spec"], spec={"oneOf": [S, {"type": "object", "required": ["jobs"],
                    "properties": {"jobs": {"type": "array", "items": {"type": "object"}}}}]}, budget=S),
              output=JOB, side_effects=True, mcp="admin", handler=_pull),
    Operation("verify", "Recompute blob sha256 and report mismatches and the projects sharing them.",
              output=JOB, mcp="admin", handler=_verify),
    Operation("import_project", "Import a project's media: assets.json entries (with usage) and files under assets/ and images/.",
              input=obj(["project"], project=S), output=JOB, side_effects=True, mcp="admin", handler=_import_project),
    Operation("plugin_list", "Loaded plugins with version and hash.", mcp="admin", handler=_plugin_list),
    Operation("plugin_reload", "Reload directory plugins; running jobs keep the old instance.",
              side_effects=True, mcp="admin", handler=_plugin_reload),
    Operation("plugin_new", "Scaffold a plugin with tests.", input=obj(["name", "types"], name=S, types=SL),
              mcp="admin", handler=_plugin_new),
    Operation("plugin_test", "Offline contract test with recorded HTTP fixtures.", input=obj(["name"], name=S),
              mcp="admin"),
]

REGISTRY: dict[str, Operation] = {op.name: op for op in _OPS}
