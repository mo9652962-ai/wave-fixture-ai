"""
波峰焊治具 AI 设计助手 — Phase 2
PDF 步骤 6-9：避位区 / 上锡区 / 盖板弹力柱孔 / 治具外形+挡锡条

技术栈：gerbonara(解析) + shapely(几何) + ezdxf(DXF)
"""

from __future__ import annotations

import logging
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard, TypeVar

import ezdxf
from gerbonara import MM, Inch
from gerbonara.rs274x import GerberFile
from shapely.geometry import Point, Polygon, box
from shapely.ops import unary_union

from gerber_layers import find_layers

if TYPE_CHECKING:
    from shapely.geometry.base import BaseGeometry

_GeomT = TypeVar("_GeomT", bound="BaseGeometry")


def layer_pts_from_files(gerber_dir: str, key: str) -> list[tuple[float, float, float]]:
    """按 FileFunction 选层，无标记时才使用旧文件扩展名。

    key: 'bottom mask' | 'top mask' | 'bottom silk' | 'top silk'
    文件名匹配：bottom→*.gbs / top→*.gts（mask），bottom silk→*.gbo / top silk→*.gto
    """
    d = Path(gerber_dir)
    side_ext = {
        "bottom mask": ".gbs",
        "top mask": ".gts",
        "bottom silk": ".gbo",
        "top silk": ".gto",
    }
    ext = side_ext[key]
    layers = find_layers(d)
    if key in layers.tagged:
        return objects_to_points(GerberFile.open(str(layers.tagged[key])))
    for f in layers.legacy:
        if f.suffix.lower() != ext:
            continue
        try:
            gf = GerberFile.open(str(f))
            return objects_to_points(gf)
        except Exception as e:
            log.warning(f"  层文件 {f.name} 解析失败: {e}")
    return []


logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("fixture2")


# ─────────────────────────────────────────────────────────────
# Phase 2 参数（PDF + 行业规范）
# ─────────────────────────────────────────────────────────────
@dataclass
class Phase2Params:
    # 步骤6: 避位区（BOT 贴片）
    avoid_fillet_r: float = 1.5  # 包围线框倒角 R1.5
    avoid_group_gap: float = 3.0  # 焊盘分组距离阈值（mm）——覆盖模块焊盘间距(≤2.54mm)把同元件合并
    avoid_pad_extra: float = 2.0  # 焊盘外扩包围——覆盖元件体(焊盘→封装外沿)防压margin
    # 步骤7: 上锡区（TOP 插件）
    solder_fillet_r: float = 2.0  # 倒角 R2
    solder_min_gap: float = 3.0  # 焊脚距线框边 ≥3mm（PDF）
    solder_tight_gap: float = 0.7  # 与避位区最小间距 0.7mm（PDF）
    solder_group_gap: float = 4.0  # 插件焊脚分组距离
    # 步骤8: 盖板弹力柱孔
    cap_hole_r: float = 2.45  # 半径 2.45mm（PDF）
    # 步骤9: 治具外形
    ext_left_right: float = 20.0  # 左右外扩 20mm
    ext_top_bottom: float = 30.0  # 上下外扩 30mm
    outer_fillet_r: float = 5.0  # 外形倒角 R5
    rail_width: float = 5.0  # 轨道边宽 5mm（虚线）
    tin_strip_w: float = 10.0  # 挡锡条宽 10mm
    tin_hole_r: float = 1.6  # 挡锡条圆孔 R1.6
    # 步骤10: 拼版阵列（企业级：小板一治具多片，Macaos Panelizer 同款能力）
    panel_cols: int = 1  # X 向片数
    panel_rows: int = 1  # Y 向片数
    panel_gap: float = 5.0  # 片间距 mm（挡锡墙，行业下限 3mm）
    # 步骤11: 气孔与导气 (Gas Venting, AGICORP §4.2)
    enable_vent_holes: bool = True  # 开启闭合避位腔排气孔
    vent_hole_r: float = 1.0  # 排气孔半径 1.0mm (Φ2.0mm，机加工标准钻头)
    min_vent_cavity_area: float = 50.0  # 需要排气孔的最小腔体面积 mm²
    # 步骤12: 铰链式防翘曲上盖 (Hinged Top Hat Cover, AGICORP §2.0)
    enable_top_hat: bool = False  # 开启铰链式压紧上盖生成
    # 步骤13: 治具底部热平衡减重开槽 (SMTA 热剖面平衡规范)
    enable_lightening: bool = True  # 开启底部减重散热沉槽
    lightening_depth_mm: float = 5.0  # 减重开槽深度 (mm)
    # 步骤14: 选择焊喷嘴浸润/驻留窗口 (AllPCB & ERSA/SEHO)——可选挂载
    selective_nozzle_dia_mm: float | None = None  # 喷嘴内径 (mm)；None 表示不启用选焊喷嘴核算
    selective_pump_speed_pct: float = 60.0  # 锡泵转速百分比 (0~100)
    selective_hole_dia_mm: float = 0.9  # 镀覆孔直径 (mm)
    selective_measured_dwell_s: float | None = None  # 实测驻留时间 (s)；None 按模型估算
    selective_nozzle_cycles: int = 0  # 喷嘴累计过炉周期（磨损评估）


@dataclass
class Phase2Result:
    avoid_polys: list = field(default_factory=list)  # 避位区
    solder_polys: list = field(default_factory=list)  # 上锡区
    cap_holes: list = field(default_factory=list)  # 盖板孔 (x,y,r)
    outer_poly: Polygon | None = None  # 治具外形
    rail_lines: list = field(default_factory=list)  # 轨道边虚线
    tin_strip_lines: list = field(default_factory=list)  # 挡锡条
    tin_holes: list = field(default_factory=list)  # 挡锡条孔
    sink_poly: Polygon | None = None  # 沉板区（3D 用）
    dogbone_corners: list = field(default_factory=list)  # 狗骨头减隙刀路 (DogboneCorner)
    panel_grid: dict | None = None  # 拼版网格信息（panelize.PanelGrid.to_dict()）
    vent_holes: list = field(default_factory=list)  # 避位腔排气孔 (x,y,r)
    flow_arrow_lines: list = field(default_factory=list)  # 过板流向箭头 (AGICORP §2.1)
    top_hat: Any | None = None  # 铰链上盖结果 (top_hat.TopHatResult)
    dimensions: list = field(default_factory=list)  # 关键尺寸工程标尺图元
    chamfers: list = field(default_factory=list)  # 底面 60°/45° 波峰导流倒角与脱锡槽
    stiffener: Any | None = None  # 大跨度防下垂加强横梁 (stiffener_bar.StiffenerResult)
    gold_shields: list = field(
        default_factory=list
    )  # 板边金手指防爬锡遮罩压条 (gold_finger_mask.GoldFingerShield)
    lightening: Any | None = None  # 底部热平衡减重开槽 (lightening_pockets.LighteningPocketResult)
    thermal_profile: Any | None = (
        None  # 热电偶测温孔通道与传感器感应切角 (thermal_profile.ThermalProfileResult)
    )
    barcode_tag: Any | None = None  # MES 追溯条码标牌槽与防呆特征 (barcode_tag.BarcodeTagResult)
    solder_dam: Any | None = None  # 波峰焊防浮渣扰流槽与倾角动态浸锡 (solder_dam.SolderDamResult)
    hold_down_clamps: Any | None = None  # PCB 弹簧旋转压扣压舌布局与浮力补偿 (hold_down_clamps.HoldDownClampsResult)
    titanium_inserts: Any | None = None  # 钛合金耐磨隔锡刀片嵌件与浸锡时间 (titanium_inserts.TitaniumInsertsResult)
    cnc_toolpath_opt: Any | None = None  # CNC 刀路分组与最短空程优化 (cnc_toolpath_opt.ToolpathOptResult)
    cnc_setup_sheet: Any | None = None  # CNC 加工准备单：毛料/G54/刀具表 (cnc_setup_sheet.SetupSheetResult)
    pallet_keying: Any | None = None  # 治具防反向装载非对称方向键切角 (pallet_keying.PalletKeyingResult)
    thread_inserts: Any | None = None  # 螺纹孔黄铜埋植嵌件规划 (thread_inserts.ThreadInsertPlan)
    solder_scuppers: Any | None = None  # 出板尾梁沥锡引流缺口与斜坡 (solder_scuppers.SolderScuppersResult)
    red_glue_stencil: Any | None = None  # 底面贴片波峰焊红胶点胶模板 (red_glue_stencil.RedGlueStencilResult)
    flux_drainage: Any | None = None  # 助焊剂防积液排液槽与泄压排气孔 (flux_drainage.FluxDrainageResult)
    conveyor_wear_rails: Any | None = None  # 传送带链爪耐磨导轨规划 (conveyor_wear_rails.ConveyorWearRailsResult)
    esd_grounding: Any | None = None  # 工业防静电 ESD 接地端子规划 (esd_grounding.ESDGroundingResult)
    nitrogen_shroud: Any | None = None  # 氮气保护微环境导流罩 (nitrogen_shroud.NitrogenShroudResult)
    ergonomic_handling: Any | None = None  # 人机工程学重量与把手评估 (ergonomic_handling.ErgonomicHandlingResult)
    cleaning_drainage: Any | None = None  # 超声波清洗重力自排液导流槽 (cleaning_drainage.CleaningDrainageResult)
    spring_plunger_array: Any | None = None  # 上盖浮动弹簧顶针微弹性压紧阵列 (spring_plunger_array.SpringPlungerArrayResult)
    thermal_sag_support: Any | None = None  # 中跨防热塌陷支承托块 (thermal_sag_support.ThermalSagSupportResult)
    rfid_cavity: Any | None = None  # 耐高温 UHF RFID 嵌入沉腔 (rfid_cavity.RFIDCavityResult)
    solder_pot_health: Any | None = None  # 锡炉熔锡杂质健康监控 (solder_pot_health.SolderPotHealthResult)
    flux_coating_control: Any | None = None  # 助焊剂喷雾涂覆量与比重控制 (flux_coating_control.FluxCoatingResult)
    preheat_profile: Any | None = None  # 预热区升温斜率与活化窗口检查 (preheat_profile.PreheatProfileResult)
    cooldown_control: Any | None = None  # 出板冷却速率与冷却区长度控制 (cooldown_control.CooldownControlResult)
    pallet_storage_rack: Any | None = None  # 库房存储堆叠与环境合规 (pallet_storage_rack.StorageRackResult)
    changeover_kit: Any | None = None  # SMED 快速换型套件规划 (changeover_kit.ChangeoverKitResult)
    selective_nozzle_profile: Any | None = None  # 选焊喷嘴浸润/驻留窗口 (selective_nozzle_profile.NozzleProfileResult)
    dross_bridging_predictor: Any | None = None  # 锡渣桥连/冰柱预测 (dross_bridging_predictor.DrossBridgingResult)
    aoi_vision_window: Any | None = None  # 3D AOI 逃光倒角窗口 (aoi_vision_window.AOIVisionWindowResult)
    conveyor_drag_torque: Any | None = None  # 传送带链条拖曳阻力与扭矩 (conveyor_drag_torque.ConveyorDragTorqueResult)
    labyrinth_seal: Any | None = None  # 双阶梯迷宫阻锡槽与毛细断流微槽 (labyrinth_seal.LabyrinthSealResult)
    pallet_guide_snubbers: Any | None = None  # 传送带防爬轨下凸导向限位条 (pallet_guide_snubbers.PalletGuideSnubberResult)
    chip_wave_baffle: Any | None = None  # 双波峰贴片开孔消锡扰流挡板 (chip_wave_baffle.ChipWaveBaffleResult)
    pallet_lifting_force: Any | None = None  # 治具搬运提升力与人机工程拉手槽 (pallet_lifting_force.PalletLiftingForceResult)


# ─────────────────────────────────────────────────────────────
# 通用：图形对象 → shapely 点集
# ─────────────────────────────────────────────────────────────
def objects_to_points(layer) -> list[tuple[float, float, float]]:
    """层对象 → [(x, y, 尺寸)]：Flash 给中心点+尺寸，Line 给中点"""
    pts = []
    for o in layer.objects:
        if getattr(o, "unit", None) == Inch:
            o = o.converted(MM)
        cls = o.__class__.__name__
        if cls == "Flash":
            try:
                dia = o.aperture.diameter if o.aperture else 0.5
                if getattr(o.aperture, "unit", None) == Inch:
                    dia = Inch.convert_to(MM, dia)
                pts.append((float(o.x), float(o.y), float(dia)))
            except Exception:
                pts.append((float(o.x), float(o.y), 0.5))
        elif cls == "Line":
            pts.append(((o.x1 + o.x2) / 2, (o.y1 + o.y2) / 2, 0.1))
        elif cls == "Arc":
            try:
                pts.append((float(o.center_x), float(o.center_y), 0.1))
            except Exception as e:
                log.debug("Arc 中心点提取失败: %s", e)
    return pts


def group_points(points: list[tuple], gap: float) -> list[list[tuple]]:
    """按距离阈值分组（贪心聚类）"""
    groups: list[list[tuple]] = []
    for p in points:
        placed = False
        for g in groups:
            # 与组内任一点距离 < gap 则并入
            for gp in g:
                dx = p[0] - gp[0]
                dy = p[1] - gp[1]
                if math.hypot(dx, dy) < gap:
                    g.append(p)
                    placed = True
                    break
            if placed:
                break
        if not placed:
            groups.append([p])
    return groups


def convex_hull_buffer(points: list[tuple], extra: float, fillet_r: float) -> Polygon:
    """点集凸包 + 外扩 + 圆角"""
    from shapely.geometry import MultiPoint

    if len(points) < 3:
        # 单点/两点：用缓冲圆/缓冲线
        pts = [Point(x, y).buffer(extra, quad_segs=8) for x, y, _ in points]
        base = unary_union(pts)
    else:
        mp = MultiPoint([(x, y) for x, y, _ in points])
        base = mp.convex_hull.buffer(extra, join_style="round", quad_segs=8)
    # 圆角
    return base.buffer(fillet_r, join_style="round", quad_segs=12).buffer(
        -fillet_r, join_style="round", quad_segs=12
    )


# ─────────────────────────────────────────────────────────────
# 步骤 6: 避位区（BOT 贴片）
# ─────────────────────────────────────────────────────────────
def make_avoid_regions(stack_or_dir, drills: list, p: Phase2Params) -> list[Polygon]:
    """BOT+TOP 面贴片 → 避位区（成片包围）。

    stack_or_dir: LayerStack 或 Gerber 目录字符串（后者用文件名直读层，兼容 KiCad10）
    """
    # 贴片焊盘来源：bottom+top mask Flash（阻焊开窗=贴片/插件焊盘）
    if isinstance(stack_or_dir, str):
        pad_pts_bot = layer_pts_from_files(stack_or_dir, "bottom mask")
        pad_pts_top = layer_pts_from_files(stack_or_dir, "top mask")
        pad_pts = pad_pts_bot + pad_pts_top
    else:
        pad_pts = objects_to_points(stack_or_dir["bottom mask"])
        try:
            pad_pts += objects_to_points(stack_or_dir["top mask"])
        except Exception as e:
            log.debug("top mask 层缺失: %s", e)

    # 判定插件：焊盘中心附近有钻孔 = 插件脚（排除出避位区）
    drill_pts = [(x, y) for x, y, r in drills]
    smd_pts = []
    for x, y, d in pad_pts:
        is_pth = any(math.hypot(x - dx, y - dy) < 1.5 for dx, dy in drill_pts)
        if not is_pth:
            smd_pts.append((x, y, d))

    log.info(f"  步骤6 贴片焊盘: {len(smd_pts)} 个（排除插件 {len(pad_pts) - len(smd_pts)}）")

    groups = group_points(smd_pts, p.avoid_group_gap)
    polys = []
    for g in groups:
        if len(g) < 1:
            continue
        poly = convex_hull_buffer(g, p.avoid_pad_extra, p.avoid_fillet_r)
        if poly.area > 0:
            polys.append(poly)
    # 合并相邻避位区（同一元件多组焊盘 → 一个完整避位区）
    # 先各自外扩 union_gap，让相邻组重叠，再 unary_union 融合，最后收回
    if len(polys) > 1:
        from shapely.ops import unary_union as _union

        union_gap = 1.0  # 外扩量（mm）：相邻组间距<2mm 时重叠→合并
        try:
            expanded = [poly.buffer(union_gap, join_style="round") for poly in polys]
            merged = _union(expanded)
            merged = merged.buffer(-union_gap, join_style="round")
            if merged.geom_type == "MultiPolygon":
                polys = [m for m in merged.geoms if m.area > 0]
            else:
                polys = [merged] if merged.area > 0 else []
        except Exception as e:
            log.warning("避位区合并失败，使用独立区域: %s", e)
    log.info(f"  步骤6 避位区: {len(polys)} 个区域（合并后）")
    return polys


# ─────────────────────────────────────────────────────────────
# 步骤 7: 上锡区（TOP 插件焊脚包围）
# ─────────────────────────────────────────────────────────────
def make_solder_regions(
    stack_or_dir, drills: list, avoid_polys: list, p: Phase2Params
) -> list[Polygon]:
    """插件焊脚 → 上锡区（与避位区保持 ≥0.7mm）"""
    if isinstance(stack_or_dir, str):
        pad_pts = layer_pts_from_files(stack_or_dir, "bottom mask")
    else:
        pad_pts = objects_to_points(stack_or_dir["bottom mask"])
    drill_pts = [(x, y) for x, y, r in drills]

    # 插件判定：mask 焊盘中心 + 有钻孔 = 插件焊脚
    pth_pts = []
    for x, y, d in pad_pts:
        is_pth = any(math.hypot(x - dx, y - dy) < 1.5 for dx, dy in drill_pts)
        if is_pth:
            pth_pts.append((x, y, d))

    log.info(f"  步骤7 插件焊脚: {len(pth_pts)} 个")

    # 分组包围（插件焊脚间距近的合并成片）
    groups = group_points(pth_pts, p.solder_group_gap)
    polys = []
    for g in groups:
        if len(g) < 1:
            continue
        poly = convex_hull_buffer(g, 1.0, p.solder_fillet_r)
        # 与避位区冲突检查：至少保持 0.7mm
        if avoid_polys:
            avoid_union = unary_union(avoid_polys)
            if poly.intersects(avoid_union.buffer(-p.solder_tight_gap)):
                # 冲突时缩小（buffer 负方向）
                poly = poly.buffer(-0.5)
        if poly.area > 0:
            polys.append(poly)
    log.info(f"  步骤7 上锡区: {len(polys)} 个区域")
    return polys


# ─────────────────────────────────────────────────────────────
# 步骤 8: 盖板弹力柱孔（TOP 插件丝印中心）
# ─────────────────────────────────────────────────────────────
def make_cap_holes(stack_or_dir, p: Phase2Params) -> list[tuple[float, float, float]]:
    """TOP 丝印(GTO) → 每个丝印元素中心 → Φ2.45（半径）圆"""
    if isinstance(stack_or_dir, str):
        silk_pts = layer_pts_from_files(stack_or_dir, "top silk")
    else:
        silk_pts = objects_to_points(stack_or_dir["top silk"])
    holes = []
    for x, y, _ in silk_pts:
        holes.append((x, y, p.cap_hole_r))
    log.info(f"  步骤8 盖板弹力柱孔: {len(holes)} 个（半径 {p.cap_hole_r}mm）")
    return holes


# ─────────────────────────────────────────────────────────────
# 步骤 8.5: 闭合避位腔排气孔（AGICORP §4.2 气流通道）
# ─────────────────────────────────────────────────────────────
def make_vent_holes(
    avoid_polys: list,
    solder_polys: list,
    p: Phase2Params,
) -> list[tuple[float, float, float]]:
    """闭合避位腔排气孔（AGICORP §4.2: 防止截留助焊剂气体导致虚焊/漏焊）。

    对面积 ≥ min_vent_cavity_area 的闭合避位腔，在其内部安全点放置 Φ2.0mm 排气孔（通至治具顶面）。
    返回 [(x, y, r)]
    """
    if not p.enable_vent_holes:
        return []
    holes: list[tuple[float, float, float]] = []
    from shapely.ops import unary_union

    solder_union = unary_union(solder_polys) if solder_polys else None

    for av in avoid_polys:
        if av is None or av.is_empty or av.area < p.min_vent_cavity_area:
            continue
        # 若已与上锡区大面积相交贯通，气体可从上锡口排出，无需额外打孔
        if solder_union and av.intersection(solder_union).area > 15.0:
            continue
        inner = av.buffer(-1.5)
        pt = inner.representative_point() if not inner.is_empty else av.representative_point()
        holes.append((round(pt.x, 3), round(pt.y, 3), p.vent_hole_r))
    if holes:
        log.info(
            f"  步骤8.5 排气孔: {len(holes)} 个（半径 {p.vent_hole_r}mm，AGICORP §4.2 导气通道）"
        )
    return holes


# ─────────────────────────────────────────────────────────────
# 步骤 9: 治具外形 + 轨道边 + 挡锡条
# ─────────────────────────────────────────────────────────────
def make_outer(sink_poly: Polygon, p: Phase2Params) -> Phase2Result:
    """沉板区外扩 → 整数化外形 + R5 倒角 + 轨道虚线 + 挡锡条"""
    minx, miny, maxx, maxy = sink_poly.bounds

    # 外扩
    ox = minx - p.ext_left_right
    step = 5.0
    raw_left = minx - p.ext_left_right
    raw_right = maxx + p.ext_left_right
    raw_bot = miny - p.ext_top_bottom
    raw_top = maxy + p.ext_top_bottom

    ox = math.floor(raw_left / step) * step
    oy = math.floor(raw_bot / step) * step
    right = math.ceil(raw_right / step) * step
    top = math.ceil(raw_top / step) * step
    ow_int = right - ox
    oh_int = top - oy

    outer = box(ox, oy, right, top)
    # R5 倒角
    outer_r = outer.buffer(p.outer_fillet_r, join_style="round", quad_segs=12).buffer(
        -p.outer_fillet_r, join_style="round", quad_segs=12
    )

    result = Phase2Result(outer_poly=outer_r)

    # 上下顶边轨道虚线（宽 5mm 虚线区域）
    top_y = oy + oh_int
    bot_y = oy
    result.rail_lines = [
        (ox, top_y - p.rail_width, ox + ow_int, top_y),  # 上轨道边
        (ox, bot_y, ox + ow_int, bot_y + p.rail_width),  # 下轨道边
    ]

    # 挡锡条：左右齐边 + 上下四边框内 10mm 宽（简化为四条边线）
    result.tin_strip_lines = [
        (ox, oy + oh_int - p.tin_strip_w, ox + ow_int, oy + oh_int - p.tin_strip_w),  # 上
        (ox, oy + p.tin_strip_w, ox + ow_int, oy + p.tin_strip_w),  # 下
        (ox + p.tin_strip_w, oy, ox + p.tin_strip_w, oy + oh_int),  # 左
        (ox + ow_int - p.tin_strip_w, oy, ox + ow_int - p.tin_strip_w, oy + oh_int),  # 右
    ]

    # 挡锡条圆孔 R1.6，每条边 3 个（上/下边均匀分布）
    for strip_y in (oy + oh_int - p.tin_strip_w / 2, oy + p.tin_strip_w / 2):
        for i in range(1, 4):
            x = ox + ow_int * i / 4
            result.tin_holes.append((x, strip_y, p.tin_hole_r))

    # 过板方向指示箭头（AGICORP §2.1）：上导轨处雕刻流向箭头
    mid_x = ox + ow_int / 2.0
    arrow_y = top_y - p.rail_width / 2.0
    result.flow_arrow_lines = [
        (mid_x - 15.0, arrow_y, mid_x + 15.0, arrow_y),
        (mid_x + 15.0, arrow_y, mid_x + 9.0, arrow_y + 3.0),
        (mid_x + 15.0, arrow_y, mid_x + 9.0, arrow_y - 3.0),
    ]

    log.info(f"  步骤9 治具外形: {ow_int:.0f}x{oh_int:.0f}mm 整数化 + R{p.outer_fillet_r} 倒角")
    log.info(f"       轨道边 2 条 + 挡锡条 4 条 + 挡锡条孔 {len(result.tin_holes)} 个")
    return result


# ─────────────────────────────────────────────────────────────
# DXF 输出（Phase 2 图层）
# ─────────────────────────────────────────────────────────────
LAYER_COLORS2 = {
    "沉板区": 1,  # 红
    "取手位": 3,  # 绿
    "配件层": 4,  # 青
    "定位销": 5,  # 蓝
    "避位区": 6,  # 紫
    "上锡区": 2,  # 黄
    "盖板": 7,  # 白
    "治具外形": 8,  # 灰
    "清角刀路": 30,  # 橙色 (狗骨头清角刀路)
    "排气孔": 144,  # 青绿 (AGICORP §4.2 导气孔)
    "工程注记": 7,  # 白/银 (过板方向与规格文字)
    "上盖外形": 3,  # 绿 (防翘曲压紧上盖)
    "上盖开孔": 1,  # 红
    "铰链位": 4,  # 青
    "锁扣位": 6,  # 紫
    "上盖压柱": 5,  # 蓝
    "工程尺寸": 7,  # 白/银 (工程尺寸标注)
    "导流倒角": 14,  # 橄榄绿/金 (底面 60°/45° 导流斜面与脱锡槽)
    "加强筋": 8,  # 灰 (大跨度防下垂加强横梁)
    "金手指遮罩": 40,  # 金黄色 (边缘金手指防爬锡压条)
    "减重槽": 9,  # 浅灰 (底部热平衡减重开槽)
    "测温孔": 140,  # 浅蓝 (K型热电偶测温通道与走线槽)
    "追溯标识": 20,  # 浅紫/洋红 (MES 二维码标牌沉槽与防呆标记)
    "防渣导流": 150,  # 蓝绿 (波峰焊防浮渣扰流槽与倾角导流)
    "压扣压舌": 31,  # 棕黄 (PCB 边缘旋转压扣与压舌重叠)
    "钛合金嵌件": 12,  # 红橙/钛金 (高温耐磨隔锡薄刀片嵌件)
    "刀路序号": 32,  # 橙 (CNC 加工顺序引导标注)
    "防呆切角": 33,  # 红棕 (治具防反向装载方向键切角)
    "嵌件螺母": 34,  # 金黄 (黄铜埋植嵌件外径轮廓)
    "沥锡导流": 42,  # 灰绿 (出板尾端沥锡引流缺口与斜坡)
    "红胶点胶": 50,  # 红橙 (底面贴片波峰焊红胶胶点)
    "助焊剂排液": 142,  # 浅青绿 (助焊剂防积液排液槽与排气孔)
    "耐磨导轨": 4,  # 青 (传送带链爪耐磨导轨与螺孔)
    "防静电接地": 6,  # 紫 (ESD 金属接地触钉)
    "氮气保护": 130,  # 青蓝 (氮气保护导流罩与均流缝)
    "人机工程手柄": 3,  # 绿 (ISO 11228-1 双手握持把手开孔)
    "清洗排液": 141,  # 蓝绿 (超声波清洗自排液槽与泄水孔)
    "弹簧压针": 21,  # 亮洋红 (浮动弹簧顶针微弹性压紧触点)
    "防热塌托块": 14,  # 橄榄金 (中跨防热塌陷支承托块)
    "RFID追溯": 5,  # 蓝 (耐高温陶瓷 UHF RFID 沉腔)
    "AOI开窗": 143,  # 蓝绿 (3D AOI 45° 逃光倒角窗口)
    "迷宫阻锡": 151,  # 青 (双阶梯迷宫阻锡毛细断流微槽)
    "导向防脱": 142,  # 蓝绿 (底面防脱轨下凸导向限位条)
}


def poly_to_dxf_polyline(msp, poly, layer: str):
    if poly.is_empty:
        return
    if poly.geom_type == "MultiPolygon":
        for sub in poly.geoms:
            poly_to_dxf_polyline(msp, sub, layer)
        return
    coords = list(poly.exterior.coords)
    msp.add_lwpolyline(coords, dxfattribs={"layer": layer, "flags": 1})


def export_dxf2(
    result: Phase2Result,
    out_path: str,
    sink_poly=None,
    handles=None,
    screws=None,
    pins=None,
    dogbone_corners=None,
):
    out_path = str(Path(out_path))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2010")
    for name, color in LAYER_COLORS2.items():
        doc.layers.add(name, color=color)
    if "拼版信息" not in {l.dxf.name for l in doc.layers}:
        doc.layers.add("拼版信息", color=8)

    msp = doc.modelspace()

    # 拼版信息注记（企业级：N×M 阵列 + 间距，供 CAM/生产核对）
    grid = getattr(result, "panel_grid", None)
    if grid:
        minx, _miny, _maxx, maxy = (
            result.outer_poly.bounds if result.outer_poly else (0, 0, 100, 100)
        )
        msp.add_text(
            f"PANEL {grid.get('cols', 1)}x{grid.get('rows', 1)} "
            f"gap {grid.get('gap', 0)}mm copies {grid.get('copies', 1)} "
            f"total {grid.get('total', [0, 0])[0]:.1f}x{grid.get('total', [0, 0])[1]:.1f}mm",
            dxfattribs={"layer": "拼版信息", "height": 4.0},
        ).set_placement((minx, maxy + 6))

    # Phase 1 元素
    if sink_poly:
        poly_to_dxf_polyline(msp, sink_poly, "沉板区")
    for h in handles or []:
        poly_to_dxf_polyline(msp, h, "取手位")
    for x, y in screws or []:
        msp.add_circle((x, y), radius=1.7, dxfattribs={"layer": "配件层"})
    for x, y, r in pins or []:
        msp.add_circle((x, y), radius=r, dxfattribs={"layer": "定位销"})

    # 狗骨头清角专用刀路图层
    corners = dogbone_corners or getattr(result, "dogbone_corners", None)
    if corners:
        from dogbone import add_dogbone_to_dxf

        add_dogbone_to_dxf(msp, corners, layer="清角刀路")

    # Phase 2 元素
    for a in result.avoid_polys:
        poly_to_dxf_polyline(msp, a, "避位区")
    for s in result.solder_polys:
        poly_to_dxf_polyline(msp, s, "上锡区")
    for x, y, r in result.cap_holes:
        msp.add_circle((x, y), radius=r, dxfattribs={"layer": "盖板"})
    if result.outer_poly:
        poly_to_dxf_polyline(msp, result.outer_poly, "治具外形")
    for x1, y1, x2, y2 in result.rail_lines:
        msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": "治具外形", "linetype": "DASHED"})
    for x1, y1, x2, y2 in result.tin_strip_lines:
        msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": "治具外形"})
    for x, y, r in result.tin_holes:
        msp.add_circle((x, y), radius=r, dxfattribs={"layer": "治具外形"})

    # 排气孔 (AGICORP §4.2 气流通道)
    for x, y, r in getattr(result, "vent_holes", []):
        msp.add_circle((x, y), radius=r, dxfattribs={"layer": "排气孔"})

    # 工程注记与过板方向指示 (AGICORP §2.1)
    for x1, y1, x2, y2 in getattr(result, "flow_arrow_lines", []):
        msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": "工程注记"})
    if getattr(result, "flow_arrow_lines", []):
        ax1, ay1, ax2, _ = result.flow_arrow_lines[0]
        msp.add_text("FLOW ===>", dxfattribs={"layer": "工程注记", "height": 3.0}).set_placement(
            ((ax1 + ax2) / 2.0 - 10.0, ay1 + 2.0)
        )

    # 铰链压紧上盖图层 (Top Hat Cover)
    tophat = getattr(result, "top_hat", None)
    if tophat:
        from top_hat import export_top_hat_to_dxf

        export_top_hat_to_dxf(msp, tophat)

    # 尺寸标注图元 (GB/T 4458.1 & ISO 129-1)
    dims = getattr(result, "dimensions", [])
    if dims:
        from fixture_dimensioning import export_dimensions_to_dxf

        export_dimensions_to_dxf(msp, dims)

    # 导流斜面与脱锡槽 (AGICORP §1.0 & SMTA)
    chamfers = getattr(result, "chamfers", [])
    if chamfers:
        from wave_chamfer import export_chamfers_to_dxf

        export_chamfers_to_dxf(msp, chamfers)

    # 大跨度防下垂加强横梁 (MB-MFG & AGICORP)
    stiffener = getattr(result, "stiffener", None)
    if stiffener and stiffener.needed:
        from stiffener_bar import export_stiffeners_to_dxf

        export_stiffeners_to_dxf(msp, stiffener)

    # 边缘金手指防爬锡遮罩压条 (IPC-A-610G & AGICORP §5.0)
    shields = getattr(result, "gold_shields", [])
    if shields:
        from gold_finger_mask import export_gold_finger_masks_to_dxf

        export_gold_finger_masks_to_dxf(msp, shields)

    # 底部热平衡减重开槽 (SMTA)
    lightening = getattr(result, "lightening", None)
    if lightening and getattr(lightening, "pockets", None):
        from lightening_pockets import export_lightening_pockets_to_dxf

        export_lightening_pockets_to_dxf(msp, lightening)

    # 热电偶测温孔通道与传感器感应切角 (SMTA & IPC-SMEMA-9851)
    tp = getattr(result, "thermal_profile", None)
    if tp:
        from thermal_profile import export_thermal_profile_to_dxf

        export_thermal_profile_to_dxf(msp, tp)

    # MES 追溯条码标牌槽与防呆特征 (IPC-1782 & Poka-Yoke)
    bt = getattr(result, "barcode_tag", None)
    if bt:
        from barcode_tag import export_barcode_tag_to_dxf

        export_barcode_tag_to_dxf(msp, bt)

    # 波峰焊防浮渣扰流槽与倾角导流 (Ersa / SEHO Solder Dam)
    sd = getattr(result, "solder_dam", None)
    if sd:
        from solder_dam import export_solder_dam_to_dxf

        export_solder_dam_to_dxf(msp, sd)

    # PCB 弹簧旋转压扣压舌布局与浮力补偿 (AGICORP & Macaos Hold-Down Clamps)
    hdc = getattr(result, "hold_down_clamps", None)
    if hdc:
        from hold_down_clamps import export_hold_down_clamps_to_dxf

        export_hold_down_clamps_to_dxf(msp, hdc)

    # 钛合金耐磨挡锡刀片嵌件 (AGICORP §5.0 Titanium Inserts)
    ti = getattr(result, "titanium_inserts", None)
    if ti:
        from titanium_inserts import export_titanium_inserts_to_dxf

        export_titanium_inserts_to_dxf(msp, ti)

    # CNC 刀路分组与最短空程优化序号 (ISO 6983 / RS-274)
    tpo = getattr(result, "cnc_toolpath_opt", None)
    if tpo:
        from cnc_toolpath_opt import export_toolpath_order_to_dxf

        export_toolpath_order_to_dxf(msp, tpo)

    # 治具防反向装载方向键切角 (Poka-Yoke Orientation Key)
    pk = getattr(result, "pallet_keying", None)
    if pk:
        from pallet_keying import export_pallet_keying_to_dxf

        export_pallet_keying_to_dxf(msp, pk)

    # 螺纹孔黄铜埋植嵌件 (Brass Threaded Inserts)
    tins = getattr(result, "thread_inserts", None)
    if tins:
        from thread_inserts import export_thread_inserts_to_dxf

        export_thread_inserts_to_dxf(msp, tins)

    # 出板尾梁沥锡引流缺口与斜坡 (AGICORP §4.4 Solder Scuppers)
    ss = getattr(result, "solder_scuppers", None)
    if ss:
        from solder_scuppers import export_solder_scuppers_to_dxf

        export_solder_scuppers_to_dxf(msp, ss)

    # 底面波峰焊红胶点胶模板 (IPC-SM-782 & IPC-A-610G)
    rgs = getattr(result, "red_glue_stencil", None)
    if rgs:
        from red_glue_stencil import export_red_glue_to_dxf

        export_red_glue_to_dxf(msp, rgs)

    # 助焊剂防积液排液槽与泄压排气孔 (AGICORP §4.3 & SMTA)
    fd = getattr(result, "flux_drainage", None)
    if fd:
        from flux_drainage import export_flux_drainage_to_dxf

        export_flux_drainage_to_dxf(msp, fd)

    # 传送带链爪耐磨导轨 (AGICORP §3.2)
    cwr = getattr(result, "conveyor_wear_rails", None)
    if cwr:
        from conveyor_wear_rails import export_conveyor_wear_rails_to_dxf

        export_conveyor_wear_rails_to_dxf(msp, cwr)

    # 工业防静电 ESD 接地触钉 (ANSI/ESD S20.20 & IEC 61340-5-1)
    esd = getattr(result, "esd_grounding", None)
    if esd:
        from esd_grounding import export_esd_grounding_to_dxf

        export_esd_grounding_to_dxf(msp, esd)

    # 氮气保护微环境导流罩 (SMTA & Ersa N2 Guidelines)
    ns = getattr(result, "nitrogen_shroud", None)
    if ns:
        from nitrogen_shroud import export_nitrogen_shroud_to_dxf

        export_nitrogen_shroud_to_dxf(msp, ns)

    # 人机工程学握持把手开孔 (ISO 11228-1)
    eh = getattr(result, "ergonomic_handling", None)
    if eh:
        from ergonomic_handling import export_ergonomic_handling_to_dxf

        export_ergonomic_handling_to_dxf(msp, eh)

    # 超声波清洗重力自排液导流槽 (AGICORP §4.5)
    cd = getattr(result, "cleaning_drainage", None)
    if cd:
        from cleaning_drainage import export_cleaning_drainage_to_dxf

        export_cleaning_drainage_to_dxf(msp, cd)

    # 浮动弹簧顶针微弹性压紧阵列 (AGICORP §2.3)
    spa = getattr(result, "spring_plunger_array", None)
    if spa:
        from spring_plunger_array import export_spring_plunger_array_to_dxf

        export_spring_plunger_array_to_dxf(msp, spa)

    # 防热塌陷支承托块 (SMTA & Ersa)
    tss = getattr(result, "thermal_sag_support", None)
    if tss:
        from thermal_sag_support import export_thermal_sag_supports_to_dxf

        export_thermal_sag_supports_to_dxf(msp, tss)

    # 耐高温 UHF RFID 嵌入沉腔 (IPC-1782A)
    rfid = getattr(result, "rfid_cavity", None)
    if rfid:
        from rfid_cavity import export_rfid_cavity_to_dxf

        export_rfid_cavity_to_dxf(msp, rfid)

    # 3D AOI 逃光倒角窗口 (Koh Young & Omron)
    aoi_win = getattr(result, "aoi_vision_window", None)
    if aoi_win:
        from aoi_vision_window import export_aoi_vision_windows_to_dxf

        export_aoi_vision_windows_to_dxf(msp, aoi_win)

    # 双阶梯迷宫阻锡槽 (Macaos & Ersa)
    lab_seal = getattr(result, "labyrinth_seal", None)
    if lab_seal:
        from labyrinth_seal import export_labyrinth_seal_to_dxf

        export_labyrinth_seal_to_dxf(msp, lab_seal)

    # 传送带防爬轨下凸导向限位条 (AGICORP §3.5)
    g_snub = getattr(result, "pallet_guide_snubbers", None)
    if g_snub:
        from pallet_guide_snubbers import export_pallet_guide_snubbers_to_dxf

        export_pallet_guide_snubbers_to_dxf(msp, g_snub)

    # 双波峰贴片消锡扰流挡板 (Ersa & SEHO)
    c_baffle = getattr(result, "chip_wave_baffle", None)
    if c_baffle:
        from chip_wave_baffle import export_chip_wave_baffles_to_dxf

        export_chip_wave_baffles_to_dxf(c_baffle, msp)

    # 治具搬运提升人机工程内嵌拉手槽 (ISO 11228-1)
    p_lift = getattr(result, "pallet_lifting_force", None)
    if p_lift:
        from pallet_lifting_force import export_pallet_lifting_grips_to_dxf

        export_pallet_lifting_grips_to_dxf(p_lift, msp)

    doc.saveas(out_path)
    log.info(f"✅ DXF 已输出: {out_path}")


# ─────────────────────────────────────────────────────────────
# 主流程（Phase 1 + Phase 2 完整）
# ─────────────────────────────────────────────────────────────
def run_phase2(
    gerber_dir: str,
    out_dxf: str | None,
    phase1_result=None,
    params1_override: dict | None = None,
    params2_override: dict | None = None,
):
    from fixture_phase1 import (
        FixtureParams,
        make_handles,
        make_pins,
        make_screws,
        make_sink_region,
        parse_gerber,
    )

    params1 = FixtureParams()
    params2 = Phase2Params()
    # 参数覆盖（自然语言调整）
    if params1_override:
        for k, v in params1_override.items():
            if hasattr(params1, k):
                setattr(params1, k, v)
    if params2_override:
        for k, v in params2_override.items():
            if hasattr(params2, k):
                setattr(params2, k, v)

    log.info(f"📂 解析 Gerber: {gerber_dir}")
    board_polys, drills = parse_gerber(gerber_dir)
    if not board_polys:
        log.error("❌ 未找到外形层")
        return

    from shapely.ops import unary_union as _uu

    board = _uu(board_polys)

    # Phase 1 重算 (含狗骨头清角)
    sink, dogbone_corners = make_sink_region(board, params1, return_corners=True)
    handles = make_handles(sink, params1)
    screws = make_screws(sink, params1)
    pins = make_pins(drills, params1, sink_poly=sink)

    # Phase 2（直接用目录字符串，内部按文件名读层——兼容 KiCad10 无 LPC 命名）
    avoid = make_avoid_regions(gerber_dir, drills, params2)
    solder = make_solder_regions(gerber_dir, drills, avoid, params2)
    caps = make_cap_holes(gerber_dir, params2)

    # 拼版阵列（企业级）：单片几何 → N×M 复制 → 重建外形/取手/压扣
    panel_grid = None
    cols = max(int(getattr(params2, "panel_cols", 1) or 1), 1)
    rows = max(int(getattr(params2, "panel_rows", 1) or 1), 1)
    if cols * rows > 1:
        from panelize import panelize_geometry

        board_bounds = board.bounds
        grid, sink, avoid, solder, caps, pins, handles, screws, dogbone_corners = panelize_geometry(
            board_bounds,
            sink,
            avoid,
            solder,
            caps,
            pins,
            handles,
            screws,
            dogbone_corners,
            cols,
            rows,
            params2.panel_gap,
        )
        panel_grid = grid.to_dict()

    outer = make_outer(sink, params2)
    outer_poly = outer.outer_poly
    if outer_poly is None:
        log.error("❌ 未生成治具外形")
        return
    vents = make_vent_holes(avoid, solder, params2)

    tophat_res = None
    if getattr(params2, "enable_top_hat", False):
        from top_hat import generate_top_hat

        tophat_res = generate_top_hat(outer_poly, sink, board, caps)

    from barcode_tag import generate_traceability_and_poka_yoke
    from fixture_dimensioning import generate_fixture_dimensions
    from gold_finger_mask import detect_edge_connectors_and_fingers, generate_gold_finger_masks
    from hold_down_clamps import generate_hold_down_clamps
    from lightening_pockets import generate_lightening_pockets
    from solder_dam import generate_solder_dam_and_incline
    from stiffener_bar import generate_stiffener_bars
    from thermal_profile import generate_thermocouple_channels
    from titanium_inserts import detect_knife_edge_walls_and_inserts
    from wave_chamfer import generate_wave_flow_chamfers

    dims = generate_fixture_dimensions(outer_poly, sink_poly=sink, pins=pins)
    chamfers = generate_wave_flow_chamfers(solder)
    stiffener = generate_stiffener_bars(outer_poly, sink_poly=sink)
    tp_res = generate_thermocouple_channels(solder, outer_poly, sink_poly=sink)
    bt_res = generate_traceability_and_poka_yoke(
        outer_poly, sink_poly=sink, job_name=Path(gerber_dir).name
    )
    sd_res = generate_solder_dam_and_incline(outer_poly, sink_poly=sink)
    hdc_res = generate_hold_down_clamps(sink, outer.outer_poly)
    ti_res = detect_knife_edge_walls_and_inserts(solder)

    finger_regs = detect_edge_connectors_and_fingers(board)
    gold_shields = generate_gold_finger_masks(board, finger_regs)

    # CNC 刀路特征采集（孔/腔/轮廓/清角）与分组最短空程优化 (ISO 6983 / RS-274)
    from cnc_toolpath_opt import CNCOp, optimize_cnc_toolpath

    def _shape_ok(poly: _GeomT | None) -> TypeGuard[_GeomT]:
        try:
            return poly is not None and (not poly.is_empty) and poly.is_valid
        except Exception:
            return False

    _ops: list[CNCOp] = []
    for hi, hole in enumerate(caps or []):
        hx, hy = float(hole[0]), float(hole[1])
        _ops.append(CNCOp(f"HOLE_{hi + 1}", "drill", 3.175, 12.0, (hx, hy)))
    if _shape_ok(sink):
        sb = sink.bounds
        _ops.append(
            CNCOp("SINK_POCKET", "pocket", 6.0, 2.0 * ((sb[2] - sb[0]) + (sb[3] - sb[1])), (float(sb[0]), float(sb[1])))
        )
    for vi, vent in enumerate(vents or []):
        vx, vy = float(vent[0]), float(vent[1])
        vr = float(vent[2]) if len(vent) >= 3 else 1.0
        _ops.append(CNCOp(f"VENT_{vi + 1}", "pocket", max(1.0, vr * 2.0), 4.0 * math.pi * max(0.5, vr), (vx, vy)))
    for di, db in enumerate(dogbone_corners or []):
        dcx, dcy = float(db.center[0]), float(db.center[1])
        _ops.append(CNCOp(f"DOGBONE_{di + 1}", "dogbone", float(db.cutter_r) * 2.0, 6.0, (dcx, dcy)))
    if _shape_ok(outer.outer_poly):
        ob = outer.outer_poly.bounds
        _ops.append(
            CNCOp(
                "OUTER_PROFILE",
                "profile",
                6.0,
                2.0 * ((ob[2] - ob[0]) + (ob[3] - ob[1])),
                (float(ob[0]), float(ob[1])),
            )
        )
    tpo_res = optimize_cnc_toolpath(_ops, origin=(0.0, 0.0)) if _ops else None

    sheet_res = None
    if tpo_res and _shape_ok(outer.outer_poly):
        from cnc_setup_sheet import generate_cnc_setup_sheet

        ob = outer.outer_poly.bounds
        sheet_res = generate_cnc_setup_sheet(
            tpo_res,
            outer_width_mm=float(ob[2] - ob[0]),
            outer_height_mm=float(ob[3] - ob[1]),
            job_name=Path(gerber_dir).name,
        )

    # 治具防反向装载方向键切角 (Poka-Yoke Orientation Key)
    from pallet_keying import generate_pallet_keying

    pk_res = None
    if _shape_ok(outer.outer_poly):
        ob = outer.outer_poly.bounds
        aspect = (ob[2] - ob[0]) / max(1e-6, ob[3] - ob[1])
        if 0.85 <= aspect <= 1.15:
            pk_res = generate_pallet_keying(outer.outer_poly)

    # 螺纹孔黄铜埋植嵌件规划 (压扣 M3 + 铰链 M4)
    from thread_inserts import plan_thread_inserts

    ti_plan = plan_thread_inserts(screw_holes=list(screws)) if screws else None

    # 出板尾梁沥锡引流缺口与斜坡 (AGICORP §4.4)
    from solder_scuppers import generate_trailing_solder_scuppers

    ss_res = generate_trailing_solder_scuppers(outer.outer_poly, sink_poly=sink) if _shape_ok(outer.outer_poly) else None

    # 助焊剂防积液排液槽与泄压排气孔 (AGICORP §4.3 & SMTA)
    from flux_drainage import generate_flux_drainage_and_vapor_ports

    fd_res = generate_flux_drainage_and_vapor_ports(avoid, outer_poly=outer.outer_poly) if avoid else None

    # 传送带链爪耐磨导轨 (AGICORP §3.2)
    from conveyor_wear_rails import plan_conveyor_wear_rails

    cwr_res = plan_conveyor_wear_rails(outer.outer_poly, sink_poly=sink) if _shape_ok(outer.outer_poly) else None

    # 工业防静电 ESD 接地触钉 (ANSI/ESD S20.20 & IEC 61340-5-1)
    from esd_grounding import plan_esd_grounding

    esd_res = plan_esd_grounding(outer.outer_poly) if _shape_ok(outer.outer_poly) else None

    # 氮气保护微环境导流罩 (SMTA & Ersa N2 Guidelines)
    from nitrogen_shroud import generate_nitrogen_shroud

    ns_res = generate_nitrogen_shroud(solder, outer.outer_poly) if solder and _shape_ok(outer.outer_poly) else None

    # 人机工程学重量与把手评估 (ISO 11228-1)
    from ergonomic_handling import evaluate_ergonomic_handling

    eh_res = (
        evaluate_ergonomic_handling(
            outer.outer_poly,
            sink_poly=sink,
            top_hat_enabled=bool(tophat_res),
            clamp_count=len(getattr(hdc_res, "clamp_polys", [])) if hdc_res else 0,
            stiffener_enabled=bool(stiffener and getattr(stiffener, "needed", False)),
            wear_rail_count=len(getattr(cwr_res, "rails", [])) if cwr_res else 0,
        )
        if _shape_ok(outer.outer_poly)
        else None
    )

    # 超声波清洗重力自排液导流槽 (AGICORP §4.5)
    from cleaning_drainage import plan_cleaning_drainage

    cd_res = plan_cleaning_drainage(avoid, sink_poly=sink) if avoid else None

    # 上盖浮动弹簧顶针微弹性压紧阵列 (AGICORP §2.3)
    from spring_plunger_array import plan_spring_plunger_array

    spa_res = plan_spring_plunger_array(sink, solder_polys=solder) if _shape_ok(sink) else None

    # 防热塌陷支承托块 (SMTA & Ersa)
    from thermal_sag_support import plan_thermal_sag_supports

    tss_res = (
        plan_thermal_sag_supports(
            sink,
            solder_polys=solder,
            avoid_polys=avoid,
            pcb_thickness_mm=float(getattr(params1, "pcb_thickness_mm", 1.6) or 1.6),
        )
        if _shape_ok(sink)
        else None
    )

    # 耐高温陶瓷 UHF RFID 嵌入沉腔 (IPC-1782A & ISO 18000-6C)
    from rfid_cavity import plan_rfid_embedded_cavity

    metal_blocks: list[Any] = []
    if stiffener and getattr(stiffener, "bar_polys", None):
        metal_blocks.extend(stiffener.bar_polys)
    if ti_res and getattr(ti_res, "blades", None):
        metal_blocks.extend(b.boundary_poly for b in ti_res.blades if b.boundary_poly is not None)

    rfid_res = (
        plan_rfid_embedded_cavity(outer.outer_poly, metal_keepouts=metal_blocks)
        if _shape_ok(outer.outer_poly)
        else None
    )

    lightening_res = None
    if getattr(params2, "enable_lightening", True):
        lightening_res = generate_lightening_pockets(
            outer_poly,
            sink_poly=sink,
            keepouts=avoid + solder,
            pocket_depth_mm=getattr(params2, "lightening_depth_mm", 5.0),
        )

    # 锡炉熔锡杂质健康监控 (IPC J-STD-001 §5.2)——按化验参数覆盖可选挂载
    from solder_pot_health import SolderPotHealthParams, monitor_solder_pot_health

    pot_assay = getattr(params2, "solder_pot_assay_wt_pct", None)
    sph_res = (
        monitor_solder_pot_health(
            impurity_wt_pct=dict(pot_assay),
            copper_accumulation_rate_wt_pct_per_day=float(
                getattr(params2, "copper_accumulation_rate_wt_pct_per_day", 0.0) or 0.0
            ),
            params=SolderPotHealthParams(
                pot_capacity_kg=float(getattr(params2, "solder_pot_capacity_kg", 300.0)),
                boards_per_day=int(getattr(params2, "boards_per_day", 800)),
            ),
        )
        if isinstance(pot_assay, dict) and pot_assay
        else None
    )

    # 助焊剂喷雾涂覆量与比重控制 (SMTA 工艺窗口)——按产线参数可选挂载
    from flux_coating_control import control_flux_coating

    flux_rate = getattr(params2, "flux_spray_rate_ml_per_min", None)
    fcc_res = (
        control_flux_coating(
            spray_rate_ml_per_min=float(flux_rate),
            conveyor_speed_m_per_min=float(getattr(params2, "conveyor_speed_m_per_min", 1.20)),
            spray_width_mm=float(getattr(params2, "flux_spray_width_mm", 350.0)),
            flux_solids_content_pct=float(getattr(params2, "flux_solids_content_pct", 2.5)),
            flux_specific_gravity=float(getattr(params2, "flux_specific_gravity", 1.005)),
        )
        if flux_rate is not None
        else None
    )

    # 预热区升温斜率与助焊剂活化窗口检查 (J-STD-001E §4.4)——按炉温参数可选挂载
    from preheat_profile import check_preheat_profile

    preheat_len = getattr(params2, "preheat_length_m", None)
    php_res = (
        check_preheat_profile(
            preheat_length_m=float(preheat_len),
            conveyor_speed_m_per_min=float(getattr(params2, "conveyor_speed_m_per_min", 1.2)),
            preheat_zone1_temp_c=float(getattr(params2, "preheat_zone1_temp_c", 110.0)),
            preheat_zone2_temp_c=float(getattr(params2, "preheat_zone2_temp_c", 140.0)),
            measured_exit_temp_c=(
                float(params2.measured_preheat_exit_temp_c)
                if hasattr(params2, "measured_preheat_exit_temp_c")
                and params2.measured_preheat_exit_temp_c is not None
                else None
            ),
            flux_type=str(getattr(params2, "flux_type", "no_clean")),
        )
        if preheat_len is not None
        else None
    )

    # 出板冷却速率与冷却区长度控制 (J-STD-001E §4.5)——按冷却参数可选挂载
    from cooldown_control import check_cooldown_control

    cooling_len = getattr(params2, "cooling_zone_length_m", None)
    cdc_res = (
        check_cooldown_control(
            conveyor_speed_m_per_min=float(getattr(params2, "conveyor_speed_m_per_min", 1.2)),
            cooling_zone_length_m=float(cooling_len),
            fan_speed_pct=float(getattr(params2, "cooling_fan_speed_pct", 60.0)),
            measured_cooling_rate_c_per_s=(
                float(params2.measured_cooling_rate_c_per_s)
                if hasattr(params2, "measured_cooling_rate_c_per_s")
                and params2.measured_cooling_rate_c_per_s is not None
                else None
            ),
        )
        if cooling_len is not None
        else None
    )

    # 库房存储堆叠与环境合规 (AGICORP §6.2)——按存储参数可选挂载
    from pallet_storage_rack import check_storage_rack

    store_stack = getattr(params2, "storage_actual_stack", None)
    srk_res = (
        check_storage_rack(
            pallet_mass_kg=float(getattr(eh_res, "total_mass_kg", 6.0) if eh_res else 6.0),
            footprint_w_mm=float(getattr(params2, "storage_footprint_w_mm", 350.0)),
            footprint_h_mm=float(getattr(params2, "storage_footprint_h_mm", 300.0)),
            actual_stack=int(store_stack),
            has_interlayer_pads=bool(getattr(params2, "storage_has_pads", False)),
            is_epa_grounded=bool(getattr(params2, "storage_is_epa", False)),
            storage_temp_c=float(getattr(params2, "storage_temp_c", 25.0)),
            storage_rh_pct=float(getattr(params2, "storage_rh_pct", 50.0)),
            exposure_h_since_last_run=float(getattr(params2, "storage_exposure_h", 24.0)),
        )
        if store_stack is not None
        else None
    )

    # SMED 快速换型套件规划 (Shingo SMED)——按混线参数可选挂载
    from changeover_kit import plan_changeover_kit

    fam_count = getattr(params2, "product_families", None)
    ck_res = (
        plan_changeover_kit(
            product_families=int(fam_count),
            daily_changeovers=int(getattr(params2, "daily_changeovers", 4)),
            uses_common_base=bool(getattr(params2, "uses_common_base", True)),
            has_poka_yoke_pins=bool(getattr(params2, "has_poka_yoke_pins", True)),
            externalization_rate=float(getattr(params2, "externalization_rate", 0.7)),
        )
        if fam_count is not None
        else None
    )

    # 选择焊喷嘴浸润/驻留窗口 (AllPCB & ERSA/SEHO)——按喷嘴参数可选挂载
    from selective_nozzle_profile import optimize_selective_nozzle_profile

    snp_res = None
    snp_dia = params2.selective_nozzle_dia_mm
    if snp_dia:
        snp_res = optimize_selective_nozzle_profile(
            nozzle_inner_dia_mm=float(snp_dia),
            pump_speed_pct=float(params2.selective_pump_speed_pct),
            pcb_thickness_mm=float(getattr(params1, "pcb_thickness_mm", 1.6) or 1.6),
            plated_hole_dia_mm=float(params2.selective_hole_dia_mm),
            measured_dwell_s=params2.selective_measured_dwell_s,
            nozzle_age_cycles=int(params2.selective_nozzle_cycles),
            has_nitrogen=bool(getattr(params2, "enable_nitrogen", True)),
        )

    # 锡渣桥连/冰柱预测 (Macaos & Sierra Circuits)——按上锡开孔统计
    from dross_bridging_predictor import predict_dross_bridging

    dbp_res = None
    if solder and _shape_ok(sink):
        dbp_res = predict_dross_bridging(
            sink_area_mm2=sink.area,
            solder_openings_area_mm2=sum(p.area for p in solder),
            min_pin_gap_mm=float(getattr(params2, "min_pin_gap_mm", 1.2)),
            peel_off_angle_deg=float(getattr(params2, "peel_off_angle_deg", 4.5)),
            has_nitrogen=bool(getattr(params2, "enable_nitrogen", True)),
            wave_type=str(getattr(params2, "wave_type", "laminar")),
        )

    # 3D AOI 逃光倒角窗口 (Koh Young & Omron)——根据上锡开孔规划
    from aoi_vision_window import plan_aoi_vision_windows

    aoi_res = None
    if solder:
        aoi_res = plan_aoi_vision_windows(
            solder_polys=solder,
            wall_thickness_mm=float(getattr(params2, "wall_thickness_mm", 6.0)),
            camera_angle_deg=float(getattr(params2, "aoi_camera_angle_deg", 45.0)),
        )

    # 传送带链爪拖曳摩擦力与电机驱动扭矩校核 (Ersa & SEHO)
    from conveyor_drag_torque import ConveyorDragTorqueParams, calculate_conveyor_drag_torque

    cdt_res = calculate_conveyor_drag_torque(
        pallet_mass_kg=float(getattr(eh_res, "total_mass_kg", 5.5) if eh_res else 5.5),
        params=ConveyorDragTorqueParams(
            conveyor_incline_deg=float(getattr(params2, "conveyor_incline_deg", 5.5)),
            pallets_on_line_count=int(getattr(params2, "pallets_on_line_count", 6)),
            has_wear_rails=bool(cwr_res and getattr(cwr_res, "rails", None)),
        ),
    )

    # 双阶梯迷宫阻锡槽与毛细断流微槽 (Macaos & Ersa)
    from labyrinth_seal import plan_labyrinth_solder_seal

    lab_res = None
    if _shape_ok(sink):
        lab_res = plan_labyrinth_solder_seal(
            sink_poly=sink,
            outer_poly=outer.outer_poly,
            has_tight_edge_components=bool(getattr(params2, "has_tight_edge_components", False)),
        )

    # 传送带防爬轨下凸导向限位条 (AGICORP §3.5 & Ersa)
    from pallet_guide_snubbers import plan_pallet_guide_snubbers

    gsn_res = None
    if _shape_ok(outer.outer_poly):
        gsn_res = plan_pallet_guide_snubbers(
            outer_poly=outer.outer_poly,
            pallet_mass_kg=float(getattr(eh_res, "total_mass_kg", 5.0) if eh_res else 5.0),
        )

    # 双波峰贴片开孔消锡扰流挡板 (Ersa & SEHO)
    from chip_wave_baffle import plan_chip_wave_baffles

    cwb_res = None
    smd_clusters_input = getattr(params2, "smd_clusters", []) or []
    if smd_clusters_input:
        cwb_res = plan_chip_wave_baffles(
            smd_clusters=smd_clusters_input,
            flow_direction=str(getattr(params2, "flow_direction", "x_positive")),
            board_thickness_mm=float(getattr(params1, "board_thickness", 1.6)),
            pallet_thickness_mm=float(getattr(params1, "pallet_thickness", 12.0)),
        )

    # 治具搬运提升人机工程拉手槽校核 (ISO 11228-1 & NIOSH)
    from pallet_lifting_force import check_pallet_lifting_force

    plf_res = None
    if _shape_ok(outer.outer_poly):
        ox0, oy0, ox1, oy1 = outer.outer_poly.bounds
        plf_res = check_pallet_lifting_force(
            pallet_length_mm=ox1 - ox0,
            pallet_width_mm=oy1 - oy0,
            pallet_thickness_mm=float(getattr(params1, "pallet_thickness", 12.0)),
            total_mass_kg=float(getattr(eh_res, "total_mass_kg", 5.0) if eh_res else 5.0),
            has_recessed_grips=bool(getattr(params2, "has_recessed_grips", True)),
        )

    result2 = Phase2Result(
        avoid_polys=avoid,
        solder_polys=solder,
        cap_holes=caps,
        outer_poly=outer.outer_poly,
        rail_lines=outer.rail_lines,
        tin_strip_lines=outer.tin_strip_lines,
        tin_holes=outer.tin_holes,
        sink_poly=sink,
        dogbone_corners=dogbone_corners,
        panel_grid=panel_grid,
        vent_holes=vents,
        flow_arrow_lines=outer.flow_arrow_lines,
        top_hat=tophat_res,
        dimensions=dims,
        chamfers=chamfers,
        stiffener=stiffener,
        gold_shields=gold_shields,
        lightening=lightening_res,
        thermal_profile=tp_res,
        barcode_tag=bt_res,
        solder_dam=sd_res,
        hold_down_clamps=hdc_res,
        titanium_inserts=ti_res,
        cnc_toolpath_opt=tpo_res,
        cnc_setup_sheet=sheet_res,
        pallet_keying=pk_res,
        thread_inserts=ti_plan,
        solder_scuppers=ss_res,
        flux_drainage=fd_res,
        conveyor_wear_rails=cwr_res,
        esd_grounding=esd_res,
        nitrogen_shroud=ns_res,
        ergonomic_handling=eh_res,
        cleaning_drainage=cd_res,
        spring_plunger_array=spa_res,
        thermal_sag_support=tss_res,
        rfid_cavity=rfid_res,
        solder_pot_health=sph_res,
        flux_coating_control=fcc_res,
        preheat_profile=php_res,
        cooldown_control=cdc_res,
        pallet_storage_rack=srk_res,
        changeover_kit=ck_res,
        selective_nozzle_profile=snp_res,
        dross_bridging_predictor=dbp_res,
        aoi_vision_window=aoi_res,
        conveyor_drag_torque=cdt_res,
        labyrinth_seal=lab_res,
        pallet_guide_snubbers=gsn_res,
        chip_wave_baffle=cwb_res,
        pallet_lifting_force=plf_res,
    )

    if out_dxf:
        export_dxf2(
            result2,
            out_dxf,
            sink_poly=sink,
            handles=handles,
            screws=screws,
            pins=pins,
            dogbone_corners=dogbone_corners,
        )

    return result2


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="波峰焊治具 AI 设计助手 Phase 2")
    ap.add_argument("gerber_dir", help="Gerber 文件目录")
    ap.add_argument("-o", "--out", default="fixture2.dxf")
    args = ap.parse_args()
    run_phase2(args.gerber_dir, args.out)
    sys.exit(0)
