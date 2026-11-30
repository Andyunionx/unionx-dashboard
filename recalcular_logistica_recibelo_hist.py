#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Recalcula la logística Recíbelo (tarifa por talla desde el 1-sep-2026) en meses YA congelados, sin re-congelar.

Un re-freeze pisa los extras de Nicole y la reclasificación de envíos; este script solo toca las columnas `logistica` y
`margen_final` de las filas de los canales que despacha Recíbelo (webs, LATAM Pass), tomando la logística de una re-extracción
del mes con el código nuevo (`extract_mes_actual_a_parquet.py --mes AAAA-MM --skip-gate --out <parquet>`).

Cruce por grupo (pedido, sku, tipo_movimiento, documento): diferencia = logística nueva − vieja del grupo, repartida entre sus
filas por venta neta (o en partes iguales si es 0); margen_final baja en la misma diferencia. Venta, costo, margen directo y
cantidad de filas no cambian. Idempotente: si el histórico ya tiene la logística nueva, la diferencia es 0.

Uso: python recalcular_logistica_recibelo_hist.py <mes> <parquet_reextraido> [--apply]
"""
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent
HIST = ROOT / 'data' / 'historico' / 'ventas_historico.parquet'
CANALES = ['UnionX web', 'Lhotse web', 'Simplit web', 'Shopify', 'LATAM Pass']
K = ['pedido', 'sku', 'tipo_movimiento', 'documento']


def main():
    mes, nuevo_p = sys.argv[1], Path(sys.argv[2])
    apply = '--apply' in sys.argv
    hist_path = Path(sys.argv[sys.argv.index('--hist') + 1]) if '--hist' in sys.argv else HIST
    tabla = pq.read_table(hist_path)
    h = tabla.to_pandas()
    n = pd.read_parquet(nuevo_p)
    mh = (h['fecha_venta'].astype(str).str[:7] == mes) & h['canal'].isin(CANALES)
    nn = n[(n['fecha_venta'].astype(str).str[:7] == mes) & n['canal'].isin(CANALES)]
    for c in K:
        h[c] = h[c].astype(str)
        nn = nn.assign(**{c: nn[c].astype(str)})
    viejo = h.loc[mh].groupby(K)['logistica'].sum()
    nuevo = nn.groupby(K)['logistica'].sum()
    delta = (nuevo.reindex(viejo.index) - viejo).fillna(0)          # grupos que no están en la re-extracción: sin cambio
    delta = delta[delta.abs() > 0.5]
    sub = h.loc[mh, K + ['venta_neta']].copy()
    sub['key'] = list(zip(*[sub[c] for c in K]))
    sub = sub[sub['key'].isin(set(delta.index))]
    vn = pd.to_numeric(sub['venta_neta'], errors='coerce').fillna(0).abs()
    tot = vn.groupby(sub['key']).transform('sum')
    cnt = sub.groupby('key')['key'].transform('size')
    peso = np.where(tot > 0, vn / tot.replace(0, np.nan), 1 / cnt)
    d = sub['key'].map(delta).values * peso
    antes = (float(h['logistica'].sum()), float(h['margen_final'].sum()), float(h['venta_neta'].sum()), len(h))
    h.loc[sub.index, 'logistica'] = h.loc[sub.index, 'logistica'] + d
    h.loc[sub.index, 'margen_final'] = h.loc[sub.index, 'margen_final'] - d
    print(f'[recibelo-hist] {mes}: {len(delta)} grupos cambian, {len(sub)} filas, logística {d.sum():+,.0f}')
    print(h.loc[sub.index].assign(dl=d).groupby('canal')['dl'].sum().round(0).to_string())
    assert len(h) == antes[3] and abs(float(h['venta_neta'].sum()) - antes[2]) < 1
    assert abs((float(h['logistica'].sum()) - antes[0]) + (float(h['margen_final'].sum()) - antes[1])) < 1
    if apply and len(sub):
        shutil.copy2(hist_path, hist_path.with_suffix(f'.parquet.bak_recibelo_{mes}'))
        for c in K:                                   # devolver los tipos originales de las llaves
            h[c] = tabla.column(c).to_pandas()
        pq.write_table(pa.Table.from_pandas(h, schema=tabla.schema, preserve_index=False), hist_path, compression='zstd')
        print('APLICADO')
    else:
        print('EN SECO (nada escrito)')


if __name__ == '__main__':
    main()
