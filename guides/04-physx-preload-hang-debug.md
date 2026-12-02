# 04 · 进战场 100% 单核死循环（`PhysicsShape.ProcessPreloadQueue`）排错实录

> 典型症状：主菜单、大地图、甚至背包界面都能正常打开，但**一旦点击进入战场（或遭遇战加载）就永久卡死在加载画面**，任务管理器显示游戏进程稳定占满 **1 个 CPU 核心（单核 100%）**，且没有崩溃弹窗或转储文件。本文记录该问题的底层机制与秒级静态排查方法。

---

## 1. 问题表象与误判陷阱

在 Mod 集成测试中，遇到“进战场卡死在加载界面、进程不崩溃但单核 100% 死循环”时，开发者最容易误判为：
- 战场地形或脚本死循环；
- 某件装备高模面数过多导致渲染卡顿；
- 动态布料或材质着色器编译卡死。

事实上，如果在主菜单自定义战斗或大地图开战前**没有触发战场物理预加载**，这些问题完全不会暴露；一旦进入战场，引擎会同步预加载当前参战单位携带的所有武器/盾牌/投射物刚体碰撞形体（`PHYSICS_BODY`，即 `bo_*`）。

---

## 2. 底层根因：`PhysicsShape.ProcessPreloadQueue` 回调计数缺口

在 Bannerlord `1.5.7` 中，物品 XML 里的两个属性会引用 TPAC 中的 `PHYSICS_BODY` 资产（类型 GUID `e8528e0e-64b6-4e61-bae0-7569c0452aea`）：

- `body_name="bo_..."`（武器本体掉地/格挡碰撞体）
- `holster_body_name="bo_..."`（佩挂/箭袋碰撞体）

### 一个完整的 `PHYSICS_BODY` 必须包含 3 个非空段

通过只读扫描 `Native/AssetPackages/core_game.tpac` 等原生包发现，Bannerlord 1.5.7 的每个合法 `PHYSICS_BODY` 资产下必须完整包含以下 **3 个 DataSegment**：

| 序号 | Segment Type GUID | 作用说明 |
|---:|---|---|
| 1 | `86a5d575-5dc1-4542-a52f-3865aa8fb4fa` | 物理形体基础元数据（Shape metadata / base） |
| 2 | `df27d12f-d074-45b8-a4ed-8068c0f4988d` | **Cooked PhysX 段 A** |
| 3 | `8283cbbb-3a79-40ea-aead-7f5a2ceb747f` | **Cooked PhysX 段 B** |

### 为什么缺少后两段会造成主线程无限死循环？

在进战场预加载阶段，引擎调用 `PhysicsShape.ProcessPreloadQueue` 批量提交异步 PhysX 形体反序列化任务，并维护一对计数器：

```text
submitted_count += 1   // 提交预加载任务
...
// 正常完成时：completed_count += 1
// 循环等待条件：while (completed_count != submitted_count) { ... }
```

如果某个自定义 `bo_*`（例如部分第三方或早期自打包生成的 `bo_cwd_zhaoyun_sword`）在 TPAC 中**只写入了第 1 个基础元数据段 `86a5d575-...`，而缺失了后面两个 Cooked PhysX 段（`df27d12f-...` 与 `8283cbbb-...`）**：

1. 预加载队列依然递增了 `submitted_count`；
2. 解码路径检测到 PhysX cooked 数据缺失后报错/早退，**未能递增 `completed_count`**；
3. 主线程在 `ProcessPreloadQueue` 中永久等待 `completed_count == submitted_count`，表现为**无弹窗、无报错、CPU 单核 100% 永久挂死**！

---

## 3. 最小修复与原生 `bo_*` 选型规范

### 3.1 直接复用 Native 标准碰撞体（零风险）

正如第 5 篇实证，**`body_name` 仅用于武器掉落地面刚体、盾牌阻挡与地面拾取检测，不参与近战挥刺 Hitbox 长度判定**（近战判定只看 XML `weapon_length`）。因此，绝大多数自定义武器无需冒险手工构造 Cooked PhysX 段，直接复用 Native 3/3 段齐全的标准 `bo_*` 即可：

| 武器类别 | 推荐 Native `bo_*` | 验证状态 |
|---|---|---|
| 单手剑 / 手半剑 | `bo_sword_one_handed`（或剑鞘 `bo_sword_f1_scabbard`） | 3/3 PhysX 段齐全 |
| 长枪 / 骑枪 | `bo_spear_b`（或 `bo_spear_d`） | 3/3 PhysX 段齐全 |
| 战弓 | `bo_shortbow_f` / `bo_shortbow_b` | 3/3 PhysX 段齐全 |
| 单支箭 / 箭袋 | `bo_capsule_arrow` / `bo_arrow_bl_a_quiver` | 3/3 PhysX 段齐全 |

> **附带注意**：非盾牌物品不要保留 `recalculate_body="false"`（该属性主要服务于盾牌碰撞体覆盖规则），清理后可避免无谓的形体校验歧义。

---

## 4. 自动化防回归强校验（离线秒级拦截）

不要等进游戏加载战场才发现卡死！本仓库的 [verify_deploy.py](../code/python/verify_deploy.py) 已内置了 **PhysX 三段完整度强校验**：

```python
REQUIRED_PHYSICS_SEGMENTS = (
    "86a5d575-5dc1-4542-a52f-3865aa8fb4fa",  # shape metadata / base
    "df27d12f-d074-45b8-a4ed-8068c0f4988d",  # cooked PhysX segment A
    "8283cbbb-3a79-40ea-aead-7f5a2ceb747f",  # cooked PhysX segment B
)

# 扫描所有 XML <Item> 的 body_name 与 holster_body_name：
# 1) 必须在 Mod + Native/SandBoxCore TPAC 中解析命中；
# 2) 命中的 PHYSICS_BODY 资产必须 3/3 段全部存在且 actual_size > 0！
```

在每次部署或修改 XML / TPAC 后运行一次静态检查，即可在 1 秒内提前拦截全部 `ProcessPreloadQueue` 死循环隐患。
