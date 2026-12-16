# -*- coding: utf-8 -*-
"""Costo devuelto sin producto: fase 1 de la mejora del agente NC (OK de Andrés, 16-dic-2026).

Al publicar una NC, Odoo devuelve el costo a la 111009 (Mercadería despachada por facturar) como si el
producto volviera: Debe 111009 / Haber 41410101. Si después no hay una devolución en Odoo (RET), ese costo
queda en la 111009 sin producto detrás. Este módulo SOLO LEE Odoo (bloquea cualquier método que escriba) y:

  A) clasifica cada NC publicada desde el corte de la 111009 (09-oct-2026) según el destino del producto:
     «volvió a bodega», «nunca salió», «entregado sin retorno» o «por confirmar»;
  B) arma el bloque «costo devuelto sin producto» del Pulso NC: lo que sigue en la 111009 a los 30 días;
  C) genera la lista mensual para el asiento de compensación (Debe 41410101 / Haber 111009) que propone
     Finanzas y registra Víctor (formato: Supuestos + Resumen con fórmulas + Detalle + Método).

Pendiente de cada NC = saldo de la 111009 del pedido (despachos, boletas, NC y devoluciones), repartido
entre sus NC por fecha, con tope en el costo que devolvió cada una, menos lo ya compensado. Una línea de
compensación se reconoce porque su etiqueta lleva «NC sin producto» y el número de la NC.
Fuera: pedidos despachados desde bodegas Full (la regla 45 lleva su costo a otra cuenta).

Uso (lista C):  python nc_costo_sin_producto.py --corte 2026-11-30 --out Lista.xlsx
"""
import argparse, datetime, json, os, re, sys, time
from collections import defaultdict
from pathlib import Path

import urllib.error
import urllib.request

import pandas as pd

CORTE_111009 = "2026-10-09"      # desde aquí la salida y la NC pasan por la 111009
DIAS = 30                        # días sin devolución para dar el costo por «sin producto»
CTA_PUENTE, CTA_COSTO = "111009", "41410101"
MARCA_COMP = "NC sin producto"   # etiqueta de cada línea del asiento de compensación
TAG_AGENTE = "AGENTE-PV"         # marca del agente tickets→NC en el ref de sus NC
APARTE = {"NC-ML-135": "lote NC-ML-135 (propuesta aparte, dic-2026)"}
TOL = 10                         # pesos: bajo esto el saldo es redondeo
CLASES = ["nunca salió", "entregado sin retorno", "volvió a bodega", "por confirmar"]
# qué se hace con el costo pendiente (columna «Qué se hace») y quién lo hace
ASIENTO, RECLASIFICAR, CONFIRMAR, PROP_APARTE = "Asiento mensual", "Reclasificar", "Confirmar", "Propuesta aparte"
ACCIONES = [ASIENTO, RECLASIFICAR, CONFIRMAR, PROP_APARTE]
DUENO = {ASIENTO: "Finanzas propone el asiento del mes; Víctor lo registra",
         RECLASIFICAR: "Finanzas con Víctor: el producto entró a BPV a mano; reclasificar contra la cuenta de ese ingreso",
         CONFIRMAR: "Max y bodega: confirmar dónde está el producto",
         PROP_APARTE: "Finanzas: lote NC-ML-135, ya propuesto aparte"}
_LECTURA = {"search_read", "read", "search", "search_count", "fields_get", "read_group"}
_RE_NC = re.compile(r"N/C\s*\d+")
_RE_REV = re.compile(r"^\s*Reversi[oó]n de:\s*[^,]+,?\s*")


def conectar(root):
    """RPC de solo lectura contra Odoo producción (misma configuración que el pulso)."""
    root = Path(root)
    cfg = json.load(open(root / "odoo/odoo_config.json"))["produccion"]
    pw = os.environ.get("ANDRES_ODOO_PASSWORD", "") or (root / "odoo/.odoo_pass").read_text().strip()
    url = cfg["url"] + "/jsonrpc"

    def call(service, method, args):
        cuerpo = json.dumps({"jsonrpc": "2.0", "method": "call", "id": 1,
                             "params": {"service": service, "method": method, "args": args}}).encode()
        for i in range(5):
            try:
                req = urllib.request.Request(url, data=cuerpo, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=300) as resp:
                    r = json.loads(resp.read())
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if i == 4:
                    raise
                time.sleep(10 * (i + 1))
        if "error" in r:
            raise RuntimeError(str(r["error"].get("data", {}).get("message") or r["error"])[:300])
        return r.get("result")

    uid = call("common", "login", [cfg["db_name"], cfg["username"], pw])

    def rpc(model, method, *args, **kw):
        if method not in _LECTURA:
            raise RuntimeError(f"nc_costo_sin_producto es de solo lectura: {method} bloqueado")
        return call("object", "execute_kw", [cfg["db_name"], uid, pw, model, method, list(args), kw])
    return rpc


def _m2o(v):
    return v[0] if isinstance(v, (list, tuple)) and v else None


def _por_trozos(rpc, model, campo, ids, fields, extra=(), n=500):
    out, ids = [], sorted({i for i in ids if i})
    for k in range(0, len(ids), n):
        out += rpc(model, "search_read", [(campo, "in", ids[k:k + n])] + list(extra), fields=fields)
    return out


def _leer(rpc, model, ids, fields, n=500):
    out, ids = [], sorted({i for i in ids if i})
    for k in range(0, len(ids), n):
        out += rpc(model, "read", ids[k:k + n], fields=fields)
    return out


def _saldo_puente(lineas):
    s = defaultdict(float)
    for l in lineas:
        s[_m2o(l["move_id"])] += (l["debit"] or 0) - (l["credit"] or 0)
    return s


def analizar(rpc, hoy=None, desde=CORTE_111009, hasta=None):
    """A) Una fila por NC publicada con costo devuelto a la 111009 (fecha contable desde `desde`)."""
    hoy = hoy or datetime.date.today()
    dom = [("account_id.code", "=", CTA_PUENTE), ("move_id.move_type", "=", "out_refund"),
           ("parent_state", "=", "posted"), ("date", ">=", desde)]
    if hasta:
        dom.append(("date", "<=", str(hasta)))
    costo_nc = {k: v for k, v in _saldo_puente(rpc("account.move.line", "search_read", dom,
                                                   fields=["move_id", "debit", "credit"])).items() if v > 0.5}
    if not costo_nc:
        return pd.DataFrame()
    nc = {m["id"]: m for m in _leer(rpc, "account.move", costo_nc,
                                     ["name", "date", "ref", "reversed_entry_id", "invoice_origin", "amount_untaxed",
                                      "amount_total", "partner_id"])}
    # pedido de cada NC: por las líneas de venta ligadas; si no, por el origen
    l_sl = _por_trozos(rpc, "account.move.line", "move_id", nc, ["move_id", "sale_line_ids"], [("sale_line_ids", "!=", False)])
    sl_ids = {s for l in l_sl for s in l["sale_line_ids"]}
    sl_ped = {s["id"]: _m2o(s["order_id"]) for s in _leer(rpc, "sale.order.line", sl_ids, ["order_id"])}
    ped_de = defaultdict(set)
    for l in l_sl:
        ped_de[_m2o(l["move_id"])] |= {sl_ped.get(s) for s in l["sale_line_ids"]} - {None}
    sin = {n["invoice_origin"] for i, n in nc.items() if not ped_de[i] and n.get("invoice_origin")}
    if sin:
        por_nombre = {s["name"]: s["id"] for s in _por_trozos(rpc, "sale.order", "name", sin, ["name"])}
        for i, n in nc.items():
            if not ped_de[i] and por_nombre.get(n.get("invoice_origin")):
                ped_de[i].add(por_nombre[n["invoice_origin"]])
    campos = set(rpc("sale.order", "fields_get", [], attributes=["type"]))
    f_so = [f for f in ["name", "state", "picking_ids", "invoice_ids", "team_id", "channel", "channel_order_reference",
                        "x_meli_ship_status", "x_meli_return_status", "x_meli_return_tracking"] if f in campos]
    so = {s["id"]: s for s in _leer(rpc, "sale.order", {p for v in ped_de.values() for p in v}, f_so)}
    # saldo de la 111009 por pedido: documentos (boletas, facturas, NC) + asientos de stock de sus despachos
    doc_ped = defaultdict(set)
    for s in so.values():
        for d in s["invoice_ids"]:
            doc_ped[d].add(s["id"])
    boleta = {i: _m2o(n["reversed_entry_id"]) for i, n in nc.items()}
    # todas las NC publicadas sobre cada boleta (también las anteriores al corte), para ver NC repetidas
    bol = {b["id"]: b for b in _leer(rpc, "account.move", set(boleta.values()), ["name", "amount_untaxed", "reversal_move_ids"])}
    rev = {r["id"]: r for r in _leer(rpc, "account.move", {x for b in bol.values() for x in b["reversal_move_ids"]},
                                     ["name", "state", "amount_untaxed"]) if r["state"] == "posted"}
    # notas de débito que anulan NC (la ND devuelve el costo: Debe 41410101 / Haber 111009) y no quedan ligadas al pedido
    nd = {x["id"]: x for x in _por_trozos(rpc, "account.move", "debit_origin_id", set(rev) | set(nc),
                                          ["name", "state", "debit_origin_id"]) if x["state"] == "posted"}
    anula = defaultdict(list)
    for x in nd.values():
        anula[_m2o(x["debit_origin_id"])].append(x["name"])
    docs = set(doc_ped) | set(nc) | {b for b in boleta.values() if b} | set(rev) | set(nd)
    l_doc = _por_trozos(rpc, "account.move.line", "move_id", docs, ["move_id", "debit", "credit"], [("account_id.code", "=", CTA_PUENTE)])
    saldo_doc = _saldo_puente(l_doc)
    pk = {p["id"]: p for p in _leer(rpc, "stock.picking", {p for s in so.values() for p in s["picking_ids"]},
                                    ["name", "state", "picking_type_code", "location_id", "location_dest_id", "date_done", "return_id"])}
    svl = _por_trozos(rpc, "stock.valuation.layer", "stock_move_id.picking_id", pk, ["account_move_id", "stock_move_id"],
                      [("account_move_id", "!=", False)])
    mv_pk = {m["id"]: _m2o(m["picking_id"]) for m in _leer(rpc, "stock.move", {_m2o(v["stock_move_id"]) for v in svl}, ["picking_id"])}
    stj_pk = {_m2o(v["account_move_id"]): mv_pk.get(_m2o(v["stock_move_id"])) for v in svl}
    saldo_stj = _saldo_puente(_por_trozos(rpc, "account.move.line", "move_id", stj_pk, ["move_id", "debit", "credit"],
                                          [("account_id.code", "=", CTA_PUENTE)]))
    pk_ped = {p: s["id"] for s in so.values() for p in s["picking_ids"]}
    saldo_ped = defaultdict(float)
    for d, v in saldo_doc.items():
        for p in doc_ped.get(d, ()):
            saldo_ped[p] += v
    for m, v in saldo_stj.items():
        if pk_ped.get(stj_pk.get(m)):
            saldo_ped[pk_ped[stj_pk[m]]] += v
    # compensaciones ya registradas (etiqueta con «NC sin producto» y el número de la NC)
    comp = defaultdict(float)
    for l in rpc("account.move.line", "search_read", [("account_id.code", "=", CTA_PUENTE), ("credit", ">", 0),
                                                       ("parent_state", "=", "posted"), ("name", "ilike", MARCA_COMP)],
                 fields=["name", "credit"]):
        for n in _RE_NC.findall(l["name"] or ""):
            comp[re.sub(r"\s+", " ", n)] += l["credit"]
    # repartir el saldo del pedido entre sus NC (por fecha), con tope en el costo de cada una
    por_ped = defaultdict(list)
    for i in nc:
        clave = tuple(sorted(ped_de[i])) or ("nc", i)
        por_ped[clave].append(i)
    filas = []
    for clave, ids in por_ped.items():
        peds = [so[p] for p in clave if isinstance(p, int) and p in so]
        saldo = sum(saldo_ped[s["id"]] for s in peds)
        # la NC, su boleta, las otras NC de la boleta y las ND que las anulan suman aunque no figuren entre los
        # documentos del pedido (o no haya pedido)
        rel = {d for i in ids for d in [i, boleta.get(i)] + bol.get(boleta.get(i), {}).get("reversal_move_ids", [])
               if d and (d in rev or d in nc or d == boleta.get(i))}
        rel |= {x for x, o in ((x, _m2o(v["debit_origin_id"])) for x, v in nd.items()) if o in rel}
        sueltos = {d for d in rel if d not in doc_ped}
        saldo += sum(saldo_doc.get(d, 0) for d in sueltos)
        resto = max(saldo, 0.0)
        pks = [pk[p] for s in peds for p in s["picking_ids"] if p in pk]
        outs = [p for p in pks if p["picking_type_code"] == "outgoing" and "Customer" in str(p["location_dest_id"])]
        out_ok = [p for p in outs if p["state"] == "done"]
        rets = [p for p in pks if p["picking_type_code"] == "incoming" and p["state"] == "done"
                and (p["return_id"] or "Customer" in str(p["location_id"]))]
        full = any(str(p["location_id"][1]).startswith("BF") for p in out_ok)
        ids_out = {p["id"] for p in out_ok}
        costo_despacho = sum(v for m, v in saldo_stj.items() if stj_pk.get(m) in ids_out and v > 0)
        for i in sorted(ids, key=lambda x: (bool(anula.get(x)), str(nc[x]["date"]), x)):   # las anuladas con ND, al final
            n = nc[i]
            asignado = min(costo_nc[i], resto)
            resto -= asignado
            ya = comp.get(n["name"], 0.0)
            pend = max(asignado - ya, 0.0)
            s0 = peds[0] if peds else {}
            b0 = bol.get(boleta.get(i), {})
            post = saldo_doc.get(boleta.get(i), 0) < -0.5          # la boleta llevó el costo contra la 111009
            otras = [rev[x] for x in b0.get("reversal_move_ids", []) if x in rev and x != i and not anula.get(x)]
            propio = 0 if anula.get(i) else n["amount_untaxed"]
            exceso = bool(b0) and sum(r["amount_untaxed"] for r in otras) + propio > b0["amount_untaxed"] + 1
            edad = (hoy - datetime.date.fromisoformat(str(n["date"]))).days
            ref = str(n.get("ref") or "")
            clase, detalle = clasificar(s0, bool(peds), bool(out_ok), bool(rets), post, edad, TAG_AGENTE in ref)
            if clase == "volvió a bodega" and rets and pend > TOL:
                detalle += ("; queda saldo: boleta antes del corte y despacho después (la venta nunca llevó costo)"
                            if not post and costo_despacho > 0.5 else
                            "; queda saldo: otra NC sobre la misma boleta" if otras else
                            "; queda saldo: la devolución no trae todo lo que acreditó la NC")
            if anula.get(i):
                detalle += f"; NC anulada con {', '.join(anula[i])}"
            if exceso:
                detalle += "; las NC vigentes de la boleta suman más que la boleta: revisar NC repetida (Facturación)"
            aparte = next((t for k, t in APARTE.items() if k in ref), "")
            accion = "" if pend <= TOL else accion_para(clase, detalle, aparte)
            filas.append({
                "NC": n["name"], "Fecha NC": str(n["date"]), "Días": edad, "Boleta": (n["reversed_entry_id"] or [0, ""])[1],
                "Pedido": ", ".join(s["name"] for s in peds), "Canal": (s0.get("team_id") or [0, ""])[1] or s0.get("channel") or "",
                "OC marketplace": s0.get("channel_order_reference") or "",
                "Emitida por": "agente" if TAG_AGENTE in ref else "manual",
                "Motivo NC": _RE_REV.sub("", ref)[:90],
                "Clase": clase, "Detalle": detalle,
                "Despacho": ", ".join(f"{p['name']} {p['state']}" for p in outs) or "sin despacho",
                "Devolución": ", ".join(p["name"] for p in rets),
                "Otras NC de la boleta": ", ".join(r["name"] for r in otras),
                "Costo devuelto por la NC": round(costo_nc[i]), "Saldo 111009 del pedido": round(saldo),
                "Ya compensado": round(ya), "Pendiente": round(pend),
                "Qué se hace": accion, "Dueño": DUENO.get(accion, ""),
                "Propuesta aparte": aparte, "Despacho Full": full, "Neto NC": round(n["amount_untaxed"]),
                "NC repetida": bool(exceso), "id NC": i})
    if not filas:
        return pd.DataFrame()
    df = pd.DataFrame(filas)
    return df[~df["Despacho Full"]].drop(columns=["Despacho Full"]).sort_values(["Clase", "Fecha NC", "NC"]).reset_index(drop=True)


def clasificar(s, con_pedido, salio, volvio, boleta_post_corte, edad, del_agente):
    """Clase y motivo según el destino del producto. `s` = pedido (con los campos de Mercado Libre si existen)."""
    if not con_pedido:
        return "por confirmar", "NC sin pedido ligado en Odoo"
    if volvio:
        return "volvió a bodega", "con devolución en Odoo"
    if not salio:
        return "nunca salió", ("boleta posterior al corte: la NC anula el costo de la boleta" if boleta_post_corte else
                               "boleta anterior al corte: la NC rebajó un costo que nunca se registró")
    if del_agente:
        return "volvió a bodega", "ticket recepcionado en Postventa, sin devolución en Odoo"
    dev = str(s.get("x_meli_return_status") or "").strip()
    dev = "" if dev == "False" else dev
    envio = str(s.get("x_meli_ship_status") or "")
    if dev == "Recibida en bodega":
        return "por confirmar", "ML dice que volvió a bodega; falta la devolución en Odoo"
    if dev.startswith("Cancelado antes de despachar"):
        return "por confirmar", "ML dice que no salió de bodega, pero Odoo lo descontó"
    if envio in ("cancelled", "not_delivered", "pending"):
        return "por confirmar", f"ML: envío «{envio}»; el producto puede estar en bodega"
    if dev.startswith("Sin devolución") or dev in ("No recibida", "Cancelada"):
        extra = "; ML cubrió el reclamo: revisar si la NC corresponde" if "cubrió" in dev else ""
        return "entregado sin retorno", f"ML: {dev}{extra}"
    if s.get("x_meli_return_tracking"):
        return "por confirmar", "ML tiene envío de retorno"
    if edad < DIAS:
        return "por confirmar", f"menos de {DIAS} días desde la NC"
    return "entregado sin retorno", f"sin devolución en Odoo a los {DIAS} días"


def accion_para(clase, detalle, aparte):
    """Qué se hace con el costo pendiente de una NC."""
    if aparte:
        return PROP_APARTE
    if clase in ("nunca salió", "entregado sin retorno"):
        return ASIENTO
    if clase == "volvió a bodega":
        # con devolución en Odoo el producto ya entró al inventario contra la 111009: el saldo que queda es costo
        # devuelto de más (boleta sin costo, otra NC o productos distintos) y se compensa igual
        return ASIENTO if detalle.startswith("con devolución en Odoo") else RECLASIFICAR
    return CONFIRMAR


def bloque_pulso(df, dias=DIAS):
    """B) Lo que sigue en la 111009 sin producto: pendiente sobre el redondeo y NC con más de `dias` días."""
    if df is None or not len(df):
        return pd.DataFrame()
    return df[(df["Pendiente"] > TOL) & (df["Días"] >= dias)].reset_index(drop=True)


def html_pulso(b, fmt, miles, az="#1E3A5F"):
    """Bloque HTML del Pulso NC (el Excel lleva el detalle NC por NC)."""
    if b is None:
        return ""
    if not len(b):
        return (f'<h3 style="color:{az};margin:16px 0 2px;">3. COSTO DEVUELTO SIN PRODUCTO — sin casos</h3>'
                f'<div style="font-size:12px;color:#475569;">Ninguna NC con más de {DIAS} días tiene costo pendiente en la 111009.</div>')
    def li(accion, titulo, texto):
        x = b[b["Qué se hace"] == accion]
        if not len(x):
            return ""
        por_clase = " · ".join(f"{c} {miles(len(y))} NC {fmt(y['Pendiente'].sum())}"
                               for c, y in x.groupby("Clase", sort=False)) if accion == ASIENTO else ""
        return (f'<li><b>{titulo} — {miles(len(x))} NC · {fmt(x["Pendiente"].sum())}</b>: {texto}'
                + (f'<br><span style="color:#475569;">{por_clase}</span>' if por_clase else "") + "</li>")
    rep = b[b["NC repetida"]]
    li_rep = ("" if not len(rep) else
              f'<li><b>OJO, NC REPETIDAS — {miles(len(rep))} NC</b> cuyas NC suman más que su boleta '
              f'({", ".join(rep["NC"].head(6))}{"…" if len(rep) > 6 else ""}). <b>→ Facturación</b>: revisar; ya van contadas arriba.</li>')
    return f"""
<h3 style="color:{az};margin:16px 0 2px;">3. COSTO DEVUELTO SIN PRODUCTO — {miles(len(b))} NC · {fmt(b['Pendiente'].sum())} a costo</h3>
<div style="font-size:12px;color:#475569;">Al publicar una NC, Odoo devuelve el costo a la cuenta 111009 como si el producto
volviera. Si a los {DIAS} días no hay devolución en Odoo, ese costo queda sin producto y el costo de venta queda rebajado de más.
Montos a costo, NC con más de {DIAS} días. Detalle NC por NC (clase, motivo y qué se hace) en la hoja <b>"11 Costo sin producto"</b> del adjunto.</div>
<ul style="font-size:13px;margin:6px 0 12px 18px;padding:0;">
{li(ASIENTO, "AL ASIENTO MENSUAL", "el producto nunca salió, salió y no volvió, o volvió y aun así quedó costo de más en la 111009. <b>→ Finanzas</b> lo propone en la lista del mes (Debe 41410101 / Haber 111009) y <b>Víctor</b> lo registra.")}
{li(RECLASIFICAR, "RECLASIFICAR", "ticket recepcionado en Postventa: el producto entró a BPV a mano, sin devolución en Odoo. <b>→ Finanzas con Víctor</b>: reclasificar contra la cuenta de ese ingreso, no contra el costo de venta.")}
{li(CONFIRMAR, "POR CONFIRMAR", "Mercado Libre dice que volvió, que no lo entregó o que no salió, o falta el dato. <b>→ Max y bodega</b>: confirmar dónde está el producto.")}
{li(PROP_APARTE, "EN PROPUESTA APARTE", "lote NC-ML-135, ya propuesto aparte; no entra a la lista mensual para no compensarlo dos veces.")}
{li_rep}
</ul>"""


# ---------------------------------------------------------------- C) lista mensual del asiento
def lista_mensual(df, corte, fecha_datos, out):
    """Excel con fórmulas en el formato de los asientos propuestos a Víctor: Supuestos, Resumen (asiento), Detalle, Clasificación y Método."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    det = df[(df["Pendiente"] > TOL) & (df["Días"] >= DIAS) & (df["Fecha NC"] <= str(corte))]
    det = det.assign(_o=det["Qué se hace"].map({a: k for k, a in enumerate(ACCIONES)})).sort_values(
        ["_o", "Clase", "Fecha NC", "NC"]).drop(columns="_o").reset_index(drop=True)
    wb = Workbook()
    am = PatternFill("solid", fgColor="FFF2CC"); az = PatternFill("solid", fgColor="D9E1F2"); b = Font(bold=True)
    # Supuestos
    su = wb.active; su.title = "Supuestos"
    sup = [("Supuestos y parámetros (celdas amarillas: se pueden cambiar)", None, None),
           ("Parámetro", "Valor", "Nota"),
           ("Fecha del asiento", corte.strftime("%d-%m-%Y"), "Último día del mes de la lista"),
           ("Fecha de los datos de Odoo", fecha_datos, "Odoo producción, solo lectura"),
           ("Días sin devolución", DIAS, "Una NC entra cuando tiene al menos estos días sin devolución en Odoo"),
           ("Diario sugerido", "Operaciones varias (MISCE)", "El mismo de los ajustes manuales"),
           ("Cuenta costo de venta", CTA_COSTO, "COSTO DE VENTA"),
           ("Cuenta puente", CTA_PUENTE, "MERCADERIA DESPACHADA POR FACTURAR"),
           ("Marca de la etiqueta", MARCA_COMP, "Cada línea del Haber 111009 lleva la etiqueta de la hoja Detalle "
                                                "(incluye el número de NC): así el Pulso NC la da por compensada"),
           ("Corte de la 111009", "09-10-2026", "Desde ese día la salida y la NC pasan por la 111009")]
    for r in sup:
        su.append(list(r))
    su["A1"].font = Font(bold=True, size=12)
    for c in ("B3", "B5", "B6"):
        su[c].fill = am
    for col, w in zip("ABC", (30, 28, 90)):
        su.column_dimensions[col].width = w
    # Detalle
    anchos = {"NC": 12, "Fecha NC": 11, "Días": 6, "Boleta": 12, "Pedido": 10, "Canal": 20, "OC marketplace": 18,
              "Emitida por": 9, "Motivo NC": 30, "Clase": 20, "Detalle": 50, "Despacho": 28, "Devolución": 16,
              "Otras NC de la boleta": 16, "Costo devuelto por la NC": 12, "Saldo 111009 del pedido": 12,
              "Ya compensado": 11, "Pendiente": 11, "Qué se hace": 16, "Dueño": 40, "id NC": 9}
    cols = list(anchos)
    L = {c: get_column_letter(j) for j, c in enumerate(cols, 1)}
    ci, cd, ch, ce = (get_column_letter(len(cols) + k) for k in range(1, 5))
    nd = len(det)
    sh = f"Detalle ({nd})"
    de = wb.create_sheet(sh)
    de.append(cols + ["Incluir en asiento", "Debe 41410101", "Haber 111009", "Etiqueta de la línea"])
    for k, r in det.iterrows():
        f = k + 2
        de.append([r[c] for c in cols] + [
            f'=IF(AND({L["Qué se hace"]}{f}="{ASIENTO}",{L["Pendiente"]}{f}>{TOL}),"Sí","No")',
            f'=IF({ci}{f}="Sí",{L["Pendiente"]}{f},0)', f"={cd}{f}",
            f'=IF({ci}{f}="Sí","Compensación costo {MARCA_COMP} "&{L["NC"]}{f}&" "&{L["Pedido"]}{f},"")'])
    for j, w in enumerate(list(anchos.values()) + [10, 12, 12, 52], 1):
        de.column_dimensions[get_column_letter(j)].width = w
        de.cell(row=1, column=j).font = b
        de.cell(row=1, column=j).fill = am if j > len(cols) else az
        de.cell(row=1, column=j).alignment = Alignment(wrap_text=True, vertical="center")
    for rr in range(2, nd + 2):
        for c in ("Costo devuelto por la NC", "Saldo 111009 del pedido", "Ya compensado", "Pendiente"):
            de[f"{L[c]}{rr}"].number_format = "#,##0"
        for c in (cd, ch):
            de[f"{c}{rr}"].number_format = "#,##0"
    de.freeze_panes = "B2"
    if nd:
        de.auto_filter.ref = f"A1:{ce}{nd + 1}"
    rg = lambda col: f"'{sh}'!${col}$2:${col}${max(nd + 1, 2)}"
    # Resumen
    re_ = wb.create_sheet("Resumen", 0)
    filas = [
        ["Compensación del costo devuelto por NC sin producto — propuesta para Víctor"],
        [f"Odoo producción al {fecha_datos}, solo lectura. Las cifras de esta hoja son fórmulas sobre las hojas Detalle y Supuestos."],
        [],
        ["ASIENTO — Fecha: ver Supuestos. Glosa: «Compensación costo NC sin producto (la NC devolvió costo a la 111009 y el producto no volvió)»"],
        ["Cuenta", "Nombre", "Debe", "Haber", "Detalle"],
        [CTA_COSTO, "COSTO DE VENTA", f'=SUMIFS({rg(cd)},{rg(ci)},"Sí")', 0,
         f'=COUNTIF({rg(ci)},"Sí")&" NC: el costo vuelve al costo de venta"'],
        [CTA_PUENTE, "MERCADERIA DESPACHADA POR FACTURAR", 0, f'=SUMIFS({rg(ch)},{rg(ci)},"Sí")',
         "Una línea por NC con la Etiqueta de la hoja Detalle (lleva el número de NC)"],
        ["Total asiento", None, "=SUM(C6:C7)", "=SUM(D6:D7)", None],
        [],
        ["QUÉ SE HACE (NC con costo pendiente y más de 30 días)", None, "NC", "Pendiente", "Quién"],
    ]
    q, p, k_ = L["Qué se hace"], L["Pendiente"], L["Clase"]
    for a in ACCIONES:
        filas.append([a, None, f'=COUNTIF({rg(q)},"{a}")', f'=SUMIFS({rg(p)},{rg(q)},"{a}")', DUENO[a]])
    n1 = 11 + len(ACCIONES)
    filas.append(["Total", None, f"=SUM(C11:C{n1 - 1})", f"=SUM(D11:D{n1 - 1})", None])
    filas += [[], ["ASIENTO MENSUAL POR CLASE", None, "NC", "Pendiente", "Por qué el costo quedó sin producto"]]
    porque = {"nunca salió": "No hubo despacho: la NC devolvió un costo que la venta nunca llevó (o la anuló)",
              "entregado sin retorno": "El producto salió y no volvió (incluye NC por monto: descuento, diferencia de precio)",
              "volvió a bodega": "La devolución entró, pero quedó costo de más en la 111009 (ver Detalle)",
              "por confirmar": "-"}
    for c in CLASES[:3]:
        filas.append([c, None, f'=COUNTIFS({rg(q)},"{ASIENTO}",{rg(k_)},"{c}")',
                      f'=SUMIFS({rg(p)},{rg(q)},"{ASIENTO}",{rg(k_)},"{c}")', porque[c]])
    for r in filas:
        re_.append(r)
    re_["A1"].font = Font(bold=True, size=12)
    for rr in (4, 5, 10, n1, n1 + 2):
        for cc in range(1, 6):
            re_.cell(row=rr, column=cc).font = b
    for rr in range(6, 30):
        for cc in (3, 4):
            re_.cell(row=rr, column=cc).number_format = "#,##0"
    for col, w in zip("ABCDE", (34, 36, 14, 14, 70)):
        re_.column_dimensions[col].width = w
    # Clasificación de todas las NC (A)
    cl = wb.create_sheet(f"Todas las NC ({len(df)})")
    cc = [c for c in df.columns if c not in ("Neto NC", "NC repetida")]
    cl.append(cc)
    for _, r in df[cc].iterrows():
        cl.append(list(r.values))
    for j in range(1, len(cc) + 1):
        cl.cell(row=1, column=j).font = b
    cl.freeze_panes = "B2"
    # Método
    me = wb.create_sheet("Método")
    for t in [f"Cómo se arma (módulo nc_costo_sin_producto.py, Odoo producción al {fecha_datos}, solo lectura).",
              "1. Universo: NC publicadas con fecha contable desde el 09-10-2026 que devolvieron costo a la 111009 (Debe 111009 / Haber 41410101).",
              "2. Saldo de la 111009 de cada pedido: despachos (asientos de stock), boletas, facturas, NC y devoluciones. Se reparte entre sus NC por fecha, con tope en el costo que devolvió cada una, menos lo ya compensado.",
              f"3. Ya compensado: líneas del Haber 111009 publicadas cuya etiqueta lleva «{MARCA_COMP}» y el número de la NC.",
              "4. Clase (destino del producto): volvió a bodega (hay devolución en Odoo o ticket recepcionado), nunca salió (sin despacho hecho), entregado sin retorno (salió y no volvió), por confirmar (Mercado Libre dice que volvió, que no lo entregó o que no salió; o menos de 30 días).",
              f"5. Qué se hace con el pendiente (sobre ${TOL} y NC con más de {DIAS} días): «{ASIENTO}» = nunca salió, entregado sin retorno y volvió a bodega con devolución en Odoo pero con saldo de más; «{RECLASIFICAR}» = ticket recepcionado sin devolución en Odoo (el producto entró a BPV a mano: la contrapartida es la de ese ingreso, no el costo de venta); «{CONFIRMAR}» = por confirmar; «{PROP_APARTE}» = lote NC-ML-135.",
              "6. Entran al asiento solo las filas «Asiento mensual». La columna «Incluir en asiento» se puede cambiar a mano. «Motivo NC» y «Otras NC de la boleta» ayudan a revisar: NC por descuento o diferencia de precio devuelven el costo entero sin producto; si las NC de una boleta suman más que la boleta, puede haber una NC repetida (la revisa Facturación).",
              "7. Fuera: pedidos despachados desde bodegas Full (la regla 45 lleva su costo a la 41410109).",
              "8. Boleta anterior al 09-10 con despacho posterior: la venta nunca registró costo y el despacho quedó en la 111009; si el producto volvió, ese saldo entra al asiento como «volvió a bodega»."]:
        me.append([t])
    me.column_dimensions["A"].width = 160
    wb.save(out)
    return det


def main():
    ap = argparse.ArgumentParser(description="Lista mensual del costo devuelto por NC sin producto (solo lectura)")
    ap.add_argument("--corte", help="último día del mes de la lista (AAAA-MM-DD); por defecto, fin del mes anterior")
    ap.add_argument("--out", help="ruta del Excel")
    a = ap.parse_args()
    hoy = datetime.date.today()
    corte = (datetime.date.fromisoformat(a.corte) if a.corte else hoy.replace(day=1) - datetime.timedelta(days=1))
    root = Path(__file__).parent
    df = analizar(conectar(root), hoy)
    out = a.out or str(root / "data" / "outputs" / f"Lista_compensacion_NC_sin_producto_{corte:%Y-%m}.xlsx")
    det = lista_mensual(df, corte, datetime.datetime.now().strftime("%d-%m-%Y %H:%M"), out)
    incl = det[det["Qué se hace"].eq(ASIENTO)]
    print(f"NC analizadas: {len(df)} | en la lista: {len(det)} | al asiento: {len(incl)} NC · ${incl['Pendiente'].sum():,.0f}".replace(",", "."))
    print(f"Excel: {out}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
