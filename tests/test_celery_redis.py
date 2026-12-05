import asyncio
import importlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import redis

TEST_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TEST_DIR)
sys.path.insert(0, TEST_DIR)
sys.path.insert(0, os.path.join(REPO_ROOT, "app"))

DATA_TMP = None
_PREV_DATA_DIR = None
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


def _redis_reachable() -> bool:
    try:
        c = redis.Redis.from_url(TEST_REDIS_URL, socket_connect_timeout=1)
        ok = bool(c.ping())
        c.close()
        return ok
    except Exception:
        return False


def setUpModule():
    global DATA_TMP, _PREV_DATA_DIR
    _PREV_DATA_DIR = os.environ.get("AUTOMATION_DATA_DIR")
    DATA_TMP = tempfile.mkdtemp(prefix="celery_redis_")
    os.environ["AUTOMATION_DATA_DIR"] = DATA_TMP


def tearDownModule():
    if _PREV_DATA_DIR is not None:
        os.environ["AUTOMATION_DATA_DIR"] = _PREV_DATA_DIR
    else:
        os.environ.pop("AUTOMATION_DATA_DIR", None)
    import config
    import database
    from services.redis_client import reset_redis_client

    reset_redis_client()
    importlib.reload(config)
    importlib.reload(database)
    if DATA_TMP and os.path.isdir(DATA_TMP):
        shutil.rmtree(DATA_TMP, ignore_errors=True)


class TestRedisFallback(unittest.TestCase):
    def test_redis_fallback_when_unset(self):
        import config
        from services.redis_client import (
            distributed_lock,
            get_redis,
            reset_redis_client,
        )

        reset_redis_client()
        with mock.patch.object(config, "REDIS_URL", ""):
            self.assertIsNone(get_redis())
            self.assertFalse(config.is_celery_enabled())
            with distributed_lock("fallback_test", blocking=False) as acquired:
                self.assertTrue(acquired)

    def test_http_fallbacks_when_redis_disabled(self):
        import config
        import database as db
        import main
        import services.kaggle_outputs as ko
        from fastapi.testclient import TestClient
        from services.redis_client import reset_redis_client

        reset_redis_client()
        db.init_db()
        db.create_run_record(
            {
                "id": "run_fb_1",
                "account_username": "u_fb",
                "kernel_slug": "kfb",
                "kernel_ref": "u_fb/kfb",
                "title": "Fallback Pull",
                "code_file": "main.py",
                "accelerator": "none",
                "enable_internet": 1,
                "is_trial": 0,
                "timeout_seconds": 300,
                "status": "complete",
                "status_message": "",
                "start_time": "2026-12-05T00:00:00+00:00",
                "kaggle_url": "https://www.kaggle.com/code/u_fb/kfb",
                "workload_id": None,
                "shard_index": None,
                "total_shards": None,
                "log_file": "",
            }
        )
        out_dir = Path(DATA_TMP) / "outputs" / "run_fb_1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "out.txt").write_text("ok", encoding="utf-8")

        async def fake_download(*_args, **_kwargs):
            return out_dir, 1, []

        with (
            mock.patch.object(config, "REDIS_URL", ""),
            mock.patch.object(main, "APP_AUTH_TOKEN", ""),
            mock.patch.object(
                ko, "download_latest_outputs", staticmethod(fake_download)
            ),
        ):
            client = TestClient(main.app)
            r_task = client.get("/api/tasks/any-id")
            self.assertEqual(r_task.status_code, 503)

            r_pull = client.post("/api/runs/run_fb_1/files/pull?async=true")
            self.assertEqual(r_pull.status_code, 200, r_pull.text)
            body = r_pull.json()
            self.assertTrue(body["success"])
            self.assertNotIn("queued", body)


@unittest.skipUnless(
    _redis_reachable(),
    "Redis not reachable on 127.0.0.1:6379; start with docker compose up -d redis",
)
class TestCeleryRedisIntegration(unittest.TestCase):
    def setUp(self):
        import config
        import database as db
        from services.redis_client import get_redis, reset_redis_client
        from services.session_monitor import SessionMonitor

        self._prev_url = config.REDIS_URL
        config.REDIS_URL = TEST_REDIS_URL
        reset_redis_client()
        r = get_redis()
        assert r is not None
        r.flushdb()
        SessionMonitor._quota_cache.clear()
        importlib.reload(db)
        db.init_db()

    def tearDown(self):
        import config
        from services.redis_client import get_redis, reset_redis_client
        from services.session_monitor import SessionMonitor

        r = get_redis()
        if r is not None:
            r.flushdb()
        reset_redis_client()
        config.REDIS_URL = self._prev_url
        SessionMonitor._quota_cache.clear()

    def test_quota_cache_shared_and_invalidated_in_redis(self):
        import database as db
        import services.account_manager as am
        from services.redis_client import get_redis
        from services.session_monitor import SessionMonitor

        db.save_account("1", "u_cache", "tok_1")
        calls = 0

        async def fake_fetch(user):
            nonlocal calls
            calls += 1
            return {"gpu": {"used": 30.0, "limit": 30.0}}

        with mock.patch.object(am.AccountManager, "fetch_quota", staticmethod(fake_fetch)):
            exhausted = asyncio.run(SessionMonitor._gpu_quota_exhausted("u_cache"))
            self.assertTrue(exhausted)
            self.assertEqual(calls, 1)

            SessionMonitor._quota_cache.clear()
            exhausted_from_redis = asyncio.run(
                SessionMonitor._gpu_quota_exhausted("u_cache")
            )
            self.assertTrue(exhausted_from_redis)
            self.assertEqual(calls, 1)

            r = get_redis()
            self.assertIsNotNone(r.get("quota:u_cache"))
            self.assertGreater(r.ttl("quota:u_cache"), 0)

            asyncio.run(am.AccountManager.refresh_account_quota("u_cache"))
            self.assertIsNone(r.get("quota:u_cache"))
            self.assertEqual(calls, 2)

    def test_distributed_lock_and_beat_tasks_eager(self):
        from services.redis_client import distributed_lock
        from services.session_monitor import SessionMonitor

        from app import tasks
        from app.celery_app import celery_app

        with distributed_lock("account_push:u_lock", ttl_seconds=10, blocking=False) as first:
            self.assertTrue(first)
            with distributed_lock(
                "account_push:u_lock", ttl_seconds=10, blocking=False
            ) as second:
                self.assertFalse(second)

        with distributed_lock("account_push:u_lock", ttl_seconds=10, blocking=False) as third:
            self.assertTrue(third)

        prev_eager = celery_app.conf.task_always_eager
        celery_app.conf.task_always_eager = True
        try:
            check_mock = mock.AsyncMock(return_value=None)
            reap_mock = mock.AsyncMock(return_value=None)
            with (
                mock.patch.object(SessionMonitor, "check_active_sessions", check_mock),
                mock.patch.object(SessionMonitor, "reap_stale_cancelling_runs", reap_mock),
            ):
                res1 = tasks.monitor_active_sessions.apply().get()
                res2 = tasks.reap_cancelling_runs.apply().get()
            self.assertEqual(res1, {"success": True})
            self.assertEqual(res2, {"success": True})
            check_mock.assert_awaited_once_with(reap_cancelling=False)
            reap_mock.assert_awaited_once()
        finally:
            celery_app.conf.task_always_eager = prev_eager

    def test_async_pull_outputs_and_task_status_endpoint(self):
        import database as db
        import main
        import services.kaggle_outputs as ko
        from fastapi.testclient import TestClient

        from app.celery_app import celery_app

        db.create_run_record(
            {
                "id": "run_async_1",
                "account_username": "u_pull",
                "kernel_slug": "k1",
                "kernel_ref": "u_pull/k1",
                "title": "Pull Test",
                "code_file": "main.py",
                "accelerator": "none",
                "enable_internet": 1,
                "is_trial": 0,
                "timeout_seconds": 300,
                "status": "complete",
                "status_message": "",
                "start_time": "2026-12-05T00:00:00+00:00",
                "kaggle_url": "https://www.kaggle.com/code/u_pull/k1",
                "workload_id": None,
                "shard_index": None,
                "total_shards": None,
                "log_file": "",
            }
        )

        out_dir = Path(DATA_TMP) / "outputs" / "run_async_1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "result.json").write_text("{}", encoding="utf-8")

        async def fake_download(*_args, **_kwargs):
            return out_dir, 3, []

        prev_eager = celery_app.conf.task_always_eager
        prev_store = celery_app.conf.task_store_eager_result
        prev_broker = celery_app.conf.broker_url
        prev_backend = celery_app.conf.result_backend
        celery_app.conf.task_always_eager = True
        celery_app.conf.task_store_eager_result = True
        celery_app.conf.broker_url = TEST_REDIS_URL
        celery_app.conf.result_backend = TEST_REDIS_URL

        try:
            with (
                mock.patch.object(main, "APP_AUTH_TOKEN", ""),
                mock.patch.object(
                    ko, "download_latest_outputs", staticmethod(fake_download)
                ),
            ):
                client = TestClient(main.app)
                r = client.post("/api/runs/run_async_1/files/pull?async=true")
                self.assertEqual(r.status_code, 202, r.text)
                body = r.json()
                self.assertTrue(body["queued"])
                task_id = body["task_id"]

                status_resp = client.get(f"/api/tasks/{task_id}")
                self.assertEqual(status_resp.status_code, 200, status_resp.text)
                st = status_resp.json()
                self.assertEqual(st["state"], "SUCCESS")
                self.assertTrue(st["ready"])
                self.assertEqual(st["result"]["used_version"], 3)

                health = client.get("/api/health").json()
                self.assertTrue(health["redis_connected"])
                self.assertTrue(health["celery_enabled"])
        finally:
            celery_app.conf.task_always_eager = prev_eager
            celery_app.conf.task_store_eager_result = prev_store
            celery_app.conf.broker_url = prev_broker
            celery_app.conf.result_backend = prev_backend

    def test_async_distributed_lock_serializes_concurrent_gpu_work(self):
        from services.redis_client import async_distributed_lock

        active = 0
        max_active = 0
        order: list[str] = []

        async def worker(label: str):
            nonlocal active, max_active
            async with async_distributed_lock(
                "account_push:concurrent_u", ttl_seconds=10, blocking_timeout=5.0
            ) as acquired:
                self.assertTrue(acquired)
                active += 1
                max_active = max(max_active, active)
                order.append(f"start:{label}")
                await asyncio.sleep(0.08)
                order.append(f"end:{label}")
                active -= 1

        async def run_both():
            await asyncio.gather(worker("a"), worker("b"))

        asyncio.run(run_both())
        self.assertEqual(max_active, 1)
        self.assertEqual(len(order), 4)
        self.assertTrue(order[1].startswith("end:"))

    def test_runs_launch_json_and_distributor_with_redis_locks(self):
        import database as db
        import routers.runs as runs_router
        import services.account_manager as am
        import services.availability as avail
        import services.kaggle_service as ks
        import services.workload_distributor as wd

        for i, acc in enumerate(("a_acc", "b_acc"), start=1):
            db.save_account(f"lock_acc_{i}", acc, f"tok_{i}")

        async def fake_busy(accounts, is_gpu):
            return {a: 0 for a in accounts}

        async def fake_reclaim(accounts):
            return {"cancelled": [], "already_free": [], "warnings": []}

        async def fake_budget(acc, concurrent):
            return None

        async def fake_push(**kwargs):
            await asyncio.sleep(0.02)
            return {
                "success": True,
                "run_id": f"run_{kwargs['account_username']}",
                "kernel_ref": f"{kwargs['account_username']}/s",
            }

        with (
            mock.patch.object(avail, "live_busy_sessions", staticmethod(fake_busy)),
            mock.patch.object(
                wd.WorkloadDistributor, "reclaim_slots", staticmethod(fake_reclaim)
            ),
            mock.patch.object(
                am.AccountManager, "gpu_runtime_budget_minutes", staticmethod(fake_budget)
            ),
            mock.patch.object(ks.KaggleService, "push_kernel", staticmethod(fake_push)),
        ):
            payload = runs_router.LaunchRunJSONRequest(
                account_username="a_acc",
                title="Concurrent GPU",
                code_content="print(1)",
                filename="run.py",
                accelerator="nvidia-tesla-t4-x2",
            )

            async def fire_two_launches():
                return await asyncio.gather(
                    runs_router.launch_run_json(payload),
                    runs_router.launch_run_json(payload),
                )

            res_pair = asyncio.run(fire_two_launches())
            self.assertTrue(all(r["success"] for r in res_pair), res_pair)

            dist_res = asyncio.run(
                wd.WorkloadDistributor.distribute_and_launch(
                    base_title="SortedLocks",
                    code_content="print(1)",
                    filename="run.py",
                    accounts=["b_acc", "a_acc"],
                    total_items=20,
                    accelerator="nvidia-tesla-t4-x2",
                    sessions_per_account=1,
                )
            )
            self.assertTrue(dist_res["success"], dist_res)
            self.assertEqual(dist_res["shards_pushed"], 2)


if __name__ == "__main__":
    unittest.main()
