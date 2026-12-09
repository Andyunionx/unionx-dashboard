"""
Pendientes en Odoo de bodega — alarma semanal para Gerardo (viernes 07:30, dentro de email_diario.yml).

Nació del correo «Pendientes en Odoo: salidas B2B, traspasos a Full y picks en borrador» (7-dic-2026).
Gerardo pidió recibirlo cada semana (8-dic). Solo lee Odoo; nunca escribe.

Bloques (bodega CA1):
 1. Salidas B2B por validar. OUT CA1/Output → cliente sin canal de marketplace (x_canal vacío,
    cliente que no es «Cliente <marketplace>», origen que no es de Full), lista (assigned) hace más
    de DIAS_OUT_LISTA días → si salió, falta validarla. Los pedidos con el pick sin hacer NO se
    listan: pueden estar esperando pago o stock, que no es acción de bodega.
 2. Traspasos a Full sin registrar. Envíos a Full (origen FF* o FBF*): unidades pickeadas a
    CA1/Output hace más de DIAS_TRASPASO días sin el 2º paso hecho (traspaso a BF* o salida al canal).
 3. Picks en borrador. Picks de envíos a Full sin hacer cuya fecha programada pasó hace más de
    DIAS_FF_VENCIDO días (¿salió o se reemplazó?), y otros movimientos de CA1 en borrador con
    unidades y más de DIAS_BORRADOR días.
Lo de más de VENTANA_DIAS días no se lista (arrastre histórico); solo se cuenta al pie.

Uso:
  python pulso_pendientes_bodega.py                   # arma el HTML en data/outputs, no envía
  SEND=1 EMAIL_TO=... [EMAIL_CC=...] python pulso_pendientes_bodega.py
El log de GitHub Actions es PÚBLICO: por consola salen solo conteos, nunca clientes ni pedidos.
"""
import base64
import html
import io
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT / "finanzas-unionx" / "backend"))
OUT_DIR = PROJECT_ROOT / "data" / "outputs"

DIAS_OUT_LISTA = 2
DIAS_TRASPASO = 5
DIAS_BORRADOR = 2
DIAS_FF_VENCIDO = 2
VENTANA_DIAS = 45
PREFIJOS_FULL = ("FF", "FBF")

CL = ZoneInfo("America/Santiago")
F_PICK = ["name", "origin", "state", "scheduled_date", "create_date", "date_done", "picking_type_id",
          "picking_type_code", "location_id", "location_dest_id", "partner_id", "x_canal"]
CANAL_FF = {"Meli": "Full Meli", "Walmart": "Full Walmart", "Fala": "Full Falabella",
            "Falabella": "Full Falabella", "Paris": "Paris", "Ripley": "Full Ripley"}


def es_full(origen):
    return str(origen or "").startswith(PREFIJOS_FULL)


def canal_full(origen):
    if str(origen).startswith("FBF"):
        return "Full Falabella"
    m = re.match(r"FF([A-Za-z]+)", str(origen))
    return CANAL_FF.get(m.group(1), m.group(1)) if m else ""


def get_odoo():
    env = PROJECT_ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    from app.core.odoo_client import OdooClient
    cli = OdooClient(
        os.environ.get("ODOO_URL", "https://unionxb2b.odoo.com"),
        os.environ.get("ODOO_DB", "bmya-innovatek-sh-prd-6981800"),
        os.environ.get("OPS_ODOO_USER") or os.environ.get("ANDRES_ODOO_USER", "andres@grupoeter.cl"),
        os.environ.get("OPS_ODOO_PASSWORD") or os.environ.get("ANDRES_ODOO_PASSWORD", ""),
    )
    cli.authenticate()
    return cli


def _dt(v):
    return datetime.strptime(v[:19], "%Y-%m-%d %H:%M:%S") if v else None


def _m2o(v, default=""):
    return v[1] if isinstance(v, (list, tuple)) and len(v) > 1 else default


def _u(x):
    return f"{x:,.0f}".replace(",", ".")


def _e(x):
    return html.escape(str(x if x not in (None, False) else ""))


def recolectar(cli, ahora_utc):
    dias = lambda v: (ahora_utc - _dt(v)).days if v else 0
    limite = (ahora_utc - timedelta(days=VENTANA_DIAS)).strftime("%Y-%m-%d %H:%M:%S")

    abiertos = cli.search_read("stock.picking", [
        ("state", "not in", ["done", "cancel"]),
        ("picking_type_id.warehouse_id.code", "=", "CA1"),
    ], F_PICK)

    # --- 1. salidas B2B ---------------------------------------------------
    def es_b2b(p):
        return (not p.get("x_canal")
                and not es_full(p.get("origin"))
                and not _m2o(p.get("partner_id")).startswith("Cliente ")
                and _m2o(p.get("location_id")).startswith("CA1/Output")
                and p.get("picking_type_code") == "outgoing")

    out_lista = []
    for p in abiertos:
        if not es_b2b(p) or p["state"] != "assigned":
            continue
        d = dias(p["scheduled_date"] or p["create_date"])
        if DIAS_OUT_LISTA < d <= VENTANA_DIAS:
            out_lista.append(dict(p, dias=d))

    # --- 2. traspasos a Full ------------------------------------------------
    ff = cli.search_read("stock.picking", [
        "|", ("origin", "=like", "FF%"), ("origin", "=like", "FBF%"),
        ("create_date", ">=", limite), ("state", "!=", "cancel"),
    ], F_PICK)
    ff_ids = [p["id"] for p in ff if p["state"] == "done"]
    uds = defaultdict(float)
    if ff_ids:
        for m in cli.search_read("stock.move", [("picking_id", "in", ff_ids), ("state", "=", "done")],
                                 ["picking_id", "quantity"]):
            uds[m["picking_id"][0]] += m.get("quantity") or 0
    por_origen = defaultdict(list)
    for p in ff:
        por_origen[p["origin"]].append(p)
    traspasos = []
    for origen, L in por_origen.items():
        pk = [p for p in L if _m2o(p["location_dest_id"]).startswith("CA1/Output") and p["state"] == "done"]
        s2 = [p for p in L if _m2o(p["location_id"]).startswith("CA1/Output")]
        if not pk:
            continue
        pickeado = sum(uds[p["id"]] for p in pk)
        traspasado = sum(uds[p["id"]] for p in s2 if p["state"] == "done")
        pendiente = pickeado - traspasado
        d = dias(max(p["date_done"] for p in pk))
        if pendiente >= 1 and d > DIAS_TRASPASO:
            traspasos.append(dict(
                origen=origen, canal=canal_full(origen),
                picks=[p["name"] for p in pk], pickeado=pickeado, traspasado=traspasado,
                pendiente=pendiente, dias=d))

    # --- 3. picks de Full vencidos y borradores ----------------------------
    ff_vencidos = []
    for p in ff:
        if p["state"] == "done" or not _m2o(p["location_dest_id"]).startswith("CA1/Output"):
            continue
        dv = dias(p["scheduled_date"])
        if dv > DIAS_FF_VENCIDO:
            ff_vencidos.append(dict(p, dias=dv))
    borradores = []
    for p in abiertos:
        dc = dias(p["create_date"])
        if p["state"] == "draft" and not es_full(p.get("origin")) and DIAS_BORRADOR < dc <= VENTANA_DIAS:
            borradores.append(dict(p, dias=dc))

    # unidades de lo que se lista (bloques 1 y 3); borradores sin unidades no se listan
    ids = [p["id"] for p in out_lista + borradores + ff_vencidos]
    uds_ab = defaultdict(float)
    if ids:
        for m in cli.search_read("stock.move", [("picking_id", "in", ids)], ["picking_id", "product_uom_qty"]):
            uds_ab[m["picking_id"][0]] += m.get("product_uom_qty") or 0
    for L in (out_lista, borradores, ff_vencidos):
        for p in L:
            p["uds"] = uds_ab[p["id"]]
    borradores = [p for p in borradores if p["uds"] > 0]

    arrastre = sum(1 for p in abiertos if dias(p["create_date"]) > VENTANA_DIAS)
    return dict(out_lista=sorted(out_lista, key=lambda x: -x["dias"]),
                traspasos=sorted(traspasos, key=lambda x: -x["dias"]),
                borradores=sorted(borradores, key=lambda x: -x["dias"]),
                ff_vencidos=sorted(ff_vencidos, key=lambda x: -x["dias"]),
                arrastre=arrastre)


# ------------------------------------------------------------------ HTML
TD = 'style="padding:4px 10px;border-bottom:1px solid #e3e6ea;vertical-align:top"'
TDR = 'style="padding:4px 10px;border-bottom:1px solid #e3e6ea;vertical-align:top;text-align:right"'
TH = 'style="padding:4px 10px;border-bottom:2px solid #c9ced6;text-align:left;font-weight:600;color:#44505c"'
THR = 'style="padding:4px 10px;border-bottom:2px solid #c9ced6;text-align:right;font-weight:600;color:#44505c"'


def _tabla(cabeza, filas, derecha=()):
    th = "".join(f"<th {THR if i in derecha else TH}>{h}</th>" for i, h in enumerate(cabeza))
    trs = "".join("<tr>" + "".join(f"<td {TDR if i in derecha else TD}>{c}</td>" for i, c in enumerate(f)) + "</tr>"
                  for f in filas)
    return f'<table style="border-collapse:collapse;font-size:13px;margin:4px 0 14px">{th and "<tr>" + th + "</tr>"}{trs}</table>'


ESTADO = {"draft": "Borrador", "waiting": "Esperando otra operación", "confirmed": "Sin stock reservado",
          "assigned": "Listo para pickear"}
TIPO = {"Delivery Orders": "Salida", "Internal Transfers": "Traspaso interno", "Receipts": "Recepción",
        "Returns": "Devolución", "Pick": "Pick"}
DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _sin(texto="Sin pendientes."):
    return f'<p style="margin:2px 0 14px;color:#2e7d32">{texto}</p>'


def render(d, hoy):
    p = []
    p.append("<p>Hola Gerardo:</p>")
    total = sum(len(d[k]) for k in ("out_lista", "traspasos", "borradores", "ff_vencidos"))
    dia = f"{DIAS_SEMANA[hoy.weekday()]} {hoy:%d-%m}"
    if total:
        p.append(f"<p>Estos son los movimientos pendientes en Odoo al {dia}. "
                 "Cada línea es algo que ya pasó en la bodega y falta registrar, o algo que hay que ordenar.</p>")
    else:
        p.append(f"<p>Al {dia} no hay movimientos pendientes en Odoo con estas reglas. Buen trabajo.</p>")

    h = lambda t: f'<p style="margin:16px 0 4px"><b>{t}</b></p>'

    p.append(h("1. Salidas B2B por validar"))
    if d["out_lista"]:
        p.append(f"<p style='margin:2px 0'>Pickeadas y listas en CA1/Output hace más de {DIAS_OUT_LISTA} días. Si ya salieron, falta validar la OUT:</p>")
        p.append(_tabla(["Pedido", "OUT", "Cliente", "Unid.", "Días"],
                        [[_e(x["origin"]), _e(x["name"]), _e(_m2o(x["partner_id"])[:40]), _u(x["uds"]), x["dias"]] for x in d["out_lista"]],
                        derecha=(3, 4)))
    else:
        p.append(_sin())

    p.append(h("2. Traspasos a Full sin registrar"))
    if d["traspasos"]:
        p.append(f"<p style='margin:2px 0'>Pickeado a CA1/Output hace más de {DIAS_TRASPASO} días, sin registrar el traspaso a la bodega Full "
                 f"o la salida al canal. En Odoo siguen en bodega {_u(sum(x['pendiente'] for x in d['traspasos']))} unidades. "
                 "Registra lo que el canal ya recibió. Si el traspaso se hizo por menos unidades, revisa si la diferencia llegó "
                 "o hay que devolverla a stock; si algo no salió o llegó con diferencias, avísame antes de registrarlo:</p>")
        p.append(_tabla(["Envío", "Destino", "Pick", "Pickeado", "Traspasado", "Falta", "Días"],
                        [[_e(x["origen"]), _e(x["canal"]), _e(", ".join(x["picks"])), _u(x["pickeado"]), _u(x["traspasado"]),
                          f"<b>{_u(x['pendiente'])}</b>", x["dias"]] for x in d["traspasos"]],
                        derecha=(3, 4, 5, 6)))
    else:
        p.append(_sin())

    p.append(h("3. Picks en borrador"))
    if d["ff_vencidos"]:
        p.append(f"<p style='margin:2px 0'>Picks de envíos a Full sin hacer, con la fecha programada vencida hace más de {DIAS_FF_VENCIDO} días. "
                 "Si salieron, hay que registrarlos; si se reemplazaron, cancelarlos:</p>")
        p.append(_tabla(["Envío", "Pick", "Estado", "Unid.", "Días"],
                        [[_e(x["origin"]), _e(x["name"]), _e(ESTADO.get(x["state"], x["state"])), _u(x["uds"]), x["dias"]] for x in d["ff_vencidos"]],
                        derecha=(3, 4)))
    if d["borradores"]:
        p.append(f"<p style='margin:2px 0'>Otros movimientos en borrador hace más de {DIAS_BORRADOR} días. Hay que confirmarlos o cancelarlos:</p>")
        p.append(_tabla(["Documento", "Origen", "Tipo", "Cliente", "Unid.", "Días"],
                        [[_e(x["name"]), _e(x["origin"]), _e(TIPO.get(_m2o(x["picking_type_id"]).split(": ")[-1], _m2o(x["picking_type_id"]).split(": ")[-1])),
                          _e(_m2o(x["partner_id"])[:32]),
                          _u(x["uds"]), x["dias"]] for x in d["borradores"]],
                        derecha=(4, 5)))
    if not d["ff_vencidos"] and not d["borradores"]:
        p.append(_sin())

    p.append("<p>Si algo de esta lista ya está resuelto o no corresponde, respóndeme y ajusto la regla.</p>")
    p.append(f'<p style="color:#7a8590;font-size:11px;margin-top:20px">Sale solo cada viernes a las 7:30 desde Odoo. '
             f'No se listan movimientos de más de {VENTANA_DIAS} días ({_u(d["arrastre"])} abiertos en CA1, arrastre histórico), '
             'borradores sin unidades ni pedidos que esperan stock o pago.</p>')
    cuerpo = "\n".join(p)
    return (f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1f2a33;line-height:1.45;max-width:820px">'
            f"{cuerpo}</div>")


# ------------------------------------------------------------------ envío
def enviar(html_body, asunto):
    from email.mime.text import MIMEText
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    to = [e.strip() for e in os.environ.get("EMAIL_TO", "").split(",") if e.strip()]
    cc = [e.strip() for e in os.environ.get("EMAIL_CC", "").split(",") if e.strip()]
    if not to:
        raise SystemExit("SEND=1 sin EMAIL_TO: no se envía.")
    cj = os.environ.get("GMAIL_TOKEN_JSON", "")
    if not cj:
        tp = PROJECT_ROOT / "agente-comex" / "config" / "token.json"
        cj = tp.read_text() if tp.exists() else ""
    cd = json.loads(cj)
    creds = Credentials.from_authorized_user_info(cd, cd.get("scopes"))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    svc = build("gmail", "v1", credentials=creds)
    m = MIMEText(html_body, "html", "utf-8")
    m["to"] = ",".join(to)
    if cc:
        m["cc"] = ",".join(cc)
    m["subject"] = asunto
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    r = svc.users().messages().send(userId="me", body={"raw": raw}).execute()
    print(f"Enviado: {r.get('id')} ({len(to)} para, {len(cc)} cc)", flush=True)


def main():
    ahora_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    hoy = datetime.now(CL).date()
    cli = get_odoo()
    d = recolectar(cli, ahora_utc)
    html_body = render(d, hoy)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"pendientes_bodega_{hoy:%Y-%m-%d}.html"
    out.write_text(html_body, encoding="utf-8")
    n = {k: len(d[k]) for k in ("out_lista", "traspasos", "borradores", "ff_vencidos")}
    print(f"Pendientes bodega {hoy}: salidas B2B listas {n['out_lista']} · "
          f"traspasos Full {n['traspasos']} · picks Full vencidos {n['ff_vencidos']} · borradores {n['borradores']} · "
          f"arrastre >{VENTANA_DIAS} d {d['arrastre']}", flush=True)
    total = sum(n.values())
    asunto = (f"Pendientes en Odoo de bodega — {DIAS_SEMANA[hoy.weekday()]} {hoy:%d-%m}"
              + (f" ({total})" if total else " (sin pendientes)"))
    if os.environ.get("SEND") == "1":
        enviar(html_body, asunto)
    else:
        print(f"Sin envío (SEND!=1). HTML: {out.name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
