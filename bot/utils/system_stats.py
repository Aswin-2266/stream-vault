import os
import time
import shutil
import platform
import subprocess
import datetime
import config
from bot.handlers.indexer import format_size
from bot.utils.vm_leech import make_progress_bar, vm_leech_manager

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None

def format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)

def _read_proc_cpu_sample() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            line = f.readline()
        if not line.startswith("cpu "):
            return None
        nums = [int(x) for x in line.split()[1:]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        return idle, total
    except Exception:
        return None

def _get_cpu_stats() -> dict:
    cores = os.cpu_count() or 1
    percent = 0.0
    load_avg = None

    if psutil is not None:
        try:
            percent = float(psutil.cpu_percent(interval=0.2))
        except Exception:
            percent = 0.0
    else:
        s1 = _read_proc_cpu_sample()
        if s1:
            time.sleep(0.2)
            s2 = _read_proc_cpu_sample()
            if s2:
                idle_d = s2[0] - s1[0]
                total_d = s2[1] - s1[1]
                if total_d > 0:
                    percent = max(0.0, min(100.0, (1.0 - idle_d / total_d) * 100.0))

    try:
        load_avg = tuple(round(x, 2) for x in os.getloadavg())
    except (AttributeError, OSError):
        load_avg = None

    return {"percent": round(percent, 1), "cores": cores, "load_avg": load_avg}

def _get_memory_stats() -> dict:
    ram = {"total": 0, "used": 0, "free": 0, "percent": 0.0}
    swap = {"total": 0, "used": 0, "percent": 0.0}

    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            ram = {
                "total": vm.total,
                "used": vm.used,
                "free": vm.available,
                "percent": round(float(vm.percent), 1)
            }
            sw = psutil.swap_memory()
            swap = {
                "total": sw.total,
                "used": sw.used,
                "percent": round(float(sw.percent), 1)
            }
            return {"ram": ram, "swap": swap}
        except Exception:
            pass

    if os.path.isfile("/proc/meminfo"):
        try:
            info = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2:
                        key = parts[0].rstrip(":")
                        info[key] = int(parts[1]) * 1024  # kB -> bytes
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            used = max(0, total - avail)
            ram = {
                "total": total,
                "used": used,
                "free": avail,
                "percent": round((used / total) * 100.0, 1) if total > 0 else 0.0
            }
            sw_total = info.get("SwapTotal", 0)
            sw_free = info.get("SwapFree", 0)
            sw_used = max(0, sw_total - sw_free)
            swap = {
                "total": sw_total,
                "used": sw_used,
                "percent": round((sw_used / sw_total) * 100.0, 1) if sw_total > 0 else 0.0
            }
        except Exception:
            pass

    return {"ram": ram, "swap": swap}

def _get_disk_and_cache_stats() -> dict:
    target = config.DOWNLOAD_DIR if os.path.exists(config.DOWNLOAD_DIR) else "."
    try:
        total, used, free = shutil.disk_usage(target)
        pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
    except Exception:
        total, used, free, pct = 0, 0, 0, 0.0

    cache_bytes = 0
    cache_files = 0
    if os.path.isdir(config.DOWNLOAD_DIR):
        for root, _, files in os.walk(config.DOWNLOAD_DIR):
            for f in files:
                p = os.path.join(root, f)
                try:
                    cache_bytes += os.path.getsize(p)
                    cache_files += 1
                except Exception:
                    pass

    return {
        "total": total,
        "used": used,
        "free": free,
        "percent": pct,
        "cache_bytes": cache_bytes,
        "cache_files": cache_files
    }

def _get_gpu_stats() -> str:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return "None (CPU-only VM)"
    try:
        out = subprocess.check_output(
            [
                nvidia_smi,
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits"
            ],
            stderr=subprocess.DEVNULL,
            timeout=2
        ).decode(errors="replace").strip()
        if not out:
            return "None (CPU-only VM)"
        lines = []
        for row in out.splitlines():
            cols = [c.strip() for c in row.split(",")]
            if len(cols) >= 5:
                lines.append(f"{cols[0]} • {cols[1]}% • {cols[2]}/{cols[3]} MB • {cols[4]}°C")
            else:
                lines.append(row)
        return " | ".join(lines)
    except Exception:
        return "Unavailable"

def _get_network_stats() -> dict:
    sent = 0
    recv = 0

    if psutil is not None:
        try:
            net = psutil.net_io_counters()
            if net:
                return {"sent": net.bytes_sent, "recv": net.bytes_recv}
        except Exception:
            pass

    if os.path.isfile("/proc/net/dev"):
        try:
            with open("/proc/net/dev", "r", encoding="utf-8") as f:
                lines = f.readlines()[2:]
            for line in lines:
                if ":" not in line:
                    continue
                iface, data = line.split(":", 1)
                if iface.strip() == "lo":
                    continue
                cols = data.split()
                if len(cols) >= 9:
                    recv += int(cols[0])
                    sent += int(cols[8])
        except Exception:
            pass

    return {"sent": sent, "recv": recv}

def _get_system_uptime() -> str:
    if psutil is not None:
        try:
            return format_duration(time.time() - psutil.boot_time())
        except Exception:
            pass
    if os.path.isfile("/proc/uptime"):
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                uptime_sec = float(f.readline().split()[0])
            return format_duration(uptime_sec)
        except Exception:
            pass
    return "N/A"

def collect_system_stats() -> dict:
    cpu = _get_cpu_stats()
    mem = _get_memory_stats()
    disk = _get_disk_and_cache_stats()
    gpu = _get_gpu_stats()
    net = _get_network_stats()
    sys_uptime = _get_system_uptime()
    bot_uptime = format_duration(time.time() - vm_leech_manager.bot_start_time)

    return {
        "host": platform.node() or "Oracle VM",
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine() or "unknown",
        "cpu": cpu,
        "ram": mem["ram"],
        "swap": mem["swap"],
        "disk": disk,
        "gpu": gpu,
        "network": net,
        "sys_uptime": sys_uptime,
        "bot_uptime": bot_uptime,
        "active_leeches": len(vm_leech_manager.active_tasks),
        "queued_leeches": len(vm_leech_manager.pending_tasks),
        "max_parallel": config.MAX_PARALLEL_DOWNLOADS,
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }

def format_status_message(stats: dict) -> str:
    cpu = stats["cpu"]
    ram = stats["ram"]
    swap = stats["swap"]
    disk = stats["disk"]
    net = stats["network"]

    cpu_bar = make_progress_bar(int(round(cpu["percent"])), length=12)
    ram_bar = make_progress_bar(int(round(ram["percent"])), length=12)
    disk_bar = make_progress_bar(int(round(disk["percent"])), length=12)

    load_str = ""
    if cpu.get("load_avg"):
        l1, l5, l15 = cpu["load_avg"]
        load_str = f" • Load: `{l1}, {l5}, {l15}`"

    swap_line = ""
    if swap["total"] > 0:
        swap_bar = make_progress_bar(int(round(swap["percent"])), length=12)
        swap_line = (
            f"\n🔄 **Swap:** `[{swap_bar}] {swap['percent']}%`\n"
            f"   `{format_size(swap['used'])} / {format_size(swap['total'])}`"
        )

    ram_line = (
        f"`{format_size(ram['used'])} / {format_size(ram['total'])}` (Free: `{format_size(ram['free'])}`)"
        if ram["total"] > 0 else "`Unavailable`"
    )

    lines = [
        "🖥️ **Oracle Cloud VM Resource Status**\n",
        f"🧠 **CPU ({cpu['cores']} cores):** `[{cpu_bar}] {cpu['percent']}%`{load_str}",
        f"💾 **RAM:** `[{ram_bar}] {ram['percent']}%`\n   {ram_line}{swap_line}",
        f"💽 **Disk:** `[{disk_bar}] {disk['percent']}%`\n"
        f"   `{format_size(disk['used'])} / {format_size(disk['total'])}` (Free: `{format_size(disk['free'])}`)",
        f"📦 **Local Cache (`{config.DOWNLOAD_DIR}`):** `{format_size(disk['cache_bytes'])}` ({disk['cache_files']} files)",
        f"🎮 **GPU:** `{stats['gpu']}`",
        f"🌐 **Network I/O:** ↓ `{format_size(net['recv'])}` • ↑ `{format_size(net['sent'])}`\n",
        f"⚡ **Leech Queue:** `{stats['active_leeches']}/{stats['max_parallel']}` active • `{stats['queued_leeches']}` queued",
        f"⏱️ **Uptime:** System `{stats['sys_uptime']}` • Bot `{stats['bot_uptime']}`",
        f"🧩 **Host:** `{stats['host']}` (`{stats['os']}` / `{stats['arch']}`)",
        f"\n🕒 *Updated: {stats['timestamp']}*"
    ]
    return "\n".join(lines)
