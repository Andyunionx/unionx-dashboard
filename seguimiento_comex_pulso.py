"""Pulso Seguimiento COMEX (orden 1202 a Topwill). Corre igual en GitHub Actions o en local.

Cada corrida:
  1. Lee los correos nuevos de Steven (Gmail). Si trae el archivo «1202 order», copia sus notas NUEVAS a la
     columna «Nota Steven» del Google Sheet (solo esa columna; nunca toca pagos, precios ni comentarios nuestros).
  2. Lee el Sheet, lo compara con la foto anterior y arma un pulso CORTO: qué pagar, qué responder, qué llegó de Steven.
  3. Envía el pulso y guarda el estado (foto + correos procesados) en un JSON de la carpeta de Drive: no depende de un PC.

Fuente de verdad: el Sheet. No cruza con bancos ni Odoo. Pagado = «Pagado USD» >= «Depósito USD».
En producción = algún pago (aunque sea parcial) o «Sí» en «En producción sin pago ✍» (no es lo mismo que pagado).
Credenciales: DRIVE_OAUTH_TOKEN_JSON y GMAIL_TOKEN_JSON (CI) o los archivos locales del proyecto.
Config por entorno: SEG_COMEX_SHEET_ID, SEG_COMEX_FOLDER_ID, SEG_COMEX_TO (equipo, separado por comas; la cuenta de Gmail va siempre).
Uso: --seco (no escribe ni envía; imprime) · --forzar (envía aunque ya salió hoy) · --inicial (primera puesta al día)
"""
import base64, datetime as dt, html, io, json, os, re, sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

AQUI = Path(__file__).resolve().parent
RAICES = [AQUI, Path(r"g:\Mi unidad\TRABAJO\RESPALDO\OPERACIONES\UNION X - IA")]
SECO, FORZAR, INICIAL = "--seco" in sys.argv, "--forzar" in sys.argv, "--inicial" in sys.argv
PROVEEDOR = os.environ.get("SEG_COMEX_PROVEEDOR", "").strip()   # correo del proveedor: variable de entorno o config.json
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ESTADO = "estado_agente_seguimiento.json"
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
HDR = {"N°": "no", "Modelo Topwill": "model", "SKU": "sku", "Descripción": "desc", "Prioridad": "prioridad", "Cantidad": "qty",
       "Precio Felipe USD": "precio", "Depósito USD": "deposito", "Pagado USD ✍": "pagado", "Fecha último pago ✍": "pago_real",
       "Making time (días)": "making", "Pago límite": "f_pago", "Grupo plan": "grupo", "Fecha plan": "f_plan", "Listo estimado": "listo",
       "Holgura (días)": "holgura", "Nota Steven": "note", "Comentario UnionX": "comments", "Alerta": "alerta",
       "Monto USD": "monto", "En producción sin pago ✍": "prod_sin_pago"}


def hoy_chile():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Santiago")).date()
    except Exception:
        return (dt.datetime.utcnow() - dt.timedelta(hours=3)).date()


HOY = hoy_chile()


def _token(env, relativo):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    raw = os.environ.get(env, "").strip()
    if raw:
        d = json.loads(raw)
    else:
        f = next((r / relativo for r in RAICES if (r / relativo).exists()), None)
        if not f:
            raise SystemExit(f"Falta {env} o el archivo {relativo}")
        d = json.loads(f.read_text(encoding="utf-8"))
    c = Credentials(token=d.get("token"), refresh_token=d.get("refresh_token"), token_uri=d.get("token_uri", "https://oauth2.googleapis.com/token"),
                    client_id=d.get("client_id"), client_secret=d.get("client_secret"), scopes=d.get("scopes"))
    if not c.valid:
        c.refresh(Request())
    return c


def servicios():
    from googleapiclient.discovery import build
    cd = _token("DRIVE_OAUTH_TOKEN_JSON", "drive_oauth_token.json")
    cg = _token("GMAIL_TOKEN_JSON", "agente-comex/config/token.json")
    return (build("drive", "v3", credentials=cd, cache_discovery=False), build("sheets", "v4", credentials=cd, cache_discovery=False).spreadsheets(),
            build("gmail", "v1", credentials=cg, cache_discovery=False))


def config():
    f = AQUI / "config.json"
    c = json.loads(f.read_text()) if f.exists() else {}
    global PROVEEDOR
    PROVEEDOR = PROVEEDOR or c.get("proveedor", "")
    if not PROVEEDOR:
        raise SystemExit("Falta SEG_COMEX_PROVEEDOR (o «proveedor» en config.json)")
    return os.environ.get("SEG_COMEX_SHEET_ID") or c["sheet_id"], os.environ.get("SEG_COMEX_FOLDER_ID") or c["folder_id"]


# ───────────── utilidades ─────────────
def num(x):
    try:
        return float(x)
    except Exception:
        return 0.0


def fecha(x):
    if isinstance(x, dt.datetime):
        return x.date()
    if isinstance(x, dt.date):
        return x
    try:
        return dt.date.fromisoformat(str(x)[:10])
    except Exception:
        return None


def usd(x):
    return f"USD {x:,.0f}".replace(",", ".")


def dm(d):
    d = fecha(d)
    return f"{d.day}-{MESES[d.month - 1]}" if d else "s/f"


def limpio(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def sin_prefijo(s):
    return re.sub(r"^\(\d{1,2}-[a-zé]{3}\)\s*", "", limpio(s))


def pagado(r):
    return num(r.get("deposito")) > 0 and num(r.get("pagado")) >= num(r.get("deposito")) - 0.5


def saldo(r):
    return max(num(r.get("deposito")) - num(r.get("pagado")), 0.0)


def monto(r):
    return num(r.get("monto")) or num(r.get("qty")) * num(r.get("precio"))


def en_produccion(r):
    """Tiene algún pago (aunque sea parcial) o la planilla lo marca «En producción sin pago ✍»."""
    return num(r.get("pagado")) > 0 or limpio(r.get("prod_sin_pago")).lower() not in ("", "no", "0", "false", "falso")


def fpago(r):
    return fecha(r.get("f_plan")) or fecha(r.get("f_pago"))


def nombre(r):
    return f"{r['sku']} ({limpio(r.get('desc'))[:38]})"


# ───────────── estado en Drive ─────────────
def estado_leer(drive, folder):
    r = drive.files().list(q=f"name='{ESTADO}' and '{folder}' in parents and trashed=false", fields="files(id)").execute(num_retries=5).get("files", [])
    if not r:
        return None, {"foto": None, "correos": [], "notas_steven": {}, "ultimo_pulso": None}
    data = drive.files().get_media(fileId=r[0]["id"]).execute(num_retries=5)
    return r[0]["id"], json.loads(data.decode("utf-8"))


def estado_guardar(drive, folder, fid, est):
    from googleapiclient.http import MediaIoBaseUpload
    media = MediaIoBaseUpload(io.BytesIO(json.dumps(est, ensure_ascii=False, default=str).encode("utf-8")), mimetype="application/json")
    if fid:
        drive.files().update(fileId=fid, media_body=media).execute(num_retries=5)
    else:
        drive.files().create(body={"name": ESTADO, "parents": [folder]}, media_body=media, fields="id").execute(num_retries=5)


# ───────────── Sheet ─────────────
def leer_sheet(drive, sid):
    import openpyxl, warnings
    warnings.filterwarnings("ignore")
    data = drive.files().export_media(fileId=sid, mimeType=XLSX).execute(num_retries=5)
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    ws = wb["Order 1202"]
    col = {}
    for c in range(1, ws.max_column + 1):
        h = limpio(ws.cell(2, c).value)
        if h in HDR:
            col[HDR[h]] = c
    falta = [k for k in ("sku", "deposito", "pagado", "note") if k not in col]
    if falta:
        raise SystemExit(f"Encabezados no encontrados en «Order 1202» (fila 2): {falta}. ¿Se renombró una columna?")
    filas = {}
    for r in range(3, ws.max_row + 1):
        sku = ws.cell(r, col["sku"]).value
        if not sku or limpio(sku).upper() == "TOTAL":
            continue
        d = {}
        for k, c in col.items():
            v = ws.cell(r, c).value
            if isinstance(v, (dt.datetime, dt.date)):
                v = v.strftime("%Y-%m-%d")
            elif isinstance(v, float) and v.is_integer():
                v = int(v)
            elif isinstance(v, str) and v.strip() in ("", "-"):
                v = None
            d[k] = v
        d["fila"] = r
        d["sku"] = limpio(sku)
        filas[d["sku"]] = d
    caja = {}
    if "Supuestos" in wb.sheetnames:
        su = wb["Supuestos"]
        en = False
        for r in range(1, su.max_row + 1):
            a, b = su.cell(r, 1).value, su.cell(r, 2).value
            if isinstance(a, str) and "caja comprometida" in a.lower():
                en = True
                continue
            if en and fecha(a) and num(b):
                caja[fecha(a)] = num(b)
    from openpyxl.utils import get_column_letter
    return filas, get_column_letter(col["note"]), caja


# ───────────── correo de Steven ─────────────
def _partes(p):
    yield p
    for q in p.get("parts", []) or []:
        yield from _partes(q)


def correos_nuevos(gmail, vistos):
    desde = (HOY - dt.timedelta(days=6)).strftime("%Y/%m/%d")
    ids = [m["id"] for m in gmail.users().messages().list(userId="me", q=f"from:{PROVEEDOR} after:{desde}", maxResults=50).execute(num_retries=5).get("messages", [])]
    out = []
    for mid in reversed(ids):
        if mid in vistos:
            continue
        f = gmail.users().messages().get(userId="me", id=mid, format="full").execute(num_retries=5)
        h = {x["name"]: x["value"] for x in f["payload"]["headers"]}
        txt = ""
        for p in _partes(f["payload"]):
            if p.get("mimeType") == "text/plain" and p["body"].get("data"):
                txt = base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", "ignore")
                break
        txt = re.split(r"-{3,} ?(?:Replied Message|回复的原邮件)|\nEl .{5,90}escribió:|\nOn .{5,90}wrote:", txt)[0]
        lineas = [limpio(l) for l in txt.splitlines() if limpio(l) and not re.match(r"^(hi|hello|dear|br|best regards|thanks|steven)\b[\s,，.!]*\w{0,12}[\s,，.!]*$", limpio(l), re.I)]
        adj = [(a.get("filename"), a["body"].get("attachmentId")) for a in _partes(f["payload"]) if a.get("filename") and a["body"].get("attachmentId")]
        out.append({"id": mid, "ts": int(f["internalDate"]) // 1000, "asunto": limpio(h.get("Subject")), "para": limpio(h.get("To")),
                    "texto": lineas, "adjuntos": [a for a in adj if re.search(r"\.(xlsx?|pdf)$", a[0], re.I)]})
    return out


def notas_archivo_1202(gmail, correo):
    """Notas, pagado y preguntas (celdas amarillas) del archivo «1202 order» de Steven. Devuelve None si el correo no lo trae."""
    adj = next((a for a in correo["adjuntos"] if re.search(r"1202\s*order", a[0], re.I) and a[0].lower().endswith(".xls")), None)
    if not adj:
        return None
    import xlrd
    d = gmail.users().messages().attachments().get(userId="me", messageId=correo["id"], id=adj[1]).execute(num_retries=5)
    b = xlrd.open_workbook(file_contents=base64.urlsafe_b64decode(d["data"]), formatting_info=True)
    sh = hr = None
    for s in sorted(b.sheets(), key=lambda s: "steven" not in s.name.lower()):   # primero la hoja «Check Steven»
        for r in range(min(s.nrows, 6)):
            enc = [limpio(x) for x in s.row_values(r)]
            if "SKU" in enc and "Note" in enc and "DESCRIPTON" in enc:
                sh, hr = s, r
                break
        if sh:
            break
    if sh is None:
        print("aviso: el archivo", adj[0], "no trae una hoja con SKU y Note; se omite")
        return None
    H = [limpio(x) for x in sh.row_values(hr)]
    cs, cn, cd = H.index("SKU"), H.index("Note"), H.index("DESCRIPTON")
    cp = H.index("Steven Paid") + 1 if "Steven Paid" in H else None
    out = {}
    for r in range(hr + 1, sh.nrows):
        sku = sh.cell_value(r, cs)
        sku = str(int(sku)) if isinstance(sku, float) else limpio(sku)
        if not sku:
            continue
        am = b.colour_map.get(b.xf_list[sh.cell_xf_index(r, cn)].background.pattern_colour_index) == (255, 255, 0)
        x = {"nota": limpio(sh.cell_value(r, cn)), "pagado": num(sh.cell_value(r, cp)) if cp else 0.0, "pregunta": bool(am), "desc": limpio(sh.cell_value(r, cd))[:38]}
        if sku in out and not x["nota"]:
            x["nota"] = out[sku]["nota"]
        out[sku] = x
    return out


# ───────────── pulso ─────────────
AZUL, ROJO, AMBAR, VERDE, GRIS, FONDO, BORDE = "#1F3A5F", "#B42318", "#B54708", "#067647", "#667085", "#F5F7FA", "#E4E7EC"
F_ROJO, F_AMBAR, F_VERDE, F_AZUL, F_AMAR = "#FEF3F2", "#FFFAEB", "#ECFDF3", "#EFF4FB", "#FFF9DB"
E = html.escape


def producto(r, n=58):
    """Nombre del producto (la descripción de la planilla); el SKU solo si no hay nombre."""
    d = limpio(r.get("desc"))
    return (d[:n].rstrip() + ("…" if len(d) > n else "")) if d else str(r.get("sku") or "")


def h_prod(r):
    sku = f"<br><span style='color:{GRIS};font-size:11px'>{E(str(r['sku']))}</span>" if limpio(r.get("desc")) and r.get("sku") else ""
    return f"<span style='color:#101828'>{E(producto(r))}</span>{sku}"


def h_seccion(titulo, color=AZUL):
    return (f"<tr><td style='padding:22px 24px 8px'><div style='font-size:13px;font-weight:bold;letter-spacing:.6px;text-transform:uppercase;color:{color};"
            f"border-bottom:2px solid {color};padding-bottom:5px'>{E(titulo)}</div></td></tr>")


def h_fila(cuerpo):
    return f"<tr><td style='padding:6px 24px'>{cuerpo}</td></tr>"


def h_tarjeta(valor, etiqueta, color, fondo):
    return (f"<td width='25%' valign='top' style='padding:4px'><div style='background:{fondo};border:1px solid {BORDE};border-top:4px solid {color};border-radius:6px;padding:10px 8px;text-align:center'>"
            f"<div style='font-size:19px;font-weight:bold;color:{color};white-space:nowrap'>{E(valor)}</div><div style='font-size:11px;color:{GRIS};margin-top:3px'>{E(etiqueta)}</div></div></td>")


def h_tabla(titulo, color, fondo, encabezados, filas, pie=""):
    th = "".join(f"<th align='{'right' if i == len(encabezados) - 1 else 'left'}' style='padding:6px 10px;font-size:11px;color:{GRIS};font-weight:normal;border-bottom:1px solid {BORDE}'>{E(h)}</th>" for i, h in enumerate(encabezados))
    tr = ""
    for f in filas:
        tr += "<tr>" + "".join(f"<td align='{'right' if i == len(f) - 1 else 'left'}' valign='top' style='padding:7px 10px;font-size:13px;border-bottom:1px solid {BORDE};{'white-space:nowrap;font-weight:bold;' if i == len(f) - 1 else ''}'>{c}</td>" for i, c in enumerate(f)) + "</tr>"
    if pie:
        tr += f"<tr><td colspan='{len(encabezados)}' style='padding:7px 10px;font-size:12px;color:{GRIS}'>{E(pie)}</td></tr>"
    return (f"<table width='100%' cellpadding='0' cellspacing='0' style='border:1px solid {BORDE};border-left:5px solid {color};border-radius:6px;border-collapse:separate;background:#fff'>"
            f"<tr><td colspan='{len(encabezados)}' style='background:{fondo};padding:8px 10px;font-size:13px;font-weight:bold;color:{color}'>{titulo}</td></tr><tr>{th}</tr>{tr}</table>")


def h_caja(cuerpo, color, fondo):
    return f"<div style='background:{fondo};border:1px solid {BORDE};border-left:5px solid {color};border-radius:6px;padding:9px 12px;font-size:13px;line-height:1.45'>{cuerpo}</div>"


def h_vinetas(items):
    return h_fila("<ul style='margin:0;padding-left:20px;font-size:13px;line-height:1.5'>" + "".join(f"<li>{E(m)}</li>" for m in items) + "</ul>")


def armar(cur, prev, caja, correos, notas_nuevas, fuera_planilla, steven, url):
    lunes = HOY.weekday() == 0
    activos = [r for r in cur.values() if num(r.get("qty")) > 0]
    consulta = [r for r in activos if "EN CONSULTA PM" in str(r.get("alerta") or "")]
    pend = [r for r in activos if not pagado(r) and r not in consulta]
    atras = sorted([r for r in pend if fpago(r) and fpago(r) < HOY], key=lambda r: -saldo(r))
    limite = HOY + dt.timedelta(days=2)
    pronto = sorted([r for r in pend if fpago(r) and HOY <= fpago(r) <= limite], key=lambda r: -saldo(r))
    semana = [r for r in pend if fpago(r) and HOY <= fpago(r) <= HOY + dt.timedelta(days=7)]
    parc = sorted([r for r in activos if not pagado(r) and num(r.get("pagado")) > 0], key=lambda r: -saldo(r))
    tot = sum(num(r.get("deposito")) for r in activos)
    pag = sum(min(num(r.get("pagado")), num(r.get("deposito"))) for r in activos)
    pct = pag / tot if tot else 0
    completas = sum(1 for r in activos if pagado(r))
    prod = [r for r in activos if en_produccion(r)]
    tot_m = sum(monto(r) for r in activos)
    pct_prod = sum(monto(r) for r in prod) / tot_m if tot_m else 0
    preguntas = [r for r in activos if steven and steven.get(r["sku"], {}).get("pregunta") and not limpio(r.get("comments"))]
    sin_modelo = [r for r in activos if not r.get("model") and not pagado(r)]
    N = 6
    H, P = [], []          # filas HTML · párrafos de texto plano

    def mas(rs):
        return f"… y {len(rs) - N} más por {usd(sum(saldo(r) for r in rs[N:]))} (ver planilla)" if len(rs) > N else ""

    def t_lista(titulo, rs, f):
        P.append(titulo + "\n" + "\n".join("- " + f(r) for r in rs[:N]) + (("\n- " + mas(rs)) if len(rs) > N else ""))

    # ── encabezado y tarjetas ──
    H.append(f"<tr><td style='background:{AZUL};padding:18px 24px;border-radius:8px 8px 0 0'><div style='color:#fff;font-size:20px;font-weight:bold'>Seguimiento COMEX · Orden 1202</div>"
             f"<div style='color:#C9D6E8;font-size:13px;margin-top:3px'>Pulso del {DIAS[HOY.weekday()]} {HOY.day}-{MESES[HOY.month - 1]} · compras a Topwill (Steven)</div></td></tr>")
    H.append("<tr><td style='padding:14px 20px 0'><table width='100%' cellpadding='0' cellspacing='0'><tr>"
             + h_tarjeta(usd(sum(saldo(r) for r in pronto)), f"a pagar hasta el {dm(limite)}", AMBAR, F_AMBAR)
             + h_tarjeta(usd(sum(saldo(r) for r in atras)), f"atrasado · {len(atras)} productos", ROJO, F_ROJO)
             + h_tarjeta(f"{pct_prod:.0%}", f"en producción · {len(prod)} de {len(activos)}", VERDE, F_VERDE)
             + h_tarjeta(str(len(notas_nuevas)), "notas nuevas de Steven", AZUL, F_AZUL) + "</tr></table></td></tr>")

    # ── 1) para hoy ──
    if pronto or atras or parc or preguntas or fuera_planilla or sin_modelo:
        H.append(h_seccion("Para hoy"))
    if pronto:
        tit = f"Pagar hasta el {dm(limite)} · {usd(sum(saldo(r) for r in pronto))} en {len(pronto)} productos"
        H.append(h_fila(h_tabla(E(tit), AMBAR, F_AMBAR, ["Producto", "Vence", "Falta pagar"], [[h_prod(r), dm(fpago(r)), usd(saldo(r))] for r in pronto[:N]], mas(pronto))))
        t_lista(tit, pronto, lambda r: f"{producto(r)}: {usd(saldo(r))}, vence {dm(fpago(r))}")
    if atras:
        tit = f"Atrasados · {usd(sum(saldo(r) for r in atras))} en {len(atras)} productos"
        H.append(h_fila(h_tabla(E(tit), ROJO, F_ROJO, ["Producto", "Venció", "Falta pagar"], [[h_prod(r), f"{dm(fpago(r))} · {(HOY - fpago(r)).days} d", usd(saldo(r))] for r in atras[:N]], mas(atras))))
        t_lista(tit, atras, lambda r: f"{producto(r)}: {usd(saldo(r))}, venció {dm(fpago(r))}")
    if parc:
        tit = f"Depósitos parciales por completar · faltan {usd(sum(saldo(r) for r in parc))} en {len(parc)} productos"
        H.append(h_fila(h_tabla(E(tit), AZUL, F_AZUL, ["Producto", "Pagado", "Falta pagar"], [[h_prod(r), usd(num(r.get("pagado"))), usd(saldo(r))] for r in parc[:N]], mas(parc))))
        t_lista(tit, parc, lambda r: f"{producto(r)}: pagado {usd(num(r.get('pagado')))}, falta {usd(saldo(r))}")
    if preguntas:
        tit = f"Notas de Steven sin respuesta nuestra · {len(preguntas)} productos"
        cuerpo = "".join(f"<div style='margin:6px 0'><b>{E(producto(r))}</b><br><span style='color:#475467'>«{E(sin_prefijo(r.get('note'))[:170])}»</span></div>" for r in preguntas[:N])
        if len(preguntas) > N:
            cuerpo += f"<div style='color:{GRIS};font-size:12px'>… y {len(preguntas) - N} más (columna «Nota Steven»)</div>"
        H.append(h_fila(h_caja(f"<div style='font-weight:bold;color:{AMBAR};margin-bottom:4px'>{E(tit)}</div>{cuerpo}", "#EAB308", F_AMAR)))
        P.append(tit + "\n" + "\n".join(f"- {producto(r)}: «{sin_prefijo(r.get('note'))[:170]}»" for r in preguntas[:N]))
    otros = []
    if fuera_planilla:
        otros.append("Steven tiene productos que no están en la planilla: " + "; ".join((v["desc"] or k) + (f" («{v['nota'][:90]}»)" if v["nota"] else "") for k, v in list(fuera_planilla.items())[:4]) + ".")
    if sin_modelo:
        otros.append(f"Sin modelo Topwill (Steven no puede comprarlos sin foto o modelo): {'; '.join(producto(r, 40) for r in sin_modelo[:N])}" + (f"; y {len(sin_modelo) - N} más." if len(sin_modelo) > N else "."))
    for o in otros:
        H.append(h_fila(h_caja(E(o), GRIS, FONDO)))
        P.append(o)

    # ── 2) lo nuevo de Steven ──
    if correos or notas_nuevas:
        H.append(h_seccion("Nuevo de Steven"))
    for c in correos:
        f = dm(dt.datetime.utcfromtimestamp(c["ts"] - 3 * 3600))
        cuerpo = " ".join(c["texto"])[:300]
        chips = "".join(f"<span style='display:inline-block;background:#fff;border:1px solid {BORDE};border-radius:10px;padding:1px 8px;margin:4px 4px 0 0;font-size:11px;color:#344054'>Adjunto: {E(a[0])}</span>" for a in c["adjuntos"])
        H.append(h_fila(h_caja(f"<div style='font-size:11px;color:{GRIS}'>{f}</div><b>{E(c['asunto'])}</b><br><span style='color:#475467'>{E(cuerpo)}</span>" + (f"<div>{chips}</div>" if chips else ""), AZUL, F_AZUL)))
        P.append(f"Correo de Steven {f} «{c['asunto']}»: {cuerpo}" + (f" [adjuntos: {', '.join(a[0] for a in c['adjuntos'])}]" if c["adjuntos"] else ""))
    if notas_nuevas:
        items = list(notas_nuevas.items())
        tit = f"{len(items)} notas nuevas de Steven, ya copiadas a la planilla"
        nom = lambda k: producto(cur.get(k) or {"sku": k})
        H.append(h_fila(h_tabla(E(tit), AZUL, F_AZUL, ["Producto", "Qué dice Steven"],
                                [[f"<span style='color:#101828'>{E(nom(k))}</span>", f"<div style='font-weight:normal;white-space:normal;text-align:left;color:#475467'>{E(v[:150])}</div>"] for k, v in items[:8]],
                                f"… y {len(items) - 8} más (columna «Nota Steven»)" if len(items) > 8 else "")))
        P.append(tit + "\n" + "\n".join(f"- {nom(k)}: «{v[:150]}»" for k, v in items[:8]))

    # ── 3) movimiento en la planilla desde el último pulso ──
    mov = []
    if prev:
        nom = lambda k: producto(cur.get(k) or prev.get(k) or {"sku": k}, 40)
        varios = lambda ks: "; ".join(nom(k) for k in ks[:5]) + ("; …" if len(ks) > 5 else "") + "."
        pagos = sorted([(k, num(r.get("pagado")) - num(prev[k].get("pagado"))) for k, r in cur.items() if k in prev and num(r.get("pagado")) > num(prev[k].get("pagado")) + 0.5], key=lambda x: -x[1])
        if pagos:
            mov.append(f"Pagos anotados: {usd(sum(p for _, p in pagos))} en {len(pagos)} productos (" + "; ".join(f"{nom(k)} {usd(p)}" for k, p in pagos[:4]) + ("; …" if len(pagos) > 4 else "") + ").")
        nuevas = [k for k in cur if k not in prev]
        fuera = [k for k in prev if k not in cur]
        cant = [k for k, r in cur.items() if k in prev and (num(r.get("qty")) != num(prev[k].get("qty")) or num(r.get("precio")) != num(prev[k].get("precio")))]
        com = [k for k, r in cur.items() if k in prev and limpio(r.get("comments")) != limpio(prev[k].get("comments"))]
        if nuevas:
            mov.append("Entran a la orden: " + varios(nuevas))
        if fuera:
            mov.append("Salen de la orden: " + varios(fuera))
        if cant:
            mov.append(f"Cambió cantidad o precio en {len(cant)} productos: " + varios(cant))
        if com:
            mov.append(f"Comentarios nuestros nuevos o editados en {len(com)} productos: " + varios(com))
    if mov:
        H.append(h_seccion("Movimiento en la planilla desde el último pulso"))
        H.append(h_vinetas(mov))
        P.append("Movimiento en la planilla desde el último pulso\n" + "\n".join("- " + m for m in mov))

    # ── 4) lunes: una mirada a los plazos ──
    if lunes:
        tarde = sorted([r for r in activos if r not in consulta and isinstance(r.get("holgura"), (int, float)) and r["holgura"] < 0], key=lambda r: r["holgura"])
        sem = []
        if semana:
            cj = sum(v for k, v in caja.items() if HOY <= k <= HOY + dt.timedelta(days=7))
            sem.append(f"Vence en 7 días: {usd(sum(saldo(r) for r in semana))} en {len(semana)} productos" + (f"; caja comprometida a Steven {usd(cj)}." if cj else "."))
        if tarde:
            sem.append(f"Quedan listos después de la fecha límite de embarque: {len(tarde)} productos. Los más tardíos: " + "; ".join(f"{producto(r, 40)} ({dm(r.get('listo'))})" for r in tarde[:4]) + ".")
        if consulta:
            sem.append(f"En consulta de los PM con fábrica: {len(consulta)} productos ({usd(sum(saldo(r) for r in consulta))}).")
        if sem:
            H.append(h_seccion("Semana"))
            H.append(h_vinetas(sem))
            P.append("Semana\n" + "\n".join("- " + m for m in sem))

    # ── avance y botón ──
    estado_prod = f"En producción: {len(prod)} de {len(activos)} productos, {pct_prod:.0%} del monto del pedido (algún pago o marcado «en producción sin pago»)."
    estado = f"Depósitos pagados: {usd(pag)} de {usd(tot)} ({pct:.0%}); {completas} de {len(activos)} productos con depósito completo."

    def barra(texto, p, color):
        ancho = max(2, min(100, round(p * 100)))
        return (f"<div style='font-size:13px;margin-bottom:6px'>{E(texto)}</div><table width='100%' cellpadding='0' cellspacing='0' style='background:{BORDE};border-radius:6px'><tr>"
                f"<td width='{ancho}%' style='background:{color};height:12px;border-radius:6px;font-size:1px'>&nbsp;</td><td style='font-size:1px'>&nbsp;</td></tr></table>")
    H.append(h_seccion("Avance"))
    H.append(h_fila(barra(estado_prod, pct_prod, VERDE)))
    H.append(h_fila(barra(estado, pct, AZUL)))
    H.append(f"<tr><td align='center' style='padding:20px 24px 24px'><a href='{url}' style='background:{AZUL};color:#fff;text-decoration:none;font-size:14px;font-weight:bold;padding:10px 26px;border-radius:6px;display:inline-block'>Abrir la planilla</a></td></tr>")
    asunto = f"Seguimiento COMEX · {DIAS[HOY.weekday()]} {HOY.day}-{MESES[HOY.month - 1]} · " + (
        f"pagar {usd(sum(saldo(r) for r in pronto))}" if pronto else (f"{len(atras)} atrasados" if atras else "sin vencimientos")) + (
        f" · {len(notas_nuevas)} notas de Steven" if notas_nuevas else "")
    cuerpo_html = (f"<table width='100%' cellpadding='0' cellspacing='0' style='background:{FONDO}'><tr><td align='center' style='padding:16px 8px'>"
                   f"<table width='680' cellpadding='0' cellspacing='0' style='max-width:680px;width:100%;background:#fff;border:1px solid {BORDE};border-radius:8px;font-family:Arial,Helvetica,sans-serif;color:#344054'>"
                   + "".join(H) + "</table></td></tr></table>")
    return asunto, cuerpo_html, "\n\n".join(P + [estado_prod + "\n" + estado, url])


def enviar(gmail, asunto, cuerpo_html, plano):
    yo = gmail.users().getProfile(userId="me").execute(num_retries=5)["emailAddress"]
    otros = [x.strip() for x in os.environ.get("SEG_COMEX_TO", "").split(",") if x.strip() and x.strip().lower() != yo.lower()]
    para = ", ".join([yo] + otros)          # siempre llega a la cuenta dueña; SEG_COMEX_TO agrega al equipo
    try:
        firma = gmail.users().settings().sendAs().get(userId="me", sendAsEmail=yo).execute().get("signature", "")
    except Exception:
        firma = ""
    m = MIMEMultipart("alternative")
    m.attach(MIMEText(plano, "plain", "utf-8"))
    m.attach(MIMEText(f"{cuerpo_html}<div style='font-family:Arial,sans-serif;font-size:13px;margin-top:10px'>{firma}</div>", "html", "utf-8"))
    m["To"], m["Subject"] = para, asunto
    r = gmail.users().messages().send(userId="me", body={"raw": base64.urlsafe_b64encode(m.as_bytes()).decode()}).execute(num_retries=3)
    print("ENVIADO", r["id"], "a", 1 + len(otros), "destinatario(s)")


def main():
    drive, sheets, gmail = servicios()
    sid, folder = config()
    url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
    fid, est = estado_leer(drive, folder)
    if est.get("ultimo_pulso") == HOY.isoformat() and not (FORZAR or SECO):
        print("El pulso de hoy ya salió; no se repite (usar --forzar).")
        return
    # 1) correos de Steven y notas
    correos = correos_nuevos(gmail, set(est.get("correos", [])))
    cur, col_nota, caja = leer_sheet(drive, sid)
    steven, notas_nuevas, fuera_planilla, escrituras = None, {}, {}, []
    previas = est.get("notas_steven") or {}
    for c in correos:
        a = notas_archivo_1202(gmail, c)
        if a is None:
            continue
        steven = a
        etiqueta = dm(dt.datetime.utcfromtimestamp(c["ts"] - 3 * 3600))
        for sku, x in a.items():
            nota = x["nota"]
            if not nota or nota == limpio(previas.get(sku)):
                continue          # sin nota, o la misma del archivo anterior de Steven
            r = cur.get(sku)
            if r is None:
                if nota:
                    fuera_planilla[sku] = x
                continue
            if nota == sin_prefijo(r.get("note")):
                continue          # ya está en la planilla
            if INICIAL and not limpio(r.get("note")) and limpio(r.get("comments")):
                continue          # puesta al día: Andrés ya la respondió y limpió la nota
            texto = f"({etiqueta}) {nota}"
            escrituras.append({"range": f"'Order 1202'!{col_nota}{r['fila']}", "values": [[texto]]})
            notas_nuevas[sku] = nota
            r["note"] = texto
        previas = {k: v["nota"] for k, v in a.items()}
    if steven is None and est.get("steven_preguntas"):
        steven = {k: {"pregunta": True} for k in est["steven_preguntas"]}
    # 2) pulso
    asunto, cuerpo_html, plano = armar(cur, est.get("foto"), caja, correos, notas_nuevas, fuera_planilla, steven, url)
    if SECO:
        print("ASUNTO:", asunto, "\n")
        print(plano)
        if os.environ.get("SEG_COMEX_HTML_OUT"):
            Path(os.environ["SEG_COMEX_HTML_OUT"]).write_text(cuerpo_html, encoding="utf-8")
        print(f"\n[seco] escrituras pendientes en «Nota Steven»: {len(escrituras)}; correos nuevos: {len(correos)}")
        return
    if escrituras:
        sheets.values().batchUpdate(spreadsheetId=sid, body={"valueInputOption": "RAW", "data": escrituras}).execute(num_retries=5)
        print("notas escritas en la planilla:", len(escrituras))
    enviar(gmail, asunto, cuerpo_html, plano)
    est.update({"foto": cur, "correos": (est.get("correos", []) + [c["id"] for c in correos])[-300:], "notas_steven": previas,
                "steven_preguntas": [k for k, v in (steven or {}).items() if v.get("pregunta")], "ultimo_pulso": HOY.isoformat()})
    estado_guardar(drive, folder, fid, est)
    print("estado guardado en Drive")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
