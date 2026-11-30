#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reasigna canal y pedido_marketplace de los pedidos boleteados a mano (equipo Website) que traen el pedido web en
«Referencia Cliente» (client_order_ref), en el histórico congelado y en el mes en curso. Caso de Gabriela (30-nov-2026):
envíos boleteados aparte que no quedaban asociados a su pedido; los de «Lhotse Store» caían en UnionX B2B.

Misma regla que ventas_service.py (_ref_web + fallback de _resolver_canal), aplicada SIN re-congelar (un re-freeze pisa
los extras de Nicole y la reclasificación de envíos): solo cambia las columnas canal, tipo_negocio y pedido_marketplace
de las filas de esos pedidos. Venta, costo, márgenes y cantidad de filas no cambian. Idempotente.

Solo toca pedidos:
  · sin channel_order_reference en Odoo, del equipo Website, desde el 1-jun-2026;
  · cuyo canal actual en el RAW es UnionX web o UnionX B2B (Lokal, FTH Store y otros clientes no se tocan);
  · con Referencia Cliente #/LH/SH + número (canal por prefijo) o cliente «Lhotse Store» (Lhotse web).

Uso:  python reasignar_ref_cliente_historico.py            → en seco: muestra el antes/después y la lista
      python reasignar_ref_cliente_historico.py --apply    → escribe (respaldo .bak_refcliente de cada parquet)
Necesita ANDRES_ODOO_PASSWORD (Odoo solo lectura).
"""
import os
import re
import shutil
import sys
import xmlrpc.client
from pathlib import Path

import pandas as pd

ROOT = Path(os.environ.get('REFCLI_ROOT') or Path(__file__).resolve().parent)
PARQUETS = [ROOT / 'data' / 'historico' / 'ventas_historico.parquet', ROOT / 'data' / 'historico' / 'ventas_mes_actual.parquet']
DESDE = '2026-06-01'
REF = re.compile(r'^\s*(#|LH|SH)\s?-?(\d+)\s*$', re.IGNORECASE)
CANAL_PREFIJO = {'#': 'UnionX web', 'LH': 'Lhotse web', 'SH': 'Simplit web'}
TOCABLES = {'UnionX web', 'UnionX B2B'}


def pedidos_odoo():
    """{pedido: (ref_normalizada, canal_nuevo, cliente)} desde Odoo (solo lectura)."""
    url, db, user = 'https://unionxb2b.odoo.com', 'bmya-innovatek-sh-prd-6981800', 'andres@grupoeter.cl'
    pw = os.environ['ANDRES_ODOO_PASSWORD']
    uid = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common').authenticate(db, user, pw, {})
    ob = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/object', allow_none=True)
    so = ob.execute_kw(db, uid, pw, 'sale.order', 'search_read',
                       [[('date_order', '>=', f'{DESDE} 04:00:00'), ('channel_order_reference', 'in', [False, '']),
                         ('team_id.name', '=', 'Website')]],
                       {'fields': ['name', 'client_order_ref', 'partner_id'], 'limit': 20000})
    out = {}
    for s in so:
        cli = (s['partner_id'] or [0, ''])[1]
        m = REF.match(str(s['client_order_ref'] or ''))
        if m:
            ref = f'{m.group(1).upper()}{m.group(2)}'
            out[s['name']] = (ref, CANAL_PREFIJO[m.group(1).upper()], cli)
        elif cli.strip().lower() == 'lhotse store':
            out[s['name']] = ('', 'Lhotse web', cli)
    return out


def aplicar(df, mapa):
    """Devuelve (df nuevo, detalle de cambios). Solo cambia canal, tipo_negocio y pedido_marketplace."""
    df = df.copy()
    fv = df['fecha_venta'].astype(str).str[:10]
    ped = df['pedido'].astype(str).str.strip()
    sel = ped.isin(mapa) & df['canal'].isin(TOCABLES) & (fv >= DESDE)
    det = []
    for i in df.index[sel]:
        ref, canal, cli = mapa[ped[i]]
        antes = (df.at[i, 'canal'], str(df.at[i, 'pedido_marketplace'] or ''))
        pm = antes[1] if antes[1].strip() else ref
        if antes == (canal, pm):
            continue
        det.append({'pedido': ped[i], 'cliente': cli, 'fecha': fv[i], 'sku': df.at[i, 'sku'], 'canal_antes': antes[0], 'canal_despues': canal,
                    'pm_antes': antes[1], 'pm_despues': pm, 'venta_neta': df.at[i, 'venta_neta'], 'costo': df.at[i, 'costo_total']})
        df.at[i, 'canal'] = canal
        df.at[i, 'tipo_negocio'] = 'Páginas propias'
        df.at[i, 'pedido_marketplace'] = pm
    return df, pd.DataFrame(det)


def main():
    apply = '--apply' in sys.argv
    mapa = pedidos_odoo()
    print(f'[ref-cliente] {len(mapa)} pedidos Website con referencia web o de Lhotse Store desde {DESDE}')
    todos = []
    import pyarrow as pa
    import pyarrow.parquet as pq
    for p in PARQUETS:
        tabla = pq.read_table(p)
        df = tabla.to_pandas()
        nuevo, det = aplicar(df, mapa)
        assert len(nuevo) == len(df) and list(nuevo.columns) == list(df.columns)
        for c in ('venta_bruta', 'venta_neta', 'costo_total', 'margen_front', 'margen_final'):
            assert abs(pd.to_numeric(nuevo[c], errors='coerce').sum() - pd.to_numeric(df[c], errors='coerce').sum()) < 1
        print(f'   {p.name}: {len(det)} filas cambian')
        todos.append(det.assign(archivo=p.name))
        if apply and len(det):
            shutil.copy2(p, p.with_suffix('.parquet.bak_refcliente'))
            # mismo esquema arrow que el original (historico_rebuild_corruption: preservar columnas, tipos y fechas)
            pq.write_table(pa.Table.from_pandas(nuevo, schema=tabla.schema, preserve_index=False), p, compression='zstd')
    d = pd.concat(todos, ignore_index=True)
    if len(d):
        print(d.groupby(['canal_antes', 'canal_despues']).agg(filas=('sku', 'size'), pedidos=('pedido', 'nunique'),
                                                              neta=('venta_neta', 'sum'), costo=('costo', 'sum')).round(0).to_string())
    print('APLICADO' if apply else 'EN SECO (nada escrito)')
    return d


if __name__ == '__main__':
    main()
