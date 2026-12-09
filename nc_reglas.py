# -*- coding: utf-8 -*-
"""Reglas de emisión de NC por devolución — fuente única para el agente y el pulso.

Las usan `agente_tickets_nc.py` (emite) y `pulso_nc_semanal.py` (informa), para que
los dos midan exactamente lo mismo.

Reglas (Max, correo 17-sep-2026, confirmadas 22-sep; complemento de Andrés 05-oct):
  1. Solo tickets con Motivo «Devolución». Los de canales manuales quedan con motivo
     «Cambio» mientras Max no los confirma; al confirmarse pasan a «Devolución» y
     quedan disponibles para emitir la NC.
  2. Resolución vacía → ticket creado automáticamente que nadie revisó → fuera.
  3. Se emiten a mano (no los toca el agente): Fidelización, Distribución, UnionX B2B
     y Kitchen Center. Max, 19-oct: las 3 webs (UnionX, Simplit y Lhotse) pasan a la
     corrida automática con la misma lógica; sus «Cambio» siguen fuera (regla 1).
  4. «PV» + número de orden de compra en el título → proceso manual de Postventa
     (transitorio: va a desaparecer a medida que Retorna y los canales se automaticen).
  5. Se mantiene del flujo anterior: el producto tiene que estar recepcionado
     (Estado Nuevo / Outlet / Merma).
  Max, 05-oct: en automático quedan SOLO los marketplaces de CANALES_AUTOMATICOS; cualquier
  otro canal (Ventas Emilio, Hites, El Volcán, Abcdin, etc.) es manual por ahora. Se emiten
  todas las resoluciones no vacías, incluidas las «Ver …».
  Con la OC del ticket se verifica si ya tiene NC; varios tickets de una misma OC
  dan una sola NC, por los productos de cada ticket.
  Max, 22-oct: si va NC lo dice «Aplica Reembolso». «No» = sin NC (la Devolución queda
  fuera y se lista). «Sí» en una Devolución = NC por el total; en un Cambio por otro
  producto = NC por la diferencia, que se emite a mano (el pick PV no tiene precio en
  Odoo). Vacío en una Devolución = NC por el total, como antes: los marketplaces todavía
  no lo llenan (2 de 86 tickets del 23 al 26-oct, solo webs). «Reenvío» es un Cambio
  donde sale la misma unidad. Error de despacho: el ticket trae lo comprado y el
  «SKU recibido»; a BPV entra el que llegó.
  Max, 9-nov (pulso 46): fuera del agente de forma permanente los tickets creados en 2025 (la
  boleta venció hace rato) y las devoluciones masivas de Paris («-Masivo» en el título: se
  ingresan por registro, sin OC).
  Andrés, 29-nov: recepcionado exige también «F. recepción PV» en tickets desde el 01-nov (el portal llena «Estado» al crear el
  ticket); y el agente no emite si el ticket tiene la nota del portal «Cambio aprobado».
  Andrés, 25-nov: las DEVOLUCIONES de Kitchen Center pasan al agente (cada pedido tiene su
  boleta, como un marketplace; a mano quedaban sin NC y sin devolución de inventario). Sus
  «Cambio» siguen fuera (regla 1) hasta que Max confirme cómo los usa en ese canal.
"""
import re

CANALES_AUTOMATICOS = {"Falabella", "Mercado Libre", "Paris", "Ripley", "Walmart"}
CANALES_WEB_AUTOMATICOS = {"UnionX web", "Simplit web", "Lhotse web"}   # Max, 19-oct
EQUIPOS_PAGINA_PROPIA = {"Página propia", "Página propia Simplit"}
CANALES_PAGINAS_PROPIAS = {"UnionX web", "Lhotse web", "Simplit web", "UnionX b2b"}
# clientes del equipo Fidelización (algunos tickets entran por Customer Care)
CANALES_FIDELIZACION = {"Travel Duty", "Celmedia", "Global Reward", "Sawa", "Banco Bice",
                        "You Market", "LATAM - GO POINT", "Friends"}
CANALES_DISTRIBUCION = {"Falabella tienda", "Paris tienda", "Lokal"}
CANAL_KITCHEN = "Kitchen Center"
# Grupos manuales cuyas devoluciones ya emite el agente (Andrés, 25-nov: Kitchen Center).
GRUPOS_AUTOMATIZADOS = {"Kitchen Center"}
ESTADOS_RECEPCIONADO = {"Nuevo", "Outlet", "Merma"}
MOTIVOS_CAMBIO = {"Cambio", "Reenvío"}   # Max, 22-oct: un reenvío es un cambio por la misma unidad
_CANON = {c.lower(): c for c in (CANALES_AUTOMATICOS | CANALES_WEB_AUTOMATICOS | CANALES_PAGINAS_PROPIAS
                                  | CANALES_FIDELIZACION | CANALES_DISTRIBUCION | {CANAL_KITCHEN})}
RE_PV_TITULO = re.compile(r"\bPV\s*[#\-_]?\s*\d{3,}", re.I)
TICKETS_DESDE = "2026-01-01"                      # Max, 9-nov: los de 2025 quedan fuera
RECEPCION_FECHA_DESDE = "2026-11-01"              # Andrés, 29-nov: desde aquí se exige F. recepción PV
# Plazo para que la NC por devolución rebaje el débito fiscal: 6 meses (art. 21 N°2 y art. 70 LIVS,
# Ley 21.398 de 24-dic-2021; Circular SII 19/2022). Víctor, 25-nov-2026. Se cuenta desde la fecha de la
# boleta (anterior o igual a la entrega) hasta hoy: más estricto que la ley, que lo cuenta de la entrega
# a la devolución.
PLAZO_NC_MESES = 6


def limite_plazo(hoy, meses=PLAZO_NC_MESES):
    """Fecha mínima de boleta (AAAA-MM-DD) que sigue en plazo hoy: hoy menos `meses` meses calendario."""
    import calendar, datetime
    a, m = divmod(hoy.month - 1 - meses, 12)
    a, m = hoy.year + a, m + 1
    return str(datetime.date(a, m, min(hoy.day, calendar.monthrange(a, m)[1])))
RE_MASIVO = re.compile(r"-\s*masivo\b", re.I)     # Max, 9-nov: devoluciones masivas Paris, sin OC

# Buckets de clasificación de un ticket
CANDIDATO = "CANDIDATO"            # entra al agente
CAMBIO = "CAMBIO"                  # motivo Cambio: pendiente de confirmar por Max
OTRO_MOTIVO = "OTRO_MOTIVO"
SIN_REVISAR = "SIN_REVISAR"        # resolución vacía
MANUAL = "MANUAL"                  # canal que se emite a mano
PV_TITULO = "PV_TITULO"            # «PV» + OC en el título
NO_RECEPCIONADO = "NO_RECEPCIONADO"
SIN_REEMBOLSO = "SIN_REEMBOLSO"    # Devolución con «Aplica Reembolso» = No
EXCLUIDO = "EXCLUIDO"              # fuera del agente para siempre (ticket de 2025, «-Masivo»)


def prop(t, nombre):
    """Valor legible de una propiedad del ticket (selección → etiqueta, many2one → nombre)."""
    for p in (t.get("properties") or []):
        if str(p.get("string", "")).strip().lower() == nombre.lower():
            v = p.get("value")
            if p.get("type") == "selection" and p.get("selection"):
                return dict((s[0], s[1]) for s in p["selection"]).get(v, v)
            if p.get("type") == "many2one" and isinstance(v, (list, tuple)):
                return v[1]
            return v
    return None


def texto(t, nombre):
    v = prop(t, nombre)
    return "" if v in (None, False) else str(v).strip()


def canal_canonico(c):
    """Nombre único del canal: «Lhotse Web» y «Lhotse web» son el mismo (Max, 19-oct)."""
    c = str(c or "").strip()
    return _CANON.get(c.lower(), c)


def grupo_manual(t):
    """Grupo de gestión manual del ticket, o None si es de un canal automático."""
    canal = canal_canonico(texto(t, "Canal"))
    equipo = str((t.get("team_id") or [0, ""])[1] or "").strip()
    if canal == CANAL_KITCHEN:
        return "Kitchen Center"
    if canal in CANALES_WEB_AUTOMATICOS:
        return None
    if canal in CANALES_PAGINAS_PROPIAS or equipo in EQUIPOS_PAGINA_PROPIA:
        return "Página propia"
    if equipo == "Fidelización" or canal in CANALES_FIDELIZACION:
        return "Fidelización"
    if equipo == "Distribución" or canal in CANALES_DISTRIBUCION:
        return "Distribución"
    if canal not in CANALES_AUTOMATICOS:
        return "Otro canal (manual por ahora)"
    return None


def clasificar(t):
    """→ (bucket, detalle) según las reglas de Max, en el orden de su correo."""
    if str(t.get("create_date") or "9999")[:10] < TICKETS_DESDE:
        return EXCLUIDO, "ticket de 2025 (boleta vencida)"
    if RE_MASIVO.search(t.get("name") or ""):
        return EXCLUIDO, "devolución masiva (sin OC)"
    motivo = texto(t, "Motivo")
    if motivo in MOTIVOS_CAMBIO:
        return CAMBIO, grupo_manual(t) or "canal automático"
    if motivo != "Devolución":
        return OTRO_MOTIVO, motivo or "(sin motivo)"
    if not texto(t, "Resolución"):
        return SIN_REVISAR, "resolución vacía"
    g = grupo_manual(t)
    if g and g not in GRUPOS_AUTOMATIZADOS:
        return MANUAL, g
    if RE_PV_TITULO.search(t.get("name") or ""):
        return PV_TITULO, "PV + OC en el título: proceso manual de Postventa"
    estado = texto(t, "Estado")
    if estado not in ESTADOS_RECEPCIONADO:
        return NO_RECEPCIONADO, estado or "(vacío)"
    # Andrés, 29-nov: el Portal Postventa llena «Estado» al crear el ticket, antes de que llegue el
    # producto (4 NC emitidas en cambios, 18 y 24-nov). Recepcionado = con F. recepción PV.
    if str(t.get("create_date") or "")[:10] >= RECEPCION_FECHA_DESDE and not prop(t, "F. recepción PV"):
        return NO_RECEPCIONADO, "sin F. recepción PV"
    if texto(t, "Aplica Reembolso") == "No":
        return SIN_REEMBOLSO, "Aplica Reembolso = No"
    return CANDIDATO, estado
