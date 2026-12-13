#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
recommend.py — 推理参数推荐引擎（llama-shell macOS 版）

移植自 toshllm 0.87.11 的规划启发式（Engelbert Delgado），针对
本地硬件（i5-12400F / 32GB / macOS x64 + llama.cpp b12212）裁剪。

公式（与 toshllm 一致，保留原常数）：
  computeGB = 0.9 + paramsB * 0.012
  dense 全 GPU：need = weights*1.03 + kv + compute
  MoE：denseGB(attention+shared) 常驻 GPU；experts 按 VRAM 余量切分；
       ncmoe = ceil(layers * cpu_experts/experts)
  KV 精确值 = attn_layers * heads_kv * (klen+vlen) * 2 字节/token（f16）
  kvTypeScale: f16=1.0 q8_0=0.53 q5_1=0.38 q5_0=0.36 q4_1=0.32 其它≈0.30
  RAM 带宽按 48 GB/s；MoE 效率 0.48
"""
from __future__ import annotations

import json
import glob
import time
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

GiB = 1024 ** 3

# 项目根目录（兼容开发环境与打包后 .app 内运行）
BASE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- 硬件探测

@dataclass
class Hardware:
    ram_gb: float
    physical_cores: int
    logical_cores: int
    cpu_brand: str
    gpus: list = field(default_factory=list)   # [{name, vram_gb, integrated}]
    ram_bw_gbps: float = 48.0                  # toshllm 常数
    metal_compute: bool = True                 # 是否有 Metal 可算 GPU
    vulkan_compute: bool = False               # 若走 Vulkan 后端，独显即可用作计算

    @property
    def best_gpu(self):
        dis = [g for g in self.gpus if not g.get("integrated")]
        return (dis or self.gpus or [None])[0]

    @property
    def vram_gb(self) -> float:
        return (self.best_gpu or {}).get("vram_gb", 0.0) or 0.0

    @property
    def has_gpu(self) -> bool:
        """可 offload 的 GPU：须真有 VRAM 且 Metal 可算（显示-only 不算）。"""
        g = self.best_gpu
        if not g or g.get("vram_gb", 0) <= 0.2:
            return False
        if not g.get("usable_compute", self.metal_compute):
            return False
        return True


def detect_hardware(ram_bw_override: float | None = None,
                    vram_override_gb: float | None = None,
                    gpu_cache: list | None = None) -> Hardware:
    """跨平台硬件探测。
    - vram_override_gb: 用户显式声明的独显显存（GiB），覆盖探测值（最高优先级）。
    - gpu_cache: 上次探得的 GPU 列表（gui 从 llama-shell-config.json 读入，30 天内免 dxdiag 慢探测）。
    """
    if sys.platform == "win32":
        # 先检查 GPU 缓存，命中则跳过 10s 的 WMI/dxdiag 慢探测
        cache_hit = False
        if gpu_cache:
            try:
                # 注意：不能在函数内 import time（会让 time 变局部名，慢路径 time.time() 报 UnboundLocal）
                cached = json.loads(gpu_cache) if isinstance(gpu_cache, str) else gpu_cache
                if (time.time() - cached.get("ts", 0)) < 30 * 86400 and cached.get("gpus"):
                    cache_hit = True
            except Exception:
                pass
        if cache_hit:
            # 快速路径：只探测 CPU/RAM（ctypes，<0.1s），GPU 用缓存
            hw = _detect_hw_fast()
            hw.gpus = cached["gpus"]
        else:
            hw = _detect_hardware_windows(ram_bw_override)
            # 保存探测结果供下次缓存
            global _last_gpu_probe
            _last_gpu_probe = {"ts": time.time(), "src": "wmi", "gpus": hw.gpus}
    elif sys.platform == "darwin":
        hw = _detect_hardware_macos(ram_bw_override)
    else:
        hw = _detect_hardware_generic(ram_bw_override)
    _apply_gpu_policy(hw)
    if vram_override_gb:
        for g in hw.gpus:
            if not g.get("integrated"):
                g["vram_gb"] = float(vram_override_gb)
                break
        _apply_gpu_policy(hw)
    return hw


def _apply_gpu_policy(hw: "Hardware"):
    """独显（dGPU）走 Vulkan/CUDA 可算；集显（iGPU）视为低预算、不可 offload。"""
    for g in hw.gpus:
        if g.get("integrated"):
            g["vram_gb"] = min(g["vram_gb"], 0.5)   # iGPU 视为不可用预算
            g["usable_compute"] = False
        else:
            g["usable_compute"] = True
    hw.vulkan_compute = any((not g.get("integrated")) and g.get("vram_gb", 0) > 0.2
                            for g in hw.gpus)


def _detect_hw_fast() -> "Hardware":
    """快速硬件探测（<0.1s）：CPU/RAM 用 ctypes+psutil，GPU 留空由调用方填缓存。
    跳过 PowerShell WMI 查询和 dxdiag（10-20s），用于 30 天内缓存命中场景。"""
    import ctypes
    ram = 0.0
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(m)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        ram = m.ullTotalPhys / GiB
    except Exception:
        try:
            import psutil
            ram = psutil.virtual_memory().total / GiB
        except Exception:
            ram = 0.0
    lc = os.cpu_count() or 0
    pc = lc
    try:
        import psutil
        p = psutil.cpu_count(logical=False)
        if p:
            pc = p
    except Exception:
        pass
    brand = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            brand = winreg.QueryValueEx(k, "ProcessorNameString")[0]
    except Exception:
        pass
    return Hardware(ram_gb=ram, physical_cores=pc, logical_cores=lc, cpu_brand=brand,
                    gpus=[], ram_bw_gbps=48.0,
                    metal_compute=False, vulkan_compute=False)


def _detect_hardware_windows(ram_bw_override: float | None = None) -> Hardware:
    import ctypes
    ram = 0.0
    # --- RAM: GlobalMemoryStatusEx（纯 ctypes，无第三方依赖）
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(m)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        ram = m.ullTotalPhys / GiB
    except Exception:
        try:
            import psutil
            ram = psutil.virtual_memory().total / GiB
        except Exception:
            ram = 0.0
    # --- CPU：逻辑核 = os.cpu_count；物理核 = WMI NumberOfCores（兜底 psutil/逻辑核）
    lc = os.cpu_count() or 0
    pc = lc
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum "
              "| Select-Object -ExpandProperty Sum"],
             capture_output=True, text=True, encoding="utf-8", errors="replace",
             timeout=20, creationflags=0x08000000).stdout.strip()  # CREATE_NO_WINDOW：不闪黑框
        if out.isdigit() and int(out) > 0:
            pc = int(out)
    except Exception:
        try:
            import psutil
            p = psutil.cpu_count(logical=False)
            if p:
                pc = p
        except Exception:
            pass
    # --- CPU 品牌：注册表
    brand = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            brand = winreg.QueryValueEx(k, "ProcessorNameString")[0]
    except Exception:
        pass
    # --- GPU：优先 dxdiag（跨厂商拿真实独显显存，含 8G 以上大显存卡），失败退 WMI
    gpus = _win_dxdiag_gpus()
    src = "dxdiag"
    if not gpus:
        gpus = _win_wmi_gpus()
        src = "wmi"
    hw = Hardware(ram_gb=ram, physical_cores=pc, logical_cores=lc, cpu_brand=brand,
                  gpus=gpus, ram_bw_gbps=ram_bw_override or 48.0,
                  metal_compute=False, vulkan_compute=False)
    _apply_gpu_policy(hw)
    if gpus:
        hw.gpu_probe_src = src   # 供 gui 缓存
    return hw


def _win_dxdiag_gpus() -> list:
    """dxdiag /t 文本 → GPU 列表（Dedicated Memory 为独显真实显存；WMI 4GB 上限在此可绕过）。
    虚拟显示适配器（无 Dedicated 行）自动跳过。约 10-20s，gui 层有 30 天缓存。"""
    import tempfile
    out = os.path.join(tempfile.gettempdir(), "llama-shell-dxdiag.txt")
    try:
        subprocess.run(["dxdiag", "/t", out], capture_output=True, timeout=45)
        with open(out, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return []
    finally:
        try:
            os.remove(out)
        except Exception:
            pass
    gpus: list[dict] = []
    # 只解析 "Display Adapters:" 段（到下一个顶级段 "Sound" 止）
    seg = text.split("Sound Devices:", 1)[0]
    start = seg.find("Display Adapters:")
    if start < 0:
        return []
    seg = seg[start:]
    cur_name, cur_ded, cur_shared = None, None, None
    for line in seg.splitlines():
        s = line.strip()
        if s.startswith("Card name:"):
            if cur_name is not None:
                _flush_gpu(gpus, cur_name, cur_ded, cur_shared)
            cur_name = s.split(":", 1)[1].strip()
            cur_ded = cur_shared = None
        elif s.startswith("Dedicated Memory:") and cur_name:
            cur_ded = _parse_mb(s)
        elif s.startswith("Shared Memory:") and cur_name:
            cur_shared = _parse_mb(s)
    if cur_name is not None:
        _flush_gpu(gpus, cur_name, cur_ded, cur_shared)
    # 去重（同卡名保留第一个）
    seen, out2 = set(), []
    for g in gpus:
        if g["name"] not in seen:
            seen.add(g["name"])
            out2.append(g)
    return out2


def _flush_gpu(gpus, name, dedicated_mb, shared_mb):
    if not name or "virtual" in name.lower() or "basic render" in name.lower():
        return
    # 有独显显存才是显卡（虚拟显示器/声卡等无 Dedicated 行，跳过）
    if dedicated_mb is None:
        return
    low = name.lower()
    integrated = any(k in low for k in ("integrated", "uhd", "iris", "intel", "vga"))
    gpus.append({"name": name, "vram_gb": round(0.001 * dedicated_mb, 1),
                 "integrated": integrated})


def _parse_mb(s: str) -> float | None:
    m = re.search(r"([\d.]+)\s*MB", s)
    return float(m.group(1)) if m else None


def _win_wmi_gpus() -> list:
    """兜底：Win32_VideoController。注意 AdapterRAM 在部分驱动下有 4GB 上限（如 8G 卡报 4G）。"""
    gpus: list[dict] = []
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_VideoController "
                              "| Select-Object Name,AdapterRAM | ConvertTo-Json"],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=20, creationflags=0x08000000).stdout
        data = json.loads(out or "[]")
        items = data if isinstance(data, list) else [data]
        for it in items:
            name = it.get("Name") or ""
            ram = it.get("AdapterRAM")
            if not name or not ram:
                continue
            vram = float(ram) / GiB
            low = name.lower()
            integrated = any(k in low for k in ("integrated", "uhd", "iris", "intel", "vga"))
            gpus.append({"name": name, "vram_gb": round(min(vram, 4.0), 1) if integrated else round(vram, 1),
                         "integrated": integrated,
                         "vram_capped": (not integrated and float(ram) <= 4294000000 and float(ram) >= 4280000000)})
    except Exception:
        pass
    return gpus


def _detect_hardware_macos(ram_bw_override: float | None = None) -> Hardware:
    def sysctl(name: str):
        try:
            out = subprocess.run(["sysctl", "-n", name],
                                 capture_output=True, text=True, timeout=5)
            return out.stdout.strip()
        except Exception:
            return ""
    ram = int(subprocess.run(["sysctl", "-n", "hw.memsize"],
                             capture_output=True, text=True).stdout or "0") / GiB
    pc = int(sysctl("hw.physicalcpu") or "0")
    lc = int(sysctl("hw.ncpu") or "0")
    brand = sysctl("machdep.cpu.brand_string")
    gpus: list[dict] = []
    try:
        prof = subprocess.run(["system_profiler", "SPDisplaysDataType", "-json"],
                              capture_output=True, text=True, timeout=20).stdout
        data = json.loads(prof)
        for item in data.get("SPDisplaysDataType", []):
            # 顶层就是 GPU 卡：_name + spdisplays_vram（子列表 ndrvs 是内存/显示器，勿取）
            name = item.get("_name") or item.get("sppci_model") or "?"
            mem = item.get("spdisplays_vram") or item.get("spdisplays_wired")
            vram = 0.0
            m = re.search(r"([\d.]+)\s*([GM])B", str(mem)) if mem else None
            if m:
                # "8 GB" -> 8.0（单位本就是 GiB，别误除 1024）；"8192 MB" -> 8.0
                vram = float(m.group(1)) if m.group(2) == "G" else float(m.group(1)) / 1024.0
            low = name.lower()
            integrated = any(k in low for k in ("integrated", "uhd", "iris", "vga"))
            gpus.append({"name": name, "vram_gb": round(vram, 1),
                         "integrated": integrated})
    except Exception:
        pass
    for g in gpus:
        if g["integrated"]:
            g["vram_gb"] = min(g["vram_gb"], 0.5)   # iGPU 视为不可用预算
    hw = Hardware(ram_gb=ram, physical_cores=pc, logical_cores=lc,
                  cpu_brand=brand, gpus=gpus,
                  ram_bw_gbps=ram_bw_override or 48.0)
    # 显示卡有 VRAM ≠ 能算：Metal 只认可算设备，须看 SPMetalDataType。
    hw.metal_compute = _metal_compute_available()
    for g in gpus:
        if g.get("integrated"):
            # 集显 / iGPU：只有 Metal 计算可用才算能 offload
            g["usable_compute"] = hw.metal_compute
        else:
            # 独显（eGPU/dGPU）：Metal（Apple dGPU）或 Vulkan（任意独显）都能算。
            # Intel Mac 上 AMD eGPU 走 Vulkan，标 usable，不再被 Metal 一票否决。
            g["usable_compute"] = True
    hw.vulkan_compute = any((not g.get("integrated")) and g.get("vram_gb", 0) > 0.2
                            for g in gpus)
    return hw


def _metal_compute_available() -> bool:
    """本机是否存在 llama.cpp Metal 可识别的计算 GPU（非仅显示）。"""
    try:
        out = subprocess.run(
            ["system_profiler", "SPMetalDataType"],
            capture_output=True, text=True, timeout=20).stdout
        # SPMetalDataType 会列出 "Metal Devices"；空输出 = 无可算设备
        return "Metal Devices" in out or ("GPU" in out and "VRAM" in out)
    except Exception:
        return False


def _detect_hardware_generic(ram_bw_override: float | None = None) -> Hardware:
    """Linux/其它：/proc + os.cpu_count + nvidia-smi（若有）。GPU 探测尽力而为。"""
    ram, brand, pc = 0.0, "", 0
    lc = os.cpu_count() or 0
    pc = lc
    try:
        with open("/proc/meminfo") as f:
            for ln in f:
                if ln.startswith("MemTotal:"):
                    ram = int(ln.split()[1]) / 1024 / 1024
                    break
    except Exception:
        pass
    try:
        with open("/proc/cpuinfo") as f:
            for ln in f:
                if ln.startswith("model name"):
                    brand = ln.split(":", 1)[1].strip()
                    break
    except Exception:
        pass
    gpus = _nvidia_smi_gpus()
    hw = Hardware(ram_gb=ram, physical_cores=pc, logical_cores=lc, cpu_brand=brand,
                  gpus=gpus, ram_bw_gbps=ram_bw_override or 48.0,
                  metal_compute=False, vulkan_compute=False)
    _apply_gpu_policy(hw)
    return hw


def _nvidia_smi_gpus() -> list:
    """nvidia-smi → GPU 列表（NVIDIA 卡；非 NVIDIA 平台返回空）。"""
    gpus: list[dict] = []
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout
        for ln in out.strip().splitlines():
            parts = [x.strip() for x in ln.split(",")]
            if len(parts) >= 2 and parts[1].isdigit():
                gpus.append({"name": parts[0], "vram_gb": round(int(parts[1]) / 1024.0, 1),
                             "integrated": False})
    except Exception:
        pass
    return gpus


# ---------------------------------------------------------------- 模型参数解析

def _parse_size(name: str) -> tuple[float, float]:
    """从模型名解析 (总参数B, 激活参数B)。'A<N>B' 为 MoE 激活参数量。"""
    name = name.upper()
    active = 0.0
    am = re.search(r"A(\d+(?:\.\d+)?)\s?B", name)
    if am:
        active = float(am.group(1))
    tot = 0.0
    for mm in re.finditer(r"(\d+(?:\.\d+)?)\s?B", name):
        tot = max(tot, float(mm.group(1)))
    if active and not tot:
        tot = active
    return tot, active


# 量化 bytes/param（近似，用于由文件大小反推参数量）
# 11-29 Mac 同步：PQ2_0(dt=141)/PTQ1_0(dt=143) Bonsai 系新量化（实测字节因子）
QUANT_BYTES = {
    1: 2.0, 2: 0.56, 3: 0.56, 7: 1.06, 13: 0.44, 14: 0.55, 15: 0.57,
    16: 0.67, 17: 0.69, 18: 0.81, 31: 0.53, 32: 2.0, 38: 0.50, 39: 0.56,
    42: 1.0, 141: 0.27, 143: 0.22,
}


def model_stats(h) -> dict:
    """把 gguf_fast.ModelHeader 归纳成推荐引擎需要的量。"""
    # 11-28：新量化码（PQ2_0 族，dt=142 等）解析器计 0 字节 → GB 列兜底取文件实长
    # （Bonsai-2.5-27B PQ2_0 曾显示 0.1G，实际 6.76GiB）
    file_gb = max(getattr(h, "size_gb", 0.0), h.tensor_bytes / GiB)
    expert_gb = h.expert_bytes / GiB
    layers = h.layers or 0
    is_moe = (h.expert_tensor_count > 0) or (h.expert_count > 0)
    raw_name = h.model_name or ""
    fallback = h.path.rsplit("/", 1)[-1] if getattr(h, "path", "") else "?"
    stem = fallback.rsplit(".", 1)[0]
    # 转换管线偶发把占位模板名写进 GGUF general.name（如 "Staged_Tmpl"）：
    # 头部名不含数字而文件名含 → 改用文件名 stem（B 数解析与显示随之修正）
    if raw_name and not any(c.isdigit() for c in raw_name) and any(c.isdigit() for c in stem):
        raw_name = stem
    name = raw_name or fallback
    tot, act = _parse_size(name)
    if not tot and file_gb > 0:
        bpp = QUANT_BYTES.get(h.file_type, 0.57)
        tot = file_gb * GiB / bpp / 1e9
    if is_moe and not act:
        act = tot * 0.11
    kv_bpt = getattr(h, "kv_bytes_per_token_f16", 0)
    ssm_state_gb = getattr(h, "ssm_state_bytes", 0) / GiB
    # 11-29 Mac 同步：tensor 扫描欠计（未知 dtype 计 0 字节）时按文件实长等比放大，
    # 防专家占比失真（Bonsai 曾把 6.98G 读成 0.32G）
    tensor_bytes = h.expert_bytes + h.other_bytes
    scale = 1.0
    if tensor_bytes > 0 and tensor_bytes < 0.9 * file_gb * GiB:
        scale = file_gb * GiB / tensor_bytes
    expert_gb = expert_gb * scale
    other_gb = h.other_bytes / GiB * scale
    return {"name": name, "path": getattr(h, "path", ""), "file_gb": file_gb,
            "expert_gb": expert_gb, "other_gb": other_gb,
            "layers": layers, "is_moe": is_moe,
            "total_b": tot, "active_b": act, "kv_bpt": kv_bpt,
            "ssm_state_gb": ssm_state_gb,
            "kv_layers": getattr(h, "kv_layers", 0),
            "ssm_layers": getattr(h, "ssm_layers", 0),
            "expert_count": getattr(h, "expert_count", 0),
            "active_experts": getattr(h, "active_experts", 0),
            "mtp_layers": getattr(h, "mtp_layers", 0)}


# ---------------------------------------------------------------- 参数估算

KV_TYPE_SCALE = {"f16": 1.0, "q8_0": 0.53, "q5_1": 0.38, "q5_0": 0.36,
                 "q4_1": 0.32, "q4_0": 0.30, "iq4_nl": 0.30, "turbo4": 0.25}


def _kv_gb(st: dict, ctx: int, kv_type: str, kv_type_v: str | None = None) -> float:
    """KV 缓存估算（f16 几何 × 量化折算）——estimate() 与 prefill() 共用。
    12-03 Mac 同步：K/V 非对称（k8v16 档 K=q8_0 V=f16）→ 按两侧折算取加权，
    kv_type_v 缺省 = 与 K 同档。"""
    kv_bpt = st.get("kv_bpt")
    total_b = st.get("total_b", 0)
    if kv_bpt:
        kv_gb = kv_bpt * ctx / GiB
    else:
        per_k = 0.10 if total_b >= 25 else 0.08 if total_b >= 12 else 0.05
        kv_gb = per_k * ctx / 1024
    sc = KV_TYPE_SCALE.get(kv_type, 0.30)
    sc_v = KV_TYPE_SCALE.get(kv_type_v, sc) if kv_type_v else sc
    return kv_gb * (sc + sc_v) / 2.0


# ---------------------------------------------------------------- 12-03 Mac 规划器同步（agent-vault 台账）

def pick_ub(st: dict, level: str, oom_risk: bool = False) -> str:
    """MoE ubatch 分档（12-03 台账 #6：40T 级 prefill 1024-2048 vs 35B prefill 2048；
    oom_risk → 减半 512）。dense 模型不走分档（11-23 主人定规 -ub 2048 不动）。"""
    if oom_risk:
        return "512"
    return "1024" if st.get("total_b", 0) >= 38 else "2048"


def _mtp_draft_gb(st: dict) -> float:
    """原生 MTP 头（draft）显存估算：MTP 层字节 ≈ 普通层的 0.6 倍（MTP 头带独立
    FFN 但共享注意力投影；Gemma4-26B 实测 draft 240M ≈ 0.32G/层 × 0.6 量级）。"""
    ml = st.get("mtp_layers", 0)
    if not ml:
        return 0.0
    per_layer_gb = max(0.05, st.get("file_gb", 0.0) / max(1, st.get("layers", 0)))
    return round(per_layer_gb * ml * 0.6, 2)


def mtp_headroom(st: dict, hw: Hardware, plan: dict, draft_gb: float = 0.0) -> dict:
    """MTP 显存头闸（12-03 台账 #1）：主模型（plan 预算）+ draft（MTP 头/独立文件）
    + draft KV 是否还塞得进 VRAM。
    返回 {"ok", "headroom_gb", "draft_gb", "note"}；CPU 引擎（ik）无显存上限 → 恒 ok。
    调用方按 spec 面板值决定 auto 降级 / 显式强制 + 95% 告警。"""
    draft_gb = draft_gb or _mtp_draft_gb(st)
    used = plan.get("vram_need_gb", 0.0) + draft_gb + plan.get("kv_gb", 0.0) * 0.1
    budget = plan.get("vram_budget_gb", 0.0)
    headroom = round(budget - used, 2)
    if not hw.has_gpu:
        return {"ok": True, "headroom_gb": headroom, "draft_gb": draft_gb,
                "note": "CPU 引擎无显存上限，MTP 头走 CPU"}
    return {"ok": headroom >= 0.2, "headroom_gb": headroom, "draft_gb": draft_gb,
            "note": ""}


def kv_fa_warning(kv_type: str, kv_type_v: str, fa: str) -> str:
    """KV 量化 + FA off → llama.cpp 回退 CPU attention（12-03 台账 #2）。"""
    if str(fa).strip() != "off":
        return ""
    if kv_type in ("default", "f16") and str(kv_type_v) in ("default", "f16"):
        return ""
    return (f"ℹ KV 量化（ctk={kv_type}/ctv={kv_type_v}）+ FA off → 回退 CPU attention，"
            f"prefill 会明显变慢；建议 flash-attn 选 on")


def parse_server_actuals(text: str) -> dict:
    """从 server 日志行解析实际加载值（12-03 台账 #3）：
    offloaded N/M tensors、offloaded P%、n_ctx_seq=N（b13005+ 改为 n_ctx_slot=N，
    且 offload 行在新版默认日志里不再打印 → 未命中返回空 dict，PVA 退化为只比 ctx）。"""
    out: dict = {}
    m = re.search(r"offloaded\s+(\d+)\s*/\s*(\d+)\s*tensor", text)
    if m:
        out["off_n"], out["off_total"] = int(m.group(1)), int(m.group(2))
    else:
        m = re.search(r"offloaded\s+(\d+)%", text)
        if m:
            out["off_pct"] = int(m.group(1))
    m = re.search(r"n_ctx_(?:seq|slot)\s*=\s*(\d+)", text)
    if m:
        out["ctx_seq"] = int(m.group(1))
    return out


def plan_actual_diff(plan: dict, actuals: dict) -> str:
    """plan（规划值）vs actuals（server 实载）一句话 diff；无差异返回 ''。"""
    if not actuals:
        return ""
    bits = []
    if "off_n" in actuals:
        want = plan.get("n_gpu_layers", 0)
        got, tot = actuals["off_n"], actuals["off_total"]
        if tot and want in (0, -1) and got < tot:
            bits.append(f"实际 offload {got}/{tot} tensors（规划全层）→ GPU 覆盖低于预期")
        elif tot and want > 0 and got > want:
            bits.append(f"实际 offload {got}/{tot}（规划 ngl={want}）→ 超出规划")
    if "ctx_seq" in actuals:
        want_ctx = plan.get("ctx", 0)
        if want_ctx and actuals["ctx_seq"] < want_ctx:
            bits.append(f"实际 ctx {actuals['ctx_seq']} < 规划 {want_ctx}（KV 被砍）")
    return "；".join(bits)


def resolve_spec(st: dict, hw: Hardware, plan: dict, p: dict, binary: str) -> dict:
    """12-03 MTP 统一（agent-vault 台账）：把面板 spec_type 概念值解析成实际下发值，
    并套 MTP 显存头闸（mtp_headroom）。build_command 与 GUI 显示共用（防两处漂移）。

    规则：
    - "auto"（面板新默认）：MTP 模型 → 设备预设（GPU vanilla n-max 6 / CPU ik n-max 3）；
      非 MTP 模型 → off
    - 显式 mtp/draft-mtp：MTP 模型上同样套设备预设（n-max 预设只在用户未设时注入）；
      显存头闸不过 → 保留但 forced=True（GUI ⚠ 行，95% VRAM 告警）
    - auto + 头闸不过 → downgraded=True（值落 off，GUI ℹ 行）
    - ngram-* 概念直接透传（无头闸）；"auto" 永不作为下发值
    返回 {"value","nmax_preset","headroom","downgraded","forced","line"}。"""
    ik = _is_ik_binary(binary)
    has_mtp = st.get("mtp_layers", 0) > 0
    concept = str(p.get("spec_type", "")).strip()
    nmax_user = str(p.get("spec_draft_n_max", "default")).strip()
    draft_gb = 0.0
    dm = str(p.get("spec_draft_model", "")).strip()
    if dm not in ("", "off", "auto", "default", "不配置"):
        try:
            draft_gb = os.path.getsize(dm) / GiB
        except Exception:
            draft_gb = 0.5
    head = mtp_headroom(st, hw, plan, draft_gb)
    # 12-03 台账：ik 是纯 CPU 引擎——MTP 头走 CPU，不受 VRAM 上限约束 → 恒放行
    if ik:
        head["ok"] = True
        head["note"] = "CPU 引擎（ik）MTP 头走 CPU，无显存上限"

    if concept in ("", "default", "不配置"):
        concept = "off"
    if concept in ("mtp", "draft-mtp", "auto"):
        on_mtp_model = has_mtp or dm not in ("", "off", "auto", "default", "不配置")
        if concept == "auto":
            if not on_mtp_model:
                return {"value": "off", "nmax_preset": None, "headroom": head,
                        "downgraded": False, "forced": False,
                        "line": "ℹ MTP: auto→off（模型无 MTP 头且未配独立 MTP 文件）"}
            if not head["ok"]:
                return {"value": "off", "nmax_preset": None, "headroom": head,
                        "downgraded": True, "forced": False,
                        "line": f"ℹ MTP: auto→off（显存头余 {head['headroom_gb']:+.1f}g 不足，draft ~{head['draft_gb']:.1f}g）"}
            # 12-04 A/B 回喂（Qwen4-35B-A3B/6800XT 实测）：headroom 宽裕但 MoE 专家在
            # CPU → MTP 起草链同样 CPU-bound（n-max 3 ≈无收益 / n-max 6 -27%）→ off
            if st.get("is_moe") and plan.get("cpu_experts_gb", 0) > 0:
                return {"value": "off", "nmax_preset": None, "headroom": head,
                        "downgraded": True, "forced": False,
                        "line": "ℹ MTP: auto→off（MoE 专家在 CPU，起草链 CPU-bound：实测 n-max 3≈无收益 / 6 -27%，12-04 A/B）"}
        preset = "mtp" if (ik and concept in ("mtp", "auto")) else ("draft-mtp" if not ik or concept == "draft-mtp" else "mtp")
        if ik:
            nm = nmax_user if nmax_user not in ("", "default", "不配置") else "3"
            value = f"mtp:n_max={nm},p_min=0.0"
            nmax_preset = None
        else:
            value = "draft-mtp"
            nmax_preset = None if nmax_user not in ("", "default", "不配置") else "6"
        forced = (concept in ("mtp", "draft-mtp")) and not head["ok"]
        if forced:
            line = (f"⚠ MTP: 强制 {value}（显存头余 {head['headroom_gb']:+.1f}g，"
                    f"VRAM 95% 告警，有 OOM 风险）")
        elif head["ok"] and head.get("note"):
            line = f"✓ MTP: {value}" + (f"（n-max {nmax_preset}）" if nmax_preset else "") + f"（{head['note']}）"
        else:
            line = f"✓ MTP: {value}" + (f"（n-max {nmax_preset}，头余 {head['headroom_gb']:+.1f}g）" if nmax_preset else f"（头余 {head['headroom_gb']:+.1f}g）")
        # 12-04 A/B 回喂：显式 MTP + MoE 专家在 CPU → 起草链 CPU-bound，实测负收益告警
        if value == "draft-mtp" and st.get("is_moe") and plan.get("cpu_experts_gb", 0) > 0:
            line += "；⚠ 专家在 CPU→起草链 CPU-bound，实测 n6 -27%/n3≈无收益（12-04 A/B），建议 off 或 n-max 3"
        return {"value": value, "nmax_preset": nmax_preset, "headroom": head,
                "downgraded": False, "forced": forced, "line": line}
    # ngram-* / 其它具体值：透传；显式 off 无 MTP 行（用户选择不解释）
    line = "" if concept == "off" else f"✓ 投机解码: {concept}（未走 MTP 头闸）"
    return {"value": concept, "nmax_preset": None, "headroom": head,
            "downgraded": False, "forced": False, "line": line}


def estimate(st: dict, ctx: int, kv_type: str, hw: Hardware,
             ncmoe_override: int | None = None,
             vram_reserve_gb: float = 1.0,
             kv_type_v: str | None = None) -> dict:
    file_gb, expert_gb = st["file_gb"], st["expert_gb"]
    layers, is_moe, total_b, active_b = st["layers"], st["is_moe"], st["total_b"], st["active_b"]
    kv_bpt = st["kv_bpt"]

    vram_budget = max(0.0, hw.vram_gb - vram_reserve_gb)
    bw_vram = 384.0 if hw.has_gpu else hw.ram_bw_gbps   # 有显存按 HBM/独显带宽

    kv_gb = _kv_gb(st, ctx, kv_type, kv_type_v)
    compute_gb = 0.9 + total_b * 0.012

    out: dict = {"ctx": ctx, "kv_type": kv_type,
                 "kv_type_v": kv_type_v or kv_type,
                 "kv_gb": round(kv_gb, 2),
                 "vram_budget_gb": round(vram_budget, 2), "warnings": []}

    if not is_moe:
        need = file_gb * 1.03 + kv_gb + compute_gb
        if hw.has_gpu and need <= vram_budget:
            out.update(mode="full_gpu", n_gpu_layers=layers, n_cpu_moe=0,
                       vram_need_gb=round(need, 2), ram_need_gb=0.7, level="ideal",
                       speed=f"~{max(4, int(bw_vram / max(0.5, file_gb)))} t/s")
            return out
        if hw.has_gpu and file_gb * 0.5 <= vram_budget and file_gb < hw.ram_gb * 0.6:
            on_gpu = max(0.0, vram_budget - kv_gb - compute_gb)
            frac_ram = min(1.0, max(0.0, (file_gb - on_gpu) / max(0.5, file_gb)))
            per_tok = file_gb * ((1 - frac_ram) / bw_vram + frac_ram / hw.ram_bw_gbps) / GiB
            out.update(mode="cpu_partial", n_gpu_layers=-1, n_cpu_moe=0,
                       vram_need_gb=round(vram_budget, 2),
                       ram_need_gb=round(file_gb - on_gpu + 2, 1),
                       level="slow",
                       speed=f"~{max(4, int(1 / max(1e-4, per_tok)))} t/s (CPU 主导)")
            return out
        if hw.has_gpu:
            out.update(mode="reject_gpu", n_gpu_layers=0, n_cpu_moe=0,
                       vram_need_gb=round(need, 2), level="no",
                       speed="纯 CPU 运行")
            out["hints"] = [
                "dense 模型超显存：可手动试 attention/GPU + FFN/CPU 切分，",
                "如 --n-cpu-ffn 40（配合 -ngl 调高，面板「n-cpu-ffn」项）"]
            out["warnings"].append(f"GPU 余量 {vram_budget:.1f} GiB 不够，转纯 CPU")
            return out
        ram_need = file_gb + 1.5
        if ram_need > hw.ram_gb * 0.72:
            out.update(mode="reject", level="no",
                       warnings=out["warnings"] + [f"需 ~{ram_need:.1f} GiB RAM（>72% 的 {hw.ram_gb:.0f} GiB）"])
            return out
        out.update(mode="cpu_only", n_gpu_layers=0, n_cpu_moe=0,
                   vram_need_gb=0, ram_need_gb=round(ram_need, 1), level="slow",
                   speed=f"~{max(4, int(hw.ram_bw_gbps / max(0.5, file_gb)))} t/s (CPU 主导)")
        return out

    # ---- MoE：attention/shared 常驻，experts 按余量切分
    dense_gb = max(0.3, file_gb - expert_gb) if expert_gb > 0 else 1.3
    ssm_state_gb = st.get("ssm_state_gb", 0.0)
    overhead_gb = dense_gb + 0.1 + kv_gb + compute_gb + ssm_state_gb
    experts = expert_gb if expert_gb > 0 else max(0.0, file_gb - 1.3)
    gpu_exp = min(experts, max(0.0, vram_budget - overhead_gb)) if hw.has_gpu else 0.0
    cpu_exp = experts - gpu_exp
    ram_need = cpu_exp + 1.0

    if hw.has_gpu:
        if ram_need > hw.ram_gb * 0.72:
            out.update(mode="reject", level="no",
                       warnings=out["warnings"] + [f"需 ~{ram_need:.1f} GiB 主机内存（>72%）"])
            return out
        auto_ncmoe = min(layers, int(layers * (cpu_exp / experts) + 0.5)) if experts else 0
        warns = list(out["warnings"])
        if ncmoe_override is not None:
            ncmoe = max(0, min(layers, ncmoe_override))
        else:
            ncmoe = auto_ncmoe
            while ncmoe < layers and (overhead_gb + experts * (1 - ncmoe / max(1, layers))) > vram_budget + 1e-6:
                ncmoe += 1
        frac = min(1.0, ncmoe / max(1, layers))
        c_exp = experts * frac
        g_exp = experts - c_exp
        vram_need_now = overhead_gb + g_exp
        if ncmoe_override is not None and vram_need_now > vram_budget + 1e-6:
            warns.append(f"强制 {ncmoe} 层进 CPU：vram_need {vram_need_now:.2f}g 超预算 {vram_budget:.1f}g，可能 OOM/换页")
        bps = file_gb / max(1.0, total_b)
        act_gb = active_b * bps
        per_tok = act_gb * ((1 - frac) / bw_vram + frac / hw.ram_bw_gbps) / GiB
        tg = 0.48 / max(1e-4, per_tok)
        tg = min(max(60.0, 384.0 / 4), max(4.0, tg))
        lvl = "slow" if frac > 0.85 else "good"
        if vram_need_now > vram_budget + 1e-6:
            lvl = "warn"
        if ncmoe > 30:
            warns.append(f"{ncmoe} 层专家在 CPU：prefill 收益低于成本，pp 会明显变慢")
        hints = []
        free_gb = vram_budget - vram_need_now
        if ncmoe > 0 and free_gb > 0.05:
            _cache_mib = max(256, int(free_gb * 1024))
            _hit = int(min(100, _cache_mib * 1024 * 1024 / max(c_exp * GiB, 1) * 100))
            hints.append(
                f"experts 在 CPU 且 VRAM 余 ~{free_gb:.1f}g：vanilla 可加 "
                f"--moe-cache-mib ≤{_cache_mib}（热专家上 GPU，提速但吃显存；命中率 ~{_hit}%——"
                f"12-04 实测 35B-A3B/256 专家 4/8G 缓存 prefill 降 3-4 倍，低命中率慎用）")
        elif ncmoe > 0:
            hints.append(f"VRAM 已满（余 <0.05g），勿再加 --moe-cache-mib（会挤爆 ~{vram_budget:.0f}G）")
        # 11-13 定规：不再自动注入 --n-cpu-moe；全专家上显存的 OOM 风险降级为提示
        # （GUI info 红字），用户需要时把建议值复制进自定义参数框
        full_gpu_gb = overhead_gb + g_exp + c_exp
        oom_risk = ncmoe > 0 and full_gpu_gb > vram_budget + 1e-6
        if oom_risk:
            hints.append(
                f"⚠️ OOM 风险：模型+全部专家 ~{full_gpu_gb:.1f}g 装不下 {vram_budget:.0f}g 显存，"
                f"-ngl 999 不配 --n-cpu-moe 会加载失败；建议复制进自定义参数框：--n-cpu-moe {ncmoe}")
        out.update(mode="moe_split", n_gpu_layers=-1, n_cpu_moe=ncmoe, oom_risk=oom_risk,
                   vram_need_gb=round(overhead_gb + g_exp, 2),
                   ram_need_gb=round(c_exp + 1.0, 1), level=lvl,
                   speed=f"~{max(4, int(tg * 0.8))}-{int(tg)} t/s",
                   gpu_experts_gb=round(g_exp, 1), cpu_experts_gb=round(c_exp, 1),
                   hints=hints,
                   warnings=warns)
        # 12-03 Mac 同步：ubatch 分档 + 热专家缓存推荐值（只进信息面板/自定义框，
        # 11-13 定规：不自动注入命令行）
        out["ubatch_reco"] = pick_ub(st, lvl, oom_risk)
        out["moe_cache_reco"] = ""
        for h in hints or []:
            m = re.search(r"--moe-cache-mib\s*≤\s*(\d+)", h)
            if m:
                out["moe_cache_reco"] = m.group(1)
                break
        return out

    # 无 GPU 的 MoE：experts 全走 CPU
    if ram_need > hw.ram_gb * 0.72:
        out.update(mode="reject", level="no",
                   warnings=out["warnings"] + [f"需 ~{ram_need:.1f} GiB 主机内存（>72% 的 {hw.ram_gb:.0f}）"])
        return out
    act_gb = active_b * (file_gb / max(1.0, total_b))
    out.update(mode="cpu_only", n_gpu_layers=0, n_cpu_moe=0,
               vram_need_gb=0, ram_need_gb=round(ram_need, 1), level="slow",
               speed=f"~{max(4, int(hw.ram_bw_gbps / max(0.5, act_gb)))} t/s (CPU，active 参数)")
    return out


# ---------------------------------------------------------------- 上下文推荐

def recommend(st: dict, hw: Hardware, ctx: int | None = None,
              kv_type: str | None = None, ncmoe: int | None = None,
              kv_type_v: str | None = None) -> dict:
    """主入口：自动选 ctx/KV，输出完整推荐。st = model_stats(h)。
    12-03 Mac 同步：kv_type_v 缺省=与 K 同档；k8v16 质量档 → 无 OOM 且 ideal/good
    时建议 V=f16（kv_v_reco），OOM 一律 q8_0/q8_0（台账最终决定）。"""
    ctx = ctx or 16384
    kv = kv_type or "q8_0"  # 默认档位 q8_0（显存友好、精度损失极小）
    trial = estimate(st, ctx, kv, hw, ncmoe_override=ncmoe, kv_type_v=kv_type_v)
    if trial.get("vram_need_gb", 0) > trial.get("vram_budget_gb", 1e9) * 0.98 and kv == "f16":
        trial2 = estimate(st, ctx, "q8_0", hw, ncmoe_override=ncmoe, kv_type_v=kv_type_v)
        if trial2.get("ram_need_gb", 0) <= trial.get("ram_need_gb", 1e9) + 2:
            trial = trial2
            trial["warnings"] = ["KV 降为 q8_0 以保证内存余量（精度损失很小）"] + list(trial2.get("warnings", []))
    trial["model"] = st["name"]
    # k8v16 档：显存宽裕（无 OOM 且 ideal/good）→ V 侧升 f16 提精度；紧张维持 q8_0/q8_0
    if not trial.get("oom_risk") and trial.get("level") in ("ideal", "good") \
            and not kv_type_v:
        trial["kv_v_reco"] = "f16"
    return trial


# 各参数 key -> flag 映射（flag 名与取值均已从 b12212 两个二进制的 --help 实测确认）
# 值为 None = 省略该 flag（保持二进制默认）
# "default" / "" / "不配置" 在 build_command 统一跳过
FLAG_MAP = {
    # CPU / MoE
    "threads": lambda v: ["--threads", str(v)] if str(v).strip() not in ("", "auto", "default", "不配置") else None,
    "cpu_moe": lambda v: ["--cpu-moe"] if str(v).strip() == "on" else None,
    "moe_cache_mib": lambda v: ["--moe-cache-mib", str(v)] if str(v).strip() not in ("0", "", "default", "不配置") else None,
    "moe_cache_cpu_share": lambda v: ["--moe-cache-cpu-share", str(v)] if str(v).strip() not in ("0", "0.0", "", "default", "不配置") else None,
    # 直传型数值参数：选 "default"/"不配置"/空 时同样必须省略 flag（llama-server 用自身默认值），
    # 否则命令行出现字面 "default"（如 --ctx-size default），arg 解析直接失败→启动失败（11-13 主人报告）
    "batch": lambda v: ["--batch-size", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "ubatch": lambda v: ["--ubatch-size", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "no_warmup": lambda v: ["--no-warmup"] if str(v).strip() == "on" else None,
    "dynamic_moe": lambda v: ["--dynamic-moe", "on"] if str(v).strip() == "on" else None,
    # 上下文 / KV / FA / load
    "ctx": lambda v: ["--ctx-size", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "flash_attn": lambda v: ["--flash-attn", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    # K/V 分开设（b12212 实测 -ctk/-ctv）；GUI 旧键 cache_type 由 GUI 层迁移到 k/v
    "cache_type_k": lambda v: ["--cache-type-k", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "cache_type_v": lambda v: ["--cache-type-v", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    # MTP（Multi-Token Prediction）投机解码；"auto" 是面板概念值，build_command 解析后
    # 永不原样下发（12-03 台账：FLAG_MAP "auto" 守卫）
    "spec_type": lambda v: ["--spec-type", str(v)] if str(v).strip() not in ("", "off", "none", "default", "auto", "不配置") else None,
    # 11-29 Mac 同步：--n-cpu-moe 高级键（面板无控件，走预设/导入；0/auto=省略）
    "ncpu_moe": lambda v: ["--n-cpu-moe", str(v)] if str(v).strip() not in ("", "0", "auto", "default", "不配置") else None,
    "spec_draft_model": lambda v: ["--spec-draft-model", str(v)] if str(v).strip() not in ("", "off", "auto", "default", "不配置") else None,
    # --lora 适配器（文本主模型 LoRA，如 inkling2-mini）；仅 vanilla 引擎可用，非 vanilla 在 build_command 剥掉
    "lora": lambda v: ["--lora", str(v)] if str(v).strip() not in ("", "off", "auto", "default", "不配置") else None,
    "spec_draft_n_max": lambda v: ["--spec-draft-n-max", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "spec_draft_cache_type_k": lambda v: ["--cache-type-k-draft", str(v)] if str(v).strip() not in ("", "auto", "default", "不配置") else None,
    "spec_draft_cache_type_v": lambda v: ["--cache-type-v-draft", str(v)] if str(v).strip() not in ("", "auto", "default", "不配置") else None,
    "cache_reuse": lambda v: ["--cache-reuse", str(v)] if str(v).strip() not in ("0", "", "default", "不配置") else None,
    # cache-ram：KV 缓存 RAM 上限（MiB，1k 分档）；default/0=省略（二进制默认 8192）
    "cache_ram": lambda v: ["--cache-ram", str(v)] if str(v).strip() not in ("", "0", "default", "不配置") else None,
    "swa_full": lambda v: ["--swa-full"] if str(v).strip() == "on" else None,
    "load_mode": lambda v: ["--load-mode", str(v)] if str(v).strip() not in ("", "auto", "default", "不配置") else None,
    # 多模态 / 视觉塔（mmproj）
    "mmproj": lambda v: ["--mmproj", str(v)] if str(v).strip() not in ("", "off", "auto", "default", "不配置") else None,
    "mmproj_device": lambda v: ["--mmproj-device", str(v)] if str(v).strip() not in ("none", "auto", "", "default", "不配置") else None,
    "image_min_tokens": lambda v: ["--image-min-tokens", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "image_max_tokens": lambda v: ["--image-max-tokens", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    # agent / jinja
    "agent": lambda v: ["--agent"] if str(v).strip() == "on" else None,
    "jinja": lambda v: ["--jinja"] if str(v).strip() == "on" else None,
    # 采样 / 惩罚 / 思考
    "temp": lambda v: ["--temp", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "top_k": lambda v: ["--top-k", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "top_p": lambda v: ["--top-p", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "min_p": lambda v: ["--min-p", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "repeat_penalty": lambda v: ["--repeat-penalty", str(v)] if str(v).strip() not in ("1.0", "1.00", "", "default", "不配置") else None,
    # repeat-last-n：惩罚回看窗口（token 数，二进制默认 64）；default/64=省略
    "repeat_last_n": lambda v: ["--repeat-last-n", str(v)] if str(v).strip() not in ("", "64", "default", "不配置") else None,
    "presence_penalty": lambda v: ["--presence-penalty", str(v)] if str(v).strip() not in ("0", "0.0", "", "default", "不配置") else None,
    "frequency_penalty": lambda v: ["--frequency-penalty", str(v)] if str(v).strip() not in ("0", "0.0", "", "default", "不配置") else None,
    "seed": lambda v: ["--seed", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    # 思考模式（Qwen3 系 thinking）
    "reasoning": lambda v: ["--reasoning", str(v)] if str(v).strip() not in ("", "auto", "default", "不配置") else None,
    "reasoning_effort": lambda v: ["--reasoning-effort", str(v)] if str(v).strip() not in ("", "default", "不配置") else None,
    "reasoning_format": lambda v: ["--reasoning-format", str(v)] if str(v).strip() not in ("", "auto", "default", "不配置") else None,
}

# 不带取值的长 flag（消解冲突时不吞下一个 token）
_BOOL_LONG_FLAGS = {"warmup", "no-warmup", "swa-full", "no-cont-batching",
                    "cont-batching", "no-kv-offload", "kv-offload",
                    "mmproj-offload", "no-mmproj-offload"}

# flag 别名族（冲突消解：用户自定义覆盖时按族去重；-c 与 --ctx-size 同族）
FLAG_ALIASES = [
    {"ctx-size", "c"}, {"threads", "t"}, {"batch-size", "b"}, {"ubatch-size", "ub"},
    {"cont-batching", "cb", "no-cont-batching", "nocb"}, {"prio"}, {"poll"},
    {"warmup", "no-warmup"}, {"dynamic-moe"}, {"flash-attn", "fa"},
    {"n-cpu-moe", "ncmoe", "cpu-moe", "cmoe"}, {"n-cpu-ffn", "ncffn"},
    {"moe-cache-mib"}, {"moe-cache-cpu-share"},
    {"cache-type-k", "ctk"}, {"cache-type-v", "ctv"}, {"cache-reuse"}, {"swa-full"},
    {"load-mode", "lm"}, {"numa"}, {"kv-offload", "kvo", "no-kv-offload", "nkvo"},
    {"temp", "temperature"}, {"top-k"}, {"top-p"}, {"min-p"},
    {"repeat-penalty", "rep-penalty"}, {"presence-penalty", "pre-penalty"},
    {"frequency-penalty", "freq-penalty"}, {"seed", "s"},
    {"reasoning", "rea"}, {"reasoning-effort"}, {"reasoning-format"},
    # MTP 投机解码族（b12212 vanilla）
    {"spec-type"}, {"spec-draft-model", "model-draft"},
    {"spec-draft-n-max", "spec-ngram-mod-n-max"},
    {"cache-type-k-draft", "ctkd"}, {"cache-type-v-draft", "ctvd"},
    # 多模态 / 视觉塔族
    {"mmproj"}, {"mmproj-offload", "mmproj-no-offload", "no-mmproj-offload"},
    {"mmproj-device"}, {"image-min-tokens"}, {"image-max-tokens"},
    # agent / jinja
    {"agent"}, {"jinja"},
]


def _flag_family(tok: str):
    """一个 flag token（'-c'/'--ctx-size'）所属别名族。"""
    bare = tok.lstrip("-")
    for fam in FLAG_ALIASES:
        if bare in fam:
            return frozenset(fam)
    return None


def _strip_flag_pairs(tokens: list, families: set) -> list:
    """删掉 tokens 中属于冲突族的 flag 及其取值（--flag value / -f value 形式）。"""
    out, i = [], 0
    while i < len(tokens):
        tok = tokens[i]
        fam = _flag_family(tok) if tok.startswith("-") else None
        if fam and fam in families:
            take_value = (tok.startswith("--")
                          and tok.lstrip("-") not in _BOOL_LONG_FLAGS
                          and "=" not in tok)
            i += 2 if take_value else 1
            continue
        out.append(tok)
        i += 1
    return out


def merge_custom_overrides(cmd_tokens: list, override_args: str) -> tuple[list, list]:
    """把用户自定义参数字符串并入命令。同名 flag（含别名）以用户为准：
    先删掉生成侧冲突族的 flag，再把用户参数整体追加到末尾。
    返回 (新 token 列表, 被覆盖的冲突族可读列表)。"""
    import shlex
    user = shlex.split(override_args.strip() or "")
    if not user:
        return cmd_tokens, []
    families = set()
    for tok in user:
        if tok.startswith("-"):
            fam = _flag_family(tok)
            if fam:
                families.add(fam)
    if not families:
        return cmd_tokens + user, []
    base = _strip_flag_pairs(cmd_tokens, families)
    hit = sorted("或".join(sorted(f)) for f in families)
    return base + user, hit


def _has_cpu_experts(cmd) -> bool:
    """命令是否含 CPU 驻留专家：-ncmoe/--n-cpu-moe N>0，或 -cmoe/--cpu-moe。
    --moe-cache-mib 只对这种情形有效（给 CPU 专家配 GPU 缓存）。"""
    for i, x in enumerate(cmd):
        if x in ("--n-cpu-moe", "-ncmoe"):
            if i + 1 < len(cmd) and str(cmd[i + 1]).strip() not in ("0", ""):
                return True
        if x in ("--cpu-moe", "-cmoe"):
            return True
    return False


def _strip_ik_flags(cmd) -> list:
    """ik_llama.cpp 纯 CPU 后端不支持这些 vanilla 旗标（否则报 unknown argument → 打印 help 退出）：
    - -ngl / --n-gpu-layers（无 GPU 层概念，纯 CPU）→ 剥 flag + 值
    - --agent（无 agent 子系统）→ 剥
    - --cache-reuse（无该旗标）→ 剥 flag + 值
    （温度 shell 已发长形 --temp，无需转换。）"""
    skip_with_val = {"-ngl", "--n-gpu-layers", "--cache-reuse"}
    skip_no_val = {"--agent"}
    out, i, n = [], 0, len(cmd)
    while i < n:
        t = cmd[i]
        if t in skip_with_val:
            i += 1
            if i < n and not cmd[i].startswith("-"):
                i += 1          # 吃掉其值
            continue
        if t in skip_no_val:
            i += 1
            continue
        out.append(t)
        i += 1
    return out


def _is_ik_binary(binary: str) -> bool:
    r"""识别 ik 引擎二进制（Mac /Volumes/CT/ik/bin/llama-server；Win D:\ik-win\bin\llama-server.exe）。
    路径统一转正斜杠后查 /ik 段（D:/ik-win/bin → 含 /ik ✓），或等于配置 IK_BIN。"""
    b = (binary or "").replace(os.sep, "/").lower()
    ref = (globals().get("IK_BIN") or "").replace(os.sep, "/").lower()
    return "/ik" in b or (ref and b == ref)


# 最近一次 strata 生成信息：(config 路径, 是否相对基座有改动, diff 列表)——GUI「运行/生成」后回显用
LAST_STRATA_GEN = ("", False, [])


def build_command(st: dict, hw: Hardware, plan: dict, binary: str,
                  port: int = 8080, host: str = "127.0.0.1", extra: list | None = None,
                  dynamic_moe: bool = False,
                  params: dict | None = None,
                  override_args: str = "",
                  clear_mode: str = "override") -> list:
    """把 plan 翻译成 llama-server 参数（本地自动探测最高 bin/llama-b*；llama-server / llama-cli 通用）；
    tosh 二进制缺 moe-cache-* 旗标时自动省略。
    Strata 引擎：strata.exe serve --profile <config> --host --port
    clear_mode:
      - "override"（默认）：框架 + 面板参数（default 跳过）+ 用户 override（去重）
      - "clear"：仅框架（binary -m 模型 --host --port）+ 用户 override，**无任何自动参数**"""
    # Strata 引擎：python.exe serve/server.py --engine strata --config <profile> --host --port（bat 同款）
    # 12-08 主人令：面板参数区数据 → 生成后端 JSON（同 vanilla 生成命令）→ 运行执行
    global LAST_STRATA_GEN
    is_strata = (params or {}).get("_engine") == "strata" or (binary == STRATA_BIN and bool(STRATA_SERVER))
    if is_strata:
        # 服务路径：GUI 当前生效值（engbar 可改）优先，缺省用模块常量
        server = (params or {}).get("strata_server") or STRATA_SERVER
        prof_dir = (params or {}).get("strata_profile_dir") or STRATA_CONTROL_DIR
        # 1) 解析基座 profile（预设目录里的日常档 / 用户预制的 json）
        base = resolve_strata_profile(st, (params or {}).get("strata_profile"), profile_dir=prof_dir)
        # 2) 按面板参数生成后端 JSON（args 未变 → 直接用基座，不产生新文件）
        if base:
            config, changed, diff = generate_strata_config(base, params, STRATA_GEN_DIR)
        else:
            config = st.get("path", "").replace(".gguf", "").replace(".strata", "") + ".json"
            changed, diff = False, []
        LAST_STRATA_GEN = (config, changed, diff)
        cmd = [binary, server, "--engine", "strata", "--config", config,
               "--host", host, "--port", str(port)]
        if clear_mode == "clear":
            if override_args:
                import shlex
                cmd += shlex.split(override_args.strip())
        else:
            # 面板参数已生成进 JSON；ovr 覆盖区仍透传给 server.py CLI
            if override_args:
                import shlex
                cmd += shlex.split(override_args.strip())
        if extra:
            cmd += extra
        return cmd
    cmd = [binary, "-m", st["path"], "--host", host, "--port", str(port)]
    if clear_mode == "clear":
        # 清空模式：不加任何面板/自动参数，直接加用户自定义覆盖
        if override_args:
            import shlex
            cmd += shlex.split(override_args.strip())
        return cmd
    p = dict(params or {})
    # --lora 仅 vanilla 引擎支持（ik fork 报 token_embd 形状错 / tosh 未验证）→ 非 vanilla 剥掉，防 ik 拒载
    _lora_v = str(p.get("lora", "")).strip()
    if _lora_v not in ("", "off", "auto", "default", "不配置") and (_is_ik_binary(binary) or "ToshLLM" in binary):
        p.pop("lora", None)
    cmoe_on = p.get("cpu_moe") == "on"
    # ngl：面板可显式指定（含预填的具体数字）；auto 时按 plan 走；default 不下发
    ngl_param = str(p.get("ngl", "auto")).strip()
    ngl_skip = ngl_param in ("", "default", "不配置")
    ngl_auto = ngl_param in ("", "auto", "default", "不配置", "None")
    ngl_val = plan.get("n_gpu_layers", 0)
    # 11-13 定规（主人）：面板无 n-cpu-moe 数字字段 → 一律不自动注入 --n-cpu-moe；
    # 命令只含面板有字段的参数。MoE 全专家上显存的 OOM 风险降级为 estimate() 的
    # oom_risk 提示（GUI info 红字），用户需要时把 `--n-cpu-moe N` 复制进自定义参数框。
    if ngl_skip:
        # 用户显式选 default → 完全不下发 -ngl（二进制默认 -1=尽量卸载）
        pass
    elif not ngl_auto:
        # 用户/预填显式指定 ngl（具体数字） → 直接采用（优先于 plan）
        cmd += ["-ngl", ngl_param]
    elif ngl_val > 0:
        cmd += ["-ngl", str(ngl_val)]
    elif ngl_val == -1:
        if st.get("is_moe"):
            # MoE 拆分：-ngl 999（全层上 GPU）；是否配 --n-cpu-moe 由用户显式决定
            cmd += ["-ngl", "999"]
        else:
            # dense cpu_partial：部分卸载（ngl=一半层），用户可再调
            half = int(st.get("layers", 0) // 2)
            if half > 0:
                cmd += ["-ngl", str(half)]
    else:
        # ngl_val == 0 → 全 CPU
        cmd += ["-ngl", "0"]
    # 面板参数（FLAG_MAP）：默认值省略；冲突族由 merge_custom_overrides 消解
    # 旧版面板键 cache_type 兼容：未拆 k/v 时映射到两个
    if "cache_type" in p and "cache_type_k" not in p and "cache_type_v" not in p:
        p = dict(p)
        p["cache_type_k"] = p.pop("cache_type")
        p["cache_type_v"] = p["cache_type_k"]
    # 12-03 Mac MTP 统一同步：spec 概念值（auto/off/mtp/draft-mtp/ngram-*）统一解析 +
    # MTP 显存头闸，resolve_spec 是与 GUI 显示共用的唯一解析源；"auto" 永不原样下发
    _rs = resolve_spec(st, hw, plan, p, binary)
    p = dict(p)
    p["spec_type"] = _rs["value"]
    if _rs.get("nmax_preset") and str(p.get("spec_draft_n_max", "default")).strip() in ("", "default", "不配置"):
        p["spec_draft_n_max"] = _rs["nmax_preset"]
    plan.setdefault("spec_decision", _rs)   # 决策结果（✓/ℹ/⚠ 行、downgraded/forced）供 GUI/测试取用
    spec_on = str(p.get("spec_type", "off")).strip() not in ("", "off", "none", "default", "不配置")
    is_tosh = "ToshLLM" in binary
    for key, val in p.items():
        if key == "dynamic_moe" and not is_tosh:
            continue
        if key in ("moe_cache_mib", "moe_cache_cpu_share") and is_tosh:
            continue  # ToshLLM 二进制无 moe-cache-* 旗标（help 实测）
        if key in ("spec_draft_model", "spec_draft_n_max", "spec_draft_cache_type_k", "spec_draft_cache_type_v") and not spec_on:
            continue  # MTP/投机解码关闭时不单独下发 draft 参数（含 draft cache 类型）
        if key == "ncpu_moe" and cmoe_on:
            continue  # --cpu-moe 已含全部专家上 CPU，-ncmoe 冗余
        fn = FLAG_MAP.get(key)
        if fn is None:
            continue
        out = fn(str(val))
        if out:
            cmd += out
    if extra:
        cmd += extra
    cmd = merge_custom_overrides(cmd, override_args)[0]
    # --moe-cache-mib / --moe-cache-cpu-share 仅对“专家驻留 CPU”有效；全 GPU（无 -ncmoe N>0 / -cmoe）时
    # 这两个 flag 无缓存对象 → llama-server 报 "exiting due to model loading error"。无 CPU 专家时自动剔除。
    if ("--moe-cache-mib" in cmd or "--moe-cache-cpu-share" in cmd) and not _has_cpu_experts(cmd):
        _drop = {"--moe-cache-mib", "--moe-cache-cpu-share"}
        i = 0
        while i < len(cmd):
            if cmd[i] in _drop:
                del cmd[i:i + 2]        # 去 flag + 其值
            else:
                i += 1
    # ik 引擎（纯 CPU）：剥离不支持的 -ngl/--agent/--cache-reuse
    if _is_ik_binary(binary):
        cmd = _strip_ik_flags(cmd)
    return cmd


def _server_name() -> str:
    """平台引擎文件名：Windows llama-server.exe，POSIX llama-server。"""
    return "llama-server.exe" if os.name == "nt" else "llama-server"


def latest_vanilla_bin() -> str:
    """本地兜底：扫描 bin/llama-b*/llama-server(.exe)，取最高 build 号。
    升级 llama 只需在 bin/ 放新的 llama-bXXXX/ 目录，无需改代码。"""
    bindir = os.path.join(BASE, "bin")
    srv = _server_name()
    best_num, best_path = 0, os.path.join(bindir, "llama-b12212", srv)
    if os.path.isdir(bindir):
        for d in os.listdir(bindir):
            m = re.match(r"^llama-b(\d+)$", d)
            if m and os.path.isfile(os.path.join(bindir, d, srv)):
                if int(m.group(1)) > best_num:
                    best_num, best_path = int(m.group(1)), os.path.join(bindir, d, srv)
    return best_path


def _find_vanilla_bin() -> str:
    import shutil
    p = shutil.which("llama-server")
    if p:
        return p
    if sys.platform == "win32":
        # 主人现役生产 Vulkan 构建（b12374）；存在则优先（PATH 里无 llama-server.exe 时的兜底）
        prod = r"D:\llama-vulkan-x64\llama-server.exe"
        if os.path.exists(prod):
            return prod
    return latest_vanilla_bin()
if sys.platform == "win32":
    # Windows 双引擎基座：vanilla（主人现役 Vulkan 构建）+ ik（本地 MSVC 构建）；
    # tosh 不可用（Metal 仅 macOS）→ 留空，GUI 侧隐藏该行。
    # Strata：独立引擎（strata.exe serve --profile），走 OpenAI 兼容 API
    VANILLA_BIN = _find_vanilla_bin()
    TOSH_BIN = ""
    IK_BIN = r"D:\ik-win\bin\llama-server.exe"   # ik_llama.cpp Windows 构建（纯 CPU AVX2；缺失时 GUI 提示）
    STRATA_BIN = r"D:\strata\control\python\python.exe"   # Strata 引擎解释器
    STRATA_SERVER = r"D:\strata\control\serve\server.py"  # server.py --engine strata --config <profile>
    STRATA_CONTROL_DIR = r"D:\strata\control"             # profile 预设文件目录（日常档）
    STRATA_GEN_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                                  "LlamaShell", "strata-gen")   # 面板→JSON 生成目录（每基座一份，覆盖写）
else:
    VANILLA_BIN = _find_vanilla_bin()
    TOSH_BIN = "/Applications/ToshLLM.app/Contents/Resources/bin/llama-server"
    IK_BIN = "/Volumes/CT/ik/bin/llama-server"    # 第三引擎：ik_llama.cpp（纯 CPU AVX2，本机 35B MoE 最快 ~20 t/s）
    STRATA_BIN = ""  # Strata 暂无 macOS 打包
    STRATA_SERVER = ""
    STRATA_CONTROL_DIR = ""
    STRATA_GEN_DIR = ""

# ---------------- Strata：面板参数 → profile JSON（生成后端命令） ----------------
# 面板 (ctk, ctv) → 引擎 --kv（引擎只接受 k8v4/int8/q4_0/fp16/fp8/k8v8；无映射的混合档保留基座值）
STRATA_KV_MAP = {
    ("q8_0", "q4_0"): "k8v4",
    ("q8_0", "q8_0"): "int8",
    ("q4_0", "q4_0"): "q4_0",
    ("f16",  "f16"):  "fp16",
    ("fp8",  "fp8"):  "fp8",
}
# 引擎 --kv → 面板 (ctk, ctv)（反向预填）
STRATA_KV_REVERSE = {
    "k8v4": ("q8_0", "q4_0"),
    "int8": ("q8_0", "q8_0"),
    "k8v8": ("q8_0", "q8_0"),
    "q4_0": ("q4_0", "q4_0"),
    "fp16": ("f16", "f16"),
    "fp8":  ("fp8", "fp8"),
}


def resolve_strata_profile(st: dict, profile_name: str = None, profile_dir: str = None) -> str:
    """解析 Strata profile 基座 JSON 全路径。
    优先级：显式 profile_name（basename→profile_dir）→ st["strata_profile"]（自动关联）
    → 模型目录同名 .json → profile_dir（默认 D:\\strata\\control）下按 family 取 mtime 最新。"""
    ctl = profile_dir or STRATA_CONTROL_DIR
    raw = profile_name or st.get("strata_profile") or ""
    if raw and ctl:
        p = raw if os.path.isabs(raw) else os.path.join(ctl, raw)
        if os.path.exists(p):
            return p
    # 自动推断：模型目录同名 .json
    if st.get("path"):
        cand = st["path"].replace(".gguf", "").replace(".strata", "") + ".json"
        if os.path.exists(cand):
            return cand
    # 兜底：family 匹配，mtime 最新（日常档）
    fam = st.get("strata_family") or ""
    if fam and ctl:
        cands = [c for c in sorted(glob.glob(os.path.join(ctl, f"strata-*{fam}*.json")))
                 if os.path.basename(c) != "BUNDLE.json"]
        # fallback: GSQ-RCO 量化目录
        if not cands and "GSQ-RCO" in fam:
            cands = [c for c in sorted(glob.glob(os.path.join(ctl, f"strata-*qwen4-35b-a3b*.json")))
                     if os.path.basename(c) != "BUNDLE.json"]
        if cands:
            cands.sort(key=lambda c: (os.path.getmtime(c), c))
            return cands[-1]
    return ""


def strata_panel_prefill(profile_path: str) -> dict:
    """反向解析 profile JSON 的引擎 args → 面板参数值（Strata 模型选中时预填 ①② 区）。
    可映射：--max-context→ctx、--kv→(ctk,ctv)、--spec→(spec_type,spec_draft_n_max)、
    --prefill→ubatch。未出现的 flag 不预填（面板保留全局默认）。"""
    out = {}
    if not profile_path or not os.path.exists(profile_path):
        return out
    try:
        cfg = json.load(open(profile_path, encoding="utf-8"))
    except Exception:
        return out
    args = cfg.get("args", [])

    def gv(k):
        return args[args.index(k) + 1] if k in args else None

    ctx = gv("--max-context") or gv("--max-ctx")
    if ctx:
        out["ctx"] = str(ctx)
    kv = gv("--kv")
    if kv in STRATA_KV_REVERSE:
        out["cache_type_k"], out["cache_type_v"] = STRATA_KV_REVERSE[kv]
    spec = gv("--spec")
    if spec and spec != "off":
        out["spec_type"] = "ngram-cache"
        out["spec_draft_n_max"] = str(spec)
    elif spec == "off" or cfg.get("drafting") == "off":
        out["spec_type"] = "off"
    pre = gv("--prefill")
    if pre:
        out["ubatch"] = str(pre)
    # effort / thinking → ③区（对齐基座：effort low → reasoning_effort low；thinking on → reasoning on）
    eff = cfg.get("effort")
    if eff:
        out["reasoning_effort"] = eff
    think = cfg.get("thinking")
    if think in ("on", "off", "auto"):
        out["reasoning"] = think
    # mmproj → 视觉塔：基座带 --vision + vision 段（mmproj）→ 面板预填该 mmproj（对齐基座，显示"开"）；
    # device 由 vision.gpu 决定（false=cpu/RAM，主人令）
    if gv("--vision") is not None or "--vision" in args:
        vsec = cfg.get("vision")
        if isinstance(vsec, dict) and vsec.get("mmproj"):
            out["mmproj"] = os.path.basename(vsec["mmproj"])[:30]
            out["mmproj_device"] = "gpu" if vsec.get("gpu") else "cpu"
    return out


def generate_strata_config(base_path: str, params: dict, out_dir: str = None) -> tuple:
    """按面板参数克隆基座 profile JSON、覆盖对应引擎 args，写到生成目录。
    可映射键：ctx→--max-context、(ctk,ctv)→--kv、spec_type/spec_draft_n_max→--spec、
    ubatch→--prefill、mmproj(+mmproj_device,image_max_tokens)→--vision(+--vision-tokens)。
    其余键（ngl/batch/flash_attn/agent 等）Strata 引擎无对应 flag，保留基座值。
    返回 (config_path, changed)：args 未变 → 直接回基座路径（不写文件，预设目录保持干净）。"""
    import json as _json
    cfg = _json.load(open(base_path, encoding="utf-8"))
    args = list(cfg.get("args", []))
    p = {k: str(v).strip() for k, v in (params or {}).items() if v not in (None, "")}
    changed = False
    diff = []   # 相对基座的实际改动（供 GUI 回显"你改的确实生效了"）

    def cur(flag):
        return args[args.index(flag) + 1] if flag in args else None

    def setarg(flag, val):
        nonlocal args, changed
        had = flag in args
        if had:
            i = args.index(flag)
            del args[i:i + 2]
            changed = True
            if val is None:
                diff.append(f"{flag}=移除")
        if val is not None:
            args += [flag, str(val)]
            changed = True
            diff.append(f"{flag}={val}")

    # ctx → --max-context（旧档 --max-ctx 同名处理）
    ctx = p.get("ctx")
    if ctx and ctx.isdigit():
        flag = "--max-context" if "--max-context" in args else ("--max-ctx" if "--max-ctx" in args else "--max-context")
        if cur(flag) != ctx:
            setarg(flag, ctx)
    # (ctk, ctv) → --kv（无映射的混合档不动，保留基座）
    kv = STRATA_KV_MAP.get((p.get("cache_type_k", ""), p.get("cache_type_v", "")))
    if kv:
        if cur("--kv") != kv:
            setarg("--kv", kv)
    # spec_type → --spec（off=移除；ngram-*=深度；auto/mtp/空=保留基座）
    st_ = p.get("spec_type", "")
    if st_ == "off":
        if cur("--spec") is not None:
            setarg("--spec", None)
            cfg["drafting"] = "off"
    elif st_ in ("ngram-simple", "ngram-cache", "on"):
        nmax = p.get("spec_draft_n_max", "")
        if not nmax or nmax == "default":
            nmax = "2"
        if cur("--spec") != nmax:
            setarg("--spec", nmax)
    # ubatch → --prefill
    ub = p.get("ubatch")
    if ub and ub.isdigit():
        if cur("--prefill") != ub:
            setarg("--prefill", ub)
    # mmproj → 视觉塔（主人令：默认 RAM=cpu；off=关视觉塔，具体文件=用该 mmproj，default=保持基座）
    mm = p.get("mmproj", "")
    _mm_off = mm in ("off", "none")
    _mm_file = mm not in ("off", "none", "default", "不配置", "")
    if _mm_off:
        # 显式关视觉塔：移除 --vision（带值则连值一起，裸 flag 只删自身，别误删下一个 flag）
        if "--vision" in args:
            i = args.index("--vision")
            if i + 1 < len(args) and not args[i + 1].startswith("-"):
                del args[i:i + 2]
            else:
                del args[i]
            changed = True
            diff.append("--vision=移除")
        if isinstance(cfg.get("vision"), dict):
            del cfg["vision"]
            changed = True
            diff.append("vision段=移除")
    elif _mm_file:
        mmd = p.get("mmproj_device", "")
        dev = "gpu" if mmd == "gpu" else "cpu"
        if cur("--vision") != dev:
            setarg("--vision", dev)
        if isinstance(cfg.get("vision"), dict):
            if cfg["vision"].get("mmproj") != mm:
                cfg["vision"]["mmproj"] = mm
                changed = True
                diff.append(f"vision.mmproj={os.path.basename(mm)}")
            if cfg["vision"].get("gpu", False) != (dev == "gpu"):
                cfg["vision"]["gpu"] = (dev == "gpu")
                changed = True
                diff.append(f"vision.gpu={dev}")
    # 其余（default/空）：视觉塔跟随基座，不动
    # effort / thinking → 基座（③区改动同步到 profile：reasoning_effort → effort，reasoning → thinking）
    reff = p.get("reasoning_effort", "")
    if reff in ("minimal", "low", "medium", "high", "xhigh", "max", "none"):
        if cfg.get("effort") != reff:
            cfg["effort"] = reff
            changed = True
            diff.append(f"effort={reff}")
    rth = p.get("reasoning", "")
    if rth in ("on", "off", "auto"):
        if cfg.get("thinking") != rth:
            cfg["thinking"] = rth
            changed = True
            diff.append(f"thinking={rth}")
    # inking_budget → inkling_thinking_budget（12-10 思考预算旋钮）：非 default 才写，
    # "0"=关思考（零尾部）；数字=封顶总思考 token（前置+尾部共用）；default/空=跟随基座，不动
    ib = p.get("inking_budget", "")
    if ib not in ("", "default"):
        if cfg.get("inkling_thinking_budget") != int(ib):
            cfg["inkling_thinking_budget"] = int(ib)
            changed = True
            diff.append(f"inkling_thinking_budget={ib}")
    # drafting（12-13 DFlash2 布线）：control 键 drafting=off|auto|mtp|dflash2（strata_control/drafting.py）；
    # default/空=保留 profile 原值不动；auto=有 dflash2 包优先、MTP 兜底；dflash2=control 自动获取/转换
    # 对应模型的 dflash2 pack（Qwen4 = qwen4-35b-a3b-dflash2.q4_0.pack）并组装 --draft* argv
    dr = p.get("drafting", "")
    if dr not in ("", "default"):
        if cfg.get("drafting") != dr:
            cfg["drafting"] = dr
            changed = True
            diff.append(f"drafting={dr}")
    # ple（12-14 主人令：参数 ① 区 PLE 表下拉）→ user_args --ple-gguf：control 的 user_args.merge
    # 在每次启动时压过生成 args（setup/写档案改不动它）。PLE ngram 表=原始 00002 分片（Qwen4 族 21G），
    # 引擎 --ple-io direct unbuffered SSD 直读、表永不进 RAM → 多模型变体指向磁盘同一文件即共享。
    # default/空=保留 profile 原值不动；手输全路径直接透传。
    ple = p.get("ple", "")
    if ple and ple != "default":
        ua = cfg.get("user_args")
        if not isinstance(ua, list):
            ua = []
        i = 0
        while i < len(ua):
            if ua[i] == "--ple-gguf":
                del ua[i:i + 2]
            else:
                i += 1
        ua += ["--ple-gguf", ple]
        cfg["user_args"] = ua
        changed = True
        diff.append(f"ple_gguf={os.path.basename(ple)}")
    if not changed:
        return base_path, False, []
    cfg["args"] = args
    cfg["args_written"] = args
    out = out_dir or STRATA_GEN_DIR
    os.makedirs(out, exist_ok=True)
    # 唯一文件名 = 参数集哈希：主人改了参数 → 肉眼可见的新 json（不再“同一个旧 json”）
    import hashlib
    h = hashlib.md5(" ".join(args).encode()).hexdigest()[:8]
    out_path = os.path.join(out, os.path.splitext(os.path.basename(base_path))[0] + f"-shell-{h}.json")
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        _json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, out_path)
    # 清掉同基座的旧生成文件（不同参数集的僵尸 json，避免主人误以为在跑旧档）
    for old in glob.glob(os.path.join(out, os.path.splitext(os.path.basename(base_path))[0] + "-shell*.json")):
        if os.path.abspath(old) != os.path.abspath(out_path):
            try:
                os.remove(old)
            except OSError:
                pass
    return out_path, True, diff


def pick_engine(st: dict, hw: Hardware, forced: str = "auto") -> tuple:
    """返回 (engine, binary, notes)。forced: auto/vanilla/tos/ik/strata（GUI 引擎单选）。
    macOS 三引擎（实测 Gemma4-26B-A4B 纯 CPU：ToshLLM 13.4 t/s > vanilla 9.3 t/s）：
    - 有 Metal 计算 GPU → tosh（AutoMemoryPlan 最优切分）
    - MoE（纯 CPU 也快）→ tosh（其 CPU MoE 内核更快，dynamic-moe 默认 off）
    - 其余 → vanilla
    Windows 双引擎基座（vanilla + ik；tosh 不可用）：
    - 有独显（Vulkan 可 offload）→ vanilla（35B MoE 实机 22 t/s，快过纯 CPU ik ~15 t/s）
    - 无独显纯 CPU → ik（ik_llama.cpp AVX2 MoE 内核更快）
    - forced=ik 任何平台都可显式选用（纯 CPU AVX2 路线）
    - forced=strata → Strata 引擎（strata.exe serve --profile），需配置 profile
    """
    notes = []
    if sys.platform == "win32":
        ik_ok = os.path.exists(IK_BIN)
        strata_ok = os.path.exists(STRATA_BIN) and os.path.exists(STRATA_SERVER)
        if st.get("is_moe") and hw.has_gpu:
            engine = "vanilla"
            reason = "MoE + 独显 → vanilla（Vulkan offload 实机 22 t/s > 纯 CPU ik）"
        elif st.get("is_moe"):
            # 12-08 主人令：Windows 精简 ik（Strata 76+ t/s 覆盖纯 CPU 场景）→ 推荐回 vanilla
            engine = "vanilla"
            reason = "MoE 纯 CPU → vanilla（ik 已精简；大模型请改用 Strata 引擎）"
        else:
            engine = "vanilla"
            reason = "dense → vanilla" + ("（Vulkan offload）" if hw.has_gpu else "（纯 CPU）")
        notes.append(reason)
        forced = (forced or "auto").lower()
        if forced in ("vanilla", "ik", "strata"):
            want = forced
            if want != engine:
                notes.append(f"用户指定 → {want}" + ("（纯 CPU AVX2）" if want == "ik" else ("（Strata 引擎，需 profile）" if want == "strata" else "")))
                engine = want
            if want == "ik" and not ik_ok:
                notes.append(f"⚠ ik 二进制缺失（{IK_BIN}）")
            if want == "strata" and not strata_ok:
                notes.append(f"⚠ Strata 二进制缺失（{STRATA_BIN}）")
        elif forced in ("tosh", "tos"):
            notes.append("⚠ tosh 仅 macOS 可用 → 已按 vanilla 处理")
    else:
        tosh_ok = os.path.exists(TOSH_BIN)
        if st.get("is_moe"):
            engine = "tosh"
            reason = "MoE 模型 → ToshLLM（CPU MoE 内核实测更快）"
        elif hw.metal_compute:
            engine = "tosh"
            reason = "有 Metal 计算 GPU → ToshLLM（VRAM/CPU 最优切分）"
        else:
            engine = "vanilla"
            reason = "无 Metal 计算 GPU（显存仅显示）→ vanilla CPU 后端"
        notes.append(reason)
        if not tosh_ok:
            if engine == "tosh":
                notes.append("但 ToshLLM 二进制缺失 → 回退 vanilla")
                engine = "vanilla"
        forced = (forced or "auto").lower()
        if forced in ("vanilla", "tos", "ik"):
            want = {"vanilla": "vanilla", "tos": "tosh", "ik": "ik"}[forced]
            if want != engine:
                notes.append(f"用户指定 → {want}" + ("（纯 CPU AVX2，本机 35B MoE 最快）" if want == "ik" else ""))
                engine = want
                if want == "tosh" and not tosh_ok:
                    notes.append("⚠ ToshLLM 二进制缺失")
                if want == "ik" and not os.path.exists(IK_BIN):
                    notes.append(f"⚠ ik 二进制缺失（{IK_BIN}）")
    binary = binary_for(engine)
    if st.get("mmap_ok") is False:
        notes.append("模型在 NVMe/网络卷：mmap 会失败 → 整读 RAM（需 32GiB）")
    return engine, binary, notes


def binary_for(engine: str) -> str:
    """ik → ik_llama.cpp 纯 CPU；tosh/auto(且 ToshLLM 存在) → ToshLLM；strata → Strata 引擎；否则本地最高编号 llama-b*。"""
    if engine == "ik":
        return IK_BIN
    if engine == "strata":
        return STRATA_BIN
    if engine in ("tosh", "auto") and os.path.exists(TOSH_BIN):
        return TOSH_BIN
    return VANILLA_BIN


def engine_binary(engine: str) -> str:
    return binary_for(engine)


# ---------------------------------------------------------------- GUI 预填（每模型自动优化默认值）

# ctx 上限：首选 65536（与用户默认一致），装不下就逐级降
CTX_PREFILL_CANDS = [65536, 32768, 16384, 8192, 4096]


def prefill(st: dict, hw: Hardware, kv_type: str = "q8_0") -> dict:
    """每模型自动优化预填值：尽量把模型/专家装进显存（提速），并取装得下的最大 ctx。
    返回面板 key 的 dict，GUI 在模型无持久记录时以它作 *可编辑* 默认值。

    12-03 Mac 同步（注入策略）：只预填 ①② 区键；不自动注入 cpu_moe/moe_cache_mib
    （11-13 定规：--n-cpu-moe 不自动注入，推荐值走信息面板/自定义框）；③ 区
    （采样/思考）由 GUI 层 ZONE3_KEYS 保护，永不被预填复位。

    社区经验来源（2026-11，RX 6600 8GB VRAM / macOS Metal）：
    - MoE (Qwen3-35B-A3B)：-ngl 999 + --n-cpu-moe 32 + q8_0 KV + fa=on
      → ToshLLM dynamic-moe ~24 T/s；vanilla + -b 4096 -ub 1024 → 8K prefill 222 tok/s
    - dense (Qwen2.5-27B Q4_K_M ~15.7 GiB)：8GB VRAM 装不下 → 纯 CPU，
      32GB RAM budget (72%−2G=21 GiB) 够 ctx=65536 q8_0
    - threads = 物理核数（i5-12400F → 6）比逻辑核更稳
    - MoE 大 ctx 开 flash-attn（省 KV 显存）；dense 小 ctx 交给 auto
    - MoE：-ngl 999 + --n-cpu-moe N；moe_cache_mib 有值时配 moe_cache_cpu_share=0.5
    - dense 全显存存得下 → -ngl=全部层数；存不下(cpu_partial) → -ngl=一半
    """
    chosen = None
    for c in CTX_PREFILL_CANDS:
        p = recommend(st, hw, ctx=c, kv_type=kv_type)
        if p.get("level") not in ("warn", "no"):
            chosen = (c, p)
            break
        chosen = (c, p)  # 回退：最小 ctx
    if chosen is None:
        c = CTX_PREFILL_CANDS[-1]
        chosen = (c, recommend(st, hw, ctx=c, kv_type=kv_type))
    c, p = chosen

    # dense 超显存（reject_gpu → 纯 CPU）：显存装不下，但主机内存往往还有余量
    # → 按 RAM 预算（72% − 2g 留白）重挑 ctx：取装得下的最大档，不白丢上下文
    if not st.get("is_moe") and p.get("mode") == "reject_gpu" and hw.has_gpu:
        ram_budget = hw.ram_gb * 0.72 - 2.0
        compute_gb = 0.9 + st.get("total_b", 0) * 0.012
        best = None
        for cand in CTX_PREFILL_CANDS:  # 已降序
            need = st["file_gb"] * 1.03 + _kv_gb(st, cand, kv_type) + compute_gb + 1.0
            if need <= ram_budget:
                best = cand
                break
        if best and best != c:
            c, p = best, recommend(st, hw, ctx=best, kv_type=kv_type)

    # 默认参数（11-23 主人定规：统一 -b 2048 -ub 2048、cache-ram 4096；
    # 图像 min/max 走面板默认 1024/2048。历史 MoE 最佳 -b 4096 -ub 1024 如需可面板手改）
    _batch, _ubatch = ("2048", "2048")
    if st.get("is_moe"):
        _ubatch = p.get("ubatch_reco") or _ubatch   # 12-03 台账 #6：MoE ubatch 分档（oom→512/40T→1024/其它→2048）
    pre = {
        "ctx": str(p.get("ctx", c)),
        "cache_type_k": p.get("kv_type", "q8_0"),
        # 12-03 台账 #5 k8v16 档：显存宽裕（无 OOM 且 ideal/good）→ V 侧升 f16；OOM 一律 q8_0/q8_0
        "cache_type_v": p.get("kv_v_reco") or p.get("kv_type", "q8_0"),
        "flash_attn": "on",          # 默认 on（11-22 主人定）：MoE 受益大，dense/GPU 有益，纯 CPU 上是 no-op 无害
        "threads": "8",          # 本机 -t8 最优（i5 6P/12T；-t12 超订掉速）
        "batch": _batch,
        "ubatch": _ubatch,
        "cache_ram": "4096",     # KV 缓存 RAM 上限（MiB，是上限非预占；11-23 主人定 4096）
        "agent": "on",
        "jinja": "on",
    }
    if st.get("is_moe"):
        pre["ngl"] = "999"
        # 11-13/11-29/12-03 定规：不自动注入 --n-cpu-moe / cpu_moe / moe_cache_mib。
        # 热专家缓存推荐值（moe_cache_reco）由 GUI 信息面板/自定义框展示，用户手动采纳。
    else:
        ngl = p.get("n_gpu_layers", 0)
        if ngl > 0:
            pre["ngl"] = str(ngl)          # 全层进显存
        elif ngl == -1:
            pre["ngl"] = str(int(st.get("layers", 0) // 2))  # cpu_partial：一半进显存
        else:
            pre["ngl"] = "0"              # reject / cpu_only：全 CPU
    return pre


if __name__ == "__main__":
    import gguf_fast, os, glob
    M = r"D:\models" if sys.platform == "win32" else "/Volumes/CT/models"
    hw = detect_hardware()
    tosh_ok = os.path.exists(TOSH_BIN)
    print(f"HW: {hw.cpu_brand} | {hw.ram_gb:.0f}GiB | "
          f"{hw.physical_cores}C/{hw.logical_cores}T | Metal计算={hw.metal_compute} | GPUs: "
          + (", ".join(f"{g['name']} {g['vram_gb']}GiB{'(iGPU)' if g['integrated'] else ''}"
                       for g in hw.gpus) or "none"))
    print(f"Engines: vanilla={'OK' if os.path.exists(VANILLA_BIN) else '缺失'} ({os.path.basename(os.path.dirname(VANILLA_BIN))}) "
          f"tosh={'OK' if tosh_ok else '缺失'}")
    for p in sorted(glob.glob(M + "/*.gguf")):
        if "mmproj" in p or "clip" in p or "whisper" in p.lower():
            continue
        h = gguf_fast.parse_gguf_header(p)
        st = model_stats(h)
        plan = recommend(st, hw)
        engine, bin_path, eng_notes = pick_engine(st, hw)
        p = {"threads": "auto", "temp": "0.8", "top_p": "0.95",
             "top_k": "40", "flash_attn": "on", "dynamic_moe": "off"}
        cmd = build_command(st, hw, plan, bin_path, params=p)
        print(f"\n== {st['name']}  ({st['total_b']:.0f}B"
              + (f" MoE act={st['active_b']:.0f} exp={st['expert_count']}" if st["is_moe"] else " dense")
              + f")  engine={engine}")
        print(f"   {'; '.join(eng_notes)}")
        print(f"   mode={plan['mode']} level={plan['level']} ctx={plan['ctx']} kv={plan['kv_type']}")
        print(f"   ngl={plan.get('n_gpu_layers')} ncmoe={plan.get('n_cpu_moe')} "
              f"vram_need={plan.get('vram_need_gb')} ram_need={plan.get('ram_need_gb')}")
        print(f"   {plan.get('speed', '')}")
        if plan["warnings"]:
            print("   ! " + "; ".join(plan["warnings"]))
        print("   CMD: " + " ".join(cmd))