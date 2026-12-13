"""llama-shell 0.2 回归测试（Windows 双引擎基座 + 文生图页；每次打包前跑，全 PASS 才出货）。

覆盖 0.1 历史坑（1-10）+ 0.2 新功能门（11-16）：
  1. 按钮绑定共存（add="+" 不顶掉点击）
  2. 启动→日志滚→停止→再启动→日志继续滚
  3. 非零退出有诊断且 _poll 不断链
  4. PROC_EXIT pid 标签（旧进程迟到事件不误判）
  5. 主线程 _update_hwload 不阻塞（GPU 采样后台线程化）
  6. 引号规则（.gguf 引、二进制不引；反斜杠路径安全）
  7. Windows 双引擎基座：默认 vanilla、tosh 行隐藏、引擎单选恰为 {ik, vanilla}
  8. 清空模式（0.2 StringVar override/clear）仅框架+输入
  9. ovr 旧覆盖切模型不再静默注入（override 键不持久化）
 10. 用户停止非零退出码不打红字
 11. 0.2 参数面板 36 项齐 + FREE_EDIT_KEYS + SKIP 含 mtp/lora + MTP/LoRA 候选
 12. 引擎旗标语义：ik 剥 -ngl/--agent/--cache-reuse；MTP 引擎感知；lora 仅 vanilla；cache_ram
 13. build_image_command（-r/--strength 仅 edit_capable；lora 标签；offload >5GB）
 14. sd-cli 默认探测（Windows LocModel 引擎目录）
 15. 图片页控件齐 + 升级按钮在 engbar（无独立升级行）
"""
import sys, os, re, time, ctypes, json, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))
if sys.platform == "win32":
    ctypes.windll.user32.SetProcessDPIAware()

import tkinter as tk
import tkinter.messagebox as mbox
import gui

FAILS = []

def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)

def fake_argv(exit_code=0):
    code = ("import sys, time\n"
            "for i in range(3):\n    print(f'FAKE_LINE{i}', flush=True)\n    time.sleep(0.4)\n"
            f"sys.exit({exit_code})")
    return [sys.executable, "-c", code]

ROOT = tk.Tk()
ROOT.withdraw()
gui.messagebox = mbox
for k in ("showinfo", "showwarning", "showerror"):
    setattr(mbox, k, lambda *a, **kw: None)

# 11-27 hermetic：回归门不得依赖 D 盘 b 版本目录是否还在（b12651 被删后
# 基线配置指向不存在的二进制 → cmd 框为空 → #8 IndexError 整门崩掉）。
# 基线配置的引擎二进制有缺失时，注入临时配置：vanilla 指现存最高 b 目录（无则
# 兜底 ik 二进制），ik 指 D:\ik-win\bin。全齐则不注入（保持原行为）。
_base_cfg = gui._load_config()
_v, _ik = _base_cfg.get("vanilla_bin") or "", _base_cfg.get("ik_bin") or ""
_vok, _ikok = bool(_v) and os.path.isfile(_v), bool(_ik) and os.path.isfile(_ik)
if not (_vok and _ikok):
    repl_v, repl_ik = _v, _ik
    if not _vok:
        for _n, _d in gui.win_vulkan_builds():
            _c = os.path.join(_d, gui._LLAMA_SRV)
            if os.path.isfile(_c):
                repl_v = _c
                break
        if not (repl_v and os.path.isfile(repl_v)):
            repl_v = r"D:\ik-win\bin\llama-server.exe"   # 兜底：门只要求可解析二进制
    if not _ikok:
        repl_ik = r"D:\ik-win\bin\llama-server.exe"
    if not os.path.isfile(repl_ik):
        # 12-08 Windows 精简后 D:\ik-win 可能已删净 → ik 槽位兜底用 vanilla 二进制（门只要求可解析）
        repl_ik = repl_v
    if not (os.path.isfile(repl_v) and os.path.isfile(repl_ik)):
        raise SystemExit(f"regression: 找不到可用引擎二进制 (vanilla={repl_v} ik={repl_ik})")
    _cfg_tmp = os.path.join(tempfile.gettempdir(), "llama-shell-regtest-config.json")
    _cfg_data = dict(_base_cfg)
    _cfg_data["vanilla_bin"] = repl_v
    _cfg_data["ik_bin"] = repl_ik
    json.dump(_cfg_data, open(_cfg_tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    gui.CONFIG_FILE = _cfg_tmp
    print(f"[hermetic] 注入临时配置: vanilla={repl_v} | ik={repl_ik}")

app = gui.App(ROOT)
ROOT.update(); time.sleep(0.3)

def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        ROOT.update(); time.sleep(0.05)

def out_lines(t):
    return len(re.findall(r"FAKE_LINE\d", t))

# 1) 按钮绑定共存（0.2：Button-1=点击逻辑、ButtonPress-1=手感反馈，两者并存）
b1 = lambda cv: len(re.findall(r"\[\S+<lambda>", cv.bind("<Button-1>")))
pr = lambda cv: "<ButtonPress-1>" in cv.bindtags() or cv.bind("<ButtonPress-1>") != "[]"
check("按钮绑定共存(点击+手感)", b1(app.run_cv) >= 1 and b1(app.stop_cv) >= 1
      and pr(app.run_cv) and pr(app.stop_cv),
      f"run={b1(app.run_cv)} stop={b1(app.stop_cv)}")

# 2) 完整旅程：run→log→stop→run→log
app._spawn(fake_argv()); pump(2.6)
t1 = app.log.get("1.0", "end")
check("第1次运行日志滚动", out_lines(t1) == 3, f"rows={out_lines(t1)}")
app._stop(); pump(0.5)
check("停止后 proc 清空", app.proc is None)
app._spawn(fake_argv()); pump(2.6)
t2 = app.log.get("1.0", "end")
check("停后再开日志继续刷", out_lines(t2) - out_lines(t1) == 3, f"delta={out_lines(t2)-out_lines(t1)}")

# 3) 非零退出：诊断日志且 _poll 存活
app._spawn(fake_argv(3)); pump(2.6)
t3 = app.log.get("1.0", "end")
check("非零退出有诊断日志", "进程已退出 rc=3" in t3)
app._spawn(fake_argv()); pump(2.6)
t4 = app.log.get("1.0", "end")
check("非零退出后 _poll 未断链(日志继续刷)", out_lines(t4) - out_lines(t3) == 3,
      f"delta={out_lines(t4)-out_lines(t3)}")

# 4) PROC_EXIT pid 标签（旧进程事件不误杀新进程状态）
app.proc = None
app.q.put("PROC_EXIT:99999:1")
pump(0.6)
txt = app.log.get("1.0", "end")
check("旧进程退出事件不误判当前状态",
      "旧进程事件已忽略" not in txt.split("启动")[-1] or "进程已退出 rc=1" in txt)

# 5) 主线程不阻塞（Windows GPU 采样已后台化）
t0 = time.time()
for _ in range(3):
    app._update_hwload()
dt = (time.time() - t0) / 3 * 1000
check("主线程 hwload 不卡顿(<100ms)", dt < 100, f"{dt:.0f} ms")

# 6) 引号规则（双轨：_shell_str 显示串套引号；posix shlex 解析回不带引号的原始 token）
s = gui._shell_str([r"D:\llama-vulkan-x64\llama-server.exe", "-m", r"D:\models\A-B\gguf模型.gguf",
                    r"D:/ik-win/bin/llama-server.exe"])
check("引号规则(反斜杠/中文必引,正斜杠裸路径不引)",
      '"D:\\llama-vulkan-x64\\llama-server.exe"' in s
      and '"D:\\models\\A-B\\gguf模型.gguf"' in s
      and "D:/ik-win/bin/llama-server.exe" in s and '"D:/ik-win/bin/llama-server.exe"' not in s,
      s[:120])
# 双轨不变量：显示串经 posix shlex 解析 == 原始 token 列表（Popen 实参）
import shlex as _shlex
_toks = [r"D:\ik-win\bin\llama-server.exe", "-m", r"D:\models\A-B\m.gguf", "--host", "127.0.0.1"]
check("双轨不变量(_shell_str→posix shlex 还原原始token)",
      _shlex.split(gui._shell_str(_toks)) == _toks)

# 6b) moe-cache-mib 语义 + 6c) 自由输入键
import recommend as _rec
import gguf_fast
_hw = _rec.Hardware(ram_gb=32, physical_cores=8, logical_cores=16, cpu_brand="x",
                    gpus=[{"name": "g", "vram_gb": 8.0, "integrated": False, "usable_compute": True}],
                    ram_bw_gbps=50, metal_compute=False, vulkan_compute=True)
_st = {"name": "m", "path": r"D:\models\m.gguf", "is_moe": True, "total_b": 35, "active_b": 3.3,
      "layers": 40, "file_gb": 21.0, "expert_gb": 14.0, "kv_bpt": 1.0, "mmap_ok": True, "hidden": 4096}
_pl = _rec.recommend(_st, _hw, ctx=32768, kv_type="q8_0")
c0 = " ".join(_rec.build_command(_st, _hw, _pl, "llama-server.exe", 8080, "127.0.0.1",
                                 params={"moe_cache_mib": "0"}))
c1 = " ".join(_rec.build_command(_st, _hw, _pl, "llama-server.exe", 8080, "127.0.0.1",
                                 params={"moe_cache_mib": "1536", "cpu_moe": "on"}))
check("moe-cache-mib=0 → 不下发旗标", "--moe-cache-mib" not in c0)
check("moe-cache-mib=1536(CPU专家在场) → 下发", "--moe-cache-mib 1536" in c1, c1[:120])
check("moe_cache_mib/cache_ram 可手输(在 FREE_EDIT_KEYS)",
      "moe_cache_mib" in gui.FREE_EDIT_KEYS and "cache_ram" in gui.FREE_EDIT_KEYS)

# 7) Windows 双引擎基座：默认 vanilla；tosh 行隐藏；引擎单选恰为 {ik, vanilla}
if sys.platform == "win32":
    check("Windows 默认引擎 = vanilla", app.engine_var.get() == "vanilla", app.engine_var.get())
    tosh_labels = [w for w in app.engbar.winfo_children()
                   if w.winfo_class() == "TLabel" and str(w.cget("text")) == "tosh:"]
    check("Windows engbar 隐藏 tosh 行", not tosh_labels)
    rb_txts = [str(w.cget("text")) for w in app.f_eng.winfo_children()
               if w.winfo_class() == "TRadiobutton"]
    eng_rbs = [t for t in rb_txts if t in ("ik", "vanilla", "strata", "tosh", "auto")]
    # 12-08 主人令 Windows 精简：ik 删净、双引擎 = vanilla + strata
    check("Windows 引擎单选恰为 vanilla/strata", sorted(eng_rbs) == ["strata", "vanilla"], str(rb_txts))

# 8) 清空模式（0.2 StringVar：override/clear）
kids = app.tree.get_children()
while not kids:   # 等扫描完成
    ROOT.update(); time.sleep(0.1)
    kids = app.tree.get_children()
app.tree.selection_clear(); app.tree.selection_set(kids[0]); app.tree.focus(kids[0])
app._on_select(); pump(1.0)
app.clear_mode_var.set("clear")
app.ovr.config(state="normal"); app.ovr.delete("1.0", "end")
app.ovr.insert("1.0", "-c 8192 -fa on")
app._refresh_recommend(); ROOT.update()
cmd_line = (app.cmd.get("1.0", "end").strip().splitlines() or [""])[0]
ok_clear = bool(cmd_line) and ("--host" in cmd_line and "-c 8192" in cmd_line and "-fa on" in cmd_line
            and "-ngl" not in cmd_line and "--ctx-size" not in cmd_line)
check("清空模式(仅 框架+输入，无自动参数)", ok_clear,
      "cmd 框为空（引擎二进制缺失?）" if not cmd_line else cmd_line[:120])
app.clear_mode_var.set("override")
app.ovr.delete("1.0", "end")
app._refresh_recommend(); ROOT.update()
cmd_line2 = (app.cmd.get("1.0", "end").strip().splitlines() or [""])[0]
check("切回覆盖模式(自动参数恢复)", bool(cmd_line2) and ("-ngl" in cmd_line2 or "-m " in cmd_line2),
      "cmd 框为空" if not cmd_line2 else cmd_line2[:80])

# 9) ovr 旧覆盖不再静默注入 + 不持久化 override 键
key = app.tree.item(kids[0], "values")[-1]
d = json.load(open(gui.STATE_FILE, encoding="utf-8"))
old_entry = d.get(key)
d[key] = {"params": {"ctx": "32768"}, "override": "-c 8192 -fa on",
          "engine": "vanilla", "port": "8080", "host": "127.0.0.1"}
json.dump(d, open(gui.STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
try:
    app.tree.selection_set(kids[0]); app.tree.focus(kids[0]); app._on_select()
    pump(1.2)
    ovr_txt = app.ovr.get("1.0", "end").strip()
    app._refresh_recommend(); pump(0.8)
    cmd_line = app.cmd.get("1.0", "end").strip().splitlines()[0]
    check("ovr 旧覆盖不再静默注入(切模型清空)",
          ovr_txt == "" and "-fa" not in cmd_line and "-c 8192" not in cmd_line,
          f"ovr={ovr_txt!r} cmd尾部={cmd_line[-60:]}")
    app._save_state_entry()
    d2 = json.load(open(gui.STATE_FILE, encoding="utf-8"))
    check("state 不持久化 override 键", "override" not in (d2.get(key) or {}))
finally:
    d = json.load(open(gui.STATE_FILE, encoding="utf-8"))
    if old_entry:
        d[key] = old_entry
    else:
        d.pop(key, None)
    json.dump(d, open(gui.STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)

# 10) 用户点停止 → 非零退出码是常态，不打红字（崩溃才打）
before_log = app.log.get("1.0", "end")
app._spawn(fake_argv()); pump(1.0)
app._stop()
# 12-11 加固：poller 线程补 "已停止（用户停止…）" 日志，机器忙时固定 pump(2.5) 可能等不到 → 条件等待
for _ in range(40):   # 最多 ~10s
    if "用户停止" in app.log.get("1.0", "end")[len(before_log):]:
        break
    pump(0.25)
tail_log = app.log.get("1.0", "end")[len(before_log):]
check("用户停止不打红字诊断",
      "用户停止" in tail_log and "常见原因" not in tail_log,
      tail_log.splitlines()[-3:])

# 11) 0.2 参数面板 36 项齐
expect_36 = {"ngl", "threads", "cpu_moe", "moe_cache_mib", "batch", "ubatch", "no_warmup",
             "mmproj", "mmproj_device", "image_min_tokens", "image_max_tokens", "agent",
             "ctx", "flash_attn", "cache_type_k", "cache_type_v", "spec_type",
             "spec_draft_model", "spec_draft_n_max", "spec_draft_cache_type_k",
             "spec_draft_cache_type_v", "lora", "cache_ram", "load_mode",
             "temp", "top_k", "top_p", "min_p", "repeat_penalty", "presence_penalty",
             "frequency_penalty", "seed", "repeat_last_n", "reasoning", "reasoning_effort", "jinja"}
missing = expect_36 - set(app.pv)
check("0.2 参数面板 36 项齐", not missing, f"missing={missing}")

# 12) SKIP 过滤 lora/mmproj（附属文件不进主模型库）+ MTP 变体整模进库（11-28 主人令）
tmpd = tempfile.mkdtemp(prefix="lshell_")
for fn in ("real-model.gguf", "real-model-MTP.gguf", "adapter-lora.gguf", "mmproj-vision.gguf"):
    open(os.path.join(tmpd, fn), "w").close()
found = [os.path.basename(st.get("path", "")) for st in gui.scan_models(tmpd)]
check("SKIP 过滤 lora/mmproj，MTP 变体进库", found == ["real-model-MTP.gguf", "real-model.gguf"], str(found))
mc, md, mm = gui._build_mtp_cands(tmpd)
check("MTP 候选(off+文件)", md[0] == "off" and any("MTP" in x for x in md), str(md))
lc, ld, lm = gui._build_lora_cands(tmpd)
check("LoRA 候选(off+文件)", ld[0] == "off" and any("lora" in x for x in ld), str(ld))

# 12b) 新量化码（PQ2_0 dt=142 等）未知 dtype 兜底：GB 列不得塌成 0.1G（11-28 主人令）
_bonsai = os.path.join(r"D:\models", "Bonsai-2.5-27B-UNCENSORED-PQ2_0.gguf")
if os.path.isfile(_bonsai):
    _h = gguf_fast.parse_gguf_header(_bonsai)
    _st = _rec.model_stats(_h)
    _real_gb = os.path.getsize(_bonsai) / 2**30
    check("未知 dtype 模型 GB 兜底(文件实长)", _st["file_gb"] >= _real_gb * 0.95,
          f"file_gb={_st['file_gb']:.2f} 实长={_real_gb:.2f}")
else:
    print("  (skip) Bonsai 样例不在，未知 dtype 兜底检查跳过")

# 13) 引擎旗标语义（ik 剥除 / MTP 引擎感知 / lora 仅 vanilla / cache_ram）
ik_bin = gui.IK_ABS if os.path.exists(gui.IK_ABS) else r"D:\ik-win\bin\llama-server.exe"
cmd_ik = _rec.build_command(_st, _hw, _pl, ik_bin, 8080, "127.0.0.1",
                            params={"ngl": "999", "agent": "on", "cache_reuse": "512",
                                    "spec_type": "mtp", "lora": r"D:\models\x-lora.gguf",
                                    "cache_ram": "8192"})
s_ik = " ".join(cmd_ik)
check("ik 剥 -ngl/--agent/--cache-reuse",
      "-ngl" not in s_ik and "--agent" not in s_ik and "--cache-reuse" not in s_ik, s_ik[:120])
check("MTP 引擎感知: ik → 专有语法", "--spec-type mtp:n_max=3,p_min=0.0" in s_ik, s_ik)
check("lora 门控: ik 不下发", "--lora" not in s_ik)
cmd_v = _rec.build_command(_st, _hw, _pl, "llama-server.exe", 8080, "127.0.0.1",
                           params={"ngl": "999", "spec_type": "mtp",
                                   "lora": r"D:\models\x-lora.gguf", "cache_ram": "default"})
s_v = " ".join(cmd_v)
check("MTP 引擎感知: vanilla → draft-mtp", "--spec-type draft-mtp" in s_v, s_v)
check("lora: vanilla 下发", "--lora" in s_v)
check("cache_ram=default 不下发", "--cache-ram" not in s_v)

# 14) build_image_command（文生图/改图）
img_model = {"model": r"D:\models\image\z-image-turbo\z.gguf",
             "encoder": r"D:\models\image\common\Qwen3-4B.gguf",
             "vae": r"D:\models\image\common\ae.safetensors",
             "edit_capable": False, "loras": ""}
p_t2i = {"aspect": "1:1", "res": "1024", "cfg": "1.1", "sampler": "euler",
         "steps": "16", "seed": "1234", "format": "png",
         "prompt": "东亚女性，真实皮肤纹理", "neg": "plastic"}
ci, oi = gui.build_image_command(img_model, p_t2i, gui.IMAGE_OUT_DIR, "sd-cli.exe", offload=False)
si = " ".join(ci)
check("T2I 基础旗标齐", all(x in si for x in ("--diffusion-model", "--llm", "--vae",
                                              "--steps 16", "--cfg-scale 1.1", "-p")), si[:120])
check("非 edit 模型不传 -r/--strength", "-r " not in si and "--strength" not in si)
img_edit = dict(img_model); img_edit["edit_capable"] = True
p_i2i = dict(p_t2i); p_i2i["ref"] = r"D:\a.png"; p_i2i["strength"] = "0.5"
p_i2i["edit_capable"] = True   # 实际流程：_refresh_recommend_image 从模型条目注入到 params
ce, oe = gui.build_image_command(img_edit, p_i2i, gui.IMAGE_OUT_DIR, "sd-cli.exe", offload=True)
se = " ".join(ce)
check("I2I: edit 模型传 -r + --strength",
      re.search(r"-r D:\\a\.png", se) is not None and "--strength 0.5" in se, se)
check("offload: >5GB 自动 --offload-to-cpu", "--offload-to-cpu" in se)
p_lora = dict(p_t2i); p_lora["lora_dir"] = r"D:\models\image\loras"
p_lora["prompt"] = "<lora:x:0.8> 东亚女性"
cl, ol = gui.build_image_command(img_model, p_lora, gui.IMAGE_OUT_DIR, "sd-cli.exe", offload=False)
check("LoRA: 提示词标签 + --lora-model-dir",
      "<lora:x:0.8>" in " ".join(cl) and "--lora-model-dir" in " ".join(cl))

# 15) sd-cli 默认探测（Windows=LocModel 引擎目录；macOS=ToshLLM 自带）
check("SDCLI_DEFAULT 非空", bool(gui.SDCLI_DEFAULT), gui.SDCLI_DEFAULT)
if sys.platform == "win32":
    # 12-08 洁癖清理后 LocModel 引擎目录可能已删净 → 默认值回落 macOS 路径（Windows 上不存在）属合法态
    _lmod = os.path.join(os.environ.get("LOCALAPPDATA", ""), "LocModel", "engines", "sd")
    check("Windows sd-cli 默认路径存在（或 LocModel 未装）",
          os.path.exists(gui.SDCLI_DEFAULT) or not os.path.isdir(_lmod), gui.SDCLI_DEFAULT)

# 16) 图片页控件齐 + 升级按钮（11-23：升级行取消，「检查并升级」移入 engbar vanilla ⋯ 右边）
check("图片页控件齐", all(hasattr(app, a) for a in
      ("img_prog", "img_prog_lbl", "img_engbar", "lora_pick_dd", "img_last_lbl"))
      and {"prompt", "neg"} <= set(app.itext) and {"aspect", "res", "cfg", "steps",
       "seed", "format", "strength", "ref"} <= set(app.ipv))
check("升级按钮在engbar且无独立升级行", hasattr(app, "upg_btn")
      and app.upg_btn.master is app.engbar and not hasattr(app, "upgbar")
      and not hasattr(app, "up_ver_lbl"))
if sys.platform == "win32":
    # 11-23 主人定规：Windows 升级落盘 = D:\llama-vulkan-x64-bNNNN 版本化目录，保留最近 2 个滚动删
    vb = gui.win_vulkan_builds()
    check("Windows 版本化目录枚举", callable(getattr(gui, "win_vulkan_builds", None))
          and isinstance(vb, list) and all(isinstance(t, tuple) and len(t) == 2 for t in vb),
          [t[0] for t in vb][:3])
    check("Windows 轮次删除函数在位", callable(getattr(gui, "rotate_win_vulkan_builds", None)))

    # 17) 11-27 升级流：platform_asset win32 优先 win-vulkan（修 CPU 静默降级）
    #     + upgrade_check 进度行 / 最新资产走 vulkan（hermetic：monkeypatch _gh_get，不碰真网络）
    _rel_both = {"tag_name": "b12809", "assets": [
        {"name": "llama-b12809-bin-win-cpu-x64.zip", "browser_download_url": "https://x/cpu.zip"},
        {"name": "llama-b12809-bin-win-vulkan-x64.zip", "browser_download_url": "https://x/vulkan.zip"}]}
    _pa = gui.platform_asset(_rel_both, "win32", "x64")
    _pc = gui.platform_asset({"tag_name": "b12000", "assets": [
        {"name": "llama-b12000-bin-win-cpu-x64.zip", "browser_download_url": "https://x/cpu.zip"}]}, "win32", "x64")
    check("platform_asset win32 优先 win-vulkan（缺 vulkan 才回落 cpu）",
          bool(_pa) and _pa["asset"].endswith("win-vulkan-x64.zip") and _pa["url"] == "https://x/vulkan.zip"
          and bool(_pc) and _pc["asset"].endswith("win-cpu-x64.zip") and _pc["variant"] == "win-cpu-x64",
          f"both={_pa} | cpu-only={_pc}")
    _prog = []
    _real_gh = gui._gh_get
    gui._gh_get = lambda url, timeout=60, raw=False: (
        [_rel_both] if "/releases?per_page" in url else {"tag_name": "b12809", "assets": []})
    try:
        _info = gui.upgrade_check(progress=_prog.append)
    finally:
        gui._gh_get = _real_gh
    check("upgrade_check 进度行 + 最新资产走 win-vulkan（hermetic）",
          any("release 列表" in m for m in _prog) and _info["latest_num"] == 12809
          and _info.get("latest_url") == "https://x/vulkan.zip"
          and _info.get("latest_variant") == "win-vulkan-x64",
          f"progress={_prog} latest={_info['latest_num']} url={_info.get('latest_url')}")

    # 18) 11-30 清理旧引擎：rotate_engine_dirs vanilla/ik 各留最新 2 + 保护 config 指针与运行中引擎
    #     （hermetic：monkeypatch 目录枚举 + 拦截 shutil.rmtree，不碰真实引擎目录）
    import shutil as _sh
    _real_wvb, _real_ikb = gui.win_vulkan_builds, gui.ik_engine_builds
    _real_rmtree = _sh.rmtree
    gui.win_vulkan_builds = lambda: [(103, r"D:\llama-vulkan-x64-b103"), (102, r"D:\llama-vulkan-x64-b102"),
                                     (101, r"D:\llama-vulkan-x64-b101"), (100, r"D:\llama-vulkan-x64-b100")]
    gui.ik_engine_builds = lambda: [r"D:\ik-win\bin-d", r"D:\ik-win\bin-c", r"D:\ik-win\bin-b"]
    _rm_calls = []
    _sh.rmtree = lambda p, **kw: _rm_calls.append(p)
    try:
        _dropped1 = gui.rotate_engine_dirs(keep=2, running_bin=None, cfg={
            "vanilla_bin": r"D:\llama-vulkan-x64-b100\llama-server.exe",
            "ik_bin": r"D:\ik-win\bin-b\llama-server.exe"})
        # vanilla：留最新 2（b103/b102），b101 删；b100 被 config 指针保护保留。ik：bin-b 被保护 → 无删
        _rm_calls.clear()
        _dropped2 = gui.rotate_engine_dirs(keep=2, running_bin=r"D:\llama-vulkan-x64-b101\llama-server.exe", cfg={
            "vanilla_bin": r"D:\llama-vulkan-x64-b103\llama-server.exe",
            "ik_bin": r"D:\ik-win\bin-d\llama-server.exe"})
        # vanilla：运行引擎在 b101 → 保护，b100 删；ik：config 指 bin-d，bin-b 成第三旧 → 删
    finally:
        gui.win_vulkan_builds, gui.ik_engine_builds = _real_wvb, _real_ikb
        _sh.rmtree = _real_rmtree
    check("清理旧引擎 rotate_engine_dirs（各留最新 2 + 保护 config 指针/运行中引擎，hermetic）",
          _dropped1 == [("vanilla", r"D:\llama-vulkan-x64-b101")]
          and _dropped2 == [("vanilla", r"D:\llama-vulkan-x64-b100"), ("ik", r"D:\ik-win\bin-b")],
          f"dropped1={_dropped1} dropped2={_dropped2} rmtree_calls={_rm_calls}")

    # 19) 12-01 主人令：日志标题右侧显示当前运行/加载引擎实际在用的模型（-m 参数，
    #     非树选中/鼠标悬停）：label 挂在日志头行，_spawn 时写、进程退出时清（hermetic 只测写/清逻辑）
    _lbl = getattr(app, "running_model_lbl", None)
    _ok1 = _lbl is not None and _lbl.cget("text") == ""
    gui.App._set_running_model_label(app, ["llama-server.exe", "--port", "8080",
                                           "-m", r"D:\models\Gemma4-26B-A4B-Uncensored-HauhauCS-Balanced-Q4_K_M.gguf"])
    _m1 = _lbl.cget("text") if _lbl else "?"
    gui.App._set_running_model_label(app, ["llama-server.exe", "--port", "8080"])   # 无 -m → 空
    _m2 = _lbl.cget("text") if _lbl else "?"
    gui.App._set_running_model_label(app, [])                                        # 退出 → 清
    _m3 = _lbl.cget("text") if _lbl else "?"
    _col = _lbl.cget("fg") if _lbl else "?"
    check("12-01 日志标题右侧在用模型（-m 参数写/清 + 蓝字）",
          _ok1 and _m1 == "Gemma4-26B-A4B-Uncensored-HauhauCS-Balanced-Q4_K_M" and _m2 == "" and _m3 == ""
          and _col == "#1d4ed8",
          f"init_empty={_ok1} with_m={_m1!r} no_m={_m2!r} cleared={_m3!r} fg={_col}")

# 20) 12-03 Mac 规划器同步（agent-vault 台账）：MTP 显存头闸 / KV-FA 告警 /
#     Plan-vs-Actual / ubatch 分档 / k8v16 / spec auto / 预填策略 / 右键菜单 / spec_type 迁移
_hw16 = _rec.Hardware(ram_gb=32, physical_cores=8, logical_cores=16, cpu_brand="x",
                      gpus=[{"name": "6800XT", "vram_gb": 16.0, "integrated": False, "usable_compute": True}],
                      ram_bw_gbps=50, metal_compute=False, vulkan_compute=True)
_st_mtp = dict(_st)
_st_mtp.update({"name": "gemma4-26b-mtp", "file_gb": 15.5, "expert_gb": 10.0,
                "mtp_layers": 1, "total_b": 26, "active_b": 4})
_st_mtp_s = dict(_st_mtp)
_st_mtp_s.update({"name": "small-mtp", "file_gb": 6.0, "expert_gb": 3.0,
                  "total_b": 6, "active_b": 1})
_pl16s = _rec.recommend(_st_mtp_s, _hw16, ctx=16384, kv_type="q8_0")
_r_auto = _rec.resolve_spec(_st_mtp_s, _hw16, _pl16s, {"spec_type": "auto"}, "llama-server.exe")
check("MTP头闸 auto+显存宽裕 → draft-mtp(n-max 6)",
      _r_auto["value"] == "draft-mtp" and _r_auto["nmax_preset"] == "6" and not _r_auto["forced"],
      f"val={_r_auto['value']} nmax={_r_auto['nmax_preset']} line={_r_auto['line']}")
_pl8 = _rec.recommend(_st_mtp, _hw, ctx=32768, kv_type="q8_0")
_r_dn = _rec.resolve_spec(_st_mtp, _hw, _pl8, {"spec_type": "auto"}, "llama-server.exe")
check("MTP头闸 auto+显存不足 → 降级 off（downgraded）",
      _r_dn["value"] == "off" and _r_dn["downgraded"],
      f"val={_r_dn['value']} downgraded={_r_dn['downgraded']} line={_r_dn['line']}")
_r_fx = _rec.resolve_spec(_st_mtp, _hw, _pl8, {"spec_type": "mtp"}, "llama-server.exe")
check("MTP头闸 显式 mtp+显存不足 → 保留但 forced（⚠ 行）",
      _r_fx["value"] == "draft-mtp" and _r_fx["forced"] and _r_fx["line"].startswith("⚠"),
      f"val={_r_fx['value']} forced={_r_fx['forced']}")
_r_cpu = _rec.resolve_spec(_st_mtp, _hw, _pl8, {"spec_type": "mtp"}, r"D:\ik-win\bin\llama-server.exe")
check("MTP ik(CPU) 无显存上限恒放行 + n-max 3 预设",
      _r_cpu["value"] == "mtp:n_max=3,p_min=0.0" and _r_cpu["headroom"]["ok"],
      f"val={_r_cpu['value']}")
# "auto" 永不原样下发（build_command 解析 + FLAG_MAP 守卫双保险）
_c_auto = " ".join(_rec.build_command(_st_mtp_s, _hw16, _pl16s, "llama-server.exe", 8080, "127.0.0.1",
                                      params={"spec_type": "auto"}))
check("spec auto 解析后下发（无字面 auto）",
      "--spec-type draft-mtp" in _c_auto and "--spec-draft-n-max 6" in _c_auto
      and "auto" not in _c_auto, _c_auto[:160])

# 20b) KV/FA 耦合告警
check("KV量化+FA off → CPU attention 告警",
      "CPU attention" in _rec.kv_fa_warning("q8_0", "f16", "off"))
check("KV量化+FA on → 无告警", _rec.kv_fa_warning("q8_0", "f16", "on") == "")

# 20c) Plan-vs-Actual（offloaded N/M + n_ctx_seq 解析与 diff）
_act = _rec.parse_server_actuals("offloaded 245/260 tensors to GPU")
_act2 = _rec.parse_server_actuals("ctx: n_ctx_seq = 32768")
_all = dict(_act); _all.update(_act2)
_diff = _rec.plan_actual_diff({"n_gpu_layers": -1, "ctx": 65536}, _all)
check("Plan-vs-Actual diff 命中（offload 缺层 + ctx 被砍）",
      "245/260" in _diff and "KV 被砍" in _diff and "32768" in _diff, _diff)
check("Plan-vs-Actual 无差异 → 空",
      _rec.plan_actual_diff({"n_gpu_layers": -1, "ctx": 32768},
                            _rec.parse_server_actuals("offloaded 260/260 tensors to GPU")) == "")
# 20c-1) b13005+ 新日志格式：offload 行不再打印，ctx 行改 n_ctx_slot
_act3 = _rec.parse_server_actuals("load_model: initializing, n_slots = 4, n_ctx_slot = 8192, kv_unified = 'true'")
check("PVA b13005 n_ctx_slot 格式（ctx 仍可解析、offload 缺省）",
      _act3.get("ctx_seq") == 8192 and "off_n" not in _act3, str(_act3))
check("PVA b13005 ctx 被砍 diff",
      "KV 被砍" in _rec.plan_actual_diff({"ctx": 65536}, _act3))

# 20d) ubatch 分档（oom→512；40B+ →1024；其余→2048）
check("ubatch 分档（oom 512 / 40T 1024 / 35B 2048）",
      _rec.pick_ub(_st_mtp, "good", True) == "512"
      and _rec.pick_ub({"total_b": 40}, "good", False) == "1024"
      and _rec.pick_ub(_st_mtp, "good", False) == "2048")
# k8v16 档：显存宽裕（无 OOM 且 ideal/good）→ kv_v_reco=f16；OOM → 无 reco（q8_0/q8_0）
_small = dict(_st_mtp); _small.update({"total_b": 4, "file_gb": 3.0, "expert_gb": 0.0,
                                       "is_moe": False, "kv_bpt": 8.0, "mtp_layers": 0})
_pl_s = _rec.recommend(_small, _hw16, ctx=32768, kv_type="q8_0")
check("k8v16：宽裕时建议 V=f16", _pl_s.get("kv_v_reco") == "f16",
      f"reco={_pl_s.get('kv_v_reco')} level={_pl_s.get('level')} oom={_pl_s.get('oom_risk')}")
_pl_b = _rec.recommend(_st, _hw, ctx=32768, kv_type="q8_0")
check("k8v16：OOM 模型无 V=f16 建议", not _pl_b.get("kv_v_reco"),
      f"reco={_pl_b.get('kv_v_reco')} oom={_pl_b.get('oom_risk')}")

# 20e) 预填注入策略：不自动注入 cpu_moe/moe_cache_mib；③ 区（ZONE3_KEYS）不被预填触碰
_pre_moe = _rec.prefill(_st, _hw16)
check("预填不注入 cpu_moe/moe_cache_mib（11-13 定规）",
      "cpu_moe" not in _pre_moe and "moe_cache_mib" not in _pre_moe, str(_pre_moe))
check("ZONE3_KEYS 恰好 14 键（12-13 加 drafting）", len(gui.ZONE3_KEYS) == 14 and gui.ZONE3_KEYS <= set(app.pv))
# GUI 层：③ 区用户显式值跨模型保留（_apply_prefill 不复位 ③、不覆盖 ①② 用户值）
app._apply_prefill()   # 先正常预填一遍
app.pv["temp"].set("0.3")                    # ③ 区用户显式值
app.pv["ctx"].set("32768")                   # ② 区用户显式值
app._apply_prefill()
check("预填策略：③ 区不复位 + ①② 用户值优先",
      app.pv["temp"].get() == "0.3" and app.pv["ctx"].get() == "32768")

# 20f) spec_type 面板默认 auto + 右键菜单挂位 + 旧状态 off/default → auto 迁移
check("spec_type 面板默认 auto", app.param_defaults.get("spec_type") == "auto",
      app.param_defaults.get("spec_type"))
check("右键菜单已挂（Combobox + 自定义框）",
      getattr(app.widgets.get("ngl"), "_ctx_menu_built", False)
      and getattr(app.ovr, "_ctx_menu_built", False))
_key = app.tree.item(app.tree.get_children()[0], "values")[-1]
_sd = json.load(open(gui.STATE_FILE, encoding="utf-8"))
_old = _sd.get(_key)
_sd[_key] = {"params": {"spec_type": "off"}, "engine": "vanilla", "port": "8080", "host": "127.0.0.1"}
json.dump(_sd, open(gui.STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
try:
    app.tree.selection_set(app.tree.get_children()[0]); app.tree.focus(app.tree.get_children()[0])
    app._on_select(); pump(0.6)
    _migrated = app.pv["spec_type"].get()
finally:
    if _old:
        _sd[_key] = _old
    else:
        _sd.pop(_key, None)
    json.dump(_sd, open(gui.STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
check("spec_type 旧状态 off → auto 迁移", _migrated == "auto", _migrated)

# ===== 21) 12-04 主人令：输入框全右键菜单 / 规划器提示框滚动条 / 模型库最底行可触达 =====
# 21a) 右键菜单覆盖全部输入控件（引擎条 / 目录 / 预设 / 图片页 / 端口 / 自定义框）
# 12-08 后 Windows 无 ik 行（ik_entry=None）、macOS 无 strata 行（strata_entry=None）→ 过滤 None；
# 12-08 新增 strata 服务目录框 + Strata 模型库框，一并纳入覆盖检查
_ctx_w = [w for w in [app.vanilla_entry, app.ik_entry, getattr(app, "strata_entry", None),
                       app.dir_entry, getattr(app, "strata_dir_entry", None), app.preset_combo,
                       app.img_engine_entry, app.img_reserve_entry, app.img_out_entry,
                       app.lora_pick_dd, app.port_sb, app.host_cb, app.ovr] if w is not None]
check("右键菜单覆盖全部输入框", all(getattr(w, "_ctx_menu_built", False) for w in _ctx_w))
# 21b) 规划器提示框 = 可滚动 Text（12-04 由 Label 换 Text+滚动条；shim 保持 config 调用面）
check("规划器提示框为 Text+滚动条",
      isinstance(app.info_txt, tk.Text) and bool(app.info_txt.cget("yscrollcommand")))
app.info.config(text="line1\nline2\nline3", fg="#123456")
check("提示框 shim config(text/fg) 生效",
      app.info_txt.get("1.0", "end").strip() == "line1\nline2\nline3"
      and app.info_txt.cget("foreground") in ("#123456", "123456"))
# 21c) 模型库行数自适应：11 个模型 → 11 行（最底行不再藏出框外）；20 → 封顶 16
app.tree.delete(*app.tree.get_children())
for i in range(11):
    app.tree.insert("", "end", values=(f"M{i}",))
app._fit_tree_height()
check("模型库自适应 11 模型→11 行", app.tree._visible_rows == 11,
      str(app.tree._visible_rows))
for i in range(11, 20):
    app.tree.insert("", "end", values=(f"X{i}",))
app._fit_tree_height()
check("模型库自适应封顶 16 行", app.tree._visible_rows == 16, str(app.tree._visible_rows))
# 21d) 滚轮滚动悬停门（Enter 绑 bind_all / Leave 解绑；直调 handler，不走合成事件）
check("模型库滚轮绑定在位", bool(app.tree.bind("<Enter>")) and bool(app.tree.bind("<Leave>")))
app._tree_wheel_enter(None)
_wl_bound = bool(app.root.tk.call("bind", "all", "<MouseWheel>"))
app._tree_wheel_leave(None)
_wl_unbound = not app.root.tk.call("bind", "all", "<MouseWheel>")
check("滚轮悬停门（Enter 绑 / Leave 解绑）", _wl_bound and _wl_unbound,
      f"bound={_wl_bound} unbound={_wl_unbound}")

# ===== 22) 12-04 A/B 回喂（Qwen4-35B-A3B/6800XT 实测 → 规划器 3 处增强）=====
# 22a) MTP auto + MoE 专家在 CPU（headroom 宽裕）→ off（起草链 CPU-bound，实测 n3≈无收益/n6 -27%）
_pl_moeok = {"mode": "moe_split", "vram_budget_gb": 16.0, "vram_need_gb": 6.0,
             "kv_gb": 1.0, "cpu_experts_gb": 5.0, "gpu_experts_gb": 0.0}
_r_moe_auto = _rec.resolve_spec(_st_mtp, _hw16, _pl_moeok, {"spec_type": "auto"}, "llama-server.exe")
check("MTP auto + MoE-CPU → off（CPU-bound 起草链）",
      _r_moe_auto["value"] == "off" and "CPU-bound" in _r_moe_auto["line"],
      f"val={_r_moe_auto['value']} line={_r_moe_auto['line'][:60]}")
# 22b) 显式 draft-mtp + MoE-CPU → 保留但追加实测告警行
_r_moe_exp = _rec.resolve_spec(_st_mtp, _hw, _pl8, {"spec_type": "draft-mtp"}, "llama-server.exe")
check("MTP 显式 + MoE-CPU → 追加 -27% 告警",
      _r_moe_exp["value"] == "draft-mtp" and "-27%" in _r_moe_exp["line"],
      _r_moe_exp["line"][:100])
# 22c) moe-cache 命中率提示（moe_split 且 VRAM 有少量余量：free > 0.05g）
_st3 = dict(_st); _st3.update({"name": "m3", "total_b": 25, "active_b": 3.5, "layers": 30,
                               "file_gb": 26.0, "expert_gb": 24.0, "mtp_layers": 0})
_pl_c = _rec.recommend(_st3, _hw16, ctx=32768, kv_type="q8_0")
_hit_txt = " | ".join(_pl_c.get("hints") or [])
check("moe-cache 命中率提示在 hint",
      _pl_c.get("cpu_experts_gb", 0) > 0 and "命中率" in _hit_txt and "moe-cache-mib" in _hit_txt,
      f"cpu_exp={_pl_c.get('cpu_experts_gb')} hints={_hit_txt[:140]}")

# 回归: ctx 下拉含 256K/512K 两档（12-08 主人令：参数区加 262144/524288）
_w_ctx = app.widgets["ctx"]
_m = _w_ctx["menu"]
_ctx_labels = []
for _i in range(_m.index("end") + 1):
    try:
        _e = _m.entryconfig(_i)
        _ctx_labels.append(str(_e.get("label", _e.get("value", "")) if isinstance(_e, dict) else _e))
    except Exception:
        pass
check("ctx 下拉含 256K/512K（262144/524288）",
      any("262144" in x for x in _ctx_labels) and any("524288" in x for x in _ctx_labels),
      f"menu={_ctx_labels}")

# 回归: 视觉塔可操作 + 基座/参数区对齐（12-10 主人令：视觉塔要用户可操作，不写死；
# 基座数据与参数区 flag 必须对齐）。用临时基座验证 generate_strata_config + prefill。
import os as _os, json as _json, tempfile as _tfp
_vision_base = {
    "args": ["--pack", "p", "--kv", "int8", "--vision", "cpu", "--spec", "2",
             "--max-context", "131072"],
    "effort": "low",
    "thinking": "on",
    "vision": {"exe": "strata-vision.exe", "mmproj": "/x/mmproj-BF16.gguf", "gpu": False},
}
_vdir = _tfp.mkdtemp()
_vbase = _os.path.join(_vdir, "base.json")
_json.dump(_vision_base, open(_vbase, "w", encoding="utf-8"))

# off → 移除 --vision + vision 段
_voff, _c1, _d1 = _rec.generate_strata_config(_vbase, {"mmproj": "off"}, _vdir)
_vcfg = _json.load(open(_voff, encoding="utf-8")) if _os.path.exists(_voff) else {}
_args = _vcfg.get("args", [])
check("视觉塔 off → 移除 --vision + vision 段",
      _c1 and "--vision" not in _args and "vision" not in _vcfg, f"args={_args} diff={_d1}")

# 选具体 mmproj → --vision cpu + vision.mmproj 指向它（对齐）
_vf = _os.path.join(_vdir, "other.gguf"); open(_vf, "w").close()
_vf2, _c2, _d2 = _rec.generate_strata_config(_vbase, {"mmproj": _vf}, _vdir)
_vcfg2 = _json.load(open(_vf2, encoding="utf-8")) if _os.path.exists(_vf2) else {}
check("视觉塔选文件 → --vision cpu + vision.mmproj 对齐",
      _c2 and _vcfg2.get("vision", {}).get("mmproj") == _vf
      and _vcfg2.get("vision", {}).get("gpu") is False,
      f"vision={_vcfg2.get('vision')} diff={_d2}")

# default（未动）→ 保持基座（changed=False，直接回基座路径，不写文件）
_vd, _c3, _d3 = _rec.generate_strata_config(_vbase, {}, _vdir)
check("视觉塔 default → 保持基座不改动", not _c3 and _vd == _vbase, f"changed={_c3} path={_vd}")

# prefill 对齐：基座带 --vision + vision.mmproj → 面板预填该 mmproj（显示"开"）
_pp = _rec.strata_panel_prefill(_vbase)
check("strata 预填视觉塔对齐基座（mmproj 显示名 + device cpu）",
      _pp.get("mmproj") == "mmproj-BF16.gguf" and _pp.get("mmproj_device") == "cpu",
      f"prefill={_pp}")

# prefill 对齐：基座 effort low / thinking on → ③区 reasoning_effort low / reasoning on
check("strata 预填 effort/thinking 对齐基座（reasoning_effort=low, reasoning=on）",
      _pp.get("reasoning_effort") == "low" and _pp.get("reasoning") == "on",
      f"prefill={_pp}")

# 回写：面板改 reasoning_effort/high + reasoning/off → 生成件 effort/high + thinking/off
_vrt, _crt, _drt = _rec.generate_strata_config(_vbase, {"reasoning_effort": "high", "reasoning": "off"}, _vdir)
_vcfg_rt = _json.load(open(_vrt, encoding="utf-8")) if _os.path.exists(_vrt) else {}
check("面板改 reasoning_effort/high + reasoning/off → 基座 effort/high + thinking/off",
      _crt and _vcfg_rt.get("effort") == "high" and _vcfg_rt.get("thinking") == "off",
      f"effort={_vcfg_rt.get('effort')} thinking={_vcfg_rt.get('thinking')} diff={_drt}")

# 12-10 思考预算旋钮：inking_budget → inkling_thinking_budget（serve 0.1.77 键，0=关思考）
_vib, _cib, _dib = _rec.generate_strata_config(_vbase, {"inking_budget": "512"}, _vdir)
_vcfg_ib = _json.load(open(_vib, encoding="utf-8")) if _os.path.exists(_vib) else {}
check("inking_budget=512 → inkling_thinking_budget=512",
      _cib and _vcfg_ib.get("inkling_thinking_budget") == 512, f"v={_vcfg_ib.get('inkling_thinking_budget')} diff={_dib}")
_vib0, _cib0, _dib0 = _rec.generate_strata_config(_vbase, {"inking_budget": "0"}, _vdir)
_vcfg_ib0 = _json.load(open(_vib0, encoding="utf-8")) if _os.path.exists(_vib0) else {}
check("inking_budget=0 → inkling_thinking_budget=0（关思考，零尾部）",
      _cib0 and _vcfg_ib0.get("inkling_thinking_budget") == 0, f"v={_vcfg_ib0.get('inkling_thinking_budget')} diff={_dib0}")
_vibd, _cibd, _dibd = _rec.generate_strata_config(_vbase, {"inking_budget": "default"}, _vdir)
check("inking_budget=default → 跟随基座不改（changed=False 回基座）",
      not _cibd and _vibd == _vbase, f"changed={_cibd} path={_vibd}")

# 12-13 DFlash2 布线：drafting 面板键 → control 键 drafting（strata_control/drafting.py：off|auto|mtp|dflash2）
_vdr, _cdr, _ddr = _rec.generate_strata_config(_vbase, {"drafting": "dflash2"}, _vdir)
_vcfg_dr = _json.load(open(_vdr, encoding="utf-8")) if _os.path.exists(_vdr) else {}
check("drafting=dflash2 → control 键 drafting=dflash2（control 自动获取/转换 dflash2 pack）",
      _cdr and _vcfg_dr.get("drafting") == "dflash2", f"v={_vcfg_dr.get('drafting')} diff={_ddr}")
_vdra, _cdra, _ddra = _rec.generate_strata_config(_vbase, {"drafting": "auto"}, _vdir)
_vcfg_dra = _json.load(open(_vdra, encoding="utf-8")) if _os.path.exists(_vdra) else {}
check("drafting=auto → control 键 drafting=auto（有 dflash2 包优先、MTP 兜底）",
      _cdra and _vcfg_dra.get("drafting") == "auto", f"v={_vcfg_dra.get('drafting')} diff={_ddra}")
_vdrd, _cdrd, _ddrd = _rec.generate_strata_config(_vbase, {"drafting": "default"}, _vdir)
check("drafting=default → 跟随 profile 原值不改（changed=False 回基座）",
      not _cdrd and _vdrd == _vbase, f"changed={_cdrd} path={_vdrd}")

# 12-14 主人令：参数 ① 区 ple 下拉（strata PLE 表 --ple-gguf → user_args；多模型变体共享 20G+ 0002 分片）
_pleA = r"D:\Strata-models\sc117-qwen4-35b-a3b\Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-abliterated-00002-of-00002.gguf"
_vp1, _cp1, _dp1 = _rec.generate_strata_config(_vbase, {"ple": _pleA}, _vdir)
_vcfg_p1 = _json.load(open(_vp1, encoding="utf-8")) if _os.path.exists(_vp1) else {}
_uap1 = _vcfg_p1.get("user_args", [])
check("ple=<00002 分片> → user_args 末两元素 [--ple-gguf, 路径]（control 每次启动 merge 压过生成 args）",
      _cp1 and _uap1[-2:] == ["--ple-gguf", _pleA] and _uap1.count("--ple-gguf") == 1,
      f"ua={_uap1} diff={_dp1}")
_pleB = r"D:\models\Qwen4-35B-A3B-Q5_K_M-ple.gguf"
_vp2, _cp2, _dp2 = _rec.generate_strata_config(_vp1, {"ple": _pleB}, _vdir)
_vcfg_p2 = _json.load(open(_vp2, encoding="utf-8")) if _os.path.exists(_vp2) else {}
_uap2 = _vcfg_p2.get("user_args", [])
check("ple 改选 → 旧 --ple-gguf 被替换（仅存 1 对）",
      _cp2 and _uap2.count("--ple-gguf") == 1 and _uap2[-2:] == ["--ple-gguf", _pleB],
      f"ua={_uap2}")
_vp3, _cp3, _dp3 = _rec.generate_strata_config(_vbase, {"ple": "default"}, _vdir)
check("ple=default → 不动 profile 原值（changed=False 回基座，不写 user_args）",
      not _cp3 and _vp3 == _vbase, f"changed={_cp3} path={_vp3}")
_pvan = _tfp.mkdtemp(prefix="ple_v_")
_psx = _os.path.join(_pvan, "Model-Q5-ple.gguf")
open(_psx, "wb").write(b"\x00" * 16)
_psdir = _tfp.mkdtemp(prefix="ple_s_")
_fam = _os.path.join(_psdir, "sc117-qwen4-35b-a3b")
_os.makedirs(_fam)
for _fn in ("trunk40-x.gguf", "Model-Q4_K_M-00001-of-00002.gguf", "Model-Q4_K_M-00002-of-00002.gguf"):
    open(_os.path.join(_fam, _fn), "wb").write(b"\x00" * 16)
_pc, _pd, _pm = gui._build_ple_cands(_pvan, _psdir)
check("_build_ple_cands：ple/ngram 子串 + 非首分片命中、trunk/00001 不进候选；display[0]=default",
      [os.path.basename(c) for c in _pc] == ["Model-Q5-ple.gguf", "Model-Q4_K_M-00002-of-00002.gguf"]
      and _pd[0] == "default" and _pm["default"] == "" and _pm[_pd[1]] == _psx,
      f"c={_pc} d={_pd}")

# 12-11 strata 库扫描：仓库原生分片命名（-00001=主，-00002+=PLE 附属）+ ngram 不进库
_slib = _tfp.mkdtemp(prefix="strata_lib_")
def _mk(rel):
    p = _os.path.join(_slib, rel)
    _os.makedirs(_os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(b"\x00" * 32)
_mk("AtomicChat-qwen4-35b-a3b/Model-Q4_K_M-00001-of-00002.gguf")
_mk("AtomicChat-qwen4-35b-a3b/Model-Q8_0-00002-of-00002.gguf")
_mk("AtomicChat-qwen4-35b-a3b/mmproj-x.gguf")
_mk("GSQ-RCO-qwen4-35b-a3b/trunk40-x.gguf")
_mk("GSQ-RCO-qwen4-35b-a3b/Qwen4-ngram-Q8_0.gguf")
_mk("sc117-qwen4-35b-a3b/Model-abliterated-00001-of-00002.gguf")
_mk("sc117-qwen4-35b-a3b/Model-abliterated-00002-of-00002.gguf")
_mk("sc117-qwen4-35b-a3b/x.rco-allocation.txt")
_old_smd = gui.STRATA_MODELS_DIR
gui.STRATA_MODELS_DIR = _slib
try:
    _sm = gui.scan_strata_models()
finally:
    gui.STRATA_MODELS_DIR = _old_smd
_sm_names = sorted(st["name"] for st in _sm)
check("strata 库扫描：3 组主模型齐（trunk / 00001 分片）",
      "trunk40-x.gguf" in _sm_names
      and "Model-Q4_K_M-00001-of-00002.gguf" in _sm_names
      and "Model-abliterated-00001-of-00002.gguf" in _sm_names, str(_sm_names))
check("strata 库扫描：00002 PLE 分片 / ngram 表 / mmproj / .txt 不进主模型列表",
      len(_sm_names) == 3, str(_sm_names))
# vanilla SKIP 含 ngram（PLE 表不当模型）
_vlib2 = _tfp.mkdtemp(prefix="vlib_")
open(_os.path.join(_vlib2, "real-model.gguf"), "wb").write(b"\x00" * 32)
open(_os.path.join(_vlib2, "Qwen4-ngram-Q8_0.gguf"), "wb").write(b"\x00" * 32)
_vn = [st["path"] for st in gui.scan_models(_vlib2)]
check("vanilla 扫描：ngram/PLE 表不进模型库（SKIP 含 ngram）",
      len(_vn) == 1 and "real-model.gguf" in _vn[0], str(_vn))

ROOT.destroy()
print()
if FAILS:
    print(f"结果: {len(FAILS)} 项 FAIL → {FAILS}（不许出货）")
    sys.exit(1)
print("结果: 全 PASS ✅ 可以打包")
