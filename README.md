# Bannerlord Modding Playbook —— 《骑马与砍杀 2：霸主》1.5.7 装备/武器/马铠与 GPU 布料工程实战经验库

> **以一套完整东方名将主题装备 Mod（5 件模块化人甲 + 5 件武器 + 战马马铠 + 3 路真 GPU 动态布料 + RBM 双环境自适应 C# 补丁）从 0 到实机 71/71 全通关的研发实录为载体，沉淀 7 大引擎级踩坑破案记录与可复用离线 Python/C# 工具链。**

在《骑马与砍杀 2：霸主》（Mount & Blade II: Bannerlord `v1.5.7`）中，把 AI 3D（Meshy / Tripo）生成的单件高模真正做成**不穿模、不发黑、不卡加载、不崩溃、兼容 RBM 与纯原版、且带原生 GPU 动态布料**的实战级 Mod，几乎每一步都会撞上官方未公开的引擎底层机制。

本仓库剥离了所有游戏专有资源与二进制包，仅保留**经过实机与原生反汇编交叉验证的一手工程指南、定量实测数据、对比图谱以及可直接复用的纯 Python / C# / XML 工具链**。

---

## 精选视觉成果与诊断图谱

| 动态瘦袖 `_slim v2` 肘部过渡修复 | 无蒙皮武器 QTangent `[N,T,B]` 诊断实锤 |
| :---: | :---: |
| ![白袍银甲瘦袖过渡对比](showcase/01-armor-slim-sleeve.jpg) | ![武器四方位与QTangent列序诊断](showcase/03-weapons-qtangent-diag.jpg) |
| **v4 全套武器修复冷解包验收** | **全套人甲 × 银蓝札片马铠坐鞍实穿** |
| ![v4武器全修复冷解包验收](showcase/04-weapons-v4-final.jpg) | ![全套人甲与马铠坐鞍实穿](showcase/05-horse-barding-seated.jpg) |
| **战马动态鬃尾 × 马铠贴合验收** | **头盔白缨真 GPU 布料锚定与冷解包审计** |
| ![动态马鬃马尾与马铠贴合](showcase/06-horse-gpu-cloth.jpg) | ![头盔白缨GPU布料冷解包审计](showcase/07-helmet-plume-cloth.jpg) |

*(另有背面武器径向瘦身比例模拟对照图：[showcase/02-weapons-radial-slim.jpg](showcase/02-weapons-radial-slim.jpg))*

---

## 7 篇核心工程实战指南

| 篇目 | 核心解决的真实工程痛点 |
|---|---|
| [01 · AI 3D 到 Bannerlord 离线流水线](guides/01-ai-3d-to-bannerlord-pipeline.md) | 放弃整身拆件的破洞死路，建立分件单生、保轮廓减面、径向瘦身、1024 PBR（DXT1/BC5）与原生 `_slim` 瘦袖平滑过渡流水线 |
| [02 · 护肩悬浮三根因与骑姿裙甲蒙皮](guides/02-pauldron-and-riding-rigging.md) | 解剖 13 款标杆解决护肩自然垂臂架空，修复原生白袍右髋权重断裂导致的 `23.14×` 骑姿拉丝并通过 5 种极端体型实穿测试 |
| [03 · 无蒙皮武器发黑与 QTangent 破案](guides/03-qtangent-and-pbr-blackout-debug.md) | 定位 `stream[13]` QTangent `[T,B,N]` vs `[N,T,B]` 列序错误、`bow_mat` 缺 `use_specular`、`standart.rsh` 扣减公式与挂点 `180°` 背反 |
| [04 · 进战场单核 100% 死循环排错](guides/04-physx-preload-hang-debug.md) | 破案 `PhysicsShape.ProcessPreloadQueue` 因 `bo_*` 缺失 Cooked PhysX 段导致 `submitted != completed` 主线程永久挂死 |
| [05 · RBM 深度适配与双环境 C# 补丁](guides/05-rbm-dual-env-and-weapon-mechanics.md) | 根治单网格 `DamageFactor=0.40` 陷阱、绕开 `Items.xsd` 单 `<Weapon>` 限制注入多模式、解决弓拉弓 `0.2×` 压速及零硬引用反射 Harmony |
| [06 · 战马马铠重构与 32 骨全同步](guides/06-horse-barding-rigging-and-fitting.md) | 锁定 `horse_brown` 同构尺、颈顶白鬃走廊（`\|X\|<90mm`）与尾口（`≥160mm`）红线，温和保真贴合并在奔跑姿态优于原生帝国马铠 |
| [07 · GPU 布料逆向与原生崩溃修复](guides/07-gpu-cloth-reverse-engineering.md) | 公开 TPAC `CLOTH` 段二进制格式（1,069/1,069 逐字节回环）、5 大防回归强不变量、`sver=0` vs `sver=1` 越界破案及马鬃同槽覆盖避坑 |

---

## 原创工具与代码清单

全部脚本与源码均已彻底去敏参数化，可通过 CLI 参数或环境变量（`BANNERLORD_DIR`、`MOD_DIR`、`WORK_DIR`）直接指向任意本地游戏或模组目录。

```text
bannerlord-modding-playbook/
├─ guides/                  # 7 篇深度工程指南（含定量对照表与着色器/反汇编证据）
├─ showcase/                # 7 张高清验收与诊断对比图（Web 优化 JPEG）
└─ code/
   ├─ python/
   │  ├─ cloth_codec.py     # 纯 Python 零依赖 Bannerlord 1.5.7 TPAC CLOTH 段编解码与构建器
   │  ├─ tpac_reader.py     # 纯 Python 只读 TPAC 容器、顶点 14 流、网格 meta 与内置 LZ4 解压器
   │  ├─ run_cloth_audit.py # 命令行一键回环与结构审计工具（支持单包/全量扫描）
   │  └─ verify_deploy.py   # 71 项端到端静态部署校验（XSD / TPAC / Cloth 5 不变量 / PhysX 3 段 / DLL 反射）
   ├─ csharp/
   │  ├─ Grant.cs           # RBM/原版双环境自适应补丁 + AddWeapon 多模式注入 + 零硬引用反射 Harmony 特技
   │  └─ compile.ps1        # 参数化 .NET x64 编译脚本（/warn:4 /warnaserror+，UTF-8 BOM 防中文乱码）
   └─ xml/
      ├─ SubModule.xml      # 模块清单模板（v0.6.2）
      └─ zhaoyun_items.xml  # 11 件全套装备 XML 范例（严格 0 错误 0 警告通过 Items.xsd）
```

### 快速运行示例

```powershell
# 1. 设置环境路径（指向你的游戏安装目录与模组目录）
$env:BANNERLORD_DIR = "<Path\to\Mount & Blade II Bannerlord>"
$env:MOD_DIR        = "$env:BANNERLORD_DIR\Modules\ChangshanWhiteDragon"

# 2. 扫描游戏内全部原生/Mod CLOTH 段执行 0 字节回环校验
python code/python/run_cloth_audit.py --full --out "$env:TEMP\cloth_audit_full.json"

# 3. 单独检查某个 .tpac 包的 CLOTH 段结构与段头版本
python code/python/run_cloth_audit.py --tpac "$env:MOD_DIR\AssetPackages\cwd_v4_armor.tpac"

# 4. 运行端到端静态部署防回归门禁（XSD + PhysX 3/3 + CLOTH 5 不变量 + Native 顺序流）
python code/python/verify_deploy.py

# 5. 编译 C# 双环境自适应补丁 DLL
powershell -ExecutionPolicy Bypass -File code/csharp/compile.ps1 -OutDir .\build
```

---

## 版权与免责声明

- 本仓库根据 **[MIT License](LICENSE)** 开源（`Copyright (c) 2026 thetowny`）。
- **开源许可范围仅涵盖本仓库内的原创 Markdown 文档、Python 编解码/审计脚本、C# 补丁源码与 XML 配置范例**。
- 本仓库**不包含**任何 TaleWorlds Entertainment 的专有游戏资产、原生模型/贴图、编译后的游戏二进制包（`.tpac`、`.dll`、`.exe`）或原始三维模型文件（`.glb`、`.fbx`、`.blend`）。运行校验脚本需由用户自行提供合法安装的《骑马与砍杀 2：霸主》本地客户端目录。
