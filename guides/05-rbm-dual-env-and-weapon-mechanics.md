# 05 · RBM v4.8.3 深度适配与双环境自适应 C# 补丁指南

> **Realistic Battle Mod (RBM)** 接管了 Bannerlord 的几乎全部战斗公式。如果一套单网格自定义武器/防具直接沿用原版 XML 数值进入 RBM，会出现“单网格破甲腰斩 73%、弓箭伤害只剩 4%、拉弓慢如蜗牛、马铠重达 85 kg 拖垮马速”等灾难。本文系统梳理 RBM v4.8.3 的底层机制，并展示如何用一份**零硬性 Harmony 依赖、纯原版/RBM 双环境自适应**的 C# 模块（[Grant.cs](../code/csharp/Grant.cs)）彻底解决。

---

## 1. 单网格近战武器的 `DamageFactor = 0.40` 陷阱

对 `TaleWorlds.Core.WeaponComponentData.Deserialize` 与 `RBMCombat.dll` 反编译实测，非锻造单网格 `<Item>`（如一体雕塑长枪、单网格手半剑）在进游戏时会触发 4 个隐蔽硬编码：

1. **`SetDamageFactors()` 按 `SwingDamageType` 硬赋值（连刺击也受牵连）**：
   - `Cut → 0.40`、`Pierce → 0.32`、`Blunt → 0.80`；
   - 而 RBM `DamageRework` 计算破甲门槛为 `armorThreshold = armor × weaponTypeFactor / √DamageFactor`，且**完全忽略 XML 里的 `swing_damage` / `thrust_damage`**！
   - 对 100 护甲而言：RBM 顶级锻造剑（`SDF = 1.20–1.40`）破甲需动能 `296–320`；单网格剑被硬赋 `0.40` 后，所需动能暴涨至 **`553`**（破甲难度飙升 **+73%~+87%**，砍重甲如同刮痧）。
2. **`TotalInertia = Weight × 0.05f`**：
   - 3.10 m 长枪单网格默认惯性仅 `0.14`（真实长柄约 `1.15–1.45`），导致 `CalculateStrikeMagnitudeForSwing` 分母 `d² / I` 畸大，枪尖挥砍动能被压扁；手半剑默认 `0.065`（真实约 `0.21–0.26`）。
3. **`CenterOfMass = WeaponLength × 0.5 × 0.01`**：忽略 XML 标量，强行把重心放回几何中点。
4. **`Handling` 直接抄写 `ThrustSpeed`**：忽略 `weapon_balance`。

---

## 2. `Items.xsd` 单 `<Weapon>` 约束与运行时 `AddWeapon` 注入

### 为什么不能在 XML 里给单网格写多个 `<Weapon>`？

实测 Bannerlord 1.5.7 的 `XmlSchemas\Items.xsd`（L25 `<xs:choice>` 与 L275 `<xs:element name="Weapon" minOccurs="0" maxOccurs="1">`）**严格禁止 `<ItemComponent>` 下出现 2 个及以上 `<Weapon>`**：

```text
Error: The element 'ItemComponent' has invalid child element 'Weapon'.
```

原生所有多模式武器（手半剑单/双手、骑枪冲刺）都不是靠 XML 写多个 `<Weapon>`，而是通过公开 API **`WeaponComponent.AddWeapon(WeaponComponentData, ItemModifierGroup)`** 在运行时注册副模式！

### 工程解法：XML 保 0 错误 + 启动幂等注入

- [zhaoyun_items.xml](../code/xml/zhaoyun_items.xml) 中每个近战武器仅保留**模式 0 主 `<Weapon>`**（严格 **0 Errors, 0 Warnings** 通过 `Items.xsd`）；
- [Grant.cs](../code/csharp/Grant.cs) 在 `OnGameInitializationFinished`（覆盖新档、读档、自定义战斗）与 `OnSessionLaunched` 中按 `ItemUsage` 幂等检查，调用 `WeaponComponent.AddWeapon(...)` 注入：
  - **龙胆亮银枪（M4 三模式）**：模式 0 双手可刺可挥 → 模式 1 `polearm_couch`（骑枪冲刺） → 模式 2 `onehanded_polearm_block_long_rshield_thrust`（单手配盾刺）；
  - **青釭剑（S3 手半剑双模式）**：模式 0 `onehanded_block_shield_swing_thrust` → 模式 1 `twohanded_block_swing_thrust`（按 `X` 切双手重斩 `124/82`）。

---

## 3. RBM 弓箭、拉弓压速（`0.2×`）与马匹/护甲规则

### 3.1 弓箭换算规则与拉弓压速陷阱

1. **弓的 `missile_speed` = 拉弓磅数（lb）**，`E = 0.5 × (lb × 4.448) × 0.635 × η`（复合弓 `bow` 效率 `η = 0.90`，高于长弓 `0.835`），且 RBM 在 `effectiveSkill < bow.MissileSpeed + 9` 时收弓强制卸箭（若希望无门槛可直接设 `difficulty="0"` 或按技能适配）。
2. **箭的 `thrust_damage` = 百分制倍率**：公式为 `arrow.ThrustDamage × 0.01 × ½ m v²`。原版箭常见的 `thrust_damage="4"` 在 RBM 下只剩 **4% 伤害**（射 50 锁甲仅 `0.3` 伤）；重锥形破甲箭需设为 `95g / 115–130P`。
3. **RBM 弓拉弓 `0.2×` 压速效应**：RBMCombat 对弓的拉弓速度会在内部按 **`thrust_speed × 0.2`** 量级缩放（导致原本适合原版的 `thrust_speed = 88–106` 在实机里拉弓极慢）；将 XML 中的 `thrust_speed` 提高至 **`220`**（对应换算后约 `44` 档位手感）即可恢复轻快连射体验，同时在纯原版检测到无 RBM 时由 DLL 自动降回 `106`。

### 3.2 护甲分部位与坐骑 500 kg 分水岭

- **头盔**：`head_armor`=颅顶，`body_armor`=面部（`Face hit!`），`arm_armor`=颈部；
- **身甲**：`body_armor`=胸腹，`arm_armor`=颈/肩/下肩，**`leg_armor` 占腿防 50%**（与战靴各一半）；
- **`material_type="Plate"` 特权**：钝击减伤系数 `0.8×`（锁甲高达 `1.2×`），且面对穿刺箭矢时**不会被减半有效护甲**；
- **坐骑 `500 kg` 红线**：RBM `HorseChanges` 在 `horseWeight > 500 kg` 时基础限速从 `10 m/s` 骤降至 `8 m/s`，且冲撞伤害改由总重计算。设定战马 `weight="495"` + 轻量化全甲马铠 `weight="22.0"`（4 部位全填），即可兼顾重冲撞与极速。

---

## 4. 双环境自适应架构 & 无硬 Harmony 依赖反射特技

为了让玩家无论是否安装 RBM / Harmony，都能**同一个包直接启动绝不崩溃**，[Grant.cs](../code/csharp/Grant.cs) 采用三层无依赖设计：

### 4.1 动态探测 RBM 运行状态（`RbmDetector.Detect`）

1. 扫描 `AppDomain.CurrentDomain.GetAssemblies()`，优先查找 `RBMConfig` 并反射读取 `RBMConfig.RBMConfig.rbmCombatEnabled`（精准感知玩家在菜单里手动开关 RBM Combat）；
2. 若未找到则回退检查 `RBMCombat` / `RBM` 程序集；
3. **RBM 激活时**：反射注入真实 `SwingDamageFactor / ThrustDamageFactor / TotalInertia / CenterOfMass / Handling / SweetSpotReach`；
4. **纯原版时**：自动将 RBM 磅数/百分制弓箭（`MS=205, TDmg=100, TSpd=220` + 箭 `130P`）换算为原版 T6 数值（`MS=100, TDmg=96, TSpd=106, AmmoLim=1` + 箭 `7P / 0.05kg`），防止原版出现一箭 200+ 伤。

### 4.2 零硬引用反射 `0Harmony` 实现武器特技

青釭剑「削铁如泥」特技在 C# 工程中**不添加 `0Harmony.dll` 或 `MonoMod` 编译引用**，编译产物仅依赖游戏自带 `TaleWorlds.*.dll`：

- 静态标志层（纯原版也生效）：单/双手模式补 `WeaponFlags.BonusAgainstShield`，双手模式额外补 `WeaponFlags.CanCrushThrough`；
- 反射挂载层：运行时检测已加载的 `0Harmony` 程序集（如游戏启用了 Harmony/ButterLib/RBM），反射调用 `Harmony.Patch` 挂载两个补丁（未装 Harmony 时自动写日志跳过）：
  - **Prefix `MissionCombatMechanicsHelper.ComputeBlowDamage`**：校验 `AttackerWeapon == cwd_zhaoyun_sword` 且非友军/自伤后，将参与护甲减免的 `attackInformation.ArmorAmountFloat *= 0.60f`（无视 40% 有效护甲）；
  - **Postfix `MissionCombatMechanicsHelper.ComputeBlowDamageOnShield`**：将最终盾伤 `inflictedDamage *= 1.6f`。

> **部署校验**：[verify_deploy.py](../code/python/verify_deploy.py) 会自动检查编译出的三路 `bin/` DLL 没有任何 `0Harmony` / `MonoMod` / `Mono.Cecil` 程序集引用，确保纯原版环境 100% 安全启动。
