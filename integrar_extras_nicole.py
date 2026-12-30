# -*- coding: utf-8 -*-
"""Integra los movimientos extra (Comisión/Logística/Marketing) de Falabella + Mercado
Libre desde el Sheet "Raw extras" de Nicole al histórico.

REEMPLAZA las filas 'Otros costos' de Falabella+ML 2026 del histórico por las líneas
por SKU+fecha del Sheet (el extract de Odoo las trae MUY subestimadas). Idempotente:
re-correrlo da el mismo resultado. Ver memoria [[raw_extras_com_log_mkt]].

⚠️ Si se re-congela un mes H1 con extract_congelar_mes (re-extrae de Odoo), PISA esta
integración → volver a correr este script.

Uso:  python integrar_extras_nicole.py
Requiere: credentials.json (service account con acceso al Sheet).
"""
import re
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import gspread
from google.oauth2.service_account import Credentials

from extract_mes_actual_a_parquet import RAW_TO_DB
from mejoras_raw_overlay import unificar_descripcion_por_sku

ROOT = Path(__file__).resolve().parent
HIST = ROOT / "data" / "historico" / "ventas_historico.parquet"
SHEET_ID = "1CvfW5x0-QWEuPIiJzg7wHJUTH50HuCUtE5fL8ADN-HQ"   # "Raw extras" (Nicole)
CANALES = ("Falabella", "Mercado Libre")
ANIO = 2026   # el Sheet de Nicole es de 2026: no integra otros años
DIAS = {0: "Lunes", 1: "Martes", 2: "Miércoles", 3: "Jueves", 4: "Viernes", 5: "Sábado", 6: "Domingo"}
NUM_COLS = ["cantidad", "venta_bruta", "costo_unitario", "costo_total", "margen_front",
            "comision_pct", "comision", "logistica", "marketing", "margen_final"]


def _num(s):
    s = str(s).strip()
    if not s:
        return 0.0
    try:
        return float(s.replace(".", "").replace(",", "."))
    except ValueError:
        return 0.0


def _clean_sku(s):
    s = str(s).strip()
    return s.replace(".", "").split(",")[0] if re.fullmatch(r"[\d.,]+", s) else s


def _fix_fecha(s):
    s = str(s).strip()[:10]
    p = s.split("-")
    if len(p) == 3 and len(p[2]) == 4 and p[0].isdigit() and p[1].isdigit():
        return f"{p[2]}-{int(p[1]):02d}-{int(p[0]):02d}"   # d-mm-yyyy / dd-mm-yyyy → yyyy-mm-dd
    return s


def _ultimo_mes_congelado(cutoff_txt=None) -> int:
    """Último mes de ANIO ya congelado en el histórico, según CUTOFF_HISTORICO (views/shared.py).
    Desde que el CUTOFF pasa a ANIO+1 son los 12 meses (antes daba 0 con '2027-01-01' y el
    script borraba todos los costos extra de 2026 sin reponerlos)."""
    try:
        if cutoff_txt is None:
            for _l in (ROOT / "views" / "shared.py").read_text(encoding="utf-8").splitlines():
                if _l.strip().startswith("CUTOFF_HISTORICO"):
                    cutoff_txt = _l.split("=", 1)[1].strip().split("#")[0].strip().strip("'\"")
                    break
        ult = date.fromisoformat(cutoff_txt) - timedelta(days=1)   # último día congelado
    except Exception:
        return 6
    if ult.year > ANIO:
        return 12
    return ult.month if ult.year == ANIO else 0


def cargar_extras():
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly",
              "https://www.googleapis.com/auth/drive.readonly"]
    gc = gspread.authorize(Credentials.from_service_account_file(str(ROOT / "credentials.json"), scopes=scopes))
    vals = gc.open_by_key(SHEET_ID).get_worksheet(0).get_all_values()
    nd = pd.DataFrame(vals[1:], columns=vals[0]).rename(columns=RAW_TO_DB)
    for c in NUM_COLS:
        if c in nd.columns:
            nd[c] = nd[c].map(_num)
    nd["venta_neta"] = 0.0
    nd["sku"] = nd["sku"].map(_clean_sku)
    nd["fecha_venta"] = nd["fecha_venta"].map(_fix_fecha)
    if "fecha_documento" in nd.columns:
        nd["fecha_documento"] = nd["fecha_documento"].map(_fix_fecha)
    fv = pd.to_datetime(nd["fecha_venta"], errors="coerce")
    nd["anio_venta"] = fv.dt.year.fillna(0).astype("int64")
    nd["mes_venta"] = fv.dt.month.fillna(0).astype("int64")
    nd["semana_venta"] = fv.dt.isocalendar().week.fillna(0).astype("int64")
    nd["dia_semana"] = fv.dt.dayofweek.map(DIAS).fillna("")
    nd["hora_venta_num"] = 0
    nd["tipo_movimiento"] = "Otros costos"
    # Meses CONGELADOS de 2026 = hasta el mes anterior al CUTOFF_HISTORICO (views/shared.py).
    # Dinámico para no editar el rango cada cierre (antes hardcodeado a H1 → julio quedó fuera).
    _max_mes = _ultimo_mes_congelado()
    nd = nd[nd["canal"].isin(CANALES) & (nd["anio_venta"] == ANIO) & nd["mes_venta"].between(1, _max_mes)].copy()
    print(f"   (meses congelados a integrar: 1..{_max_mes} de {ANIO})")
    return nd


def main():
    nd = cargar_extras()
    if nd.empty:
        print("[ERROR] No hay filas de 2026 para integrar: no se toca el histórico.")
        sys.exit(1)
    _max_mes = _ultimo_mes_congelado()
    print(f"[1] Nicole (Fala+ML, H1-2026): {len(nd):,} filas | "
          f"com ${nd['comision'].sum()/1e6:.1f}M log ${nd['logistica'].sum()/1e6:.1f}M mkt ${nd['marketing'].sum()/1e6:.1f}M")

    h = pd.read_parquet(HIST)
    cat_cols = [c for c in h.columns if str(h[c].dtype) == "category"]
    for c in cat_cols:
        h[c] = h[c].astype(object)
    for c in h.columns:
        if c not in nd.columns:
            nd[c] = False if c == "es_despacho" else (0 if pd.api.types.is_numeric_dtype(h[c].dtype) else "")
    nd = nd[h.columns.tolist()]
    for c in h.columns:
        if pd.api.types.is_numeric_dtype(h[c].dtype):
            nd[c] = pd.to_numeric(nd[c], errors="coerce").fillna(0).astype(h[c].dtype)
        elif h[c].dtype == bool:
            nd[c] = nd[c].astype(bool)
        else:
            nd[c] = nd[c].astype(str).replace("nan", "")

    fvh = h["fecha_venta"].astype(str)
    # Solo se quitan los meses que se reponen (2026, 1.._max_mes): nada de otros años.
    _mes_h = pd.to_numeric(fvh.str[5:7], errors="coerce")
    rm = ((h["tipo_movimiento"] == "Otros costos") & h["canal"].isin(CANALES)
          & (fvh.str[:4] == str(ANIO)) & _mes_h.between(1, _max_mes))
    print(f"[2] Quitando {int(rm.sum()):,} filas Otros costos Fala+ML {ANIO} meses 1..{_max_mes} (extract viejo)")
    h_new = pd.concat([h[~rm], nd], ignore_index=True)

    # P1d — homologar descripción por SKU: las filas de extras traen el nombre
    # del marketplace; se pisan con el nombre canónico (Odoo) para que el pivote
    # por nombre de producto no se parta (Nicole 12-ago).
    h_new = unificar_descripcion_por_sku(h_new)

    for c in cat_cols:
        h_new[c] = h_new[c].astype("category")

    assert set(h_new.columns) == set(h.columns), "columnas cambiaron"
    shutil.copy2(str(HIST), str(HIST) + ".bak_preextras")
    h_new.to_parquet(HIST, index=False, compression="zstd")
    print(f"[3] Guardado ({len(h_new):,} filas). Backup .bak_preextras")


if __name__ == "__main__":
    main()
