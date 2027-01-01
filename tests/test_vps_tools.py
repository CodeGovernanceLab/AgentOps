"""Offline unit tests for vps-tools (ownergate, owner-request, smart-run)."""

import importlib.machinery
import importlib.util
import os
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel_path: str):
    path = str(ROOT / rel_path)
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ownergate = _load("vps_ownergate", "vps-tools/ownergate/ownergate.py")
owner_request = _load("vps_owner_request", "vps-tools/ownergate/owner-request")
smart_run = _load("vps_smart_run", "vps-tools/smart-run")


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.next_id = 100

    def call(self, method, timeout=15, **params):
        self.calls.append((method, params))
        if method == "sendMessage":
            self.next_id += 1
            return {"message_id": self.next_id}
        return True


class FakeBox:
    def __init__(self):
        self.opened_count = 0
        self.closed_count = 0
        self.gui_started_count = 0
        self.ended_tasks = []
        self.alive_map = {}
        self.procs = []

    def open(self):
        self.opened_count += 1
        return True

    def start_gui(self):
        self.gui_started_count += 1
        return "Ab12Cd34"

    def end_task(self, task_id):
        self.ended_tasks.append(task_id)
        return True

    def task_alive(self, task_id):
        return self.alive_map.get(task_id, False)

    def processes(self):
        return list(self.procs)

    def close(self):
        self.closed_count += 1
        return True

    def address(self):
        return "tailscale-host.example"


def sample_fields(
    title="核对日报并发布",
    do="查看今早日报发送结果并触发一次流程",
    why="确认账户状态正常",
    worst="不改配置只读查看",
):
    return {"title": title, "do": do, "why": why, "worst": worst}


class TestOwnerGate(unittest.TestCase):
    def make_gate(self, metrics=None):
        self.now = 1_000_000.0
        self.metrics = metrics or {
            "mem_avail_mb": 5200,
            "box_headroom_mb": 2000,
            "psi_full_avg10": 0.5,
            "swap_ratio": 0.02,
            "load1": 0.4,
            "ncpu": 7,
        }
        self.tg = FakeTelegram()
        self.box = FakeBox()
        gate = ownergate.Gate(
            self.tg,
            self.box,
            owner_id=12345,
            clock=lambda: self.now,
            resource_probe=lambda: dict(self.metrics),
        )
        gate.open_card = Path(tempfile.mkdtemp()) / "open_card"
        return gate

    def approve(self, gate, task_id):
        return gate._decide("yes", gate.pending[task_id]["nonce"])

    def test_tier_inference(self):
        self.assertEqual(ownergate.infer_tier(sample_fields()), "cli")
        self.assertEqual(ownergate.infer_tier(sample_fields(do="打开浏览器登录后台并截图核对表单")), "browser")
        self.assertEqual(ownergate.infer_tier(sample_fields(do="运行全量测试并构建镜像")), "heavy")
        self.assertEqual(ownergate.infer_tier(sample_fields(), requested="browser"), "browser")

    def test_dynamic_budget_levels(self):
        low = ownergate.compute_budget(
            {"mem_avail_mb": 5000, "box_headroom_mb": 1800, "psi_full_avg10": 1.0, "swap_ratio": 0.05, "load1": 1.0, "ncpu": 7}
        )
        self.assertEqual((low["pressure"], low["budget_weight"], low["max_active"]), ("low", 6, 6))

        med = ownergate.compute_budget(
            {"mem_avail_mb": 2400, "box_headroom_mb": 1000, "psi_full_avg10": 2.0, "swap_ratio": 0.1, "load1": 1.0, "ncpu": 7}
        )
        self.assertEqual((med["pressure"], med["budget_weight"], med["max_active"]), ("medium", 3, 3))

        high = ownergate.compute_budget(
            {"mem_avail_mb": 1200, "box_headroom_mb": 200, "psi_full_avg10": 18.0, "swap_ratio": 0.8, "load1": 5.0, "ncpu": 7}
        )
        self.assertEqual((high["pressure"], high["budget_weight"], high["max_active"]), ("high", 2, 1))

    def test_lazy_gui_for_cli_and_command_upgrade(self):
        gate = self.make_gate()
        r1 = gate.request(sample_fields())
        self.assertEqual(r1["tier"], "cli")
        self.assertEqual(self.approve(gate, r1["id"]), "已同意")
        self.assertEqual(self.box.opened_count, 1)
        self.assertEqual(self.box.gui_started_count, 0)

        ok, err = gate.begin_command(r1["id"], ["gh", "run", "list"])
        self.assertTrue(ok, err)
        gate.end_command(r1["id"])
        self.assertEqual(self.box.gui_started_count, 0)

        ok, err = gate.begin_command(r1["id"], ["node", "-e", "chromium.connect_over_cdp('http://localhost:9222')"])
        self.assertTrue(ok, err)
        gate.end_command(r1["id"])
        self.assertEqual(self.box.gui_started_count, 1)
        self.assertTrue(gate.gui_active)
        self.assertEqual(gate.grants[r1["id"]]["tier"], "browser")

    def test_queue_on_capacity_and_auto_promote(self):
        gate = self.make_gate(
            {"mem_avail_mb": 2200, "box_headroom_mb": 1000, "psi_full_avg10": 2.0, "swap_ratio": 0.1, "load1": 1.0, "ncpu": 7}
        )
        ids = [gate.request(sample_fields(title=f"任务{n}"))["id"] for n in ("一", "二", "三", "四")]
        for tid in ids[:3]:
            self.assertEqual(self.approve(gate, tid), "已同意")
        self.assertEqual(self.approve(gate, ids[3]), "已同意，排队等待空位")
        self.assertEqual(gate.status(ids[3])["state"], "queued")

        self.now += 600
        gate.finish(ids[0], "核对完成")
        self.assertEqual(gate.status(ids[3])["state"], "approved")
        self.assertEqual(gate.grants[ids[3]]["until"], self.now + ownergate.UNLOCK_SECONDS)
        self.assertEqual(self.box.closed_count, 0)

    def test_browser_cap_does_not_starve_cli(self):
        gate = self.make_gate()
        b1 = gate.request(sample_fields(title="浏览器一"), tier="browser")["id"]
        b2 = gate.request(sample_fields(title="浏览器二"), tier="browser")["id"]
        b3 = gate.request(sample_fields(title="浏览器三"), tier="browser")["id"]
        c1 = gate.request(sample_fields(title="轻命令一"), tier="cli")["id"]

        self.assertEqual(self.approve(gate, b1), "已同意")
        self.assertEqual(self.approve(gate, b2), "已同意")
        self.assertEqual(self.approve(gate, b3), "已同意，排队等待空位")
        self.assertEqual(self.approve(gate, c1), "已同意")
        gate.finish(b1, "浏览器任务一完成")
        self.assertEqual(gate.status(b3)["state"], "approved")

    def test_single_active_with_queue_promotes_without_lock(self):
        gate = self.make_gate(
            {"mem_avail_mb": 1200, "box_headroom_mb": 300, "psi_full_avg10": 18.0, "swap_ratio": 0.2, "load1": 2.0, "ncpu": 7}
        )
        t1 = gate.request(sample_fields(title="任务一"))["id"]
        t2 = gate.request(sample_fields(title="任务二"))["id"]
        self.assertEqual(self.approve(gate, t1), "已同意")
        self.assertEqual(self.approve(gate, t2), "已同意，排队等待空位")

        gate.finish(t1, "完成")
        self.assertEqual(self.box.closed_count, 0)
        self.assertEqual(gate.status(t2)["state"], "approved")

        gate.finish(t2, "完成")
        self.assertEqual(self.box.closed_count, 1)
        self.assertIsNone(gate.opened)

    def test_idle_reaping_respects_background_processes(self):
        gate = self.make_gate()
        t1 = gate.request(sample_fields(title="空闲任务"))["id"]
        self.approve(gate, t1)

        self.box.alive_map[t1] = True
        self.now += ownergate.IDLE_TIMEOUT_SECONDS + 5
        gate.tick()
        self.assertEqual(gate.status(t1)["state"], "approved")

        self.box.alive_map[t1] = False
        self.now += 305
        gate.tick()
        self.assertEqual(gate.status(t1)["state"], "locked")
        self.assertIsNone(gate.opened)

    def test_cancel_queued_and_lock_all(self):
        gate = self.make_gate(
            {"mem_avail_mb": 1200, "box_headroom_mb": 300, "psi_full_avg10": 18.0, "swap_ratio": 0.2, "load1": 1.0, "ncpu": 7}
        )
        t1 = gate.request(sample_fields(title="任务一"))["id"]
        t2 = gate.request(sample_fields(title="任务二"))["id"]
        t3 = gate.request(sample_fields(title="任务三"))["id"]
        self.approve(gate, t1)
        self.approve(gate, t2)
        self.approve(gate, t3)

        self.assertTrue(gate._cancel_queued(t2))
        self.assertEqual(gate.status(t2)["state"], "denied")
        gate.lock("你已停止")
        self.assertEqual(gate.status(t1)["state"], "locked")
        self.assertEqual(gate.status(t3)["state"], "locked")
        self.assertEqual(len(gate.queue), 0)

    def test_pressure_relief_promotes_queue_on_tick(self):
        gate = self.make_gate(
            {"mem_avail_mb": 1200, "box_headroom_mb": 300, "psi_full_avg10": 18.0, "swap_ratio": 0.2, "load1": 1.0, "ncpu": 7}
        )
        t1 = gate.request(sample_fields(title="任务一"))["id"]
        t2 = gate.request(sample_fields(title="任务二"))["id"]
        self.approve(gate, t1)
        self.approve(gate, t2)
        self.assertEqual(gate.status(t2)["state"], "queued")

        self.metrics["mem_avail_mb"] = 5000
        self.metrics["box_headroom_mb"] = 1800
        self.metrics["psi_full_avg10"] = 1.0
        gate.tick()
        self.assertEqual(gate.status(t2)["state"], "approved")

    def test_cli_to_browser_upgrade_enforces_browser_cap_and_budget(self):
        gate = self.make_gate()
        b1 = gate.request(sample_fields(title="浏览器一"), tier="browser")["id"]
        b2 = gate.request(sample_fields(title="浏览器二"), tier="browser")["id"]
        c1 = gate.request(sample_fields(title="轻命令一"), tier="cli")["id"]
        self.assertEqual(self.approve(gate, b1), "已同意")
        self.assertEqual(self.approve(gate, b2), "已同意")
        self.assertEqual(self.approve(gate, c1), "已同意")
        gate._flush_gui_warm()

        # Upgrading c1 to browser would exceed MAX_BROWSER_ACTIVE=2 -> rejected cleanly
        ok, err = gate.begin_command(c1, ["playwright", "open", "http://localhost:9222"])
        self.assertFalse(ok)
        self.assertIn("browser task limit", err)
        self.assertEqual(gate.grants[c1]["tier"], "cli")

    def test_concurrent_gui_command_and_desktop_tap_no_deadlock(self):
        gate = self.make_gate()
        t1 = gate.request(sample_fields(title="并发桌面"))["id"]
        self.approve(gate, t1)

        entered = threading.Event()
        release = threading.Event()

        def slow_start_gui():
            entered.set()
            release.wait(timeout=2)
            return "Xy98Zw76"

        self.box.start_gui = slow_start_gui
        results = {}

        def run_cmd():
            results["cmd"] = gate.begin_command(t1, ["playwright", "test"])

        def tap_desk():
            entered.wait(timeout=2)
            gate._handle_tap({"id": "cb1", "data": f"desk:{t1}", "from": {"id": 12345}})
            results["desk"] = True

        th1 = threading.Thread(target=run_cmd)
        th2 = threading.Thread(target=tap_desk)
        th1.start()
        th2.start()
        self.assertTrue(entered.wait(timeout=2))
        release.set()
        th1.join(timeout=3)
        th2.join(timeout=3)
        self.assertFalse(th1.is_alive())
        self.assertFalse(th2.is_alive())
        self.assertEqual(results["cmd"], (True, None))
        self.assertTrue(results["desk"])
        gate.end_command(t1)


class TestLostEdits(unittest.TestCase):
    def setUp(self):
        self.telegram, self.error = FakeTelegram(), OSError("timed out")
        call = self.telegram.call

        def failing(method, timeout=15, **params):
            call(method, timeout, **params)
            if self.error:
                raise self.error

        self.telegram.call = failing
        self.cards = {"a": {"message_id": 7, "title": "标题", "details": "内容"}}
        self.messenger = ownergate.CardMessenger(self.telegram, 1, self.cards, Path("unused"))

    def texts(self):
        return [params["text"].splitlines()[1] for _, params in self.telegram.calls]

    def test_the_newest_state_is_sent_again_until_it_arrives(self):
        self.messenger.mark("a", "🔓", "使用中", [[("停止", "stop:a")]])
        self.messenger.mark("a", "✅", "已完成")
        self.messenger.retry_edits()
        self.error = None
        self.messenger.retry_edits()
        self.messenger.retry_edits()
        self.assertEqual(self.texts(), ["使用中", "已完成", "已完成", "已完成"])

    def test_a_refused_edit_is_dropped_and_retries_end(self):
        self.messenger.mark("a", "✅", "已完成")
        for _ in range(50):
            self.messenger.retry_edits()
        self.assertEqual(len(self.telegram.calls), 20)
        self.error.code = 400
        self.cards["a"] = {"message_id": 7, "title": "标题", "details": "内容"}
        self.messenger.mark("a", "✅", "已完成")
        self.assertEqual(self.messenger.unsent, {})


class TestCacheIsNotUsedMemory(unittest.TestCase):
    def test_both_tools_leave_out_the_inactive_file_cache(self):
        budget = importlib.import_module("budget")
        with tempfile.TemporaryDirectory() as folder:
            for used in (smart_run.used_bytes, budget.used_bytes):
                self.assertIsNone(used(folder))
            Path(folder, "memory.current").write_text("1000\n")
            for used in (smart_run.used_bytes, budget.used_bytes):
                self.assertEqual(used(folder), 1000)
            Path(folder, "memory.stat").write_text("anon 300\ninactive_file 600\nactive_file 100\n")
            for used in (smart_run.used_bytes, budget.used_bytes):
                self.assertEqual(used(folder), 400)
            Path(folder, "memory.stat").unlink()
            mib = 1 << 20
            Path(folder, "memory.current").write_text(str(1500 * mib))
            Path(folder, "memory.high").write_text(str(2200 * mib))
            Path(folder, "memory.stat").write_text(f"inactive_file {800 * mib}\n")
            self.assertEqual(budget.probe_resources(folder)["box_headroom_mb"], 1500)


class TestOwnerRequestCLI(unittest.TestCase):
    def test_parse_ask_with_and_without_tier(self):
        base = ["--title", "标题一二", "--do", "执行任务", "--why", "检查原因", "--worst", "无风险说明"]
        fields, tier = owner_request.parse_ask(base)
        self.assertIsNone(tier)
        self.assertEqual(fields["title"], "标题一二")

        fields2, tier2 = owner_request.parse_ask(base + ["--tier", "browser"])
        self.assertEqual(tier2, "browser")
        self.assertEqual(fields2["title"], "标题一二")
        self.assertIsNone(owner_request.parse_ask(base + ["--tier", "invalid"]))


class TestSmartRun(unittest.TestCase):
    def test_allowed_slots_and_thread_scaling(self):
        idle = {"eff_avail": 5200, "host_avail": 5200, "psi_full": 0.5, "swap_ratio": 0.02, "load1": 0.5, "ncpu": 7, "ownerbox_mem_mb": 0}
        self.assertEqual(smart_run.allowed_slots(idle, "light"), 3)
        self.assertEqual(smart_run.allowed_slots(idle, "heavy"), 3)
        self.assertEqual(smart_run.compute_thread_cap(idle, active_slots=1), 3)
        self.assertEqual(smart_run.compute_thread_cap(idle, active_slots=2), 2)
        self.assertEqual(smart_run.compute_thread_cap(idle, active_slots=3), 1)

        with_box = dict(idle, eff_avail=3200, ownerbox_mem_mb=1200)
        self.assertEqual(smart_run.allowed_slots(with_box, "heavy"), 2)
        self.assertEqual(smart_run.compute_thread_cap(with_box, active_slots=1), 2)

        tight = dict(idle, eff_avail=1600, psi_full=11.0, ownerbox_mem_mb=1500)
        self.assertEqual(smart_run.allowed_slots(tight, "heavy"), 1)
        self.assertEqual(smart_run.compute_thread_cap(tight, active_slots=1), 1)

        critical = dict(idle, eff_avail=900, psi_full=20.0)
        self.assertEqual(smart_run.allowed_slots(critical, "light"), 0)

    def test_parse_args_and_cost(self):
        self.assertEqual(smart_run.parse_args(["pytest", "-q"]), ("auto", ["pytest", "-q"]))
        self.assertEqual(smart_run.parse_args(["--cost", "light", "pytest", "tests/a.py"]), ("light", ["pytest", "tests/a.py"]))
        self.assertEqual(smart_run.parse_args(["--cost=heavy", "--", "make"]), ("heavy", ["make"]))
        self.assertEqual(smart_run.classify_cost(["ruff", "check", "."]), "light")
        self.assertEqual(smart_run.classify_cost(["pytest"]), "heavy")
        self.assertEqual(smart_run.classify_cost(["pytest"], explicit="light"), "light")

    def test_try_admit_slot_counts_higher_occupied_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            slots = [os.path.join(tmp, f"slot{i}.lock") for i in range(3)]
            adm = os.path.join(tmp, "admission.lock")
            # Occupy slot1 and slot2 while slot0 is free
            fd1 = smart_run.try_lock(slots[1])
            fd2 = smart_run.try_lock(slots[2])
            try:
                self.assertIsNotNone(fd1)
                self.assertIsNotNone(fd2)
                # Capacity dropped to 1 or 2 -> must NOT admit slot0 while 2 higher slots are busy
                self.assertIsNone(smart_run.try_admit_slot(slots, adm, n_slots=1, allow_force=False))
                self.assertIsNone(smart_run.try_admit_slot(slots, adm, n_slots=2, allow_force=False))
                # Capacity is 3 -> admits slot0 with exact active count 3
                admitted = smart_run.try_admit_slot(slots, adm, n_slots=3, allow_force=False)
                self.assertIsNotNone(admitted)
                fd0, name, active, forced = admitted
                self.assertEqual((name, active, forced), ("slot0", 3, False))
                os.close(fd0)
            finally:
                os.close(fd1)
                os.close(fd2)


if __name__ == "__main__":
    unittest.main()
