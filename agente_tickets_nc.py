# -*- coding: utf-8 -*-
"""Agente Tickets Helpdesk → NC (decisión Andrés 26-08-2026: opción B, emisión y
posteo automático, activo desde el LUNES 31-08-2026).

Reglas: ver nc_reglas.py (Max, correo 17-sep-2026; complemento Andrés 05-oct). Resumen:
  - Gatillo: Motivo == "Devolución" + Resolución no vacía + producto recepcionado
    (Estado Nuevo / Outlet / Merma). Motivo "Cambio" = canal manual sin confirmar.
  - Se emiten a mano (el agente no los toca): Fidelización, Distribución y UnionX B2B
    (las 3 webs entran al automático desde el 19-oct; las devoluciones de Kitchen Center
    desde el 25-nov, Andrés). Fuera también los tickets con "PV" + OC en el título.
  - Kitchen Center: el ticket trae la OC con o sin sufijo («927599», «915739-1») y Odoo nombra
    el pedido de varias formas según la época («927599-1», «KITCHEN CENTER 915739-1»,
    «KITCHEN CENTER 699346», o la OC solo en la referencia del cliente): si la OC no calza
    directo, se busca por el número base con o sin prefijo y sufijo (14-dic).
  - Producto del ticket que no es la ficha de la boleta (Max, 24-nov): se compara por SKU
    (default_code) y, si la boleta trae un pack, como componente del pack. Se juntan los
    tickets de la OC: si volvieron todos los componentes, la NC es por la línea del pack; si
    volvió una parte, queda en revisión con lo que falta.
  - OC del canal en propiedad "Nº Orden de compra" (normalizar prefijo PV/espacios).
    Se busca como referencia del canal, nombre del pedido o pack de Yuju (las OC de
    Mercado Libre «2000013…» son el pack, no la orden: 19-oct).
  - Fulfillment (despacho desde bodega BF*) NO lleva NC: se descuenta en la
    liquidación del marketplace (Víctor 04-08).
  - NC POR LÍNEA: "Producto Comprado" × "Cantidad". Varios tickets de una OC → una
    NC agrupada. Fecha NC = "F. recepción PV" (si su mes está cerrado → hoy).
  - Si la boleta YA tiene NC (no creada por este agente) → NO emitir; marcar
    'NC previa (investigar)' → reporte semanal a Max (lunes).
Formato NC = wizard account.move.reversal (igual que facturación): tipo 61,
código referencia SII 1 (devolución total) / 3 (parcial). El envío al SII lo
hace el cron 26 estándar.

Inventario (Andrés 20-oct, probado en test3): cada NC por devolución va con su
devolución de stock, en este orden:
  1) devolución del despacho original (solo las unidades del ticket) a CA1/Output;
  2) NC: toma el costo de esa devolución y la 111009 queda en cero;
  3) traslado CA1/Output → BPV/Entrada «devuelto por recepcionar», que valida el
     agente. Odoo crea solo el BPV/STOR (Entrada → Stock), que valida bodega.
Solo para productos recibidos desde el 07-oct (CORTE_BPV): hasta el 06-oct Postventa
los ingresaba a BPV (recepción sin OC y conteo del 06-oct) y devolverlos duplicaría el stock.
Sin despacho único desde CA1/Output, o con una devolución que no hizo el agente, sale
solo la NC (como antes del 20-oct).
La devolución vuelve a la bodega de donde salió el despacho (CA1/Output, Full u OOB) y
de ahí se traslada a BPV. Ventas Fulfillment (Andrés 21-oct): no llevan NC, pero con
vars.AGENTE_NC_FULL_INVENTARIO=true el producto recibido vuelve igual a la bodega Full y
pasa a BPV; la regla 45 reversa el costo Full y el ticket queda «no_aplica».
Cambios (Andrés 21-oct): con vars.AGENTE_NC_CAMBIO_INVENTARIO=true, el producto recibido de
un cambio (canal automático, recepcionado, sin error de despacho) vuelve del despacho
original SIN reembolso y pasa a BPV; el reemplazo sale como hoy (salida «PV»+OC de bodega)
y la 111009 queda en cero con el par. El ticket no se marca: si el cambio termina en
devolución, la NC reutiliza esa misma devolución. vars.AGENTE_NC_CAMBIO_EXCLUIR deja en
espera los tickets que se listen ahí.
Reglas de Max del 22-oct (ver nc_reglas.py): «Aplica Reembolso» = No deja la devolución sin
NC; un Cambio con «Sí» lleva NC por la diferencia, que se emite a mano (va a la hoja de
manuales del pulso). Error de despacho (el ticket trae «SKU recibido»): la NC es por lo
comprado, pero a BPV entra lo que llegó. Con vars.AGENTE_NC_ERROR_DESPACHO_INVENTARIO=true
lo comprado vuelve del despacho a CA1/Stock (en realidad nunca salió) y lo que llegó pasa de
CA1/Stock a BPV/Entrada; sin la variable, esos casos salen solo con la NC (antes entraba a
BPV el SKU comprado).

Campo helpdesk.ticket.x_estado_nc: con_nc / nc_creada / sin_nc / sin_boleta /
nc_previa / revisar / no_aplica.

Modos:
  --dry-run          simula todo, NO escribe nada (default antes del 31-08)
  --auto             modo workflow: dry-run antes del 31-08, live desde esa fecha
  --ejecutar         fuerza live
  --full             barre todo el histórico (default: tickets modificados últimas VENTANA_H horas)
  --excel RUTA       con --dry-run: deja el resultado ticket a ticket en un Excel (para validar)
Seguridad: máx MAX_NC_POR_CORRIDA NC por corrida (el resto queda para la siguiente hora).
"""
import sys, os, json, re, math, datetime, collections
from pathlib import Path
import requests

sys.stdout.reconfigure(encoding='utf-8')
ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
import nc_reglas as R  # noqa: E402

FECHA_INICIO = datetime.date(2026, 8, 31)
VENTANA_H = 8
MAX_NC_POR_CORRIDA = 40
TAG = "[AGENTE-PV"
# BPV/Stock quedó igual al conteo físico de Francisca del 06-oct (ajuste del 14-oct) y desde
# el 03-oct Postventa casi no registró recepciones sin OC (5 unidades entre el 5 y el 13-oct):
# lo recibido desde el 07-oct no está en Odoo (cruce con la lista de Max del 20-oct).
CORTE_BPV = "2026-10-07"
CA1_STOCK, CA1_OUTPUT, BPV_ENTRADA, T_BPV_INT = 8, 11, 3327, 165
FULL_INV = os.environ.get("AGENTE_NC_FULL_INVENTARIO", "").strip().lower() == "true"
CAMBIO_INV = os.environ.get("AGENTE_NC_CAMBIO_INVENTARIO", "").strip().lower() == "true"
ERROR_INV = os.environ.get("AGENTE_NC_ERROR_DESPACHO_INVENTARIO", "").strip().lower() == "true"
# Cambios en espera (tickets separados por comas): no se devuelven mientras estén en la variable.
CAMBIO_EXCLUIR = {t.strip().lstrip("#") for t in os.environ.get("AGENTE_NC_CAMBIO_EXCLUIR", "").split(",") if t.strip()}
EXCEL =sys.argv[sys.argv.index("--excel") + 1] if "--excel" in sys.argv else None

cfg = json.load(open(ROOT / "odoo/odoo_config.json"))["produccion"]
PW = os.environ.get("ANDRES_ODOO_PASSWORD", "")
if not PW and (ROOT / "odoo/.odoo_pass").exists():
    PW = (ROOT / "odoo/.odoo_pass").read_text().strip()
URL = cfg["url"] + "/jsonrpc"

def jrpc(service, method, args):
    r = requests.post(URL, json={"jsonrpc": "2.0", "method": "call",
                                 "params": {"service": service, "method": method, "args": args}, "id": 1}, timeout=300)
    j = r.json()
    if "error" in j:
        raise Exception(json.dumps(j["error"], ensure_ascii=False)[:600])
    return j["result"]

UID = jrpc("common", "login", [cfg["db_name"], cfg["username"], PW])

def ex(model, method, *args, **kw):
    return jrpc("object", "execute_kw", [cfg["db_name"], UID, PW, model, method, list(args), kw])

HOY = datetime.date.today()
LIVE = ("--ejecutar" in sys.argv) or ("--auto" in sys.argv and HOY >= FECHA_INICIO)
if "--dry-run" in sys.argv:
    LIVE = False
FULL = "--incremental" not in sys.argv  # default: barrido completo (batch, ~5 min); los resueltos se saltan por campo
print(f"[{HOY}] modo={'LIVE' if LIVE else 'DRY-RUN'} barrido={'FULL' if FULL else f'incremental {VENTANA_H}h'}")

def prop(t, nombre):
    for p in (t.get("properties") or []):
        if str(p.get("string", "")).strip().lower() == nombre.lower():
            v = p.get("value")
            if p.get("type") == "selection" and p.get("selection"):
                return dict((s[0], s[1]) for s in p["selection"]).get(v, v)
            return v
    return None

def norm_oc(s):
    s = str(s or "").strip().replace(" ", "")
    s = re.sub(r"^PV[-_]?", "", s, flags=re.I)
    return s.lstrip("#")

# ---- 1) universo de tickets ----
dominio = []
if not FULL:
    desde = (datetime.datetime.utcnow() - datetime.timedelta(hours=VENTANA_H)).strftime("%Y-%m-%d %H:%M:%S")
    dominio = [("write_date", ">=", desde)]
tickets, off = [], 0
while True:
    b = ex("helpdesk.ticket", "search_read", dominio,
           fields=["id", "name", "ticket_ref", "properties", "x_estado_nc", "team_id", "create_date"],
           limit=1000, offset=off, order="id")
    tickets += b
    off += len(b)
    if len(b) < 1000:
        break
print(f"tickets leídos: {len(tickets)}")

def ficha(t, bucket, detalle):
    oc = norm_oc(prop(t, "Nº Orden de compra"))
    if not oc and "-" in t["name"]:
        oc = norm_oc(t["name"].split("-", 1)[1])
    return {"t": t, "canal": R.canal_canonico(R.texto(t, "Canal")), "estado": R.texto(t, "Estado"), "oc": oc,
            "prod": prop(t, "Producto Comprado"), "qty": prop(t, "Cantidad") or 0,
            "frecep": prop(t, "F. recepción PV"), "bucket": bucket, "detalle": detalle,
            "motivo": R.texto(t, "Motivo"), "reembolso": R.texto(t, "Aplica Reembolso"),
            "sku_rec": prop(t, "SKU recibido si fue error de despacho"),
            "qty_rec": prop(t, "Cantidad recibida si fue error de despacho") or 0}

def pid_de(v):
    return v[0] if isinstance(v, (list, tuple)) else v

def recibido(cs):
    """Error de despacho (Max, 22-oct): {SKU que llegó: unidades} de los tickets de una OC, y si la
    OC mezcla tickets con y sin error. Un «SKU recibido» igual a lo comprado no es error."""
    rec, con, sin = collections.Counter(), 0, 0
    for c in cs:
        r = pid_de(c["sku_rec"])
        if r and r != pid_de(c["prod"]):
            rec[r] += c["qty_rec"] or c["qty"]
            con += 1
        else:
            sin += 1
    return dict(rec), bool(con and sin)

# Clasificación con las reglas de Max (nc_reglas.py). Solo CANDIDATO entra al agente;
# MANUAL se revisa contra Odoo únicamente para informar (nunca se emite desde acá).
cand, manuales, otros = [], [], []
conteo = collections.Counter()
for t in tickets:
    # Solo se saltan los resueltos de verdad. «con_nc» y «nc_previa» se vuelven a verificar
    # contra Odoo en cada corrida: 69 tickets (05-oct) tenían esa marca sin que existiera
    # ninguna NC (borradores borrados después) y el agente los saltaba para siempre.
    if t.get("x_estado_nc") in ("nc_creada", "no_aplica"):
        conteo["YA RESUELTO"] += 1
        continue
    bucket, detalle = R.clasificar(t)
    conteo[bucket] += 1
    if bucket == R.CANDIDATO:
        cand.append(ficha(t, bucket, detalle))
    elif bucket == R.MANUAL:
        manuales.append(ficha(t, bucket, detalle))
    elif bucket not in (R.OTRO_MOTIVO, R.EXCLUIDO):
        otros.append(ficha(t, bucket, detalle))
print(f"clasificación: {dict(conteo)}")
print(f"candidatos (reglas Max): {len(cand)} · manuales: {len(manuales)}")

marcas = collections.defaultdict(list)   # estado_nc -> ticket ids
por_oc = collections.defaultdict(list)
# Andrés, 29-nov: el Portal Postventa deja la nota «Cambio aprobado — despachar» cuando aprueba un
# cambio. Si el ticket la tiene, no se emite NC aunque diga «Devolución» (4 NC mal emitidas, 18-24 nov).
con_nota_cambio = set()
_ids = [c["t"]["id"] for c in cand]
for i in range(0, len(_ids), 500):
    con_nota_cambio |= {m["res_id"] for m in ex("mail.message", "search_read",
                        [("model", "=", "helpdesk.ticket"), ("res_id", "in", _ids[i:i+500]), ("body", "ilike", "Cambio aprobado")],
                        fields=["res_id"], limit=5000)}
for c in cand:
    tid = c["t"]["id"]
    if tid in con_nota_cambio:
        marcas["revisar"].append((tid, "nota «Cambio aprobado» del portal: confirmar si es cambio o devolución"))
    elif not c["oc"]:
        marcas["revisar"].append((tid, "sin Nº de orden"))
    elif not c["prod"] or not c["qty"]:
        marcas["revisar"].append((tid, "sin producto/cantidad"))
    else:
        por_oc[c["oc"]].append(c)
print(f"OC con tickets emitibles: {len(por_oc)}")

# ---- 2) resolver cada OC (consultas POR LOTE) ----
man_por_oc = collections.defaultdict(list)   # manuales: solo para informar
for c in manuales:
    if c["oc"]:
        man_por_oc[c["oc"]].append(c)
# Cambios con producto recibido, de canales automáticos (en los manuales «Cambio» es un
# estado de espera hasta que Max confirma). Los de error de despacho entran con su propio
# tratamiento de inventario (planificar_inventario).
cam_por_oc = collections.defaultdict(list)
for c in otros:
    t = c["t"]
    if (c["bucket"] == R.CAMBIO and c["detalle"] == "canal automático" and c["oc"] and c["prod"] and c["qty"]
            and R.texto(t, "Resolución") and c["estado"] in R.ESTADOS_RECEPCIONADO
            and not R.RE_PV_TITULO.search(t.get("name") or "")):
        cam_por_oc[c["oc"]].append(c)
ocs = sorted(set(por_oc) | set(man_por_oc) | set(cam_por_oc))
ocs_set = set(ocs)
print("resolviendo pedidos por lote...")
B = 400
ord_por_oc = collections.defaultdict(list)
for i in range(0, len(ocs), B):
    ch = ocs[i:i+B]
    variantes = ch + ["#" + o for o in ch]
    for o in ex("sale.order", "search_read",
                ["|", "|", ("channel_order_reference", "in", variantes), ("name", "in", ch),
                 ("yuju_pack_id", "in", ch)],
                fields=["id", "name", "state", "channel_order_reference", "yuju_pack_id", "invoice_ids", "date_order"], limit=5000):
        key = norm_oc(o.get("channel_order_reference") or "") or o["name"]
        pack = norm_oc(o.get("yuju_pack_id") or "")
        if key in ocs_set:
            ord_por_oc[key].append(o)
        elif o["name"] in ocs_set:
            ord_por_oc[o["name"]].append(o)
        elif pack in ocs_set:
            ord_por_oc[pack].append(o)
# Kitchen Center (Andrés, 25-nov; ampliado 14-dic): Odoo nombra el pedido con la OC, con o sin el
# sufijo del despacho («-1», «-2»…) y, según la época, con el prefijo «KITCHEN CENTER »: «927599-1»
# (ago-dic 2026), «KITCHEN CENTER 915739-1» (ago 2026), «KITCHEN CENTER 699346» (ene-ago 2026); a veces
# la OC está solo en la referencia del cliente (pedidos «S…» de ventas@). El ticket trae la OC con o sin
# sufijo. Las OC de KC que no calzaron arriba se buscan por el número base en el nombre y en la
# referencia del cliente; si el ticket trae sufijo y existe ese pedido, se usa solo ese.
RE_KC_OC = re.compile(r"(\d{5,8})(?:-(\d{1,2}))?")
RE_KC_PED = re.compile(r"(?:K\w*CHEN\s*CENTER\s*)?(\d{5,8})(?:-(\d{1,2}))?", re.I)
kc_ocs = sorted({c["oc"] for c in cand if c["canal"] == R.CANAL_KITCHEN and c["oc"]
                 and c["oc"] not in ord_por_oc and RE_KC_OC.fullmatch(c["oc"])})
kc_base = collections.defaultdict(list)   # número base -> OC de los tickets («915739», «915739-1»)
for o in kc_ocs:
    kc_base[RE_KC_OC.fullmatch(o).group(1)].append(o)
bases = sorted(kc_base)
for i in range(0, len(bases), 40):
    ch = bases[i:i+40]
    dom = ["|"] * (2 * len(ch) - 1) + [t for b in ch for t in (("name", "ilike", b), ("client_order_ref", "ilike", b))]
    encontrados = collections.defaultdict(list)   # base -> [(sufijo, pedido)]
    for o in ex("sale.order", "search_read", dom,
                fields=["id", "name", "state", "channel_order_reference", "yuju_pack_id", "invoice_ids", "date_order",
                        "client_order_ref"], limit=5000):
        for campo in (o["name"], o.get("client_order_ref") or ""):
            m = RE_KC_PED.fullmatch(str(campo).strip())
            if m and m.group(1) in kc_base:
                encontrados[m.group(1)].append((m.group(2), o))
                break
    for b, lst in encontrados.items():
        for oc in kc_base[b]:
            suf = RE_KC_OC.fullmatch(oc).group(2)
            exactos = [o for s, o in lst if suf and s == suf]
            ord_por_oc[oc] += [o for o in (exactos or [o for _, o in lst]) if o["id"] not in {x["id"] for x in ord_por_oc[oc]}]
if kc_ocs:
    print(f"Kitchen Center: {len(kc_ocs)} OC buscadas por número base, {sum(1 for o in kc_ocs if o in ord_por_oc)} encontradas")
# Pedidos despachados desde una bodega Full (BF*): no llevan NC. Casi nunca tienen
# boleta (13.384 de 13.386 entre ago y oct-2026), pero los que sí la tienen no deben
# salir por el agente.
oid_all = sorted({o["id"] for os_ in ord_por_oc.values() for o in os_})
ped_full = set()
for i in range(0, len(oid_all), 400):
    for p in ex("stock.picking", "search_read", [("sale_id", "in", oid_all[i:i+400])],
                fields=["sale_id", "location_id"], limit=10000):
        if str(p["location_id"][1] if p["location_id"] else "").split("/")[0].startswith("BF"):
            ped_full.add(p["sale_id"][0])
print(f"pedidos Fulfillment entre los cruzados: {len(ped_full)}")
inv_all = sorted({i for os_ in ord_por_oc.values() for o in os_ for i in o["invoice_ids"]})
bol_por_id = {}
for i in range(0, len(inv_all), 800):
    for b in ex("account.move", "search_read",
                [("id", "in", inv_all[i:i+800]), ("move_type", "=", "out_invoice"), ("state", "=", "posted")],
                fields=["id", "name", "journal_id", "l10n_latam_document_number", "ref", "amount_total"], limit=1000):
        bol_por_id[b["id"]] = b
bol_ids = list(bol_por_id.keys())
nc_por_bol = collections.defaultdict(list)
for i in range(0, len(bol_ids), 800):
    for n in ex("account.move", "search_read",
                [("move_type", "=", "out_refund"), ("reversed_entry_id", "in", bol_ids[i:i+800]),
                 ("state", "in", ["draft", "posted"])],
                fields=["id", "name", "ref", "state", "reversed_entry_id", "amount_total"], limit=2000):
        nc_por_bol[n["reversed_entry_id"][0]].append(n)
lin_por_bol = collections.defaultdict(list)
for i in range(0, len(bol_ids), 400):
    for l in ex("account.move.line", "search_read",
                [("move_id", "in", bol_ids[i:i+400]), ("display_type", "=", "product")],
                fields=["id", "move_id", "product_id", "quantity", "price_unit", "sale_line_ids"], limit=8000):
        lin_por_bol[l["move_id"][0]].append(l)
# NC standalone (sin reversed_entry) detectadas por referencia SII al folio
folios = sorted({str(b.get("l10n_latam_document_number") or "") for b in bol_por_id.values() if b.get("l10n_latam_document_number")})
nc_ref_folios = set()
for i in range(0, len(folios), 800):
    for r in ex("l10n_cl.account.invoice.reference", "search_read",
                [("origin_doc_number", "in", folios[i:i+800]), ("move_id.move_type", "=", "out_refund"),
                 ("move_id.state", "in", ["draft", "posted"])],
                fields=["origin_doc_number"], limit=4000):
        nc_ref_folios.add(str(r["origin_doc_number"]))
print(f"folios con NC por referencia SII (standalone): {len(nc_ref_folios)}")
# fechas de boleta para el plazo tributario (NC con rebaja IVA: R.PLAZO_NC_MESES = 6 meses, Víctor 25-nov)
fecha_bol = {}
for i in range(0, len(bol_ids), 800):
    for b in ex("account.move", "search_read", [("id", "in", bol_ids[i:i+800])], fields=["id", "date"], limit=1000):
        fecha_bol[b["id"]] = str(b["date"])
LIM_PLAZO = R.limite_plazo(HOY)
print(f"pedidos: {sum(len(v) for v in ord_por_oc.values())} | boletas: {len(bol_por_id)} | con NC previa: {len(nc_por_bol)}")

# ---- Producto del ticket distinto de la ficha de la boleta (Max, 24-nov, respuesta al pulso 48) ----
# 1) Se compara por SKU (default_code) y no por ficha: hay SKU con dos fichas (LTW25-MKF07L-GR).
# 2) Si no calza, se mira si alguna línea de la boleta es un pack (kit) y el producto del ticket es uno
#    de sus componentes (por ficha o por SKU). La lista de componentes es la que usó el despacho de esa
#    venta; si no hay despacho con lista, la vigente en Odoo (el Pack83 tiene tres: se prueban en el
#    orden en que Odoo las usa).
# 3)-5) Se juntan los tickets de la OC y se comparan con los componentes y sus cantidades: si volvieron
#    todos, la NC es por la línea del pack (las unidades de pack completas); si volvió una parte, no se
#    emite y queda en revisión con lo que falta.
# Solo se consulta para los documentos donde algún producto de los tickets no está tal cual.
def _sku(s):
    return str(s or "").strip().upper()


prod_info = {}                               # product_id -> {"sku", "kit", "tmpl", "nombre"}
comp_desp = collections.defaultdict(list)    # sale_line_id del pack -> [{componente: unidades por pack}] del despacho
comp_vig = collections.defaultdict(list)     # product_id del pack -> [{componente: unidades por pack}] vigentes, en orden de Odoo
_tk_oc = collections.defaultdict(set)
for _oc, _cs in list(por_oc.items()) + list(man_por_oc.items()) + list(cam_por_oc.items()):
    _tk_oc[_oc] |= {pid_de(c["prod"]) for c in _cs if c["prod"]}
_bol_rev, _oc_rev = set(), set()
for _oc, _tp in _tk_oc.items():
    for o in ord_por_oc.get(_oc, []):
        for i in o["invoice_ids"]:
            if i in bol_por_id and _tp - {l["product_id"][0] for l in lin_por_bol.get(i, []) if l["product_id"]}:
                _bol_rev.add(i)
                _oc_rev.add(_oc)


def _leer_prod(ids):
    ids = sorted(set(ids) - set(prod_info))
    for i in range(0, len(ids), 800):
        for p in ex("product.product", "read", ids[i:i+800], fields=["default_code", "is_kits", "product_tmpl_id", "display_name"]):
            prod_info[p["id"]] = {"sku": _sku(p["default_code"]), "kit": p["is_kits"], "tmpl": p["product_tmpl_id"][0],
                                  "nombre": p["display_name"]}


def _composicion(lineas_bom):
    comp = collections.Counter()
    for l in lineas_bom:
        comp[l["product_id"][0]] += l["product_qty"]
    return dict(comp)


_leer_prod({p for oc in _oc_rev for p in _tk_oc[oc]} | {l["product_id"][0] for i in _bol_rev for l in lin_por_bol.get(i, []) if l["product_id"]})
_kits = sorted({l["product_id"][0] for i in _bol_rev for l in lin_por_bol.get(i, []) if l["product_id"] and prod_info[l["product_id"][0]]["kit"]})
if _kits:
    _tmpls = sorted({prod_info[p]["tmpl"] for p in _kits})
    _boms = ex("mrp.bom", "search_read", [("type", "=", "phantom"), "|", ("product_id", "in", _kits),
                                          "&", ("product_id", "=", False), ("product_tmpl_id", "in", _tmpls)],
               fields=["id", "product_id", "product_tmpl_id", "sequence", "bom_line_ids"], limit=10000)
    # Orden en que Odoo elige la lista (mrp.bom._bom_find): secuencia, primero las de la variante, id.
    _boms.sort(key=lambda b: (b["sequence"], 0 if b["product_id"] else 1, b["id"]))
    _bl_ids = sorted({i for b in _boms for i in b["bom_line_ids"]})
    _bl = {}
    for i in range(0, len(_bl_ids), 800):
        _bl.update({l["id"]: l for l in ex("mrp.bom.line", "read", _bl_ids[i:i+800], fields=["product_id", "product_qty", "bom_id"])})
    for p in _kits:
        for b in _boms:
            if (b["product_id"] and b["product_id"][0] == p) or (not b["product_id"] and b["product_tmpl_id"][0] == prod_info[p]["tmpl"]):
                comp = _composicion([_bl[i] for i in b["bom_line_ids"] if i in _bl])
                if comp and comp not in comp_vig[p]:
                    comp_vig[p].append(comp)
    # Lista que usó el despacho de cada venta (puede estar archivada: Yuju archiva y recrea las listas).
    _sl = sorted({s for i in _bol_rev for l in lin_por_bol.get(i, []) if l["product_id"] and l["product_id"][0] in _kits
                  for s in (l.get("sale_line_ids") or [])})
    _mv = []
    for i in range(0, len(_sl), 400):
        _mv += ex("stock.move", "search_read", [("sale_line_id", "in", _sl[i:i+400]), ("state", "=", "done"),
                                                ("bom_line_id", "!=", False)], fields=["sale_line_id", "bom_line_id"], limit=20000)
    _bom_de_bl = {l["id"]: l["bom_id"][0] for l in ex("mrp.bom.line", "read", sorted({m["bom_line_id"][0] for m in _mv}), fields=["bom_id"])} if _mv else {}
    _bom_ids = sorted(set(_bom_de_bl.values()))
    _lin_bom = collections.defaultdict(list)
    if _bom_ids:
        for l in ex("mrp.bom.line", "search_read", [("bom_id", "in", _bom_ids)], fields=["product_id", "product_qty", "bom_id"], limit=20000):
            _lin_bom[l["bom_id"][0]].append(l)
    for m in _mv:
        comp = _composicion(_lin_bom.get(_bom_de_bl.get(m["bom_line_id"][0]), []))
        if comp and comp not in comp_desp[m["sale_line_id"][0]]:
            comp_desp[m["sale_line_id"][0]].append(comp)
    _leer_prod({k for v in list(comp_vig.values()) + list(comp_desp.values()) for comp in v for k in comp})
print(f"productos distintos de la boleta: {len(_oc_rev)} OC, {len(_bol_rev)} documentos, {len(_kits)} packs consultados")


def _match(p, comp):
    """Componente de `comp` que corresponde al producto p del ticket: la misma ficha o el mismo SKU."""
    if p in comp:
        return p
    s = prod_info.get(p, {}).get("sku")
    if s:
        for k in comp:
            if prod_info.get(k, {}).get("sku") == s:
                return k
    return None


def _composiciones(l):
    """Listas de componentes candidatas de una línea de pack: primero la del despacho, después las vigentes."""
    out = []
    for s in l.get("sale_line_ids") or []:
        for comp in comp_desp.get(s, []):
            if comp not in out:
                out.append(comp)
    for comp in comp_vig.get(l["product_id"][0], []):
        if comp not in out:
            out.append(comp)
    return out


def _cod(p):
    i = prod_info.get(p, {})
    return i.get("sku") or str(i.get("nombre") or p)[:40]


def trae(bid, prods):
    """¿El documento trae alguno de los productos de los tickets? Misma ficha, mismo SKU o componente de un pack."""
    ls = [l for l in lin_por_bol.get(bid, []) if l["product_id"]]
    lp = {l["product_id"][0] for l in ls}
    if prods & lp:
        return True
    skus = {prod_info.get(p, {}).get("sku") for p in lp} - {None, ""}
    if any(prod_info.get(p, {}).get("sku") in skus for p in prods):
        return True
    return any(_match(p, comp) for l in ls if prod_info.get(l["product_id"][0], {}).get("kit")
               for comp in _composiciones(l) for p in prods)


def mapear(bol, cs):
    """Líneas del documento que acredita la NC → ({product_id de la línea: unidades}, None) o (None, problema).
    Primero la misma ficha; si no, el mismo SKU; lo que quede se busca como componente de un pack del
    documento y se acredita solo el pack completo (Max, 24-nov)."""
    ls = [l for l in lin_por_bol.get(bol["id"], []) if l["product_id"]]
    cant_bol = collections.Counter()
    for l in ls:
        cant_bol[l["product_id"][0]] += l["quantity"]
    sku_lin = {}
    for p in cant_bol:
        if prod_info.get(p, {}).get("sku"):
            sku_lin.setdefault(prod_info[p]["sku"], p)
    lineas, sueltos, primero = {}, collections.Counter(), None
    for c in cs:
        pid = pid_de(c["prod"])
        dest = pid if pid in cant_bol else sku_lin.get(prod_info.get(pid, {}).get("sku") or "\0")
        if dest is None:
            sueltos[pid] += c["qty"]
            primero = primero or c
            continue
        if lineas.get(dest, 0) + c["qty"] > cant_bol[dest]:
            return None, f"cantidad ticket ({lineas.get(dest, 0) + c['qty']}) > facturada ({cant_bol[dest]:g})"
        lineas[dest] = lineas.get(dest, 0) + c["qty"]
    if not sueltos:
        return lineas, None
    no_esta = (f"producto {primero['prod'][1] if isinstance(primero['prod'], (list, tuple)) else pid_de(primero['prod'])} "
               f"no está en boleta {bol['name']}")
    opciones = []   # (product_id del pack, lista de componentes, unidades devueltas por componente)
    for l in ls:
        if not prod_info.get(l["product_id"][0], {}).get("kit"):
            continue
        for comp in _composiciones(l):
            got = collections.Counter()
            for p, q in sueltos.items():
                k = _match(p, comp)
                if k is None:
                    break
                got[k] += q
            else:
                opciones.append((l["product_id"][0], comp, got))
                break
    packs = {p for p, _, _ in opciones}
    if not packs:
        # Si un pack de la boleta calza con parte de los productos, se dice cuál no es componente: suele ser
        # otra ficha del mismo artículo cargada en el ticket (telón 1659991999728 en vez de LVTELBK-60).
        for l in ls:
            if not prod_info.get(l["product_id"][0], {}).get("kit"):
                continue
            for comp in _composiciones(l):
                si = {p: _match(p, comp) for p in sueltos if _match(p, comp) is not None}
                if si:
                    no = [p for p in sueltos if p not in si]
                    resto = [k for k in comp if k not in si.values()]
                    return None, (", ".join(_cod(p) for p in no) + f" del ticket no es componente del pack {_cod(l['product_id'][0])} "
                                  f"de la boleta {bol['name']}" + (f" (lleva {', '.join(_cod(k) for k in resto)})" if resto else "")
                                  + ": corregir el producto del ticket")
        return None, no_esta
    if len(packs) > 1:
        return None, (f"los productos del ticket son componentes de más de un pack de la boleta {bol['name']} ("
                      + ", ".join(_cod(p) for p in sorted(packs)) + "): revisar cuál volvió")
    kp, comp, got = opciones[0]
    n = max(math.ceil(got[k] / comp[k] - 1e-6) for k in got)
    volvio = ", ".join(f"{_cod(k)} ×{q:g}" for k, q in got.items())
    # Más componentes que los que trae el pack de la boleta (p. ej. tickets duplicados): no se emite.
    disp = cant_bol[kp] - lineas.get(kp, 0)
    if n > disp + 1e-6:
        return None, (f"cantidad ticket > facturada: volvió {volvio} y la boleta {bol['name']} trae {disp:g} pack {_cod(kp)} ("
                      + ", ".join(f"{_cod(k)} ×{q * disp:g}" for k, q in comp.items()) + "): revisar tickets duplicados")
    faltan = {k: n * comp[k] - got.get(k, 0) for k in comp if n * comp[k] - got.get(k, 0) > 1e-6}
    if faltan:
        return None, (f"pack {_cod(kp)} de la boleta {bol['name']}: volvió {volvio}; faltan "
                      + ", ".join(f"{_cod(k)} ×{q:g}" for k, q in faltan.items())
                      + f" para la NC por {n:g} pack completo" + ("s" if n > 1 else ""))
    lineas[kp] = lineas.get(kp, 0) + n
    return lineas, None


def monto_oc(bol, cs):
    """Monto estimado de la NC de una OC: precio de la boleta × unidades del ticket."""
    lineas, _ = mapear(bol, cs)
    if lineas:
        precio = {l["product_id"][0]: l["price_unit"] for l in lin_por_bol.get(bol["id"], []) if l["product_id"]}
        return sum(precio[p] * q for p, q in lineas.items())
    por_prod = {l["product_id"][0]: l for l in lin_por_bol.get(bol["id"], []) if l["product_id"]}
    m = 0
    for c in cs:
        pid = c["prod"][0] if isinstance(c["prod"], (list, tuple)) else c["prod"]
        if pid in por_prod:
            m += por_prod[pid]["price_unit"] * min(c["qty"] or 0, por_prod[pid]["quantity"])
    return m


def anulado(b):
    """Documento anulado por completo: sus NC posteadas suman su total (p. ej. la boleta que se anuló
    para emitir la factura 33 que pidió el cliente)."""
    nc = sum(n.get("amount_total") or 0 for n in nc_por_bol.get(b["id"], []) if n["state"] == "posted")
    return nc > 0 and nc >= (b.get("amount_total") or 0) - 1


def elegir_documento(oc, ords, cs):
    """Elige el documento de venta (boleta o factura) que acredita la NC cuando la OC tiene más de uno.
    Dos casos con la misma lógica: la OC calza con 2+ pedidos porque Yuju recreó la orden (Max, 9-nov),
    o un solo pedido tiene varios documentos (Max, 17-nov: la boleta se anuló para emitir factura, el
    pedido quedó duplicado o se despachó en partes). Regla: la NC va contra el documento VIGENTE que trae
    el producto devuelto.
    - Entre los documentos con algún producto de los tickets: uno solo sin NC → ese; más de uno → revisar.
    - Si todos los que traen el producto ya tienen NC, el caso está cerrado, siempre que no quede otro
      documento vigente sin NC (de un pedido vigente, si son varios pedidos). OJO (16-nov, #80926 y
      #78556): al recrear la orden, Yuju cambió el SKU; el ticket trae el SKU del pedido cancelado, cuya
      boleta anuló su propia NC, y la boleta del pedido vigente seguía sin NC → revisar para corregir el
      producto del ticket. (12-nov: «si algún pedido ya tiene NC, listo» fallaba en 20 de 34 casos.)
    - Si ningún documento trae el producto pero TODOS están anulados por completo, también está cerrado
      (no queda venta que acreditar; ej. componente de un pack con boleta y factura anuladas).
    → ("uno", pedido, documento, None) / ("nc_previa", None, None, detalle) / ("ambiguo", None, None, detalle)"""
    prods = {pid_de(c["prod"]) for c in cs if c["prod"]}
    varios = len(ords) > 1
    que = f"OC {oc} con {len(ords)} pedidos (orden recreada)" if varios else f"pedido {ords[0]['name']} con varios documentos"

    def nc_de(i, b):
        nc = [n for n in nc_por_bol.get(i, []) if n["state"] == "posted"]
        return nc[0]["name"] if nc else ("NC por referencia SII" if str(b.get("l10n_latam_document_number") or "") in nc_ref_folios else None)
    docs = [(o, bol_por_id[i]) for o in ords for i in o["invoice_ids"] if i in bol_por_id]
    con_prod, abiertas_vig = [], []   # (pedido, doc, nc) con el producto / (pedido, doc) vigentes sin NC
    for o, b in docs:
        nc = nc_de(b["id"], b)
        if trae(b["id"], prods):   # misma ficha, mismo SKU o componente de un pack (Max, 24-nov)
            con_prod.append((o, b, nc))
        # Con un solo pedido no se mira su estado: Yuju lo deja «cancel» aunque la factura siga vigente.
        if not nc and (not varios or o.get("state") != "cancel"):
            abiertas_vig.append((o, b))
    abiertas = [(o, b) for o, b, nc in con_prod if not nc]
    # Textos: con varios pedidos se mantienen los de siempre, porque el pulso manda «pedido ambiguo» al
    # bloque «OC por corregir» (Max corrige la OC); con un pedido la OC está bien y va a «Por revisar».
    if len(abiertas) == 1:
        return "uno", abiertas[0][0], abiertas[0][1], None
    if len(abiertas) > 1:
        docs_txt = ", ".join(b["name"] for _, b in abiertas)
        return "ambiguo", None, None, (f"pedido ambiguo para OC {oc}: {len(abiertas)} boletas sin NC con el producto ({docs_txt})" if varios
                                       else f"{que}: {len(abiertas)} documentos sin NC con el producto ({docs_txt}); elegir cuál acreditar")
    if abiertas_vig:
        if varios:
            con_nc = ", ".join(f"{o['name']} ({b['name']}: {nc})" for o, b, nc in con_prod)
            return "ambiguo", None, None, (f"{que}: " + (f"el producto del ticket solo está en {con_nc}" if con_nc
                                                         else "ninguna boleta trae el producto del ticket") + "; "
                                           f"el pedido vigente " + ", ".join(f"{o['name']} ({b['name']})" for o, b in abiertas_vig)
                                           + " no tiene NC y trae otro producto: corregir el producto del ticket")
        donde = ("el producto del ticket solo está en " + ", ".join(f"{b['name']} (ya tiene {nc})" for _, b, nc in con_prod)
                 if con_prod else "ningún documento trae el producto del ticket")
        return "ambiguo", None, None, (f"{que}: {donde}; el documento vigente " + ", ".join(b["name"] for _, b in abiertas_vig)
                                       + " no tiene NC y no trae ese producto: corregir el producto del ticket")
    if con_prod:
        if varios:
            return "nc_previa", None, None, (f"{que}: toda boleta con el producto ya tiene NC ("
                                             + ", ".join(f"{b['name']}: {nc}" for _, b, nc in con_prod) + ") y no hay boletas abiertas en pedidos vigentes")
        return "nc_previa", None, None, (f"{que}: todo documento con el producto ya tiene NC ("
                                         + ", ".join(f"{b['name']}: {nc}" for _, b, nc in con_prod) + ")")
    if docs and all(anulado(b) for _, b in docs):
        return "nc_previa", None, None, (f"{que}: todos sus documentos están anulados con NC ("
                                         + ", ".join(f"{b['name']}: {nc_de(b['id'], b)}" for _, b in docs) + ")")
    return "ambiguo", None, None, (f"pedido ambiguo para OC {oc}: {len(ords)} pedidos y ninguna boleta trae el producto del ticket" if varios
                                   else f"{que}: ningún documento trae el producto del ticket")


ctx_oc = {}     # oc -> (boleta, monto estimado, pedido), solo para el Excel de validación / pulso
acciones = []   # (boleta, [tickets], lineas {product_id: qty}, total_flag, fecha)
inv_full = []   # ventas Fulfillment recibidas: solo inventario, sin NC
for oc, cs in por_oc.items():
    tids = [c["t"]["id"] for c in cs]
    ords = ord_por_oc.get(oc, [])
    elegida = None
    if len(ords) > 1:
        res, ped, elegida, det = elegir_documento(oc, ords, cs)
        if res == "nc_previa":
            marcas["nc_previa"] += [(i, det) for i in tids]
            continue
        if res == "ambiguo":
            marcas["revisar"] += [(i, det) for i in tids]
            continue
        ords = [ped]
    if not ords:
        marcas["revisar"] += [(i, f"pedido no encontrado para OC {oc}") for i in tids]
        continue
    boletas = [elegida] if elegida else [bol_por_id[i] for i in ords[0]["invoice_ids"] if i in bol_por_id]
    if ords[0]["id"] in ped_full:
        marcas["revisar" if boletas else "sin_boleta"] += [
            (i, f"OC {oc} Fulfillment: se descuenta en la liquidación, no lleva NC") for i in tids]
        lin_f = collections.Counter()
        for c in cs:
            lin_f[c["prod"][0] if isinstance(c["prod"], (list, tuple)) else c["prod"]] += c["qty"]
        rec, mixto = recibido(cs)
        inv_full.append({"bol": None, "pedido": ords[0]["name"], "so_id": ords[0]["id"], "tids": tids,
                         "trefs": [c["t"]["ticket_ref"] for c in cs], "lineas": dict(lin_f), "oc": oc,
                         "rec": rec, "mixto": mixto,
                         "frecep": min((c["frecep"] for c in cs if c["frecep"]), default=None), "con_boleta": bool(boletas),
                         "estados": ", ".join(sorted({str(c["estado"]) for c in cs if c["estado"]}))})
        continue
    if not boletas:
        marcas["sin_boleta"] += [(i, f"OC {oc} sin boleta posteada") for i in tids]
        continue
    if len(boletas) > 1:
        # Varios documentos en el mismo pedido (Max, 17-nov): se acredita el vigente que trae el producto.
        res, _, elegida, det = elegir_documento(oc, ords, cs)
        if res == "nc_previa":
            marcas["nc_previa"] += [(i, det) for i in tids]
            continue
        if res == "ambiguo":
            marcas["revisar"] += [(i, det) for i in tids]
            continue
        boletas = [elegida]
    bol = boletas[0]
    ctx_oc[oc] = (bol, monto_oc(bol, cs), ords[0]["name"])
    ncs = nc_por_bol.get(bol["id"], [])
    # Un BORRADOR propio (de una corrida que falló al postear) NO debe contar como
    # "NC ya existe": si no, el ticket queda marcado con_nc y se salta para siempre
    # sin que la NC llegue a emitirse (41 borradores huérfanos, 01-03 sep 2026).
    # Se elimina —no tiene efecto fiscal, nunca se posteó— y se reemite abajo.
    propios_draft = [n for n in ncs if n["state"] == "draft" and TAG in str(n.get("ref") or "")]
    if propios_draft and not [n for n in ncs if n["state"] == "posted"]:
        if LIVE:
            try:
                ex("account.move", "unlink", [n["id"] for n in propios_draft])
                print(f"  ♻ boleta {bol['name']}: {len(propios_draft)} borrador(es) huérfano(s) eliminados → se reemite")
            except Exception as e:
                print(f"  ⚠ boleta {bol['name']}: no se pudo limpiar borrador huérfano: {str(e)[:120]}")
        ncs = [n for n in ncs if n not in propios_draft]
    if ncs:
        if any(TAG in str(n.get("ref") or "") for n in ncs):
            marcas["con_nc"] += [(i, f"NC del agente ya existe: {ncs[0]['name']}") for i in tids]
        else:
            marcas["nc_previa"] += [(i, f"boleta {bol['name']} ya tiene NC {ncs[0]['name']} ({ncs[0]['state']})") for i in tids]
        continue
    if str(bol.get("l10n_latam_document_number") or "") in nc_ref_folios:
        marcas["nc_previa"] += [(i, f"boleta {bol['name']} tiene NC standalone (referencia SII al folio)") for i in tids]
        continue
    if fecha_bol.get(bol["id"], "9999") < LIM_PLAZO:
        marcas["revisar"] += [(i, f"boleta {bol['name']} de {fecha_bol.get(bol['id'])} — fuera de plazo NC {R.PLAZO_NC_MESES} meses, decisión manual") for i in tids]
        continue
    por_prod = {l["product_id"][0]: l for l in lin_por_bol.get(bol["id"], []) if l["product_id"]}
    # Unidades facturadas por producto SUMANDO sus líneas: una boleta puede traer el mismo
    # producto en varias líneas (1 + 1). Comparando contra una sola línea, un ticket de 1
    # unidad parecía devolución total y la NC acreditaba la boleta completa (18 NC con
    # $410.523 neto de más, sep-oct 2026).
    cant_bol = collections.Counter()
    for l in lin_por_bol.get(bol["id"], []):
        if l["product_id"]:
            cant_bol[l["product_id"][0]] += l["quantity"]
    # Misma ficha; si no, mismo SKU o componente de un pack de la boleta (Max, 24-nov): `lineas` queda
    # con los productos de la boleta (la otra ficha o el pack) para la NC y la devolución de inventario.
    lineas, problema = mapear(bol, cs)
    if problema:
        marcas["revisar"] += [(i, problema) for i in tids]
        continue
    # Boleta en $0 para los productos del ticket (Andrés, 16-dic; OC 23615 / BEL 611294): no hay monto que
    # acreditar. Antes la NC se creaba, quedaba en $0 tras la poda y no se posteaba: cada hora un borrador $0
    # y el ticket alternando entre «revisar» y «nc_previa». Queda en revisar, sin NC ni devolución de inventario.
    if sum(por_prod[p]["price_unit"] * q for p, q in lineas.items()) <= 0:
        marcas["revisar"] += [(i, f"boleta {bol['name']} en $0 para los productos del ticket: no hay monto que "
                                  "acreditar con NC (revisar a mano)") for i in tids]
        continue
    total_flag = (set(lineas) == set(cant_bol)) and all(lineas[p] == cant_bol[p] for p in lineas)
    frecep = min((c["frecep"] for c in cs if c["frecep"]), default=None)
    if frecep and str(frecep)[:7] == f"{HOY:%Y-%m}":
        fecha_nc = str(frecep)[:10]
    else:
        fecha_nc = str(HOY)
    rec, mixto = recibido(cs)
    acciones.append({"bol": bol, "pedido": ords[0]["name"], "so_id": ords[0]["id"], "tids": tids,
                     "trefs": [c["t"]["ticket_ref"] for c in cs], "lineas": lineas, "total": total_flag,
                     "fecha": fecha_nc, "oc": oc, "frecep": frecep, "rec": rec, "mixto": mixto,
                     "estados": ", ".join(sorted({str(c["estado"]) for c in cs if c["estado"]})),
                     "monto_est": sum(por_prod[p]["price_unit"] * q for p, q in lineas.items()),
                     "tprods": {pid_de(c["prod"]) for c in cs}})


def planificar_inventario(lst):
    """Decide, para cada NC, si va con devolución de inventario (ver docstring). Solo lee.
    Deja en cada acción: inv (despacho, unidades por movimiento, devolución a retomar) o None,
    inv_motivo (texto para el Excel y el ticket) y costo_dev (costo de las unidades del ticket)."""
    so_ids = sorted({a["so_id"] for a in lst})
    outs = collections.defaultdict(list)
    for i in range(0, len(so_ids), 400):
        for p in ex("stock.picking", "search_read", [("sale_id", "in", so_ids[i:i+400]), ("state", "=", "done"),
                                                     ("location_dest_id.usage", "=", "customer")],
                    fields=["id", "name", "sale_id", "location_id"], limit=5000):
            outs[p["sale_id"][0]].append(p)
    out_ids = [p["id"] for ps in outs.values() for p in ps]
    devs, movs = collections.defaultdict(list), collections.defaultdict(list)
    for i in range(0, len(out_ids), 400):
        ch = out_ids[i:i+400]
        for r in ex("stock.picking", "search_read", [("return_id", "in", ch), ("state", "!=", "cancel")],
                    fields=["id", "name", "state", "origin", "return_id"], limit=5000):
            devs[r["return_id"][0]].append(r)
        for m in ex("stock.move", "search_read", [("picking_id", "in", ch), ("state", "=", "done")],
                    fields=["id", "picking_id", "product_id", "quantity", "bom_line_id", "sale_line_id"], limit=20000):
            movs[m["picking_id"][0]].append(m)
    mids = [m["id"] for ms in movs.values() for m in ms]
    val = collections.defaultdict(lambda: [0.0, 0.0])
    for i in range(0, len(mids), 800):
        for l in ex("stock.valuation.layer", "search_read", [("stock_move_id", "in", mids[i:i+800])],
                    fields=["stock_move_id", "value", "quantity"], limit=20000):
            val[l["stock_move_id"][0]][0] += l["value"]
            val[l["stock_move_id"][0]][1] += l["quantity"]
    costo_u = {k: abs(v / q) if q else 0 for k, (v, q) in val.items()}
    slids = sorted({m["sale_line_id"][0] for ms in movs.values() for m in ms if m["sale_line_id"]})
    sl = {}
    for i in range(0, len(slids), 800):
        for l in ex("sale.order.line", "read", slids[i:i+800], fields=["product_id", "product_uom_qty"]):
            sl[l["id"]] = l
    # Kits NO inventariables (47 al 20-oct): Odoo no les pone línea de costo ni en la boleta ni
    # en la NC, así que la devolución dejaría la 111009 descuadrada (test3). Solo NC hasta
    # marcarlos como inventariables, como los otros 464.
    pids = sorted({p for a in lst for p in a["lineas"]})
    kit_no_inv = set()
    for i in range(0, len(pids), 800):
        kit_no_inv |= {p["id"] for p in ex("product.product", "read", pids[i:i+800], fields=["is_kits", "is_storable"])
                       if p["is_kits"] and not p["is_storable"]}
    # Error de despacho: lo que llegó pasa de CA1/Stock a BPV, así que en Odoo tiene que estar en
    # CA1/Stock y no ser un kit (un kit no se traslada, solo sus componentes).
    rec_pids = sorted({p for a in lst for p in a.get("rec") or {}})
    disp_ca1, rec_kit = collections.Counter(), set()
    if rec_pids:
        for q in ex("stock.quant", "search_read", [("product_id", "in", rec_pids), ("location_id", "child_of", CA1_STOCK)],
                    fields=["product_id", "quantity"], limit=10000):
            disp_ca1[q["product_id"][0]] += q["quantity"]
        rec_kit = {p["id"] for p in ex("product.product", "read", rec_pids, fields=["is_kits"]) if p["is_kits"]}
    for a in lst:
        a["inv"], a["costo_dev"] = None, 0
        os_ = outs.get(a["so_id"], [])
        if len(os_) != 1:
            a["inv_motivo"] = f"solo NC: pedido {'sin despacho' if not os_ else f'con {len(os_)} despachos'}"
            continue
        out = os_[0]
        # Unidades a devolver por movimiento del despacho. Un kit se vende en una línea y se
        # despacha por componentes: se devuelve la proporción del kit que trae el ticket.
        pend, cant = dict(a["lineas"]), {}
        for m in movs.get(out["id"], []):
            l = sl.get(m["sale_line_id"][0]) if m["sale_line_id"] else None
            p = l["product_id"][0] if l else m["product_id"][0]
            if p not in pend:
                continue
            if m["bom_line_id"] and l and l["product_uom_qty"]:
                q = round(m["quantity"] * min(1, a["lineas"][p] / l["product_uom_qty"]), 4)
            else:
                q = min(m["quantity"], pend[p])
                pend[p] -= q
            if q > 0:
                cant[m["id"]] = q
        a["costo_dev"] = sum(q * costo_u.get(mid, 0) for mid, q in cant.items())
        prev = devs.get(out["id"], [])
        ajenas = [r for r in prev if TAG not in str(r.get("origin") or "")]
        if not a["frecep"] or str(a["frecep"])[:10] < CORTE_BPV:
            a["inv_motivo"] = ("solo NC: recibido antes del 07-oct (ya está en BPV)" if a["frecep"]
                               else "solo NC: ticket sin F. recepción PV")
        elif not origen_ok(out["location_id"][1]):
            a["inv_motivo"] = f"solo NC: despachado desde {out['location_id'][1]}"
        elif ajenas:
            a["inv_motivo"] = f"solo NC: el despacho ya tiene la devolución {ajenas[0]['name']}"
        elif not cant:
            a["inv_motivo"] = "solo NC: el producto del ticket no está en el despacho"
        elif kit_no_inv & set(a["lineas"]):
            a["inv_motivo"] = "solo NC: kit no inventariable en Odoo"
        elif a.get("rec"):
            # Si una corrida anterior ya hizo la devolución, el traslado puede estar hecho y el
            # stock de lo que llegó ya descontado: no se vuelve a exigir.
            falta = [] if prev else [p for p, q in a["rec"].items() if p in rec_kit or disp_ca1[p] < q]
            if not ERROR_INV:
                a["inv_motivo"] = "solo NC: error de despacho (inventario a mano; AGENTE_NC_ERROR_DESPACHO_INVENTARIO)"
            elif a["mixto"]:
                a["inv_motivo"] = "solo NC: error de despacho mezclado con otros tickets de la OC (inventario a mano)"
            elif out["location_id"][0] != CA1_OUTPUT:
                a["inv_motivo"] = f"solo NC: error de despacho desde {out['location_id'][1]} (inventario a mano)"
            elif falta:
                a["inv_motivo"] = "solo NC: error de despacho, lo que llegó es kit o no tiene stock en CA1/Stock (inventario a mano)"
            else:
                for p, q in a["rec"].items():
                    disp_ca1[p] -= q
                a["inv"] = {"out": out, "cant": cant, "ret": prev[0]["id"] if prev else None, "rec": a["rec"]}
                a["inv_motivo"] = ("error de despacho: lo comprado vuelve a CA1/Stock y lo que llegó pasa a BPV"
                                   + (f" (retoma {prev[0]['name']})" if prev else ""))
        else:
            a["inv"] = {"out": out, "cant": cant, "ret": prev[0]["id"] if prev else None}
            a["inv_motivo"] = (f"devolución a {out['location_id'][1]} y traslado a BPV"
                               + (f" (retoma {prev[0]['name']})" if prev else ""))


def origen_ok(nombre):
    """Bodegas a las que vuelve la devolución en Odoo antes de pasar a BPV: CA1/Output, Full
    (BF*, BKC1) y OOB. Otras (consignación, tiendas) siguen saliendo solo con NC."""
    raiz = str(nombre).split("/")[0]
    return nombre == "CA1/Output" or raiz.startswith("BF") or raiz in ("BKC1", "OOB")


# Lo que sale en un cambio es el pick con documento origen «PV» + OC; si no existe, el cambio no
# se ha despachado (Max, 22-oct).
pv_por_oc = collections.defaultdict(list)
oc_c = sorted(cam_por_oc)
for i in range(0, len(oc_c), 400):
    ch = oc_c[i:i+400]
    for p in ex("stock.picking", "search_read", [("origin", "in", [f"PV{o}" for o in ch] + [f"PV#{o}" for o in ch]),
                                                 ("state", "!=", "cancel")],
                fields=["name", "origin", "state", "location_id"], limit=5000):
        pv_por_oc[norm_oc(p["origin"])].append(p)

inv_cambio = []   # cambios: solo inventario, sin NC ni reembolso
for oc, cs in cam_por_oc.items():
    ords = ord_por_oc.get(oc, [])
    if len(ords) != 1:
        continue
    lin_c = collections.Counter()
    for c in cs:
        lin_c[c["prod"][0] if isinstance(c["prod"], (list, tuple)) else c["prod"]] += c["qty"]
    rec, mixto = recibido(cs)
    frecep = min((c["frecep"] for c in cs if c["frecep"]), default=None)
    pvs = pv_por_oc.get(oc, [])
    obs = []
    if any(c["reembolso"] == "Sí" for c in cs):
        obs.append("Aplica Reembolso = Sí: NC por la diferencia, a mano")
    if frecep and str(frecep)[:10] >= CORTE_BPV:
        if not pvs:
            obs.append("sin pick PV: el cambio no se ha despachado")
        elif any(c["motivo"] == "Reenvío" for c in cs) and any(p["location_id"][1].startswith("CA1/") for p in pvs):
            # La unidad que vuelve al cliente está en BPV: si el pick sale de CA1, BPV queda
            # con una unidad fantasma y CA1 con una de menos.
            obs.append("reenvío: el pick PV sale de CA1 y la unidad está en BPV (debería salir de BPV)")
    inv_cambio.append({"bol": None, "pedido": ords[0]["name"], "so_id": ords[0]["id"], "tids": [c["t"]["id"] for c in cs],
                       "trefs": [c["t"]["ticket_ref"] for c in cs], "lineas": dict(lin_c), "oc": oc, "cambio": True,
                       "frecep": frecep, "rec": rec, "mixto": mixto,
                       "motivo": ", ".join(sorted({c["motivo"] for c in cs})),
                       "reembolso": ", ".join(sorted({c["reembolso"] for c in cs if c["reembolso"]})),
                       "pv": ", ".join(f"{p['name']} ({p['state']}, {p['location_id'][1]})" for p in pvs),
                       "obs": "; ".join(obs),
                       "estados": ", ".join(sorted({str(c["estado"]) for c in cs if c["estado"]}))})
def salidas_sin_pedido_posteriores(items):
    """Caso S300123 (12-nov): Recíbelo devolvió un pedido, el ticket se cargó como Devolución y bodega
    reenvió las unidades con un despacho manual SIN pedido. Si después del despacho del pedido salió al
    mismo cliente (o con el pedido/OC en el origen o la nota), sin pedido, alguno de los productos del
    ticket, la venta se volvió a entregar: ni NC ni devolución hasta que bodega/Postventa lo aclaren.
    items: [(clave, so_id, pedido, oc, {product_id})] → {clave: "CA1/OUT/… del AAAA-MM-DD"}."""
    so_ids = sorted({i[1] for i in items})
    pids = sorted({p for i in items for p in i[4]})
    if not so_ids or not pids:
        return {}
    desp = collections.defaultdict(list)   # so_id -> [(fecha despacho, cliente del despacho)]
    for i in range(0, len(so_ids), 400):
        for p in ex("stock.picking", "search_read", [("sale_id", "in", so_ids[i:i+400]), ("state", "=", "done"),
                                                     ("location_dest_id.usage", "=", "customer")],
                    fields=["sale_id", "date_done", "partner_id"], limit=10000):
            desp[p["sale_id"][0]].append((p["date_done"], p["partner_id"][0] if p["partner_id"] else None))
    desde = min((d for v in desp.values() for d, _ in v if d), default=None)
    if not desde:
        return {}
    sueltos = ex("stock.move", "search_read", [("product_id", "in", pids), ("state", "=", "done"), ("date", ">", desde),
                                               ("location_dest_id.usage", "=", "customer"), ("picking_id.sale_id", "=", False)],
                 fields=["picking_id", "product_id", "date"], limit=20000)
    # Cliente genérico (p. ej. «Duty Free T C S A, Cliente Travel Duty», 20.461 pedidos): el mismo cliente no
    # dice nada, solo vale el pedido/OC en el origen o la nota (falso positivo 12-nov: CA1/OUT/300577 era el
    # cambio de otra OC de Travel Duty). Marketplace y B2B despachan a un contacto por comprador.
    clientes_esp = {c for c in {c for v in desp.values() for _, c in v if c}
                    if ex("sale.order", "search_count", [("partner_shipping_id", "=", c)]) <= 20}
    pk = {}
    pk_ids = sorted({m["picking_id"][0] for m in sueltos if m["picking_id"]})
    for i in range(0, len(pk_ids), 400):
        for p in ex("stock.picking", "read", pk_ids[i:i+400], fields=["name", "partner_id", "origin", "note"]):
            pk[p["id"]] = p
    out = {}
    for clave, so_id, pedido, oc, prods in items:
        ds = [x for x in desp.get(so_id, []) if x[0]]
        if not ds:
            continue
        f0, clientes = min(d for d, _ in ds), {c for _, c in ds if c in clientes_esp}
        for m in sorted(sueltos, key=lambda x: x["date"]):
            if m["product_id"][0] not in prods or m["date"] <= f0 or not m["picking_id"]:
                continue
            p = pk[m["picking_id"][0]]
            txt = f"{p.get('origin') or ''} {re.sub(r'<[^>]+>', ' ', p.get('note') or '')}"
            if (p["partner_id"] and p["partner_id"][0] in clientes) or pedido in txt or (oc and len(oc) >= 5 and oc in txt):
                out[clave] = f"{p['name']} del {m['date'][:10]}"
                break
    return out


# Con los productos de la boleta y los del ticket: en un pack, el reenvío sale por componentes.
reenv = salidas_sin_pedido_posteriores([(id(a), a["so_id"], a["pedido"], a["oc"], set(a["lineas"]) | a["tprods"]) for a in acciones])
if reenv:
    for a in acciones:
        if id(a) in reenv:
            marcas["revisar"] += [(i, f"posible reenvío: {reenv[id(a)]} salió sin pedido al mismo cliente con el producto del ticket "
                                      "(confirmar con bodega antes de la NC)") for i in a["tids"]]
    acciones = [a for a in acciones if id(a) not in reenv]
    print(f"NC retenidas por posible reenvío sin pedido: {len(reenv)}")

planificar_inventario(acciones + inv_full + inv_cambio)

# Lista de boletas autorizadas (Andrés 05-oct, opción 2): mientras la variable tenga
# boletas, se emiten SOLO esas; el resto queda retenido (sin marcar) hasta validarlo.
# Vacía = sin restricción.
AUTORIZADAS = {b.strip() for b in os.environ.get("AGENTE_NC_BOLETAS_AUTORIZADAS", "").split(",") if b.strip()}
retenidas = []
if AUTORIZADAS:
    retenidas = [a for a in acciones if a["bol"]["name"] not in AUTORIZADAS]
    acciones = [a for a in acciones if a["bol"]["name"] in AUTORIZADAS]
    print(f"lista de boletas autorizadas activa: {len(acciones)} autorizadas · {len(retenidas)} retenidas hasta validarlas")

print(f"\nNC a emitir: {len(acciones)} (tope por corrida: {MAX_NC_POR_CORRIDA})")
tot_m = sum(a["monto_est"] for a in acciones)
print(f"Monto estimado (neto líneas): ${tot_m:,.0f}")
for a in acciones[:15]:
    print(f"  {'TOTAL ' if a['total'] else 'PARCIAL'} boleta {a['bol']['name']} OC {a['oc']} fecha {a['fecha']} ~${a['monto_est']:,.0f} tickets {a['trefs']}")
if len(acciones) > 15:
    print(f"  ... y {len(acciones)-15} más")
for nombre_l, lst_ in (("a emitir", acciones), ("retenidas", retenidas), ("Fulfillment (sin NC)", inv_full),
                       ("cambios (sin NC)", inv_cambio)):
    inv_c = collections.Counter(a["inv_motivo"].split(" (retoma")[0] for a in lst_)
    if inv_c:
        print(f"inventario de las NC {nombre_l}: {dict(inv_c)} · costo devuelto "
              f"${sum(a['costo_dev'] for a in lst_ if a['inv']):,.0f}")
obs_c = collections.Counter(o for a in inv_cambio for o in a["obs"].split("; ") if o)
if obs_c:
    print(f"cambios, observaciones: {dict(obs_c)}")
for est, lst in marcas.items():
    print(f"\n{est}: {len(lst)}")
    for tid, m in lst[:6]:
        print(f"   ticket {tid}: {m}")


def estado_manual(oc, cs):
    """Estado NC de una OC de canal manual, con las mismas consultas del agente. Solo informa."""
    ords = ord_por_oc.get(oc, [])
    elegida = None
    if len(ords) > 1:
        res, ped, elegida, _ = elegir_documento(oc, ords, cs)
        if res == "nc_previa":
            return "ya tiene NC", None, 0
        if res == "ambiguo":
            return "pedido ambiguo", None, 0
        ords = [ped]
    if not ords:
        return "pedido no encontrado", None, 0
    if ords[0]["id"] in ped_full:
        return "Fulfillment (no lleva NC)", None, 0
    boletas = [elegida] if elegida else [bol_por_id[i] for i in ords[0]["invoice_ids"] if i in bol_por_id]
    if not boletas:
        return "sin boleta", None, 0
    if len(boletas) > 1:
        res, _, elegida, _ = elegir_documento(oc, ords, cs)
        if res == "nc_previa":
            return "ya tiene NC", None, 0
        if res == "ambiguo":
            return f"{len(boletas)} boletas", None, 0
        boletas = [elegida]
    bol = boletas[0]
    ped_manual[oc] = ords[0]
    if nc_por_bol.get(bol["id"]) or str(bol.get("l10n_latam_document_number") or "") in nc_ref_folios:
        return "ya tiene NC", bol, 0
    if fecha_bol.get(bol["id"], "9999") < LIM_PLAZO:
        return f"fuera de plazo ({R.PLAZO_NC_MESES} meses)", bol, monto_oc(bol, cs)
    return "PENDIENTE NC", bol, monto_oc(bol, cs)


filas_man = []
ped_manual = {}   # oc -> pedido elegido (también cuando la OC era ambigua)
for oc, cs in man_por_oc.items():
    est, bol, monto = estado_manual(oc, cs)
    ords = ord_por_oc.get(oc, [])
    for c in cs:
        filas_man.append({"grupo": c["detalle"], "canal": c["canal"], "ticket": c["t"]["ticket_ref"],
                          "titulo": c["t"]["name"], "oc": oc,
                          "pedido": ped_manual[oc]["name"] if oc in ped_manual else (ords[0]["name"] if len(ords) == 1 else ""),
                          "estado NC": est,
                          "boleta": bol["name"] if bol else "", "fecha boleta": fecha_bol.get(bol["id"]) if bol else "",
                          "monto estimado OC": round(monto), "creado": str(c["t"].get("create_date") or "")[:10]})
# Manuales con NC pendiente: el mismo resguardo de reenvío (S300123 estaba en esta lista, $198.252 ×3).
pend_man = {f["oc"] for f in filas_man if f["estado NC"] == "PENDIENTE NC" and f["oc"] in ped_manual}
reenv_man = salidas_sin_pedido_posteriores([(oc, ped_manual[oc]["id"], ped_manual[oc]["name"], oc,
                                             {pid_de(c["prod"]) for c in man_por_oc[oc] if c["prod"]}) for oc in pend_man])
for f in filas_man:
    if f["estado NC"] == "PENDIENTE NC" and f["oc"] in reenv_man:
        f["estado NC"] = f"PENDIENTE NC · posible reenvío: {reenv_man[f['oc']]} salió sin pedido (confirmar antes de emitir)"
for c in manuales:
    if not c["oc"]:
        filas_man.append({"grupo": c["detalle"], "canal": c["canal"], "ticket": c["t"]["ticket_ref"],
                          "titulo": c["t"]["name"], "oc": "", "pedido": "", "estado NC": "sin Nº de orden",
                          "boleta": "", "fecha boleta": "", "monto estimado OC": 0,
                          "creado": str(c["t"].get("create_date") or "")[:10]})
# Cambio con «Aplica Reembolso» = Sí (Max, 22-oct): NC por la diferencia entre lo devuelto y lo que
# salió con el pick PV. El pick no tiene precio en Odoo, así que la emite Facturación; el monto
# de la hoja es el precio en boleta de lo devuelto (el tope de esa NC).
for oc, cs in cam_por_oc.items():
    if not any(c["reembolso"] == "Sí" for c in cs):
        continue
    est, bol, monto = estado_manual(oc, cs)
    ords = ord_por_oc.get(oc, [])
    for c in cs:
        filas_man.append({"grupo": "Cambio con reembolso (NC por la diferencia)", "canal": c["canal"],
                          "ticket": c["t"]["ticket_ref"], "titulo": c["t"]["name"], "oc": oc,
                          "pedido": ords[0]["name"] if len(ords) == 1 else "", "estado NC": est,
                          "boleta": bol["name"] if bol else "", "fecha boleta": fecha_bol.get(bol["id"]) if bol else "",
                          "monto estimado OC": round(monto)})
cm = collections.Counter((f["grupo"], f["estado NC"]) for f in filas_man)
print("\nmanuales por grupo y estado NC:", dict(cm))

if EXCEL and not LIVE:
    import pandas as pd
    nombre_t = {t["id"]: t for t in tickets}

    def fila_ticket(c):
        t = c["t"]
        return {"ticket": t["ticket_ref"], "titulo": t["name"], "canal": c["canal"],
                "equipo": (t.get("team_id") or [0, ""])[1], "motivo": R.texto(t, "Motivo"),
                "resolución": R.texto(t, "Resolución"), "estado producto": c["estado"],
                "oc": c["oc"], "creado": str(t.get("create_date") or "")[:10], "detalle": c["detalle"]}

    oc_de_tid = {c["t"]["id"]: c["oc"] for c in cand}

    def lineas_txt(a):
        nom = {l["product_id"][0]: l["product_id"][1] for l in lin_por_bol.get(a["bol"]["id"], []) if l["product_id"]}
        return ", ".join(f"{str(nom.get(p, p))[:50]} ×{q:g}" for p, q in a["lineas"].items())

    def filas_nc(lst):
        return pd.DataFrame([{
            "boleta": a["bol"]["name"], "pedido": a["pedido"], "oc": a["oc"], "tickets": ", ".join("#" + str(r) for r in a["trefs"]),
            "canal": ", ".join(sorted({R.canal_canonico(R.texto(nombre_t[i], "Canal")) for i in a["tids"]})),
            "tipo": "total" if a["total"] else "parcial", "fecha NC": a["fecha"],
            "monto estimado": round(a["monto_est"]), "recepción PV": str(a["frecep"] or "")[:10],
            "estado producto": a["estados"], "inventario": a["inv_motivo"],
            "costo unidades": round(a["costo_dev"]), "líneas NC": lineas_txt(a)} for a in lst],
            columns=["boleta", "pedido", "oc", "tickets", "canal", "tipo", "fecha NC", "monto estimado",
                     "recepción PV", "estado producto", "inventario", "costo unidades", "líneas NC"])

    def fila_marca(est, tid, m):
        oc = oc_de_tid.get(tid, "")
        bol, monto, pedido = ctx_oc.get(oc, (None, 0, ""))
        # «creado» y «fecha pedido» los usa el pulso para sacar de «OC por corregir» las compras con más
        # de 6 meses (Andrés, 14-dic): la compra es anterior a la creación del ticket.
        fped = max((str(o.get("date_order") or "")[:10] for o in ord_por_oc.get(oc, [])), default="")
        return {"estado": est, "ticket": nombre_t[tid]["ticket_ref"], "titulo": nombre_t[tid]["name"],
                "canal": R.canal_canonico(R.texto(nombre_t[tid], "Canal")), "motivo": m, "oc": oc, "pedido": pedido,
                "boleta": bol["name"] if bol else "", "fecha boleta": fecha_bol.get(bol["id"], "") if bol else "",
                "monto estimado OC": round(monto), "creado": str(nombre_t[tid].get("create_date") or "")[:10],
                "fecha pedido": fped}

    hojas = {}
    hojas["1 Emitiría el agente"] = filas_nc(acciones)
    # Cumplen las reglas pero no están en la lista autorizada: esperan validación de Max.
    hojas["1b Retenidas"] = filas_nc(retenidas)
    hojas["1c Fulfillment inventario"] = pd.DataFrame([{
        "pedido": a["pedido"], "oc": a["oc"], "tickets": ", ".join("#" + str(r) for r in a["trefs"]),
        "canal": ", ".join(sorted({R.canal_canonico(R.texto(nombre_t[i], "Canal")) for i in a["tids"]})),
        "recepción PV": str(a["frecep"] or "")[:10], "estado producto": a["estados"], "inventario": a["inv_motivo"].replace("solo NC: ", "sin devolución: "),
        "costo unidades": round(a["costo_dev"]), "activo": "sí" if FULL_INV else "no (AGENTE_NC_FULL_INVENTARIO)"} for a in inv_full])
    hojas["1d Cambios inventario"] = pd.DataFrame([{
        "pedido": a["pedido"], "oc": a["oc"], "tickets": ", ".join("#" + str(r) for r in a["trefs"]),
        "canal": ", ".join(sorted({R.canal_canonico(R.texto(nombre_t[i], "Canal")) for i in a["tids"]})),
        "recepción PV": str(a["frecep"] or "")[:10], "estado producto": a["estados"],
        "motivo": a["motivo"], "aplica reembolso": a["reembolso"],
        "inventario": ("ya devuelto por el agente" if a["inv"] and a["inv"]["ret"] else a["inv_motivo"].replace("solo NC: ", "sin devolución: ")),
        "costo unidades": round(a["costo_dev"]), "pick PV": a["pv"], "observación": a["obs"],
        "activo": ("en espera (AGENTE_NC_CAMBIO_EXCLUIR)" if CAMBIO_EXCLUIR & {str(r) for r in a["trefs"]} else "sí")
                  if CAMBIO_INV else "no (AGENTE_NC_CAMBIO_INVENTARIO)"} for a in inv_cambio])
    hojas["2 Agente - revisar"] = pd.DataFrame([fila_marca(est, tid, m) for est, lst in marcas.items() for tid, m in lst])
    hojas["3 Manuales"] = pd.DataFrame(filas_man)
    hace7 = str(datetime.date.today() - datetime.timedelta(days=7))
    camb = [fila_ticket(c) for c in otros if c["bucket"] == R.CAMBIO]
    hojas["4 Cambio"] = pd.DataFrame(camb)
    hojas["5 Cambio ultima semana"] = pd.DataFrame([f for f in camb if f["creado"] >= hace7])
    hojas["6 Sin revisar"] = pd.DataFrame([fila_ticket(c) for c in otros if c["bucket"] == R.SIN_REVISAR])
    hojas["7 PV en titulo"] = pd.DataFrame([fila_ticket(c) for c in otros if c["bucket"] == R.PV_TITULO])
    hojas["8 No recepcionado"] = pd.DataFrame([fila_ticket(c) for c in otros if c["bucket"] == R.NO_RECEPCIONADO])
    hojas["9 Sin reembolso"] = pd.DataFrame([fila_ticket(c) for c in otros if c["bucket"] == R.SIN_REEMBOLSO])
    resumen = [("Clasificación", k, v, None) for k, v in conteo.most_common()]
    resumen += [("Agente", "emitiría NC", len(acciones), round(sum(a["monto_est"] for a in acciones)))]
    resumen += [("Agente", "retenida (lista autorizada)", len(retenidas), round(sum(a["monto_est"] for a in retenidas)))]
    for nombre_l, lst_ in (("emitiría", acciones), ("retenida", retenidas)):
        for mot, n in collections.Counter(a["inv_motivo"].split(" (retoma")[0] for a in lst_).most_common():
            resumen += [(f"Inventario ({nombre_l})", mot, n, round(sum(a["costo_dev"] for a in lst_ if a["inv_motivo"].startswith(mot))))]
    resumen += [("Agente", f"marca {k}", len(v), None) for k, v in marcas.items()]
    resumen += [("Manual", f"{g} · {e}", n, None) for (g, e), n in sorted(cm.items())]
    with pd.ExcelWriter(EXCEL) as w:
        pd.DataFrame(resumen, columns=["bloque", "concepto", "tickets / NC", "monto"]).to_excel(w, sheet_name="Resumen", index=False)
        for n, d in hojas.items():
            d.to_excel(w, sheet_name=n, index=False)
    print(f"Excel de validación: {EXCEL}")

if not LIVE:
    print("\nDRY-RUN — no se escribió nada (ni campo ni NC).")
    sys.exit(0)

# ---- 3) EJECUCIÓN ----
def marcar(tids, estado, nota):
    ex("helpdesk.ticket", "write", tids, {"x_estado_nc": estado})
    for tid in tids:
        try:
            ex("helpdesk.ticket", "message_post", [tid], body=f"[Agente NC] {nota}")
        except Exception:
            pass

def validar_picking(pid, dest):
    """Reserva, completa las cantidades y valida (mismo procedimiento probado en test3). Se
    completa aunque no se pueda reservar: CA1/Output tiene productos en negativo y el producto
    ya está físicamente en Postventa.
    Fija la razón de la transferencia (tipo de traslado SII), que Odoo deja en 1 (venta): 7 en la
    devolución del cliente; 5 en el traslado a BPV y en el BPV/STOR que Odoo crea al validarlo."""
    es_dev = ex("stock.picking", "read", [pid], fields=["return_id"])[0]["return_id"]
    ex("stock.picking", "write", [pid], {"l10n_cl_delivery_guide_reason": "7" if es_dev else "5"})
    ex("stock.picking", "action_assign", [pid])
    mv = ex("stock.move", "search_read", [("picking_id", "=", pid)], fields=["id", "product_uom_qty", "quantity"])
    for m in mv:
        if m["quantity"] < m["product_uom_qty"]:
            ex("stock.move", "write", [m["id"]], {"quantity": m["product_uom_qty"]})
    ex("stock.move.line", "write", ex("stock.move.line", "search", [("picking_id", "=", pid)]), {"location_dest_id": dest})
    ex("stock.move", "write", [m["id"] for m in mv], {"picked": True})
    ex("stock.picking", "button_validate", [pid], context={"skip_sms": True, "skip_backorder": True})
    p = ex("stock.picking", "read", [pid], fields=["name", "state"])[0]
    if p["state"] != "done":
        raise Exception(f"{p['name']} quedó en estado {p['state']}")
    sig = ex("stock.picking", "search", [("move_ids.move_orig_ids.picking_id", "=", pid), ("l10n_cl_delivery_guide_reason", "!=", "5")])
    if sig:
        ex("stock.picking", "write", sig, {"l10n_cl_delivery_guide_reason": "5"})
    return p["name"]


def devolver(a):
    """Paso 1: devolución del despacho original a la bodega de donde salió (CA1/Output, Full u
    OOB), solo con las unidades del ticket y «a reembolsar». En un error de despacho lo comprado
    vuelve a CA1/Stock: en realidad nunca salió. Si una corrida anterior la dejó hecha, se retoma."""
    inv, out = a["inv"], a["inv"]["out"]
    dest = CA1_STOCK if inv.get("rec") else out["location_id"][0]
    if inv["ret"]:
        r = ex("stock.picking", "read", [inv["ret"]], fields=["name", "state"])[0]
        return inv["ret"], (r["name"] if r["state"] == "done" else validar_picking(inv["ret"], dest))
    ctx = {"active_model": "stock.picking", "active_id": out["id"], "active_ids": [out["id"]]}
    w = ex("stock.return.picking", "create", {"picking_id": out["id"]}, context=ctx)
    for l in ex("stock.return.picking.line", "search_read", [("wizard_id", "=", w)], fields=["id", "move_id"]):
        ex("stock.return.picking.line", "write", [l["id"]],
           {"quantity": inv["cant"].get(l["move_id"][0], 0), "to_refund": not a.get("cambio")})
    ex("stock.return.picking", "action_create_returns", [w], context=ctx)
    ret_id = ex("stock.picking", "search", [("return_id", "=", out["id"]), ("state", "!=", "cancel")], order="id desc", limit=1)[0]
    ex("stock.picking", "write", [ret_id], {
        "location_dest_id": dest,
        "origin": f"{out['name']} {TAG} {','.join('#' + str(r) for r in a['trefs'])}]"})
    try:
        return ret_id, validar_picking(ret_id, dest)
    except Exception:
        ex("stock.picking", "action_cancel", [ret_id])
        raise


def trasladar(ret_id, ret_name, nota, recibido=None):
    """Paso 3: de la bodega donde quedó la devolución a BPV/Entrada «devuelto por recepcionar»,
    validado por el agente. Odoo crea solo el BPV/STOR (Entrada → Stock) que valida bodega.
    En un error de despacho (recibido = {producto: unidades}) pasa a BPV lo que llegó, desde
    CA1/Stock, donde Odoo todavía lo tiene. No duplica: si la devolución ya tiene traslado, no
    hace nada."""
    prev = ex("stock.picking", "search_read", [("picking_type_id", "=", T_BPV_INT), ("origin", "=like", f"{ret_name} ·%"),
                                               ("state", "!=", "cancel")], fields=["id", "state"], limit=1)
    if prev:
        # Ya existe: si una corrida cortada lo dejó sin validar, se valida ahora (test3 21-oct).
        if prev[0]["state"] == "done":
            return None
        if prev[0]["state"] == "draft":
            ex("stock.picking", "action_confirm", [prev[0]["id"]])
        return validar_picking(prev[0]["id"], BPV_ENTRADA)
    if recibido:
        origen = CA1_STOCK
        lineas = [(p["id"], p["display_name"], recibido[p["id"]], p["uom_id"][0])
                  for p in ex("product.product", "read", list(recibido), fields=["display_name", "uom_id"])]
    else:
        origen = ex("stock.picking", "read", [ret_id], fields=["location_dest_id"])[0]["location_dest_id"][0]
        lineas = [(m["product_id"][0], m["product_id"][1], m["quantity"], m["product_uom"][0])
                  for m in ex("stock.move", "search_read", [("picking_id", "=", ret_id), ("state", "=", "done")],
                              fields=["product_id", "quantity", "product_uom"]) if m["quantity"]]
    pid = ex("stock.picking", "create", {
        "picking_type_id": T_BPV_INT, "location_id": origen, "location_dest_id": BPV_ENTRADA,
        "origin": f"{ret_name} · {nota} · devuelto por recepcionar",
        "move_ids": [(0, 0, {"name": n[:60], "product_id": p, "product_uom_qty": q, "product_uom": u,
                             "location_id": origen, "location_dest_id": BPV_ENTRADA}) for p, n, q, u in lineas]})
    ex("stock.picking", "action_confirm", [pid])
    return validar_picking(pid, BPV_ENTRADA)


# Devoluciones del agente (últimos 30 días) que quedaron sin traslado a BPV (corrida cortada entre pasos).
# Fuera las de error de despacho (vuelven a CA1/Stock): ahí lo que pasa a BPV es otro producto,
# que solo conoce el ticket; si quedaron sin traslado, se avisa para completarlo a mano.
hace30 = (datetime.datetime.utcnow() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
for r in ex("stock.picking", "search_read", [("origin", "ilike", TAG), ("state", "=", "done"), ("return_id", "!=", False),
                                             ("create_date", ">=", hace30), ("location_dest_id.usage", "=", "internal"),
                                             ("location_dest_id", "!=", CA1_STOCK)],
            fields=["id", "name", "origin"], limit=500):
    try:
        tr = trasladar(r["id"], r["name"], r["origin"].split(TAG)[-1].strip(" ]"))
        if tr:
            print(f"  ↪ traslado pendiente completado: {r['name']} → {tr}")
    except Exception as e:
        print(f"  ⚠ traslado pendiente de {r['name']} falló: {str(e)[:150]}")
for r in ex("stock.picking", "search_read", [("origin", "ilike", TAG), ("state", "=", "done"), ("return_id", "!=", False),
                                             ("create_date", ">=", hace30), ("location_dest_id", "=", CA1_STOCK)],
            fields=["id", "name", "origin"], limit=500):
    if not ex("stock.picking", "search_count", [("picking_type_id", "=", T_BPV_INT), ("origin", "=like", f"{r['name']} ·%"),
                                                ("state", "=", "done")]):
        print(f"  ⚠ error de despacho {r['name']} ({r['origin']}): lo que llegó no pasó a BPV, completar a mano")

actual = {t["id"]: t.get("x_estado_nc") for t in tickets}
for est, lst in marcas.items():
    ids = [i for i, _ in lst if actual.get(i) != est]   # solo las que cambian
    if ids:
        ex("helpdesk.ticket", "write", ids, {"x_estado_nc": est})
print("campos marcados (no emisores)")

emitidas, errores, sin_inv = 0, [], []
for a in acciones[:MAX_NC_POR_CORRIDA]:
    try:
        bol = a["bol"]
        # 1) Primero la devolución: así la NC toma el costo del despacho original. Si emitiera
        # antes, tomaría el costo promedio de hoy y la 111009 quedaría con diferencia (test3).
        ret, nota_inv = None, f" Inventario: {a['inv_motivo']}."
        if a["inv"]:
            try:
                ret = devolver(a)
            except Exception as e:
                # No se frena la NC (es del cliente): sale como antes del 20-oct y queda avisado.
                nota_inv = f" Devolución de inventario NO hecha ({str(e)[:120]}): revisar con bodega."
                sin_inv.append((a["oc"], f"devolución: {str(e)[:150]}"))
                print(f"  ⚠ OC {a['oc']}: la devolución de inventario falló, sale solo la NC: {str(e)[:120]}")
        wiz = ex("account.move.reversal", "create", {
            "move_ids": [(6, 0, [bol["id"]])], "date": a["fecha"],
            "reason": f"Devolución postventa tickets {','.join('#'+str(r) for r in a['trefs'])}",
            "journal_id": bol["journal_id"][0],
            "l10n_cl_edi_reference_doc_code": "1" if a["total"] else "3",
        })
        ex("account.move.reversal", "reverse_moves", [wiz])
        nc = ex("account.move", "search_read",
                [("move_type", "=", "out_refund"), ("reversed_entry_id", "=", bol["id"]), ("state", "=", "draft")],
                fields=["id", "ref"], order="id desc", limit=1)[0]
        if not a["total"]:
            ls = ex("account.move.line", "search_read",
                    [("move_id", "=", nc["id"]), ("display_type", "=", "product")],
                    fields=["id", "product_id", "quantity"])
            # La cantidad devuelta se REPARTE entre las líneas del mismo producto: una
            # boleta puede traer el producto repetido en varias líneas (qty 1 + qty 1).
            # Antes se escribía el total en CADA línea → se acreditaba el doble (4 NC
            # con $190.930 de exceso, 01-02 sep 2026). Además nunca se asigna más de lo
            # que trae la línea original, así la NC no puede superar a la boleta.
            pendiente = dict(a["lineas"])
            for l in ls:
                pid = l["product_id"][0] if l["product_id"] else 0
                resta = pendiente.get(pid, 0)
                if resta <= 0:
                    ex("account.move.line", "unlink", [l["id"]])
                    continue
                asignar = min(l["quantity"], resta)
                pendiente[pid] = resta - asignar
                if abs(l["quantity"] - asignar) > 0.001:
                    ex("account.move.line", "write", [l["id"]], {"quantity": asignar})
            sobra = {p: q for p, q in pendiente.items() if q > 0.001}
            if sobra:
                # El ticket pide devolver más unidades de las que tiene la boleta.
                print(f"  ⚠ boleta {bol['name']}: el ticket pide {sobra} unidades de más "
                      f"que la boleta — se acredita solo lo facturado")
        ex("account.move", "write", [nc["id"]],
           {"ref": f"{nc.get('ref') or ''} {TAG} {','.join('#'+str(r) for r in a['trefs'])}]".strip()})
        chk = ex("account.move", "read", [nc["id"]], fields=["amount_total"])[0]
        if chk["amount_total"] <= 0:
            # No dejar el borrador $0 (Andrés, 16-dic): nunca se posteó, no tiene efecto fiscal.
            try:
                ex("account.move", "unlink", [nc["id"]])
            except Exception:
                pass
            raise Exception("NC quedó en $0 tras la poda — no se postea (borrador eliminado)")
        ex("account.move", "action_post", [nc["id"]])
        nc_name = ex("account.move", "read", [nc["id"]], fields=["name"])[0]["name"]
        if ret:
            # 3) Traslado a BPV/Entrada; si falla, la próxima corrida lo completa (barrido de arriba).
            rec = a["inv"].get("rec")
            try:
                tr = trasladar(ret[0], ret[1], f"{nc_name} ({a['estados'] or 'sin estado'})", rec)
                nota_inv = (f" Error de despacho: lo comprado volvió a CA1/Stock ({ret[1]}) y lo que llegó pasó a "
                            f"BPV/Entrada ({tr}); bodega valida el BPV/STOR." if rec else
                            f" Producto devuelto ({ret[1]}) y trasladado a BPV/Entrada ({tr}); bodega valida el BPV/STOR.")
            except Exception as e:
                nota_inv = (f" Error de despacho: lo comprado volvió a CA1/Stock ({ret[1]}); lo que llegó NO pasó a BPV, "
                            f"completar a mano ({str(e)[:100]})." if rec else
                            f" Producto devuelto ({ret[1]}); el traslado a BPV queda para la próxima corrida ({str(e)[:100]}).")
                sin_inv.append((a["oc"], f"traslado: {str(e)[:150]}"))
        marcar(a["tids"], "nc_creada", f"NC emitida por boleta {bol['name']} (${chk['amount_total']:,.0f}).{nota_inv}")
        emitidas += 1
        print(f"  ✔ NC posteada boleta {bol['name']} ${chk['amount_total']:,.0f} tickets {a['trefs']}"
              + (f" · {ret[1]} → BPV" if ret else f" · {a['inv_motivo']}"))
    except Exception as e:
        errores.append((a["oc"], str(e)[:200]))
        try:
            ex("helpdesk.ticket", "write", a["tids"], {"x_estado_nc": "revisar"})
        except Exception:
            pass
        print(f"  ✘ ERROR OC {a['oc']}: {str(e)[:160]}")

print(f"\nEMITIDAS: {emitidas} | errores: {len(errores)} | pendientes próxima corrida: {max(0, len(acciones)-MAX_NC_POR_CORRIDA)}")
if sin_inv:
    print(f"inventario con problema ({len(sin_inv)}): {sin_inv[:10]}")

# Ventas Fulfillment recibidas por Postventa: sin NC, solo devolución a la bodega Full + traslado a BPV.
if FULL_INV:
    hechas_f = 0
    for a in [x for x in inv_full if x["inv"]][:MAX_NC_POR_CORRIDA]:
        try:
            ret = devolver(a)
            tr = trasladar(ret[0], ret[1], f"Fulfillment sin NC ({a['estados'] or 'sin estado'})")
            nota = (f"[Agente NC] Venta Fulfillment (sin NC): producto devuelto a {a['inv']['out']['location_id'][1]} "
                    f"({ret[1]}) y trasladado a BPV/Entrada ({tr or 'ya trasladado'}); bodega valida el BPV/STOR.")
            for tid in a["tids"]:
                ex("helpdesk.ticket", "message_post", [tid], body=nota)
            if not a["con_boleta"]:
                ex("helpdesk.ticket", "write", a["tids"], {"x_estado_nc": "no_aplica"})
            hechas_f += 1
            print(f"  ✔ Fulfillment {a['pedido']} tickets {a['trefs']} · {ret[1]} → BPV")
        except Exception as e:
            print(f"  ✘ Fulfillment {a['pedido']}: {str(e)[:160]}")
    print(f"Fulfillment devueltos a BPV: {hechas_f} de {sum(1 for x in inv_full if x['inv'])}")

# Cambios: devolución SIN reembolso del despacho original + traslado a BPV. Solo los que aún no
# tienen devolución del agente (el ticket no se marca; así no se repite cada corrida).
if CAMBIO_INV:
    hechos_c, pend_c = 0, [x for x in inv_cambio if x["inv"] and not x["inv"]["ret"]
                           and not CAMBIO_EXCLUIR & {str(r) for r in x["trefs"]}]
    for a in pend_c[:MAX_NC_POR_CORRIDA]:
        try:
            ret = devolver(a)
            rec = a["inv"].get("rec")
            tr = trasladar(ret[0], ret[1], f"Cambio sin NC ({a['estados'] or 'sin estado'})", rec)
            nota = (f"[Agente NC] Cambio por error de despacho (sin NC): lo comprado volvió a CA1/Stock ({ret[1]}, sin "
                    f"reembolso) y lo que llegó pasó a BPV/Entrada ({tr or 'ya trasladado'}); el reemplazo sale con la salida PV de bodega."
                    if rec else
                    f"[Agente NC] Cambio (sin NC): producto devuelto a {a['inv']['out']['location_id'][1]} ({ret[1]}, "
                    f"sin reembolso) y trasladado a BPV/Entrada ({tr or 'ya trasladado'}); el reemplazo sale con la salida PV de bodega.")
            for tid in a["tids"]:
                ex("helpdesk.ticket", "message_post", [tid], body=nota)
            hechos_c += 1
            print(f"  ✔ Cambio {a['pedido']} tickets {a['trefs']} · {ret[1]} → BPV")
        except Exception as e:
            print(f"  ✘ Cambio {a['pedido']}: {str(e)[:160]}")
    print(f"Cambios devueltos a BPV: {hechos_c} de {len(pend_c)}")

# ---- 4) reporte semanal a Max (lunes, SOLO la primera corrida del día) ----
# Fix 15-sep: (a) antes salía en CADA corrida horaria del lunes (3+ mails/día);
# ahora solo en la ventana de la primera corrida (07:19 CLT = 11:00-12:30 UTC).
# (b) antes listaba TODOS los nc_previa históricos; ahora solo los NUEVOS de la semana.
hora_utc = datetime.datetime.utcnow().hour
if HOY.weekday() == 0 and LIVE and 11 <= hora_utc < 13:
    try:
        d7 = (datetime.datetime.utcnow() - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        casos = ex("helpdesk.ticket", "search_read",
                   [("x_estado_nc", "=", "nc_previa"), ("write_date", ">=", d7)],
                   fields=["ticket_ref", "name"], limit=200)
        if casos:
            import base64
            from email.message import EmailMessage
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from googleapiclient.discovery import build
            tok = os.environ.get("GMAIL_TOKEN_JSON")
            creds = (Credentials.from_authorized_user_info(json.loads(tok)) if tok
                     else Credentials.from_authorized_user_file(str(ROOT / "agente-comex/config/token.json")))
            if not creds.valid:
                creds.refresh(Request())
            svc = build("gmail", "v1", credentials=creds)
            cuerpo = "Hola Max,\n\nCasos NUEVOS de la última semana con NC PREVIA detectados por el agente (devolución llegó con NC ya emitida) — para investigar:\n\n"
            cuerpo += "\n".join(f"- #{c['ticket_ref']} {c['name']}" for c in casos)
            cuerpo += "\n\n(Solo se listan los detectados en los últimos 7 días; el histórico completo queda filtrable en el Helpdesk por Estado NC = 'NC previa'.)\n\nSaludos,\nAgente NC Postventa"
            msg = EmailMessage()
            msg["To"] = "maximiliano@unionx.cl"
            msg["Cc"] = "andres@unionx.cl"
            msg["From"] = "andres@unionx.cl"
            msg["Subject"] = f"[Agente NC] Reporte semanal: {len(casos)} tickets NUEVOS con NC previa"
            msg.set_content(cuerpo)
            svc.users().messages().send(userId="me", body={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}).execute()
            print(f"reporte semanal a Max enviado ({len(casos)} casos)")
    except Exception as e:
        print(f"reporte semanal falló: {str(e)[:150]}")
