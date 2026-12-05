import asyncio
import json
import logging
import os
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any

from config import KAGGLE_MAX_GPU_SESSIONS_PER_ACCOUNT, is_gpu_accelerator
from database import create_distributed_workload, update_workload_status, utcnow_iso

from services import availability
from services.account_manager import AccountManager
from services.kaggle_service import KaggleService
from services.redis_client import async_distributed_lock

logger = logging.getLogger("workload_distributor")

DISTRIBUTED_PUSH_CONCURRENCY = max(
    1, int(os.getenv("DISTRIBUTED_PUSH_CONCURRENCY", "3"))
)
STATUS_CHECK_CONCURRENCY = availability.STATUS_CHECK_CONCURRENCY


class WorkloadDistributor:
    @staticmethod
    def _shard_title(base_title: str, shard_index: int, total_shards: int) -> str:
        suffix = f" [Shard {shard_index + 1}/{total_shards}]"
        return base_title[: max(0, 50 - len(suffix))] + suffix

    @staticmethod
    def inject_shard_config_into_notebook(
        code_content: str,
        filename: str,
        shard_id: int,
        total_shards: int,
        start_index: int,
        end_index: int,
        total_items: int,
        custom_params: dict[str, Any] | None = None,
    ) -> str:
        custom_json = json.dumps(custom_params or {})
        header_code = (
            f"SHARD_ID = {shard_id}\n"
            f"TOTAL_SHARDS = {total_shards}\n"
            f"START_INDEX = {start_index}\n"
            f"END_INDEX = {end_index}\n"
            f"TOTAL_ITEMS = {total_items}\n"
            f"SHARD_PARAMS = {custom_json}\n\n"
            f"print(f'[DISTRIBUTED RUN] Shard {{SHARD_ID + 1}}/{{TOTAL_SHARDS}}: processing range [{{START_INDEX}} -> {{END_INDEX}}] of {{TOTAL_ITEMS}} total')\n"
        )

        if filename.endswith(".ipynb"):
            try:
                nb_dict = json.loads(code_content)
                shard_cell = {
                    "cell_type": "code",
                    "execution_count": None,
                    "metadata": {"tags": ["kaggle-automation-shard-config"]},
                    "outputs": [],
                    "source": [line + "\n" for line in header_code.splitlines()],
                }
                nb_dict["cells"] = [shard_cell] + nb_dict.get("cells", [])
                return json.dumps(nb_dict, indent=2)
            except Exception as e:
                logger.error(
                    f"Failed to parse notebook JSON, prepending header directly: {e}"
                )
                return header_code + "\n" + code_content
        else:
            return header_code + "\n" + code_content

    @classmethod
    async def _busy_gpu_sessions(
        cls, accounts: list[str], launch_is_gpu: bool
    ) -> dict[str, int]:
        return await availability.live_busy_sessions(accounts, launch_is_gpu)

    MAX_GPU_SESSIONS_PER_ACCOUNT = (
        KAGGLE_MAX_GPU_SESSIONS_PER_ACCOUNT
    )

    @classmethod
    def _normalize_sessions_map(
        cls, sessions_per_account: int | dict[str, int] | None, accounts: list[str]
    ) -> dict[str, int]:
        return availability.normalize_sessions_map(sessions_per_account, accounts)

    @classmethod
    def _build_runner_plan(
        cls,
        accounts: list[str],
        sessions_map: dict[str, int],
        accelerator: str,
        busy: dict[str, int],
    ) -> list[dict[str, Any]]:
        return availability.build_runner_plan(accounts, sessions_map, accelerator, busy)

    RECLAIM_WINDOW_MINUTES = 30

    @classmethod
    async def reclaim_slots(cls, accounts: list[str]) -> dict[str, Any]:
        from datetime import datetime, timedelta

        from database import get_all_runs, get_run_by_id

        cutoff = datetime.now(UTC) - timedelta(minutes=cls.RECLAIM_WINDOW_MINUTES)
        candidates: dict[str, list[dict[str, Any]]] = {a: [] for a in accounts}
        seen_refs = set()

        for r in get_all_runs(limit=200):
            acc = r.get("account_username")
            if acc not in candidates:
                continue
            if not is_gpu_accelerator(r.get("accelerator")):
                continue
            if r["id"] in seen_refs:
                continue
            stamp = r.get("end_time") or r.get("start_time") or ""
            try:
                when = datetime.fromisoformat(str(stamp))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if when < cutoff:
                    continue
            except Exception:
                pass
            seen_refs.add(r["id"])
            candidates[acc].append(r)

        cancelled, already_gone, warnings = [], [], []

        sem = asyncio.Semaphore(STATUS_CHECK_CONCURRENCY)
        stop_sem = asyncio.Semaphore(DISTRIBUTED_PUSH_CONCURRENCY)

        async def check_and_maybe_stop(acc: str, row: dict[str, Any]):
            async with sem:
                resp = await KaggleService.get_kernel_status(acc, row["kernel_ref"])
            st = resp.get("status", "unknown")
            if st in ("complete", "error", "stopped", "canceled"):
                return ("gone", {"ref": row["kernel_ref"], "status": st})
            run_row = get_run_by_id(row["id"])
            if not run_row:
                return (
                    "warn",
                    {"ref": row["kernel_ref"], "status": st, "error": "run not found"},
                )
            async with stop_sem:
                stop = await KaggleService.stop_kernel(row["id"])
            if stop.get("success"):
                return ("cancelled", {"ref": row["kernel_ref"], "was": st})
            return (
                "warn",
                {
                    "ref": row["kernel_ref"],
                    "status": st,
                    "error": stop.get("error", "stop failed"),
                },
            )

        tasks = []
        for acc in accounts:
            for row in candidates[acc]:
                tasks.append(check_and_maybe_stop(acc, row))

        if tasks:
            results = await asyncio.gather(*tasks)
            for kind, payload in results:
                if kind == "cancelled":
                    cancelled.append(payload)
                elif kind == "gone":
                    already_gone.append(payload)
                else:
                    warnings.append(payload)

        return {
            "cancelled": cancelled,
            "already_free": already_gone,
            "warnings": warnings,
        }

    @classmethod
    async def distribute_and_launch(
        cls,
        base_title: str,
        code_content: str,
        filename: str,
        accounts: list[str],
        total_items: int,
        start_offset: int = 0,
        accelerator: str = "none",
        enable_internet: bool = True,
        is_trial: bool = False,
        timeout_seconds: int | None = None,
        env_vars: dict[str, Any] | None = None,
        sessions_per_account: int | dict[str, int] = 2,
        manual_shards: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        accounts = [a for a in accounts if a]
        if manual_shards:
            if len(manual_shards) == 0:
                return {
                    "success": False,
                    "error": "At least one manual shard must be specified.",
                }
            for i, ms in enumerate(manual_shards):
                acc = ms.get("account")
                if not acc:
                    return {
                        "success": False,
                        "error": f"Manual shard #{i + 1} is missing a target Kaggle account.",
                    }
                if acc not in accounts:
                    accounts.append(acc)

        if not accounts:
            return {
                "success": False,
                "error": "No Kaggle accounts selected for distribution.",
            }
        sessions_map = cls._normalize_sessions_map(sessions_per_account, accounts)
        gpu_launch = is_gpu_accelerator(accelerator)
        async with AsyncExitStack() as stack:
            if gpu_launch:
                lock_accounts = sorted(
                    {
                        AccountManager.resolve_effective_username(a) or a
                        for a in accounts
                    }
                )
                for acc in lock_accounts:
                    await stack.enter_async_context(
                        async_distributed_lock(
                            f"account_push:{acc}",
                            ttl_seconds=180,
                            blocking_timeout=30.0,
                        )
                    )
                try:
                    reclaim = await cls.reclaim_slots(accounts)
                    if reclaim["cancelled"]:
                        logger.warning(
                            f"Reclaimed {len(reclaim['cancelled'])} lingering GPU "
                            f"session(s): {[c['ref'] for c in reclaim['cancelled']]}"
                        )
                        await asyncio.sleep(15)
                except Exception as e:
                    logger.warning(f"Slot reclamation skipped: {e}")

            return await cls._distribute_and_launch_locked(
                base_title=base_title,
                code_content=code_content,
                filename=filename,
                accounts=accounts,
                total_items=total_items,
                start_offset=start_offset,
                accelerator=accelerator,
                enable_internet=enable_internet,
                is_trial=is_trial,
                timeout_seconds=timeout_seconds,
                env_vars=env_vars,
                sessions_map=sessions_map,
                manual_shards=manual_shards,
            )

    @classmethod
    async def _distribute_and_launch_locked(
        cls,
        base_title: str,
        code_content: str,
        filename: str,
        accounts: list[str],
        total_items: int,
        start_offset: int,
        accelerator: str,
        enable_internet: bool,
        is_trial: bool,
        timeout_seconds: int | None,
        env_vars: dict[str, Any] | None,
        sessions_map: dict[str, int],
        manual_shards: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:

        busy = await cls._busy_gpu_sessions(accounts, is_gpu_accelerator(accelerator))

        workload_id = f"workload_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

        if manual_shards:
            if len(manual_shards) == 0:
                return {
                    "success": False,
                    "error": "At least one manual shard must be specified.",
                }

            shards_info = []
            for i, ms in enumerate(manual_shards):
                acc = ms.get("account")
                if not acc:
                    return {
                        "success": False,
                        "error": f"Manual shard #{i + 1} is missing a target Kaggle account.",
                    }
                try:
                    s_idx = int(ms.get("start_index", 0))
                    e_idx = int(ms.get("end_index", 0))
                except (ValueError, TypeError):
                    return {
                        "success": False,
                        "error": f"Manual shard #{i + 1} has invalid start/end indices.",
                    }
                if s_idx > e_idx:
                    return {
                        "success": False,
                        "error": f"Manual shard #{i + 1} has start index ({s_idx}) greater than end index ({e_idx}).",
                    }
                shards_info.append(
                    {
                        "shard_index": i,
                        "account_username": acc,
                        "start_index": s_idx,
                        "end_index": e_idx,
                        "count": max(0, e_idx - s_idx),
                        "custom_params": ms.get("custom_params"),
                    }
                )

            if is_gpu_accelerator(accelerator):
                for acc in {s["account_username"] for s in shards_info}:
                    assigned = sum(
                        1 for s in shards_info if s["account_username"] == acc
                    )
                    active_sess = busy.get(acc, 0)
                    if assigned + active_sess > 2:
                        return {
                            "success": False,
                            "error": f"Account @{acc} has {active_sess} active GPU session(s) and cannot run {assigned} manual shards (Kaggle cap is 2 concurrent GPU sessions).",
                        }

            R = len(shards_info)
            total_units = sum(s["count"] for s in shards_info)
            workload_type = "manual_range"
            plan = [
                {
                    "account": acc,
                    "slots": sum(
                        1 for s in shards_info if s["account_username"] == acc
                    ),
                    "busy": busy.get(acc, 0),
                }
                for acc in accounts
            ]

        else:
            plan = cls._build_runner_plan(accounts, sessions_map, accelerator, busy)
            runners: list[dict[str, Any]] = []
            for p in plan:
                for _ in range(p["slots"]):
                    runners.append({"account": p["account"]})

            R = len(runners)
            if R == 0:
                detail = ", ".join(f"@{p['account']}: {p['busy']} active" for p in plan)
                return {
                    "success": False,
                    "error": f"No free GPU session slots. Active sessions - {detail}. "
                    "Stop existing runs or wait for them to finish.",
                }

            if total_items < R:
                return {
                    "success": False,
                    "error": f"Cannot split {total_items} items across {R} runners (fewer items than shards).",
                }

            workload_type = "range"
            total_units = total_items
            chunk_size = total_units // R
            remainder = total_units % R

            shards_info = []
            current_start = start_offset
            for i, runner in enumerate(runners):
                extra = 1 if i < remainder else 0
                current_chunk = chunk_size + extra
                current_end = current_start + current_chunk
                shards_info.append(
                    {
                        "shard_index": i,
                        "account_username": runner["account"],
                        "start_index": current_start,
                        "end_index": current_end,
                        "count": current_chunk,
                    }
                )
                current_start = current_end

        runtime_budgets: dict[str, int | None] = {}
        if is_gpu_accelerator(accelerator):
            new_sessions: dict[str, int] = {}
            for s in shards_info:
                acc = s["account_username"]
                new_sessions[acc] = new_sessions.get(acc, 0) + 1

            async def _budget_for(acc: str):
                concurrent = busy.get(acc, 0) + new_sessions.get(acc, 0)
                return (
                    acc,
                    concurrent,
                    await AccountManager.gpu_runtime_budget_minutes(acc, concurrent),
                )

            results = await asyncio.gather(
                *(_budget_for(a) for a in accounts), return_exceptions=True
            )
            for res in results:
                if isinstance(
                    res, Exception
                ):
                    logger.warning(f"Quota budget lookup failed: {res}")
                    continue
                acc, concurrent, budget = res
                runtime_budgets[acc] = budget
                if budget:
                    logger.info(
                        f"Quota-aware runtime cap for @{acc}: MAX_RUNTIME_MINUTES="
                        f"{budget} ({concurrent} concurrent GPU session(s))"
                    )
        for p in plan:
            p["runtime_budget_minutes"] = runtime_budgets.get(p["account"])

        from database import get_active_runs as db_active_runs

        active_refs = {r["kernel_ref"] for r in db_active_runs()}
        planned_conflicts = []
        for s in shards_info:
            shard_title = cls._shard_title(base_title, s["shard_index"], R)
            ref = f"{s['account_username']}/{KaggleService.sanitize_slug(shard_title[:50])}"
            if ref in active_refs:
                planned_conflicts.append(ref)
        if planned_conflicts:
            return {
                "success": False,
                "status": "conflict",
                "error": (
                    "Kernel(s) already active with the same title: "
                    + ", ".join(sorted(set(planned_conflicts)))
                    + ". Use a different base title or stop those runs first."
                ),
            }

        create_distributed_workload(
            {
                "id": workload_id,
                "title": base_title,
                "workload_type": workload_type,
                "total_units": total_units,
                "accounts_used": json.dumps(
                    {
                        "accounts": list(dict.fromkeys(accounts)),
                        "runners": [
                            {
                                "account": s["account_username"],
                                "shard_index": s["shard_index"],
                            }
                            for s in shards_info
                        ],
                        "sessions_per_account": sessions_map,
                        "is_manual": bool(manual_shards),
                    }
                ),
                "created_at": utcnow_iso(),
                "status": "running",
            }
        )

        async def launch_shard(shard: dict[str, Any]):
            idx = shard["shard_index"]
            account = shard["account_username"]
            shard_title = cls._shard_title(base_title, idx, R)

            injected_code = cls.inject_shard_config_into_notebook(
                code_content=code_content,
                filename=filename,
                shard_id=idx,
                total_shards=R,
                start_index=shard["start_index"],
                end_index=shard["end_index"],
                total_items=total_units,
                custom_params=shard.get("custom_params"),
            )

            budget = runtime_budgets.get(account)
            shard_env = dict(env_vars or {})
            if budget and "MAX_RUNTIME_MINUTES" not in shard_env:
                shard_env["MAX_RUNTIME_MINUTES"] = str(budget)

            result = await KaggleService.push_kernel(
                account_username=account,
                title=shard_title,
                code_content=injected_code,
                filename=filename,
                accelerator=accelerator,
                enable_internet=enable_internet,
                is_trial=is_trial,
                timeout_seconds=timeout_seconds,
                env_vars=shard_env or None,
                workload_id=workload_id,
                shard_index=idx,
                total_shards=R,
            )
            return {
                "shard_index": idx,
                "account": account,
                "range": [shard["start_index"], shard["end_index"]],
                "count": shard["count"],
                "runtime_budget_minutes": budget,
                "push_result": result,
            }

        by_account: dict[str, list[dict[str, Any]]] = {}
        for s in shards_info:
            by_account.setdefault(s["account_username"], []).append(s)

        stagger_seconds = int(os.getenv("INTER_PUSH_STAGGER_SECONDS", "20"))

        async def launch_account_group(acc: str, group: list[dict[str, Any]]):
            out = []
            for j, s in enumerate(group):
                if j > 0 and stagger_seconds > 0:
                    await asyncio.sleep(
                        stagger_seconds
                    )
                s = dict(s)
                s["account_username"] = AccountManager.resolve_effective_username(
                    s["account_username"]
                )
                out.append(await launch_shard(s))
            return out

        grouped = await asyncio.gather(
            *[launch_account_group(acc, group) for acc, group in by_account.items()],
            return_exceptions=True,
        )

        processed_results = []
        for group_result in grouped:
            if isinstance(group_result, Exception):
                processed_results.append({"error": str(group_result)})
                continue
            for r in group_result:
                processed_results.append(
                    r if not isinstance(r, Exception) else {"error": str(r)}
                )

        pushed_ok = sum(
            1
            for r in processed_results
            if isinstance(r, dict) and r.get("push_result", {}).get("success")
        )
        if pushed_ok == R:
            final_status = "dispatched"
        elif pushed_ok > 0:
            final_status = "partial"
        else:
            final_status = "failed"
        update_workload_status(workload_id, final_status)

        return {
            "success": pushed_ok > 0,
            "workload_id": workload_id,
            "base_title": base_title,
            "total_units": total_units,
            "total_shards": R,
            "sessions_per_account": sessions_map,
            "runner_plan": plan,
            "shards_pushed": pushed_ok,
            "status": final_status,
            "shards": processed_results,
        }
