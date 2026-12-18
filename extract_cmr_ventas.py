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


WEB_CANALES = ['UnionX web', 'Shopify', 'Lhotse web', 'Simplit web']


def _es_envio(df: pd.DataFrame) -> pd.Series:
    e = df['sku'].astype(str).str.contains('elivery|nvio', case=False, na=False)
    if 'es_despacho' in df.columns:
        e = e | df['es_despacho'].map(lambda v: str(v).strip().lower() in ('true', '1', 'si', 'sí'))
    return e


def _reparto_copago(costo_web: float, vn_web: float, costo_cmr: float, neta_canje: float):
    """Copago (16-dic-2026). El canje del Sheet y el copago en plata de la web son dos pagos de la MISMA unidad: el costo
    de esa unidad (lo que hoy está en la fila web + lo que ya tenga la fila CMR) se reparte en proporción a la venta neta
    de cada pago, así las dos filas quedan con el mismo margen %. Antes el canje entraba con costo $0 y la web cargaba
    el costo entero contra el copago (nov-2026: 45 líneas, $525.524 de costo en la web). Idempotente: el pozo de costo
    es la suma de las dos filas. Devuelve (costo_cmr, costo_web)."""
    pool = float(costo_web) + float(costo_cmr)
    tot = float(neta_canje) + float(vn_web)
    share = float(neta_canje) / tot if tot > 0 else 1.0
    return pool * share, pool * (1 - share)


MARCA_COPAGO = 'copago CMR'


def _copago_marcado(df: pd.DataFrame, j) -> bool:
    return 'fuente_comision' in df.columns and MARCA_COPAGO in str(df.at[j, 'fuente_comision'] or '')


def _copago_web(df: pd.DataFrame, j, neta_canje: float, costo_par: float, log_par: float):
    """Reparte costo y logística de la fila web de copago j con el canje (16-dic-2026). Modifica la fila web en el lugar
    y devuelve (costo_cmr, logistica_cmr, costo_movido).
    · Costo: pozo = costo de la fila web + costo que ya tenga la fila CMR pareada; se reparte por venta neta.
    · Logística: el pedido tiene UN despacho y su tarifario quedó entero en la fila web (la única con venta). Antes la
      fila CMR además recibía el 13,7 % de la regla → doble logística (nov-2026: 45 pedidos). Ahora el tarifario se
      reparte igual que el costo; la fila CMR recibe 0 solo si la web no trae logística (y la regla pone el 13,7 %).
    Idempotente: la fila web queda marcada; en una segunda pasada el pozo vuelve a ser la suma de las dos filas."""
    marcado = _copago_marcado(df, j)
    g = lambda c: _n(pd.to_numeric(df.at[j, c], errors='coerce')) if c in df.columns else 0.0
    c_w, vn_w, l_w, q_w = g('costo_total'), g('venta_neta'), g('logistica'), (g('cantidad') or 1.0)
    costo_cmr, c_web = _reparto_copago(c_w, vn_w, costo_par, neta_canje)
    if l_w > 0:
        log_cmr, l_web = _reparto_copago(l_w, vn_w, (log_par if marcado else 0.0), neta_canje)
    else:
        log_cmr, l_web = 0.0, l_w
    df.at[j, 'costo_total'] = c_web
    if 'costo_unitario' in df.columns:
        df.at[j, 'costo_unitario'] = c_web / q_w
    if 'logistica' in df.columns:
        df.at[j, 'logistica'] = l_web
    df.at[j, 'margen_front'] = vn_w - c_web
    df.at[j, 'margen_final'] = vn_w - c_web - g('comision') - l_web - g('marketing')
    if 'fuente_comision' in df.columns and not marcado:
        f0 = str(df.at[j, 'fuente_comision'] or '')
        df.at[j, 'fuente_comision'] = (f0 + f'·{MARCA_COPAGO} (costo y logística repartidos con el canje)').lstrip('·')
    return costo_cmr, log_cmr, c_w - c_web


MARCA_REPARTO = 'reparto CMR por precio'


def _repartir_por_precio(df: pd.DataFrame, df_cmr: pd.DataFrame, log_pct_cmr=None, verbose: bool = True) -> pd.DataFrame:
    """4.ª pasada · REPARTO POR PRECIO (18-dic-2026; propuesta de Martín Novoa del 17-dic, OK de Andrés 18-dic).
    La Base CMR trae UN SKU por pedido, pero el canje puede cubrir varios productos del pedido:
      · gift card («Gift card $X»): Shopify reparte el descuento entre TODAS las líneas en proporción a su precio, así que
        el copago de cada línea es proporcional a su precio (LH21327: collar $5.520 y maleta $29.460 = 15,8 % y 84,2 %, igual
        que $14.990 y $79.990). Antes todo el monto CMR quedaba en la línea del SKU de la Base (LH21336: +$48.401) y las
        otras líneas quedaban en la web con su copago y su costo entero (−$34.458 en el mismo pedido).
      · cupón de producto: el canje cubre la línea del producto y las líneas a $0 del pedido (2.ª botella del pack, 2.º vaso).
        Además la Base a veces trae el SKU de OTRO producto del pedido, comprado a precio lleno (nov-2026 SH14030: la Base
        dice 1629726091782, pagado $19.890; el secaplatos del cupón está en la web a $300).
    Regla, por pedido de la Base con monto: cada línea de producto del pedido es una «línea del canje» (una fila web con
    copago y su complemento CMR son UNA línea, con su costo y logística juntos). Participan: con gift card, todas; con cupón
    de producto, las que ya son CMR (líneas a $0) y las web cuyo copago neto queda bajo su costo (una línea a precio lleno
    no queda bajo costo y no se toca; si tenía complemento por el SKU de la Base, se deshace). Venta, venta neta y comisión
    CMR del pedido se reparten entre las que participan según el precio: el copago neto si todas lo tienen (es proporcional
    al precio), si no el costo. Cada línea web queda con su complemento CMR (cantidad 0: la unidad ya está en la fila web) y
    su costo y logística se reparten entre las dos por venta neta, como _copago_web. Total CMR del pedido = Base al peso;
    la venta web no cambia. Idempotente.
    log_pct_cmr: solo para corregir meses ya cerrados (las reglas ya corrieron): ajusta la logística de las filas CMR que
    son líneas propias en log_pct_cmr % de la variación de su venta neta. En el mes vivo y en el rebuild va None (esas
    filas llegan con logística 0 y la regla CMR pone el 13,7 % después)."""
    if df is None or df.empty or df_cmr is None or df_cmr.empty or 'pedido_marketplace' not in df.columns:
        return df
    b = df_cmr.copy()
    b['_nm'] = b['cmr_name'].astype(str).str.strip()
    b['_vn'] = b['venta_neta'].apply(_n); b['_vb'] = b['venta_bruta'].apply(_n); b['_co'] = b['comision'].apply(_n)
    b['_gf'] = (b['cupon'].astype(str).str.lower().str.contains('gift card', regex=False)
                if 'cupon' in b.columns else False)
    tot = b.groupby('_nm').agg(N=('_vn', 'sum'), B=('_vb', 'sum'), C=('_co', 'sum'), gift=('_gf', 'any'))
    tot = tot[tot['N'] > 0]
    df = df.copy()
    pm = df['pedido_marketplace'].astype(str).str.strip()
    sk = df['sku'].astype(str).str.strip()
    can = df['canal'].astype(str)
    venta_m = df['tipo_movimiento'].astype(str) == 'Venta'
    envio = _es_envio(df)
    prod = venta_m & ~envio & (can.isin(WEB_CANALES) | (can == 'CMR')) & pm.isin(tot.index)
    if not prod.any():
        return df
    tiene = lambda c: c in df.columns
    g = lambda i, c: _n(pd.to_numeric(df.at[i, c], errors='coerce')) if tiene(c) else 0.0
    fuente = lambda i: str(df.at[i, 'fuente_comision'] or '') if tiene('fuente_comision') else ''

    def _poner(i, **vals):
        for c, v in vals.items():
            if tiene(c):
                df.at[i, c] = v

    def _margen(i):
        mf = g(i, 'venta_neta') - g(i, 'costo_total')
        _poner(i, margen_front=mf, margen_final=mf - g(i, 'comision') - g(i, 'logistica') - g(i, 'marketing'))
        vn = g(i, 'venta_neta')
        _poner(i, comision_pct=(g(i, 'comision') / vn * 100) if vn else 0.0)

    nuevas, quitar = [], []
    n_ped = n_lin = n_desh = 0
    c_mov = 0.0
    sig = int(df.index.max()) + 1 if len(df) else 0
    for p, idx in df.index[prod].groupby(pm[prod]).items():
        rows = list(idx)
        W = [i for i in rows if can[i] in WEB_CANALES and g(i, 'venta_neta') > 0]
        R = [i for i in rows if can[i] == 'CMR']
        # complemento de cada fila web con copago: la fila CMR del mismo SKU (primero las ya marcadas como complemento)
        libres = sorted(R, key=lambda i: 0 if ('copago' in fuente(i) or MARCA_REPARTO in fuente(i)) else 1)
        comp = {}
        for j in W:
            if _copago_marcado(df, j):
                k = next((i for i in libres if sk[i] == sk[j]), None)
                if k is not None:
                    comp[j] = k
                    libres.remove(k)
        U = [dict(j=j, i=comp.get(j), v=g(j, 'venta_neta'),
                  c=g(j, 'costo_total') + (g(comp[j], 'costo_total') if j in comp else 0.0),
                  l=g(j, 'logistica') + (g(comp[j], 'logistica') if j in comp else 0.0)) for j in W]
        U += [dict(j=None, i=i, v=0.0, c=g(i, 'costo_total'), l=g(i, 'logistica')) for i in libres]
        gift = bool(tot.at[p, 'gift'])
        part = [u for u in U if gift or u['j'] is None or u['v'] < u['c'] - 0.5]
        if not part:
            continue
        N, B, C = float(tot.at[p, 'N']), float(tot.at[p, 'B']), float(tot.at[p, 'C'])
        # comisión de más en las filas CMR (meses cerrados: la regla de envíos les pasó la comisión de pasarela del envío
        # web) → vuelve a la web del pedido
        exceso = sum(g(i, 'comision') for i in R) - C
        w = [u['v'] for u in part] if all(u['v'] > 0 for u in part) else [max(u['c'], 0.0) for u in part]
        sw = sum(w)
        if sw <= 0:
            w, sw = [1.0] * len(part), float(len(part))
        q_libre = 0.0
        for u in U:                       # líneas que no participan: se deshace su complemento (precio lleno)
            if any(u is x for x in part) or u['j'] is None or u['i'] is None:
                continue
            j, k = u['j'], u['i']
            q_libre += g(k, 'cantidad')
            _poner(j, costo_total=u['c'], logistica=u['l'],
                   costo_unitario=u['c'] / (g(j, 'cantidad') or 1.0))
            if tiene('fuente_comision'):
                df.at[j, 'fuente_comision'] = re.sub(r'·?copago CMR \([^)]*\)', '', fuente(j)).strip('·')
            _margen(j)
            quitar.append(k)
            n_desh += 1
        for u, wk in zip(part, w):
            s = wk / sw
            n_k, b_k, c_k = N * s, B * s, C * s
            if u['j'] is None:            # fila CMR que es línea propia (a $0 en la web)
                i = u['i']
                if log_pct_cmr is not None:
                    _poner(i, logistica=max(0.0, g(i, 'logistica') + log_pct_cmr / 100.0 * (n_k - g(i, 'venta_neta'))))
                _poner(i, venta_bruta=b_k, venta_neta=n_k, comision=c_k)
                _margen(i)
            else:                         # fila web con copago + su complemento CMR
                j, k, v = u['j'], u['i'], u['v']
                share = n_k / (n_k + v) if (n_k + v) > 0 else 0.0
                c_cmr, l_cmr = u['c'] * share, u['l'] * share
                c_mov += c_cmr - (g(k, 'costo_total') if k is not None else 0.0)
                _poner(j, costo_total=u['c'] - c_cmr, logistica=u['l'] - l_cmr,
                       costo_unitario=(u['c'] - c_cmr) / (g(j, 'cantidad') or 1.0))
                if tiene('fuente_comision') and not _copago_marcado(df, j):
                    df.at[j, 'fuente_comision'] = (fuente(j) + f'·{MARCA_COPAGO} ({MARCA_REPARTO})').lstrip('·')
                _margen(j)
                if k is None:
                    row = df.loc[j].to_dict()
                    row.update({'canal': 'CMR', 'tipo_negocio': 'Fidelización', 'cantidad': 0.0, 'costo_unitario': 0.0,
                                'venta_bruta': b_k, 'venta_neta': n_k, 'costo_total': c_cmr, 'comision': c_k,
                                'comision_pct': (c_k / n_k * 100) if n_k else 0.0, 'logistica': l_cmr, 'marketing': 0.0,
                                'margen_front': n_k - c_cmr, 'margen_final': n_k - c_cmr - c_k - l_cmr,
                                'fuente_comision': f'canje CMR · {MARCA_REPARTO}'})
                    if tiene('_line_id'):
                        row['_line_id'] = f'CMR-REP-{p}-{j}'
                    if q_libre:           # la unidad de la Base que tenía un complemento deshecho
                        row['cantidad'] = q_libre
                        q_libre = 0.0
                    nuevas.append((sig, row))
                    sig += 1
                else:
                    q_k = g(k, 'cantidad')
                    _poner(k, venta_bruta=b_k, venta_neta=n_k, comision=c_k, costo_total=c_cmr, logistica=l_cmr,
                           costo_unitario=(c_cmr / q_k) if q_k else 0.0)
                    _margen(k)
            n_lin += 1
        if exceso > 0.5:
            dest = W or [i for i in df.index[(pm == p) & venta_m & envio & can.isin(WEB_CANALES)]]
            if dest:
                vv = [max(g(i, 'venta_neta'), 0.0) for i in dest]
                svv = sum(vv) or float(len(dest))
                for i, x in zip(dest, vv):
                    _poner(i, comision=g(i, 'comision') + exceso * ((x / svv) if sum(vv) else 1.0 / len(dest)))
                    _margen(i)
        n_ped += 1
    if quitar:
        df = df.drop(index=quitar)
    if nuevas:
        nd = pd.DataFrame([r for _, r in nuevas], index=[k for k, _ in nuevas]).reindex(columns=df.columns)
        for c in df.columns:
            try:
                nd[c] = nd[c].astype(df[c].dtype)
            except (ValueError, TypeError):
                pass
        df = pd.concat([df, nd])
    if verbose and n_ped:
        print(f"   [CMR] reparto por precio: {n_ped} pedidos, {n_lin} líneas del canje ({len(nuevas)} complementos CMR "
              f"nuevos, {n_desh} complementos de líneas a precio lleno deshechos); costo movido de la web al canje "
              f"${c_mov:,.0f}", flush=True)
    return df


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

    Candidatos: (canal web con venta_bruta=0, o ya CMR) AND tipo_movimiento='Venta', sin líneas de envío.
    Match greedy por (pedido_marketplace, sku) contra el Google Sheet CMR; respaldo (fecha_venta, sku) solo si el pedido
    del Sheet no está en el RAW. Comisión = la real del Sheet. Tercera pasada (16-dic-2026): canje con copago en la web
    (fila web con venta del mismo pedido y SKU) → fila CMR con la venta del Sheet; costo y logística repartidos.
    Cuarta pasada (18-dic-2026): el monto CMR del pedido se reparte por precio entre los productos que cubre el canje.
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
    web = df['canal'].isin(WEB_CANALES)
    tv = (df.get('tipo_movimiento') == 'Venta')
    envio_m = _es_envio(df)
    # Candidatas: web a $0 y (16-dic-2026) filas que ya son CMR → la función queda idempotente (re-aplicarla sobre un
    # parquet ya enriquecido da lo mismo). Sin líneas de envío.
    cand_mask = tv & ~envio_m & ((web & (vb == 0)) | (df['canal'] == 'CMR'))

    # Índices de candidatos. Llave PRIMARIA robusta: (pedido_marketplace, sku) — el
    # 'Name' (#20xxx) del Sheet CMR == pedido_marketplace del pedido web espejo, y NO
    # depende de la fecha (que en el Sheet suele venir corrida 1-2 días). Fallback:
    # (fecha, sku) SOLO para filas cuyo pedido_marketplace no está en el Sheet (16-dic-2026: antes el respaldo podía
    # tomar la línea a $0 de OTRO pedido canjeado con el mismo SKU y fecha).
    tiene_pm = 'pedido_marketplace' in df.columns
    nombres_sheet = {str(x).strip() for x in df_cmr['cmr_name'] if str(x).strip()}
    cand_ref = defaultdict(list)
    cand_idx = defaultdict(list)
    for i in df.index[cand_mask]:
        sku_i = str(df.at[i, 'sku']).strip()
        ref = str(df.at[i, 'pedido_marketplace']).strip() if tiene_pm else ''
        if ref and ref in nombres_sheet:
            cand_ref[(ref, sku_i)].append(i)
        else:
            cand_idx[(fv[i], sku_i)].append(i)

    log_antes = {}   # logística que traía la fila antes de pasar a CMR (la usa el reparto de copago en una 2.ª pasada)

    def _aplicar(i, cmr):
        costo = _n(pd.to_numeric(df.at[i, 'costo_total'], errors='coerce'))
        log_antes[i] = _n(pd.to_numeric(df.at[i, 'logistica'], errors='coerce')) if 'logistica' in df.columns else 0.0
        neta = _n(cmr['venta_neta']); bruta = _n(cmr['venta_bruta'])
        # Comisión real del Sheet (16-dic-2026): antes 0 y la regla ponía 15 %; en nov–dic el Sheet trae 20–30 %.
        com = _n(cmr.get('comision'))
        df.at[i, 'canal'] = 'CMR'; df.at[i, 'tipo_negocio'] = 'Fidelización'
        df.at[i, 'venta_bruta'] = bruta; df.at[i, 'venta_neta'] = neta
        df.at[i, 'margen_front'] = neta - costo; df.at[i, 'margen_final'] = neta - costo - com
        df.at[i, 'comision'] = com; df.at[i, 'comision_pct'] = (com / neta * 100) if neta else 0
        df.at[i, 'logistica'] = 0
        return bruta

    asignados, n, total, n_ref, n_fs = set(), 0, 0.0, 0, 0
    asignado_de = {}   # línea del Sheet → fila del df
    pms_df = set(df['pedido_marketplace'].astype(str).str.strip()) if tiene_pm else set()
    for k, cmr in df_cmr.iterrows():
        sku = str(cmr['sku']).strip()
        nombre = str(cmr.get('cmr_name', '')).strip()
        cands = [(i, 'ref') for i in cand_ref.get((nombre, sku), []) if i not in asignados]
        # fallback fecha+sku SOLO si el pedido del Sheet no está en el RAW (si está, su par es por pedido o por copago)
        if not cands and nombre not in pms_df:
            cands = [(i, 'fs') for i in cand_idx.get((cmr['fecha'].isoformat(), sku), []) if i not in asignados]
        for i, origen in cands:
            total += _aplicar(i, cmr); asignados.add(i); n += 1
            n_ref += origen == 'ref'; n_fs += origen == 'fs'
            asignado_de[k] = i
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

    # Tercera pasada · COPAGO (16-dic-2026): canje cuyo producto la web cobró en parte (fila web con venta > 0 del mismo
    # pedido y SKU; ej. Savannah $84.990 de canje + $8.000 en plata). Antes NO entraba en vivo (solo se buscaban filas a $0):
    # dic-2026 al 16: 35 canjes, $1,73 MM bruto fuera del RAW hasta el freeze. Ahora el canje entra como fila CMR con la venta
    # y la comisión del Sheet, y costo y logística de la unidad se reparten entre canje y copago (_copago_web). La fila web
    # conserva su copago. No se toca: fila web con otra cantidad que el canje, ni una fila web con venta cuando el canje ya
    # tiene su propia unidad con costo (es otra unidad comprada aparte).
    if tiene_pm:
        pm_s = df['pedido_marketplace'].astype(str).str.strip()
        sku_s = df['sku'].astype(str).str.strip()
        vb_now = pd.to_numeric(df['venta_bruta'], errors='coerce').fillna(0)
        cop_mask = (df['canal'].isin(WEB_CANALES) & (df['tipo_movimiento'] == 'Venta') & ~_es_envio(df)
                    & (vb_now != 0) & pm_s.isin(nombres_sheet))
        cop_idx = defaultdict(list)
        for j in df.index[cop_mask]:
            cop_idx[(pm_s[j], sku_s[j])].append(j)
        nuevas, usados_cop, n_cop, n_qty, n_aparte, c_mov = [], set(), 0, 0, 0, 0.0
        for k, cmr in df_cmr.iterrows():
            neta = _n(cmr['venta_neta'])
            if neta <= 0:
                continue
            key = (str(cmr.get('cmr_name', '')).strip(), str(cmr['sku']).strip())
            j = next((x for x in cop_idx.get(key, []) if x not in usados_cop), None)
            if j is None:
                continue
            q_c = _n(cmr.get('cantidad')) or 1.0
            q_w = _n(pd.to_numeric(df.at[j, 'cantidad'], errors='coerce')) or 1.0
            if abs(q_w - q_c) > 1e-9:
                n_qty += 1
                continue
            i = asignado_de.get(k)
            c_i = _n(pd.to_numeric(df.at[i, 'costo_total'], errors='coerce')) if i is not None else 0.0
            if i is not None and c_i > 0 and not _copago_marcado(df, j):
                n_aparte += 1          # el canje ya tiene su unidad con costo: la fila web es otra unidad
                continue
            usados_cop.add(j)
            c_cmr, l_cmr, mov = _copago_web(df, j, neta, c_i, log_antes.get(i, 0.0) if i is not None else 0.0)
            c_mov += mov
            bruta = _n(cmr['venta_bruta']); com = _n(cmr.get('comision'))
            if i is not None:          # la fila CMR ya existe (canje a costo 0 o 2.ª pasada): solo se rehace el reparto
                df.at[i, 'costo_total'] = c_cmr
                if 'costo_unitario' in df.columns:
                    df.at[i, 'costo_unitario'] = c_cmr / q_c
                df.at[i, 'logistica'] = l_cmr
                df.at[i, 'margen_front'] = neta - c_cmr
                df.at[i, 'margen_final'] = neta - c_cmr - com - l_cmr
            else:
                row = df.loc[j].to_dict()
                row.update({'canal': 'CMR', 'tipo_negocio': 'Fidelización', 'venta_bruta': bruta, 'venta_neta': neta,
                            'cantidad': q_c, 'costo_total': c_cmr, 'costo_unitario': c_cmr / q_c,
                            'margen_front': neta - c_cmr, 'margen_final': neta - c_cmr - com - l_cmr,
                            'comision': com, 'comision_pct': (com / neta * 100) if neta else 0,
                            'logistica': l_cmr, 'marketing': 0, 'fuente_comision': 'canje CMR con copago (costo repartido)'})
                if '_line_id' in df.columns:   # id propio: el dedup por _line_id no debe juntarla con la fila web
                    row['_line_id'] = f"CMR-COP-{key[0]}-{k}"
                nuevas.append(row)
            n_cop += 1
        if nuevas:
            nd = pd.DataFrame(nuevas).reindex(columns=df.columns)
            for c in df.columns:
                try:
                    nd[c] = nd[c].astype(df[c].dtype)
                except (ValueError, TypeError):
                    pass
            df = pd.concat([df, nd], ignore_index=True)
        if n_cop or n_qty or n_aparte:
            print(f"   [CMR] copago: {n_cop} canjes con copago en la web ({len(nuevas)} filas CMR nuevas, venta bruta "
                  f"+${sum(r['venta_bruta'] for r in nuevas):,.0f}); costo movido de la web al canje ${c_mov:,.0f}"
                  + (f"; [WARN] {n_qty} con distinta cantidad en la web, sin tocar" if n_qty else '')
                  + (f"; {n_aparte} filas web con venta son otra unidad (el canje ya tiene costo), sin tocar" if n_aparte else ''),
                  flush=True)
    # Cuarta pasada · REPARTO POR PRECIO (18-dic-2026): el monto CMR del pedido se reparte entre los productos que cubre
    # el canje (gift card: todos; cupón de producto: líneas a $0 y web bajo costo). Ver _repartir_por_precio.
    try:
        df = _repartir_por_precio(df, df_cmr)
    except Exception as e:   # no debe tumbar el enriquecimiento: sin esta pasada queda como antes
        print(f"   [CMR][WARN] reparto por precio no aplicado: {type(e).__name__}: {str(e)[:100]}", flush=True)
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
         Una línea del Drive sin fila en el RAW entra con costo 0, salvo COPAGO (16-dic-2026): si una fila web con venta
         del mismo pedido y SKU trae la unidad, costo y logística se reparten entre canje y copago por venta neta.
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

    # COPAGO (16-dic-2026): fila web con venta > 0 del mismo pedido y SKU que una línea del Drive. El costo de la unidad
    # está entero en esa fila web (la línea del Drive entraba con costo 0: nov-2026, 45 líneas, $525.524 de costo en las
    # webs). Ahora el costo se reparte entre canje y copago en proporción a la venta neta de cada pago.
    cop_idx = {}
    for i in df.index[prod & web & (vb != 0)]:
        cop_idx.setdefault((pm[i], sku_s[i]), []).append(i)
    pms_df = set(pm)
    NUM = set(c for c in cols if pd.api.types.is_numeric_dtype(df_mes[c]))
    usados, filas, n_ref, n_fs, n_sin = set(), [], 0, 0, 0
    usados_cop, n_cop, n_qty, n_aparte, c_mov = set(), 0, 0, 0, 0.0
    for _, c in cmr.iterrows():
        f = c['fecha']; name = str(c['cmr_name']).strip(); sku = str(c['sku']).strip()
        i = next((k for k in por_ref.get((name, sku), []) if k not in usados), None)
        if i is not None:
            n_ref += 1
        elif name not in pms_df:   # respaldo fecha+SKU solo si el pedido del Drive no está en el RAW
            i = next((k for k in por_fs.get((f.isoformat(), sku), []) if k not in usados), None)
            n_fs += i is not None
        a = df.loc[i] if i is not None else None
        if i is not None:
            usados.add(i)
        else:
            n_sin += 1
        neta = _n(c['venta_neta']); bruta = _n(c['venta_bruta'])
        costo = _n(pd.to_numeric(a['costo_total'], errors='coerce')) if a is not None else 0.0
        j = next((x for x in cop_idx.get((name, sku), []) if x not in usados_cop), None) if neta > 0 else None
        log_cmr = 0.0      # 0 → la regla pone el 13,7 % (margen_final_reglas, modo si_vacio)
        if j is not None:
            q_c = float(c.get('cantidad') or 1)
            q_w = _n(pd.to_numeric(df.at[j, 'cantidad'], errors='coerce')) or 1.0
            if abs(q_w - q_c) > 1e-9:
                n_qty += 1
            elif a is not None and costo > 0 and not _copago_marcado(df, j):
                n_aparte += 1      # el canje ya tiene su unidad con costo: la fila web es otra unidad comprada aparte
            else:
                usados_cop.add(j)
                l_a = _n(pd.to_numeric(a['logistica'], errors='coerce')) if (a is not None and 'logistica' in cols) else 0.0
                costo, log_cmr, mov = _copago_web(df, j, neta, costo, l_a)
                c_mov += mov; n_cop += 1
                if a is None:
                    a = df.loc[j]      # atributos (bodega, categoría, marca…) del producto pagado en la web
        row = {col: (0 if col in NUM else '') for col in cols}
        row.update({
            'tipo_movimiento': 'Venta', 'canal': 'CMR', 'tipo_negocio': 'Fidelización',
            'pedido': (str(a['pedido']) if a is not None else name), 'pedido_marketplace': name,
            'sku': sku, 'fecha_venta': f.isoformat(), 'fecha_documento': f.isoformat(),
            'anio_venta': f.year, 'mes_venta': f.month, 'semana_venta': f.isocalendar()[1],
            'dia_semana': f.weekday(), 'estado_pedido': 'sale',
            'cantidad': float(c.get('cantidad') or 1), 'venta_bruta': bruta, 'venta_neta': neta,
            'costo_unitario': costo / float(c.get('cantidad') or 1),
            'costo_total': costo, 'margen_front': neta - costo, 'margen_final': neta - costo,
            'comision': _n(c.get('comision')), 'comision_pct': _n(c.get('comision_pct')),
            'logistica': log_cmr, 'marketing': 0,  # el Envío CMR va como INGRESO aparte (abajo), no como logística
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
    if n_cop or n_qty or n_aparte:
        print(f"   [CMR-rebuild] copago: {n_cop} canjes con copago en la web; costo movido de la web al canje ${c_mov:,.0f}"
              + (f"; [WARN] {n_qty} con distinta cantidad en la web, sin tocar" if n_qty else '')
              + (f"; {n_aparte} filas web con venta son otra unidad (el canje ya tiene costo), sin tocar" if n_aparte else ''),
              flush=True)
    # Reparto por precio (18-dic-2026): igual que en el mes vivo. Las filas CMR que son líneas propias salen de aquí con
    # logística 0 y la regla CMR les pone el 13,7 % después (extract_congelar_mes corre las reglas tras el rebuild).
    try:
        out = _repartir_por_precio(out, cmr)
    except Exception as e:
        print(f"   [CMR-rebuild][WARN] reparto por precio no aplicado: {type(e).__name__}: {str(e)[:100]}", flush=True)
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
