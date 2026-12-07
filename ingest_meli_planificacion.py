# -*- coding: utf-8 -*-
"""Ingesta del «Reporte de Planificación de envíos» de Mercado Libre Full (SKU estrella).

Meli marca SKU «estrella» para el peak (dic-ene) y sugiere cuánto enviar a Full. Si seguimos su
sugerencia (meta 32 % de las veces, envíos RECIBIDOS en Full entre el 1-dic y el 31-ene) devuelve el
1 % de la venta de esos SKU como 1 punto menos de comisión Full desde febrero. Trini eligió (7-dic,
hilo Pulso Reposición Semana 49) que el pulso muestre la cantidad de Meli al lado de la nuestra.

Fuente: Seller Center > Planificación de envíos > descargar reporte («Reporte de Planificacion -
D-M-AAAA.xlsx»). Trini lo reenvía por correo antes de la corrida del lunes. Este script busca el
más reciente en Gmail (mismo patrón que ingest_walmart_wfs) y deja un parquet que el pulso usa
SOLO PARA MOSTRAR: el cálculo de la propuesta no cambia.

Columnas usadas: SKU, Producto, Clasificación de producto (Sí = estrella), Unidades sugeridas para
enviar, Unidades aptas (stock en Full), Unidades en camino, Fecha límite de envío, Nivel de stock.

Salida: data/stock/meli_planificacion_live.parquet (gitignored). Tolerante: si no hay reporte o el
formato cambió, no escribe y el pulso avisa en el correo.
"""
import io
import re
import sys
import json
import os
import base64
import datetime
import unicodedata
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).parent
TOKEN = ROOT / "agente-comex/config/token.json"
OUT = ROOT / "data/stock/meli_planificacion_live.parquet"
QUERY = "from:trinidad has:attachment filename:xlsx newer_than:21d"
MESES = {m: i for i, m in enumerate(["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                                      "septiembre", "octubre", "noviembre", "diciembre"], 1)}


def _norm(s):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().lower()


def _svc():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    cj = os.environ.get("GMAIL_TOKEN_JSON", "")   # Actions: secret; local: token del agente-comex
    info = json.loads(cj) if cj else json.load(open(TOKEN))
    creds = Credentials.from_authorized_user_info(info, info.get("scopes"))
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def _buscar_reporte(svc):
    """(fecha_correo, bytes, filename) del reporte de planificación más reciente."""
    res = svc.users().messages().list(userId="me", q=QUERY, maxResults=25).execute().get("messages", [])
    mejor = None
    for mm in res:
        m = svc.users().messages().get(userId="me", id=mm["id"]).execute()
        fecha = datetime.datetime.fromtimestamp(int(m["internalDate"]) / 1000)
        if mejor is not None and fecha <= mejor[0]:
            continue

        def walk(p):
            for part in p.get("parts", []) or []:
                fn = part.get("filename", "")
                if _norm(fn).startswith("reporte de planificacion") and fn.lower().endswith(".xlsx") \
                        and part.get("body", {}).get("attachmentId"):
                    att = svc.users().messages().attachments().get(
                        userId="me", messageId=mm["id"], id=part["body"]["attachmentId"]).execute()
                    return base64.urlsafe_b64decode(att["data"]), fn
                r = walk(part)
                if r:
                    return r
            return None
        got = walk(m["payload"])
        if got:
            mejor = (fecha, got[0], got[1])
    return mejor


def _num(v):
    """'1.234' / '108' / 108.0 -> float (formato chileno del reporte)."""
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("$", "").replace(" ", "")
    if not s or s.lower() == "nan":
        return 0.0
    s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def parsear(data, fecha_correo):
    """bytes del xlsx -> DataFrame por SKU. Devuelve (df, fecha_descarga)."""
    raw = pd.read_excel(io.BytesIO(data), header=None)
    fila_hdr, fecha_desc = None, None
    for i in range(min(40, len(raw))):
        celdas = [_norm(v) for v in raw.iloc[i].tolist() if pd.notna(v)]
        for c in celdas:
            mt = re.search(r"descargado el (\d{1,2}) de ([a-z]+)", c)
            if mt and mt.group(2) in MESES:
                anio = fecha_correo.year - (1 if MESES[mt.group(2)] > fecha_correo.month else 0)
                fecha_desc = datetime.date(anio, MESES[mt.group(2)], int(mt.group(1)))
        if "sku" in celdas and any(c.startswith("unidades sugeridas") for c in celdas):
            fila_hdr = i
            break
    if fila_hdr is None:
        raise ValueError("no se encontró la fila de encabezados (SKU / Unidades sugeridas para enviar)")
    df = raw.iloc[fila_hdr + 1:].copy()
    df.columns = [_norm(c) for c in raw.iloc[fila_hdr].tolist()]

    def col(pref):
        c = next((c for c in df.columns if c.startswith(pref)), None)
        if c is None:
            raise ValueError(f"falta la columna «{pref}»")
        return c
    c_sku, c_cls, c_sug = col("sku"), col("clasificacion de producto"), col("unidades sugeridas")
    c_prod, c_apt, c_cam = col("producto"), col("unidades aptas"), col("unidades en camino")
    c_lim = next((c for c in df.columns if c.startswith("fecha limite")), None)
    c_niv = next((c for c in df.columns if c.startswith("nivel de stock")), None)

    df = df[df[c_sku].notna()].copy()
    df["sku"] = df[c_sku].astype(str).str.strip()
    df = df[(df["sku"] != "") & (df["sku"].str.lower() != "nan")]
    out = pd.DataFrame({
        "sku": df["sku"],
        "producto": df[c_prod].astype(str).str.strip(),
        "estrella": df[c_cls].map(_norm).eq("si"),
        "sugerido_meli": df[c_sug].map(_num),
        "aptas_full": df[c_apt].map(_num),
        "en_camino_full": df[c_cam].map(_num),
        "fecha_limite": df[c_lim].astype(str).str.strip() if c_lim else "",
        "nivel_stock": df[c_niv].astype(str).str.strip() if c_niv else "",
    })
    # un SKU puede venir en más de una fila (variantes / códigos ML): se suma por SKU
    out = (out.groupby("sku", as_index=False)
              .agg(producto=("producto", "first"), estrella=("estrella", "max"),
                   sugerido_meli=("sugerido_meli", "sum"), aptas_full=("aptas_full", "sum"),
                   en_camino_full=("en_camino_full", "sum"), fecha_limite=("fecha_limite", "first"),
                   nivel_stock=("nivel_stock", "first")))
    return out, fecha_desc


def main():
    try:
        svc = _svc()
        mejor = _buscar_reporte(svc)
    except Exception as e:
        print(f"[meli-plan][WARN] Gmail no disponible: {type(e).__name__}: {e}", flush=True)
        return 1
    if not mejor:
        print("[meli-plan][WARN] no llegó reporte de planificación de Meli en 21 días — el pulso va sin "
              "la columna de Meli", flush=True)
        return 1
    fecha, data, fname = mejor
    try:
        out, fecha_desc = parsear(data, fecha)
    except Exception as e:
        print(f"[meli-plan][WARN] {fname}: formato no reconocido ({type(e).__name__}: {e}) — se omite", flush=True)
        return 1
    out["ts"] = pd.Timestamp(fecha_desc or fecha.date())   # fecha de descarga del Seller Center
    out["archivo"] = fname
    OUT.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(OUT, index=False)
    est = out[out["estrella"]]
    print(f"[meli-plan] {fname} (descargado {out['ts'].iloc[0].date()}): {len(out)} SKU · {len(est)} estrella · "
          f"Meli sugiere {est['sugerido_meli'].sum():,.0f} u en {(est['sugerido_meli'] > 0).sum()} de ellos "
          f"-> {OUT.name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
