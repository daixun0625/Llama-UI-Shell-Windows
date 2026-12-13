# llama-shell Windows v0.2 · 最终形态文档（2026-11-23）

> 基线：macOS `Llama-UI-Shell` v0.2（SHA `31c2640`）→ Windows 双引擎移植（vanilla + ik，tosh 隐藏）。
> 出货物：`D:\llama-shell-work\src\dist\llama-shell\llama-shell.exe`（PyInstaller onedir，onedir 布局含 `_internal\`）。
> 桌面快捷方式 `C:\Users\dx\Desktop\llama-shell.exe.lnk` 指向该路径（无需改）。
> 0.1 历史形态见 git（`Llama-UI-Shell-Windows` 仓库 bc15dfb），本文只记 0.2 现状。

## 1. 引擎与二进制（双引擎）

| 引擎 | 二进制 | 说明 |
|---|---|---|
| vanilla | `D:/llama-vulkan-x64-b12651/llama-server.exe`（**b12651 Vulkan**，11-23 升级；b12650 留作回退；`D:/llama-vulkan-x64`（b12374）不动） | GPU 主力；`-ngl`/`--agent`/`--cache-reuse`/LoRA 全支持。**升级规矩（主人 11-23 定规）：「检查并升级」落盘 = 版本化目录 `D:\llama-vulkan-x64-bXXXX`（取消 BASE/bin/.dl）+ 保留最近 2 个版本目录滚动删 + 两份 config `vanilla_bin` 指向新目录再出货** |
| ik | `D:/ik-win/bin-d79124f/llama-server.exe`（ikawrakow CPU AVX2 自编译，d79124f；旧 c9643ae 在 `bin/`、1180df7 在 `bin-1180df7` 可回滚） | 纯 CPU；`build_command` 自动剔 `-ngl`/`--agent`/`--cache-reuse`，MTP 映射为 ik 原生语法 `mtp:n_max=1,p_min=0.0`；bench E4B ≈11.0 t/s（8 线程，d79124f 实测；Inkling pp55.9/tg10.7） |
| tosh | （隐藏，Windows 无此引擎） | `pick_engine` 强制集 = {vanilla, ik}；UI 无 tosh 单选 |

- `D:\ik` 是 mac Mach-O 产物（.dylib），Windows 不可用；Windows 版在 `D:\ik-win\`（CMake+MSVC 源码构建）。
- 文生图引擎（T2I/I2I 页）：`C:\Users\dx\AppData\Local\LocModel\engines\sd\master-1106-532d2c1-vulkan\sd-cli.exe`（LocModel 自带，flag 全支持：`-m -e -r --strength -v --offload` 等）。
- 模型目录：文字 `D:/models`（含 mmproj/*.gguf），图片 `D:/models/image`（子目录=模型、`common\`=编码器/VAE 池、`loras\`=LoRA；与 mac `scan_image_models` 布局同构）。

## 2. 配置文件（11-30 起：出货 exe → `%LOCALAPPDATA%\LlamaShell\llama-shell-config.json`；dev 仍在 src/ 目录）

```json
{"models_dir": "D:/models",
 "vanilla_bin": "D:/llama-vulkan-x64-b12651/llama-server.exe",
 "ik_bin": "D:/ik-win/bin-d79124f/llama-server.exe",
 "image_bin": "C:/Users/dx/AppData/Local/LocModel/engines/sd/master-1106-532d2c1-vulkan/sd-cli.exe",
 "vram_override_gb": 8,
 "gpu_cache": {...}}
```

- 启动时 30 天 GPU 探测缓存写回 `gpu_cache`（本机 dxdiag 常取不到 6600 XT → WMI 兜底，`src=wmi` 正常）。
- 旧 0.1 `custom_srv` 键自动迁移为 `vanilla_bin`。

## 3. 出货门禁（必须全过再打包）

```
venv python src\test_regression.py     # 71 项全 PASS（条数随功能增长，勿钉死）
venv python src\_e2e_text.py           # GUI 驱动真实 ik 引擎对话+干净停止（11.9 t/s）
venv python src\_e2e_img.py            # GUI 驱动 LocModel sd-cli 真实出图（z-image-turbo）
关闭正在运行的 llama-shell（或 taskkill /F /IM llama-shell.exe，锁 _internal\*.dll）
venv python src\rebuild_shell.py       # 备份 dist 用户 json → pyinstaller onedir → 恢复 → md5 校验
# 用户数据已在 %LOCALAPPDATA%\LlamaShell（11-30 7cae8f0）：不再需要把 config 重注入 dist；
# 出货前只核对 LOCALAPPDATA\LlamaShell\llama-shell-config.json 的 vanilla_bin/ik_bin 指向当前引擎目录
启动冒烟 45s：无 Traceback + gpu_cache 已写回（写进 LOCALAPPDATA 的 config）
```

回归 40 项 = 0.1 历史 1–10（按钮绑定/日志滚动/停止语义/引号/双轨不变量等）+ 0.2 新增（36 参数面板、FREE_EDIT_KEYS、MTP/LoRA 候选、build_image_command、sd-cli 检测、引擎旗标语义、图片页控件、moe-cache-mib、I2I `-r/--strength`、Windows 引擎单选恰为 ik/vanilla）。

## 4. Windows 适配层要点（相对 mac 0.2 基线）

1. **双轨命令串**：`_shell_str` 生成显示串（Windows 双引号，可复制进 cmd）；`_spawn`/`_run_image` 用 **posix `shlex.split`** 解析回不带引号的原始 token 给 Popen。
   - 引号规则（`_shell_str`）：`.gguf`、含空格/`"`/**反斜杠**（Windows 路径！）/非 ASCII 的 token 必引；引号内 `"` 转义为 `\"`。
   - **反斜杠必须引**：posix shlex 引号外反斜杠是转义符（会吃掉路径字符），引号内是字面量。
   - 不变量（回归 #6b）：`shlex.split(_shell_str(tokens)) == tokens`。
   - 历史坑：曾用 `shlex.split(posix=False)` 非 POSIX 解析 → 外层引号没剥掉 → llama-server 收到带引号文件名（`Invalid argument`）。
2. **Popen**：`CREATE_NO_WINDOW`(0x08000000) + `cwd=二进制目录`（DLL 同目录）+ `encoding=utf-8, errors=replace`（日志读线程）。
3. **停止**：`taskkill /F /T`（进程树）；`kill_port` 用 `netstat -ano` 找 PID（`encoding=utf-8` 防 GBK 头解码崩）+ taskkill，psutil 兜底。
4. **GPU 监控**：`_gpu_sampler` 后台线程（PowerShell Get-Counter AMD / nvidia-smi），主线程 `_update_hwload` 只读缓存 `_gpu_last`（<100ms 门禁）。
5. **`_health_poll` 后台线程不读 Tk 变量**：`_spawn` 时主线程缓存 port/host。
6. **DPI**：`main()` 里 `SetProcessDpiAwareness(2)`（PMDv2，失败退 `SetProcessDPIAware`）。
   - **高 DPI 布局缩放（11-23 新坑）**：本机 5120×2160 @175%。固定像素布局（树列宽/左栏宽）不随 DPI 缩 → 文字截断"重叠"。解法：`self._dsc = winfo_fpixels("1i")/96`（纯 Tk，**不要**用 user32 `GetDeviceCaps`/shcore `GetDpiForWindow`——本机 Win11 26300 build 已裁掉这些旧导出，ctypes 解析不到），树列宽/左栏宽全部 ×`_dsc`。
7. **`_make_thumb`**：PIL → tk.PhotoImage(png/gif) → 占位图 三级回退（venv Pillow 缺 _imaging，不可靠，勿把 PIL 当硬依赖）。

## 5. 布局（11-23 主人定规：列表/日志加宽）

- 左栏（模型库+日志框）= **686×`_dsc`**（v4：760 基础上主人令收窄 10 字符≈74px）；树列（v6 主人令调宽）：模型名 **360**(stretch 吃满余量) / B 44 / 类型 **148** / GB 48 / 层 48（均 ×`_dsc`，min 40；基宽 360+148 下 stretch 生效，总宽不超树宽 1173，layer 右缘贴边不溢出）。
- **列表控件 = TreeList（v5，根治"文字堆叠/无法辨认"）**：本构建 vista 主题下 `ttk.Treeview` 行距**硬编码 ~20px**（168dpi 实测），而 9pt 中字行距 28px → 行距 < 字行距，相邻行文字粘连 8px。关键坑：**`ttk.Style().configure("Treeview", font/padding=…)` 在此构建全部静默失效**（lookup 恒 `''`，行距不变）——v4 的 padding"+27% 行高"实为 0 效果（主人 4 次反馈"没改过"的根因）。解法：`src\treelist.py`（Canvas 自绘、Treeview API 兼容的列表），行高 = 字行距×1.35（168dpi 实测 37px vs 字 28px → 留白 10px）；**仅 Windows 启用**（`gui.py` 构造行 `TreeList if IS_WIN else ttk.Treeview`，Mac 行距正常保持真 Treeview）。PyInstaller spec datas 需显式加 `('treelist.py','.')`（`_internal\` 下，bootstrap 双 sys.path 命中）。
- **防残影重绘**：窗口 `<Configure>` 防抖 300ms 全量重绘树（PMDv2 缩放/移屏旧文字残影，delete+原 iid 重插，选中态保留）。
- **v6 按钮同色（主人令）**：run 钮 idle/加载态底色 `#e9eaef`→`#d5d7dd`——初始页四钮（运行/停止/⚡生成指令/复制）统一浅灰 `#d5d7dd`+`#999` 字；状态色不变（就绪绿 `#2e7d32` / 运行中红 `#c62828` / 可用深灰 `#4a5568` / 按下反馈 `#c9cbd4`）。
- **v7 升级行取消（主人令）**：原独立「llama 升级:」行（upgbar）删除；「检查并升级」按钮移入 engbar 的 vanilla ⋯ 右边（width 10）；版本信息（本地 bX·稳定 bY·最新 bZ / 已中断 / 已安装）改走日志 `[升级]` 行；upg_btn 随 engbar 切页显隐（仅文字页）。回归断言改「升级按钮在 engbar 且无独立升级行」（`upg_btn.master is engbar`、无 `upgbar`/`up_ver_lbl`）。升级功能本体（upgrade_check/下载/解包/bin 轮替/vanilla_bin 回写）不变。
- **v8 升级流改造（主人令：取消 BASE/bin/.dl 默认升级路径，默认 D:/llama-vulkan-x64-b1xxxx/llama-server.exe）**：
  - 「检查并升级」Windows 落盘改**版本化目录 `D:\llama-vulkan-x64-bNNNN`**（下载进 `<目录>\.dl` → 解包 → zip 顶层若带 `llama-bNNNN/` 自动拍平 → `--version` 校验 → 写 config `vanilla_bin` 指向新版）；macOS 保持 `bin/llama-bNNNN` 不变；
  - **保留最近 2 个版本目录、滚动删旧**（`rotate_win_vulkan_builds`；正在运行引擎所在目录不删；无 b 后缀的旧生产目录 `D:\llama-vulkan-x64` 不在轮次范围，主人令才动）；
  - 空配置默认探测链 ② 改版本化目录中**编号最高者**（`_find_default_llama_server` 内联扫描 D:\ 顶层，模块级执行不可前向引用 `win_vulkan_builds`）；
  - `current_vanilla_num` 的 `b(\d+)` 正则天然兼容版本化目录；`win_vulkan_builds()` 枚举 D:\ 顶层（版本化目录是兄弟目录，**不在** `D:\llama-vulkan-x64` 之内——11-23 首版枚举写错已修）；
  - 现行指向 **b12651**（sha256 `e58fa9a1…` 官方匹配；旧 b12650 留作回退，b12374 目录不动）；回归 +2（版本化目录枚举/轮次函数在位）。
- **v9 默认参数 + 选中态按钮色（主人令 11-23）**：
  - 面板默认值改：`batch -b` 512→**2048**、`ubatch -ub` 512→**2048**、`image_min_tokens` 256→**1024**、`image_max_tokens` 4096→**2048**、`cache_ram` 8192→**4096**；采样/思考区对齐主人定值：`frequency_penalty` 0→**0.5**、`repeat_last_n` default→**64**（temp 0.75 / top-k 40 / top-p 0.95 / min-p 0.05 / repeat 1.1 / presence 0.05 / seed -1 / reasoning off / jinja on 原已一致）；recommend 推荐计划（选模型时回填）同步统一 `-b 2048 -ub 2048 cache-ram 4096`（原 MoE 最佳 `-b 4096 -ub 1024` 如需可面板手改，按模型持久化）；
  - 选中模型后（cmd 可用 = ⚡生成/复制 同态）**运行/停止钮亦变深灰 `#4a5568`**（白字）；未选中初始页四钮仍统一浅灰 `#d5d7dd`；就绪绿/运行中红不变。`_draw_run/_draw_stop` 增 `avail` 参数（`_paint_all` 传 `_cmd_available`），头less 断言四色态 PASS。
- **v10 图片页进度条修（主人报"不反映实际进度"）**：根因 = sd-cli 实际进度行 `|…| CUR/TOT - X.XX(GB/s|s/it|it/s)`，旧正则只匹配 `it/s` → 采样主循环（多为 `s/it`，如 `6/16 - 12.90s/it`）几乎不发进度事件，进度条卡住。修法：`_img_reader` 新正则 `sd_re` 覆盖三单位（真实行 5/5 命中验证）；`GB/s`=张量加载相位发 `L:cur:tot`（进度条按张量数走，标签「加载模型 X/Y」），`s/it|it/s`=采样相位 X/N 步；OUT 兜底分支同步改（排除 GB/s 防张量数误当步数）。
- 窗口 `_fit_frame` 内容自适应；回退 1560×954；图片页切页恢复文字页尺寸。
- 诊断方法沉淀：**"文字重叠"先量 bbox 行距 vs 字体行距**（`tree.bbox(iid,col)` 相邻行 y 差 vs `tkfont.Font(root,(fam,sz)).metrics("linespace")`），再像素验证（ImageGrab + 暗像素行带投影）；style 失效时以 lookup 回值为准，不以"我设过"为准。

## 6. 默认参数（mac 0.2）

`-t 8`、cache-ram 8192、jinja on、reasoning off；`reasoning_effort` 主人固定 low（与 bat 对齐）；bat 启动脚本主人自管，勿动。

## 7. 性能参考（本机 i5-12400F/32G/RX6600XT-8G）

- 35B-A3B MoE（vanilla Vulkan）：本机天花板 ~15 t/s（CPU MoE 侧定）。
- E4B（ik CPU AVX2，d79124f）：≈11.0 t/s（Inkling-2-Mini：pp55.9 / tg10.7）。
- E4B（vanilla Vulkan b12374）：prefill ≈1005 t/s、decode ≈51 t/s（快于 ik 与 TQ3-HIP 包）。
- **Inkling-2-Mini（16.5GB Q4_K，推理模型，11-23 A/B 实证）**：chat 路径先写思考块（`reasoning_content`，本次 ~50 token）再写答案；`--reasoning off` 只关 effort、不关模板自带思考。**max_tokens=48 < 思考块 → `content` 空串但 completion_tokens 已消耗**（= 主人"加载成功、输出失败"症状；b12374/b12650 同病，非版本缺陷）；≥256 正常出 `content`（实测 104/98 token 收尾 stop）。诊断此类问题看 `/v1/chat/completions` 全量 JSON 的 `reasoning_content` 字段，raw `/completion` 不走 jinja 模板、不能复现。预填速度调参 A/B（ctx/KV 量化/线程）结果见 11-23 对话。

## 8. 仓库与文件

- `D:\llama-shell-work\Llama-UI-Shell`（mac，同步 origin/main）· `Llama-UI-Shell-Windows`（Win 0.1 基准）· `src\`（0.2 开发树，非 git 仓）。
- 过程文件：`_check_rec.py`（recommend 断言）、`_e2e_text.py`/`_e2e_img.py`（e2e）、`_test_out.txt`/`_build_out.txt`（日志）、`probe\`（0.1 探针，弃用）、`extract\`（0.1 解包历史，弃用）。
- `D:\llama-bin-win-vulkan-x64` 已不存在（主人确认）——所有引用已清。

## 9. 默认值与按钮（11-23，主人令×3）

① **默认值×6**：`-b 2048`、`-ub 2048`、图像最小 1024、图像最大 2048、`--cache-ram 4096`（面板默认值+推荐方案同步，替换 MoE 优化 4096/1024）；
② **按钮色**：选中模型后 运行/停止 变深灰 `#4a5568`（同 生成/复制）；未选中保持 `#d5d7dd`；ready/running 状态色不变；
③ **采样默认**（主人截图）：frequency-penalty **0.5**、repeat-last-n **64**（其余 10 项已一致）。
出货 @`6439c12`/`302f629`（2026-11-23）。

## 10. 图片页进度条相位跳变（11-23）

主人："一开始就刷全绿，然后才从头开始"。根因：sd-cli 两相日志（①张量加载 `GB/s` 65/453→453/453 ②采样 `s/it` 1/16）旧逻辑各自 0-100% → 加载满 100% 全绿后采样归 0。**修**：`_img_reader` 正则扩展 `GB/s`（加载）+ `s/it`/`it/s`（采样，sd-cli 实际单位）；统一标尺 **加载 0–50 / 采样 50–100**（`L:`/`S:` 事件带相位标签，done=100、fail=0），全程单调。
**验证**：回归 42/42（+进度相位标签/采样 50-100 锚点 2 项）；E2E-B 同款日志回放：加载 0→50、采样 50→100 单调。
出货 @`ac1d324`/`0d8e21a`（2026-11-23）。

## 11. h3 三件套修复 + config 斜杠归一（11-23）

主人两条指令：「你的 / 都是反的」→ config 路径全反斜杠；「encoder 手改成 32B」→ h3 族默认编码器 32B。
① **config 反斜杠化**：src+dist 五键路径统一 `D:\...`（两种斜杠 Windows 都能跑，纯习惯归一）；
② **h3 报错三层链**（sd-cli rc=1 逐层剥离）：
 1. `default` 字面值塞 `--steps`/`--cfg-scale`/`--seed` → 一选 h3 即 rc=1（§10 同批已修：default/空省略 flag，显式值照发）；
 2. `MiniMax-H3-Image + Qwen3-VL-4B 需 P-H3-Image 文本连接器 / 或改用 32B 编码器` → 主人选 32B：`_pick_encoder` 改**族前缀逐级匹配**（`minimax_h3_image → minimax_h3` 命中 `qwen3vl_32b_minimax_h3` 18GB 编码器；z-image-turbo 不受影响仍 Qwen3-4B）；
 3. `failed to build VAE runners: requires its 2D image VAE` → VAE 挑选加**族前缀优先**（common/ 先找 `minimax_h3_image_vae_fp16.safetensors`，再 ae.safetensors）；
 4. `failed to encode negative prompt`（32B Qwen3-VL 编码器不接受空负向词）→ `build_image_command` 对 `edit_capable` 模型 neg 留空时注入默认负向词 `blurry, low quality, watermark, text, logo`。
 5. `vae decode: segment 1/25 weight preparation failed`（32B 编码器 18G + 扩散 11.4G 压满资源后，Vulkan VAE 解码分配失败；VAE 文件本身完整）→ A/B 实证 `--backend vae=cpu` 出图（rc=0，generate 183.6s）；`build_image_command` 对 `edit_capable` 模型加 `--backend vae=cpu`（z-image 族不受影响，Vulkan VAE 照旧）。
③ **验证**：h3 条目扫描 = 32B 编码器 + h3 VAE ✓；**全链路出图 PASS**（GUI 形态命令 rc=0，generate 183.6s，PNG 853KB；首张 `h3_repro/vae_cpu_test.png`）；回归 42/42。
出货 @`6a27493`（含 vae=cpu 收尾）；dist 已重建 + 反斜杠 config 注入。**h3 已可用**：选 h3 直接生成（慢：采样 ~7s/步 ×20 + VAE 解码，总 ~4–6 分钟/张）。

## 12. 升级流 B 修复 + 门禁确定性（11-27）

主人指令：「开工A，并验证gui可靠性」→「B」（根因修复）。
① **platform_asset 静默降级（根因）**：旧代码 win32 只认 `llama-bNNNN-bin-win-cpu-x64.zip` → 每次 GUI「检查并升级」都把 **CPU 构建**装进 `D:\llama-vulkan-x64-bNNNN` 目录（b12728、b12809 先后中招；症状="能跑但慢"，不报错；11-27 b12809 由助手手动换回官方 win-vulkan 包）。修复：win32 **优先 win-vulkan 资产**，vulkan 缺失才回落 win-cpu（老 release）；返回 variant（`win-vulkan-x64`/`win-cpu-x64`），[升级] 日志行与版本选择对话框按钮均展示。
② **升级"卡死"体感**：本机 GitHub API 单 list ~35s、串行 3–5 次、零进度行。修复：`upgrade_check(progress=…)` 每步进度行（查询列表 → 已取 Ns → 稳定指针 → 版本核对完成）；`_gh_get` 超时 30→60s。
③ **门禁确定性（11-27 发现）**：b 目录被删后 src 配置悬空指 b12651 → #8 cmd 框空 → `splitlines()[0]` IndexError 崩掉整门（后续 26 项未跑）；`_e2e_text` 钉死 Q4_K_P，而 11-21 库里已换 Q6 → E2E 挂。修复：`test_regression.py` 头部 **hermetic 配置注入**（二进制缺失时注入临时配置→现存 b 目录/ik 兜底）+ #8 空 cmd 守卫（报 FAIL 不崩）+ e2e 按模型名前缀选、不钉量化档。
④ **新增 #17 回归 2 条**（hermetic：monkeypatch `_gh_get`，不碰真网络）：platform_asset 优先 vulkan / cpu 回落 + variant；upgrade_check 进度行 + 最新资产走 vulkan。门禁 = 回归 44 项全 PASS + E2E-A PASS。
⑤ **实测**：b12809 官方 win-vulkan（E4B-Q6、4k ctx、16.5 t/s，日志 `layer 0 … assigned to device Vulkan0`）；新构建烟测 ALIVE 45s + dist 6 键配置完整。此后 GUI 升级流装的都是 win-vulkan，variant 在日志/对话框可见；只有老 release 无 vulkan 资产才回落 cpu 且日志明示。

## 13. 用户数据目录 + 旧引擎目录清理安全（11-30 主人令）

主人：「每次更新引擎，用户的预设文件都丢失」+「我经常清理旧的引擎目录」。
① **根因**：出货 exe 的预设/state/config 全在 `dist\llama-shell\`（exe 同级）——PyInstaller onedir 重建整目录清空，主人又常清引擎相关目录 → 每次更新引擎命名预设就丢（config 有"重建后重注入"兜底，预设没人管）。
② **根治（`7cae8f0`）**：Windows 冻结构建用户数据 → **`%LOCALAPPDATA%\LlamaShell\`**（`llama-shell-config.json` / `gui_state.json` / `gui_presets.json`）；新 exe 首启把 exe 目录旧 json **一次性迁移**（`shutil.move`，新目录已存在则不动）；dev（`python gui.py`）与 macOS 保持原「随 exe 目录」布局。
③ **清理安全**：清旧引擎目录（`D:\llama-vulkan-x64-b*`、`D:\ik-win\bin-*`）与重建 dist 应用目录都**碰不到**用户数据；唯一要维护的是 config 里 `vanilla_bin`/`ik_bin` 引擎路径键（引擎目录被删后应用只提示缺失，不崩）。
④ **双保险**：`src\rebuild_shell.py`（备份 dist 用户 json → PyInstaller onedir → 恢复 → md5 校验，打印 `REBUILD_OK` 才算完）；裸跑 PyInstaller 前仍建议先过它。
⑤ **轮转清理内置（11-30 主人令：不必手动删）**：engbar 新增「清理旧引擎」按钮（`_on_cleanup_click` → `rotate_engine_dirs`，后台线程 + 日志）：vanilla（`D:\llama-vulkan-x64-bNNNN`）与 ik（`D:\ik-win\bin*`，按目录 mtime 排序）**各保留最新 2 个目录**，其余删除；**保护 config 指针所指目录与正在运行引擎所在目录**（`_running_bin`）。升级流安装新版后的自动轮转（§5 `rotate_win_vulkan_builds`）行为不变。回归 #45 hermetic 覆盖（monkeypatch 枚举 + 拦截 rmtree，不碰真目录）。

## 14. 规划器同步 + GUI 改进（12-01 / 12-03 / 12-04）

### 12-01 主人令：日志标题右侧「在用模型」
- 日志 LabelFrame 改 `labelwidget` 自管头行：左「日志」+ 右 MONO 11 灰 `#8a97a8` 显示**当前运行/加载引擎 `-m` 实际加载的模型**（basename 去 `.gguf`）。`_spawn` 成功 Popen 后写入、`PROC_EXIT` 当前进程退出时清空；与树选中/鼠标悬停无关（图片页同槽换预览区）。回归 #19。

### 12-03 Mac 规划器台账（私库 agent-vault `progress/planner-gui-improvements` + `llama-shell-mtp-unify`）
- `recommend.py`：
  - **MTP 头闸**（`mtp_headroom`）：`used = vram_need + draft_gb + kv_gb×0.1`，headroom≥0.2G（GPU）放行；ik/CPU 恒放行（无显存上限）；`draft_gb = file_gb/layers × mtp_layers × 0.6`（Bonsai 实测量级启发式）。
  - **KV/FA 耦合告警**（`kv_fa_warning`）：K/V 量化与 flash-attn 组合提示。
  - **Plan-vs-Actual**（`parse_server_actuals` + `plan_actual_diff`）：server 首行 `offloaded N/M tensors` / `n_ctx_seq = N` 与规划快照对比一次，差异落一行日志（如「245/260、KV 被砍 32768」）。
  - **k8v16 K/V 非对称**：无 OOM 且 ideal/good → 荐 V=f16（`kv_v_reco`）；OOM → q8_0/q8_0。
  - **MoE ubatch 分档**（`pick_ub`）：oom→512 / ≥40B→1024 / 其余→2048；热专家缓存建议（`moe_cache_reco`）——**只展示不注入**（11-13 定规：`--n-cpu-moe` 永不自动注入，主人经自定义框手动加，oom_risk 红字提示）。
  - **prefill 策略**：不再自动注入 `cpu_moe`/`moe_cache_mib`；③ 区（`ZONE3_KEYS` 12 键）预填不复位、不覆盖用户显式值。
- **MTP 统一**：`spec_type` 面板默认 off→**auto**（旧状态 off/default 恢复时迁移 auto）；`auto` 永不进命令行（`resolve_spec` 解析 + FLAG_MAP 守卫）；设备预设 n-max GPU=6 / CPU=3。
- 量化字节因子：PQ2_0(dt141) 0.27 / PTQ1_0(dt143) 0.22（Bonsai 实测）。
- GUI：信息面板新增 4 类行（KV/FA 告警、MTP 决策、MoE 建议、Plan-vs-Actual）+ 输入控件右键菜单（12-03 #8，覆盖 Combobox/自定义框）。

### 12-04 主人令 ×3
1. **模型库最底行无法选中** → 根因：11 个模型 > 10 行框、无滚轮、滚动余量仅 22px → 最后一行不可触达。修法：① `_fit_tree_height` 文字页行数按模型数自适应（≥10，≤16 封顶，超框滚轮可滚）；② 模型库滚轮滚动（悬停 `bind_all`，离开解绑，不影响其它区域）；③ 顺手清掉 `_calibrate_tree_font` 死调用（方法从未存在，fill 尾行 AttributeError 被队列吞，两处）。
2. **所有输入框右键菜单** → 引擎条（vanilla/ik/tosh）/模型库目录/预设/图片页（图引擎/预留/输出目录/LoRA 选择/参数目录框）全部挂 `_bind_context_menu`（复制/剪切/粘贴/全选）；`Text` 类（cmd/日志/提示框）走原生右键。
3. **规划器提示框加滚动条** → 右下角 `self.info` Label→Text（固定 6 行）+ 竖向滚动条；`_InfoBox` shim 保持全部既有 `.config(text=/fg=)` 调用点不变；内容超出滚动、不再撑高窗口。

### 门禁
回归 46→64（12-03 块：MTP/头闸/KV-FA/PVA/k8v16/ubatch/prefill/右键/迁移）→ **71**（12-04 块：右键全覆盖、提示框 Text+滚动条、shim 生效、行数自适应 11/封顶 16、滚轮绑定+悬停门）。`_e2e_text`（ik 真实对话）+ `_e2e_img`（LocModel 真出图）随每轮重建全绿。

## 15. Qwen4-35B-A3B MTP A/B + 规划器 3 处回喂（12-04）

### 15.1 MTP 实测结论（b12974 vanilla Vulkan，6800XT 16G，131072 ctx，Qwen4-35B-A3B-Q4_K_M 33.5G）
- **MTP 不必要（off）**：off 21.1-21.2 t/s；n-max 6（起草 CPU）15.3（**-27%**）；n-max 3 ≈20.5（噪声）；n3+MTP 头上 GPU 22.3/20.6（+1.4% 无感）。机理：16G 装不下 33.5G → 专家全 CPU（--cpu-moe）→ MTP 起草链同 CPU-bound。
- **最佳参数（单变量 A/B 实测）**：`-ngl 999 --cpu-moe -t 8 -fa on -ctk q8_0 -ctv q8_0 -b 2048 -ub 2048`（spec off，不加 moe-cache-mib）→ gen 22.5-23；prefill 264.6@2k / 201.3@39.2k（默认 f16+ub512：136.8 / 152.3）；moe-cache 4/8G 全损（prefill 8.8 / 6.7，命中率低抖动）；fa off 虽 +2% 但 Vulkan pinned OOM 不可用。
- 基准脚本 `src\_bench_q4.py`（CP1 MTP 矩阵 + CP2 单变量 + F5 32k prefill 走 llama-server HTTP，绕 WinError 206 命令行长度限制），结果 `hermes cache/scratch/bench_q4_results.jsonl`。
- 环境修正：`%LOCALAPPDATA%\LlamaShell\llama-shell-config.json` 旧缓存 `vram_override_gb: 8`（6600XT 时代）→ 16（备份 `.bak-1204`）。

### 15.2 规划器 3 处回喂（recommend.py，回归 71→74）
1. **MTP auto + MoE 专家在 CPU → off**（插在 headroom 头闸之后）：headroom 宽裕但 `plan.cpu_experts_gb>0` 时，起草链 CPU-bound（实测 n3≈无收益 / n6 -27%）→ auto 降 off；headroom 不足仍优先报头闸原因（顺序敏感，回归 22a 用 headroom 宽裕夹具）。
2. **显式 MTP + MoE-CPU → 追加告警行**：「专家在 CPU→起草链 CPU-bound，实测 n6 -27%/n3≈无收益（12-04 A/B），建议 off 或 n-max 3」（回归 22b）。
3. **moe-cache-mib 提示带命中率**：`命中率 ~N%` + 「12-04 实测 35B-A3B/256 专家 4/8G 缓存 prefill 降 3-4 倍，低命中率慎用」。顺修：「有余量」门槛 `free ≥ 0.5` → `> 0.05`——moe_split 的 while 循环把 free 压进 [0, step)（step=专家GB/层数），旧门槛几乎永不触发，而「小余量 + 低命中率」恰是最需要警示的场景（回归 22c 夹具 30B/expert24G@16G，free≈0.35）。

## 16. 12-08 Windows 精简 + Strata 引擎接入 + JSON 定制修复

### 16.1 引擎精简（主人令）
- **Windows 引擎 = {vanilla, strata}**：ik 行/单选在 win32 隐藏（`IS_WIN` 门），macOS 保留 ik 行；引擎单选恰为 `vanilla+strata`（回归断言同步更新）。
- **D 盘 ik 树全删**：`D:\ik-win` 等 ~6.6G，配置 `ik_bin=""`（src/dist/LOCALAPPDATA 三处）；回归门 ik 槽位兜底改用 vanilla 二进制（门只要求可解析路径）。
- 历史持久化/预设里 `engine=ik` 在 Windows 恢复时钳回 `vanilla`。

### 16.2 Strata 引擎 + 服务/模型库路径可改（同 vanilla 模式）
- **engbar 新增 `strata:` 行**（仅 Windows）：`strata_dir`（默认 `D:\strata\control`），派生 `python/python.exe`（引擎 binary）+ `serve/server.py`（服务端）+ profile 预设目录；「…」选目录即写配置 + 同步 `recommend.STRATA_BIN/STRATA_SERVER/STRATA_CONTROL_DIR`（免重启），engbar「应用」同样写入。
- **dirbar 新增 `Strata库:` 行**：`strata_models_dir`（默认 `D:\Strata-data\models`），浏览即写配置 + 全局 + 重扫模型树（`[Strata]` 主模型条目随之刷新）。
- **硬件状态行（Windows）**：`引擎 vanilla=✓ strata=✓/缺失`（原 ik 检查位换 strata，= 派生 python+server 双存在）。
- **build_command strata 分支**：走 GUI 传入的 `strata_server`/`strata_profile_dir`（engbar 当前生效值），`params["_engine"]=="strata"` 显式判定，路径相等判定只留兜底。

### 16.3 JSON 定制真执行修复（主人反馈「我改了 Q8Q8 你依然执行你的旧 json」）
根因 ×2：① 生成配置固定输出名 `<基座>-shell.json` → 参数变了路径不变，肉眼以为跑旧档；② 运行按钮直接执行命令框里上一轮的文本 → 改参数不重生成就跑旧 json。
修法（recommend.py + gui.py）：
1. **唯一文件名**：`<基座>-shell-<args哈希8位>.json`（md5(生效 args)[:8]）——改参数即肉眼可见的新 json；同基座旧生成件自动清删（不留僵尸）。
2. **_run() 先按当前参数重新生成** 再 spawn：改完参数直接点「运行」也永远最新。
3. **生成结果日志回显**：`generate_strata_config` 返回三值组 `(path, changed, diff)`，模块级 `LAST_STRATA_GEN` 供 GUI 消费——有改动打「已写自定义配置 → X（相对基座: --kv=int8）」；参数=基座打「与基座一致 → 直接跑基座」并提示无映射旗标的项对该引擎无效。

### 16.4 门禁同步（本机态）
- 回归 76 项修 3 个 12-08 过期项：vanilla_bin 钉死旧 b 版 → 注入最高现存 b（hermetic）；引擎单选断言 ik/vanilla → vanilla/strata；sd-cli 存在性 → 「存在 或 LocModel 未装」双合法；右键菜单覆盖过滤 None（win 无 ik_entry / mac 无 strata_entry）并纳入新增两个 strata 输入框。
- `_e2e_text` 改驱动 **vanilla**（ik 已删）：同款 hermetic 注入（`win_vulkan_builds()` 现存最高 b）→ Gemma-4-E4B → 真实 spawn/READY//completion/干净停止。本机实跑 PASS（10s READY，b13072）。
- `_e2e_img` 需 LocModel sd-cli（`LOCALAPPDATA\LocModel\engines\sd`，12-08 洁癖清理已删）→ **本机客观不可跑**，恢复 LocModel 安装后自动复活。

### 16.5 已知环境事实
- vanilla 现存 `D:\llama-vulkan-x64-b13072` / `b13075`（用户配置指 b13075）；dev 目录 `src\llama-shell-config.json` 曾钉 b13065（已删）→ dev 直跑 gui 会报 binary 缺失，出货版读 LOCALAPPDATA 不受影响。
- Strata 实测 76.3 t/s（Qwen4-35B，131k，pleq8/Q8KV）；日常档 profile `strata-qwen4-35b-a3b-custom-unc36.json`。

## 17. 12-13 DFlash2 布线 + 12-14 PLE 表下拉（strata 能力增强）

### 17.1 ③ 区 drafting 控件（12-13，Strata 0.1.79）
- ③ 区（采样/思考）新增 **「MTP/DFlash2 草稿 drafting」** 下拉：`default/off/auto/mtp/dflash2`（ZONE3_KEYS 13→14 键）。
- 非 default → `generate_strata_config` 写 control 键 `drafting`；**shell 零感知 `--draft*`/pack 路径**——pack 获取（`strata drafting fetch`，~1.2G 源转 Q4_0 pack）+ 转换 + argv 组装全归 control `strata_control/drafting.py`：
  - `auto` = 有 dflash2 包优先、MTP 兜底；`dflash2` = `--draft dflash2 --draft-model <pack> --draft-fallback none --spec 6 --draft-conf 0.35`（Qwen4 专用 pack `qwen4-35b-a3b-dflash2.q4_0.pack`，Q4_0≈580MiB）
  - 起服缺 pack 不自动下载，静默回落 mtp/off，/metrics `drafting_note` 记因；自定义 pack 走 profile `"draft_model":"<path>"`
- **12-08 主人令仍有效**：rdna2 profile 不主动提议 MTP/DFlash2 A/B，控件仅供主人自选。
- 回归 +3（76→79）；e2e fixture 抗漂移同批修：`_e2e_text` 匹配串用模型基座名（Gemma4-26B-A4B，不钉量化档/旧 E4B 名）；`_e2e_img` sd 引擎路径改动态 glob（`LocModelData\engines\sd\master-*\sd-cli.exe` 取最新，防 LocModel 轮转弄死门禁）。

### 17.2 ① 区 PLE 表下拉（12-14 主人令）
- ① 区（CPU/MoE）新增 **「PLE表 --ple-gguf (strata)」** 下拉：候选双库扫描（vanilla 库顶层 + Strata 库 `<family>/`），命中 `*ple*`/`*ngram*` 子串 + 非首分片 `*-0000N-of-M (N≥2)`；显示名截 42 字符；`default`=不动 profile 原值。
- **复用机制**：strata PLE ngram 表 = 原始 00002 GGUF 分片（Qwen4 族 20.27G）；引擎 `--ple-io direct` unbuffered SSD 直读（表永不进 RAM，row cache ~92MB）→ 多模型变体指向磁盘同一文件即 20G+ 只存一份。主人现状：Q5 与 sc117 共用同一 PLE（手工复制成两份 → 本下拉取代复制）；GSQ 复用未测。
- 映射：非 default → config `user_args` 追加/替换 `["--ple-gguf", 全路径]`（control `user_args.merge` 每次启动压过生成 args，setup/写档案改不动它）；vanilla 引擎不消费此键（strata 专属）。
- 目录切换（模型库/Strata库/dirbar 三入口）自动重建 PLE 候选。
- 回归 +4（92→96 全 PASS）。
