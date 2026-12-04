# -*- coding: utf-8 -*-
"""Qwen4-35B-A3B @131072 参数基准（b12974 vanilla Vulkan + 6800XT 16G）。
分两阶段：phase1 = MTP 决策（A0 基线 vs draft-mtp n-max 3/6/3+GPU）；
phase2 = 参数探求（kv 类型 / fa / threads / ubatch / moe-cache）。
结果追加 JSONL 到 scratch，每条打印一行摘要。
用法：venv python _bench_q4.py phase1|phase2
"""
import json, os, re, subprocess, sys, time

BIN = r"D:\llama-vulkan-x64-b12974\llama-cli.exe"
MODEL = r"D:\models\Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
MTP = r"D:\models\mtp-Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
PROMPT_SHORT = "写一篇关于深海的神话故事，"
PROMPT_LONG_FILE = os.path.join(os.environ.get("LOCALAPPDATA"), "Temp", "_bench_q4_prompt_long.txt")
OUT = os.path.join(os.environ.get("LOCALAPPDATA"), "hermes", "cache", "scratch", "bench_q4_results.jsonl")

COMMON = [
    "-m", MODEL, "-c", "131072", "-ngl", "999", "--cpu-moe",
    "-fa", "auto", "-b", "2048", "-ub", "512",
    "--no-warmup",
]

def run(name, extra, prompt=PROMPT_SHORT, n=256, timeout=1500):
    cmd = [BIN, "-t", "8", "-v"] + COMMON + extra + ["-p", prompt, "-n", str(n)]
    log = []
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        log = (p.stdout or "") + "\n" + (p.stderr or "")
        rc = p.returncode
    except subprocess.TimeoutExpired as e:
        log = ((e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else str(e.stdout or "")) + \
              ((e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else str(e.stderr or ""))
        rc = -1
    # 留原始日志（排障用）
    try:
        os.makedirs(os.path.join(os.path.dirname(OUT), "bench_q4_logs"), exist_ok=True)
        open(os.path.join(os.path.dirname(OUT), "bench_q4_logs", f"{name}.log"), "w",
             encoding="utf-8").write(log)
    except OSError:
        pass
    rec = {"name": name, "rc": rc, "wall_s": round(time.time() - t0, 1), "cmd": " ".join(cmd)}
    # b12974 新格式：[ Prompt: 23.5 t/s | Generation: 19.4 t/s ]
    m = re.search(r"\[ Prompt:\s*([\d.]+) t/s \| Generation:\s*([\d.]+) t/s \]", log)
    if m:
        rec["pp_tps"] = float(m.group(1))
        rec["gen_tps"] = float(m.group(2))
    # 旧格式兜底
    if "pp_tps" not in rec:
        m = re.search(r"prompt eval time\s*=\s*([\d.]+) ms / (\d+) tokens", log)
        if m:
            rec["pp_tps"] = round(int(m.group(2)) / (float(m.group(1)) / 1000), 1)
        m = re.search(r"\beval time\s*=\s*([\d.]+) ms / (\d+) tokens", log)
        if m:
            rec["gen_tps"] = round(int(m.group(2)) / (float(m.group(1)) / 1000), 2)
    m = re.search(r"offloaded (\d+)/(\d+) (?:layers|tensors) to GPU", log)
    if m: rec["offload"] = f"{m.group(1)}/{m.group(2)}"
    spec = [l.strip() for l in log.splitlines()
            if re.search(r"draft_n_max|accept|spec.*t/s|speculative_result|common_spec", l) and "SSE" not in l]
    if spec: rec["spec_lines"] = spec[:8]
    if "out of memory" in log.lower() or "failed to allocate" in log.lower():
        rec["oom"] = True
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[{name}] rc={rc} gen={rec.get('gen_tps')} t/s pp={rec.get('pp_tps')} t/s "
          f"offload={rec.get('offload')} oom={rec.get('oom', False)} ({rec['wall_s']}s)", flush=True)
    return rec

def phase1():
    run("A0_baseline", [])
    run("B1_mtp_n3", ["-md", MTP, "--spec-type", "draft-mtp", "--spec-draft-n-max", "3"])
    run("B2_mtp_n6", ["-md", MTP, "--spec-type", "draft-mtp", "--spec-draft-n-max", "6"])
    run("B3_mtp_n3_gpu", ["-md", MTP, "--spec-type", "draft-mtp", "--spec-draft-n-max", "3",
                          "--spec-draft-ngl", "all"])

def phase2():
    long_prompt = "@" + PROMPT_LONG_FILE
    # 先补跑基线（若 phase1 缺）
    if not any(json.loads(l)["name"] == "A0_baseline" for l in open(OUT, encoding="utf-8") if "A0_baseline" in l):
        run("A0_baseline", [])
    run("P2_kvq8", ["--cache-type-k", "q8_0", "--cache-type-v", "q8_0"])
    run("P2_fao", ["-fa", "off"])
    run("P2_t16", ["-t", "16"])
    run("P2_ub1024", ["-ub", "1024"], prompt=long_prompt, n=0)
    run("P2_ub2048", ["-ub", "2048"], prompt=long_prompt, n=0)
    run("P2_moech4", ["--moe-cache-mib", "4096"])
    run("P2_moech8", ["--moe-cache-mib", "8192"])

def run_server(name, extra, prompt_text, n=0, port=18190, timeout=900):
    """长 prompt 走 llama-server + /completion（命令行 32k 上限规避）；解析 server 日志计时行。
    server 输出直接落盘（避免 pipe 缓冲截断）；503（模型加载中）重试至 timeout。"""
    import time as _t
    cmd = [BIN.replace("llama-cli.exe", "llama-server.exe"),
           "--port", str(port), "-t", "8", "-v"] + COMMON + extra
    t0 = _t.time()
    logpath = os.path.join(os.path.dirname(OUT), "bench_q4_logs", f"{name}_server.log")
    os.makedirs(os.path.dirname(logpath), exist_ok=True)
    logf = open(logpath, "w", encoding="utf-8")
    p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, text=True)
    resp = ""
    rc = 0
    try:
        import urllib.request, json as _json
        for _ in range(240):          # /health 轮询（3 分钟内）
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
                break
            except Exception:
                if _t.time() - t0 > timeout:
                    raise RuntimeError(f"{name}: server 未就绪")
                _t.sleep(1)
        body = _json.dumps({"prompt": prompt_text, "n_predict": n}).encode()
        for _attempt in range(200):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/completion",
                                             data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    resp = r.read().decode("utf-8", "replace")[:200]
                break
            except Exception as e:
                code = getattr(e, "code", 0)
                if code == 503 and _t.time() - t0 < timeout:
                    _t.sleep(5)          # 模型还在加载 → 重试
                    continue
                rc = -1
                resp = str(e)[:200]
                break
        if rc == 0 and not resp:
            rc = -1
            resp = "503 重试窗口耗尽（模型未就绪？）"
    finally:
        p.terminate()
        try:
            p.wait(timeout=15)
        except Exception:
            p.kill()
        logf.close()
    log = open(logpath, encoding="utf-8", errors="replace").read()
    rec = {"name": name, "rc": rc, "wall_s": round(_t.time() - t0, 1), "resp": resp[:80],
           "cmd": " ".join(cmd)}
    # server 日志：prompt eval time = X ms / N tokens（取 token 数最大的一条）
    best = None
    for m in re.finditer(r"prompt eval time\s*=\s*([\d.]+) ms / (\d+) tokens", log):
        if best is None or int(m.group(2)) > best[1]:
            best = (float(m.group(1)), int(m.group(2)))
    if best:
        rec["pp_tps"] = round(best[1] / (best[0] / 1000), 1)
        rec["pp_tok"] = best[1]
    m = re.search(r"offloaded (\d+)/(\d+) (?:layers|tensors) to GPU", log)
    if m:
        rec["offload"] = f"{m.group(1)}/{m.group(2)}"
    if "out of memory" in log.lower() or "failed to allocate" in log.lower():
        rec["oom"] = True
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[{name}] rc={rc} pp={rec.get('pp_tps')} t/s ({rec.get('pp_tok')} tok) "
          f"offload={rec.get('offload')} oom={rec.get('oom', False)} ({rec['wall_s']}s)", flush=True)
    return rec


def make_long_prompt():
    para = ("深海的灯塔在风暴之夜亮着，船长望着远处说：「再撑一小时。」舱内的水声像老钟摆，"
            "水手们轮流舀水，没有人说话。灯塔的光每十二秒扫过一次海面，像一根金色的鞭子。"
            "「鱼群呢？」二副问。「鱼群在等潮。」船长答。" * 40)
    with open(PROMPT_LONG_FILE, "w", encoding="utf-8") as f:
        f.write(para)
    return para

def final_runs():
    long = open(PROMPT_LONG_FILE, encoding="utf-8").read()
    print(f"long prompt chars={len(long)}", flush=True)
    run("F1_a0_pp", [], prompt=long, n=0)
    run("F2_ub1024_pp", ["-ub", "1024"], prompt=long, n=0)
    run("F3_ub2048_pp", ["-ub", "2048"], prompt=long, n=0)
    # 最终组合：kv q8_0 + 胜者 ubatch（按 pp 结果定，先 2048；若 1024 更快由调用方再补）
    run("F4_combo_q8u2048", ["--cache-type-k", "q8_0", "--cache-type-v", "q8_0", "-ub", "2048"],
        prompt=long, n=256)

if __name__ == "__main__":
    make_long_prompt()
    print("OUT =", OUT, flush=True)
    if sys.argv[1] == "phase1":
        phase1()
    elif sys.argv[1] == "phase2":
        phase2()
    else:
        final_runs()
    print("DONE", flush=True)
