# 03 · 无蒙皮武器实机发黑与跨 UV 岛黑白断层破案实录

> 实机中同画面**带蒙皮人甲明亮完美**，而**无蒙皮武器却出现整体发暗、霜弦弓跨 UV 缝刺眼黑白块状断层、长枪枪杆死黑、剑鞘与箭袋正面黑背反 180°**。本文还原了从原生着色器源码定位引擎级 QTangent 列序 Bug 的完整排查过程。

---

## 1. 最具迷惑性的假线索：为什么改 `_s` 贴图几乎无效？

第一轮排查时，我们一度怀疑问题是 glTF 导出的 `_s`（Specular/Gloss）过镜面，依据是 Bannerlord 标准 PBR（`Shaders/Sources/standart.rsh`）的漫反射环境光扣减公式：

```hlsl
specularity_info = pp_modifiable.specular_sample.xy;   // x = S.r * specular_coef, y = S.g * gloss_coef
ambient_light   *= 1.0 - pp_modifiable.specularity.x;  // 高 Specular 直接压低环境漫反射！
ambient_ao      *= pp_modifiable.specular_sample.b;    // B = AO
```

在 `ambient ∝ albedo × (1 - S.r) × AO` 下，过高的 `S.r`（如 `0.93`）确实会让环境光只剩 `0.037`。**但压低 `_s` 后重新进游戏，武器画面几乎纹丝不动！** 这说明 `_s` 过镜面只是次要问题，真正的主谋藏在顶点着色器里。

---

## 2. 全局引擎级根因：QTangent (`stream[13]`) 列序错位 `[T, B, N]` vs `[N, T, B]`

检查游戏安装目录 `Shaders/Sources/shared_vertex_functions.rsh`（L14–18, L345, L362）与 `math_conversions.rsh`（L133–146）发现两条截然不同的法线读取路径：

1. **带蒙皮网格（人甲 5 件，`VDECL_HAS_SKIN_DATA`）**：
   法线直接来自 `unpack_normal_ui_to_flt3(In.normal)`（即 `VERTICES` 的 **`stream[10]`**），**完全不读 `stream[13]`**；
2. **无蒙皮网格（武器全部 7 件，`!VDECL_HAS_SKIN_DATA`）**：
   ```hlsl
   object_normal  = quat_to_mat_zAxis(qtangent);                           // 读取 stream[13]！
   object_tangent = float4(quat_to_mat_yAxis(qtangent), -sign(In.qtangent.w));
   ```
   而 `math_conversions.rsh` 中 `quat_to_mat_zAxis(q)` 实际返回旋转矩阵的 **第 0 列** `(1 - 2(y²+z²), 2(xy+wz), 2(xz-wy))`，`quat_to_mat_yAxis(q)` 返回 **第 1 列**。

也就是说：**Bannerlord 要求 QTangent 四元数由列顺序为 `[N, T, B]` 的正交矩阵编码**（`det([N, T, N×T]) = +1`，手性以 `q *= -handedness` 写入）。而打包脚本误写成了常见的 `[T, B, N]`：

```python
# ❌ 错误写法：把切线 T 放第 0 列，导致引擎拿 UV 切线当法线算光照！
matrices = np.stack((tangent, bitangent, normals), axis=2)

# ✅ 正确写法：第 0 列 = N，第 1 列 = T，第 2 列 = B
matrices = np.stack((normals, tangent, bitangent), axis=2)
```

用 HLSL 完全相同的公式冷解包对比 Native 原生资产与我方修复前资产：

| 来源 | 资产 | `shaderN · trueN` | `shaderN · trueT` | `shaderT · trueT` |
|---|---|---:|---:|---:|
| **Native 原生** | `shortbow_g` / `arrow_bl_a` / `empire_blade_5_scabbard_5` | **+1.0000** | 0.0000 | **+1.0000** |
| **修复前武器包** | 全部 7 件无蒙皮武器 | **0.0000 ❌** | **+1.0000 ❌** | 0.0000 ❌ |
| **修复后武器包** | 全部 7 几何 / 10 子网格 | **≥ +0.9999999661 ✅** | 0.0000 | **+1.0000 ✅** |

这同时解释了所有诡异现象：
- **霜弦弓跨 UV 岛黑白断层**：各 UV 岛切线方向互异，切线被当成法线后，跨 UV 缝法线瞬间翻转 `90°/180°`，一侧迎光过曝发白、相邻块背光死黑；
- **改 `_s` 几乎无效**：法线全错位下整个高光与 IBL 反射角都是错的；
- **人甲完美正常**：带蒙皮网格走 `stream[10]`，完美绕过了 `stream[13]`。

---

## 3. 逐件并发的 4 个实机黑斑/背反根因

除全局 QTangent 外，正交四方位渲染与像素审计还同时抓出了 4 个独立问题：

| 资产 | 实机异常 | 真实根因 | 修复措施 |
|---|---|---|---|
| **霜弦弓** (`bow`) | 银臂哑光无金属光泽 | `bow_mat`（`0ece66b5` `bow_deformer`）`shader_mat_flags = []`，**缺少 `use_specular`**，导致 `standart.rsh:1157` 直接跳过 `_s` 采样（`specularity = (0, 0)`） | `shader_mat_flags` 补加 `use_specular`，银臂恢复金属 `_s` |
| **龙胆亮银枪** (`lance`) | 枪杆整体死黑，仅中箍浅灰 | 按**面积加权**（而非被高密度枪头稀释的顶点数均值）采样 `lance_d`，中段枪杆仅为 **`RGB(13.1, 20.7, 38.3)`**（线性反射率 **`0.68%`**） | 将枪杆矩形 UV 区重绘为亮银钢 `RGB 175–205`（实测 `183/182/181`，死黑 `0.0%`） |
| **龙纹箭袋 & 青釭剑鞘** | 背面视角几乎纯黑无银龙 | **挂点背反 `180°`**：雕龙浮雕做在局部 `-Y` 面（剑鞘 `-Y` `2,772` 面 vs `+Y` `1,590` 面），而 `quiver_back_top_2` 与 `sword_left_hip_3` 把局部 `+Y` 朝向镜头；叠加底色过暗（`RGB 18,24,36`） | 剑鞘/入鞘剑绕 Z 轴整体转 `180°`（左右对称 0 穿帮）；箭袋裁掉会甩到右侧的悬空肩带后绕 Z 轴转 `180°`；底色提亮至人甲深宝蓝 |
| **箭袋内箭羽** (`quiver_full.1`) | 露在肩后的箭羽呈深蓝黑 | 误用旧版蓝染图集，顶部箭羽像素实测 **`RGB(42, 55, 71)`**，亮像素占比 `0.0%` | 保留 `DXT5` 透明通道，箭羽 UV 区重绘为雪白羽（`RGB 235–245`） |

![四方位正交渲染与挂点朝向诊断实锤](../showcase/03-weapons-qtangent-diag.jpg)

---

## 4. 人甲亮银 / 宝蓝 PBR 标杆与最终修复验收

对比实机明亮的 `cwd_v4_armor.tpac`（`cuirass_s` 在银鳞区 `R ≈ 210, G ≈ 190`、宝蓝绸区 `R ≈ 15, G ≈ 60`），在修好 QTangent 与 `_d` 底色后，武器金属区（枪头、银杆、剑刃、银龙）同样应恢复高金属度 `_s`（`R 0.65–0.85, G 0.65–0.78`），依靠天空 IBL 反射出冷冽银光，而非一刀切压死高光。

**冷解包验收防回归门禁**（建议直接写进自动化测试）：
```python
assert min_dot(shaderN, trueN) > 0.99  # 拦截 [T,B,N] 列序错位回归
```

![v4 武器全修复冷解包验收图](../showcase/04-weapons-v4-final.jpg)
