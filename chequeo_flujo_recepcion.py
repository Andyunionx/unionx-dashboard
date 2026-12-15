# -*- coding: utf-8 -*-
"""Chequeo «Flujo de recepción CA1» para el Pulso Alarmas Odoo. SOLO LECTURA.

Identidad por recepción: Recibido (IN) = Guardado (STOR a CA1/Stock) + Devuelto al proveedor + Varado (CA1/Input).
Lo varado no lo ve Yuju (publica solo CA1/Stock) pero sí lo cuentan el Pulso Stock y la planificación de compras.

Reglas (umbral en horas corridas; SLA del manual: recepción + posicionamiento en 24 h):
  C1 CRÍTICA  Quiebre artificial: CA1/Stock libre <= 0, unidades en CA1/Input y venta 30 d > 0.
  C2 CRÍTICA  Varado nuevo: saldo en CA1/Input de una recepción validada hace más de SLA_H (48 h) y menos de 7 días.
  C3 CRÍTICA  Guardado revertido en las últimas 24 h (STOR con return_id: CA1/Stock -> CA1/Input).
  C4 CRÍTICA  Posible recepción duplicada: mismo SKU con recibido NETO > 0 (qty_received, descuenta devoluciones) en dos
              o más OC de la misma PI (token NNNNPI en Ref. proveedor).
  A1 ADVERT.  Acumulado varado en CA1/Input (uds, $ a costo, SKU, el más antiguo) con tendencia.
  A2 ADVERT.  Guardados (STOR) abiertos de más de 7 días y recepciones (IN) en borrador sin origen de más de 7 días.
Responsable sugerido de C1-C3: jefe de bodega (Gerardo); C4: COMEX (Vicente) + bodega.

Integración: pulso_alarmas_odoo.py llama chequear(X, personas=nombres_personas); X(model, method, *args, **kw).
Destinatario: el del pulso completo (ALARMAS_EMAIL_TO = solo Andrés, decisión 3-dic-2026).
"""
import re, collections, datetime as dt

INPUT, STOCK, STOR_TYPE, IN_TYPE = 9, 8, 306, 1
SLA_H = 48
MIN_UDS = 5                              # C1 solo si hay al menos 5 u varadas (evita ruido de restos de 1 u)
EXCLUIR_SKU = {False, None, ''}          # palets y fichas sin código


def chequear(X, ahora=None, personas=None):
    ahora = ahora or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    crit, adv, filas = [], [], []
    Q = X('stock.quant', 'search_read', [('location_id', '=', INPUT), ('quantity', '>', 0)],
          fields=['product_id', 'quantity', 'reserved_quantity', 'value'])
    pids = sorted({q['product_id'][0] for q in Q})
    if not pids:
        return crit, adv, filas
    P = {p['id']: p for p in X('product.product', 'read', pids, fields=['default_code', 'name', 'standard_price'])}
    libre = collections.defaultdict(float)
    for q in X('stock.quant', 'search_read', [('location_id', 'child_of', STOCK), ('product_id', 'in', pids)],
               fields=['product_id', 'quantity', 'reserved_quantity']):
        libre[q['product_id'][0]] += q['quantity'] - q['reserved_quantity']
    d30 = (ahora - dt.timedelta(days=30)).strftime('%Y-%m-%d %H:%M:%S')
    vta = collections.defaultdict(float)
    for r in X('stock.move', 'read_group', [('product_id', 'in', pids), ('state', '=', 'done'), ('date', '>=', d30),
                                            ('location_id.usage', '=', 'internal'), ('location_dest_id.usage', '=', 'customer')],
               ['product_uom_qty:sum'], ['product_id'], lazy=False):
        vta[r['product_id'][0]] += r['product_uom_qty']
    ent = collections.defaultdict(list)
    for m in X('stock.move.line', 'search_read', [('product_id', 'in', pids), ('location_dest_id', '=', INPUT), ('state', '=', 'done')],
               fields=['product_id', 'quantity', 'date', 'reference'], order='date asc'):
        ent[m['product_id'][0]].append(m)

    tot_u = tot_v = 0.0
    viejo = None
    for q in Q:
        pid = q['product_id'][0]; p = P[pid]; sku = p['default_code']
        if sku in EXCLUIR_SKU:
            continue
        qty = q['quantity']; val = q['value'] or qty * (p['standard_price'] or 0)
        tot_u += qty; tot_v += val
        rem, capas = qty, []                      # FIFO: lo que queda = entradas más recientes
        for m in reversed(ent[pid]):
            if rem <= 0: break
            t = min(rem, m['quantity']); rem -= t
            capas.append((dt.datetime.strptime(m['date'][:19], '%Y-%m-%d %H:%M:%S'), t, m['reference']))
        f_old = capas[-1][0] if capas else None
        h = (ahora - f_old).total_seconds() / 3600 if f_old else None
        if f_old and (viejo is None or f_old < viejo[0]): viejo = (f_old, sku)
        filas.append(dict(SKU=sku, Producto=p['name'][:50], Input=qty, Valor=round(val), CA1_libre=libre[pid],
                          Vta30=vta[pid], Horas=round(h) if h else None, Ref=capas[-1][2] if capas else ''))
        if libre[pid] <= 0 and vta[pid] > 0 and qty >= MIN_UDS:
            crit.append(f"QUIEBRE ARTIFICIAL {sku} «{p['name'][:40]}»: 0 libre en CA1/Stock y {qty:,.0f} u en CA1/Input "
                        f"({capas[-1][2] if capas else 's/ref'}); vendió {vta[pid]:,.0f} u en 30 d. Guardar hoy o aclarar.")
        for f, t, ref in capas:
            hh = (ahora - f).total_seconds() / 3600
            if SLA_H < hh <= 24 * 7 and ref.startswith('CA1/IN/'):
                crit.append(f"VARADO {sku}: {t:,.0f} u de {ref} en CA1/Input hace {hh/24:.1f} días sin guardar (SLA {SLA_H} h).")

    # C3 guardados revertidos en 24 h
    d24 = (ahora - dt.timedelta(hours=24)).strftime('%Y-%m-%d %H:%M:%S')
    for p in X('stock.picking', 'search_read', [('picking_type_id', '=', STOR_TYPE), ('return_id', '!=', False),
                                               ('state', '=', 'done'), ('date_done', '>=', d24)],
               fields=['name', 'origin', 'write_uid']):
        if personas is not None: personas.add(p['write_uid'][1])
        crit.append(f"GUARDADO REVERTIDO {p['name']} ({p['origin']}) por {p['write_uid'][1]}: stock devuelto a CA1/Input.")

    # C4 recepciones duplicadas por PI: líneas de compra con una recepción (IN) hecha en los últimos 60 días, agrupadas
    # por token NNNNPI de la Ref. proveedor y producto. Alerta solo si dos o más OC de la misma PI tienen RECIBIDO NETO
    # > 0 del mismo SKU. Neto = qty_received de la línea de compra: Odoo ya descuenta las devoluciones al proveedor.
    # Corrección 15-dic-2026: antes sumaba los IN hechos sin restar las devoluciones y la PI 0927 (P00746, devuelta
    # entera el 3-dic con CA1/OUT/313072 y 313078) siguió en rojo todos los días.
    d60 = (ahora - dt.timedelta(days=60)).strftime('%Y-%m-%d %H:%M:%S')
    rec = X('stock.move', 'search_read', [('picking_type_id', '=', IN_TYPE), ('state', '=', 'done'), ('date', '>=', d60),
                                          ('purchase_line_id', '!=', False)],
            fields=['purchase_line_id'])
    pol_ids = sorted({m['purchase_line_id'][0] for m in rec})
    pol = X('purchase.order.line', 'read', pol_ids, fields=['order_id', 'product_id', 'qty_received']) if pol_ids else []
    po_ids = sorted({l['order_id'][0] for l in pol})
    po = {o['id']: o for o in X('purchase.order', 'read', po_ids, fields=['name', 'partner_ref'])} if po_ids else {}
    grupos = collections.defaultdict(lambda: collections.defaultdict(float))
    nombre = {}
    for l in pol:
        if not l['product_id'] or (l['qty_received'] or 0) <= 0:
            continue                              # devuelta entera o sin recibir: no cuenta como recepción
        o = po[l['order_id'][0]]
        tok = re.search(r'(\d{4})\s*PI', o['partner_ref'] or '')
        if tok:
            k = (tok.group(1), l['product_id'][0])
            grupos[k][o['name']] += l['qty_received']
            nombre[k] = l['product_id'][1][:45]
    for k, d in grupos.items():
        if len(d) > 1:
            crit.append(f"POSIBLE RECEPCIÓN DUPLICADA PI {k[0]} · {nombre[k]}: recibido neto "
                        + ', '.join(f"{oc} {v:,.0f} u" for oc, v in sorted(d.items()))
                        + ". Confirmar contra PL antes de guardar o vender.")

    # A1 acumulado y A2 higiene
    if tot_u:
        adv.append(f"Varado en CA1/Input: {tot_u:,.0f} u, ~${tot_v:,.0f} a costo, {len(filas)} SKU; el más antiguo "
                   f"{viejo[1]} desde {viejo[0]:%d-%m-%Y}." if viejo else f"Varado en CA1/Input: {tot_u:,.0f} u.")
    d7 = (ahora - dt.timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
    n_stor = X('stock.picking', 'search_count', [('picking_type_id', '=', STOR_TYPE), ('state', 'not in', ['done', 'cancel']),
                                                ('create_date', '<', d7)])
    n_in = X('stock.picking', 'search_count', [('picking_type_id', '=', IN_TYPE), ('state', '=', 'draft'), ('origin', '=', False),
                                              ('create_date', '<', d7)])
    if n_stor or n_in:
        adv.append(f"Higiene recepción: {n_stor} guardados (STOR) abiertos de más de 7 días y {n_in} recepciones (IN) "
                   f"en borrador sin origen de más de 7 días.")
    return crit, adv, filas


