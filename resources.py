"""Resource governor: decide whether the machine can afford another program.

`decide_launch` is pure (takes a snapshot) so the policy is testable; the
psutil-backed helpers below it gather the real numbers.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

import psutil

MB = 1024 * 1024


@dataclass(frozen=True)
class Limits:
    # Soft tier: headroom a heavy app (browser, IDE, Office, game) needs to start
    # without pushing Windows into hard paging.
    min_free_mb: int = int(os.environ.get("WINFRAME_MIN_FREE_MB", 1500))
    max_mem_percent: float = float(os.environ.get("WINFRAME_MAX_MEM_PERCENT", 88))
    # Hard tier: below this even a light app (Notepad, Calculator) is refused.
    hard_min_free_mb: int = int(os.environ.get("WINFRAME_HARD_MIN_FREE_MB", 600))
    hard_max_mem_percent: float = float(os.environ.get("WINFRAME_HARD_MAX_MEM_PERCENT", 95))
    max_cpu_percent: float = float(os.environ.get("WINFRAME_MAX_CPU_PERCENT", 92))
    max_own_apps: int = int(os.environ.get("WINFRAME_MAX_APPS", 8))


# Apps cheap enough (<~100 MB) to open even when RAM is tight.
LIGHT_APPS = frozenset({
    "notepad", "calc", "calculator", "mspaint", "explorer", "cmd", "powershell",
    "pwsh", "wt", "taskmgr", "snippingtool", "charmap", "control", "regedit",
    "write", "wordpad", "magnify", "osk", "resmon", "perfmon", "msinfo32",
})


def is_light(target: str) -> bool:
    """Heavy unless known cheap: unknown programs are assumed to be expensive."""
    t = target.strip().strip('"').lower()
    if t.startswith(("ms-settings:", "http://", "https://", "mailto:")):
        return True  # settings pages / a tab in an already-running browser
    stem = os.path.splitext(os.path.basename(t))[0]
    if stem in LIGHT_APPS:
        return True
    # A folder opens in Explorer, which is already running.
    return os.path.isdir(t)


@dataclass(frozen=True)
class Snapshot:
    free_mb: int
    mem_percent: float
    cpu_percent: float
    own_app_count: int


@dataclass
class LaunchDecision:
    ok: bool
    problems: list[str] = field(default_factory=list)


def decide_launch(snap: Snapshot, limits: Limits, heavy: bool = True) -> LaunchDecision:
    problems = []
    floor = limits.min_free_mb if heavy else limits.hard_min_free_mb
    ceiling = limits.max_mem_percent if heavy else limits.hard_max_mem_percent
    kind = "heavy app" if heavy else "light app"
    if snap.free_mb < floor:
        problems.append(f"only {snap.free_mb} MB RAM free ({kind} needs {floor} MB)")
    if snap.mem_percent > ceiling:
        problems.append(f"RAM {snap.mem_percent:.0f}% used ({kind} ceiling {ceiling:.0f}%)")
    if snap.cpu_percent > limits.max_cpu_percent:
        problems.append(f"CPU {snap.cpu_percent:.0f}% busy (ceiling {limits.max_cpu_percent:.0f}%)")
    if snap.own_app_count >= limits.max_own_apps:
        problems.append(f"Claude already has {snap.own_app_count} apps open (cap {limits.max_own_apps})")
    return LaunchDecision(ok=not problems, problems=problems)


def snapshot(own_app_count: int) -> Snapshot:
    vm = psutil.virtual_memory()
    return Snapshot(
        free_mb=int(vm.available / MB),
        mem_percent=vm.percent,
        cpu_percent=psutil.cpu_percent(interval=0.5),
        own_app_count=own_app_count,
    )


def system_report() -> dict:
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    disk = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
    battery = psutil.sensors_battery()
    return {
        "cpu_percent": psutil.cpu_percent(interval=0.5),
        "cpu_cores": psutil.cpu_count(),
        "ram_total_mb": int(vm.total / MB),
        "ram_free_mb": int(vm.available / MB),
        "ram_percent": vm.percent,
        "pagefile_percent": sw.percent,
        "system_disk_free_gb": round(disk.free / 1024**3, 1),
        "battery": None if battery is None else {
            "percent": battery.percent, "plugged_in": battery.power_plugged,
        },
    }


def top_processes(limit: int = 15) -> list[dict]:
    """Aggregate by executable name — Chrome/Edge spawn dozens of children."""
    agg: dict[str, dict] = {}
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            name = p.info["name"] or "?"
            rss = p.info["memory_info"].rss if p.info["memory_info"] else 0
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        entry = agg.setdefault(name, {"name": name, "processes": 0, "memory_mb": 0})
        entry["processes"] += 1
        entry["memory_mb"] += rss // MB
    return sorted(agg.values(), key=lambda e: e["memory_mb"], reverse=True)[:limit]
