# -*- coding: utf-8 -*-
"""Clasificación de las bodegas/ubicaciones de Odoo para el Pulso Stock Live y la
página Stock LIVE: qué parte del inventario está realmente disponible para vender.

Tres tipos (columna «Tipo» de la sábana y filtro de la tabla dinámica):

- Disponible          → se puede vender hoy: CA1/Stock (Carrascal), fulfillment de los
                        marketplaces (BFML, BFFa, BFP, BFR, BFW → /Stock, o «Fulfillment …»
                        cuando viene del feed live) y, cuando opere, LGS/Miraflores y
                        LGS/Biomedical (Loginsa).
- Comprometido        → ya tiene destino o está en proceso, no se vende de nuevo:
                        CA1/Output (pickeado, el OUT no se ha validado), CA1/Input (recibido,
                        sin guardar), las zonas Entrada/Salida de cualquier bodega,
                        LGS/Tránsito (camino a Loginsa) y BRSt (Bodega Reserva Stock:
                        apartado a mano, p. ej. la reserva Walmart).
- Consignación/otros  → stock en terceros o en canales que no son la venta normal:
                        consignaciones (BVO El Volcán, BKC1 Kitchen Center, CHMS, CMi, DRR,
                        Kh, TPU Tienda Pucón), postventa y outlet (BPV, Bo, OOB Open Box),
                        BNC (notas de crédito), MK (marketing), BFE (ferias) y cualquier
                        bodega no listada.

Regla de decisión (en este orden):
1. «Fulfillment …» (bodega sintética del feed live) → Disponible.
2. La ubicación dentro de la bodega NO es «Stock» (Output, Input, Salida, Entrada,
   Tránsito, Zona de empaquetado, etc.) → Comprometido.
3. Bodega en DISPONIBLE_WH → Disponible; en COMPROMETIDO_WH → Comprometido.
4. Lo demás → Consignación/otros.

La fuente sigue siendo data/stock/detalle.parquet (columna «Bodega» = «WH/Ubicación»).
«Disponible» en unidades = cantidad no reservada del quant (available_quantity de Odoo);
el valor disponible se calcula como Disponible × Costo Unit (no «Valor», que es Qty × costo).
"""
import pandas as pd

TIPO_DISPONIBLE = "Disponible"
TIPO_COMPROMETIDO = "Comprometido"
TIPO_OTROS = "Consignación/otros"
TIPOS = [TIPO_DISPONIBLE, TIPO_COMPROMETIDO, TIPO_OTROS]

# Bodegas (código antes de la «/») cuya ubicación /Stock es vendible.
DISPONIBLE_WH = {"CA1", "BFML", "BFFa", "BFP", "BFR", "BFW"}
# Ubicaciones de Loginsa (sin almacén en Odoo): LGS/Miraflores y LGS/Biomedical son stock;
# LGS/Tránsito cae en la regla 2 (no es «Stock»).
DISPONIBLE_LOC = {"LGS/Miraflores", "LGS/Biomedical"}
# Bodegas cuyo stock ya está comprometido aunque esté en /Stock.
COMPROMETIDO_WH = {"BRSt"}

# Ubicaciones dentro de una bodega que SÍ son stock vendible (todo lo demás = en proceso).
_LOC_STOCK = {"Stock", "STCK"}

# Para documentación y para el detalle del correo: qué es cada bodega según Odoo.
DESCRIPCION_WH = {
    "CA1": "Bodega Carrascal N°9-10 (propia)",
    "BFML": "Fulfillment Mercado Libre", "BFFa": "Fulfillment Falabella", "BFP": "Fulfillment Paris",
    "BFR": "Fulfillment Ripley", "BFW": "Fulfillment Walmart",
    "LGS": "Loginsa (Miraflores / Biomedical / Tránsito)",
    "BRSt": "Bodega Reserva Stock (apartado a mano, p. ej. reserva Walmart)",
    "BRS": "Bodega No Utilizar",
    "BVO": "Bodega El Volcán (consignación)", "BKC1": "Bodega Kitchen Center (consignación)",
    "CHMS": "Chilemontaña Sur", "CMi": "Casa Mila", "DRR": "Bodega DobleR Retail", "Kh": "Bodega Khapia",
    "TPU": "Tienda Pucón", "BPV": "Bodega Post Venta", "Bo": "Bodega Outlet", "OOB": "Bodega Outlet - Open Box",
    "BNC": "Bodega Notas de Crédito", "MK": "Bodega Marketing", "BFE": "Bodega Ferias",
    "BDT": "Bodega Duty Travel", "POS": "Bodega POS", "Dinas": "Dinasty Partners",
}


def clasificar_bodega(bodega) -> str:
    """Tipo de una «Bodega» de la sábana («CA1/Output», «BFML/Stock», «Fulfillment ML»…)."""
    b = str(bodega or "").strip()
    if not b or b.lower() in ("nan", "none"):
        return TIPO_OTROS
    if b.startswith("Fulfillment"):           # bodega sintética del feed live de Martín
        return TIPO_DISPONIBLE
    if b in DISPONIBLE_LOC:
        return TIPO_DISPONIBLE
    partes = b.split("/")
    wh = partes[0].strip()
    loc = partes[1].strip() if len(partes) > 1 else "Stock"
    if loc not in _LOC_STOCK:                  # Output, Input, Salida, Entrada, Tránsito…
        return TIPO_COMPROMETIDO
    if wh in COMPROMETIDO_WH:
        return TIPO_COMPROMETIDO
    if wh in DISPONIBLE_WH:
        return TIPO_DISPONIBLE
    return TIPO_OTROS


def clasificar(bodegas: pd.Series) -> pd.Series:
    """Vectorizado: una Serie de «Bodega» → Serie de Tipo."""
    return bodegas.astype(str).map(clasificar_bodega)


def resumen_por_tipo(det: pd.DataFrame) -> pd.DataFrame:
    """Unidades disponibles (no reservadas) y su valor a costo por Tipo, en el orden fijo
    Disponible / Comprometido / Consignación/otros, con el % del valor total."""
    d = det.copy()
    if "Tipo" not in d.columns or not set(d["Tipo"].unique()) <= set(TIPOS):
        d["Tipo"] = clasificar(d["Bodega"])
    d["Valor disp"] = d["Disponible"].fillna(0) * d["Costo Unit"].fillna(0)
    g = d.groupby("Tipo").agg(Uds=("Disponible", "sum"), Valor=("Valor disp", "sum"),
                              Bodegas=("Bodega", "nunique"))
    g = g.reindex(TIPOS).fillna(0).reset_index()
    tot = g["Valor"].sum()
    g["Pct"] = (g["Valor"] / tot * 100).round(1) if tot else 0.0
    return g
