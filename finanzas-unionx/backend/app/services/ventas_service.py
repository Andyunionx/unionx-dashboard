"""
Servicio de extracción y enriquecimiento de datos de ventas.
Refactor del script descargar_reporte_ventas_completo.py.
"""
import os
import re
import pandas as pd
from typing import Dict, Callable, Optional
from datetime import datetime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
    _TZ_CHILE = ZoneInfo('America/Santiago')
except ImportError:
    import pytz
    _TZ_CHILE = pytz.timezone('America/Santiago')

from app.core.odoo_client import OdooClient
from app.services.base_service import BaseOdooService

# Envíos y pedidos boleteados a mano (equipo Website, 30-nov-2026, caso de Gabriela): traen el pedido web en
# «Referencia Cliente» (client_order_ref) y no en channel_order_reference. Prefijos de las tiendas propias: # = unionx.cl,
# LH = Lhotse, SH = Simplit (verificado en el RAW jun–nov). Lokal también numera con #, pero su cliente está en la Maestra
# y su canal no pasa por esta regla.
_REF_WEB_CLIENTE = re.compile(r'^\s*(#|LH|SH)\s?-?(\d+)\s*$', re.IGNORECASE)
_CANALES_WEB = {'UnionX web', 'Lhotse web', 'Simplit web'}


def _ref_web(orden) -> str:
    """channel_order_reference; si viene vacío, la Referencia Cliente cuando tiene forma de pedido web (#123, LH123, SH123)."""
    if not orden:
        return ''
    ch = str(orden.get('channel_order_reference') or '').strip()
    if ch:
        return ch
    m = _REF_WEB_CLIENTE.match(str(orden.get('client_order_ref') or ''))
    return f"{m.group(1).upper()}{m.group(2)}" if m else ''


def _pedido_limpio(name):
    """Normaliza la columna 'Pedido' (col E del RAW). En la facturación manual el nombre
    del pedido entra con 3 formatos: SO de Odoo (S######), con prefijo de canal/entidad
    ('KITCHEN CENTER 912639', 'ITAU-513932', 'SCOTIABANK-14251') o solo número. Se quita
    el prefijo para dejar SOLO el número; los SO de Odoo (S######) se MANTIENEN (decisión
    Andrés 24-ago). Gabriela: columna E con un único formato de número de pedido."""
    s = str(name or '').strip()
    if re.fullmatch(r'S\d+', s):          # SO interno de Odoo → mantener
        return s
    # Prefijo + número con sufijo ('KITCHEN CENTER 918501-1' → '918501-1'). Sin esto, la
    # regex de abajo se queda con lo que va después del último guion ('1'): ago-2026,
    # 429 líneas de KC con pedido '1'/'2' (Gabriela 3-nov). Desde el 25-ago KC ya viene
    # sin prefijo ('920179-1') y no pasa por acá.
    m = re.match(r'^[A-Za-z][A-Za-z0-9 ]*?[\s\-]+(\d{5,}-\d+)$', s)
    if m:
        return m.group(1)
    m = re.match(r'^[A-Za-z][A-Za-z0-9 ]*?[\s\-]+(\d+)$', s)  # prefijo + número
    return m.group(1) if m else s


def _utc_to_chile(dt_utc):
    """Convierte timestamp UTC (de Odoo) a hora local Chile.
    Maneja DST automáticamente (CLT=UTC-4 invierno, CLST=UTC-3 verano).
    Devuelve naive datetime en hora Chile."""
    if pd.isna(dt_utc):
        return pd.NaT
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.tz_localize('UTC')
    return dt_utc.tz_convert(_TZ_CHILE).tz_localize(None)


class VentasService(BaseOdooService):
    """
    Extrae datos de ventas de Odoo y los enriquece con planillas locales.
    8 pasos secuenciales: órdenes → líneas → productos → facturas → enriquecimiento → métricas → resúmenes
    """

    def __init__(self, odoo_client: OdooClient, planillas_dir: Path):
        super().__init__(odoo_client)
        self.planillas_dir = planillas_dir

    def extract_to_raw_format(self, periodo_inicio: str, periodo_fin: str,
                              progress_callback: Optional[Callable] = None) -> pd.DataFrame:
        """
        Extrae datos de Odoo y los transforma al FORMATO RAW de 40 columnas.

        Este es el nuevo método principal que debe usarse para alimentar el archivo RAW histórico.

        Columnas RAW (40):
        Tipo Movimiento, Bodega, Documento, Fecha Documento, Pedido, Estado Pedido,
        Tipo Despacho, SKU, Canal, Fecha Venta, Hora Venta, Producto,
        Categoría macro, Categoría padre, Categoría hijo, Categoría comercial,
        Estado SKU, Pack, Marca, Proveedor, Tipo Marca, Tipo Compra,
        Tipo Negocio, KAM, Estado Canal, Año venta, Mes venta, Semana venta,
        Día semana, Hora venta, Cantidad, Venta bruta, Costo Unitario, Costo Total,
        Margen Front, Comisión %, Comisión, Logística, Marketing, Mg final

        Returns:
            DataFrame con exactamente 40 columnas en formato RAW
        """
        def progress(pct, label):
            if progress_callback:
                progress_callback(pct, label)

        print(f"\n[EXTRACCION RAW] Período: {periodo_inicio} a {periodo_fin}")

        # PASO 1: Órdenes
        progress(10, "Extrayendo órdenes...")
        ordenes = self._extraer_ordenes(periodo_inicio, periodo_fin)
        orden_ids = [o['id'] for o in ordenes]
        ordenes_dict = {o['id']: o for o in ordenes}
        invoice_ids_all = list({inv_id for o in ordenes for inv_id in (o.get('invoice_ids') or [])})
        print(f"  [OK] {len(ordenes):,} órdenes")

        # PASO 2: Líneas
        progress(20, "Extrayendo líneas de venta...")
        lineas = self._extraer_lineas(orden_ids)
        print(f"  [OK] {len(lineas):,} líneas")

        # PASO 3: Productos
        progress(30, "Extrayendo productos...")
        productos = self._extraer_productos(lineas)
        print(f"  [OK] {len(productos)} productos")

        # PASO 4: Facturas y Notas de Crédito
        progress(40, "Extrayendo facturas y notas de crédito...")
        facturas, totales_netos, ncs, nc_lineas = self._extraer_facturas_y_nc(invoice_ids_all, periodo_inicio, periodo_fin, ordenes=ordenes)
        facturas_dict = {f['id']: f for f in facturas}
        print(f"  [OK] {len(facturas):,} facturas")

        # PASO 4a: órdenes re-confirmadas. Confirmar una orden en Odoo le pone date_order = ese
        # día, y este extract filtra por date_order: el 21-ago-2026 se re-confirmaron 25 órdenes
        # de enero y agosto las contó con sus boletas de enero, que ya estaban en el RAW de enero
        # (Gabriela 3-nov, 56 líneas, $810.431). Si la orden se creó antes del mes anterior al
        # período y TODAS sus facturas posted también son de antes, la orden ya entró en su mes:
        # se descarta entera (si solo se sacaran las boletas saldría como fila "pendiente de
        # facturar"). El mes anterior se tolera por el cruce normal boleta 30-jun / orden 1-jul.
        corte_docs = (pd.Timestamp(periodo_inicio[:10]).replace(day=1)
                      - pd.DateOffset(months=1)).strftime('%Y-%m-%d')
        reconfirmadas = set()
        for o in ordenes:
            fs = [facturas_dict.get(i) for i in (o.get('invoice_ids') or [])]
            fs = [f for f in fs if f and f.get('state') == 'posted' and f.get('move_type') == 'out_invoice']
            if (fs and str(o.get('create_date') or '')[:10] < corte_docs
                    and all(str(f.get('invoice_date') or '') < corte_docs for f in fs)):
                reconfirmadas.add(o['id'])
        if reconfirmadas:
            lineas = [l for l in lineas if not (l.get('order_id') and l['order_id'][0] in reconfirmadas)]
            print(f"  [INFO] {len(reconfirmadas)} órdenes re-confirmadas (creadas y facturadas antes de "
                  f"{corte_docs}): fuera del período, ya están en su mes")

        # PASO 4b: Enriquecer productos y sale.order.line con refs de NC (cross-month)
        # Productos referenciados por NC que no estén en productos_dict (NC revierte pedidos
        # de meses anteriores → sus productos pueden no estar cargados).
        prod_ids_nc = {ln['product_id'][0] for ln in nc_lineas if ln.get('product_id')}
        prod_ids_faltantes = list(prod_ids_nc - set(productos.keys()))
        if prod_ids_faltantes:
            print(f"  [INFO] Cargando {len(prod_ids_faltantes)} productos extra de NC cross-month...")
            extras = self.odoo.execute_in_batches(
                'product.product',
                prod_ids_faltantes,
                ['id', 'name', 'default_code', 'qty_available'],
                batch_size=100,
                extra_domain=[('active', 'in', [True, False])],  # incluir archivados
            )
            for p in extras:
                productos[p['id']] = p

        # sale.order.line referenciadas por NC (para purchase_price exacto)
        sale_lines_dict = {ln['id']: ln for ln in lineas}
        sol_ids_nc = set()
        for ln in nc_lineas:
            for sid in (ln.get('sale_line_ids') or []):
                sol_ids_nc.add(sid)
        sol_faltantes = list(sol_ids_nc - set(sale_lines_dict.keys()))
        if sol_faltantes:
            print(f"  [INFO] Cargando {len(sol_faltantes)} sale.order.line extra (NC cross-month)...")
            try:
                extras_sol = self.odoo.execute_in_batches(
                    'sale.order.line',
                    sol_faltantes,
                    ['id', 'name', 'order_id', 'product_id', 'product_uom_qty',
                     'qty_delivered', 'purchase_price', 'price_subtotal', 'price_total'],
                    batch_size=100,
                )
                for sl in extras_sol:
                    sale_lines_dict[sl['id']] = sl
            except Exception as e:
                print(f"  [WARN] Error cargando sale.order.line extra: {str(e)[:100]}")

        # PASO 5: Cargar planillas de enriquecimiento
        progress(50, "Cargando planillas...")
        maestra_canales = self._cargar_maestra_canales()
        matriz_productos = self._cargar_matriz_productos()
        print(f"  [OK] Planillas cargadas")

        # PASO 6: Construir dataset en formato RAW
        progress(60, "Construyendo dataset RAW...")
        df_raw = self._construir_dataset_raw(
            lineas, ordenes_dict, productos, facturas_dict,
            totales_netos, ncs, maestra_canales, matriz_productos,
            nc_lineas=nc_lineas, sale_lines_dict=sale_lines_dict,
        )
        print(f"  [OK] {len(df_raw):,} filas")

        # PASO 7: Enriquecer con datos derivados y cálculos
        progress(80, "Calculando métricas...")
        df_raw = self._calcular_metricas_raw(df_raw)
        print(f"  [OK] Métricas calculadas")

        progress(100, "Completado")
        print(f"\n[SUCCESS] Dataset RAW completado con {len(df_raw):,} líneas\n")

        return df_raw

    def extract(self, periodo_inicio: str, periodo_fin: str,
                progress_callback: Optional[Callable] = None) -> Dict:
        """
        Extrae todos los datos de ventas en un período.

        Args:
            periodo_inicio: Fecha ISO (ej: '2026-04-01 00:00:00')
            periodo_fin: Fecha ISO (ej: '2026-04-30 23:59:59')
            progress_callback: Función para actualizar progreso (progress%, label)

        Returns:
            Dict con df completo y 4 resúmenes
        """
        def progress(pct, label):
            if progress_callback:
                progress_callback(pct, label)

        print(f"\n[EXTRACCION] Período: {periodo_inicio} a {periodo_fin}")

        # PASO 1: Órdenes
        progress(10, "Extrayendo órdenes...")
        ordenes = self._extraer_ordenes(periodo_inicio, periodo_fin)
        orden_ids = [o['id'] for o in ordenes]
        ordenes_dict = {o['id']: o for o in ordenes}
        invoice_ids_all = list({inv_id for o in ordenes for inv_id in (o.get('invoice_ids') or [])})
        print(f"  [OK] {len(ordenes):,} órdenes")

        # PASO 2: Líneas
        progress(25, "Extrayendo líneas de venta...")
        lineas = self._extraer_lineas(orden_ids)
        print(f"  [OK] {len(lineas):,} líneas")

        # PASO 3: Productos
        progress(40, "Extrayendo productos...")
        productos = self._extraer_productos(lineas)
        print(f"  [OK] {len(productos)} productos cargados")

        # PASO 4: Facturas y Notas de Crédito
        progress(55, "Extrayendo facturas y notas de crédito...")
        facturas, totales_netos_por_orden, _ncs, _nc_lineas = self._extraer_facturas_y_nc(invoice_ids_all, periodo_inicio, periodo_fin, ordenes=ordenes)
        facturas_dict = {f['id']: f for f in facturas}
        print(f"  [OK] {len(facturas):,} facturas y NC cargadas")

        # PASO 5: Construir dataset base
        progress(70, "Construyendo dataset...")
        df = self._construir_dataset(lineas, ordenes_dict, productos, facturas_dict, totales_netos_por_orden)
        print(f"  [OK] {len(df):,} filas")

        # PASO 6: Enriquecer
        progress(80, "Enriqueciendo con planillas...")
        df = self._enriquecer_dataset(df)
        print(f"  [OK] Dataset enriquecido")

        # PASO 7: Calcular métricas
        progress(90, "Calculando métricas...")
        df = self._calcular_metricas(df)
        print(f"  [OK] Métricas calculadas")

        # PASO 8: Crear resúmenes
        progress(95, "Creando resúmenes...")
        resumenes = self._crear_resumenes(df)
        print(f"  [OK] Resúmenes creados")

        progress(100, "Completado")

        return {
            'data': df,
            'resumenes': resumenes,
            'metadata': {
                'total_ordenes': len(ordenes),
                'total_lineas': len(df),
                'periodo_inicio': periodo_inicio,
                'periodo_fin': periodo_fin,
                'periodo_nombre': self._nombre_periodo(periodo_inicio, periodo_fin),
                'generado_en': datetime.now().isoformat()
            }
        }

    def apply_filters(self, data: Dict, canal: str = None, categoria: str = None,
                     bodega: str = None) -> Dict:
        """
        Aplica filtros en memoria sin re-query a Odoo.
        Rápido (< 200ms).

        Args:
            data: Data dict del extract()
            canal: Filtro por Canal
            categoria: Filtro por Categoría macro
            bodega: Filtro por Bodega Origen

        Returns:
            Data dict filtrado con KPIs recalculados
        """
        df = data['data'].copy()

        # Aplicar filtros
        if canal:
            df = df[df['Canal'] == canal]
        if categoria:
            df = df[df['Categoría macro'] == categoria]
        if bodega:
            df = df[df['Bodega Origen'] == bodega]

        # Recalcular resúmenes
        resumenes = self._crear_resumenes(df)

        # Calcular KPIs
        kpis = self._calcular_kpis(df)

        return {
            'data': df,
            'resumenes': resumenes,
            'kpis': kpis,
            'metadata': {**data['metadata'], 'filtros_aplicados': {
                'canal': canal,
                'categoria': categoria,
                'bodega': bodega
            }}
        }

    # ========== PASO 1: Órdenes ==========
    def _extraer_ordenes(self, periodo_inicio: str, periodo_fin: str):
        """
        Extrae órdenes confirmadas del período.
        Estrategia: chunkear el rango por días — Odoo SaaS hace timeout
        en el WHERE de date_order incluso con LIMIT bajo si el rango es amplio.
        """
        from datetime import datetime, timedelta

        fmt = '%Y-%m-%d %H:%M:%S'
        d0 = datetime.strptime(periodo_inicio, fmt)
        d1 = datetime.strptime(periodo_fin, fmt)

        fields = [
            'id', 'name', 'date_order', 'create_date', 'partner_id', 'user_id', 'amount_total',
            'margin', 'state', 'fulfillment', 'channel', 'channel_order_reference',
            'client_order_ref', 'invoice_ids', 'warehouse_id', 'yuju_pack_id',
            'website_id', 'partner_shipping_id',   # comuna destino → envío tarifario
            'pricelist_id',   # ferias con lista propia (Bazar ED) → canal de la feria
            # Comisión + envío por marketplace (Fase 1 margen final directo, ago-2026+).
            # Viven a nivel orden → se prorratean por SKU.
            'x_meli_sale_fee', 'x_meli_shipping_fee',
            # Paris: x_paris_shipping_charge = lo que Paris NOS descuenta por despacho
            # (ledger shipmentCharge, negativo) + logística inversa. x_paris_shipping_cost
            # es lo que pagó el COMPRADOR: no es costo nuestro (auditoría 24-sep).
            'x_paris_commission', 'x_paris_shipping_charge', 'x_paris_reverse_logistics',
            'x_ripley_commission', 'x_walmart_commission_est',
            'yuju_marketplace_fee', 'yuju_seller_shipping_cost',
            # Falabella: comisión REAL de liquidación Seller Center (entra sola a Odoo
            # desde 6-ago). Monto BRUTO con IVA → /1.19. is_real=liquidada; si no, 0
            # (decisión Andrés 19-ago: no estimar no liquidadas). Reemplaza el tarifario.
            'x_fala_commission_est', 'x_fala_commission_is_real', 'x_fala_shipping_cost',
            'x_walmart_commission_is_real', 'x_meli_logistic_type',
            # Logística por pedido (Martín 29-09, con IVA): Walmart = despacho seller +
            # fulfillment + logística inversa; Ripley = glosas que el glosario manda a envío.
            'x_walmart_logistics_cost', 'x_ripley_logistics_cost',
        ]

        all_orders = []
        cur = d0.replace(hour=0, minute=0, second=0)
        end = d1
        while cur <= end:
            day_end = min(cur.replace(hour=23, minute=59, second=59), end)
            chunk_ini = cur.strftime(fmt)
            chunk_fin = day_end.strftime(fmt)
            page = self.odoo.search_read_paginated(
                'sale.order',
                [
                    ('date_order', '>=', chunk_ini),
                    ('date_order', '<=', chunk_fin),
                    # Incluye 'cancel': pedidos cancelados pueden tener facturas
                    # posted que siguen en libros y el reporte oficial las cuenta.
                    # Las que no tengan factura no generarán filas.
                    ('state', 'in', ['sale', 'done', 'cancel']),
                ],
                fields=fields,
                page_size=200,
            )
            all_orders.extend(page)
            print(f"  [DIA] {cur.strftime('%Y-%m-%d')}: +{len(page)} ordenes (total={len(all_orders)})")
            cur = cur + timedelta(days=1)
            cur = cur.replace(hour=0, minute=0, second=0)

        return all_orders

    # ========== PASO 2: Líneas ==========
    def _extraer_lineas(self, orden_ids: list):
        """Extrae líneas de venta (paginado por chunks de IDs)"""
        # Chunkear los IDs para evitar dominios gigantes
        all_lines = []
        chunk_size = 500
        for i in range(0, len(orden_ids), chunk_size):
            chunk = orden_ids[i:i + chunk_size]
            chunk_lines = self.odoo.search_read_paginated(
                'sale.order.line',
                [('order_id', 'in', chunk)],
                fields=[
                    'id', 'name', 'order_id', 'product_id', 'product_uom_qty',
                    'qty_delivered', 'purchase_price', 'price_subtotal', 'price_total'
                ],
                page_size=1000,
            )
            all_lines.extend(chunk_lines)
        return all_lines

    def _legacy_extraer_lineas_INACTIVO(self, orden_ids: list):
        """[INACTIVO] mantenido para no romper firmas si algo lo importa"""
        return self.odoo.search_read(
            'sale.order.line',
            [('order_id', 'in', orden_ids)],
            {
                'fields': [
                    'id', 'name', 'order_id', 'product_id', 'product_uom_qty',
                    'qty_delivered', 'purchase_price', 'price_subtotal'
                ],
                'limit': 500000
            }
        )

    # ========== PASO 3: Productos ==========
    def _extraer_productos(self, lineas: list):
        """Extrae productos en lotes de 100 (reducido de 500 para evitar timeouts de Odoo)"""
        product_ids = list(set(l['product_id'][0] if l['product_id'] else None for l in lineas if l['product_id']))
        productos_list = self.odoo.execute_in_batches(
            'product.product',
            product_ids,
            ['id', 'name', 'default_code', 'qty_available'],
            batch_size=100,
            # Incluir productos ARCHIVADOS (active=False): ventas B2B de líneas
            # descontinuadas (ej. Caracol Natural, FAC 101528 $3,2M) salían sin SKU
            # porque el search por defecto excluye archivados. (Andrés 19-ago.)
            extra_domain=[('active', 'in', [True, False])],
        )
        return {p['id']: p for p in productos_list}

    # ========== PASO 4: Facturas y Notas de Crédito ==========
    def _extraer_facturas_y_nc(self, invoice_ids: list, periodo_inicio: str, periodo_fin: str, ordenes=None):
        """
        Extrae facturas Y notas de crédito.
        Calcula el total NETO por orden: Sum(facturas) - Sum(NC).

        Args:
            ordenes: lista de ordenes (con invoice_ids) para mapeo en memoria

        Returns:
            (facturas_list, totales_netos_por_orden)
            donde totales_netos_por_orden es un dict {orden_id: total_neto}
        """
        if not invoice_ids:
            return [], {}

        # Extraer facturas originales
        print(f"    [INFO] Extrayendo {len(invoice_ids):,} facturas originales...")
        facturas = self.odoo.execute_in_batches(
            'account.move',
            invoice_ids,
            [
                'id', 'name', 'state', 'invoice_date', 'create_date',
                'company_id', 'l10n_latam_document_number', 'move_type',
                'amount_total', 'amount_untaxed', 'partner_id'
            ],
            batch_size=50
        )

        # Extraer todas las NC del período - con manejo de errores
        ncs = []
        try:
            print(f"    [INFO] Buscando notas de crédito del período...")
            # NC de re-facturación que NETEAN con su factura re-emitida y por lo
            # tanto NO deben entrar al RAW (criterio Andrés 11-09-2026).
            # Caso Walmart 10-09: se anularon 4 facturas del 1 al 3 de septiembre
            # ($116.496.223) y se re-emitieron el mismo día por el monto exacto.
            # Las facturas nuevas (FAC 102328-102331) quedaron SIN pedido asociado
            # (invoice_origin vacío), así que el extract —que parte de sale.order—
            # no las ve. Si dejáramos entrar solo las NC, restaríamos $116,5M que
            # nadie vuelve a sumar y septiembre quedaría subvaluado.
            # Económicamente netean: la venta original del 1-3 sep queda como está.
            # Segunda ronda (23-09): Walmart reclamó en el SII las FAC 102328-102331
            # (sin referencia a la OC) y se anularon con N/C 042186-042189. La venta
            # vigente es FAC 102513 (21-09, ligada a los 4 pedidos). Mismo criterio
            # (Andrés 24-09): la venta del 1-3 sep se mantiene activa y estas NC no
            # restan, porque revierten facturas que nunca entraron al RAW.
            NC_REFACTURACION_NETEADA = {
                'N/C 041867', 'N/C 041868', 'N/C 041869', 'N/C 041870',
                'N/C 042186', 'N/C 042187', 'N/C 042188', 'N/C 042189',
                # Tercera ronda (24-09): Yohana anuló también FAC 102513 ("reclamada").
                # Andrés 24-09: excluir, la venta del 1-3 sep sigue activa hasta la
                # refacturación definitiva.
                'N/C 042231',
            }
            nc_domain = [
                ('move_type', '=', 'out_refund'),
                ('invoice_date', '>=', periodo_inicio),
                ('invoice_date', '<=', periodo_fin),
                ('state', '=', 'posted'),
                ('name', 'not in', sorted(NC_REFACTURACION_NETEADA)),
            ]

            # Primero buscar solo IDs (rápido)
            nc_ids = self.odoo.search_read(
                'account.move',
                nc_domain,
                ['id'],
                limit=10000,
            )
            nc_ids = [nc['id'] for nc in nc_ids]

            # Luego leer en lotes de 100
            if nc_ids:
                ncs = self.odoo.execute_in_batches(
                    'account.move',
                    nc_ids,
                    [
                        'id', 'name', 'state', 'invoice_date', 'create_date',
                        'company_id', 'l10n_latam_document_number', 'move_type',
                        'amount_total', 'amount_untaxed',
                        'reversed_entry_id', 'ref', 'partner_id',
                        'invoice_line_ids',
                    ],
                    batch_size=50
                )
        except Exception as e:
            print(f"    [WARN] No se pudieron extraer NC: {str(e)[:100]}")
            print(f"    [WARN] Continuando sin neteado de NC...")
            ncs = []


        # NC [GOPOINTS] (LATAM Pass, emitidas el 29-oct-2026): anulan boletas de canjes que en
        # contabilidad quedaron duplicadas con la factura mensual a GoPoints. El RAW cuenta LATAM
        # por pedido y NO incluye las facturas a GoPoints, así que tampoco estas NC (Andrés
        # 02-nov-2026). Se reconocen por la marca [GOPOINTS] en la referencia.
        ncs = [nc for nc in ncs if '[GOPOINTS]' not in str(nc.get('ref') or '').upper()]

        # Mapeo de NC por factura original + Extraer facturas originales referenciadas por NC
        nc_por_factura = {}
        factura_orig_ids = []
        for nc in ncs:
            # Intentar obtener la factura original usando reversed_entry_id
            factura_id = None
            if nc.get('reversed_entry_id'):
                factura_id = nc['reversed_entry_id'][0] if isinstance(nc['reversed_entry_id'], (list, tuple)) else nc['reversed_entry_id']
            elif nc.get('reversal_move_id'):
                factura_id = nc['reversal_move_id'][0] if isinstance(nc['reversal_move_id'], (list, tuple)) else nc['reversal_move_id']

            if factura_id:
                if factura_id not in nc_por_factura:
                    nc_por_factura[factura_id] = []
                nc_por_factura[factura_id].append(nc)
                if factura_id not in factura_orig_ids:
                    factura_orig_ids.append(factura_id)

        # Extraer las facturas originales referenciadas por NC (que pueden no estar en invoice_ids)
        facturas_orig_adicionales = []
        if factura_orig_ids:
            # Solo traer IDs que NO están ya en facturas
            facturas_existentes_ids = {f['id'] for f in facturas}
            factura_orig_ids_faltantes = [fid for fid in factura_orig_ids if fid not in facturas_existentes_ids]

            if factura_orig_ids_faltantes:
                print(f"    [INFO] Extrayendo {len(factura_orig_ids_faltantes):,} facturas originales referenciadas por NC...")
                try:
                    facturas_orig_adicionales = self.odoo.execute_in_batches(
                        'account.move',
                        factura_orig_ids_faltantes,
                        [
                            'id', 'name', 'state', 'invoice_date', 'create_date',
                            'company_id', 'l10n_latam_document_number', 'move_type', 'amount_total'
                        ],
                        batch_size=50
                    )
                except Exception as e:
                    print(f"    [WARN] Error extrayendo facturas originales de NC: {str(e)[:100]}")
                    facturas_orig_adicionales = []

        # Agregar facturas adicionales a la lista principal
        facturas.extend(facturas_orig_adicionales)

        # Calcular totales netos por factura
        totales_netos_por_factura = {}
        for factura in facturas:
            factura_id = factura['id']
            # Usar amount_untaxed (sin IVA) para coincidir con price_subtotal de líneas
            amount_factura = factura.get('amount_untaxed', factura.get('amount_total', 0))

            nc_amount = sum(abs(nc.get('amount_untaxed', nc.get('amount_total', 0))) for nc in nc_por_factura.get(factura_id, []))
            totales_netos_por_factura[factura_id] = amount_factura - nc_amount

        # Crear mapeo factura_id → orden_id desde las ordenes en memoria
        factura_a_orden = {}
        if ordenes:
            for orden in ordenes:
                for inv_id in (orden.get('invoice_ids') or []):
                    factura_a_orden[inv_id] = orden['id']

        # Crear mapeo: orden_id → total_neto (sin llamadas extra a Odoo)
        totales_netos_por_orden = {}
        for factura_id, total_neto in totales_netos_por_factura.items():
            orden_id = factura_a_orden.get(factura_id)
            if orden_id:
                totales_netos_por_orden[orden_id] = total_neto

        # Extraer account.move.line de las NCs (para crear filas por SKU en vez de NC agregada)
        nc_line_ids_all = []
        for nc in ncs:
            nc_line_ids_all.extend(nc.get('invoice_line_ids') or [])

        nc_lineas = []
        if nc_line_ids_all:
            print(f"    [INFO] Extrayendo {len(nc_line_ids_all):,} líneas de NC (account.move.line)...")
            try:
                nc_lineas_raw = self.odoo.execute_in_batches(
                    'account.move.line',
                    nc_line_ids_all,
                    [
                        'id', 'move_id', 'product_id', 'quantity',
                        'price_subtotal', 'price_total', 'sale_line_ids',
                        'display_type',
                    ],
                    batch_size=100,
                )
                # Solo líneas de producto (descartar secciones/notas)
                nc_lineas = [
                    ln for ln in nc_lineas_raw
                    if ln.get('display_type') in (False, None, '', 'product')
                ]
            except Exception as e:
                print(f"    [WARN] Error extrayendo líneas NC: {str(e)[:100]}")
                nc_lineas = []

        print(f"    [INFO] Facturas cargadas: {len(facturas)}")
        print(f"    [INFO] Notas de crédito encontradas: {len(ncs)} ({len(nc_lineas)} líneas)")
        print(f"    [INFO] Órdenes con totales netos calculados: {len(totales_netos_por_orden)}")

        # Retornar facturas, totales netos, NCs Y líneas de NC (para detalle por SKU)
        return facturas, totales_netos_por_orden, ncs, nc_lineas

    # ========== PASO 5: Construir dataset ==========
    def _construir_dataset(self, lineas: list, ordenes_dict: dict, productos_dict: dict,
                          facturas_dict: dict, totales_netos: dict) -> pd.DataFrame:
        """
        Construye el DataFrame con 26 campos base.

        IMPORTANTE: Usa el total NETO (facturas - NC) en lugar del amount_total de la orden original.
        Esto asegura que las devoluciones parciales se reflejen correctamente.
        """
        data = []

        for linea in lineas:
            orden_id = linea['order_id'][0] if linea['order_id'] else None
            orden = ordenes_dict.get(orden_id, {})

            producto_id = linea['product_id'][0] if linea['product_id'] else None
            producto = productos_dict.get(producto_id, {})

            # Obtener factura (primera factura de la orden)
            factura = None
            if orden.get('invoice_ids'):
                for inv_id in orden['invoice_ids']:
                    if inv_id in facturas_dict:
                        factura = facturas_dict[inv_id]
                        break

            # Campos de orden
            partner_id = orden.get('partner_id', [None, ''])[1] if orden.get('partner_id') else ''
            user_id = orden.get('user_id', [None, ''])[1] if orden.get('user_id') else ''

            # IMPORTANTE: Usar total NETO (facturas - NC) en lugar del amount_total original
            total_neto = totales_netos.get(orden_id, orden.get('amount_total', 0))

            data.append({
                'Referencia de pedido': orden.get('name', ''),
                'Referencia cliente': orden.get('client_order_ref', ''),
                'Marketplace Reference': orden.get('channel_order_reference', ''),
                'Yuju Pack Id': orden.get('yuju_pack_id', ''),

                'Lineas - Referencia de pedido': linea.get('name', ''),
                'Fecha creacion': orden.get('date_order', ''),
                'Estado': orden.get('state', ''),

                'Cliente': partner_id,
                'Canal': orden.get('channel', ''),
                'Vendedor': user_id,
                'Fulfillment': orden.get('fulfillment', ''),

                'Inventario': orden.get('warehouse_id', [None, ''])[1] if orden.get('warehouse_id') else '',

                'Lineas - Producto': producto.get('name', ''),
                'Lineas - Referencia interna': producto.get('default_code', ''),

                'Lineas - Cantidad': linea.get('product_uom_qty', 0),
                'Lineas - Cantidad real': linea.get('qty_delivered', 0),
                'Lineas - Coste': linea.get('purchase_price', 0),
                'Lineas - Subtotal': linea.get('price_subtotal', 0),

                'Total': total_neto,  # ← NETO (facturas - NC), no amount_total original
                'Margen': orden.get('margin', 0),

                'Facturas - Numero': factura.get('name', '') if factura else '',
                'Facturas - Documento': factura.get('l10n_latam_document_number', '') if factura else '',
                'Facturas - Fecha': factura.get('invoice_date', '') if factura else '',
                'Facturas - Estado': factura.get('state', '') if factura else '',
                'Facturas - Empresa': factura.get('company_id', [None, ''])[1] if factura and factura.get('company_id') else '',
                'Facturas - Creado en': factura.get('create_date', '') if factura else '',
            })

        df = pd.DataFrame(data)
        return df

    # ========== PASO 6: Enriquecer ==========
    def _enriquecer_dataset(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Enriquece con planillas locales:
        - Maestra Canales → Tipo Negocio, Línea de Negocio
        - Matriz Productos → Categorías
        - Mockup raw Y → Comisiones y Logística
        """
        # Maestra Canales
        try:
            maestra = pd.read_excel(self.planillas_dir / 'Maestra Canales.xlsx')
            maestra_cols = maestra.columns.tolist()

            if 'Cliente' in maestra_cols and 'Tipo Negocio' in maestra_cols:
                df = df.merge(
                    maestra[['Cliente', 'Tipo Negocio', 'Linea de Negocio']],
                    on='Cliente',
                    how='left'
                )
        except Exception as e:
            print(f"[WARN] No se pudo cargar Maestra Canales: {e}")
            df['Tipo Negocio'] = ''
            df['Linea de Negocio'] = ''

        # Matriz Productos (categorías)
        try:
            matriz = pd.read_excel(self.planillas_dir / 'Matriz productos.xlsx', sheet_name='Productos')
            if 'Referencia interna' in matriz.columns:
                cols_cat = [c for c in matriz.columns if 'Categoría' in c]
                df = df.merge(
                    matriz[['Referencia interna'] + cols_cat],
                    left_on='Lineas - Referencia interna',
                    right_on='Referencia interna',
                    how='left'
                )
        except Exception as e:
            print(f"[WARN] No se pudo cargar Matriz productos: {e}")
            df['Categoría macro'] = ''
            df['Categoría padre'] = ''
            df['Categoría hijo'] = ''
            df['Categoría comercial'] = ''

        # Mockup raw Y (comisiones y logística)
        try:
            mockup = pd.read_excel(self.planillas_dir / 'Mockup raw Y.xlsx')
            # Comisión y Logística se mapean por Canal + Producto
            # Para simplificar, agregamos columnas vacías que se llenarán después
            df['Comisión %'] = 0
            df['Comisión $ (Mkpl)'] = 0
            df['Logística $ (Mkpl)'] = 0
        except Exception as e:
            print(f"[WARN] No se pudo cargar Mockup raw Y: {e}")
            df['Comisión %'] = 0
            df['Comisión $ (Mkpl)'] = 0
            df['Logística $ (Mkpl)'] = 0

        # Bodega Origen (from Inventario)
        df['Bodega Origen'] = df['Inventario'].apply(
            lambda x: 'Fulfillment' if 'fulfillment' in str(x).lower() else
                      'Warehouse Unionx' if 'unionx' in str(x).lower() or 'warehouse' in str(x).lower() else
                      (x if x else 'Sin bodega')
        )

        # Estandarizar canal "Web" con prefijos
        df['Canal'] = df.apply(self._estandarizar_canal, axis=1)

        return df

    @staticmethod
    def _estandarizar_canal(row):
        """Estandariza canal: Web → Lhotse/Simplit/UnionX según prefijo"""
        canal = row.get('Canal', '')
        if canal == 'Web':
            ref = str(row.get('Marketplace Reference', '')).upper()
            if ref.startswith('LH'):
                return 'Lhotse web'
            elif ref.startswith('SH'):
                return 'Simplit web'
            else:
                return 'UnionX web'
        return canal if canal else 'Sin canal'

    # ========== PASO 7: Calcular métricas ==========
    def _calcular_metricas(self, df: pd.DataFrame) -> pd.DataFrame:
        """Calcula Costo Total, Margen Directo, Margen Final"""
        df['Lineas - Coste'] = pd.to_numeric(df['Lineas - Coste'], errors='coerce').fillna(0)
        df['Lineas - Cantidad'] = pd.to_numeric(df['Lineas - Cantidad'], errors='coerce').fillna(0)
        df['Total'] = pd.to_numeric(df['Total'], errors='coerce').fillna(0)
        df['Comisión $ (Mkpl)'] = pd.to_numeric(df['Comisión $ (Mkpl)'], errors='coerce').fillna(0)
        df['Logística $ (Mkpl)'] = pd.to_numeric(df['Logística $ (Mkpl)'], errors='coerce').fillna(0)

        df['Costo Total'] = df['Lineas - Coste'] * df['Lineas - Cantidad']
        df['Margen Directo'] = df['Total'] - df['Costo Total']
        df['Margen Final'] = df['Margen Directo'] - df['Comisión $ (Mkpl)'] - df['Logística $ (Mkpl)']

        return df

    # ========== PASO 8: Crear resúmenes ==========
    def _crear_resumenes(self, df: pd.DataFrame) -> Dict[str, pd.DataFrame]:
        """Crea 4 resúmenes por Línea, Canal, Categoría, Bodega"""
        def crear_resumen(df_data, grupo_col, nombre_grupo):
            resumen = df_data.groupby(grupo_col).agg({
                'Total': 'sum',
                'Costo Total': 'sum',
                'Margen Directo': 'sum',
                'Comisión $ (Mkpl)': 'sum',
                'Logística $ (Mkpl)': 'sum',
                'Margen Final': 'sum'
            }).reset_index()

            resumen.columns = [nombre_grupo, 'Venta Neta', 'Costo', 'Margen Directo', 'Comisión', 'Logística', 'Margen Final']
            resumen['% Margen Final'] = (resumen['Margen Final'] / resumen['Venta Neta'] * 100).round(1)

            return resumen.sort_values('Venta Neta', ascending=False)

        return {
            'linea': crear_resumen(df, 'Linea de Negocio', 'Línea de Negocio'),
            'canal': crear_resumen(df, 'Canal', 'Canal'),
            'categoria': crear_resumen(df, 'Categoría macro', 'Categoría'),
            'bodega': crear_resumen(df, 'Bodega Origen', 'Bodega'),
        }

    # ========== Helper: KPIs ==========
    @staticmethod
    def _calcular_kpis(df: pd.DataFrame) -> Dict:
        """Calcula KPIs agregados"""
        return {
            'venta_neta': float(df['Total'].sum()),
            'costo_total': float(df['Costo Total'].sum()),
            'margen_directo': float(df['Margen Directo'].sum()),
            'margen_final': float(df['Margen Final'].sum()),
            'pct_margen_final': float((df['Margen Final'].sum() / df['Total'].sum() * 100).round(1)) if df['Total'].sum() > 0 else 0,
            'total_ordenes': int(df['Referencia de pedido'].nunique()),
            'total_lineas': len(df),
        }

    def _cargar_maestra_canales(self) -> pd.DataFrame:
        """Carga la Maestra Canales para enriquecimiento"""
        try:
            return pd.read_excel(self.planillas_dir / 'Maestra Canales.xlsx')
        except Exception as e:
            print(f"[WARN] No se pudo cargar Maestra Canales: {e}")
            return pd.DataFrame()

    def _cargar_canal_tipo_negocio(self) -> dict:
        """Carga mapping Canal → {tipo_negocio, kam} extraído del histórico."""
        import json
        try:
            f = self.planillas_dir / 'canal_tipo_negocio.json'
            if f.exists():
                return json.loads(f.read_text(encoding='utf-8'))
        except Exception as e:
            print(f"[WARN] No se pudo cargar canal_tipo_negocio.json: {e}")
        return {}

    def _cargar_matriz_productos(self) -> pd.DataFrame:
        """Carga la Matriz de Productos para categorías y atributos"""
        try:
            return pd.read_excel(self.planillas_dir / 'Matriz productos.xlsx', sheet_name='Productos')
        except Exception as e:
            print(f"[WARN] No se pudo cargar Matriz productos: {e}")
            return pd.DataFrame()

    def _construir_dataset_raw(self, lineas: list, ordenes_dict: dict, productos_dict: dict,
                              facturas_dict: dict, totales_netos: dict, ncs: list,
                              maestra_canales: pd.DataFrame, matriz_productos: pd.DataFrame,
                              nc_lineas: list = None, sale_lines_dict: dict = None) -> pd.DataFrame:
        """
        Construye el DataFrame en FORMATO RAW exacto (40 columnas).

        Mapeo de Odoo a RAW:
        - Tipo Movimiento: 'Venta' (líneas de venta) o 'Nota de Crédito' (NC)
        - Bodega: warehouse_id.name
        - Documento: Factura number (o NC number para NC)
        - Fecha Documento: invoice_date
        - Pedido: order name
        - Estado Pedido: order state
        - Tipo Despacho: picking_type (si existe)
        - SKU: product default_code
        - Canal: order channel
        - Fecha Venta: order date_order (date part)
        - Hora Venta: order date_order (time part)
        - Producto: product name
        - Categorías: from Matriz Productos
        - Estado SKU: product status
        - Pack: product is_pack (si existe)
        - Marca: product manufacturer (si existe)
        - Proveedor: supplier info (si existe)
        - Tipo Marca: brand type (si existe)
        - Tipo Compra: purchase type (si existe)
        - Tipo Negocio: from Maestra Canales
        - KAM: key account manager (si existe)
        - Estado Canal: channel status (si existe)
        - Año/Mes/Semana/Día venta: calculated from date_order
        - Cantidad: product_uom_qty
        - Venta bruta: monto total (positivo para ventas, NEGATIVO para NC)
        - Costo Unitario: purchase_price
        - Costo Total: purchase_price * qty (negativo para NC)
        - Margen Front: venta bruta - costo total
        - Comisión %: from Mockup raw Y
        - Comisión: commission amount (negativo para NC)
        - Logística: logistics cost (negativo para NC)
        - Marketing: marketing cost (negativo para NC)
        - Mg final: Margen Front - Comisión - Logística - Marketing (negativo para NC)

        IMPORTANTE: Las notas de crédito aparecen como líneas SEPARADAS con signos NEGATIVOS
        para auditoría y trazabilidad, NO neteadas en la venta original.
        """
        data = []

        # Mapeo Canal → {tipo_negocio, kam} extraído del histórico
        canal_a_tn = self._cargar_canal_tipo_negocio()

        # Diccionario de lookup Empresa(cliente) -> Canal estandarizado
        empresa_a_canal = {}
        if not maestra_canales.empty and {'Empresa', 'Canal'}.issubset(maestra_canales.columns):
            for _, row in maestra_canales.iterrows():
                emp = str(row['Empresa']).strip().lower()
                can = str(row['Canal']).strip()
                if emp and can and emp != 'nan' and can != 'nan':
                    empresa_a_canal[emp] = can

        def _normalizar_canal_chile(c: str) -> str:
            """Quita sufijo ' Chile', prefijo 'Mercado ' y normaliza casos especiales."""
            if not c:
                return c
            cn = str(c).strip()
            cnl = cn.lower()
            if cnl.endswith(' chile'):
                cn = cn[:-6].strip()
                cnl = cn.lower()
            if cnl.startswith('mercado ') and 'libre' not in cnl:
                cn = cn[len('Mercado '):].strip()
            # Normalizaciones de capitalización para match con reporte oficial
            normaliza = {
                'sp digital': 'SP Digital',
            }
            return normaliza.get(cn.lower(), cn)

        # Ferias con lista de precios propia → canal de la feria (prefijo del nombre de la
        # lista, en minúsculas). Bazar ED nov-2026 (lista 117 «Bazar ED 2026»): sus pedidos
        # no traen canal y los clientes son personas → caían en el fallback y se repartían
        # entre «UnionX web» (Cliente Bazar ED) y «UnionX B2B» (boletas con nombre).
        # Mismo nombre de canal que el Bazar ED 2025 para comparar año contra año.
        CANAL_POR_LISTA = {'bazar ed': 'BazarED Feria'}

        def _resolver_canal(partner_name: str, channel_raw: str, channel_ref: str,
                            website_name: str = '', pricelist_name: str = '') -> str:
            """
            Resuelve el canal estandarizado:
              0. website_id == 'UnionX B2b' (o similar) → 'UnionX B2B' (override)
              0b. Lista de precios de feria (CANAL_POR_LISTA) → canal de la feria
              1. Lookup cliente (partner_id.name) en Maestra Canales
              2. Si el resultado (o el channel_raw) es 'Web', subdividir por channel_ref
                 (LH→Lhotse web, SH→Simplit web, otro→UnionX web)
              3. Fallback: channel_raw normalizado (quita 'Chile' y 'Mercado ')
            """
            # 0. Override B2B
            if website_name and 'b2b' in str(website_name).lower():
                return 'UnionX B2B'
            # 0b. Feria con lista de precios propia
            if pricelist_name:
                pl = str(pricelist_name).strip().lower()
                for prefijo, canal_feria in CANAL_POR_LISTA.items():
                    if pl.startswith(prefijo):
                        return canal_feria

            canal = ''
            if partner_name:
                key = str(partner_name).strip().lower()
                if key in empresa_a_canal:
                    canal = empresa_a_canal[key]
            if not canal:
                canal = (channel_raw or '').strip()
            # Shopify directo a Odoo (sin Yuju): las tres tiendas propias entran con
            # canal 'Shopify' y se distinguen por el prefijo del channel_ref. Martín
            # migró Lhotse (17-ago) y unionx.cl (24-ago) a Shopify-directo. Igual que
            # el canal 'Web' histórico: LH→Lhotse web, SH→Simplit web, #/otro→UnionX web.
            # (Antes 'Shopify' se forzaba a 'Lhotse web' y se comía a UnionX web:
            # "Cliente UnionX.cl", que no está en la Maestra, caía en Lhotse web.)
            if canal.strip().lower() in ('shopify', 'web'):
                ref = str(channel_ref or '').upper()
                if ref.startswith('LH'):
                    return 'Lhotse web'
                if ref.startswith('SH'):
                    return 'Simplit web'
                return 'UnionX web'
            canal = _normalizar_canal_chile(canal)
            # Fallback: orden sin canal (channel vacío + cliente no mapeado, típico
            # de ventas manuales del equipo Website) -> "UnionX web" si el cliente es
            # "Cliente X" (dropship), si no -> "UnionX B2B". Evita ventas sin canal.
            if not canal and partner_name:
                pn = str(partner_name).strip().lower()
                ref = str(channel_ref or '').upper()
                # pedido boleteado a mano con la referencia del pedido web (30-nov-2026): canal de la tienda del prefijo
                if _REF_WEB_CLIENTE.match(ref):
                    return 'Lhotse web' if ref.startswith('LH') else ('Simplit web' if ref.startswith('SH') else 'UnionX web')
                if pn == 'lhotse store':
                    return 'Lhotse web'
                canal = 'UnionX web' if pn.startswith('cliente ') else 'UnionX B2B'
            return canal

        # ── Fase 1: comisión + logística directo de Odoo (ago-2026+) ──
        # Campos x_ a nivel ORDEN → se prorratean a cada SKU por su venta. Falabella
        # no tiene comisión en Odoo (→ Fase 2, matriz). Marketing fuera del margen final
        # directo. Solo aplica desde CUTOFF_ODOO_COMLOG para NO pisar el histórico
        # (ene–jul mantiene los valores del sheet de Nicole).
        CUTOFF_ODOO_COMLOG = '2026-08-01'

        # IVA (Martín 25-09): los campos de los cinco marketplaces guardan el monto CON
        # IVA (lo que el canal descuenta del pago; cuadrado al peso contra sus facturas).
        # El RAW es neto → todos se dividen por 1,19, no solo Falabella.
        _IVA = 1.19

        def _com_log_orden(o):
            ch = str(o.get('channel') or '').lower()
            if 'mercado libre' in ch or 'meli' in ch:
                # En Flex x_meli_shipping_fee = 0 desde el 24-09 (MELI no lo cobra); el
                # courier del Flex se agrega aparte con el tarifario de Recíbelo.
                return (o.get('x_meli_sale_fee') or 0) / _IVA, (o.get('x_meli_shipping_fee') or 0) / _IVA
            if 'paris' in ch:
                return (o.get('x_paris_commission') or 0) / _IVA, (abs(o.get('x_paris_shipping_charge') or 0)
                                                                   + abs(o.get('x_paris_reverse_logistics') or 0)) / _IVA
            if 'ripley' in ch:
                # x_ripley_commission == _fee: en Mirakl el IVA de comisión viene en 0 y el
                # monto ya trae IVA. Logística: x_ripley_logistics_cost (Martín 29-09).
                return (o.get('x_ripley_commission') or 0) / _IVA, abs(o.get('x_ripley_logistics_cost') or 0) / _IVA
            if 'walmart' in ch:
                # Solo comisión REAL de la liquidación (automática desde el 25-09). La
                # estimada (15% plano) queda en 0: "no estimar no liquidadas" (Andrés 17/19-ago).
                _log_w = abs(o.get('x_walmart_logistics_cost') or 0) / _IVA
                if o.get('x_walmart_commission_is_real'):
                    return (o.get('x_walmart_commission_est') or 0) / _IVA, _log_w
                return 0.0, _log_w
            if 'falabella' in ch:
                # Comisión REAL de liquidación (bruto c/IVA → neto /1.19). Solo si ya
                # está liquidada (is_real); si no, 0 (no estimar — Andrés 19-ago).
                if o.get('x_fala_commission_is_real'):
                    return (o.get('x_fala_commission_est') or 0) / 1.19, abs(o.get('x_fala_shipping_cost') or 0) / 1.19
                return 0, 0
            return (o.get('yuju_marketplace_fee') or 0), (o.get('yuju_seller_shipping_cost') or 0)

        # venta neta por orden (denominador del prorrateo)
        _venta_neta_orden = {}
        for _ln in lineas:
            _oid = _ln['order_id'][0] if _ln.get('order_id') else None
            if _oid is not None:
                _venta_neta_orden[_oid] = _venta_neta_orden.get(_oid, 0) + (_ln.get('price_subtotal') or 0)

        # ── Fase 2: matriz de tarifas (canales SIN comisión en Odoo). Falabella por
        # categoría (tarifario) + logística por modalidad; Shopify/KC % flat. Ver
        # data/planillas/matriz_tarifas_canal.xlsx y memoria channel_fee_structures.
        _fala_com, _fala_log, _flat_com, _flat_log = {}, {}, {}, {}
        _fala_com_default = 0.0
        try:
            _mtx = self.planillas_dir / 'matriz_tarifas_canal.xlsx'
            if _mtx.exists():
                _cf = pd.read_excel(_mtx, sheet_name='comision_falabella')
                _fala_com = {str(r['categoria_hijo']).strip(): float(r['pct_comision'])
                             for _, r in _cf.iterrows() if pd.notna(r.get('pct_comision'))}
                _fala_com_default = round(float(_cf['pct_comision'].mean()), 1) if len(_cf) else 0.0
                _lf = pd.read_excel(_mtx, sheet_name='logistica_falabella')
                _fala_log = {str(r['modalidad']).strip(): float(r['pct_logistica']) for _, r in _lf.iterrows()}
                _ff = pd.read_excel(_mtx, sheet_name='comision_flat_canal')
                _flat_com = {str(r['canal']).strip(): float(r['pct_comision']) for _, r in _ff.iterrows()}
                _flat_log = {str(r['canal']).strip(): float(r.get('pct_logistica', 0) or 0) for _, r in _ff.iterrows()}
                print(f"  [matriz] Falabella {len(_fala_com)} categorías + flat {list(_flat_com)}")
        except Exception as _e:
            print(f"  [matriz] omitida: {type(_e).__name__}: {_e}")

        # ── Envío tarifario BlueX/Recíbelo por comuna×peso (canales que despachamos
        # nosotros: webs, LATAM Pass, UnionX B2B, Global Reward). El envío es por PEDIDO
        # → se prorratea a cada SKU por su venta neta. Insumos: matriz hoja `envio_tarifario`
        # (comuna→9 tramos de peso) + data/planillas/pesos_sku.parquet (peso por SKU,
        # Odoo weight + fallback mediana por categoría). Comuna desde partner_shipping.
        import re as _re, unicodedata as _ud

        def _norm_com(s):
            s = str(s or '').strip().upper()
            s = ''.join(c for c in _ud.normalize('NFD', s) if _ud.category(c) != 'Mn')
            return _re.sub(r'\s+', ' ', _re.sub(r'[^A-Z0-9 ]', ' ', s)).strip()

        # Courier por canal (Andrés 24-09): LATAM, CMR y páginas web despachan con
        # Recíbelo (solo Región Metropolitana; hacia regiones cae a BlueX). El resto de
        # los canales que despachamos nosotros va por BlueX.
        _RECIBELO_CANALES = {'UnionX web', 'Lhotse web', 'Simplit web', 'Shopify', 'LATAM Pass', 'CMR'}
        _BLUEX_CANALES = {'UnionX B2B', 'Global Reward', 'Celmedia', 'Banco Bice'}
        _ENVIO_CANALES = _RECIBELO_CANALES | _BLUEX_CANALES
        _COM_ALIAS = {'SANTIAGO CENTRO': 'SANTIAGO', 'COIHAIQUE': 'COYHAIQUE', 'AISEN': 'AYSEN'}
        _BOUNDS = [0.5, 1.5, 3, 6, 10, 16, 20]   # tramos fijos t0..t6; t7 (20-50) y t8 (>50) son $/kg
        _envio_tar, _envio_def, _peso_sku, _peso_def = {}, None, {}, 0.5
        _peso_orden, _comuna_orden, _envio_orden_val = {}, {}, {}
        _envio_orden_rec, _venta_prod_orden = {}, {}
        _rec_zona, _rec_recargo, _REC_RECARGO_DEF = {}, {}, 0.0
        try:
            _mtx_e = self.planillas_dir / 'matriz_tarifas_canal.xlsx'
            _et = pd.read_excel(_mtx_e, sheet_name='envio_tarifario')
            _envio_tar = {str(r['comuna_norm']): [float(r[f't{i}']) for i in range(9)] for _, r in _et.iterrows()}
            _envio_def = _envio_tar.get('SANTIAGO')
            _pp = pd.read_parquet(self.planillas_dir / 'pesos_sku.parquet')
            _peso_sku = dict(zip(_pp['sku'].astype(str), pd.to_numeric(_pp['peso_kg'], errors='coerce').fillna(0)))
            _peso_def = float(pd.to_numeric(_pp['peso_kg'], errors='coerce').median() or 0.5)

            def _tarifa(comuna_norm, peso):
                row = _envio_tar.get(comuna_norm) or _envio_tar.get(_COM_ALIAS.get(comuna_norm, ''), _envio_def)
                if not row:
                    return 0.0
                for _i, _b in enumerate(_BOUNDS):
                    if peso <= _b:
                        return row[_i]
                return (row[7] if peso <= 50 else row[8]) * peso

            # peso por orden = Σ(peso_sku × qty)
            for _ln in lineas:
                _oid = _ln['order_id'][0] if _ln.get('order_id') else None
                _pid = _ln['product_id'][0] if _ln.get('product_id') else None
                if _oid is None:
                    continue
                _sk = str(productos_dict.get(_pid, {}).get('default_code', '') or '')
                if _sk.startswith('Delivery'):
                    continue   # la línea de envío no pesa ni recibe logística (Andrés 24-09)
                _peso_orden[_oid] = _peso_orden.get(_oid, 0) + _peso_sku.get(_sk, _peso_def) * (_ln.get('product_uom_qty') or 0)
                _venta_prod_orden[_oid] = _venta_prod_orden.get(_oid, 0) + (_ln.get('price_subtotal') or 0)

            # comuna por orden desde partner_shipping_id (real_city > city)
            _ship_pid = {oid: o['partner_shipping_id'][0] for oid, o in ordenes_dict.items() if o.get('partner_shipping_id')}
            _pids = list({p for p in _ship_pid.values() if p})
            _pcity = {}
            for _i in range(0, len(_pids), 500):
                for _r in self.odoo.search_read('res.partner', [('id', 'in', _pids[_i:_i + 500])], ['real_city', 'city']):
                    _pcity[_r['id']] = _norm_com(_r.get('real_city') or _r.get('city') or '')
            _comuna_orden = {oid: _pcity.get(pid, '') for oid, pid in _ship_pid.items()}

            # envío por orden (solo se usará en canales _ENVIO_CANALES dentro del loop)
            for _oid in _peso_orden:
                _envio_orden_val[_oid] = _tarifa(_comuna_orden.get(_oid, ''), _peso_orden[_oid])

            # Recíbelo: tarifa plana por zona (centro/Colina/rural) + recargo por tamaño.
            # Reconstruido del detalle de la factura de agosto-26 (2.891 entregas):
            # data/planillas/tarifario_recibelo.csv (comuna -> zona -> tarifa) y
            # recibelo_recargo_sku.csv (SKU -> recargo XL/3XL). Pedidos sin SKU mapeado llevan el
            # recargo promedio residual ($371) para que el total cuadre con la factura.
            try:
                _tr = pd.read_csv(self.planillas_dir / 'tarifario_recibelo.csv')
                _rec_zona = {str(r['comuna_norm']): float(r['tarifa']) for _, r in _tr.iterrows()}
                _rec_zona_tipo = {str(r['comuna_norm']): str(r['zona']) for _, r in _tr.iterrows()}
                # Desde el 1-sep-2026 Recíbelo cobra por talla (base por zona + recargo por talla; plantilla de reglas de
                # Gabriela 27-nov-2026, Same Day, neto). Talla del pedido = la mayor de sus SKU según la talla que Recíbelo cobró
                # por ese SKU en sep–oct (recibelo_talla_sku.csv); SKU sin historial = S (77% de los envíos reales son S; las medidas
                # de caja embalada de Odoo sobrestiman la talla). Next Day (desde 13-nov) no se distingue en Odoo: va como Same Day.
                _REC_DESDE_TALLA = '2026-09-01'
                _rec_tt = {}
                _rec_talla = {}
                _ORDEN_T = ['S', 'L', 'XL', '3XL', '5XL']
                try:
                    _tt = pd.read_csv(self.planillas_dir / 'recibelo_tarifa_talla.csv')
                    _rec_tt = {(str(r['zona']), str(r['talla'])): float(r['tarifa']) for _, r in _tt.iterrows()}
                    _ts = pd.read_csv(self.planillas_dir / 'recibelo_talla_sku.csv', dtype={'sku': str})
                    _rec_talla = {str(r['sku']).strip(): str(r['talla']) for _, r in _ts.iterrows()}
                except Exception as _e2:
                    print(f"  [envio] Recíbelo por talla omitido: {type(_e2).__name__}: {_e2}")
                _rr = pd.read_csv(self.planillas_dir / 'recibelo_recargo_sku.csv', dtype={'sku': str})
                _rec_recargo = {str(r['sku']).strip(): float(r['recargo']) for _, r in _rr.iterrows()}
                _REC_RECARGO_DEF = 371.0
                _skus_orden = {}
                for _ln in lineas:
                    _oid = _ln['order_id'][0] if _ln.get('order_id') else None
                    _pid = _ln['product_id'][0] if _ln.get('product_id') else None
                    if _oid is not None:
                        _skus_orden.setdefault(_oid, []).append(str(productos_dict.get(_pid, {}).get('default_code', '') or ''))
                for _oid, _sks in _skus_orden.items():
                    _cn = _comuna_orden.get(_oid, '')
                    _cn = _COM_ALIAS.get(_cn, _cn)
                    if _cn in _rec_zona:
                        _fo = str((ordenes_dict.get(_oid) or {}).get('date_order') or '')[:10]
                        if _rec_tt and _fo >= _REC_DESDE_TALLA:
                            _tl = max([_ORDEN_T.index(_rec_talla.get(x, 'S')) for x in _sks if x and not x.startswith('Delivery')] or [0])
                            _envio_orden_rec[_oid] = _rec_tt.get((_rec_zona_tipo.get(_cn, 'CENTRO'), _ORDEN_T[_tl]), _rec_zona[_cn])
                        else:
                            _rc = max([_rec_recargo.get(x, 0.0) for x in _sks] or [0.0])
                            _envio_orden_rec[_oid] = _rec_zona[_cn] + (_rc if _rc else _REC_RECARGO_DEF)
                print(f"  [envio] Recíbelo {len(_rec_zona)} comunas RM · {len(_rec_recargo)} SKUs con recargo · {len(_envio_orden_rec)} pedidos en cobertura")
            except Exception as _e:
                print(f"  [envio] Recíbelo omitido: {type(_e).__name__}: {_e}")
            print(f"  [envio] tarifario {len(_envio_tar)} comunas · pesos {len(_peso_sku)} SKUs · {len(_envio_orden_val)} pedidos costeados")
        except Exception as _e:
            print(f"  [envio] omitido: {type(_e).__name__}: {_e}")

        def _envio_linea(canal_f, orden_id_f, sku_f, qty_f, venta_f):
            """Logística de una línea de un canal que despachamos nosotros.
            Envío del pedido (Recíbelo si el canal lo usa y la comuna está en su cobertura;
            si no, BlueX) repartido por PESO de la línea (peso_sku x cantidad) sobre el peso
            de los productos del pedido; sin peso, por venta. Líneas de envío = 0.
            qty/venta negativos (NC) -> logística negativa: revierte la del producto devuelto."""
            if canal_f not in _ENVIO_CANALES or str(sku_f or '').startswith('Delivery'):
                return 0.0
            _tot = _envio_orden_val.get(orden_id_f, 0.0)
            if canal_f in _RECIBELO_CANALES and orden_id_f in _envio_orden_rec:
                _tot = _envio_orden_rec[orden_id_f]
            _po = _peso_orden.get(orden_id_f, 0)
            _pl = _peso_sku.get(str(sku_f or ''), _peso_def) * (qty_f or 0)
            if _po > 0 and qty_f:
                return _tot * _pl / _po
            _vp = _venta_prod_orden.get(orden_id_f, 0)
            return _tot * venta_f / _vp if _vp else 0.0

        # Helper comisión+logística de una fila (Venta o NC) con la lógica del canal.
        # venta_neta_signed NEGATIVO (NC) → devuelve com/log negativos = revierte la
        # comisión de la venta devuelta. Fix: las NC dejaban comisión 0 → tasa efectiva
        # inflada donde hay devoluciones (Nicole 18-ago, ej. Broadpeak LATAM 30%).
        def _comlog_fila(canal_f, cat_hijo_f, bodega_f, venta_neta_signed, orden_dict, orden_id_f, fecha_local_f):
            if not fecha_local_f or fecha_local_f < CUTOFF_ODOO_COMLOG:
                return 0.0, 0.0, ''
            # Falabella ya no va por matriz → cae a la rama Odoo (prorratea la comisión
            # real de la orden original). Ver _com_log_orden.
            if canal_f in _flat_com:
                _com = venta_neta_signed * _flat_com[canal_f] / 100.0
                _log = 0.0
                if canal_f in _ENVIO_CANALES:
                    # NC: sin SKU a mano -> reparto por venta de productos del pedido
                    _log = _envio_linea(canal_f, orden_id_f, '', 0, venta_neta_signed)
                return _com, _log, 'matriz'
            # canales con comisión/logística en Odoo (ML/Paris/Ripley/Walmart) → prorratea
            # la comisión de la ORDEN ORIGINAL por la fracción de venta devuelta.
            _com_o, _log_o = _com_log_orden(orden_dict or {})
            _vno = _venta_neta_orden.get(orden_id_f, 0)
            if _vno and (_com_o or _log_o):
                _frac = venta_neta_signed / _vno
                return _com_o * _frac, _log_o * _frac, 'odoo'
            return 0.0, 0.0, ''

        for linea in lineas:
            orden_id = linea['order_id'][0] if linea['order_id'] else None
            orden = ordenes_dict.get(orden_id, {})

            producto_id = linea['product_id'][0] if linea['product_id'] else None
            producto = productos_dict.get(producto_id, {})

            # FIX: filtrar bodega 'El Volcán' (defensa en profundidad — históricamente
            # se llamaba así, hoy la bodega ya no tiene "volcán" en el nombre pero
            # el filtro real efectivo está más abajo por canal_raw)
            bodega_nombre = orden.get('warehouse_id', [None, ''])[1] if orden.get('warehouse_id') else ''
            if 'volcán' in (bodega_nombre or '').lower() or 'volcan' in (bodega_nombre or '').lower():
                continue

            # Obtener TODAS las facturas POSTED asociadas (FAC + BEL si aplica).
            # No invoice posted ⇒ no fila (descarta pedidos 'cancel' sin facturas reales).
            facturas_orden = []
            if orden.get('invoice_ids'):
                for inv_id in orden['invoice_ids']:
                    f = facturas_dict.get(inv_id)
                    if f and f.get('state') == 'posted' and f.get('move_type') == 'out_invoice':
                        facturas_orden.append(f)
            if not facturas_orden:
                # Para pedidos en sale/done sin factura aún (ej. pendientes de facturar),
                # generar UNA fila placeholder. Para pedidos 'cancel' sin factura, skip.
                if orden.get('state') == 'cancel':
                    continue
                facturas_orden = [None]

            # Parsear fechas — Odoo guarda date_order en UTC, convertir a hora Chile
            fecha_venta = orden.get('date_order', '')
            fecha_dt_utc = pd.to_datetime(fecha_venta) if fecha_venta else pd.NaT
            fecha_dt = _utc_to_chile(fecha_dt_utc)
            hora_venta = fecha_dt.strftime('%H:%M:%S') if pd.notna(fecha_dt) else ''
            hora_venta_num = int(fecha_dt.hour) if pd.notna(fecha_dt) else 0
            fecha_venta_local = fecha_dt.strftime('%Y-%m-%d') if pd.notna(fecha_dt) else ''

            # Línea: separar bruto (con IVA) y neto (sin IVA)
            # price_subtotal = sin IVA (neto), price_total = con IVA (bruto)
            venta_neta_pre_nc = linea.get('price_subtotal', 0)
            venta_bruta_pre_nc = linea.get('price_total', venta_neta_pre_nc * 1.19)
            venta_bruta = venta_neta_pre_nc  # mantenemos nombre interno = neto para cálculos margen

            # Cantidades
            cantidad = linea.get('product_uom_qty', 0)
            costo_unitario = linea.get('purchase_price', 0)
            costo_total = costo_unitario * cantidad

            # P4 (Nicole 16-jun): estado de despacho desde qty_delivered de la línea
            qty_del = linea.get('qty_delivered', 0) or 0
            estado_despacho = ('Despachado' if (cantidad and qty_del >= cantidad)
                               else ('Parcial' if qty_del > 0 else 'Pendiente'))

            # Márgenes (venta_bruta interno = neto de la línea)
            margen_front = venta_bruta - costo_total
            # Fase 1: comisión + logística prorrateadas desde Odoo (ago-2026+). Marketing
            # queda FUERA del margen final directo. Falabella queda en 0 hasta Fase 2.
            comision = 0.0
            logistica = 0.0
            marketing = 0.0
            fuente_comision = ''   # trazabilidad: odoo / matriz / '' (Fase 3a)
            if fecha_venta_local >= CUTOFF_ODOO_COMLOG:
                _com_o, _log_o = _com_log_orden(orden)
                _vno = _venta_neta_orden.get(orden_id, 0)
                if _vno:
                    _frac = venta_bruta / _vno   # neto línea / neto orden
                    comision = _com_o * _frac     # comisión = % del precio → por venta
                    # Logística del pedido → por PESO de la línea; la línea de envío no lleva.
                    _sk_l = str(producto.get('default_code', '') or '')
                    if _sk_l.startswith('Delivery'):
                        _frac_log = 0.0
                    else:
                        _po_l = _peso_orden.get(orden_id, 0)
                        _frac_log = (_peso_sku.get(_sk_l, _peso_def) * (cantidad or 0) / _po_l) if _po_l > 0 else _frac
                    logistica = _log_o * _frac_log
                    # MELI Flex: el courier (Recíbelo en RM) es factura aparte, no de MELI.
                    if (str(orden.get('x_meli_logistic_type') or '') == 'self_service'
                            and orden_id in _envio_orden_rec):
                        logistica += _envio_orden_rec[orden_id] * _frac_log
                    if comision or logistica:
                        fuente_comision = 'odoo'
            mg_final = margen_front - comision - logistica  # sin marketing (Andrés)

            # Comisión %
            comision_pct = (comision / venta_bruta * 100) if venta_bruta > 0 else 0

            # Tipo Negocio + KAM se resuelven después por canal estandarizado
            tipo_negocio = ''
            kam = ''

            # Enriquecimiento con Matriz Productos
            sku = producto.get('default_code', '')
            categoria_macro = ''
            categoria_padre = ''
            categoria_hijo = ''
            categoria_comercial = ''
            marca_matriz = ''
            proveedor_matriz = ''
            pack_matriz = ''
            estado_sku_matriz = ''
            tipo_marca_matriz = ''

            if not matriz_productos.empty and sku:
                sku_col = 'SKU' if 'SKU' in matriz_productos.columns else 'Referencia interna'
                # Normalizar SKU para que match int/str
                matriz_sku_str = matriz_productos[sku_col].astype(str).str.strip()
                match = matriz_productos[matriz_sku_str == str(sku).strip()]
                if not match.empty:
                    row = match.iloc[0]
                    for col in matriz_productos.columns:
                        c_lower = col.lower()
                        v = row.get(col, '')
                        if pd.isna(v): v = ''
                        if 'macro' in c_lower:
                            categoria_macro = v
                        elif 'padre' in c_lower and 'macro' not in c_lower:
                            categoria_padre = v
                        elif 'hijo' in c_lower:
                            categoria_hijo = v
                        elif 'comercial' in c_lower:
                            categoria_comercial = v
                        elif col == 'Marca':
                            marca_matriz = v
                        elif col == 'Proveedor':
                            proveedor_matriz = v
                        elif col == 'Pack':
                            pack_matriz = v
                        elif col == 'In/out':
                            estado_sku_matriz = v
                        elif col == 'Estado marca':
                            # Tipo Marca = Estado marca (In/Out)
                            tipo_marca_matriz = v

            # Resolver canal (B2B website -> cliente Maestra -> fallback channel_raw)
            partner_name = orden.get('partner_id', [None, ''])[1] if orden.get('partner_id') else ''
            channel_raw_odoo = orden.get('channel', '') or ''
            channel_ref_odoo = _ref_web(orden)
            website_name = ''
            if orden.get('website_id'):
                w = orden['website_id']
                website_name = w[1] if isinstance(w, (list, tuple)) and len(w) > 1 else str(w)
            pl = orden.get('pricelist_id')
            pricelist_name = pl[1] if isinstance(pl, (list, tuple)) and len(pl) > 1 else ''
            canal_raw = _resolver_canal(partner_name, channel_raw_odoo, channel_ref_odoo, website_name, pricelist_name)

            # Excluir clientes duplicados marcados en Odoo ("ZZ-DUPLICADO NO USAR (usar id N)")
            if partner_name and ('zz-duplicado' in partner_name.lower() or 'no usar' in partner_name.lower()):
                continue

            # Fusión de canales con variantes de capitalización (Drive y Odoo difieren)
            CANAL_CANONICO = {
                'sp digital': 'SP Digital',
                'exporunning': 'ExpoRunning',
            }
            if canal_raw:
                key = canal_raw.strip().lower()
                if key in CANAL_CANONICO:
                    canal_raw = CANAL_CANONICO[key]

            # FIX: filtrar canales que se cargan manualmente (offline) — no traer de Odoo
            # El Volcán: SIEMPRE excluir. Es bodega de consignación; las ventas se cargan
            # a mano (canal aparece como "El Volcan"/"El Volcán" en Odoo). Stock sí se
            # contabiliza en otros módulos (es consignación nuestra).
            canal_norm = (canal_raw or '').strip().lower().replace('á', 'a')
            if canal_norm == 'el volcan':
                continue
            # SAWA: solo excluir abril 2026 (cargado manual). Mayo en adelante sí auto-sync.
            if canal_raw in ('Sawa', 'sawa', 'SAWA'):
                fecha_venta_str = str(orden.get('date_order', ''))[:10]  # YYYY-MM-DD
                if '2026-04-01' <= fecha_venta_str <= '2026-04-30':
                    continue  # abril 2026: no traer

            # Resolver Tipo Negocio + KAM por canal (lookup en mapping del histórico)
            tn_info = canal_a_tn.get(canal_raw, {})
            tipo_negocio = tn_info.get('tipo_negocio', '') or tipo_negocio
            kam = tn_info.get('kam', '') or kam

            # Generar UNA fila por cada factura asociada al pedido (FAC + BEL si aplica)
            for factura in facturas_orden:
                # Aplicar neteo si esta factura tiene NC
                venta_neta_post_nc = venta_neta_pre_nc       # sin IVA, post-NC
                venta_bruta_post_nc = venta_bruta_pre_nc     # con IVA, post-NC
                if factura and factura.get('id') in totales_netos:
                    factura_id = factura['id']
                    total_neto_factura = totales_netos[factura_id]
                    if venta_neta_pre_nc > 0:
                        fact_total_neto = factura.get('amount_untaxed', factura.get('amount_total', venta_neta_pre_nc))
                        if fact_total_neto > 0:
                            ratio = total_neto_factura / fact_total_neto
                            venta_neta_post_nc = venta_neta_pre_nc * ratio
                            venta_bruta_post_nc = venta_bruta_pre_nc * ratio
                # Variables para cálculos margen (basados en NETO, no IVA)
                venta_neta = venta_neta_post_nc

                # ── Fase 2: comisión/logística de canales SIN dato en Odoo (matriz) ──
                # Shopify/KC/LATAM/webs/B2B/GRS: % flat + envío tarifario. Falabella YA NO
                # va por matriz: su comisión real entra por Odoo (Fase 1, x_fala_*) desde
                # el 6-ago (Andrés 19-ago). El tarifario queda solo como referencia.
                if fecha_venta_local >= CUTOFF_ODOO_COMLOG:
                    _pc = None
                    _pl = 0.0
                    if canal_raw in _flat_com:
                        _pc = _flat_com[canal_raw]
                        _pl = _flat_log.get(canal_raw, 0.0)
                    elif canal_raw in _ENVIO_CANALES:
                        _pc = 0.0   # despachamos nosotros pero sin comisión en la matriz (Celmedia, Banco Bice)
                    if _pc is not None:
                        comision = venta_neta * _pc / 100.0
                        # Logística: canales que despachamos nosotros → envío tarifario
                        # BlueX/Recíbelo por comuna×peso (envío del pedido prorrateado por
                        # venta neta de la línea). Resto → % flat de la matriz (hoy 0).
                        if canal_raw in _ENVIO_CANALES:
                            _vl = linea.get('price_subtotal') or 0
                            _ratio = (venta_neta / _vl) if _vl else 1.0   # neteo de NC en la misma línea
                            logistica = _envio_linea(canal_raw, orden_id, sku, cantidad, venta_neta) * _ratio
                        else:
                            logistica = venta_neta * _pl / 100.0
                        mg_final = (venta_neta - costo_total) - comision - logistica
                        comision_pct = (comision / venta_neta * 100) if venta_neta > 0 else 0
                        fuente_comision = 'matriz'

                data.append({
                    'Tipo Movimiento': 'Venta',
                    'Linea ID': linea.get('id'),  # id único de sale.order.line → dedup correcto (canjes legítimos vs duplicados-fantasma del JOIN)
                    'Bodega': bodega_nombre,
                    'Documento': factura.get('name', '') if factura else '',
                    'Fecha Documento': factura.get('invoice_date', '') if factura else '',
                    'Pedido': _pedido_limpio(orden.get('name', '')),
                    'Pedido Marketplace': (orden.get('channel_order_reference', '') or '') or (channel_ref_odoo if canal_raw in _CANALES_WEB else ''),
                    'Yuju Pack Id': orden.get('yuju_pack_id', '') or '',
                    'Ref Cliente': orden.get('client_order_ref', '') or '',
                    'Estado Pedido': orden.get('state', ''),
                    'Tipo Despacho': estado_despacho,
                    'SKU': sku,
                    'Canal': canal_raw,
                    'Fecha Venta': fecha_venta_local,
                    'Hora Venta': hora_venta,
                    'Producto': producto.get('name', ''),
                    'Categoría macro': categoria_macro,
                    'Categoría padre': categoria_padre,
                    'Categoría hijo': categoria_hijo,
                    'Categoría comercial': categoria_comercial,
                    'Estado SKU': estado_sku_matriz,
                    'Pack': pack_matriz,
                    'Marca': marca_matriz or (producto.get('manufacturer_id', [None, ''])[1] if producto.get('manufacturer_id') else ''),
                    'Proveedor': proveedor_matriz,
                    'Tipo Marca': tipo_marca_matriz,
                    'Tipo Compra': '',
                    'Tipo Negocio': tipo_negocio,
                    'KAM': kam,
                    'Estado Canal': '',
                    'Año venta': fecha_dt.year if pd.notna(fecha_dt) else '',
                    'Mes venta': fecha_dt.month if pd.notna(fecha_dt) else '',
                    'Semana venta': fecha_dt.isocalendar()[1] if pd.notna(fecha_dt) else '',
                    'Día semana': fecha_dt.dayofweek if pd.notna(fecha_dt) else '',
                    'Hora venta': hora_venta_num,  # int hora del día (0-23)
                    'Cantidad': cantidad,
                    'Venta bruta': venta_bruta_post_nc,   # CON IVA (compatible histórico)
                    'Venta Neta': venta_neta_post_nc,     # SIN IVA
                    'Costo Unitario': costo_unitario,
                    'Costo Total': costo_total,
                    'Margen Front': venta_neta - costo_total,   # vs neta
                    'Comision %': comision_pct,
                    'Comisión': comision,
                    'Logística': logistica,
                    'Marketing': marketing,
                    'Fuente Comisión': fuente_comision,   # trazabilidad odoo/matriz (Fase 3a)
                    'Mg final': mg_final
                })

        df = pd.DataFrame(data)

        # Helper: lookup de matriz productos por SKU (mismo formato que el bloque de ventas)
        def _matriz_lookup(sku_val):
            out = {
                'categoria_macro': '', 'categoria_padre': '', 'categoria_hijo': '',
                'categoria_comercial': '', 'marca': '', 'proveedor': '',
                'pack': '', 'estado_sku': '', 'tipo_marca': '',
            }
            if matriz_productos.empty or not sku_val:
                return out
            sku_col = 'SKU' if 'SKU' in matriz_productos.columns else 'Referencia interna'
            matriz_sku_str = matriz_productos[sku_col].astype(str).str.strip()
            match = matriz_productos[matriz_sku_str == str(sku_val).strip()]
            if match.empty:
                return out
            row = match.iloc[0]
            for col in matriz_productos.columns:
                c_lower = col.lower()
                v = row.get(col, '')
                if pd.isna(v): v = ''
                if 'macro' in c_lower:
                    out['categoria_macro'] = v
                elif 'padre' in c_lower and 'macro' not in c_lower:
                    out['categoria_padre'] = v
                elif 'hijo' in c_lower:
                    out['categoria_hijo'] = v
                elif 'comercial' in c_lower:
                    out['categoria_comercial'] = v
                elif col == 'Marca':
                    out['marca'] = v
                elif col == 'Proveedor':
                    out['proveedor'] = v
                elif col == 'Pack':
                    out['pack'] = v
                elif col == 'In/out':
                    out['estado_sku'] = v
                elif col == 'Estado marca':
                    out['tipo_marca'] = v
            return out

        # Indexar líneas NC por move_id (NC id) para lookup rápido
        nc_lineas_by_move = {}
        if nc_lineas:
            for nl in nc_lineas:
                mid = nl['move_id'][0] if nl.get('move_id') else None
                if mid is None:
                    continue
                nc_lineas_by_move.setdefault(mid, []).append(nl)
        if sale_lines_dict is None:
            sale_lines_dict = {ln['id']: ln for ln in lineas}

        # AGREGAR LÍNEAS SEPARADAS PARA NOTAS DE CRÉDITO (una fila por SKU devuelto)
        # Si la NC tiene invoice_line_ids → una fila por línea con SKU/marca/costo exactos.
        # Si no tiene líneas (fallback) → una fila agregada con costo proporcional (legacy).
        if ncs:
            nc_data = []

            # Exclusiones de canales que NO entran automáticos (consignación, ventas manuales).
            # Las ventas de estos canales se cargan vía manual_externa_facturas.csv.
            # Coherente con la exclusión de Ventas en _construir_dataset_raw línea ~990.
            CANALES_EXCLUIDOS_NC = {'el volcan', 'sodimac corp', 'el volcán'}

            # NC cuya boleta/factura original es de un pedido FUERA de la ventana del extract
            # (el pedido no viene en ordenes_dict): la fila salía sin Marketplace Reference ni
            # Yuju Pack Id (Gabriela 9-dic-2026: ~50% de las NC de marketplaces). Se buscan en
            # Odoo SOLO esos dos identificadores, por la factura original; no cambia canal,
            # bodega, pedido ni montos de la fila.
            _ids_nc_huerfana = {}
            try:
                _fact_con_orden = set()
                for _o in ordenes_dict.values():
                    _fact_con_orden.update(_o.get('invoice_ids') or [])
                _huerf = set()
                for _nc in ncs:
                    _fo = _nc.get('reversed_entry_id') or _nc.get('reversal_move_id')
                    _fo = _fo[0] if isinstance(_fo, (list, tuple)) else _fo
                    if _fo and _fo not in _fact_con_orden:
                        _huerf.add(_fo)
                _huerf = sorted(_huerf)
                for _i in range(0, len(_huerf), 200):
                    _lote = set(_huerf[_i:_i + 200])
                    for _so in self.odoo.search_read('sale.order', [('invoice_ids', 'in', list(_lote))],
                                                     ['invoice_ids', 'channel_order_reference', 'yuju_pack_id']):
                        for _fid in (_so.get('invoice_ids') or []):
                            if _fid in _lote:   # filtro en Python: no confiar solo en el dominio
                                _ids_nc_huerfana.setdefault(_fid, (_so.get('channel_order_reference') or '', _so.get('yuju_pack_id') or ''))
                if _huerf:
                    print(f"    [NC-ref] {len(_huerf):,} facturas originales sin pedido en la ventana · {len(_ids_nc_huerfana):,} con pedido encontrado en Odoo", flush=True)
            except Exception as _e:
                print(f"    [WARN] NC-ref: no se pudo buscar el pedido de las NC huérfanas: {str(_e)[:120]}", flush=True)
                _ids_nc_huerfana = {}

            for nc in ncs:
                    nc_id = nc.get('id')
                    # Usar monto sin IVA para que matchee con price_subtotal de las líneas
                    nc_amount = nc.get('amount_untaxed', nc.get('amount_total', 0))

                    # Obtener la factura original que revierte esta NC
                    factura_orig_id = None
                    if nc.get('reversed_entry_id'):
                        factura_orig_id = nc['reversed_entry_id'][0] if isinstance(nc['reversed_entry_id'], (list, tuple)) else nc['reversed_entry_id']
                    elif nc.get('reversal_move_id'):
                        factura_orig_id = nc['reversal_move_id'][0] if isinstance(nc['reversal_move_id'], (list, tuple)) else nc['reversal_move_id']

                    factura_orig = facturas_dict.get(factura_orig_id) if factura_orig_id else None

                    # Obtener la orden asociada a la factura original
                    orden_orig = None
                    if factura_orig:
                        for orden in ordenes_dict.values():
                            if factura_orig_id in (orden.get('invoice_ids') or []):
                                orden_orig = orden
                                break

                    # ════════════════════════════════════════════════════════════
                    # FIX ANULACIÓN BOLETA→FACTURA (bug detectado por Nicole 28-jul-2026)
                    # ════════════════════════════════════════════════════════════
                    # Cuando un cliente pide factura, Odoo ANULA la boleta con esta NC
                    # (reversed_entry = la BOLETA) y reemite una FACTURA. El extract genera
                    # filas Venta para boleta Y factura (misma sale.order.line); el dedup por
                    # Linea ID descarta la boleta y deja la factura. Pero esta NC (que revierte
                    # la boleta ya descartada) sobrevive como "Devolución" y termina restando la
                    # FACTURA real → net cero, venta borrada.
                    # REGLA: si la NC revierte una BOLETA (BEL) y el mismo pedido tiene además una
                    # FACTURA (FAC), es una conversión boleta→factura → NO emitir la Devolución
                    # (la venta real es la factura). Las devoluciones REALES (NC revierte la
                    # factura, o boleta sin factura reemitida) NO entran acá y siguen restando.
                    if factura_orig and orden_orig and os.environ.get('DISABLE_NC_ANULACION_FIX') != '1':
                        _doc_rev = (factura_orig.get('name', '') or '').upper()
                        if _doc_rev.startswith('BEL'):
                            _inv_ids = orden_orig.get('invoice_ids') or []
                            _tiene_factura = any(
                                (facturas_dict.get(iid, {}).get('name', '') or '').upper().startswith('FAC')
                                for iid in _inv_ids
                            )
                            if _tiene_factura:
                                continue  # anulación boleta→factura: la factura es la venta real

                    if factura_orig:  # Crear línea NC incluso sin orden asociada
                        # Si no tenemos la orden, usar datos de la factura original
                        if not orden_orig:
                            # Crear un objeto "orden" ficticio basado en la factura.
                            # channel vacío para que el fallback FAC/BEL/Ajustes (más abajo)
                            # pueda decidir el canal correcto.
                            orden_orig = {
                                'name': f"Factura {factura_orig.get('name', '')}",
                                'channel': '',
                                'state': 'sale',
                                'warehouse_id': [None, 'Bodega Central'],
                            }

                        # Fecha de la NC. OJO: `invoice_date` es un DATE de Odoo (sin
                        # hora ni zona), NO un timestamp UTC → convertirlo a hora Chile
                        # le resta 4 h y lo manda al día ANTERIOR. Eso hacía que las NC
                        # emitidas un día restaran del día previo: el 02-sep-2026, 132 NC
                        # ($5,8 M) cayeron en el 01-sep y se "comieron" la venta del día
                        # (Falabella -$3,7 M, Meli -$2,2 M). Se usa tal cual.
                        fecha_nc = nc.get('invoice_date', '')
                        fecha_dt = pd.to_datetime(fecha_nc) if fecha_nc else pd.NaT
                        hora_nc = fecha_dt.strftime('%H:%M:%S') if pd.notna(fecha_dt) else ''
                        hora_nc_num = int(fecha_dt.hour) if pd.notna(fecha_dt) else 0

                        # ════════════════════════════════════════════════════════════
                        # RESOLUCIÓN DE CANAL PARA NCs (skill embebida 26-may-2026)
                        # ════════════════════════════════════════════════════════════
                        # Orden de intentos (de más específico a más genérico):
                        #
                        # 1. Partner del SO original → Maestra Canales (caso normal)
                        # 2. Partner de la NC misma → Maestra Canales
                        # 3. Partner de la factura original → Maestra Canales
                        # 4. Heurística por tipo de documento contable:
                        #    - FAC*  → "UnionX B2B"  (facturas = B2B típico)
                        #    - BEL*  → "UnionX web"  (boletas = B2C web)
                        # 5. Fallback final → "Ajustes contables" (NO "NC sin orden")
                        #
                        # Esto resuelve el caso de NCs huérfanas (sin partner mapeado).
                        # Antes esas filas quedaban con canal="NC sin orden" sin TN/KAM
                        # → distorsionaba reportes por canal.
                        # ════════════════════════════════════════════════════════════
                        partner_nc = ''
                        if orden_orig and orden_orig.get('partner_id'):
                            partner_nc = orden_orig['partner_id'][1] if isinstance(orden_orig['partner_id'], (list, tuple)) else ''
                        if not partner_nc and nc.get('partner_id'):
                            partner_nc = nc['partner_id'][1] if isinstance(nc['partner_id'], (list, tuple)) else ''
                        if not partner_nc and factura_orig and factura_orig.get('partner_id'):
                            partner_nc = factura_orig['partner_id'][1] if isinstance(factura_orig['partner_id'], (list, tuple)) else ''
                        _pl_nc = orden_orig.get('pricelist_id') if orden_orig else None
                        canal_nc = _resolver_canal(
                            partner_nc,
                            (orden_orig.get('channel') if orden_orig else '') or '',
                            _ref_web(orden_orig),
                            '',
                            _pl_nc[1] if isinstance(_pl_nc, (list, tuple)) and len(_pl_nc) > 1 else ''
                        )

                        # Fallback por tipo de documento contable (FAC vs BEL).
                        # También cubrir el string legacy "NC sin orden" por si quedó
                        # cacheado en alguna ruta.
                        if not canal_nc or canal_nc == 'NC sin orden':
                            doc_name = (factura_orig.get('name', '') if factura_orig else '').upper()
                            if doc_name.startswith('FAC'):
                                canal_nc = 'UnionX B2B'
                            elif doc_name.startswith('BEL'):
                                canal_nc = 'UnionX web'
                            else:
                                canal_nc = 'Ajustes contables'

                        # SKIP: canales excluidos (El Volcán, Sodimac Corp) — consignación
                        # o ventas manuales. Sus NCs (ej. cierre de mes) NO deben entrar al
                        # parquet auto-sync, ya que las ventas tampoco están y solo aportan
                        # ruido negativo a los reportes por canal.
                        canal_norm_nc = (canal_nc or '').strip().lower().replace('á', 'a')
                        if canal_norm_nc in CANALES_EXCLUIDOS_NC:
                            continue

                        # Tipo Negocio + KAM para NC
                        tn_info_nc = canal_a_tn.get(canal_nc, {})
                        tipo_negocio_nc = tn_info_nc.get('tipo_negocio', '')
                        kam_nc = tn_info_nc.get('kam', '')

                        # Si el canal es fallback "Ajustes contables", asignar TN explícito
                        if canal_nc == 'Ajustes contables' and not tipo_negocio_nc:
                            tipo_negocio_nc = 'Ajustes contables'

                        # FIX MARGEN NC: aplicar costo proporcional de la factura original.
                        # Mg de devolución = -venta_neta + costo_proporcional
                        # Estimamos costo proporcional usando el % margen de la orden original:
                        # - factura_total = monto factura
                        # - costo_total_orden = SUM(costo_total) de líneas de la orden
                        # - ratio_costo = costo_total_orden / factura_total
                        # - costo_nc_proporcional = abs(nc_amount) * ratio_costo
                        nc_amount_abs = abs(nc_amount)  # sin IVA (amount_untaxed)
                        nc_amount_bruto_abs = abs(nc.get('amount_total', nc_amount * 1.19))  # con IVA
                        costo_nc = 0
                        if orden_orig and orden_orig.get('id') and factura_orig:
                            orden_id_orig = orden_orig['id']
                            factura_total = factura_orig.get('amount_untaxed', factura_orig.get('amount_total', 0)) or 0
                            # Sumar costos de líneas de la orden original
                            costo_orden = 0
                            for ln in lineas:
                                ord_id_ln = ln['order_id'][0] if ln.get('order_id') else None
                                if ord_id_ln == orden_id_orig:
                                    qty = ln.get('product_uom_qty', 0) or 0
                                    pp = ln.get('purchase_price', 0) or 0
                                    costo_orden += qty * pp
                            if factura_total > 0:
                                ratio = costo_orden / factura_total
                                costo_nc = nc_amount_abs * ratio

                        # margen NC = venta_neta - costo_total = (-nc_amount) - (-costo_nc) = -nc_amount + costo_nc
                        margen_nc = -nc_amount_abs + costo_nc

                        bodega_nc = orden_orig.get('warehouse_id', [None, ''])[1] if orden_orig.get('warehouse_id') else ''
                        pedido_nc = _pedido_limpio(orden_orig.get('name', ''))
                        estado_ped_nc = orden_orig.get('state', '')
                        # P3 (Nicole 16-jun): Fecha Venta de la NC = fecha de la ORDEN ORIGINAL
                        # (no la de la NC). 'Fecha Documento' conserva la fecha de la NC.
                        _do = (orden_orig or {}).get('date_order')
                        _fv_dt = _utc_to_chile(pd.to_datetime(_do)) if _do else fecha_dt
                        if pd.isna(_fv_dt):
                            _fv_dt = fecha_dt
                        anio_nc = _fv_dt.year if pd.notna(_fv_dt) else ''
                        mes_nc = _fv_dt.month if pd.notna(_fv_dt) else ''
                        sem_nc = _fv_dt.isocalendar()[1] if pd.notna(_fv_dt) else ''
                        dia_nc = _fv_dt.dayofweek if pd.notna(_fv_dt) else ''
                        fecha_v_nc = _fv_dt.strftime('%Y-%m-%d') if pd.notna(_fv_dt) else ''

                        lineas_nc = nc_lineas_by_move.get(nc_id, []) if nc_id else []

                        if lineas_nc:
                            # B1: una fila por línea de la NC, con SKU/marca/categoría reales
                            # y costo exacto del sale.order.line original.
                            for nl in lineas_nc:
                                prod_id_nc = nl['product_id'][0] if nl.get('product_id') else None
                                producto_nc = productos_dict.get(prod_id_nc, {}) if prod_id_nc else {}
                                sku_nc = producto_nc.get('default_code', '') or ''
                                prod_nombre_nc = producto_nc.get('name', '') or ''

                                m = _matriz_lookup(sku_nc)

                                # purchase_price del sale.order.line original (costo congelado al momento de venta)
                                costo_unit_nc = 0
                                for sid in (nl.get('sale_line_ids') or []):
                                    sl = sale_lines_dict.get(sid)
                                    if sl and sl.get('purchase_price'):
                                        costo_unit_nc = sl['purchase_price']
                                        break

                                qty_nc = nl.get('quantity', 0) or 0
                                venta_neta_ln = -(nl.get('price_subtotal', 0) or 0)
                                venta_bruta_ln = -(nl.get('price_total', 0) or (nl.get('price_subtotal', 0) or 0) * 1.19)
                                costo_total_ln = -(costo_unit_nc * qty_nc)
                                margen_ln = venta_neta_ln - costo_total_ln  # = -venta + costo recuperado
                                # Comisión/logística revertidas (negativas): la devolución
                                # recupera la comisión que se cobró en la venta original.
                                com_nc, log_nc, fuente_nc = _comlog_fila(
                                    canal_nc, m['categoria_hijo'], bodega_nc, venta_neta_ln,
                                    orden_orig or {}, (orden_orig or {}).get('id'), fecha_v_nc)
                                comision_pct_nc = (com_nc / venta_neta_ln * 100) if venta_neta_ln else 0
                                mg_final_ln = margen_ln - com_nc - log_nc

                                nc_data.append({
                                    'Tipo Movimiento': 'Devolución',
                                    'Bodega': bodega_nc,
                                    'Documento': nc.get('name', ''),
                                    'Fecha Documento': fecha_nc,
                                    'Pedido': pedido_nc,
                                    'Pedido Marketplace': orden_orig.get('channel_order_reference', '') or _ids_nc_huerfana.get(factura_orig_id, ('', ''))[0],
                                    'Yuju Pack Id': orden_orig.get('yuju_pack_id', '') or _ids_nc_huerfana.get(factura_orig_id, ('', ''))[1],
                                    'Ref Cliente': orden_orig.get('client_order_ref', '') or '',
                                    'Linea ID': f"N{nl.get('id')}",  # id de account.move.line (prefijo N: no colisiona con sale.order.line de Venta)
                                    'Estado Pedido': estado_ped_nc,
                                    'Tipo Despacho': '',
                                    'SKU': sku_nc,
                                    'Canal': canal_nc,
                                    'Fecha Venta': fecha_v_nc,
                                    'Hora Venta': hora_nc,
                                    'Producto': prod_nombre_nc or f"Nota de Crédito de {factura_orig.get('name', 'Factura')}",
                                    'Categoría macro': m['categoria_macro'],
                                    'Categoría padre': m['categoria_padre'],
                                    'Categoría hijo': m['categoria_hijo'],
                                    'Categoría comercial': m['categoria_comercial'],
                                    'Estado SKU': m['estado_sku'],
                                    'Pack': m['pack'],
                                    'Marca': m['marca'],
                                    'Proveedor': m['proveedor'],
                                    'Tipo Marca': m['tipo_marca'],
                                    'Tipo Compra': '',
                                    'Tipo Negocio': tipo_negocio_nc,
                                    'KAM': kam_nc,
                                    'Estado Canal': '',
                                    'Año venta': anio_nc,
                                    'Mes venta': mes_nc,
                                    'Semana venta': sem_nc,
                                    'Día semana': dia_nc,
                                    'Hora venta': hora_nc_num,
                                    'Cantidad': -qty_nc,  # NEGATIVO: cantidad devuelta
                                    'Venta bruta': venta_bruta_ln,
                                    'Venta Neta': venta_neta_ln,
                                    'Costo Unitario': costo_unit_nc,
                                    'Costo Total': costo_total_ln,
                                    'Margen Front': margen_ln,
                                    'Comision %': comision_pct_nc,
                                    'Comisión': com_nc,
                                    'Logística': log_nc,
                                    'Marketing': 0,
                                    'Fuente Comisión': fuente_nc,
                                    'Mg final': mg_final_ln,
                                })
                        else:
                            # Fallback legacy: NC sin invoice_line_ids → fila agregada con costo proporcional
                            com_ncf, log_ncf, fuente_ncf = _comlog_fila(
                                canal_nc, '', bodega_nc, -nc_amount_abs,
                                orden_orig or {}, (orden_orig or {}).get('id'), fecha_v_nc)
                            comision_pct_ncf = (com_ncf / (-nc_amount_abs) * 100) if nc_amount_abs else 0
                            nc_data.append({
                                'Tipo Movimiento': 'Devolución',
                                'Bodega': bodega_nc,
                                'Documento': nc.get('name', ''),
                                'Fecha Documento': fecha_nc,
                                'Pedido': pedido_nc,
                                'Pedido Marketplace': orden_orig.get('channel_order_reference', '') or _ids_nc_huerfana.get(factura_orig_id, ('', ''))[0],
                                'Yuju Pack Id': orden_orig.get('yuju_pack_id', '') or _ids_nc_huerfana.get(factura_orig_id, ('', ''))[1],
                                'Ref Cliente': orden_orig.get('client_order_ref', '') or '',
                                'Estado Pedido': estado_ped_nc,
                                'Tipo Despacho': '',
                                'SKU': '',
                                'Canal': canal_nc,
                                'Fecha Venta': fecha_v_nc,
                                'Hora Venta': hora_nc,
                                'Producto': f"Nota de Crédito de {factura_orig.get('name', 'Factura')}",
                                'Categoría macro': '',
                                'Categoría padre': '',
                                'Categoría hijo': '',
                                'Categoría comercial': '',
                                'Estado SKU': '',
                                'Pack': '',
                                'Marca': '',
                                'Proveedor': '',
                                'Tipo Marca': '',
                                'Tipo Compra': '',
                                'Tipo Negocio': tipo_negocio_nc,
                                'KAM': kam_nc,
                                'Estado Canal': '',
                                'Año venta': anio_nc,
                                'Mes venta': mes_nc,
                                'Semana venta': sem_nc,
                                'Día semana': dia_nc,
                                'Hora venta': hora_nc_num,
                                'Cantidad': 1,
                                'Venta bruta': -nc_amount_bruto_abs,
                                'Venta Neta': -nc_amount_abs,
                                'Costo Unitario': 0,
                                'Costo Total': -costo_nc,
                                'Margen Front': margen_nc,
                                'Comision %': comision_pct_ncf,
                                'Comisión': com_ncf,
                                'Logística': log_ncf,
                                'Marketing': 0,
                                'Fuente Comisión': fuente_ncf,
                                'Mg final': margen_nc - com_ncf - log_ncf,
                            })

            # Agregar las filas de NC al DataFrame
            if nc_data:
                df_nc = pd.DataFrame(nc_data)
                df = pd.concat([df, df_nc], ignore_index=True)

        # Asegurar orden exacto de columnas (41 columnas: 40 RAW originales + Venta Neta)
        columnas_raw = [
            'Tipo Movimiento', 'Bodega', 'Documento', 'Fecha Documento', 'Pedido',
            'Estado Pedido', 'Tipo Despacho', 'SKU', 'Canal', 'Fecha Venta',
            'Hora Venta', 'Producto', 'Categoría macro', 'Categoría padre', 'Categoría hijo',
            'Categoría comercial', 'Estado SKU', 'Pack', 'Marca', 'Proveedor',
            'Tipo Marca', 'Tipo Compra', 'Tipo Negocio', 'KAM', 'Estado Canal',
            'Año venta', 'Mes venta', 'Semana venta', 'Día semana', 'Hora venta',
            'Cantidad', 'Venta bruta', 'Venta Neta', 'Costo Unitario', 'Costo Total', 'Margen Front',
            'Comision %', 'Comisión', 'Logística', 'Marketing', 'Mg final',
            'Fuente Comisión',
            'Pedido Marketplace', 'Yuju Pack Id', 'Ref Cliente', 'Linea ID'
        ]

        # Asegurar que todas las columnas existan
        for col in columnas_raw:
            if col not in df.columns:
                df[col] = 0 if col in ('Venta Neta',) else ''

        return df[columnas_raw]

    def _calcular_metricas_raw(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Calcula y valida métricas en el formato RAW.
        Asegura que los tipos de datos sean correctos.
        """
        # Convertir columnas numéricas
        columnas_numericas = [
            'Cantidad', 'Venta bruta', 'Venta Neta', 'Costo Unitario', 'Costo Total',
            'Margen Front', 'Comision %', 'Comisión', 'Logística', 'Marketing', 'Mg final'
        ]

        for col in columnas_numericas:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)

        # Convertir columnas de fecha
        df['Fecha Documento'] = pd.to_datetime(df['Fecha Documento'], errors='coerce')
        df['Fecha Venta'] = pd.to_datetime(df['Fecha Venta'], errors='coerce')

        # Convertir columnas de año/mes/semana/día a int
        columnas_temporales = ['Año venta', 'Mes venta', 'Semana venta', 'Día semana']
        for col in columnas_temporales:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0).astype(int)

        return df

    @staticmethod
    def _nombre_periodo(periodo_inicio: str, periodo_fin: str) -> str:
        """Genera nombre del período (ej: 'abril_2026')"""
        try:
            fecha = pd.to_datetime(periodo_inicio)
            meses = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
                    'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']
            return f"{meses[fecha.month - 1]}_{fecha.year}"
        except:
            return 'periodo_custom'
