# 07 · Bannerlord TPAC 内联 `CLOTH` 段逆向全记录与崩溃破案

> 在《骑马与砍杀 2：霸主》中，Modding Kit 之外几乎没有关于 TPAC 内联 GPU 布料（`CLOTH` 段，GUID `b97e0f10-df49-4666-8f1d-ada6630d4b4e`）的公开二进制文档。本文完整公开该二进制格式的逆向结构（已在 **1,069/1,069** 原生与 MOD 真实段上实现 **0 字节无损回环**），并复盘 3 路真 GPU 动态布料（头盔白缨、长枪枪缨、战马鬃尾）从 `MapScreen` 原生崩溃与 `rglBuffer` 越界一路修至 **71/71 全通** 的实战破案全过程。

---

## 1. TPAC 内联 `CLOTH` 段二进制布局（1,069/1,069 逐字节回环）

完整编解码器与生成器见纯 Python 零依赖模块 [cloth_codec.py](../code/python/cloth_codec.py) 与只读包解析器 [tpac_reader.py](../code/python/tpac_reader.py)。

### 1.1 头部（`0x00–0x37`，56 字节，小端序）

| 偏移 | 类型 | 字段 | 说明 |
|---:|---|---|---|
| `0x00` | `u32` | `hash` | 32 位校验哈希（**原生全部非零**；构建时不可留 `0`） |
| `0x04` | `u32` | `constraint_count` (`C`) | 距离/弯曲约束总数 |
| `0x08` | `u32` | `vertex_count` (`V`) | 模拟粒子顶点数 |
| `0x0C` | `u32` | `simulation_start_index` (`S`) | `[0, S)` 为静态锚定顶点（`inv_mass = 0`），`[S, V)` 为自由模拟顶点 |
| `0x10` | `u32` | `normal_update_start_index` (`N`) | 需每帧重算法线的首顶点（`= min(min(tri) for tri in dynamic_triangles)`，要求 `N <= S`） |
| `0x14` | `u32` | `virtual_particle_index_count` (`3T`) | `3 ×` 虚拟粒子三角形数 `T` |
| `0x18` | `f32×4` | `bbox_min` | `xyz + 1.0` |
| `0x28` | `f32×4` | `bbox_max` | `xyz + 1.0` |

### 1.2 13 个长度前置数组（`0x38` 起，无对齐填充）

每个数组均以 `u32 count` 开头紧接元素数据：

1. `rest_lengths[C]` (`f32`) —— 约束静止长度（必须全正，严禁共点零长度）
2. `constraints[C]` (`u16×2`) —— 顶点对索引 `< V`（禁止两端皆为静态 `u < S && v < S`）
3. `constraint_sets[K]` —— **2 个布局版本**（v2 为 `8 × i32 = 32 B`，含 `stitching_start/count`；v1 为 `6 × i32 = 24 B`，无 `stitching`）
4. `dummy_particle_sets[D]` (`i32×2`) —— `(element_count, element_start)`，`Σcount = T`
5. `rest_positions[2V]` (`u32×2`) —— **21:21:21 定点编码，固定量化范围 `[-100, +100]`**（不是用头部的 `bbox`！）
6. `rest_normals[V]` (`u32`) —— **11:11:10 snorm**（按 `2^(bits-1)` 即 `1024 / 1024 / 512` 归一化，使 `-1024/-512` 完全可逆）
7. `cloth_mapping_indices[M]` (`u32`) —— 渲染顶点 → 模拟顶点映射（推荐恒等映射 `0..V-1`）
8. `virtual_particle_indices[3T]` (`u32×3`) —— `T` 个动态虚拟粒子三角形
9. `max_distances[V]` (`f32`) —— 静态前缀 `[0, S)` 为 `0.0`，自由区随 BFS 拓扑层平滑放大
10. `vertex_area_sums[V]` (`f32`) —— **`1.0 / max(sum_incident_face_area, 1e-6)`（面积和倒数！）**
11. `bone_indices[B]` (`u8`) —— 非蒙皮 `B = 0`，蒙皮 `B = 4V`
12. `bone_weights[W]` (`f32`) —— 非蒙皮 `W = 0`，蒙皮 `W = 4V`
13. `anchor_constraints[A]` (`u32`) —— `S = 0` 时 `A = 0`；否则 `A = V`，高 16 位为锚点索引，低 16 位为尺度化锚距

> **两个常见误区澄清**：
> - **碰撞胶囊**不内联在 `CLOTH` 段中，它们定义于 `ModuleData/cloth_bodies.xml`，由几何 meta 的 `skeleton` 字段（如 `empire_helmet_g`）关联；
> - **`morphed_rest_positions`** 也不在 `CLOTH` 段中，它是 shader 独立 `Buffer<float>`（`t_custom_15`），1,069/1,069 个真实段全部在 `anchor_constraints` 处结束，`leftover == 0`。

---

## 2. 5 大防回归强不变量（从 `MapScreen` 原生崩溃反汇编定位）

初版动态布料进入大地图（`MapScreen`）即崩溃。通过对 `TaleWorlds.Native.dll` 与 `Shaders/Sources/gpucloth_solver.rs` 逐行核对，锁定以下 **5 条缺一不可的强不变量**：

1. **有蒙皮布料严禁空 `skeleton`**
   - 头盔白缨开启了 `skinning` 且绑定了第 13 号人头骨，但几何 meta 的 `skeleton` 留空 `""`。引擎在 `0x271f6a` 将 `g_bone_count` 置 `0`，导致 `gpucloth_solver.rs:549-591` 跳过骨骼矩阵加载，直接读取**未初始化的 `gs_global_buffer[39..41]` 垃圾共享内存**引发首帧炸裂！必须设为 `"empire_helmet_g"`（非蒙皮枪缨保持 `bones=0` + 无 `skinning` 标志则走 `#else` 路径，不受此影响）。
2. **`counts[1] == CLOTH.V` 且（蒙皮时）`counts[4] == CLOTH.V`**
   - 焊接渲染顶点数（如 `1134`）与焊接后模拟顶点数（如 `719`）一旦撕裂，会导致 `global_cloth_positions` 与 `cooked_cloth_data` 步长错配。最稳妥方案是按拓扑重排使 `counts[1] == counts[3] == counts[4] == CLOTH.V`，并通过跨 UV 缝非零长度桥接约束防止裂片。
3. **DSATUR 图着色 0 顶点碰撞 + 过滤双静态除零约束**
   - `gpucloth_solver.rs:405-443` 的 `solve_constraint_range2` 仅在每个 `constraint_set` **外**调用 `DeviceMemoryBarrierWithGroupSync()`，组内由最多 1,024 个线程无锁并发读写 `current_positions`。把上千条约束塞进 1 个 `constraint_set` 必然造成并发写撕裂与能量爆炸；
   - 同时 `satisfy_constraint2`（`gpucloth_solver.rs:303`）分母计算 `/ (v1.w + v2.w)`，若存在两端皆为静态锚点（`u < S && v < S`）的约束，会产生 `Inf/NaN` 写入位置缓冲！原生 `239/239` 段双静态约束全部为 **`0`**；
   - 必须使用 **DSATUR 图着色** 把全部活跃约束与动态三角分别拆分为多个 **`constraint_sets` 与 `dummy_particle_sets`**，确保每组内共享顶点碰撞数严格为 **`0`**。
4. **`vertex_area_sums` 必须是面积和倒数**
   - `gpucloth_solver.rs:1039-1043` 计算 `decoded_normals += face_normal * (face_area * vertex_areas)`。误写入面积本身（`10⁻⁶ ~ 10⁻³`）会把累加值缩小 `10⁶–10⁹` 倍导致法线坍缩为零向量；正确公式为 **`1.0 / max(sum_incident_face_area(v), 1e-6)`**（落在 `[1e1, 1e6]` 原生量级）。
5. **非零 32 位 `hash` + 合理 `N <= S` + 0 字节回环**
   - 仅将包含至少 1 个自由顶点的动态三角写入 `virtual_particle_triangles`，并设置 `N <= S`，防止静态顶点的法线在未清零状态下被重复累加。

![头盔白缨真 GPU 布料锚定热力图与冷解包审计](../showcase/07-helmet-plume-cloth.jpg)

---

## 3. `sver = 0` (24 B) vs `sver >= 1` (32 B)：`rglBuffer::read_void overrun` 精准破案

修复上述 5 项不变量后，大地图仍报出一次精准异常：
```text
ERROR: rglBuffer::read_void overrun (len=476834964 remaining=43320)
```

反汇编 `TaleWorlds.Native.dll` 的 TPAC 段工厂表（`0xa75de0` → 反序列化函数 `0x6adc0` RVA `0x6ae9a`）揭示了一个极其隐蔽的 **TPAC 段头版本号坑**：

```text
0x6ae9a: cmp ebx, 1    ; ebx = 69 字节 TPAC 段头中的 seg[6] (sver)
         jae 0x6af80
```

- **`sver == 0`**：走旧版 `Constraint_set_v0` 分支，每个 `constraint_set` 只读 **24 字节（6 × `int32`）**；
- **`sver >= 1`**：走新版分支，每个 `constraint_set` 读 **32 字节（8 × `int32`）**。

对照游戏原生 `Native` / `SandBoxCore` 包，**`404 / 404` 个原生 `CLOTH` 段全部写入 `sver == 1`**。而我们的构建脚本虽然在载荷里写了 32 字节的新版 `Constraint_set`（`layout="v2"`），却把 TPAC 段头里的 `sver` 留成了默认 `0`！

**字节级现场精确复现**：在 `cwd_zhaoyun_v4_horse_mane`（`9` 个 `constraint_sets`、载荷 `74,820 B`）中，引擎按 `9 × 24` 少读了 **`9 × 8 = 72 B`**，流指针错位至偏移 `31,496`（剩余 `74,820 - 31,500 = 43,320 B`），恰好把错位处的 `0x471AFBA5`（`1,192,950,565`）当成数组长度乘以 4 截断成 `uint32`：**`(1192950565 * 4) & 0xFFFFFFFF = 476,834,964`**，与崩溃日志逐位吻合！

**永久拦截规则**：[verify_deploy.py](../code/python/verify_deploy.py) 已增加原生顺序流读取验证与强制断言：`sver == 1` 必须严格绑定 `layout="v2"`，严禁使用容错 `layout="auto"` 掩盖段头版本错配。

---

## 4. `MountVisualCreator.AddMountMesh` `<AdditionalMeshes>` 同槽覆盖避坑

在配置战马动态马鬃与马尾时，切勿把两项都放进 `<Horse><AdditionalMeshes>`：

- 反编译 `TaleWorlds.MountAndBlade.View.dll` 的 `MountVisualCreator.AddMountMesh` 发现，引擎遍历 `AdditionalMeshesNameList` 时反复给**同一个局部变量 `horseManeMesh`** 赋值！放两个 `<Mesh>` 只会导致第二个把第一个静态覆盖丢弃；
- **正确组织方式**（100% 对齐原生 `horse_brown`）：
  1. 把动态马尾（LOD0 5 个带 `CLOTH` 的子网格 + LOD1–5，带 `color_flags=['horse_tail']`）**直接合体进马身主 `GEOMETRY`**（`skeleton='horse_body'`），还能天然受马铠 `RemoveMeshesWithTag("horse_tail")` 控制；
  2. `<AdditionalMeshes>` 中**仅保留唯一一项**动态马鬃 `cwd_zhaoyun_v4_horse_mane`（`skeleton='horse_neck_head'`）；
  3. 同步确保 `hair_shader_aniso` 使用的法线贴图 `_n` 为 **`BC7` + `dont_degrade` + `alpha_type='none'`**（无损对标原生 `hair_shift`）。
