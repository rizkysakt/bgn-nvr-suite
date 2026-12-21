"""Dynamic Indonesian Professional Pricing Calculator (INKINDO 2026 & CCTV/NVR Market Benchmarks).

Zero Magic Numbers: all rates, regional indices, rounding increments, and official benchmark citations
are loaded dynamically from policy_state.json.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from wizard.db import load_policy


def get_professional_pricing_config(policy_path: Path | None = None) -> dict[str, Any]:
    """Return the indonesia_professional pricing section from policy_state.json."""
    policy = load_policy(policy_path)
    pricing = policy.get("pricing") or {}
    return dict(pricing.get("indonesia_professional") or {})


def _round_to_unit(value: float, unit: int) -> int:
    if unit <= 1:
        return int(round(value))
    return int(round(value / unit) * unit)


def calculate_invoice_pricing(
    mode: str = "manual",
    camera_count: int = 12,
    region_code: str = "",
    manual_subtotal_idr: int | None = None,
    discount_type: str = "idr",
    discount_value: float = 0.0,
    discount_label: str = "",
    termin1: bool = False,
    show_benchmark_note: bool = False,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Compute transparent invoice Subtotal, Discount (Rp or %), optional Termin 1, and Total.

    Guardrails:
    - discount_idr is always clamped to [0, subtotal_idr] so Total is never negative.
    - All benchmark constants are loaded from policy_state.json (Zero Magic Numbers).
    """
    policy = load_policy(policy_path)
    pricing = policy["pricing"]
    pro = pricing["indonesia_professional"]

    clean_mode = (mode or "manual").strip().lower()
    if clean_mode not in ("indonesia_pro", "borongan", "manual"):
        clean_mode = "manual"

    cams = max(0, int(camera_count or 0))
    regions = list(pro.get("regions") or [])
    default_reg = str(pro.get("default_region") or "KALTARA").upper()
    req_reg = (region_code or default_reg).strip().upper()
    region_obj = next((r for r in regions if str(r.get("code", "")).upper() == req_reg), None)
    if region_obj is None:
        region_obj = next((r for r in regions if str(r.get("code", "")).upper() == default_reg), None)
    if region_obj is None:
        region_obj = {"code": "DKI", "label": "Nasional (1,000)", "index": 1.0}

    reg_code = str(region_obj["code"])
    reg_label = str(region_obj["label"])
    reg_index = float(region_obj["index"])

    gw_base = int(pro["gateway_nvr_base_idr"])
    bgn_base = int(pro["bgn_vpn_agent_bast_idr"])
    per_cam = int(pro["per_camera_integration_idr"])
    round_unit = max(1, int(pro.get("rounding_unit_idr", 50000)))
    termin1_ratio = float(pro.get("termin1_ratio", 0.75))

    cams_cost = cams * per_cam
    raw_pro_subtotal = gw_base + bgn_base + cams_cost
    regional_pro_subtotal = _round_to_unit(raw_pro_subtotal * reg_index, round_unit)

    if clean_mode == "indonesia_pro":
        subtotal = max(0, regional_pro_subtotal)
    elif clean_mode == "borongan":
        subtotal = max(0, int(pricing["paket_borongan_idr"]))
    else:
        if manual_subtotal_idr is not None and int(manual_subtotal_idr) >= 0:
            subtotal = int(manual_subtotal_idr)
        else:
            subtotal = max(0, int(pricing["paket_borongan_idr"]))

    d_type = (discount_type or "idr").strip().lower()
    if d_type not in ("idr", "percent"):
        d_type = "idr"

    d_val = max(0.0, float(discount_value or 0.0))
    if d_type == "percent":
        d_val = min(100.0, d_val)
        raw_disc = int(round(subtotal * (d_val / 100.0)))
    else:
        raw_disc = int(round(d_val))

    discount_idr = min(subtotal, max(0, raw_disc))
    net_total_idr = max(0, subtotal - discount_idr)

    clean_label = (discount_label or "").strip()
    if discount_idr > 0:
        if not clean_label:
            if d_type == "percent":
                pct_str = f"{d_val:g}%"
                clean_label = f"Diskon Kemitraan ({pct_str})"
            else:
                clean_label = "Diskon Kemitraan / Penyesuaian"
        elif d_type == "percent" and "%" not in clean_label:
            clean_label = f"{clean_label} ({d_val:g}%)"
    else:
        clean_label = ""

    if termin1:
        payable_total = int(round(net_total_idr * termin1_ratio))
        termin2_idr = max(0, net_total_idr - payable_total)
        payable_subtotal = payable_total
        payable_discount = 0
    else:
        payable_total = net_total_idr
        termin2_idr = 0
        payable_subtotal = subtotal
        payable_discount = discount_idr

    benchmark_note = ""
    if show_benchmark_note and clean_mode == "indonesia_pro":
        short_cite = str(pro.get("short_invoice_citation") or "").strip().rstrip(".")
        clean_reg = reg_label.replace(" — INKINDO 2026", "")
        if short_cite:
            benchmark_note = f"{short_cite} — {clean_reg}."

    return {
        "mode": clean_mode,
        "version_label": str(pro.get("version_label") or ""),
        "camera_count": cams,
        "region_code": reg_code,
        "region_label": reg_label,
        "region_index": reg_index,
        "breakdown": {
            "gateway_nvr_base_idr": gw_base,
            "bgn_vpn_agent_bast_idr": bgn_base,
            "per_camera_integration_idr": per_cam,
            "cameras_idr": cams_cost,
            "raw_subtotal_idr": raw_pro_subtotal,
            "regional_subtotal_idr": regional_pro_subtotal,
        },
        "subtotal_idr": subtotal,
        "discount_type": d_type,
        "discount_value": d_val,
        "discount_idr": discount_idr,
        "discount_label": clean_label,
        "net_total_idr": net_total_idr,
        "termin1_applied": bool(termin1),
        "termin1_ratio": termin1_ratio,
        "termin2_idr": termin2_idr,
        "payable_subtotal_idr": payable_subtotal,
        "payable_discount_idr": payable_discount,
        "payable_total_idr": payable_total,
        "benchmark_note": benchmark_note,
        "citations": list(pro.get("citations") or []),
    }
