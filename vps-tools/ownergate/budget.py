"""Resource probing, task tier classification, and dynamic concurrency budgets for OwnerGate."""

import os
import re
from pathlib import Path

MAX_ACTIVE_HARD = 6
MAX_BROWSER_ACTIVE = 2

TIER_WEIGHT = {"cli": 1, "browser": 2, "heavy": 3}
TIER_LABEL = {"cli": "轻型命令", "browser": "浏览器操作", "heavy": "重型任务"}

BROWSER_TEXT_RE = re.compile(
    r"浏览器|网页|页面|扫码|截图|画面|桌面|点击|表单|验证码|前端|后台登录|console|chrome|chromium|playwright|vnc|novnc",
    re.I,
)
HEAVY_TEXT_RE = re.compile(
    r"全量测试|全量单测|构建镜像|编译|压测|批量导出|docker|重型",
    re.I,
)
GUI_CMD_RE = re.compile(
    r"(?:^|/|\b)(?:google-chrome(?:-stable)?|chromium(?:-browser)?|ownerbox-chrome|playwright|xdotool|xclip|xsel|firefox)\b|"
    r":9222\b|--remote-debugging-port|chromium\.connect_over_cdp",
    re.I,
)

BOX_CGROUP = Path(os.environ.get("OWNERGATE_BOX_CGROUP", "/sys/fs/cgroup/ownerbox.slice"))


def infer_tier(fields, requested=None):
    """Return normalized task tier ('cli', 'browser', 'heavy')."""
    if isinstance(requested, str):
        val = requested.strip().lower()
        if val in TIER_WEIGHT:
            return val
    combined = " ".join(str(fields.get(k) or "") for k in ("title", "do", "why"))
    if BROWSER_TEXT_RE.search(combined):
        return "browser"
    if HEAVY_TEXT_RE.search(combined):
        return "heavy"
    return "cli"


def command_needs_gui(argv):
    """Return True when a command likely needs the X11 desktop or Chrome CDP."""
    return bool(GUI_CMD_RE.search(" ".join(argv)))


def _read_int(path):
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
        return int(raw) if raw.isdigit() else None
    except OSError:
        return None


def used_bytes(cgroup):
    """Memory in use without the file cache that the kernel gives back at once, or None."""
    current = _read_int(Path(cgroup) / "memory.current")
    if current is None:
        return None
    try:
        for line in (Path(cgroup) / "memory.stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("inactive_file "):
                return max(0, current - int(line.split()[1]))
    except (OSError, ValueError):
        pass
    return current


def _read_psi_full_avg10(path):
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.startswith("full "):
                for tok in line.split():
                    if tok.startswith("avg10="):
                        return float(tok.split("=", 1)[1])
    except (OSError, ValueError):
        pass
    return 0.0


def _read_meminfo():
    mem_avail_mb = 4096
    swap_total_kb = 0
    swap_free_kb = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    mem_avail_mb = int(line.split()[1]) // 1024
                elif line.startswith("SwapTotal:"):
                    swap_total_kb = int(line.split()[1])
                elif line.startswith("SwapFree:"):
                    swap_free_kb = int(line.split()[1])
    except (OSError, ValueError):
        pass
    swap_ratio = ((swap_total_kb - swap_free_kb) / swap_total_kb) if swap_total_kb > 0 else 0.0
    return mem_avail_mb, swap_ratio


def _read_box_cgroup(box_cgroup):
    box_headroom_mb = 2200
    psi_full = 0.0
    if box_cgroup and Path(box_cgroup).is_dir():
        cur = used_bytes(box_cgroup)
        high = _read_int(Path(box_cgroup) / "memory.high")
        mmax = _read_int(Path(box_cgroup) / "memory.max")
        limits = [x for x in (high, mmax) if x is not None]
        if cur is not None and limits:
            box_headroom_mb = max(0, (min(limits) - cur) // (1024 * 1024))
        psi_full = _read_psi_full_avg10(Path(box_cgroup) / "memory.pressure")
    return box_headroom_mb, psi_full


def probe_resources(box_cgroup=BOX_CGROUP):
    """Read live host + ownerbox.slice memory, PSI, swap and load metrics."""
    mem_avail_mb, swap_ratio = _read_meminfo()
    box_headroom_mb, box_psi = _read_box_cgroup(box_cgroup)
    psi_full = max(_read_psi_full_avg10("/proc/pressure/memory"), box_psi)
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        load1 = 0.0
    return {
        "mem_avail_mb": mem_avail_mb,
        "box_headroom_mb": box_headroom_mb,
        "psi_full_avg10": round(psi_full, 2),
        "swap_ratio": round(swap_ratio, 3),
        "load1": round(load1, 2),
        "ncpu": os.cpu_count() or 4,
    }


def compute_budget(metrics):
    """Map live resource metrics to dynamic concurrency budget with hard safety caps."""
    mem = metrics["mem_avail_mb"]
    box_hr = metrics["box_headroom_mb"]
    psi = metrics["psi_full_avg10"]
    swap = metrics["swap_ratio"]
    load1 = metrics["load1"]
    ncpu = max(1, metrics["ncpu"])

    if psi >= 15.0 or mem < 1536 or box_hr < 384 or swap >= 0.75:
        return {"pressure": "high", "budget_weight": 2, "max_active": 1, "max_browser": 1}
    if psi >= 8.0 or mem < 2800 or box_hr < 800 or load1 >= ncpu * 0.75:
        return {"pressure": "medium", "budget_weight": 3, "max_active": 3, "max_browser": 1}
    return {
        "pressure": "low",
        "budget_weight": 6,
        "max_active": MAX_ACTIVE_HARD,
        "max_browser": MAX_BROWSER_ACTIVE,
    }
