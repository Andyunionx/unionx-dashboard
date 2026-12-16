# -*- coding: utf-8 -*-
"""Pulso NC semanal (lunes) — estado del ciclo de notas de crédito.

REDISEÑO 07-09-2026 (Andrés). El pulso mostraba "NC por emitir" con un criterio
más laxo que el del agente que las emite: pedía solo boleta posteada y sin NC,
sin validar el plazo legal de 3 meses ni el resto de las reglas. Resultado: 433
casos "emitibles" de los cuales solo 57 lo eran de verdad. El resto se acumulaba
sin salida y el número subía semana a semana en vez de mostrar linealidad.

Ahora el pulso mide EL MISMO universo sobre el que actúa el agente y separa por
QUIÉN TIENE QUE ACTUAR:

  0. EMITIDAS por el agente la semana pasada  -> nadie, es la foto de lo hecho
  1. DEVOLUCIÓN (agente `agente_tickets_nc.py`, corrido en DRY-RUN por este script)
       EN COLA          -> nadie: sale sola en la próxima corrida horaria
       RETENIDAS        -> Max: cumplen las reglas pero no están en la lista autorizada
       MANUAL           -> Facturación: canales que se emiten a mano (nc_reglas.py)
       OC POR CORREGIR  -> Max: la OC del ticket no calza con un pedido de Odoo (sin las compras de
                           más de 6 meses, que pasan a fuera de plazo: Andrés 14-dic)
       TIENDA O SIN PEDIDO -> Facturación: devoluciones de tienda con número de guía y OC incompletas
                           o inexistentes en Odoo; se cruzan con la liquidación del canal (14-dic)
       POR REVISAR      -> Max: producto/cantidad del ticket no calza con la boleta
       FUERA DE PLAZO   -> solo en el Excel, no en el correo (Andrés 20-10: 708 de las
                           915 OC tenían la boleta pagada)
       EXCLUIDA         -> Fulfillment (se descuenta en la liquidación, no lleva NC)
     Hasta el 19-10 esta sección leía las planillas SAC (agente_nc.py), que ya no se
     actualizan: mostraba las mismas cifras semana tras semana (Max, 19-10).
  2. CANCELACIÓN — SIN AGENTE, y así se mantiene (decisión Andrés 07-09).
       El pulso solo informa y presiona; nadie emite NC de cancelación en
       automático. Quien valida con el marketplace es FACTURACIÓN.

El reloj del plazo (6 meses desde el 25-nov-2026, antes 3) corre desde la fecha de la BOLETA, no desde la
fecha en que se registró la cancelación en Odoo (que es lo que se usaba antes y
hacía ver todo como reciente).

REGLA PERMANENTE: este pulso INFORMA — nunca crea NC en Odoo.
"""
_DOC_ANTERIOR = """Pulso NC semanal (lunes) — NC por emitir por DEVOLUCIÓN y por CANCELACIÓN, por mes y canal.

Origen: inputs de Víctor 04/05-08-2026 (vía Andrés + su respuesta al borrador):
  1. Fulfillment NO lleva NC (se descuenta en la liquidación factura) → excluido.
  2. Cancelación — CRITERIO VÍCTOR (05-08): NC directa = pedido cancelado + boleta
     posteada + SIN DESPACHO. Los cancelados CON despacho son devoluciones
     marketplace (Paris/Fala/Walmart/Ripley pagan y luego descuentan) → validar
     estado seller antes de NC. Barridas masivas (16-jun/fines-jul, resoluciones
     de marketplace sincronizadas por el conector) fuera del pulso.
  3. REGLA PERMANENTE: este pulso INFORMA — nunca crea NC en Odoo.

Pipeline lunes: agente_nc.py (refresca universo SAC+Odoo) → este script.
NOTA: la sección cancelación hoy lee el archivo auditado estático
(NC_cancelados_AUDITADO_v4_20260805.xlsx); antes de encronar hay que hacer vivo
ese recálculo (cancelados 2026 + boleta + flag despachado + filtros de auditoría).

Uso: python pulso_nc_semanal.py [--draft]   (--draft: envía SOLO a DRAFT_TO)
Destinatarios producción (EMAIL_TO env o default): camila@melollevo.cl,
favila@melollevo.cl (Fernanda Ávila), victor@grupoeter.cl, maximiliano@unionx.cl,
facturacion@melollevo.cl + andres@unionx.cl en copia.

RECONSTRUIDO 13-08-2026: el original (05-08) fue borrado del disco por el sync
de Drive antes de llegar a git — mismo patrón que agente_nc.py.
"""
import os, sys, re, json, time, argparse, datetime, base64, mimetypes
from pathlib import Path
import pandas as pd

sys.stdout.reconfigure(encoding='utf-8')
ROOT = Path(__file__).parent
OUT = ROOT / "data" / "outputs"
AZ = "#1E3A5F"; GR = "#EBF0F8"; AMB = "#FFF3CD"

TO_PROD = [e.strip() for e in os.environ.get(
    "EMAIL_TO",
    "camila@melollevo.cl,favila@melollevo.cl,victor@grupoeter.cl,"
    "maximiliano@unionx.cl,facturacion@melollevo.cl").split(",") if e.strip()]
CC_PROD = ["andres@unionx.cl"]
DRAFT_TO = ["victor@grupoeter.cl"]; DRAFT_CC = ["andres@unionx.cl"]

# Plazo legal para emitir una NC con rebaja de IVA, contado desde la fecha de la boleta.
# 6 meses (art. 70 LIVS, Ley 21.398; Víctor 25-nov-2026). Debe ser igual a nc_reglas.PLAZO_NC_MESES.
PLAZO_NC_MESES = 6
# Boletas anteriores a 2026 son legacy (BSALE, decisión 20-jul): no entran a "fuera de plazo".
DESDE_BOLETA = "2026-01-01"
# Marca que el agente deja en `ref` de las NC que emite.
TAG_AGENTE = "AGENTE-PV"


def fmt(n): return "$" + "{:,.0f}".format(n).replace(",", ".")
def miles(n): return "{:,.0f}".format(n).replace(",", ".")


def tabla_html(df, index_name="mes", conteos=()):
    """`conteos`: columnas que son cantidades (se muestran sin signo $)."""
    cols = df.columns.tolist()
    head = "".join(f'<th style="padding:5px 10px;">{c}</th>' for c in [index_name] + cols)
    rows = ""
    for i, (idx, r) in enumerate(df.iterrows()):
        tds = "".join(f'<td style="padding:5px 10px;text-align:right;">'
                      f'{(miles(v) if c in conteos else fmt(v)) if v else "—"}</td>' for c, v in r.items())
        rows += f'<tr style="background:{GR if i % 2 == 0 else "#fff"};"><td style="padding:5px 10px;">{idx}</td>{tds}</tr>'
    return (f'<table style="border-collapse:collapse;font-size:12px;margin:6px 0;">'
            f'<tr style="background:{AZ};color:#fff;text-align:left;">{head}</tr>{rows}</table>')


def enviar(asunto, html, adjunto_path, to, cc):
    from email.message import EmailMessage
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    cj = os.environ.get("GMAIL_TOKEN_JSON", "")
    info = json.loads(cj) if cj else json.load(open(ROOT / "agente-comex/config/token.json"))
    creds = Credentials.from_authorized_user_info(info, info.get("scopes"))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    svc = build("gmail", "v1", credentials=creds)
    msg = EmailMessage()
    msg["To"] = ", ".join(to); msg["Cc"] = ", ".join(cc)
    msg["From"] = "andres@unionx.cl"; msg["Subject"] = asunto
    msg.add_alternative(html, subtype="html")
    mt, st = (mimetypes.guess_type(str(adjunto_path))[0]).split("/")
    msg.add_attachment(Path(adjunto_path).read_bytes(), maintype=mt, subtype=st,
                       filename=Path(adjunto_path).name)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    for i in range(3):
        try:
            return svc.users().messages().send(userId="me", body={"raw": raw}).execute()["id"]
        except Exception as e:
            print(f"send intento {i+1}: {type(e).__name__}"); time.sleep(8)


def _rpc_conn():
    import xmlrpc.client, time as _t
    cfg = json.load(open(ROOT / "odoo/odoo_config.json"))["produccion"]
    pw = os.environ.get("ANDRES_ODOO_PASSWORD", "") or (ROOT / "odoo/.odoo_pass").read_text().strip()
    uid = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/common").authenticate(cfg["db_name"], cfg["username"], pw, {})
    def rpc(model, method, args, kw=None):
        for i in range(3):
            try:
                return xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/object").execute_kw(
                    cfg["db_name"], uid, pw, model, method, args, kw or {})
            except Exception:
                if i == 2:
                    raise
                _t.sleep(5)
    return rpc


def devoluciones_agente(hoy):
    """Corre el agente de tickets en DRY-RUN (no escribe nada en Odoo: ni NC ni campos) y
    devuelve las hojas de su Excel de validación. Así el pulso mide exactamente el mismo
    universo y las mismas reglas que el agente que emite (nc_reglas.py)."""
    import subprocess
    xls = OUT / f"NC_agente_dryrun_{hoy:%Y%m%d}.xlsx"
    r = subprocess.run([sys.executable, str(ROOT / "agente_tickets_nc.py"), "--dry-run", "--excel", str(xls)],
                       cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
    print(r.stdout[-1200:])
    if r.returncode != 0 or not xls.exists():
        raise RuntimeError(f"el agente en dry-run falló (exit {r.returncode}): {r.stderr[-600:]}")
    return pd.read_excel(xls, sheet_name=None)


# Devolución de tienda: el ticket trae el número de guía de Paris o Falabella tienda, que no está en ningún
# campo de Odoo («PARIS TIENDA-18630361491», «Falabella-Guia-171520084»).
RE_TIENDA = r"(?i)tienda|gu[ií]a"


def buscar_pedidos(d):
    """Búsqueda amplia de los tickets «pedido no encontrado»: cada número de 6 o más dígitos de la OC y del
    título (y la OC si es alfanumérica) se busca como PARTE del nombre, la referencia del canal, la del
    cliente o el pack de Yuju. Se acepta un pedido si el número es el del pedido o le faltan a lo más 2
    dígitos (OC incompleta); un número corto dentro de una referencia larga no cuenta (falso cruce).
    → {índice de la fila: [(pedido, fecha AAAA-MM-DD)]}"""
    nums = {}
    for idx, r in d.iterrows():
        oc, tit = str(r.get("oc") or ""), str(r.get("titulo") or "")
        ns = set(re.findall(r"\d{6,}", oc + " " + tit))
        if oc and not oc.isdigit() and len(oc) >= 5 and re.search(r"\d", oc):
            ns.add(re.sub(r"[-_]?A$", "", oc.strip("#")))
        nums[idx] = ns
    todos = sorted({n for ns in nums.values() for n in ns})
    hits = {}
    campos = ["name", "channel_order_reference", "client_order_ref", "yuju_pack_id"]
    for i in range(0, len(todos), 20):
        ch = todos[i:i+20]
        dom = ["|"] * (len(ch) * len(campos) - 1) + [(f, "ilike", n) for n in ch for f in campos]
        for o in _jrpc("sale.order", "search_read", dom, fields=campos + ["date_order"], limit=5000):
            for n in ch:
                for f in campos:
                    v = str(o.get(f) or "")
                    ok = (n.lower() in v.lower() if not n.isdigit() else
                          any(n in run and len(run) <= len(n) + 2 for run in re.findall(r"\d+", v)))
                    if ok:
                        hits.setdefault(n, {})[o["name"]] = str(o.get("date_order") or "")[:10]
                        break
    return {idx: sorted({(p, f) for n in ns for p, f in hits.get(n, {}).items()}) for idx, ns in nums.items()}


def separar_oc_por_corregir(d, hoy):
    """Andrés, 14-dic (Max revisó las 40 «OC por corregir» del pulso 50):
    (a) Si la compra tiene más de PLAZO_NC_MESES meses ya no puede llevar NC: el ticket pasa a «fuera de
        plazo». La compra es anterior a la creación del ticket, así que basta con que el ticket, o el pedido
        que se encontró (el más reciente), sea anterior al límite.
    (b) Las devoluciones de tienda que traen el número de guía y las OC incompletas o que no existen en
        Odoo, ni buscando por parte del número, van a un grupo aparte: Facturación las cruza con la
        liquidación del canal.
    Sigue con Max lo demás: OC vacía, con más de un pedido, o encontrada buscando por parte del número
    (el pedido probable queda en la columna «búsqueda en Odoo»).
    → (por corregir, fuera de plazo, tienda o sin pedido)"""
    d = d.copy()
    d["búsqueda en Odoo"] = ""
    if not len(d):
        return d, d, d
    lim = str((pd.Timestamp(hoy) - pd.DateOffset(months=PLAZO_NC_MESES)).date())
    no_enc = d["motivo"].astype(str).str.contains("pedido no encontrado")
    tienda = d["titulo"].astype(str).str.contains(RE_TIENDA, regex=True)
    try:
        hall = buscar_pedidos(d[no_enc & ~tienda])
    except Exception as e:
        print(f"[oc-por-corregir][WARN] búsqueda amplia falló ({type(e).__name__}: {e}); quedan con Max")
        hall = None
    grupo = {}
    for idx, r in d.iterrows():
        creado = str(r.get("creado") or "")[:10]
        encontrados = (hall or {}).get(idx, [])
        fechas = [f for f in [str(r.get("fecha pedido") or "")[:10]] if f and f != "nan"] or [f for _, f in encontrados if f]
        if creado and creado != "nan" and creado < lim:
            grupo[idx], nota = "plazo", f"compra con más de {PLAZO_NC_MESES} meses: ticket creado el {creado}"
        elif fechas and max(fechas) < lim:
            grupo[idx], nota = "plazo", f"compra con más de {PLAZO_NC_MESES} meses: pedido del {max(fechas)}"
        elif tienda[idx]:
            grupo[idx], nota = "tienda", "devolución de tienda con número de guía (la guía no está en Odoo)"
        elif no_enc[idx] and hall is not None and not encontrados:
            grupo[idx], nota = "tienda", "OC incompleta o inexistente en Odoo (buscada también por parte del número)"
        else:
            grupo[idx], nota = "max", ""
        if encontrados:
            nota = "; ".join(x for x in [nota, "posible pedido: " + ", ".join(f"{p} ({f})" for p, f in encontrados[:3])] if x)
        d.loc[idx, "búsqueda en Odoo"] = nota
    g = pd.Series(grupo)
    return d[g == "max"], d[g == "plazo"], d[g == "tienda"]


def oc_y_monto(d, col):
    """(OC distintas, monto) — el monto viene repetido en cada ticket de la misma OC."""
    if not len(d):
        return 0, 0
    u = d.drop_duplicates("oc")
    return len(u), u[col].sum()


def nc_emitidas_agente(desde, hasta):
    """NC que el agente emitió en la ventana, con la boleta que reversan y su
    fecha de venta. Es la sección 0 del pulso: la foto de lo ya ejecutado."""
    rpc = _rpc_conn()
    ncs = rpc("account.move", "search_read",
              [[("move_type", "=", "out_refund"), ("ref", "like", f"%{TAG_AGENTE}%"),
                ("invoice_date", ">=", str(desde)), ("invoice_date", "<=", str(hasta))]],
              {"fields": ["name", "invoice_date", "amount_total", "state", "ref",
                          "reversed_entry_id", "l10n_cl_dte_status"], "limit": 5000})
    if not ncs:
        return pd.DataFrame()
    d = pd.DataFrame(ncs)
    oid = [r[0] for r in d["reversed_entry_id"] if r]
    bol = {}
    for i in range(0, len(oid), 300):
        for b in rpc("account.move", "read", [oid[i:i+300]],
                     {"fields": ["id", "name", "invoice_date", "invoice_origin"]}):
            bol[b["id"]] = b
    gb = lambda r, c: bol.get(r[0], {}).get(c) if r else None
    d["boleta"] = d["reversed_entry_id"].map(lambda r: gb(r, "name"))
    d["fecha_venta"] = pd.to_datetime(d["reversed_entry_id"].map(lambda r: gb(r, "invoice_date")),
                                      errors="coerce")
    d["pedido"] = d["reversed_entry_id"].map(lambda r: str(gb(r, "invoice_origin") or ""))
    d["fecha_nc"] = pd.to_datetime(d["invoice_date"], errors="coerce")
    d["dias_venta_a_nc"] = (d["fecha_nc"] - d["fecha_venta"]).dt.days
    d["tickets"] = d["ref"].map(lambda r: ", ".join("#" + x for x in re.findall(r"#(\d+)", str(r))))

    # motivo y estado del producto, desde el ticket que originó la NC
    trefs = sorted({x for r in d["ref"] for x in re.findall(r"#(\d+)", str(r))})
    tk = {}
    for i in range(0, len(trefs), 200):
        try:
            for t in _jrpc("helpdesk.ticket", "search_read",
                           [["ticket_ref", "in", [int(x) for x in trefs[i:i+200]]]],
                           fields=["ticket_ref", "properties"], limit=1000):
                tk[str(t["ticket_ref"])] = t
        except Exception as e:
            print(f"[nc-agente][WARN] tickets: {type(e).__name__}")
            break

    def _prop(t, etiqueta):
        for p in (t.get("properties") or []):
            if str(p.get("string") or "").strip().lower() != etiqueta.lower():
                continue
            v = p.get("value")
            if v in (None, False, ""):
                return ""
            if p.get("type") == "selection":
                return dict(p.get("selection") or []).get(v, str(v))
            if p.get("type") == "many2one" and isinstance(v, list):
                return str(v[1])
            return str(v)
        return ""

    def _agg(ref, etiqueta):
        vals = {_prop(tk[x], etiqueta) for x in re.findall(r"#(\d+)", str(ref)) if x in tk}
        vals = sorted(v for v in vals if v)
        return " / ".join(vals)

    for col, et in [("motivo", "Motivo"), ("estado_producto", "Estado"),
                    ("canal", "Canal"), ("producto", "Producto Comprado"),
                    ("resolucion", "Resolución")]:
        d[col] = d["ref"].map(lambda r: _agg(r, et))
    d = d.drop(columns=["reversed_entry_id", "invoice_date"])
    return d.sort_values("amount_total", ascending=False)


def _jrpc(model, method, dominio, **kw):
    """JSON-RPC: el campo `properties` de helpdesk trae nulos que XML-RPC no
    sabe serializar."""
    import requests
    cfg = json.load(open(ROOT / "odoo/odoo_config.json"))["produccion"]
    pw = os.environ.get("ANDRES_ODOO_PASSWORD", "") or (ROOT / "odoo/.odoo_pass").read_text().strip()
    import xmlrpc.client
    uid = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/common").authenticate(
        cfg["db_name"], cfg["username"], pw, {})
    r = requests.post(cfg["url"] + "/jsonrpc", json={"jsonrpc": "2.0", "method": "call", "params": {
        "service": "object", "method": "execute_kw",
        "args": [cfg["db_name"], uid, pw, model, method, [dominio], kw]}, "id": 1}, timeout=300).json()
    if "error" in r:
        raise RuntimeError(str(r["error"])[:200])
    return r["result"]


def salidas_sin_pedido(hoy) -> pd.DataFrame:
    """Caso S300123 (12-nov): despachos a cliente SIN pedido de los últimos 7 días. Un reenvío hecho así
    deja el pedido y el inventario descuadrados (las unidades devueltas quedan en BPV y salen de CA1).
    Fuera: envíos a Full (OUT a cliente + devolución a la bodega Full, casi siempre el mismo día)."""
    desde = str(hoy - datetime.timedelta(days=7))
    ps = _jrpc("stock.picking", "search_read", [("picking_type_code", "=", "outgoing"), ("state", "=", "done"),
               ("sale_id", "=", False), ("date_done", ">=", desde), ("location_dest_id.usage", "=", "customer")],
               fields=["id", "name", "origin", "partner_id", "date_done", "location_id", "create_uid", "note", "return_ids", "move_ids"])
    if not ps:
        return pd.DataFrame()
    ret_ids = [r for p in ps for r in p["return_ids"]]
    ret = {r["id"]: r for r in _jrpc("stock.picking", "read", ret_ids, fields=["location_dest_id", "state"])} if ret_ids else {}
    mv_ids = [m for p in ps for m in p["move_ids"]]
    mv = _jrpc("stock.move", "read", mv_ids, fields=["picking_id", "product_id", "quantity"]) if mv_ids else []
    costo = {}
    for l in (_jrpc("stock.valuation.layer", "search_read", [("stock_move_id", "in", mv_ids)], fields=["stock_move_id", "value"]) if mv_ids else []):
        costo[l["stock_move_id"][0]] = costo.get(l["stock_move_id"][0], 0) + abs(l["value"])
    filas = []
    for p in ps:
        if any(str((ret.get(r) or {}).get("location_dest_id", [0, ""])[1]).split("/")[0].startswith(("BF", "BKC1"))
               and ret[r]["state"] != "cancel" for r in p["return_ids"]):
            continue   # envío a Full
        ms = [m for m in mv if m["picking_id"] and m["picking_id"][0] == p["id"]]
        o = str(p["origin"] or "").strip()
        tipo = ("Postventa (pick PV: cambio o reenvío)" if o.upper().startswith("PV") else
                "reenvío web" if o.startswith("#") or o.upper().endswith("RE") else
                "sin origen" if not o else "otro")
        filas.append({"despacho": p["name"], "fecha": str(p["date_done"])[:10], "tipo": tipo, "origen": o,
                      "cliente": p["partner_id"][1] if p["partner_id"] else "", "desde": p["location_id"][1],
                      "creado por": p["create_uid"][1] if p["create_uid"] else "",
                      "nota": re.sub(r"<[^>]+>|\s+", " ", p["note"] or "").strip()[:150],
                      "productos": ", ".join(f"{m['product_id'][1][:40]} ×{m['quantity']:g}" for m in ms),
                      "unidades": sum(m["quantity"] for m in ms), "costo": round(sum(costo.get(m["id"], 0) for m in ms))})
    return pd.DataFrame(filas).sort_values(["tipo", "fecha"]) if filas else pd.DataFrame()


def recompute_cancelados() -> pd.DataFrame:
    """Recalcula EN VIVO el universo de cancelados 2026 con boleta y sin NC.
    Filtros de auditoría (04/05-08): sin NC por reversa directa, sin fulfillment,
    flag despachado (criterio Víctor), y BARRIDAS del conector (los 972 pedidos que
    canceló en masa el 16-jun y a fines de julio, lista fija en data/nc_barridas_972.csv:
    se excluyen y se informan aparte)."""
    import xmlrpc.client, time as _t
    cfg = json.load(open(ROOT / "odoo/odoo_config.json"))["produccion"]
    pw = os.environ.get("ANDRES_ODOO_PASSWORD", "") or (ROOT / "odoo/.odoo_pass").read_text().strip()
    uid = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/common").authenticate(cfg["db_name"], cfg["username"], pw, {})
    def rpc(model, method, args, kw=None):
        for i in range(3):
            try:
                return xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/object").execute_kw(
                    cfg["db_name"], uid, pw, model, method, args, kw or {})
            except Exception:
                if i == 2:
                    raise
                _t.sleep(5)
    canc = rpc("sale.order", "search_read",
               [[("state", "=", "cancel"), ("create_date", ">=", "2026-01-01"), ("invoice_ids", "!=", False)]],
               {"fields": ["id", "name", "team_id", "invoice_ids", "channel_order_reference", "write_date"]})
    inv_ids = sorted({i for s in canc for i in s["invoice_ids"]})
    invs = {}
    for i in range(0, len(inv_ids), 300):
        for v in rpc("account.move", "read", [inv_ids[i:i+300]],
                     {"fields": ["move_type", "state", "payment_state", "name", "amount_total", "invoice_date"]}):
            invs[v["id"]] = v
    # NC por reversa directa de las boletas
    bol_ids = [v["id"] for v in invs.values() if v["move_type"] == "out_invoice" and v["state"] == "posted"]
    rev = set()
    for i in range(0, len(bol_ids), 300):
        for r in rpc("account.move", "search_read",
                     [[("move_type", "=", "out_refund"), ("state", "=", "posted"),
                       ("reversed_entry_id", "in", bol_ids[i:i+300])]], {"fields": ["reversed_entry_id"]}):
            rev.add(r["reversed_entry_id"][0])
    # fulfillment + despachado por pedido
    oids = [s["id"] for s in canc]
    ff, desp = set(), set()
    for i in range(0, len(oids), 200):
        for p in rpc("stock.picking", "search_read", [[("sale_id", "in", oids[i:i+200])]],
                     {"fields": ["sale_id", "location_id", "state", "picking_type_id"]}):
            bod = str(p["location_id"][1] if p["location_id"] else "").split("/")[0]
            if bod.startswith("BF"):
                ff.add(p["sale_id"][0])
            if p["state"] == "done":
                desp.add(p["sale_id"][0])
    def canal_de(s):
        ref = str(s.get("channel_order_reference") or "")
        t = s["team_id"][1] if s["team_id"] else ""
        if ref.startswith("#"): return "Shopify"
        if ref.startswith("20000"): return "Mercado Libre"
        if ref.isdigit() and len(ref) == 10: return "Falabella"
        if t and t != "Melollevo": return t
        return "Otro marketplace"
    rows, ff_rows = [], []
    for s in canc:
        ivs = [invs[i] for i in s["invoice_ids"] if i in invs]
        bol = [v for v in ivs if v["move_type"] == "out_invoice" and v["state"] == "posted"
               and v["payment_state"] != "reversed" and v["id"] not in rev]
        ncs = [v for v in ivs if v["move_type"] == "out_refund" and v["state"] == "posted"]
        if not bol or ncs:
            continue
        b = bol[0]
        r = {"pedido": s["name"], "canal": canal_de(s), "mes": str(b["invoice_date"])[:7],
             # fecha EXACTA de la boleta: es el reloj del plazo legal (PLAZO_NC_MESES)
             "fecha_boleta": str(b["invoice_date"])[:10],
             "boleta": b["name"], "monto": b["amount_total"], "pago_boleta": b["payment_state"],
             "despachado": s["id"] in desp, "dia_cancel": str(s["write_date"])[:10]}
        # Fulfillment se excluye (el marketplace lo descuenta en la liquidación,
        # no lleva NC) pero se guarda aparte para poder informar cuánto es.
        (ff_rows if s["id"] in ff else rows).append(r)
    globals()["_CANCEL_FF"] = pd.DataFrame(ff_rows)
    C = pd.DataFrame(rows)
    if C.empty:
        C = pd.DataFrame(columns=["pedido", "canal", "mes", "boleta", "monto", "pago_boleta",
                                  "despachado", "dia_cancel", "origen"])
        return C
    # Barridas: lista FIJA de los 972 pedidos clasificados por Yohana (ago-2026). Hasta el
    # 20-10 se detectaban como «día con más de 50 cancelados por fecha de modificación»,
    # pero cualquier edición masiva posterior los confundía (el 19-10, 101 pedidos
    # cancelados normales quedaron escondidos como barrida).
    barr = set(pd.read_csv(ROOT / "data" / "nc_barridas_972.csv", dtype=str)["pedido"])
    C["origen"] = C["pedido"].astype(str).map(lambda p: "Barrida conector" if p in barr else "Cancelación orgánica")
    print(f"[cancelados-vivo] {len(C)} casos | en la lista de barridas: {(C['origen'] != 'Cancelación orgánica').sum()}")
    return C


def main():
    ap = argparse.ArgumentParser()
    # OJO: --draft NO crea un borrador, ENVÍA el correo a DRAFT_TO (Víctor).
    # Para probar sin mandarle nada a nadie, usar --no-enviar.
    ap.add_argument("--draft", action="store_true",
                    help="envía SOLO a DRAFT_TO (Víctor) — sigue siendo un envío real")
    ap.add_argument("--no-enviar", action="store_true",
                    help="calcula, escribe el Excel y muestra el resumen, sin enviar nada")
    a = ap.parse_args()
    hoy = datetime.date.today()
    semana = hoy.isocalendar()[1]

    # --- sección 1: devoluciones, desde los tickets de postventa con las reglas del
    # agente (corrida en dry-run). Desglose por canal solo en el Excel (Andrés 07-09).
    H = devoluciones_agente(hoy)

    def hoja(nombre, cols):
        # una hoja vacía viene sin columnas: se completan para que los filtros no fallen
        d = H.get(nombre, pd.DataFrame())
        return d.reindex(columns=list(dict.fromkeys(list(d.columns) + cols)))
    em = hoja("1 Emitiría el agente", ["oc", "pedido", "monto estimado"])
    ret = hoja("1b Retenidas", ["oc", "pedido", "monto estimado"])
    rev = hoja("2 Agente - revisar", ["estado", "titulo", "motivo", "oc", "pedido", "fecha boleta", "monto estimado OC",
                                      "creado", "fecha pedido"])
    man = hoja("3 Manuales", ["grupo", "estado NC", "oc", "pedido", "fecha boleta", "monto estimado OC", "creado"])
    mot = rev["motivo"].astype(str)
    es_rev = rev["estado"] == "revisar"
    ff = rev[mot.str.contains("Fulfillment")]
    oc_mal = rev[es_rev & mot.str.contains("pedido no encontrado|pedido ambiguo|sin Nº de orden")]
    # Andrés, 14-dic: las compras de más de 6 meses salen de la lista de Max (van a fuera de plazo) y las de
    # tienda con guía u OC inexistente pasan a un grupo de Facturación.
    oc_mal, oc_vieja, sin_ped = separar_oc_por_corregir(oc_mal, hoy)
    # Max, 9-nov: los tickets de canales manuales (Kitchen, Fidelización…) cuya OC no calza con un
    # pedido desaparecían del pulso (la hoja de manuales solo muestra los que tienen NC pendiente).
    # Van en una línea aparte, solo los del plazo de la NC (después ya no rebaja IVA).
    man_mal = man[man["estado NC"].astype(str).str.contains("pedido no encontrado|pedido ambiguo|sin Nº de orden")
                  & (man.get("creado", pd.Series("", index=man.index)).astype(str) >= str((pd.Timestamp(hoy) - pd.DateOffset(months=PLAZO_NC_MESES)).date()))]
    plazo = pd.concat([rev[mot.str.contains("fuera de plazo")],
                       man[man["estado NC"].astype(str).str.startswith("fuera de plazo")]], ignore_index=True)
    plazo = plazo[plazo["fecha boleta"].astype(str) >= DESDE_BOLETA]
    # Las de «OC por corregir» con compra de más de 6 meses no tienen boleta: entran sin el filtro de fecha.
    plazo = pd.concat([plazo, oc_vieja], ignore_index=True)
    dif = rev[es_rev & ~mot.str.contains("Fulfillment|fuera de plazo|pedido no encontrado|pedido ambiguo|sin Nº de orden")]
    manual = man[man["estado NC"].astype(str).str.startswith("PENDIENTE NC")]
    n_reenv_man = manual[manual["estado NC"].astype(str).str.contains("posible reenvío")]["oc"].nunique()
    n_plazo, m_plazo = oc_y_monto(plazo, "monto estimado OC")
    n_man, m_man = oc_y_monto(manual, "monto estimado OC")
    n_ff = ff["oc"].nunique()
    try:
        sal_sp = salidas_sin_pedido(hoy)
    except Exception as e:
        print(f"[salidas-sin-pedido][WARN] {type(e).__name__}: {e}")
        sal_sp = pd.DataFrame()
    sal_np = sal_sp[~sal_sp["tipo"].str.startswith("Postventa")] if len(sal_sp) else sal_sp
    n_sal_np = len(sal_np)
    li_sal = ("" if not n_sal_np else
              f"<li><b>SALIDAS A CLIENTE SIN PEDIDO — {miles(n_sal_np)} despachos · {fmt(sal_np['costo'].sum())} a costo</b> "
              f"(últimos 7 días, sin contar {miles(len(sal_sp) - n_sal_np)} picks PV de Postventa): reenvíos o salidas manuales "
              f"que no quedan ligados a la venta; si fue un reenvío, el pedido y el inventario quedan descuadrados. "
              f"<b>→ Max y bodega</b>: ligarlas al pedido o explicarlas.</li>")
    ped_dev = {str(p) for d in (em, ret, rev, man) if "pedido" in d for p in d["pedido"].dropna() if str(p)}

    # --- sección 0: lo que el agente YA emitió en los últimos 7 días
    lunes_ant = hoy - datetime.timedelta(days=7)
    try:
        emitidas = nc_emitidas_agente(lunes_ant, hoy)
    except Exception as e:
        print(f"[nc-agente][WARN] {type(e).__name__}: {e}")
        emitidas = pd.DataFrame()
    # La dimensión que explica el volumen es la FECHA DE VENTA que se reversa,
    # no el canal (el canal se ve en el Excel). Decisión Andrés 07-09.
    piv_emit = pd.DataFrame()
    if len(emitidas):
        e = emitidas.copy()
        e["Mes de la venta"] = e["fecha_venta"].dt.strftime("%Y-%m").fillna("sin fecha")
        e["est"] = e["estado_producto"].replace("", "sin dato")
        piv_emit = e.pivot_table(index="Mes de la venta", columns="est",
                                 values="amount_total", aggfunc="sum").fillna(0)
        piv_emit["TOTAL"] = piv_emit.sum(axis=1)
        piv_emit = piv_emit.sort_index()

    # --- sección 2: cancelaciones EN VIVO. CRITERIO VÍCTOR (05-08): NC directa =
    # cancelado + boleta + SIN despacho. Con despacho = validar estado seller.
    # Barridas del conector fuera (lista fija de 972 pedidos).
    try:
        C = recompute_cancelados()
        C.to_excel(OUT / f"NC_cancelados_vivo_{hoy:%Y%m%d}.xlsx", index=False)
    except Exception as e:
        print(f"[cancelados-vivo][WARN] {type(e).__name__}: {e} -> archivo auditado estático")
        C = pd.read_excel(OUT / "NC_cancelados_AUDITADO_v4_20260805.xlsx")
    barridas = C[(C["origen"] != "Cancelación orgánica") & ~C["pedido"].astype(str).isin(ped_dev)]
    C = C[C["origen"] == "Cancelación orgánica"]
    # dedupe contra la sección devoluciones (un pedido no puede estar en ambas): los
    # cancelados con ticket de devolución se informan arriba, donde el agente los emite.
    en_dev = C["pedido"].astype(str).isin(ped_dev)
    C_dev = C[en_dev]
    C = C[~en_dev]
    # El reloj del plazo corre desde la BOLETA, no desde `dia_cancel` (que es
    # cuándo se registró la cancelación en Odoo y hacía ver todo como reciente).
    C = C.copy()
    ref_can = pd.to_datetime(C.get("fecha_boleta"), errors="coerce")
    if ref_can.isna().all():
        ref_can = pd.to_datetime(C["mes"].astype(str) + "-01", errors="coerce")
    C["dias_para_vencer"] = (ref_can + pd.DateOffset(months=PLAZO_NC_MESES)
                             - pd.Timestamp(hoy)).dt.days
    C["vencida"] = C["dias_para_vencer"] < 0
    nucleo = C[~C["despachado"] & ~C["vencida"]]      # Facturación: emitir
    pagados = C[C["despachado"] & ~C["vencida"]]      # Facturación: validar con el marketplace
    vencidas = C[C["vencida"]]                        # Víctor: cómo se regulariza
    piv_can = None   # idem: el detalle por canal y mes va en el Excel
    cff = globals().get("_CANCEL_FF", pd.DataFrame())

    # --- sección 3: costo devuelto sin producto (fase 1 de la mejora del agente NC, OK Andrés 16-12).
    # Solo lee Odoo. Si falla, el pulso sale igual, sin el bloque. Se apaga con DISABLE_COSTO_SIN_PRODUCTO=1.
    csp, sec3 = None, ""
    if os.environ.get("DISABLE_COSTO_SIN_PRODUCTO", "") != "1":
        try:
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            import nc_costo_sin_producto as CSP
            csp = CSP.bloque_pulso(CSP.analizar(CSP.conectar(ROOT), hoy))
            sec3 = CSP.html_pulso(csp, fmt, miles, AZ)
        except Exception as e:
            print(f"[costo-sin-producto][WARN] {type(e).__name__}: {e} -> el pulso sale sin el bloque 3")
            csp, sec3 = None, ""

    def semaforo(df):
        b = pd.cut(df["dias_para_vencer"], [-10**6, 0, 15, 30, 10**6],
                   labels=["ya vencido", "vence en menos de 15 días", "vence en 15 a 30 días", "más de 30 días"])
        r = df.groupby(b, observed=False).agg(pedidos=("pedido", "size"), monto=("monto", "sum"))
        return r[r["pedidos"] > 0]

    # --- excel adjunto
    fn = OUT / f"Pulso_NC_semana_{semana}_{hoy:%Y%m%d}.xlsx"
    with pd.ExcelWriter(fn) as w:
        if len(emitidas):
            emitidas.to_excel(w, sheet_name=f"0 EMITIDAS agente ({len(emitidas)})", index=False)
        em.to_excel(w, sheet_name=f"1 En cola ({len(em)})", index=False)
        ret.to_excel(w, sheet_name=f"1b Retenidas ({len(ret)})", index=False)
        manual.to_excel(w, sheet_name=f"2 Manual por emitir ({n_man})", index=False)
        oc_mal.to_excel(w, sheet_name=f"3 OC por corregir ({len(oc_mal)})", index=False)
        dif.to_excel(w, sheet_name=f"3b Por revisar ({len(dif)})", index=False)
        man_mal.to_excel(w, sheet_name=f"3c Manuales sin pedido ({len(man_mal)})", index=False)
        sal_sp.to_excel(w, sheet_name=f"3d Salidas sin pedido ({len(sal_sp)})", index=False)
        sin_ped.to_excel(w, sheet_name=f"3e Tienda o sin pedido ({len(sin_ped)})", index=False)
        plazo.to_excel(w, sheet_name=f"4 Fuera de plazo ({n_plazo})", index=False)
        ff.to_excel(w, sheet_name=f"5 Fulfillment excluidas ({n_ff})", index=False)
        nucleo.to_excel(w, sheet_name=f"6 Cancel emitibles ({len(nucleo)})", index=False)
        pagados.to_excel(w, sheet_name=f"7 Cancel valida seller ({len(pagados)})", index=False)
        vencidas.to_excel(w, sheet_name=f"8 Cancel vencidas ({len(vencidas)})", index=False)
        if len(cff):
            cff.to_excel(w, sheet_name=f"9 Cancel fulfillment ({len(cff)})", index=False)
        if len(C_dev):
            C_dev.to_excel(w, sheet_name=f"10 Cancel con devolucion ({len(C_dev)})", index=False)
        if csp is not None:
            csp.to_excel(w, sheet_name=f"11 Costo sin producto ({len(csp)})", index=False)

    aviso_borrador = ("" if not a.draft else
        f'<div style="padding:8px 12px;background:{AMB};border-left:4px solid #B8860B;font-size:13px;margin:8px 0;">'
        f'<b>BORRADOR para aprobación de formato.</b></div>')

    m_emit = emitidas["amount_total"].sum() if len(emitidas) else 0
    m_em = em["monto estimado"].sum() if len(em) else 0
    m_ret = ret["monto estimado"].sum() if len(ret) else 0
    man_txt = ""
    if n_man:
        g = manual.drop_duplicates("oc")["grupo"].value_counts()
        man_txt = " (" + ", ".join(f"{k} {miles(v)}" for k, v in g.items()) + ")"
        if n_reenv_man:
            man_txt += (f"; <b>{miles(n_reenv_man)} con posible reenvío</b>: salió al mismo cliente un despacho sin pedido "
                        "con el producto, confirmar antes de emitir")
    li_ret = ("" if not len(ret) else
              f"<li><b>RETENIDAS — {miles(len(ret))} NC · {fmt(m_ret)}</b>: cumplen todas las reglas, pero hoy el "
              f"agente emite solo la lista autorizada del 05-10. <b>→ Max</b>: validarlas para liberarlas.</li>")
    nota_dev = ("" if not len(C_dev) else
                f"Los {miles(len(C_dev))} pedidos cancelados que tienen ticket de devolución "
                f"({fmt(C_dev['monto'].sum())}) se cuentan arriba, en devolución. ")
    txt_ret = f"retenidas {fmt(m_ret)} · " if len(ret) else ""
    li_sin_ped = ("" if not len(sin_ped) else
                  f"<li><b>TIENDA O SIN PEDIDO IDENTIFICABLE — {miles(len(sin_ped))} tickets</b>: devoluciones de tienda que traen el "
                  f"número de guía (Paris y Falabella tienda: la guía no está en ningún campo de Odoo) y OC incompletas o que no "
                  f"existen en Odoo, ni buscando por parte del número. <b>→ Facturación</b>: cruzarlas con la liquidación del "
                  f"canal.</li>")

    sec0 = "" if not len(emitidas) else f"""
<h3 style="color:{AZ};margin:16px 0 2px;">0. YA EMITIDAS por el agente — {miles(len(emitidas))} NC · {fmt(m_emit)}</h3>
<div style="font-size:12px;color:#475569;">Últimos 7 días. Emisión y posteo automáticos desde los tickets de postventa;
nadie tiene que hacer nada con esto. Abierto por <b>mes de la venta que se reversa</b> — la NC se emite hoy pero corrige una
venta anterior, y eso es lo que explica el volumen. Detalle NC por NC en la hoja <b>"0 EMITIDAS agente"</b> del adjunto.</div>
{tabla_html(piv_emit, index_name="Mes de la venta")}"""

    html = f"""<div style="font-family:Arial,sans-serif;color:#222;max-width:780px;line-height:1.5;">
<h2 style="color:{AZ};margin-bottom:2px;">🧾 Pulso NC</h2>
<div style="color:#64748b;font-size:12px;">Semana {semana} · {hoy.strftime('%d/%m/%Y')} · fuente: tickets de postventa + Odoo en vivo · este pulso informa, nunca crea NC</div>
{aviso_borrador}
{sec0}

<h3 style="color:{AZ};margin:16px 0 2px;">1. DEVOLUCIÓN — tickets de postventa</h3>
<div style="font-size:12px;color:#475569;">Mismos tickets y mismas reglas que usa el agente (simulación de hoy, sin emitir nada).
El agente <b>emite solo</b> lo que está EN COLA, en su corrida horaria; el resto necesita que alguien decida. Montos netos
estimados: precio de la boleta por las unidades del ticket. Desglose caso a caso y por canal en el Excel.</div>
<ul style="font-size:13px;margin:6px 0 12px 18px;padding:0;">
<li><b>EN COLA — {miles(len(em))} NC · {fmt(m_em)}</b>: sale sola. <i>Nadie tiene que actuar.</i></li>
{li_ret}
<li><b>MANUAL — {miles(n_man)} OC · {fmt(m_man)}</b>{man_txt}: canales que se emiten a mano. <b>→ Facturación</b>: emitir.</li>
<li><b>OC POR CORREGIR — {miles(len(oc_mal))} tickets</b>: la OC del ticket no calza con ningún pedido de Odoo, calza con más
de uno o viene vacía (si buscando por parte del número apareció un pedido probable, va en el Excel). Las compras de más de
{PLAZO_NC_MESES} meses ya no están acá: no pueden llevar NC. <b>→ Max</b>: corregir la OC en el ticket (número de pedido real).</li>
{li_sin_ped}
<li><b>POR REVISAR — {miles(len(dif))} tickets</b>: el producto o la cantidad del ticket no calza con la boleta, o la OC tiene
más de una boleta. <b>→ Max</b>: revisar el ticket.</li>
<li><b>MANUALES SIN PEDIDO — {miles(len(man_mal))} tickets</b> (últimos {PLAZO_NC_MESES} meses): canales manuales (Kitchen Center, Fidelización,
Distribución…) cuya OC no calza con un pedido de Odoo, así que Facturación no puede emitir la NC. <b>→ Max</b>: corregir la OC.</li>
{li_sal}
<li><b>EXCLUIDA — {miles(n_ff)} OC</b>: Fulfillment, se descuenta en la liquidación del marketplace y no lleva NC.</li>
</ul>

<h3 style="color:{AZ};margin:16px 0 2px;">2. CANCELACIÓN — {miles(len(nucleo) + len(pagados))} pedidos · {fmt(nucleo['monto'].sum() + pagados['monto'].sum())}</h3>
<div style="font-size:12px;color:#475569;"><b>Acá no hay agente y no va a haberlo</b>: ninguna NC de cancelación se emite en
automático. Este bloque solo informa y hace seguimiento. Igual que en devolución, el <b>Fulfillment queda excluido</b>
({miles(len(cff))} pedidos · {fmt(cff['monto'].sum() if len(cff) else 0)}): el marketplace lo descuenta en la liquidación y no
lleva NC. {nota_dev}Desglose por canal y mes en el Excel.</div>
<ul style="font-size:13px;margin:6px 0 12px 18px;padding:0;">
<li><b>Por emitir — {miles(len(nucleo))} pedidos · {fmt(nucleo['monto'].sum())}</b>: cancelado + boleta posteada + SIN despacho
(criterio Víctor). <b>→ Facturación</b>: emitir la NC.</li>
<li><b>Esperando al marketplace — {miles(len(pagados))} pedidos · {fmt(pagados['monto'].sum())}</b>: cancelados CON despacho
hecho. El marketplace paga y luego descuenta en liquidación. <b>→ Facturación</b>: validar el estado en el seller center antes
de definir si corresponde NC.</li>
<li><b>Vencidas — {miles(len(vencidas))} pedidos · {fmt(vencidas['monto'].sum())}</b>: boleta con más de {PLAZO_NC_MESES} meses.
<b>→ Víctor</b>: cómo se regulariza.</li>
</ul>

<div style="padding:8px 12px;background:{AMB};border-left:4px solid #B8860B;font-size:13px;margin:10px 0;">
<b>⏳ Reloj de vencimiento de la cancelación</b> — la NC tiene {PLAZO_NC_MESES} meses desde la boleta:
{tabla_html(semaforo(C), index_name="plazo restante", conteos=("pedidos",))}</div>

<div style="font-size:12px;color:#475569;margin:8px 0;">Nota: quedaron FUERA de este pulso {miles(len(barridas))} pedidos
cancelados en barridas del conector (16-jun y fines de julio) por {fmt(barridas['monto'].sum())}: Yohana ya los clasificó;
falta la definición de Víctor sobre las mediaciones de Mercado Libre y las canceladas por el marketplace. No corresponden a NC
automática.</div>
{sec3}
<div style="font-size:13px;margin:12px 0;">📎 <b>Excel adjunto:</b> una hoja por bloque, con el detalle caso a caso.</div>
</div>"""

    asunto = (f"{'[BORRADOR] ' if a.draft else ''}🧾 Pulso NC · Semana {semana} · "
              f"emitidas {fmt(m_emit)} · en cola {fmt(m_em)} · "
              f"{txt_ret}"
              f"cancelación {fmt(nucleo['monto'].sum())}")
    if a.no_enviar:
        prev = OUT / f"Pulso_NC_semana_{semana}_{hoy:%Y%m%d}_PREVIEW.html"
        prev.write_text(f"<html><head><meta charset='utf-8'><title>{asunto}</title></head>"
                        f"<body style='margin:24px'><div style='font-family:Arial;font-size:12px;"
                        f"color:#64748b;margin-bottom:14px'><b>Asunto:</b> {asunto}<br>"
                        f"<b>Para:</b> {', '.join(TO_PROD)}<br><b>CC:</b> {', '.join(CC_PROD)}<br>"
                        f"<b>Adjunto:</b> {fn.name}</div><hr>{html}</body></html>", encoding="utf-8")
        print(f"\n[--no-enviar] NO se envía nada.")
        print(f"  Excel   : {fn}")
        print(f"  Preview : {prev}")
        print(f"  asunto seria: {asunto}")
        print(f"\n  0 EMITIDAS agente : {len(emitidas):>4} · {fmt(m_emit)}")
        print(f"  1 EN COLA              : {len(em):>4} NC · {fmt(m_em)}")
        print(f"  1b RETENIDAS           : {len(ret):>4} NC · {fmt(m_ret)}")
        print(f"  2 MANUAL               : {n_man:>4} OC · {fmt(m_man)}")
        print(f"  3 OC POR CORREGIR      : {len(oc_mal):>4} tickets")
        print(f"  3b POR REVISAR         : {len(dif):>4} tickets")
        print(f"  3c MANUALES SIN PEDIDO : {len(man_mal):>4} tickets")
        print(f"  3d SALIDAS SIN PEDIDO  : {len(sal_sp):>4} despachos ({n_sal_np} sin pick PV)")
        print(f"  3e TIENDA O SIN PEDIDO : {len(sin_ped):>4} tickets")
        print(f"     (de OC por corregir a fuera de plazo: {len(oc_vieja)} tickets)")
        print(f"  4 FUERA DE PLAZO       : {n_plazo:>4} OC · {fmt(m_plazo)}")
        print(f"  5 FULFILLMENT          : {n_ff:>4} OC")
        for nom, d_ in [("6 CANCEL por emitir", nucleo), ("7 CANCEL valida seller", pagados),
                        ("8 CANCEL vencidas", vencidas), ("10 CANCEL con devolución", C_dev)]:
            print(f"  {nom:23}: {len(d_):>4} · {fmt(d_['monto'].sum())}")
        if csp is not None:
            print(f"  11 COSTO SIN PRODUCTO  : {len(csp):>4} NC · {fmt(csp['Pendiente'].sum() if len(csp) else 0)} a costo")
        return 0
    to = DRAFT_TO if a.draft else TO_PROD
    cc = DRAFT_CC if a.draft else CC_PROD
    print(f"Enviando a {to} cc {cc}...")
    mid = enviar(asunto, html, fn, to, cc)
    print("Enviado. msg_id:", mid)
    return 0 if mid else 1


if __name__ == "__main__":
    sys.exit(main())
