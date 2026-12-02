// ChangshanWhiteDragon - v0.6.0 R1 auto grant & dual-environment RBM adaptive patch
// 功能：
// 1. 保留原有幂等自动发放逻辑（读档/开新档自动把缺失的 cwd_zhaoyun_* 放入玩家主队伍物品栏）。
// 2. 启动/加载会话时通过 WeaponComponent.AddWeapon 安全补全 M4 龙胆亮银枪三模式与 S3 青釭剑单双手双模式
//    （使 XML 保持单主 <Weapon> 以 100% 严格通过游戏 XmlSchemas\Items.xsd 0 报错校验，同时兼容多 <Weapon> XML）。
// 3. 运行时自动检测 RBM / RBMCombat 是否启用：
//    - RBM 激活：反射修正单网格 cwd_zhaoyun_lance（TDF=1.85, SDF=1.65, 惯性 1.15 / 重心 1.15 / 操控 100）与
//      cwd_zhaoyun_sword（SDF=2.10, TDF=1.65, 惯性 0.21 / 重心 0.40 / 操控 110），覆盖全部攻击模式，根治 0.40 单网格陷阱。
//    - 纯原版（未启用 RBM）：将 cwd_zhaoyun_bow 与 cwd_zhaoyun_arrows 从 RBM 磅数/百分制自动换算为原版 v0.5.1 数值
//      （difficulty=0 无技能要求），并同步修正近战单网格惯性/重心/操控。
// 4. 所有检测状态与每件装备/模式补丁前后数值均写入 cwd_grant.log 便于实机核验。
// 5. v0.6.0 青釭剑「削铁如泥」方案 3（仅作用于 cwd_zhaoyun_sword）：
//    - 单手/双手模式补 WeaponFlags.BonusAgainstShield，双手模式额外补 WeaponFlags.CanCrushThrough；
//    - 运行时反射已加载的 0Harmony（不硬引用，纯原版无依赖也能启动）挂载两个补丁：
//        Prefix  ComputeBlowDamage            -> 参与护甲减免的 ArmorAmountFloat *= 0.60（无视 40% 有效护甲）
//        Postfix ComputeBlowDamageOnShield    -> 最终盾伤 *= 1.6（叠加在 BonusAgainstShield 之上）
//      两个补丁均校验 AttackerWeapon.Item.StringId == cwd_zhaoyun_sword，并排除友军/自身；
//      所有入口 try/catch，反射或挂载失败只写日志，绝不崩游戏。

using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text;
using TaleWorlds.CampaignSystem;
using TaleWorlds.CampaignSystem.Party;
using TaleWorlds.CampaignSystem.Roster;
using TaleWorlds.Core;
using TaleWorlds.Library;
using TaleWorlds.MountAndBlade;

namespace ChangshanWhiteDragon
{
    public class SubModule : MBSubModuleBase
    {
        protected override void OnGameStart(Game game, IGameStarter gameStarter)
        {
            try
            {
                if (game == null || game.GameType == null) return;
                CampaignGameStarter starter = gameStarter as CampaignGameStarter;
                if (starter == null) return;
                starter.AddBehavior(new GrantBehaviour());
            }
            catch (Exception e)
            {
                Log.Write("OnGameStart failed: " + e);
            }
        }

        public override void OnGameInitializationFinished(Game game)
        {
            base.OnGameInitializationFinished(game);
            try
            {
                EquipmentPatcher.ApplyForGame(game, "OnGameInitializationFinished");
            }
            catch (Exception e)
            {
                Log.Write("OnGameInitializationFinished patch failed: " + e);
            }
        }
    }

    internal static class Log
    {
        private static readonly Encoding Utf8NoBom = new UTF8Encoding(false);

        private static string FilePath
        {
            get
            {
                string dir = Path.GetDirectoryName(typeof(Log).Assembly.Location);
                return Path.Combine(dir, "cwd_grant.log");
            }
        }

        public static void Write(string line)
        {
            try
            {
                Debug.Print("[CWD] " + line);
                File.AppendAllText(
                    FilePath,
                    DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture) + "  " + line + Environment.NewLine,
                    Utf8NoBom);
            }
            catch (Exception)
            {
                // 日志写不出来就算了，绝不影响游戏
            }
        }
    }

    internal sealed class RbmDetectionResult
    {
        public bool IsActive;
        public string Detail;

        public RbmDetectionResult(bool isActive, string detail)
        {
            IsActive = isActive;
            Detail = detail;
        }
    }

    internal static class RbmDetector
    {
        public static RbmDetectionResult Detect()
        {
            Assembly rbmConfigAsm = null;
            Assembly rbmCombatAsm = null;
            Assembly rbmCoreAsm = null;
            List<string> foundNames = new List<string>();

            try
            {
                Assembly[] loaded = AppDomain.CurrentDomain.GetAssemblies();
                for (int i = 0; i < loaded.Length; i++)
                {
                    Assembly asm = loaded[i];
                    if (asm == null) continue;
                    string shortName = asm.GetName().Name;
                    if (string.Equals(shortName, "RBMConfig", StringComparison.OrdinalIgnoreCase))
                    {
                        rbmConfigAsm = asm;
                        foundNames.Add(shortName);
                    }
                    else if (string.Equals(shortName, "RBMCombat", StringComparison.OrdinalIgnoreCase))
                    {
                        rbmCombatAsm = asm;
                        foundNames.Add(shortName);
                    }
                    else if (string.Equals(shortName, "RBM", StringComparison.OrdinalIgnoreCase))
                    {
                        rbmCoreAsm = asm;
                        foundNames.Add(shortName);
                    }
                }

                if (rbmConfigAsm != null)
                {
                    Type cfgType = rbmConfigAsm.GetType("RBMConfig.RBMConfig", false);
                    if (cfgType != null)
                    {
                        FieldInfo fi = cfgType.GetField("rbmCombatEnabled", BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static);
                        if (fi != null && fi.FieldType == typeof(bool))
                        {
                            bool combatEnabled = (bool)fi.GetValue(null);
                            string detail = string.Format(
                                CultureInfo.InvariantCulture,
                                "source=RBMConfig.rbmCombatEnabled({0}) assemblies=[{1}]",
                                combatEnabled ? "true" : "false",
                                string.Join(",", foundNames.ToArray()));
                            return new RbmDetectionResult(combatEnabled, detail);
                        }
                    }
                }

                if (rbmCombatAsm != null)
                {
                    return new RbmDetectionResult(
                        true,
                        "source=RBMCombatAssembly assemblies=[" + string.Join(",", foundNames.ToArray()) + "]");
                }

                if (rbmCoreAsm != null)
                {
                    return new RbmDetectionResult(
                        true,
                        "source=RBMAssembly assemblies=[" + string.Join(",", foundNames.ToArray()) + "]");
                }

                return new RbmDetectionResult(false, "source=none");
            }
            catch (Exception e)
            {
                return new RbmDetectionResult(false, "source=error(" + e.GetType().Name + ")");
            }
        }
    }

    internal static class EquipmentPatcher
    {
        private const string LANCE_ID = "cwd_zhaoyun_lance";
        private const string SWORD_ID = "cwd_zhaoyun_sword";
        private const string BOW_ID = "cwd_zhaoyun_bow";
        private const string ARROWS_ID = "cwd_zhaoyun_arrows";

        private const string LANCE_USAGE_COUCH = "polearm_couch";
        private const string LANCE_USAGE_1H_SHIELD = "onehanded_polearm_block_long_rshield_thrust";
        private const string SWORD_USAGE_2H = "twohanded_block_swing_thrust";

        // v0.5.1 + L3（310 cm, 2.20 kg）龙胆亮银枪物理与 RBM 因子目标值
        private const float LANCE_RBM_TDF = 1.85f;
        private const float LANCE_RBM_SDF = 1.65f;
        private const float LANCE_INERTIA = 1.15f;
        private const float LANCE_COM = 1.15f;
        private const int LANCE_HANDLING = 100;
        private const float LANCE_SWEET_SPOT = 0.90f;

        // v0.5.1 + S3（128 cm, 1.10 kg）青釭剑物理与 RBM 因子目标值
        private const float SWORD_RBM_SDF = 2.10f;
        private const float SWORD_RBM_TDF = 1.65f;
        private const float SWORD_INERTIA = 0.21f;
        private const float SWORD_COM = 0.40f;
        private const int SWORD_HANDLING = 110;
        private const float SWORD_SWEET_SPOT = 0.88f;
        private const int SWORD_2H_SWING_DAMAGE = 124;
        private const int SWORD_2H_THRUST_DAMAGE = 82;

        // 纯原版（未启用 RBM）下霜弦弓与白羽箭的 v0.5.1 换算值（difficulty=0 无技能要求）
        private const int VANILLA_BOW_MISSILE_SPEED = 100;
        private const int VANILLA_BOW_THRUST_DAMAGE = 96;
        private const int VANILLA_BOW_THRUST_SPEED = 106;
        private const int VANILLA_BOW_SWING_SPEED = 98;
        private const int VANILLA_BOW_HANDLING = 104;
        private const int VANILLA_BOW_ACCURACY = 98;
        private const short VANILLA_BOW_AMMO_LIMIT = 1;
        private const int VANILLA_BOW_DIFFICULTY = 0;

        private const int VANILLA_ARROWS_THRUST_DAMAGE = 7;
        private const int VANILLA_ARROWS_MISSILE_SPEED = 10;
        private const float VANILLA_ARROWS_WEIGHT = 0.05f;

        private static readonly BindingFlags PropFlags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;

        private static readonly PropertyInfo PropWeaponDescriptionId = typeof(WeaponComponentData).GetProperty("WeaponDescriptionId", PropFlags);
        private static readonly PropertyInfo PropSwingDamageFactor = typeof(WeaponComponentData).GetProperty("SwingDamageFactor", PropFlags);
        private static readonly PropertyInfo PropThrustDamageFactor = typeof(WeaponComponentData).GetProperty("ThrustDamageFactor", PropFlags);
        private static readonly PropertyInfo PropTotalInertia = typeof(WeaponComponentData).GetProperty("TotalInertia", PropFlags);
        private static readonly PropertyInfo PropCenterOfMass = typeof(WeaponComponentData).GetProperty("CenterOfMass", PropFlags);
        private static readonly PropertyInfo PropCenterOfMass3D = typeof(WeaponComponentData).GetProperty("CenterOfMass3D", PropFlags);
        private static readonly PropertyInfo PropHandling = typeof(WeaponComponentData).GetProperty("Handling", PropFlags);
        private static readonly PropertyInfo PropSweetSpotReach = typeof(WeaponComponentData).GetProperty("SweetSpotReach", PropFlags);
        private static readonly PropertyInfo PropMissileSpeed = typeof(WeaponComponentData).GetProperty("MissileSpeed", PropFlags);
        private static readonly PropertyInfo PropThrustDamage = typeof(WeaponComponentData).GetProperty("ThrustDamage", PropFlags);
        private static readonly PropertyInfo PropThrustSpeed = typeof(WeaponComponentData).GetProperty("ThrustSpeed", PropFlags);
        private static readonly PropertyInfo PropSwingSpeed = typeof(WeaponComponentData).GetProperty("SwingSpeed", PropFlags);
        private static readonly PropertyInfo PropAccuracy = typeof(WeaponComponentData).GetProperty("Accuracy", PropFlags);
        private static readonly PropertyInfo PropMaxDataValue = typeof(WeaponComponentData).GetProperty("MaxDataValue", PropFlags);

        private static readonly PropertyInfo PropItemWeight = typeof(ItemObject).GetProperty("Weight", PropFlags);
        private static readonly PropertyInfo PropItemDifficulty = typeof(ItemObject).GetProperty("Difficulty", PropFlags);

        private static WeakReference _lastPatchedGame;

        public static void ApplyForGame(Game game, string trigger)
        {
            // Mount once per process even if 0Harmony finished loading after the first game init.
            SwordTraitPatcher.EnsureMounted();

            if (game == null || game.ObjectManager == null) return;

            if (_lastPatchedGame != null && object.ReferenceEquals(_lastPatchedGame.Target, game))
            {
                return;
            }

            RbmDetectionResult detection = RbmDetector.Detect();
            Log.Write(string.Format(
                CultureInfo.InvariantCulture,
                "rbm_detected={0} trigger={1} ({2})",
                detection.IsActive ? "true" : "false",
                trigger,
                detection.Detail));

            ItemObject lance = game.ObjectManager.GetObject<ItemObject>(LANCE_ID);
            ItemObject sword = game.ObjectManager.GetObject<ItemObject>(SWORD_ID);
            ItemObject bow = game.ObjectManager.GetObject<ItemObject>(BOW_ID);
            ItemObject arrows = game.ObjectManager.GetObject<ItemObject>(ARROWS_ID);

            EnsureLanceModes(lance);
            EnsureSwordModes(sword);
            SwordTraitPatcher.Apply(sword);

            if (detection.IsActive)
            {
                PatchMeleeForRbm(lance, "TwoHandedPolearm", LANCE_RBM_SDF, LANCE_RBM_TDF, LANCE_INERTIA, LANCE_COM, LANCE_HANDLING, LANCE_SWEET_SPOT);
                PatchMeleeForRbm(sword, "OneHandedBastardSword", SWORD_RBM_SDF, SWORD_RBM_TDF, SWORD_INERTIA, SWORD_COM, SWORD_HANDLING, SWORD_SWEET_SPOT);
                LogRangedKeptForRbm(bow, arrows);
            }
            else
            {
                PatchMeleePhysicsForVanilla(lance, "TwoHandedPolearm", LANCE_INERTIA, LANCE_COM, LANCE_HANDLING, LANCE_SWEET_SPOT);
                PatchMeleePhysicsForVanilla(sword, "OneHandedBastardSword", SWORD_INERTIA, SWORD_COM, SWORD_HANDLING, SWORD_SWEET_SPOT);
                PatchBowForVanilla(bow);
                PatchArrowsForVanilla(arrows);
            }

            _lastPatchedGame = new WeakReference(game);
        }

        private static bool HasUsage(ItemObject item, string usage)
        {
            if (item == null || item.Weapons == null) return false;
            for (int i = 0; i < item.Weapons.Count; i++)
            {
                WeaponComponentData w = item.Weapons[i];
                if (w != null && string.Equals(w.ItemUsage, usage, StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
            return false;
        }

        private static void EnsureLanceModes(ItemObject lance)
        {
            if (lance == null || lance.WeaponComponent == null || lance.Weapons == null || lance.Weapons.Count == 0)
            {
                Log.Write("EnsureLanceModes skipped: item missing (" + LANCE_ID + ")");
                return;
            }

            WeaponComponent wc = lance.WeaponComponent;
            WeaponComponentData primary = lance.Weapons[0];

            if (!HasUsage(lance, LANCE_USAGE_COUCH))
            {
                WeaponFlags couchFlags = WeaponFlags.MeleeWeapon | WeaponFlags.WideGrip;
                WeaponComponentData couch = new WeaponComponentData(lance, WeaponClass.TwoHandedPolearm, couchFlags);
                couch.Init(
                    "TwoHandedPolearm_Couchable",
                    string.IsNullOrEmpty(primary.PhysicsMaterial) ? "wood_weapon" : primary.PhysicsMaterial,
                    LANCE_USAGE_COUCH,
                    DamageTypes.Pierce,
                    DamageTypes.Blunt,
                    primary.BodyArmor,
                    primary.WeaponLength,
                    primary.WeaponBalance,
                    LANCE_INERTIA,
                    LANCE_COM,
                    LANCE_HANDLING,
                    primary.SwingDamageFactor,
                    primary.ThrustDamageFactor,
                    0,
                    primary.PassbySoundCode ?? "",
                    100,
                    0,
                    MatrixFrame.Identity,
                    WeaponClass.Undefined,
                    LANCE_SWEET_SPOT,
                    primary.SwingSpeed,
                    0,
                    primary.ThrustSpeed,
                    primary.ThrustDamage,
                    Vec3.Zero,
                    WeaponComponentData.WeaponTiers.Special,
                    1);
                wc.AddWeapon(couch, wc.ItemModifierGroup);
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "mode added: {0} [{1}] class={2} usage={3} len={4}",
                    LANCE_ID,
                    lance.Weapons.Count - 1,
                    couch.WeaponClass,
                    couch.ItemUsage,
                    couch.WeaponLength));
            }

            if (!HasUsage(lance, LANCE_USAGE_1H_SHIELD))
            {
                WeaponFlags oneHandFlags = WeaponFlags.MeleeWeapon | WeaponFlags.WideGrip;
                WeaponComponentData oneHand = new WeaponComponentData(lance, WeaponClass.OneHandedPolearm, oneHandFlags);
                oneHand.Init(
                    "OneHandedPolearm",
                    string.IsNullOrEmpty(primary.PhysicsMaterial) ? "wood_weapon" : primary.PhysicsMaterial,
                    LANCE_USAGE_1H_SHIELD,
                    DamageTypes.Pierce,
                    DamageTypes.Blunt,
                    primary.BodyArmor,
                    primary.WeaponLength,
                    primary.WeaponBalance,
                    LANCE_INERTIA,
                    LANCE_COM,
                    LANCE_HANDLING,
                    primary.SwingDamageFactor,
                    primary.ThrustDamageFactor,
                    0,
                    primary.PassbySoundCode ?? "",
                    100,
                    0,
                    MatrixFrame.Identity,
                    WeaponClass.Undefined,
                    LANCE_SWEET_SPOT,
                    primary.SwingSpeed,
                    0,
                    primary.ThrustSpeed,
                    primary.ThrustDamage,
                    Vec3.Zero,
                    WeaponComponentData.WeaponTiers.Special,
                    1);
                wc.AddWeapon(oneHand, wc.ItemModifierGroup);
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "mode added: {0} [{1}] class={2} usage={3} len={4}",
                    LANCE_ID,
                    lance.Weapons.Count - 1,
                    oneHand.WeaponClass,
                    oneHand.ItemUsage,
                    oneHand.WeaponLength));
            }
        }

        private static void EnsureSwordModes(ItemObject sword)
        {
            if (sword == null || sword.WeaponComponent == null || sword.Weapons == null || sword.Weapons.Count == 0)
            {
                Log.Write("EnsureSwordModes skipped: item missing (" + SWORD_ID + ")");
                return;
            }

            WeaponComponent wc = sword.WeaponComponent;
            WeaponComponentData primary = sword.Weapons[0];

            if (!HasUsage(sword, SWORD_USAGE_2H))
            {
                WeaponFlags twoHandFlags = WeaponFlags.MeleeWeapon | WeaponFlags.NotUsableWithOneHand
                    | WeaponFlags.BonusAgainstShield | WeaponFlags.CanCrushThrough;
                WeaponComponentData twoHand = new WeaponComponentData(sword, WeaponClass.TwoHandedSword, twoHandFlags);
                int twoHandSwingDamage = SWORD_2H_SWING_DAMAGE;
                int twoHandThrustDamage = SWORD_2H_THRUST_DAMAGE;
                int twoHandSwingSpeed = primary.SwingSpeed > 3 ? primary.SwingSpeed - 3 : 113;

                twoHand.Init(
                    "TwoHandedSword",
                    string.IsNullOrEmpty(primary.PhysicsMaterial) ? "metal_weapon" : primary.PhysicsMaterial,
                    SWORD_USAGE_2H,
                    DamageTypes.Pierce,
                    DamageTypes.Cut,
                    primary.BodyArmor,
                    primary.WeaponLength,
                    primary.WeaponBalance,
                    SWORD_INERTIA,
                    SWORD_COM,
                    SWORD_HANDLING,
                    primary.SwingDamageFactor,
                    primary.ThrustDamageFactor,
                    0,
                    primary.PassbySoundCode ?? "",
                    100,
                    0,
                    MatrixFrame.Identity,
                    WeaponClass.Undefined,
                    SWORD_SWEET_SPOT,
                    twoHandSwingSpeed,
                    twoHandSwingDamage,
                    primary.ThrustSpeed,
                    twoHandThrustDamage,
                    Vec3.Zero,
                    WeaponComponentData.WeaponTiers.Special,
                    1);
                wc.AddWeapon(twoHand, wc.ItemModifierGroup);
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "mode added: {0} [{1}] class={2} usage={3} len={4}",
                    SWORD_ID,
                    sword.Weapons.Count - 1,
                    twoHand.WeaponClass,
                    twoHand.ItemUsage,
                    twoHand.WeaponLength));
            }
        }

        private static void PatchMeleeForRbm(
            ItemObject item,
            string primaryDescId,
            float targetSdf,
            float targetTdf,
            float targetInertia,
            float targetCom,
            int targetHandling,
            float targetSweetSpot)
        {
            if (item == null || item.Weapons == null || item.Weapons.Count == 0)
            {
                Log.Write("patch[RBM] skipped: item missing");
                return;
            }

            for (int i = 0; i < item.Weapons.Count; i++)
            {
                WeaponComponentData w = item.Weapons[i];
                if (w == null) continue;

                string before = FormatMeleeSnapshot(w);

                if (i == 0 && string.IsNullOrEmpty(w.WeaponDescriptionId))
                {
                    SetProp(PropWeaponDescriptionId, w, primaryDescId);
                }
                SetProp(PropSwingDamageFactor, w, targetSdf);
                SetProp(PropThrustDamageFactor, w, targetTdf);
                SetProp(PropTotalInertia, w, targetInertia);
                SetProp(PropCenterOfMass, w, targetCom);
                SetProp(PropCenterOfMass3D, w, new Vec3(0f, 0f, targetCom));
                SetProp(PropHandling, w, targetHandling);
                SetProp(PropSweetSpotReach, w, targetSweetSpot);

                string after = FormatMeleeSnapshot(w);
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "patch[RBM] {0}[{1}] ({2}/{3}): BEFORE({4}) -> AFTER({5})",
                    item.StringId,
                    i,
                    w.WeaponClass,
                    w.ItemUsage,
                    before,
                    after));
            }
        }

        private static void PatchMeleePhysicsForVanilla(
            ItemObject item,
            string primaryDescId,
            float targetInertia,
            float targetCom,
            int targetHandling,
            float targetSweetSpot)
        {
            if (item == null || item.Weapons == null || item.Weapons.Count == 0)
            {
                Log.Write("patch[Vanilla] skipped: melee item missing");
                return;
            }

            for (int i = 0; i < item.Weapons.Count; i++)
            {
                WeaponComponentData w = item.Weapons[i];
                if (w == null) continue;

                string before = FormatMeleeSnapshot(w);

                if (i == 0 && string.IsNullOrEmpty(w.WeaponDescriptionId))
                {
                    SetProp(PropWeaponDescriptionId, w, primaryDescId);
                }
                SetProp(PropTotalInertia, w, targetInertia);
                SetProp(PropCenterOfMass, w, targetCom);
                SetProp(PropCenterOfMass3D, w, new Vec3(0f, 0f, targetCom));
                SetProp(PropHandling, w, targetHandling);
                SetProp(PropSweetSpotReach, w, targetSweetSpot);

                string after = FormatMeleeSnapshot(w);
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "patch[Vanilla] {0}[{1}] ({2}/{3}): BEFORE({4}) -> AFTER({5})",
                    item.StringId,
                    i,
                    w.WeaponClass,
                    w.ItemUsage,
                    before,
                    after));
            }
        }

        private static void PatchBowForVanilla(ItemObject bow)
        {
            if (bow == null || bow.Weapons == null || bow.Weapons.Count == 0)
            {
                Log.Write("patch[Vanilla] skipped: item missing (" + BOW_ID + ")");
                return;
            }

            WeaponComponentData w = bow.Weapons[0];
            string before = string.Format(
                CultureInfo.InvariantCulture,
                "MS={0} TDmg={1} TSpd={2} SSpd={3} Hdl={4} Acc={5} AmmoLim={6} Diff={7}",
                w.MissileSpeed, w.ThrustDamage, w.ThrustSpeed, w.SwingSpeed, w.Handling, w.Accuracy, w.MaxDataValue, bow.Difficulty);

            SetProp(PropMissileSpeed, w, VANILLA_BOW_MISSILE_SPEED);
            SetProp(PropThrustDamage, w, VANILLA_BOW_THRUST_DAMAGE);
            SetProp(PropThrustSpeed, w, VANILLA_BOW_THRUST_SPEED);
            SetProp(PropSwingSpeed, w, VANILLA_BOW_SWING_SPEED);
            SetProp(PropHandling, w, VANILLA_BOW_HANDLING);
            SetProp(PropAccuracy, w, VANILLA_BOW_ACCURACY);
            SetProp(PropMaxDataValue, w, VANILLA_BOW_AMMO_LIMIT);
            SetProp(PropItemDifficulty, bow, VANILLA_BOW_DIFFICULTY);

            string after = string.Format(
                CultureInfo.InvariantCulture,
                "MS={0} TDmg={1} TSpd={2} SSpd={3} Hdl={4} Acc={5} AmmoLim={6} Diff={7}",
                w.MissileSpeed, w.ThrustDamage, w.ThrustSpeed, w.SwingSpeed, w.Handling, w.Accuracy, w.MaxDataValue, bow.Difficulty);

            Log.Write("patch[Vanilla] " + BOW_ID + ": BEFORE(" + before + ") -> AFTER(" + after + ")");
        }

        private static void PatchArrowsForVanilla(ItemObject arrows)
        {
            if (arrows == null || arrows.Weapons == null || arrows.Weapons.Count == 0)
            {
                Log.Write("patch[Vanilla] skipped: item missing (" + ARROWS_ID + ")");
                return;
            }

            WeaponComponentData w = arrows.Weapons[0];
            string before = string.Format(
                CultureInfo.InvariantCulture,
                "TDmg={0} MS={1} Stack={2} Weight={3:F3}",
                w.ThrustDamage, w.MissileSpeed, w.MaxDataValue, arrows.Weight);

            SetProp(PropThrustDamage, w, VANILLA_ARROWS_THRUST_DAMAGE);
            SetProp(PropMissileSpeed, w, VANILLA_ARROWS_MISSILE_SPEED);
            SetProp(PropItemWeight, arrows, VANILLA_ARROWS_WEIGHT);

            string after = string.Format(
                CultureInfo.InvariantCulture,
                "TDmg={0} MS={1} Stack={2} Weight={3:F3}",
                w.ThrustDamage, w.MissileSpeed, w.MaxDataValue, arrows.Weight);

            Log.Write("patch[Vanilla] " + ARROWS_ID + ": BEFORE(" + before + ") -> AFTER(" + after + ")");
        }

        private static void LogRangedKeptForRbm(ItemObject bow, ItemObject arrows)
        {
            if (bow != null && bow.Weapons != null && bow.Weapons.Count > 0)
            {
                WeaponComponentData w = bow.Weapons[0];
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "patch[RBM] {0}: kept XML RBM stats (MS={1} TDmg={2} TSpd={3} SSpd={4} Acc={5} AmmoLim={6} Diff={7})",
                    BOW_ID, w.MissileSpeed, w.ThrustDamage, w.ThrustSpeed, w.SwingSpeed, w.Accuracy, w.MaxDataValue, bow.Difficulty));
            }
            if (arrows != null && arrows.Weapons != null && arrows.Weapons.Count > 0)
            {
                WeaponComponentData w = arrows.Weapons[0];
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "patch[RBM] {0}: kept XML RBM stats (TDmg={1} MS={2} Stack={3} Weight={4:F3})",
                    ARROWS_ID, w.ThrustDamage, w.MissileSpeed, w.MaxDataValue, arrows.Weight));
            }
        }

        private static string FormatMeleeSnapshot(WeaponComponentData w)
        {
            return string.Format(
                CultureInfo.InvariantCulture,
                "SDF={0:F2} TDF={1:F2} Inertia={2:F3} CoM={3:F2} Hdl={4} Sweet={5:F2} SDmg={6} TDmg={7}",
                w.SwingDamageFactor,
                w.ThrustDamageFactor,
                w.TotalInertia,
                w.CenterOfMass,
                w.Handling,
                w.SweetSpotReach,
                w.SwingDamage,
                w.ThrustDamage);
        }

        private static void SetProp(PropertyInfo prop, object target, object value)
        {
            if (prop == null || target == null) return;
            MethodInfo setter = prop.GetSetMethod(true);
            if (setter != null)
            {
                setter.Invoke(target, new object[] { value });
            }
            else
            {
                prop.SetValue(target, value, null);
            }
        }
    }

    /// <summary>
    /// 青釭剑「削铁如泥」方案 3（仅作用于 cwd_zhaoyun_sword）：
    /// - 单手/双手模式补 BonusAgainstShield，双手模式额外补 CanCrushThrough；
    /// - 运行时反射已加载的 0Harmony（不硬引用），纯原版无 0Harmony 时静默跳过；
    /// - Prefix  ComputeBlowDamage          ：参与护甲减免的 ArmorAmountFloat *= 0.60；
    /// - Postfix ComputeBlowDamageOnShield  ：最终盾伤 *= 1.6（叠加在 BonusAgainstShield 之上）。
    /// 所有入口 try/catch，反射/挂载失败只写 cwd_grant.log，绝不崩游戏。
    /// </summary>
    internal static class SwordTraitPatcher
    {
        public const string SWORD_ID = "cwd_zhaoyun_sword";
        public const string SWORD_USAGE_2H = "twohanded_block_swing_thrust";
        public const float SWORD_ARMOR_IGNORE_RATIO = 0.60f;
        public const float SWORD_SHIELD_DAMAGE_MULT = 1.6f;
        public const string SWORD_TRAIT_FLAGS = "BonusAgainstShield|CanCrushThrough";
        public const string SWORD_TRAIT_HARMONY_ID = "cwd.changshan.sword.trait.v1";

        private const int HARMONY_PRIORITY = 900;
        private const int LOG_FIRST_N = 10;
        private const int LOG_EVERY_N = 200;

        private static bool _harmonyMounted;
        private static bool _harmonyMountAttempted;
        private static bool _harmonyUnavailableLogged;
        private static int _armorLogCount;
        private static int _shieldLogCount;

        public static void Apply(ItemObject sword)
        {
            try
            {
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "sword_trait spec: armor_retain={0:F2} shield_mult={1:F2} flags={2}",
                    SWORD_ARMOR_IGNORE_RATIO, SWORD_SHIELD_DAMAGE_MULT, SWORD_TRAIT_FLAGS));
                ApplyFlags(sword);
            }
            catch (Exception e)
            {
                Log.Write("sword_trait flags failed: " + e.GetType().Name + ": " + e.Message);
            }

            EnsureMounted();
        }

        public static void EnsureMounted()
        {
            try
            {
                MountHarmony();
            }
            catch (Exception e)
            {
                Log.Write("sword_trait harmony failed: " + e.GetType().Name + ": " + e.Message);
            }
        }

        private static void ApplyFlags(ItemObject sword)
        {
            if (sword == null || sword.Weapons == null || sword.Weapons.Count == 0)
            {
                Log.Write("sword_trait flags skipped: item missing (" + SWORD_ID + ")");
                return;
            }

            for (int i = 0; i < sword.Weapons.Count; i++)
            {
                WeaponComponentData w = sword.Weapons[i];
                if (w == null) continue;

                WeaponFlags before = w.WeaponFlags;
                WeaponFlags after = before | WeaponFlags.BonusAgainstShield;
                if (string.Equals(w.ItemUsage, SWORD_USAGE_2H, StringComparison.OrdinalIgnoreCase))
                {
                    after |= WeaponFlags.CanCrushThrough;
                }

                w.WeaponFlags = after;
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "sword_trait flags: {0}[{1}] usage={2} before={3} after={4}",
                    SWORD_ID, i, w.ItemUsage, before, after));
            }
        }

        private static void MountHarmony()
        {
            if (_harmonyMounted) return;
            if (_harmonyMountAttempted) return;

            Assembly harmonyAssembly = FindLoadedAssembly("0Harmony");
            if (harmonyAssembly == null)
            {
                if (!_harmonyUnavailableLogged)
                {
                    _harmonyUnavailableLogged = true;
                    Log.Write("sword_trait harmony=unavailable (0Harmony not loaded); flags remain active, armor/shield passive skipped");
                }
                return;
            }

            _harmonyMountAttempted = true;

            Type harmonyType = harmonyAssembly.GetType("HarmonyLib.Harmony", false);
            Type harmonyMethodType = harmonyAssembly.GetType("HarmonyLib.HarmonyMethod", false);
            if (harmonyType == null || harmonyMethodType == null)
            {
                Log.Write("sword_trait harmony=unavailable (HarmonyLib types missing)");
                return;
            }

            MethodInfo patchMethod = FindPatchMethod(harmonyType, harmonyMethodType);
            MethodInfo targetBlow = FindCombatMethod("ComputeBlowDamage");
            MethodInfo targetShield = FindCombatMethod("ComputeBlowDamageOnShield");
            MethodInfo prefixMethod = typeof(SwordTraitPatcher).GetMethod(
                "ComputeBlowDamage_Prefix", BindingFlags.Static | BindingFlags.NonPublic);
            MethodInfo postfixMethod = typeof(SwordTraitPatcher).GetMethod(
                "ComputeBlowDamageOnShield_Postfix", BindingFlags.Static | BindingFlags.NonPublic);

            if (patchMethod == null || targetBlow == null || targetShield == null
                || prefixMethod == null || postfixMethod == null)
            {
                Log.Write(string.Format(
                    CultureInfo.InvariantCulture,
                    "sword_trait harmony=unavailable patchMethod={0} blow={1} shield={2} prefix={3} postfix={4}",
                    patchMethod != null, targetBlow != null, targetShield != null,
                    prefixMethod != null, postfixMethod != null));
                return;
            }

            object harmony = Activator.CreateInstance(harmonyType, new object[] { SWORD_TRAIT_HARMONY_ID });
            object prefixHm = CreateHarmonyMethod(harmonyMethodType, prefixMethod, HARMONY_PRIORITY);
            object postfixHm = CreateHarmonyMethod(harmonyMethodType, postfixMethod, HARMONY_PRIORITY);
            if (prefixHm == null || postfixHm == null)
            {
                Log.Write("sword_trait harmony=unavailable (HarmonyMethod construction failed)");
                return;
            }

            bool blowPatched = InvokePatch(patchMethod, harmony, targetBlow, prefixHm, null);
            bool shieldPatched = InvokePatch(patchMethod, harmony, targetShield, null, postfixHm);
            _harmonyMounted = blowPatched && shieldPatched;

            Log.Write(string.Format(
                CultureInfo.InvariantCulture,
                "sword_trait harmony: mounted={0} blow={1} shield={2} id={3} priority={4}",
                _harmonyMounted, blowPatched, shieldPatched, SWORD_TRAIT_HARMONY_ID, HARMONY_PRIORITY));
        }

        private static Assembly FindLoadedAssembly(string shortName)
        {
            Assembly[] loaded = AppDomain.CurrentDomain.GetAssemblies();
            for (int i = 0; i < loaded.Length; i++)
            {
                Assembly asm = loaded[i];
                if (asm == null) continue;
                if (string.Equals(asm.GetName().Name, shortName, StringComparison.OrdinalIgnoreCase))
                {
                    return asm;
                }
            }
            return null;
        }

        private static MethodInfo FindCombatMethod(string name)
        {
            Type helper = typeof(Mission).Assembly.GetType(
                "TaleWorlds.MountAndBlade.MissionCombatMechanicsHelper", false);
            if (helper == null) return null;
            return helper.GetMethod(name, BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic);
        }

        private static MethodInfo FindPatchMethod(Type harmonyType, Type harmonyMethodType)
        {
            MethodInfo[] methods = harmonyType.GetMethods(BindingFlags.Instance | BindingFlags.Public);
            for (int i = 0; i < methods.Length; i++)
            {
                MethodInfo m = methods[i];
                if (!string.Equals(m.Name, "Patch", StringComparison.Ordinal)) continue;
                ParameterInfo[] ps = m.GetParameters();
                if (ps.Length < 4) continue;
                if (ps[0].ParameterType != typeof(MethodBase)) continue;
                if (ps[1].ParameterType != harmonyMethodType) continue;
                return m;
            }
            return null;
        }

        private static object CreateHarmonyMethod(Type harmonyMethodType, MethodInfo method, int priority)
        {
            ConstructorInfo[] ctors = harmonyMethodType.GetConstructors();
            for (int i = 0; i < ctors.Length; i++)
            {
                ConstructorInfo ctor = ctors[i];
                ParameterInfo[] ps = ctor.GetParameters();
                if (ps.Length < 2) continue;
                if (ps[0].ParameterType != typeof(MethodInfo)) continue;
                if (ps[1].ParameterType != typeof(int)) continue;

                object[] args = new object[ps.Length];
                args[0] = method;
                args[1] = priority;
                for (int j = 2; j < ps.Length; j++)
                {
                    args[j] = ps[j].HasDefaultValue ? ps[j].DefaultValue : null;
                }
                return ctor.Invoke(args);
            }

            object hm = Activator.CreateInstance(harmonyMethodType, new object[] { method });
            FieldInfo priorityField = harmonyMethodType.GetField(
                "priority", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic);
            if (priorityField != null) priorityField.SetValue(hm, priority);
            return hm;
        }

        private static bool InvokePatch(
            MethodInfo patchMethod, object harmony, MethodBase target, object prefix, object postfix)
        {
            try
            {
                ParameterInfo[] ps = patchMethod.GetParameters();
                if (ps.Length < 4)
                {
                    Log.Write("sword_trait harmony patch overload too short: " + ps.Length);
                    return false;
                }

                object[] args = new object[ps.Length];
                for (int i = 0; i < args.Length; i++) args[i] = null;
                args[0] = target;
                args[1] = prefix;
                args[2] = postfix;
                patchMethod.Invoke(harmony, args);
                return true;
            }
            catch (Exception e)
            {
                Exception inner = e.InnerException ?? e;
                Log.Write("sword_trait harmony patch failed target=" + target.Name
                          + ": " + inner.GetType().Name + ": " + inner.Message);
                return false;
            }
        }

        private static bool IsEligible(ref AttackInformation attackInformation)
        {
            if (attackInformation.IsAttackerAgentNull || attackInformation.IsVictimAgentNull) return false;
            if (attackInformation.IsFriendlyFire || attackInformation.IsVictimAgentSameWithAttackerAgent) return false;

            MissionWeapon weapon = attackInformation.AttackerWeapon;
            if (weapon.IsEmpty || weapon.Item == null) return false;
            return string.Equals(weapon.Item.StringId, SWORD_ID, StringComparison.OrdinalIgnoreCase);
        }

        private static bool ShouldLog(ref int counter)
        {
            counter++;
            return counter <= LOG_FIRST_N || (counter % LOG_EVERY_N) == 0;
        }

        private static bool ComputeBlowDamage_Prefix(ref AttackInformation attackInformation)
        {
            try
            {
                if (!IsEligible(ref attackInformation)) return true;

                float before = attackInformation.ArmorAmountFloat;
                if (before <= 0f) return true;

                attackInformation.ArmorAmountFloat = before * SWORD_ARMOR_IGNORE_RATIO;
                if (ShouldLog(ref _armorLogCount))
                {
                    Log.Write(string.Format(
                        CultureInfo.InvariantCulture,
                        "sword_trait armor_pierce: item={0} armor {1:F2}->{2:F2} (retain {3:F2})",
                        SWORD_ID, before, attackInformation.ArmorAmountFloat, SWORD_ARMOR_IGNORE_RATIO));
                }
            }
            catch (Exception e)
            {
                Log.Write("sword_trait armor_pierce failed: " + e.GetType().Name + ": " + e.Message);
            }
            return true;
        }

        private static void ComputeBlowDamageOnShield_Postfix(
            ref int inflictedDamage, ref AttackInformation attackInformation)
        {
            try
            {
                if (inflictedDamage <= 0) return;
                if (!IsEligible(ref attackInformation)) return;

                int before = inflictedDamage;
                inflictedDamage = (int)Math.Round(
                    before * SWORD_SHIELD_DAMAGE_MULT, MidpointRounding.AwayFromZero);
                if (ShouldLog(ref _shieldLogCount))
                {
                    Log.Write(string.Format(
                        CultureInfo.InvariantCulture,
                        "sword_trait shield_bonus: item={0} shield damage {1}->{2} (x{3:F2}, BonusAgainstShield kept)",
                        SWORD_ID, before, inflictedDamage, SWORD_SHIELD_DAMAGE_MULT));
                }
            }
            catch (Exception e)
            {
                Log.Write("sword_trait shield_bonus failed: " + e.GetType().Name + ": " + e.Message);
            }
        }
    }

    public class GrantBehaviour : CampaignBehaviorBase
    {
        private const string PREFIX = "cwd_zhaoyun_";
        private const string FLAG_KEY = "cwd_cswd_granted_v3";
        private const string LANCE_ID = PREFIX + "lance";
        private const string LANCE_FLAG_KEY = "cwd_cswd_lance_granted";

        private bool _granted;
        private bool _lanceGranted;

        public override void RegisterEvents()
        {
            try
            {
                CampaignEvents.OnSessionLaunchedEvent.AddNonSerializedListener(this, new Action<CampaignGameStarter>(this.OnSessionLaunched));
            }
            catch (Exception e)
            {
                Log.Write("RegisterEvents failed: " + e);
            }
        }

        private static bool AlreadyHas(ItemRoster roster, ItemObject item)
        {
            for (int i = 0; i < roster.Count; i++)
            {
                ItemRosterElement element = roster.GetElementCopyAtIndex(i);
                if (element.EquipmentElement.Item == item && element.Amount > 0) return true;
            }

            Hero hero = Hero.MainHero;
            if (hero != null)
            {
                for (int i = 0; i < (int)EquipmentIndex.NumEquipmentSetSlots; i++)
                {
                    EquipmentIndex slot = (EquipmentIndex)i;
                    if (hero.BattleEquipment[slot].Item == item || hero.CivilianEquipment[slot].Item == item)
                        return true;
                }
            }
            return false;
        }

        private void OnSessionLaunched(CampaignGameStarter starter)
        {
            try
            {
                EquipmentPatcher.ApplyForGame(Game.Current, "OnSessionLaunched");
            }
            catch (Exception e)
            {
                Log.Write("OnSessionLaunched patch failed: " + e);
            }

            try
            {
                if (this._granted && this._lanceGranted) return;
                if (MobileParty.MainParty == null) return;

                ItemRoster roster = MobileParty.MainParty.ItemRoster;
                List<string> seen = new List<string>();
                int added = 0;
                int registeredSetItems = 0;

                foreach (ItemObject item in Game.Current.ObjectManager.GetObjectTypeList<ItemObject>())
                {
                    if (item == null || item.StringId == null) continue;
                    if (!item.StringId.StartsWith(PREFIX, StringComparison.OrdinalIgnoreCase)) continue;
                    seen.Add(item.StringId);
                    bool isLance = item.StringId == LANCE_ID;
                    if (!isLance) registeredSetItems++;
                    if (isLance ? this._lanceGranted : this._granted) continue;
                    if (!AlreadyHas(roster, item))
                    {
                        roster.AddToCounts(item, 1);
                        added++;
                    }
                    if (isLance) this._lanceGranted = true;
                }

                if (registeredSetItems == 10) this._granted = true;

                Log.Write("grant run: added=" + added + " registered=" + seen.Count
                          + " ids=" + string.Join(",", seen.ToArray()));
                if (added > 0)
                {
                    InformationManager.DisplayMessage(new InformationMessage("常山白龙: 新发放 " + added + " 件"));
                }
            }
            catch (Exception e)
            {
                Log.Write("grant failed: " + e);
            }
        }

        public override void SyncData(IDataStore dataStore)
        {
            try
            {
                dataStore.SyncData<bool>(FLAG_KEY, ref this._granted);
                dataStore.SyncData<bool>(LANCE_FLAG_KEY, ref this._lanceGranted);
            }
            catch (Exception e)
            {
                Log.Write("SyncData failed: " + e);
            }
        }
    }
}
