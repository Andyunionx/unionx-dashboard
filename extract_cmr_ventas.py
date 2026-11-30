#!/usr/bin/env python3
"""
Sincroniza ventas CMR (fidelización) desde Google Sheet a Turso.

Sheet: 'Base CMR 2026' (owner: nicole@unionx.cl)
ID: 1YAGv-9kqrLWo1wGWzmqlisYJk3-Wuo5r4JmFWUazAiM

Flujo:
1. Lee filas del sheet (≥ 2026-04-01).
2. Match contra Turso: (fecha_venta, sku, canal IN ('UnionX web','Shopify'), venta_bruta=0).
3. UPDATE las filas matched:
   - canal = 'CMR'
   - tipo_negocio = 'Fidelización'
   - venta_bruta = Venta CMR Bruto (PVP)
   - venta_neta = Venta CMR Neto
   - margen_front = venta_neta - costo_total (recalculado)
   - margen_final = margen_front (comision/logistica/marketing en 0)
   (Comisión y envío CMR quedan FUERA del registro: por ahora solo venta y costo → margen directo)
4. Reporta no-matches (CMR sheet sin equivalente en Turso) y duplicates.

Modos:
- DRY_RUN=1 (default): no UPDATE, solo reporta qué haría.
- DRY_RUN=0: ejecuta UPDATE.

Output:
- data/cmr/cmr_matches.parquet (auditoria)
- data/cmr/cmr_resumen.json
- data/cmr/processed_cmr_names.json (set de cmr_name ya procesados — forward-only)
"""
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).parent
OUT_DIR = PROJECT_ROOT / 'data' / 'cmr'
OUT_DIR.mkdir(parents=True, exist_ok=True)

SHEET_ID = '1YAGv-9kqrLWo1wGWzmqlisYJk3-Wuo5r4JmFWUazAiM'
TAB = 'CMR'
CREDENTIALS = PROJECT_ROOT / 'credentials.json'

CUTOFF_FECHA = '2026-04-01'

DRY_RUN = os.environ.get('DRY_RUN', '1') == '1'

URL = os.environ.get('LIBSQL_URL', '').rstrip('/')
TOKEN = os.environ.get('LIBSQL_AUTH_TOKEN', '')
HEADERS = {'Authorization': f'Bearer {TOKEN}', 'Content-Type': 'application/json'}


def _q(sql: str, args: list = None, retries: int = 3):
    stmt = {'sql': sql}
    if args is not None:
        stmt['args'] = args
    body = {'requests': [{'type': 'execute', 'stmt': stmt}, {'type': 'close'}]}
    last = None
    for i in range(retries):
        try:
            r = requests.post(f'{URL}/v2/pipeline', json=body, headers=HEADERS, timeout=120)
            r.raise_for_status()
            res = r.json()['results'][0]
            if res.get('type') == 'error':
                raise RuntimeError(res['error']['message'])
            return res['response']['result']
        except (requests.exceptions.RequestException, RuntimeError) as e:
            last = e
            time.sleep(2 ** i)
    raise last


def _v(row, idx):
    cell = row[idx]
    return None if cell.get('type') == 'null' else cell.get('value')


def _parse_num_cl(s):
    """Parsea numero formato Chile '89.990' -> 89990 o '15%' -> 0.15."""
    if s is None or s == '' or pd.isna(s):
        return None
    s = str(s).strip().replace('$', '').replace(' ', '').replace('\xa0', '')
    if not s:
        return None
    is_pct = s.endswith('%')
    s = s.rstrip('%')
    # Si tiene punto Y coma -> punto miles, coma decimal
    if ',' in s and '.' in s:
        s = s.replace('.', '').replace(',', '.')
    elif ',' in s:
        s = s.replace(',', '.')
    elif s.count('.') == 1 and len(s.split('.')[1]) == 3:
        # '89.990' formato chileno: punto miles
        s = s.replace('.', '')
    try:
        n = float(s)
        return n / 100.0 if is_pct else n
    except ValueError:
        return None


def _n(x) -> float:
    """Monto del Sheet a float: None, '' y NaN valen 0. `float(x or 0)` NO sirve: NaN es truthy y se propaga
    (nov-2026: canjes cargados sin monto quedaron con venta NaN y su costo salió del margen)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if pd.isna(v) else v


def _parse_fecha_dmy(s):
    if not s or pd.isna(s):
        return None
    s = str(s).strip()
    for fmt in ('%d-%m-%Y', '%d/%m/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def cargar_cmr_sheet():
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = ['https://www.googleapis.com/auth/spreadsheets.readonly',
               'https://www.googleapis.com/auth/drive.readonly']
    creds = Credentials.from_service_account_file(str(CREDENTIALS), scopes=scopes)
    client = gspread.authorize(creds)

    print(f"[1] Abriendo sheet CMR...", flush=True)
    sh = client.open_by_key(SHEET_ID)
    ws = sh.worksheet(TAB)
    rows = ws.get_all_values()
    headers = rows[0]
    df = pd.DataFrame(rows[1:], columns=headers)
    print(f"   {len(df)} filas crudas | columnas: {list(df.columns)}", flush=True)

    # Renombrar (acepta variantes nuevas y viejas del header del Sheet)
    df = df.rename(columns={
        'Name': 'cmr_name',
        'SKU': 'sku',
        'Discount Code': 'discount_code',
        'Fecha': 'fecha_raw',
        'Mes': 'mes',
        'Set cupon': 'cupon',
        'Cantidad': 'cantidad_raw',
        'Venta CMR Bruto': 'venta_bruta_raw',
        'Venta CMR Neto': 'venta_neta_raw',
        # Variantes del header de pago (nombres cambiaron en jun-2026)
        'Pago CMR': 'pago_cmr_raw',
        'Pago CMR Neto': 'pago_cmr_raw',
        'Comisión CMR': 'comision_raw',
        'Comisión CMR Neto': 'comision_raw',
        'Comisión %': 'comision_pct_raw',
        'Envío CMR': 'envio_raw',
    })
    # Defensivo: si alguna col esperada falta, créala vacía para evitar KeyError
    for c in ('cmr_name','sku','fecha_raw','cantidad_raw','venta_bruta_raw',
              'venta_neta_raw','pago_cmr_raw','comision_raw','comision_pct_raw','envio_raw'):
        if c not in df.columns:
            df[c] = ''

    df['fecha'] = df['fecha_raw'].apply(_parse_fecha_dmy)
    df['cantidad'] = df['cantidad_raw'].apply(_parse_num_cl)
    df['venta_bruta'] = df['venta_bruta_raw'].apply(_parse_num_cl)
    df['venta_neta'] = df['venta_neta_raw'].apply(_parse_num_cl)
    df['pago_cmr'] = df['pago_cmr_raw'].apply(_parse_num_cl)
    df['comision'] = df['comision_raw'].apply(_parse_num_cl)
    df['comision_pct'] = df['comision_pct_raw'].apply(_parse_num_cl)
    df['envio_cmr'] = df['envio_raw'].apply(_parse_num_cl)

    df = df[df['fecha'].notna() & df['sku'].notna() & (df['cantidad'] > 0)]
    df = df[df['fecha'] >= datetime.strptime(CUTOFF_FECHA, '%Y-%m-%d').date()]
    df['sku'] = df['sku'].astype(str).str.strip()
    # SKU numérico con formato de número en el Sheet ("1.661.873.799.978,00") → "1661873799978". Sin esto no
    # cruzaba con el pedido web y la línea CMR quedaba con costo $0 (agosto 2026: 37 líneas).
    num = df['sku'].str.fullmatch(r'[\d\.]+(,0+)?')
    df.loc[num, 'sku'] = df.loc[num, 'sku'].str.replace(r',0+$', '', regex=True).str.replace('.', '', regex=False)
    df['cmr_name'] = df['cmr_name'].str.strip()
    print(f"   {len(df)} filas validas ≥ {CUTOFF_FECHA}", flush=True)
    return df


def enriquecer_cmr_df(df: pd.DataFrame) -> pd.DataFrame:
    """Aplica el enriquecimiento CMR a un DataFrame de ventas EN MEMORIA (parquet-native).
    Reemplaza el viejo UPDATE a Turso. Idempotente: re-aplica a TODOS los candidatos
    web-bruta=0 del DataFrame en cada corrida (el parquet se regenera de Odoo cada vez).

    Candidatos: canal IN web AND venta_bruta=0 AND tipo_movimiento='Venta'.
    Match greedy por (fecha_venta, sku) contra el Google Sheet CMR.
    """
    if df is None or df.empty:
        return df
    if not CREDENTIALS.exists():
        print("   [CMR] credentials.json no existe — se omite enriquecimiento CMR", flush=True)
        return df
    try:
        df_cmr = cargar_cmr_sheet()
    except Exception as e:
        print(f"   [CMR] no se pudo leer el sheet ({type(e).__name__}: {str(e)[:80]}) — se omite", flush=True)
        return df
    if df_cmr.empty:
        print("   [CMR] sheet sin filas válidas — se omite", flush=True)
        return df

    df = df.copy()
    fv = pd.to_datetime(df['fecha_venta'], errors='coerce').dt.strftime('%Y-%m-%d')
    vb = pd.to_numeric(df['venta_bruta'], errors='coerce').fillna(0)
    web = df['canal'].isin(['UnionX web', 'Shopify', 'Lhotse web', 'Simplit web'])
    tv = (df.get('tipo_movimiento') == 'Venta')
    cand_mask = web & (vb == 0) & tv

    # Índices de candidatos. Llave PRIMARIA robusta: (pedido_marketplace, sku) — el
    # 'Name' (#20xxx) del Sheet CMR == pedido_marketplace del pedido web espejo, y NO
    # depende de la fecha (que en el Sheet suele venir corrida 1-2 días). Fallback:
    # (fecha, sku) para filas sin pedido_marketplace.
    tiene_pm = 'pedido_marketplace' in df.columns
    cand_ref = defaultdict(list)
    cand_idx = defaultdict(list)
    for i in df.index[cand_mask]:
        sku_i = str(df.at[i, 'sku']).strip()
        cand_idx[(fv[i], sku_i)].append(i)
        if tiene_pm:
            ref = str(df.at[i, 'pedido_marketplace']).strip()
            if ref:
                cand_ref[(ref, sku_i)].append(i)

    def _aplicar(i, cmr):
        costo = _n(pd.to_numeric(df.at[i, 'costo_total'], errors='coerce'))
        neta = _n(cmr['venta_neta']); bruta = _n(cmr['venta_bruta'])
        df.at[i, 'canal'] = 'CMR'; df.at[i, 'tipo_negocio'] = 'Fidelización'
        df.at[i, 'venta_bruta'] = bruta; df.at[i, 'venta_neta'] = neta
        df.at[i, 'margen_front'] = neta - costo; df.at[i, 'margen_final'] = neta - costo
        df.at[i, 'comision'] = 0; df.at[i, 'comision_pct'] = 0; df.at[i, 'logistica'] = 0
        return bruta

    asignados, n, total, n_ref, n_fs = set(), 0, 0.0, 0, 0
    for _, cmr in df_cmr.iterrows():
        sku = str(cmr['sku']).strip()
        nombre = str(cmr.get('cmr_name', '')).strip()
        cands = [(i, 'ref') for i in cand_ref.get((nombre, sku), []) if i not in asignados]
        if not cands:  # fallback fecha+sku
            cands = [(i, 'fs') for i in cand_idx.get((cmr['fecha'].isoformat(), sku), []) if i not in asignados]
        for i, origen in cands:
            total += _aplicar(i, cmr); asignados.add(i); n += 1
            n_ref += origen == 'ref'; n_fs += origen == 'fs'
            break
    print(f"   [CMR] {n} filas enriquecidas (por ref #: {n_ref}, por fecha+sku: {n_fs}), venta bruta +${total:,.0f}", flush=True)

    # Segunda pasada (Andrés 30-nov-2026): líneas web a $0 de un pedido que SÍ está en el Sheet pero con otro SKU
    # (regalo o variante dentro del canje; el Sheet trae un SKU por pedido). Antes quedaban en la web a $0 con su costo y
    # golpeaban el margen de las webs. Pasan a CMR con venta $0 y su costo (es costo del canje). No toca líneas con venta
    # ni líneas de envío.
    if tiene_pm:
        nombres = {str(x).strip() for x in df_cmr['cmr_name'] if str(x).strip()}
        envio = df['sku'].astype(str).str.contains('elivery|nvio', case=False, na=False)
        if 'es_despacho' in df.columns:
            envio = envio | df['es_despacho'].map(lambda v: str(v).strip().lower() in ('true', '1', 'si', 'sí'))
        resto = [i for i in df.index[cand_mask & ~envio]
                 if i not in asignados and str(df.at[i, 'pedido_marketplace']).strip() in nombres]
        for i in resto:
            _aplicar(i, {'venta_neta': 0.0, 'venta_bruta': 0.0})
            asignados.add(i)
        if resto:
            costo_r = float(pd.to_numeric(df.loc[resto, 'costo_total'], errors='coerce').fillna(0).sum())
            print(f"   [CMR] {len(resto)} líneas a $0 del mismo pedido CMR con otro SKU pasan a CMR (costo ${costo_r:,.0f})", flush=True)
    sin_monto = df_cmr['venta_bruta'].apply(_n).eq(0)
    if sin_monto.any():
        _m = df_cmr.loc[sin_monto, 'fecha'].apply(lambda d: d.strftime('%Y-%m') if hasattr(d, 'strftime') else '?').value_counts().to_dict()
        print(f"   [CMR][WARN] {int(sin_monto.sum())} canjes del Sheet SIN 'Venta CMR Bruto' {_m}: entran al canal CMR "
              f"con venta $0 hasta que se complete el monto en la Base CMR 2026", flush=True)

    # INGRESO POR ENVÍO CMR (decisión Andrés 29-jul-2026): el 'Envío CMR' del Sheet es
    # INGRESO, no costo. El match de producto lo descartaba (logistica=0). Se agrega como
    # filas de ingreso separadas (tipo_compra='Envío', costo 0), para los meses presentes
    # en df. Se sacan primero las Delivery/Envío previas de CMR para no duplicar.
    meses_df = set(pd.to_datetime(df['fecha_venta'], errors='coerce').dt.strftime('%Y-%m').dropna())
    es_env_cmr_prev = ((df['canal'] == 'CMR')
                       & df['sku'].astype(str).str.contains('elivery|nvio', case=False, na=False))
    if es_env_cmr_prev.any():
        df = df[~es_env_cmr_prev].copy()
    NUMc = set(c for c in df.columns if pd.api.types.is_numeric_dtype(df[c]))
    env_rows = []
    for _ix, cmr in df_cmr.iterrows():
        env = _n(cmr.get('envio_cmr'))
        f = cmr['fecha']
        if env == 0 or f is None or f.strftime('%Y-%m') not in meses_df:
            continue
        row = {c: (0 if c in NUMc else '') for c in df.columns}
        row.update({
            'tipo_movimiento': 'Venta', 'canal': 'CMR', 'tipo_negocio': 'Fidelización',
            'sku': 'Delivery_007', 'producto': 'Envíos', 'categoria_macro': 'Envíos',
            'tipo_compra': 'Envío', 'estado_pedido': 'sale',
            'pedido_marketplace': str(cmr.get('cmr_name', '')).strip(),
            # id transitorio propio: el extract deduplica las ventas por _line_id y lo borra antes de guardar. Sin él, el
            # dedup por contenido juntaba todos los envíos del mismo día en una fila (19-nov-2026: 71 → 15).
            '_line_id': f"CMR-ENV-{str(cmr.get('cmr_name', '')).strip()}-{_ix}",
            'fecha_venta': f.isoformat(), 'fecha_documento': f.isoformat(),
            'anio_venta': f.year, 'mes_venta': f.month, 'semana_venta': f.isocalendar()[1],
            'dia_semana': f.weekday(), 'cantidad': 1.0,
            'venta_bruta': env, 'venta_neta': env / 1.19,
            'margen_front': env / 1.19, 'margen_final': env / 1.19,
        })
        env_rows.append(row)
    if env_rows:
        env_df = pd.DataFrame(env_rows).reindex(columns=df.columns)
        for c in df.columns:
            try:
                env_df[c] = env_df[c].astype(df[c].dtype)
            except (ValueError, TypeError):
                pass
        df = pd.concat([df, env_df], ignore_index=True)
        _tot_env = sum(r['venta_bruta'] for r in env_rows)
        print(f"   [CMR] +{len(env_rows)} filas Envío CMR como ingreso (${_tot_env:,.0f})", flush=True)
    return df


# Columnas de atributo que se heredan del pedido web original al reconstruir CMR.
_CMR_ATTR = ['bodega', 'categoria_macro', 'categoria_padre', 'categoria_hijo', 'categoria_comercial',
             'estado_sku', 'pack', 'marca', 'proveedor', 'tipo_marca', 'tipo_compra', 'kam',
             'estado_canal', 'producto']


# Fila web con venta > 0 y el MISMO pedido + SKU que una línea del Drive = copago en plata del canje (nov-2026: 42 líneas,
# $0,43 MM web; Drive $1,73 MM). Evidencia: copago + «Venta CMR Bruto» = precio (Secaplatos $300 + $16.690 = $16.990), o sea
# son dos partes del mismo pago. False (vigente) = el copago queda en la web y el Drive entra en CMR, sin doble conteo.
# True = el copago se reemplaza por la línea del Drive (comportamiento anterior para estas líneas).
CMR_REBUILD_REEMPLAZA_COPAGO = False


def reconstruir_cmr_desde_drive(df_mes):
    """Reconstruye CMR usando el Drive como FUENTE DE VERDAD, para meses CERRADOS.

    Reemplaza SOLO las filas que tienen par en el Drive (30-nov-2026, Andrés: antes sacaba TODAS las filas de los
    pedidos CMR y en nov-2026 se perdían −$1,1 MM de venta web y −$475 mil de costo):
      1. Cada línea del Drive se casa con UNA fila «Venta» de producto del RAW: primero por (pedido_marketplace, SKU);
         si no hay, por (fecha, SKU) entre las filas que ya son canal CMR o web a $0 (mismo respaldo que el enriquecimiento).
         Solo son candidatas filas ya en CMR o web a $0 (una fila web con venta nunca se reemplaza).
         Esa fila se reemplaza por la línea del Drive (canal CMR, venta del Drive, costo y atributos de la fila del RAW).
         Una línea del Drive sin fila en el RAW entra con costo 0 (como antes).
      2. Filas de pedidos CMR SIN par en el Drive:
         · venta > 0 en un canal web (lo que el cliente pagó aparte) y envíos web → se quedan tal cual;
         · web a $0 con costo (regalo o variante del canje) → pasan a CMR con venta $0 y su costo;
         · canal CMR sin par → se quedan en CMR con venta $0 y su costo (su venta solo puede venir del Drive);
         · envíos de canal CMR → salen (el Envío CMR se rehace desde el Drive como ingreso).
      3. Devoluciones y demás movimientos no se tocan.
    Idempotente (correrlo dos veces da lo mismo). Solo para meses CERRADOS — NO usar en el mes vivo.
    Si no hay credenciales o el sheet falla, devuelve df_mes sin cambios.
    """
    if df_mes is None or df_mes.empty or not CREDENTIALS.exists():
        return df_mes
    cols = list(df_mes.columns)
    fv = df_mes['fecha_venta'].astype(str)
    meses = set(x[:7] for x in fv if len(x) >= 7)
    try:
        cmr = cargar_cmr_sheet()
    except Exception as e:
        print(f"   [CMR-rebuild] sheet falló ({type(e).__name__}: {str(e)[:60]}) — se omite", flush=True)
        return df_mes
    cmr = cmr[cmr['fecha'].apply(lambda d: d is not None and d.strftime('%Y-%m') in meses)].copy()
    if cmr.empty:
        return df_mes
    df = df_mes.copy()
    names = set(cmr['cmr_name'].astype(str).str.strip())
    pm = (df['pedido_marketplace'].astype(str).str.strip()
          if 'pedido_marketplace' in df.columns else pd.Series('', index=df.index))
    sku_s = df['sku'].astype(str).str.strip()
    fecha_s = pd.to_datetime(df['fecha_venta'], errors='coerce').dt.strftime('%Y-%m-%d')
    vb = pd.to_numeric(df['venta_bruta'], errors='coerce').fillna(0)
    web = df['canal'].isin(['UnionX web', 'Shopify', 'Lhotse web', 'Simplit web'])
    venta = df['tipo_movimiento'] == 'Venta'
    envio = sku_s.str.contains('elivery|nvio', case=False, na=False)
    if 'es_despacho' in df.columns:
        envio = envio | df['es_despacho'].map(lambda v: str(v).strip().lower() in ('true', '1', 'si', 'sí'))
    es_cmr = (df['canal'] == 'CMR') | pm.isin(names)
    prod = es_cmr & venta & ~envio                          # filas de producto de pedidos CMR
    # candidatas a par: ya en CMR o web a $0. Una fila web con venta > 0 es plata que pagó el cliente: nunca se reemplaza.
    cand = prod & ((df['canal'] == 'CMR') | (web & (vb == 0)))
    por_ref, por_fs = {}, {}
    for i in df.index[cand]:
        por_ref.setdefault((pm[i], sku_s[i]), []).append(i)
        por_fs.setdefault((fecha_s[i], sku_s[i]), []).append(i)
    if CMR_REBUILD_REEMPLAZA_COPAGO:
        # mismo pedido y mismo SKU, pero la fila web trae un copago en plata: se trata como el producto del canje (va al
        # final de la lista, así primero se usan las filas a $0 / CMR) y su venta web se reemplaza por la del Drive
        for i in df.index[prod & web & (vb != 0)]:
            por_ref.setdefault((pm[i], sku_s[i]), []).append(i)

    NUM = set(c for c in cols if pd.api.types.is_numeric_dtype(df_mes[c]))
    usados, filas, n_ref, n_fs, n_sin = set(), [], 0, 0, 0
    for _, c in cmr.iterrows():
        f = c['fecha']; name = str(c['cmr_name']).strip(); sku = str(c['sku']).strip()
        i = next((k for k in por_ref.get((name, sku), []) if k not in usados), None)
        if i is not None:
            n_ref += 1
        else:
            i = next((k for k in por_fs.get((f.isoformat(), sku), []) if k not in usados), None)
            n_fs += i is not None
        a = df.loc[i] if i is not None else None
        if i is not None:
            usados.add(i)
        else:
            n_sin += 1
        neta = _n(c['venta_neta']); bruta = _n(c['venta_bruta'])
        costo = _n(pd.to_numeric(a['costo_total'], errors='coerce')) if a is not None else 0.0
        row = {col: (0 if col in NUM else '') for col in cols}
        row.update({
            'tipo_movimiento': 'Venta', 'canal': 'CMR', 'tipo_negocio': 'Fidelización',
            'pedido': (str(a['pedido']) if a is not None else name), 'pedido_marketplace': name,
            'sku': sku, 'fecha_venta': f.isoformat(), 'fecha_documento': f.isoformat(),
            'anio_venta': f.year, 'mes_venta': f.month, 'semana_venta': f.isocalendar()[1],
            'dia_semana': f.weekday(), 'estado_pedido': 'sale',
            'cantidad': float(c.get('cantidad') or 1), 'venta_bruta': bruta, 'venta_neta': neta,
            'costo_unitario': (float(pd.to_numeric(a['costo_unitario'], errors='coerce') or 0) if a is not None else 0),
            'costo_total': costo, 'margen_front': neta - costo, 'margen_final': neta - costo,
            'comision': _n(c.get('comision')), 'comision_pct': _n(c.get('comision_pct')),
            'logistica': 0, 'marketing': 0,  # el Envío CMR va como INGRESO aparte (abajo), no como logística
        })
        if a is not None:
            for col in _CMR_ATTR:
                if col in cols:
                    row[col] = a[col]
        filas.append(row)
        # INGRESO POR ENVÍO CMR (decisión Andrés 29-jul-2026): fila de ingreso separada.
        env = _n(c.get('envio_cmr'))
        if env:
            erow = {col: (0 if col in NUM else '') for col in cols}
            erow.update({
                'tipo_movimiento': 'Venta', 'canal': 'CMR', 'tipo_negocio': 'Fidelización',
                'sku': 'Delivery_007', 'producto': 'Envíos', 'categoria_macro': 'Envíos',
                'tipo_compra': 'Envío', 'estado_pedido': 'sale', 'pedido_marketplace': name,
                'fecha_venta': f.isoformat(), 'fecha_documento': f.isoformat(),
                'anio_venta': f.year, 'mes_venta': f.month, 'semana_venta': f.isocalendar()[1],
                'dia_semana': f.weekday(), 'cantidad': 1.0,
                'venta_bruta': env, 'venta_neta': env / 1.19,
                'margen_front': env / 1.19, 'margen_final': env / 1.19,
            })
            filas.append(erow)

    # filas de pedidos CMR sin par en el Drive
    sin_par = df.index[prod & ~df.index.isin(list(usados))]
    a_cmr = [i for i in sin_par if df.at[i, 'canal'] == 'CMR' or vb[i] == 0]    # regalos web a $0 y CMR sin par
    for i in a_cmr:
        costo = _n(pd.to_numeric(df.at[i, 'costo_total'], errors='coerce'))
        df.at[i, 'canal'] = 'CMR'; df.at[i, 'tipo_negocio'] = 'Fidelización'
        df.at[i, 'venta_bruta'] = 0; df.at[i, 'venta_neta'] = 0
        df.at[i, 'margen_front'] = -costo; df.at[i, 'margen_final'] = -costo
        for col in ('comision', 'comision_pct', 'logistica', 'marketing'):
            if col in cols:
                df.at[i, col] = 0
    env_cmr = (df['canal'] == 'CMR') & envio & venta                          # se rehace desde el Drive
    sacar = df.index.isin(list(usados)) | env_cmr
    keep = df[~sacar]
    cmr_new = pd.DataFrame(filas).reindex(columns=cols)
    for col in cols:
        try:
            cmr_new[col] = cmr_new[col].astype(df_mes[col].dtype)
        except (ValueError, TypeError):
            if pd.api.types.is_numeric_dtype(df_mes[col]):
                cmr_new[col] = pd.to_numeric(cmr_new[col], errors='coerce').fillna(0).astype(df_mes[col].dtype)
    out = pd.concat([keep, cmr_new], ignore_index=True)
    vbn = pd.to_numeric(cmr_new['venta_bruta'], errors='coerce').sum()
    print(f"   [CMR-rebuild] {len(usados)} filas con par en el Drive (por pedido+SKU {n_ref}, por fecha+SKU {n_fs}; "
          f"{n_sin} líneas del Drive sin fila en el RAW) → {len(cmr_new)} filas CMR (venta bruta ${vbn:,.0f}); "
          f"{len(a_cmr)} filas sin par a CMR con venta $0; {len(sin_par) - len(a_cmr)} con venta quedan en la web", flush=True)
    return out


def main():
    """Standalone: aplica CMR directo al ventas_mes_actual.parquet (sin Turso)."""
    if not CREDENTIALS.exists():
        print(f"[ERROR] {CREDENTIALS} no existe")
        sys.exit(1)
    mes_parquet = PROJECT_ROOT / 'data' / 'historico' / 'ventas_mes_actual.parquet'
    if not mes_parquet.exists():
        print(f"[ERROR] {mes_parquet} no existe")
        sys.exit(1)
    print(f"=== Enriquecer CMR en parquet — {datetime.now()} ===", flush=True)
    df = pd.read_parquet(mes_parquet)
    antes = float(pd.to_numeric(df['venta_bruta'], errors='coerce').fillna(0).sum())
    df = enriquecer_cmr_df(df)
    despues = float(pd.to_numeric(df['venta_bruta'], errors='coerce').fillna(0).sum())
    df.to_parquet(mes_parquet, index=False)
    print(f"[OK] {mes_parquet.name}: venta bruta {antes:,.0f} -> {despues:,.0f} (+{despues-antes:,.0f})", flush=True)


def _main_turso_legacy():
    if not URL or not TOKEN:
        print("[ERROR] LIBSQL_URL/LIBSQL_AUTH_TOKEN faltan")
        sys.exit(1)
    if not CREDENTIALS.exists():
        print(f"[ERROR] {CREDENTIALS} no existe")
        sys.exit(1)

    print(f"=== Sync CMR ventas — {datetime.now()} ===")
    print(f"   Modo: {'DRY_RUN (sin UPDATE)' if DRY_RUN else 'EJECUCION REAL (UPDATE)'}", flush=True)

    df_cmr = cargar_cmr_sheet()

    # Cargar processed_cmr_names para filtrar a forward-only (no re-procesar lo viejo).
    # Si el archivo no existe (primera corrida), procesa todo.
    processed_path = OUT_DIR / 'processed_cmr_names.json'
    processed_names = set()
    if processed_path.exists():
        try:
            processed_names = set(json.load(open(processed_path, encoding='utf-8')))
            print(f"\n   Procesados previamente: {len(processed_names)} cmr_names (forward-only mode)", flush=True)
        except Exception:
            pass
    df_cmr_nuevos = df_cmr[~df_cmr['cmr_name'].isin(processed_names)].copy()
    print(f"   Filas nuevas a procesar: {len(df_cmr_nuevos)} (de {len(df_cmr)} en sheet)", flush=True)
    if df_cmr_nuevos.empty:
        print(f"\n[OK] Nada nuevo que procesar. Saliendo.")
        return
    df_cmr = df_cmr_nuevos

    # Candidatos: web bruta=0 (CMR no marcadas) + CMR ya existentes (para refresh de margen).
    # venta_bruta=0 es el marker tipico de CMR (pago lo procesa CMR, no la web).
    print(f"\n[2] Cargando candidatos Turso (web bruta=0 + CMR existentes desde {CUTOFF_FECHA})...", flush=True)
    res = _q(f"""
        SELECT rowid, pedido, sku, fecha_venta, canal, venta_bruta, tipo_negocio, documento, costo_total
        FROM ventas
        WHERE (
            (canal IN ('UnionX web', 'Shopify', 'Lhotse web', 'Simplit web') AND venta_bruta = 0)
            OR (canal = 'CMR' AND tipo_negocio = 'Fidelización')
          )
          AND fecha_venta >= '{CUTOFF_FECHA}'
          AND tipo_movimiento = 'Venta'
        ORDER BY fecha_venta, pedido, sku
    """)
    candidatos_rows = res.get('rows', [])
    candidatos = []
    for r in candidatos_rows:
        candidatos.append({
            'rowid': int(_v(r, 0)),
            'pedido': _v(r, 1),
            'sku': _v(r, 2),
            'fecha_venta': _v(r, 3),
            'canal': _v(r, 4),
            'venta_bruta': float(_v(r, 5) or 0),
            'tipo_negocio': _v(r, 6),
            'documento': _v(r, 7),
            'costo_total': float(_v(r, 8) or 0),
        })
    print(f"   {len(candidatos)} candidatos en Turso (web bruta=0 + CMR existentes)", flush=True)

    # Index candidatos por (fecha, sku) -> lista ordenada
    cand_idx = defaultdict(list)
    for c in candidatos:
        key = (c['fecha_venta'], c['sku'])
        cand_idx[key].append(c)

    # Matching greedy: por cada CMR row, asigno primer candidato disponible
    print(f"\n[3] Matching CMR sheet vs Turso candidatos...", flush=True)
    matches = []
    no_match = []
    asignados = set()  # rowids ya usados

    for _, cmr in df_cmr.iterrows():
        fecha = cmr['fecha'].isoformat()
        sku = cmr['sku']
        key = (fecha, sku)
        candidatos_key = cand_idx.get(key, [])
        # Primer no asignado
        chosen = None
        for c in candidatos_key:
            if c['rowid'] not in asignados:
                chosen = c
                break
        if chosen:
            asignados.add(chosen['rowid'])
            matches.append({
                'cmr_name': cmr['cmr_name'],
                'cmr_fecha': fecha,
                'sku': sku,
                'turso_rowid': chosen['rowid'],
                'turso_pedido': chosen['pedido'],
                'turso_canal_actual': chosen['canal'],
                'turso_doc': chosen['documento'],
                'turso_costo_total': chosen['costo_total'],
                'venta_bruta_cmr': cmr['venta_bruta'],
                'venta_neta_cmr': cmr['venta_neta'],
                'comision_cmr': cmr['comision'],
                'comision_pct_cmr': cmr['comision_pct'],
                'envio_cmr': cmr['envio_cmr'],
            })
        else:
            no_match.append({
                'cmr_name': cmr['cmr_name'],
                'cmr_fecha': fecha,
                'sku': sku,
                'razon': 'sin candidato Turso' if not candidatos_key else 'todos candidatos asignados',
            })

    print(f"   Matched: {len(matches)}/{len(df_cmr)}", flush=True)
    print(f"   Sin match: {len(no_match)}", flush=True)

    if no_match:
        print(f"\n[4] Top 10 sin match:", flush=True)
        for nm in no_match[:10]:
            print(f"   {nm['cmr_name']} | {nm['cmr_fecha']} | {nm['sku']} | {nm['razon']}", flush=True)

    # UPDATE Turso si no DRY_RUN
    ok_names = set()
    if matches and not DRY_RUN:
        print(f"\n[5] Ejecutando UPDATE en Turso ({len(matches)} filas)...", flush=True)
        ok_count = 0
        for i, m in enumerate(matches, 1):
            bruta = float(m['venta_bruta_cmr'] or 0)
            neta = float(m['venta_neta_cmr'] or 0)
            costo = float(m.get('turso_costo_total') or 0)
            margen_front = neta - costo
            # margen_final = margen_front - comision - logistica - marketing
            # Como ponemos comision=0, logistica=0, marketing=0 -> margen_final = margen_front
            margen_final = margen_front
            rowid = int(m['turso_rowid'])
            update_sql = (
                f"UPDATE ventas SET "
                f"canal = 'CMR', "
                f"tipo_negocio = 'Fidelización', "
                f"venta_bruta = {bruta}, "
                f"venta_neta = {neta}, "
                f"margen_front = {margen_front}, "
                f"margen_final = {margen_final}, "
                f"comision = 0, "
                f"comision_pct = 0, "
                f"logistica = 0 "
                f"WHERE rowid = {rowid}"
            )
            try:
                _q(update_sql)
                ok_count += 1
                ok_names.add(m['cmr_name'])
            except Exception as e:
                print(f"   [FAIL] {m['cmr_name']}: {str(e)[:80]}", flush=True)
                continue
            if i % 25 == 0:
                print(f"   ... {i}/{len(matches)} UPDATEs aplicados", flush=True)
        print(f"   ✓ UPDATE completado: {ok_count}/{len(matches)} OK", flush=True)

        # Persistir el set de procesados (forward-only mode)
        all_processed = processed_names | ok_names
        with open(processed_path, 'w', encoding='utf-8') as f:
            json.dump(sorted(all_processed), f, indent=2)
        print(f"   Procesados acumulados: {len(all_processed)} cmr_names guardados en {processed_path.name}", flush=True)
    elif matches and DRY_RUN:
        print(f"\n[5] DRY_RUN: NO se ejecuta UPDATE. Set DRY_RUN=0 para aplicar.", flush=True)

    # Persistir auditoria
    df_matches = pd.DataFrame(matches)
    if not df_matches.empty:
        out_p = OUT_DIR / 'cmr_matches.parquet'
        df_matches.to_parquet(out_p, compression='zstd', compression_level=9, index=False)
        print(f"\n[6] {out_p.name}: {len(df_matches):,} filas (auditoria)", flush=True)

    resumen = {
        'generado_en': datetime.now().isoformat(),
        'modo': 'DRY_RUN' if DRY_RUN else 'UPDATE',
        'cmr_filas_sheet': len(df_cmr),
        'matched': len(matches),
        'no_match': len(no_match),
        'sample_no_match': no_match[:20],
        'total_venta_bruta_cmr': float(sum(m['venta_bruta_cmr'] or 0 for m in matches)),
        'total_comision_cmr': float(sum(m['comision_cmr'] or 0 for m in matches)),
    }
    with open(OUT_DIR / 'cmr_resumen.json', 'w', encoding='utf-8') as f:
        json.dump(resumen, f, indent=2, default=str)

    print(f"\n[OK] Sync CMR completado")
    print(f"   Venta CMR bruta total: ${resumen['total_venta_bruta_cmr']/1e6:.2f}M")
    print(f"   Comisión CMR total: ${resumen['total_comision_cmr']/1e6:.2f}M")


if __name__ == '__main__':
    main()
