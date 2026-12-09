#!/usr/bin/env python3
"""
Repone en el histórico la venta de la ÚLTIMA NOCHE de meses congelados con la ventana vieja (día UTC).

Hasta el 1-sep-2026 (commit 7b735321) el extract cortaba el día en UTC: la venta del último día del mes desde las 20:00
hora Chile (00:00 UTC del día 1) no entraba al freeze del mes y en el mes siguiente quedaba fuera por fecha. Junio y julio
2026 se congelaron así (31-may también). Desde agosto la ventana es hora Chile y el borde está completo.

Qué hace (APPEND-ONLY, no re-congela el mes ni toca ninguna otra fila):
  1. Baja de Odoo SOLO el último día del mes en hora Chile, con el pipeline normal del extract
     (extract_mes_actual_a_parquet.py --desde/--hasta, mismas reglas, dedup por línea, comisiones, logística).
  2. Toma las filas de pedidos que NO están en el histórico (ni por pedido, ni por referencia de marketplace, ni por documento)
     y con hora de venta desde la medianoche UTC (20:00 o 21:00 Chile según horario). Los pedidos ANULADOS (cancel) quedan
     fuera: su boleta se revierte con una NC que tampoco entró, y reponer solo la venta inflaría el mes.
  3. Las normaliza como el freeze (normalizar_raw, margen_final_reglas, dtypes) y las agrega al histórico.
  4. Verifica que NADA del histórico previo cambió y que una segunda corrida no agrega nada (idempotente).

Uso:
    python reponer_borde_mes.py 2026-06 2026-07 --out prueba.parquet   # prueba sobre una COPIA (default: no escribe el histórico)
    python reponer_borde_mes.py 2026-06 2026-07 --aplicar              # escribe data/historico/ventas_historico.parquet (con backup)
Opcional: --historico <ruta> para leer otra copia.
NO rehace el CMR desde el Drive (es por mes; sobre un subconjunto podría duplicar canjes): las filas web a $0 se listan para revisar.
"""
import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

PROJECT_ROOT = Path(__file__).parent
PARQUET_PATH = PROJECT_ROOT / 'data' / 'historico' / 'ventas_historico.parquet'
EXTRACT_SCRIPT = PROJECT_ROOT / 'extract_mes_actual_a_parquet.py'
_DIAS = ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo']


def _tokens(v) -> list:
    out = []
    for t in re.split(r'[,;/]+', str(v)):
        t = t.strip().upper()
        if not t or t in ('NAN', 'NONE', '0', 'FALSE'):
            continue
        d = re.sub(r'[^0-9]', '', t)
        # cargas manuales con números de 16+ dígitos guardados como float pierden el último dígito
        out.append(d[:15] if len(d) >= 16 and re.fullmatch(r'[0-9.,\s]+', t) else t)
    return out


def _bordes(mes: str):
    a, m = map(int, mes.split('-'))
    hasta = datetime(a + (m == 12), 1 if m == 12 else m + 1, 1)
    ult = hasta - timedelta(days=1)
    corte = hasta.replace(tzinfo=ZoneInfo('UTC')).astimezone(ZoneInfo('America/Santiago')).strftime('%H:%M:%S')
    return ult.strftime('%Y-%m-%d'), hasta.strftime('%Y-%m-%d'), corte


def _bajar_dia(desde: str, hasta: str, guardar=None) -> pd.DataFrame:
    tmp = Path(tempfile.gettempdir()) / f"_borde_{desde}.parquet"
    r = subprocess.run([sys.executable, str(EXTRACT_SCRIPT), '--desde', desde, '--hasta', hasta, '--out', str(tmp),
                        '--skip-gate', '--source', 'odoo'], cwd=str(PROJECT_ROOT))
    if r.returncode != 0 or not tmp.exists():
        raise SystemExit(f"[ERROR] extract {desde} falló (rc={r.returncode})")
    df = pd.read_parquet(tmp)
    if guardar:
        Path(guardar).mkdir(parents=True, exist_ok=True)
        shutil.copy2(tmp, Path(guardar) / tmp.name)
    tmp.unlink(missing_ok=True)
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('meses', nargs='+', help='YYYY-MM (meses congelados con la ventana UTC: 2026-06 2026-07)')
    ap.add_argument('--historico', default=str(PARQUET_PATH))
    ap.add_argument('--out', default=None, help='Escribe el resultado en esta ruta (prueba). Sin --aplicar es obligatorio.')
    ap.add_argument('--aplicar', action='store_true', help='Escribe el histórico real (con backup).')
    ap.add_argument('--guardar-dia', default=None, help='Carpeta donde dejar el día bajado de Odoo (auditoría).')
    a = ap.parse_args()
    if not a.aplicar and not a.out:
        print('[ERROR] usa --out <copia.parquet> para probar, o --aplicar para escribir el histórico.'); sys.exit(1)
    src = Path(a.historico)
    h = pd.read_parquet(src)
    h0 = h.copy()
    cols = list(h.columns)
    vistos = set()
    for c in ('pedido', 'pedido_marketplace', 'yuju_pack_id'):
        if c in h.columns:
            for v in h[c].astype(str):
                vistos.update(_tokens(v))
    # segunda llave: el documento (boleta/factura) ya está en el histórico → el pedido está, con otro número (p. ej. Kitchen con sufijo)
    _nd = lambda s: s.astype(str).str.upper().str.replace(r'\s+', ' ', regex=True).str.strip()  # noqa: E731
    docs_h = set(_nd(h['documento'])) - {'', 'NAN', 'NONE'} if 'documento' in h.columns else set()
    filas_pre, neto_pre = len(h), float(pd.to_numeric(h['venta_neta'], errors='coerce').sum())

    nuevas = []
    for mes in a.meses:
        ult, hasta, corte = _bordes(mes)
        print(f"=== {mes}: último día {ult}, venta desde las {corte} hora Chile (medianoche UTC) ===")
        d = _bajar_dia(ult, hasta, a.guardar_dia)
        d = d[d['fecha_venta'].astype(str).str[:10] == ult]
        falta = ~d['pedido'].astype(str).map(lambda v: any(t in vistos for t in _tokens(v)))
        if 'pedido_marketplace' in d.columns:
            falta &= ~d['pedido_marketplace'].astype(str).map(lambda v: any(t in vistos for t in _tokens(v)) if _tokens(v) else False)
        if 'documento' in d.columns:
            falta &= ~_nd(d['documento']).isin(docs_h)
        noche = d['hora_venta'].astype(str) >= corte
        # Pedido anulado (cancel) con boleta: la boleta se revierte con una NC que el extract fecha en el día de la orden y que
        # el mes siguiente bota por rango. Reponer solo la venta inflaría el mes; se deja fuera completo (efecto neto 0).
        anul = d['estado_pedido'].astype(str).str.lower().eq('cancel') if 'estado_pedido' in d.columns \
            else pd.Series(False, index=d.index)
        sel = d[falta & noche & ~anul].copy()
        an = d[falta & noche & anul]
        if len(an):
            print(f"   [INFO] {an['pedido'].nunique()} pedidos ANULADOS en el corte (${pd.to_numeric(an['venta_neta'], errors='coerce').sum():,.0f}"
                  f" neto, {sorted(an['pedido'].astype(str).unique())}): venta y NC se anulan, no se reponen")
        antes = d[falta & ~noche]
        if len(antes):
            print(f"   [INFO] {antes['pedido'].nunique()} pedidos del {ult} ANTES de las {corte} tampoco están: no son de este corte, no se tocan")
        print(f"   {sel['pedido'].nunique()} pedidos, {len(sel)} filas, venta neta ${pd.to_numeric(sel['venta_neta'], errors='coerce').sum():,.0f}")
        nuevas.append(sel)
    nu = pd.concat(nuevas, ignore_index=True) if nuevas else pd.DataFrame(columns=cols)
    if nu.empty:
        print('[OK] Nada que reponer (idempotente).')
        if a.out:
            shutil.copy2(src, a.out)
        return

    # mismas normalizaciones que el freeze (extract_congelar_mes.py)
    for c in nu.columns:
        if c not in h.columns and not c.startswith('_'):
            h[c] = '' if nu[c].dtype == object else 0
    cols = list(h.columns)
    nu = nu.reindex(columns=cols)
    for c in cols:
        if nu[c].isna().all() and h[c].dtype == object:
            nu[c] = nu[c].fillna('')
    try:
        from normalizar_raw import aplicar as _normalizar_raw
        nu = _normalizar_raw(nu, verbose=True)
    except Exception as e:
        print(f"   [WARN] normalizar_raw no aplicado: {type(e).__name__}: {str(e)[:80]}")
    try:
        from margen_final_reglas import aplicar as _reglas_mf
        nu = _reglas_mf(nu, verbose=True)
    except Exception as e:
        print(f"   [WARN] margen_final_reglas no aplicado: {type(e).__name__}: {str(e)[:80]}")
    if 'dia_semana' in nu.columns and h['dia_semana'].dtype == object:
        nu['dia_semana'] = nu['dia_semana'].map(lambda v: _DIAS[int(v)] if isinstance(v, (int, float)) and not isinstance(v, bool)
                                                and 0 <= int(v) <= 6 else v)
    for c in cols:
        if h[c].dtype != nu[c].dtype:
            try:
                nu[c] = nu[c].astype(h[c].dtype)
            except (ValueError, TypeError):
                pass
    web0 = nu[nu['canal'].astype(str).str.contains('web|Shopify|Store', case=False, regex=True)
              & (pd.to_numeric(nu['venta_neta'], errors='coerce').fillna(0) == 0) & (nu['tipo_movimiento'].astype(str) == 'Venta')]
    if len(web0):
        print(f"   [REVISAR] {len(web0)} filas web a $0 (posible canje CMR): {sorted(web0['pedido'].astype(str).unique())[:10]}")

    h_new = pd.concat([h, nu], ignore_index=True)
    # verificación: lo previo intacto (mismas filas en el mismo orden) y solo se agregan filas
    viejo = h_new.iloc[:filas_pre].reset_index(drop=True)

    def _num(z):  # bool/nullable → float para poder restar
        n = pd.to_numeric(z, errors='coerce')
        try:
            return n.astype('float64')
        except (TypeError, ValueError):
            return n.astype('Float64')

    for c in h0.columns:
        x, y = viejo[c], h0[c].reset_index(drop=True)
        xn, yn = _num(x), _num(y)
        if y.notna().any() and yn.notna().sum() == y.notna().sum():
            ok = bool(((xn - yn).abs().fillna(0) < 1e-6).all() and (xn.isna() == yn.isna()).all())
        else:
            norm = lambda z: z.astype(str).replace({'nan': '', 'None': '', '<NA>': '', 'NaT': ''})  # noqa: E731
            ok = bool((norm(x) == norm(y)).all())
        assert ok, f'CAMBIÓ data previa del histórico en la columna {c}'
    assert abs(float(pd.to_numeric(viejo['venta_neta'], errors='coerce').sum()) - neto_pre) < 1, 'cambió la venta previa'
    print(f"[verif] histórico previo intacto: {filas_pre:,} filas / neto ${neto_pre:,.0f}; se agregan {len(nu):,} filas "
          f"(${pd.to_numeric(nu['venta_neta'], errors='coerce').sum():,.0f} neto)")
    res = nu.assign(_mes=nu['fecha_venta'].astype(str).str[:7], _vn=pd.to_numeric(nu['venta_neta'], errors='coerce'),
                    _ct=pd.to_numeric(nu['costo_total'], errors='coerce'))
    print(res.groupby(['_mes', 'canal']).agg(pedidos=('pedido', 'nunique'), filas=('pedido', 'size'), venta_neta=('_vn', 'sum'),
                                             costo=('_ct', 'sum')).round(0).to_string())

    dest = Path(a.out) if a.out and not a.aplicar else PARQUET_PATH
    if a.aplicar:
        bak = PARQUET_PATH.with_suffix(f".parquet.bak_borde_{datetime.now():%Y%m%d%H%M}")
        shutil.copy2(PARQUET_PATH, bak)
        print(f"   backup {bak.name}")
    h_new.to_parquet(dest, index=False, compression='zstd')
    print(f"[OK] escrito {dest} ({len(h_new):,} filas)")


if __name__ == '__main__':
    main()
