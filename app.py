# -*- coding: utf-8 -*-
"""
Contratos Bajo la Lupa: Mapa del Gasto Público
================================================

Herramienta local en Python para visualizar la contratación pública
colombiana (SECOP Integrado) por categoría, entidad, contratista y modalidad.

NO acusa corrupción: solo organiza y visualiza el gasto público.

Uso:
    streamlit run app.py

Luego abre: http://localhost:8501

Dataset: SECOP Integrado (datos.gov.co) -> id rpmr-utcd
"""

import os
import io
import time
import datetime as dt

import requests
from requests.adapters import HTTPAdapter
import pandas as pd
import streamlit as st
import plotly.graph_objects as go

# ReportLab (PDFs)
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image, PageBreak,
)


# ---------------------------------------------------------------------------
# CONFIGURACIÓN GLOBAL
# ---------------------------------------------------------------------------

DATASET_ID = "rpmr-utcd"
BASE_URL = f"https://www.datos.gov.co/resource/{DATASET_ID}.json"

DATA_DIR = "data"
OUTPUTS_DIR = "outputs"

# Token opcional de Socrata para subir el límite de peticiones.
# Si tienes uno: export SOCRATA_APP_TOKEN="xxxx"
APP_TOKEN = os.environ.get("SOCRATA_APP_TOKEN", "").strip()

# Tamaño de página para la paginación de Socrata ($limit).
# Páginas pequeñas = cada petición es rápida y no se pasa del timeout.
PAGE_SIZE = 10000

# Timeouts (conexión, lectura) en segundos y reintentos por página.
CONNECT_TIMEOUT = 30
READ_TIMEOUT = 300
MAX_RETRIES_PAGE = 6

# Columnas mínimas que nos interesan.
COLUMNS = [
    "nombre_de_la_entidad",
    "nit_de_la_entidad",
    "estado_del_proceso",
    "modalidad_de_contrataci_n",
    "objeto_a_contratar",
    "tipo_de_contrato",
    "numero_del_contrato",
    "numero_de_proceso",
    "valor_contrato",
    "fecha_de_firma_del_contrato",
    "nom_raz_social_contratista",
    "url_contrato",
]

# Nombres "amigables" para mostrar en el dashboard.
LABELS = {
    "nombre_de_la_entidad": "Entidad",
    "nit_de_la_entidad": "NIT entidad",
    "estado_del_proceso": "Estado",
    "modalidad_de_contrataci_n": "Modalidad",
    "objeto_a_contratar": "Objeto",
    "tipo_de_contrato": "Tipo de contrato",
    "numero_del_contrato": "N° contrato",
    "numero_de_proceso": "N° proceso",
    "valor_contrato": "Valor",
    "fecha_de_firma_del_contrato": "Fecha firma",
    "nom_raz_social_contratista": "Contratista",
    "url_contrato": "URL contrato",
    "categoria_inteligente": "Categoría",
}

SIN_INFO = "SIN INFORMACIÓN"

# Paleta de colores por nivel para los Sankey.
LEVEL_COLORS = [
    "#1f4e79",  # azul oscuro (raíz / TOTAL)
    "#2e75b6",  # azul
    "#5b9bd5",  # azul claro
    "#70ad47",  # verde
    "#ed7d31",  # naranja
]


# ---------------------------------------------------------------------------
# DESCARGA DE DATOS (Socrata)
# ---------------------------------------------------------------------------

def _build_where(year: int) -> str:
    """Construye el filtro $where para un año dado."""
    start = f"{year}-01-01T00:00:00.000"
    end = f"{year}-12-31T23:59:59.999"
    return (
        f"fecha_de_firma_del_contrato between '{start}' and '{end}'"
    )


def _make_session() -> requests.Session:
    """Sesión HTTP reutilizable (keep-alive) con cabeceras de token."""
    session = requests.Session()
    if APP_TOKEN:
        session.headers["X-App-Token"] = APP_TOKEN
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    return session


def _fetch_page(session: requests.Session, params: dict) -> list:
    """
    Pide una página con reintentos y backoff exponencial.
    Tolera timeouts y errores de conexión transitorios.
    """
    last_err = None
    for intento in range(1, MAX_RETRIES_PAGE + 1):
        try:
            resp = session.get(BASE_URL, params=params,
                               timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))

            # Si los campos exactos no existen, reintenta con select *.
            if resp.status_code == 400 and "$select" in params:
                params = {k: v for k, v in params.items() if k != "$select"}
                resp = session.get(BASE_URL, params=params,
                                   timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))

            # Rate limit / errores de servidor: esperar y reintentar.
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.exceptions.RequestException(
                    f"HTTP {resp.status_code}")

            resp.raise_for_status()
            return resp.json()

        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.RequestException) as e:
            last_err = e
            espera = min(2 ** intento, 30)  # 2,4,8,16,30,30...
            time.sleep(espera)

    raise RuntimeError(
        f"No se pudo descargar una página tras {MAX_RETRIES_PAGE} intentos: "
        f"{last_err}")


def _count_data_rows(path: str) -> int:
    """Cuenta filas de datos de un CSV (sin la cabecera)."""
    if not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8") as fh:
        n = sum(1 for _ in fh)
    return max(n - 1, 0)


def download_secop(year: int, force: bool = False,
                   progress_cb=None) -> pd.DataFrame:
    """
    Descarga los contratos firmados en `year` desde SECOP Integrado.

    - Pagina con $limit / $offset (recomendación de Socrata).
    - Ordena por :id (estable y único) para que la paginación no salte filas.
    - Guarda cada página en disco de inmediato (data/raw_secop_<year>.csv).
    - Si una descarga previa quedó a medias, REANUDA donde quedó (salvo force).

    `progress_cb(filas)` es opcional para mostrar avance en Streamlit.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    raw_f = raw_path(year)

    if force and os.path.exists(raw_f):
        os.remove(raw_f)

    select_clause = ",".join(COLUMNS)
    where_clause = _build_where(year)
    session = _make_session()

    # Reanudar: si ya hay filas guardadas, empezar desde ahí.
    offset = _count_data_rows(raw_f)
    total = offset

    while True:
        params = {
            "$select": select_clause,
            "$where": where_clause,
            "$order": ":id",
            "$limit": PAGE_SIZE,
            "$offset": offset,
        }
        batch = _fetch_page(session, params)

        if not batch:
            break

        # Guardar la página inmediatamente (modo append).
        page_df = pd.DataFrame(batch)
        write_header = not os.path.exists(raw_f)
        page_df.to_csv(raw_f, mode="a", header=write_header, index=False)

        n = len(batch)
        total += n
        offset += n

        if progress_cb:
            progress_cb(total)

        if n < PAGE_SIZE:
            break

        time.sleep(0.1)  # cortesía con la API pública.

    if not os.path.exists(raw_f):
        return pd.DataFrame()
    return pd.read_csv(raw_f, dtype=str, low_memory=False)


def raw_path(year: int) -> str:
    return os.path.join(DATA_DIR, f"raw_secop_{year}.csv")


def clean_path(year: int) -> str:
    return os.path.join(DATA_DIR, f"clean_secop_{year}.csv")


def load_or_download_data(year: int, force: bool = False,
                          progress_cb=None) -> pd.DataFrame:
    """
    Carga el CSV limpio si existe; si no (o si force=True), descarga y limpia.
    """
    os.makedirs(DATA_DIR, exist_ok=True)

    if not force and os.path.exists(clean_path(year)):
        return pd.read_csv(clean_path(year), dtype=str)

    # download_secop guarda el raw incrementalmente y reanuda si quedó a medias.
    raw = download_secop(year, force=force, progress_cb=progress_cb)
    if raw.empty:
        return raw

    clean = clean_data(raw, year)
    clean.to_csv(clean_path(year), index=False)
    return clean


# ---------------------------------------------------------------------------
# LIMPIEZA
# ---------------------------------------------------------------------------

def _normalize_text(series: pd.Series) -> pd.Series:
    """Mayúsculas, sin espacios dobles, vacíos -> SIN INFORMACIÓN."""
    s = series.astype(str).str.strip()
    s = s.str.replace(r"\s+", " ", regex=True)
    s = s.str.upper()
    s = s.replace({"": SIN_INFO, "NAN": SIN_INFO, "NONE": SIN_INFO,
                   "NULL": SIN_INFO})
    s = s.fillna(SIN_INFO)
    return s


def clasificar_categoria(objeto: str) -> str:
    """
    Categoría inteligente (heurística simple por palabras clave en el objeto).
    Es una capa opcional; el MVP no depende de ella.
    """
    if not isinstance(objeto, str):
        return "OTROS"
    o = objeto.lower()

    reglas = [
        ("INFRAESTRUCTURA", ["vía", "via", "pavimento", "carretera", "puente",
                              "obra", "construcción", "construccion", "andén",
                              "anden", "alcantarillado", "acueducto"]),
        ("TECNOLOGÍA", ["software", "licencia", "sistema", "tecnología",
                        "tecnologia", "hardware", "servidor", "plataforma",
                        "aplicativo", "datos"]),
        ("ALIMENTACIÓN", ["alimento", "pae", "restaurante", "comedor",
                          "refrigerio", "nutrición", "nutricion"]),
        ("SALUD", ["hospital", "salud", "medicamento", "médic", "medic",
                   "clínic", "clinic", "eps", "ips"]),
        ("EDUCACIÓN", ["educación", "educacion", "colegio", "escuela",
                       "docente", "estudiante", "pedagóg", "pedagog"]),
        ("TRANSPORTE", ["transporte", "vehículo", "vehiculo", "combustible",
                        "movilidad"]),
    ]

    for categoria, claves in reglas:
        if any(k in o for k in claves):
            return categoria
    return "OTROS"


def clasificar_competencia(modalidad: str) -> str:
    """
    Clasifica una modalidad de contratación en:
      - CONTRATACIÓN DIRECTA  (sin competencia)
      - COMPETITIVA           (licitación, concurso, selección abreviada, mínima cuantía)
      - RÉGIMEN ESPECIAL / OTRA

    Heurística por palabras clave. No es una calificación legal exacta:
    sirve para dar una idea de cuánto se adjudicó SIN competencia abierta.
    """
    if not isinstance(modalidad, str):
        return "RÉGIMEN ESPECIAL / OTRA"
    m = modalidad.lower()

    if "directa" in m:
        return "CONTRATACIÓN DIRECTA"
    if any(k in m for k in ["licitaci", "concurso", "abreviada",
                            "mínima", "minima", "subasta", "mérito",
                            "merito"]):
        return "COMPETITIVA"
    return "RÉGIMEN ESPECIAL / OTRA"


def clean_data(df: pd.DataFrame, year: int) -> pd.DataFrame:
    """
    Limpia el DataFrame crudo siguiendo las reglas del proyecto.
    """
    df = df.copy()

    # Asegurar que existan todas las columnas esperadas.
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = ""

    df = df[COLUMNS]

    # 1. Valor a número.
    df["valor_contrato"] = (
        df["valor_contrato"].astype(str)
        .str.replace(r"[^0-9,.\-]", "", regex=True)
        .str.replace(",", "", regex=False)
    )
    df["valor_contrato"] = pd.to_numeric(df["valor_contrato"], errors="coerce")

    # 3. Fecha a datetime.
    df["fecha_de_firma_del_contrato"] = pd.to_datetime(
        df["fecha_de_firma_del_contrato"], errors="coerce"
    )

    # 2 + 4. Quitar valores <= 0 / nulos y filtrar el año.
    df = df[df["valor_contrato"].notna() & (df["valor_contrato"] > 0)]
    df = df[df["fecha_de_firma_del_contrato"].dt.year == year]

    # 5/6. Normalizar textos.
    for col in ["nombre_de_la_entidad", "modalidad_de_contrataci_n",
                "tipo_de_contrato", "nom_raz_social_contratista",
                "estado_del_proceso", "objeto_a_contratar"]:
        df[col] = _normalize_text(df[col])

    # Contratista y entidad no vacíos.
    df = df[df["nom_raz_social_contratista"] != SIN_INFO]
    df = df[df["nombre_de_la_entidad"] != SIN_INFO]

    # Otros campos: rellenar vacíos.
    for col in ["nit_de_la_entidad", "numero_del_contrato",
                "numero_de_proceso", "url_contrato"]:
        df[col] = df[col].astype(str).str.strip().replace(
            {"": SIN_INFO, "nan": SIN_INFO, "None": SIN_INFO}
        ).fillna(SIN_INFO)

    # Categoría inteligente (opcional).
    df["categoria_inteligente"] = df["objeto_a_contratar"].apply(
        clasificar_categoria
    )

    df = df.reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# UTILIDADES
# ---------------------------------------------------------------------------

def format_money(value) -> str:
    """Formato de pesos colombianos: $1.234.567"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "$0"
    return "$" + f"{value:,.0f}".replace(",", ".")


def ensure_numeric(df: pd.DataFrame) -> pd.DataFrame:
    """Garantiza tipos correctos tras leer de CSV."""
    df = df.copy()
    df["valor_contrato"] = pd.to_numeric(df["valor_contrato"], errors="coerce")
    df["fecha_de_firma_del_contrato"] = pd.to_datetime(
        df["fecha_de_firma_del_contrato"], errors="coerce"
    )
    df = df[df["valor_contrato"].notna() & (df["valor_contrato"] > 0)]

    # Clasificación directa / competitiva (se calcula al vuelo, sin re-descargar).
    if "modalidad_de_contrataci_n" in df.columns:
        df["competencia"] = df["modalidad_de_contrataci_n"].apply(
            clasificar_competencia
        )
    return df


# ---------------------------------------------------------------------------
# TABLAS RESUMEN
# ---------------------------------------------------------------------------

def kpis(df: pd.DataFrame) -> dict:
    return {
        "total": df["valor_contrato"].sum(),
        "n_contratos": len(df),
        "n_entidades": df["nombre_de_la_entidad"].nunique(),
        "n_contratistas": df["nom_raz_social_contratista"].nunique(),
        "promedio": df["valor_contrato"].mean() if len(df) else 0,
        "mediana": df["valor_contrato"].median() if len(df) else 0,
    }


def top_by(df: pd.DataFrame, col: str, n: int = 10) -> pd.DataFrame:
    """Top N de una columna por valor total contratado."""
    g = (
        df.groupby(col)
        .agg(valor_total=("valor_contrato", "sum"),
             n_contratos=("valor_contrato", "count"))
        .sort_values("valor_total", ascending=False)
        .head(n)
        .reset_index()
    )
    return g


def create_summary_tables(df: pd.DataFrame, top_n: int = 20) -> dict:
    return {
        "entidades": top_by(df, "nombre_de_la_entidad", top_n),
        "contratistas": top_by(df, "nom_raz_social_contratista", top_n),
        "tipos": top_by(df, "tipo_de_contrato", top_n),
        "modalidades": top_by(df, "modalidad_de_contrataci_n", top_n),
    }


# ---------------------------------------------------------------------------
# SANKEY
# ---------------------------------------------------------------------------

def _limit_top(df: pd.DataFrame, col: str, top_n: int) -> pd.Series:
    """Devuelve una serie con los valores de `col` limitados a top_n (resto = OTROS)."""
    top_vals = (
        df.groupby(col)["valor_contrato"].sum()
        .sort_values(ascending=False)
        .head(top_n).index
    )
    return df[col].where(df[col].isin(top_vals), other="OTROS")


def build_sankey(df: pd.DataFrame, levels: list[str], year: int,
                 top_n: int = 10, add_root: bool = True,
                 title: str = "") -> go.Figure:
    """
    Construye un Sankey flexible con N niveles.

    `levels`: lista de columnas, p.ej. ["tipo_de_contrato", "nom_raz_social_contratista"].
    `add_root`: agrega un nodo raíz "TOTAL <year>" conectado al primer nivel.
    """
    work = df.copy()

    # Limitar cada nivel a top_n para mantener el gráfico legible.
    for col in levels:
        work[col] = _limit_top(work, col, top_n)

    if add_root:
        root_label = f"TOTAL {year}"
        work["_root"] = root_label
        levels = ["_root"] + levels

    # Construir nodos namespaced por nivel para evitar colisiones de nombres.
    node_ids = {}     # (nivel, etiqueta) -> índice
    node_labels = []
    node_colors = []

    def node_index(level_idx, label):
        key = (level_idx, label)
        if key not in node_ids:
            node_ids[key] = len(node_labels)
            node_labels.append(label)
            node_colors.append(LEVEL_COLORS[level_idx % len(LEVEL_COLORS)])
        return node_ids[key]

    sources, targets, values = [], [], []

    for i in range(len(levels) - 1):
        a, b = levels[i], levels[i + 1]
        flow = (
            work.groupby([a, b])["valor_contrato"].sum().reset_index()
        )
        for _, row in flow.iterrows():
            s = node_index(i, str(row[a]))
            t = node_index(i + 1, str(row[b]))
            sources.append(s)
            targets.append(t)
            values.append(float(row["valor_contrato"]))

    fig = go.Figure(go.Sankey(
        arrangement="snap",
        node=dict(
            pad=14,
            thickness=16,
            line=dict(color="white", width=0.5),
            label=node_labels,
            color=node_colors,
            hovertemplate="%{label}<br>%{value:,.0f}<extra></extra>",
        ),
        link=dict(
            source=sources,
            target=targets,
            value=values,
            color="rgba(150,170,190,0.35)",
            hovertemplate="%{source.label} → %{target.label}<br>"
                          "%{value:,.0f}<extra></extra>",
        ),
    ))
    fig.update_layout(
        title_text=title,
        font=dict(size=12),
        height=650,
        margin=dict(l=10, r=10, t=50, b=10),
    )
    return fig


# ---------------------------------------------------------------------------
# EXPORTACIÓN A PDF
# ---------------------------------------------------------------------------

def _styles():
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="TituloCBL", fontSize=18, leading=22, spaceAfter=6,
        textColor=colors.HexColor("#1f4e79"), fontName="Helvetica-Bold"))
    styles.add(ParagraphStyle(
        name="SubCBL", fontSize=12, leading=16, spaceAfter=10,
        textColor=colors.HexColor("#2e75b6"), fontName="Helvetica-Bold"))
    styles.add(ParagraphStyle(
        name="MetaCBL", fontSize=9, leading=12,
        textColor=colors.grey))
    return styles


def _df_to_table(df: pd.DataFrame, money_cols=("valor_total", "valor_contrato",
                                               "promedio")) -> Table:
    """Convierte un DataFrame en una Table de reportlab con formato."""
    show = df.copy()
    for c in show.columns:
        if c in money_cols:
            show[c] = show[c].apply(format_money)

    headers = [LABELS.get(c, c.replace("_", " ").title()) for c in show.columns]
    data = [headers] + show.astype(str).values.tolist()

    table = Table(data, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f4e79")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, colors.HexColor("#eef3f8")]),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return table


def _sankey_image(fig: go.Figure, width=1400, height=650):
    """Renderiza el Sankey a PNG en memoria (requiere kaleido)."""
    try:
        png_bytes = fig.to_image(format="png", width=width, height=height,
                                 scale=2)
        return Image(io.BytesIO(png_bytes), width=26 * cm, height=12 * cm)
    except Exception as e:  # noqa: BLE001
        return Paragraph(
            f"[No se pudo renderizar el Sankey: {e}. ¿Instalaste kaleido?]",
            _styles()["MetaCBL"])


def _build_pdf(filename: str, flowables: list, landscape_mode=False):
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    pagesize = landscape(A4) if landscape_mode else A4
    doc = SimpleDocTemplate(filename, pagesize=pagesize,
                            leftMargin=1.5 * cm, rightMargin=1.5 * cm,
                            topMargin=1.5 * cm, bottomMargin=1.5 * cm)
    doc.build(flowables)


def _header(titulo: str, year: int, styles) -> list:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    return [
        Paragraph("Contratos Bajo la Lupa", styles["TituloCBL"]),
        Paragraph(f"{titulo} — {year}", styles["SubCBL"]),
        Paragraph(f"Generado: {now}  ·  Fuente: SECOP Integrado (datos.gov.co)",
                  styles["MetaCBL"]),
        Spacer(1, 0.4 * cm),
    ]


def export_pdf_resumen(df, year, filename):
    styles = _styles()
    k = kpis(df)
    tabs = create_summary_tables(df, top_n=20)

    flow = _header("01 · Resumen general", year, styles)

    kpi_data = [
        ["Total contratado", format_money(k["total"])],
        ["N° de contratos", f"{k['n_contratos']:,}".replace(",", ".")],
        ["N° de entidades", f"{k['n_entidades']:,}".replace(",", ".")],
        ["N° de contratistas", f"{k['n_contratistas']:,}".replace(",", ".")],
        ["Valor promedio", format_money(k["promedio"])],
        ["Valor mediano", format_money(k["mediana"])],
    ]
    kpi_table = Table(kpi_data, colWidths=[6 * cm, 6 * cm])
    kpi_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eef3f8")),
    ]))
    flow.append(kpi_table)
    flow.append(Spacer(1, 0.5 * cm))

    flow.append(Paragraph("Top 20 entidades", styles["SubCBL"]))
    flow.append(_df_to_table(tabs["entidades"]))
    flow.append(Spacer(1, 0.4 * cm))
    flow.append(Paragraph("Top 20 contratistas", styles["SubCBL"]))
    flow.append(_df_to_table(tabs["contratistas"]))
    flow.append(Spacer(1, 0.4 * cm))
    flow.append(Paragraph("Top 20 modalidades", styles["SubCBL"]))
    flow.append(_df_to_table(tabs["modalidades"]))

    _build_pdf(filename, flow)


def export_pdf_sankey(df, year, filename, titulo, levels, extra_tables=None):
    """Plantilla genérica: encabezado + Sankey + tablas."""
    styles = _styles()
    fig = build_sankey(df, levels, year, top_n=12,
                       title=titulo.split("·")[-1].strip())

    flow = _header(titulo, year, styles)
    flow.append(_sankey_image(fig))
    flow.append(Spacer(1, 0.4 * cm))

    if extra_tables:
        for subtitulo, tabla in extra_tables:
            flow.append(Paragraph(subtitulo, styles["SubCBL"]))
            flow.append(_df_to_table(tabla))
            flow.append(Spacer(1, 0.4 * cm))

    _build_pdf(filename, flow, landscape_mode=True)


def generar_todos_los_pdfs(df, year, progress=None):
    """Genera los 6 PDFs en outputs/."""
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    pasos = []

    # PDF 1
    export_pdf_resumen(df, year,
                       os.path.join(OUTPUTS_DIR, "01_resumen_general.pdf"))
    pasos.append("01_resumen_general.pdf")
    if progress:
        progress(1, 6)

    # PDF 2: Total -> Tipo -> Contratista
    export_pdf_sankey(
        df, year, os.path.join(OUTPUTS_DIR, "02_flujo_por_categoria.pdf"),
        "02 · Flujo por categoría",
        ["tipo_de_contrato", "nom_raz_social_contratista"],
        extra_tables=[("Top 20 tipos de contrato",
                       top_by(df, "tipo_de_contrato", 20))],
    )
    pasos.append("02_flujo_por_categoria.pdf")
    if progress:
        progress(2, 6)

    # PDF 3: Total -> Entidad -> Tipo
    export_pdf_sankey(
        df, year, os.path.join(OUTPUTS_DIR, "03_flujo_por_entidad.pdf"),
        "03 · Flujo por entidad",
        ["nombre_de_la_entidad", "tipo_de_contrato"],
        extra_tables=[("Top 20 entidades por valor",
                       top_by(df, "nombre_de_la_entidad", 20))],
    )
    pasos.append("03_flujo_por_entidad.pdf")
    if progress:
        progress(3, 6)

    # PDF 4: Total -> Contratista -> Entidad
    export_pdf_sankey(
        df, year, os.path.join(OUTPUTS_DIR, "04_flujo_por_contratista.pdf"),
        "04 · Flujo por contratista",
        ["nom_raz_social_contratista", "nombre_de_la_entidad"],
        extra_tables=[("Top 20 contratistas por valor",
                       top_by(df, "nom_raz_social_contratista", 20))],
    )
    pasos.append("04_flujo_por_contratista.pdf")
    if progress:
        progress(4, 6)

    # PDF 5: Total -> Modalidad -> Tipo
    modalidad_tabla = (
        df.groupby("modalidad_de_contrataci_n")
        .agg(valor_total=("valor_contrato", "sum"),
             n_contratos=("valor_contrato", "count"),
             promedio=("valor_contrato", "mean"))
        .sort_values("valor_total", ascending=False)
        .head(20).reset_index()
    )
    export_pdf_sankey(
        df, year, os.path.join(OUTPUTS_DIR, "05_flujo_por_modalidad.pdf"),
        "05 · Flujo por modalidad",
        ["modalidad_de_contrataci_n", "tipo_de_contrato"],
        extra_tables=[("Resumen por modalidad", modalidad_tabla)],
    )
    pasos.append("05_flujo_por_modalidad.pdf")
    if progress:
        progress(5, 6)

    # PDF 6: Entidad -> Modalidad -> Tipo -> Contratista + top 50 contratos
    top50 = (
        df.sort_values("valor_contrato", ascending=False)
        .head(50)[["nombre_de_la_entidad", "modalidad_de_contrataci_n",
                   "tipo_de_contrato", "nom_raz_social_contratista",
                   "valor_contrato"]]
        .reset_index(drop=True)
    )
    export_pdf_sankey(
        df, year,
        os.path.join(OUTPUTS_DIR, "06_entidad_categoria_contratista.pdf"),
        "06 · Flujo completo",
        ["nombre_de_la_entidad", "modalidad_de_contrataci_n",
         "tipo_de_contrato", "nom_raz_social_contratista"],
        extra_tables=[("Los 50 contratos más grandes", top50)],
    )
    pasos.append("06_entidad_categoria_contratista.pdf")
    if progress:
        progress(6, 6)

    return pasos


# ---------------------------------------------------------------------------
# DASHBOARD STREAMLIT
# ---------------------------------------------------------------------------

def render_streamlit_dashboard():
    st.set_page_config(page_title="Contratos Bajo la Lupa",
                       page_icon="🔍", layout="wide")

    st.title("🔍 Contratos Bajo la Lupa — Mapa del Gasto Público")
    st.caption("Discriminación del gasto público (SECOP Integrado).")

    # ---------------- Sidebar ----------------
    st.sidebar.header("Controles")

    current_year = dt.date.today().year
    year_options = list(range(current_year, 2019, -1))
    year = st.sidebar.selectbox("Año", year_options,
                                index=year_options.index(2025)
                                if 2025 in year_options else 0)

    top_n = st.sidebar.select_slider("Top N", options=[10, 20, 50], value=10)

    st.sidebar.markdown("---")
    col_a, col_b = st.sidebar.columns(2)
    descargar = col_a.button("⬇️ Descargar/\nactualizar")
    generar_pdfs = col_b.button("📄 Generar PDFs")
    desde_cero = st.sidebar.checkbox(
        "Descargar desde cero", value=False,
        help="Marcado: borra lo ya bajado y empieza de nuevo. "
             "Desmarcado: REANUDA donde quedó si se cortó antes.")

    # Mostrar cuántas filas ya hay guardadas (útil para reanudar).
    ya_guardadas = _count_data_rows(raw_path(year))
    if ya_guardadas and not os.path.exists(clean_path(year)):
        st.sidebar.caption(
            f"⏸️ Descarga a medias: {ya_guardadas:,} filas guardadas. "
            "Pulsa Descargar para reanudar.".replace(",", "."))

    # ---------------- Carga de datos ----------------
    if descargar:
        prog = st.sidebar.progress(0, text="Descargando de SECOP...")

        def cb(n):
            prog.progress(min(n / 800000, 1.0),
                          text=f"Descargando... {n:,} filas".replace(",", "."))

        try:
            df = load_or_download_data(year, force=desde_cero, progress_cb=cb)
            prog.empty()
            if df.empty:
                st.sidebar.warning(f"No se encontraron contratos para {year}.")
            else:
                st.sidebar.success(f"Datos {year} actualizados "
                                   f"({len(df):,} contratos).".replace(",", "."))
        except Exception as e:  # noqa: BLE001
            prog.empty()
            n_ok = _count_data_rows(raw_path(year))
            st.sidebar.error(
                f"Se cortó la descarga ({e}). "
                f"Ya van {n_ok:,} filas guardadas — ".replace(",", ".") +
                "pulsa **Descargar** otra vez para reanudar.")

    # Cargar lo que haya en disco (o intentar descargar la primera vez).
    if os.path.exists(clean_path(year)):
        df = pd.read_csv(clean_path(year), dtype=str)
        df = ensure_numeric(df)
    else:
        st.info(f"Aún no hay datos para {year}. Pulsa "
                "**Descargar/actualizar** en la barra lateral.")
        st.stop()

    if df.empty:
        st.warning("El dataset cargado está vacío.")
        st.stop()

    # ---------------- Filtros adicionales ----------------
    st.sidebar.markdown("---")
    st.sidebar.subheader("Filtros")

    valor_min = st.sidebar.number_input("Valor mínimo de contrato",
                                        min_value=0, value=0, step=1_000_000)
    buscar_entidad = st.sidebar.text_input("Buscar entidad").strip().upper()
    buscar_contratista = st.sidebar.text_input("Buscar contratista").strip().upper()

    modalidades = ["(Todas)"] + sorted(df["modalidad_de_contrataci_n"].unique())
    modalidad_sel = st.sidebar.selectbox("Modalidad", modalidades)

    tipos = ["(Todos)"] + sorted(df["tipo_de_contrato"].unique())
    tipo_sel = st.sidebar.selectbox("Tipo de contrato", tipos)

    # Aplicar filtros.
    f = df.copy()
    if valor_min > 0:
        f = f[f["valor_contrato"] >= valor_min]
    if buscar_entidad:
        f = f[f["nombre_de_la_entidad"].str.contains(buscar_entidad, na=False)]
    if buscar_contratista:
        f = f[f["nom_raz_social_contratista"].str.contains(buscar_contratista,
                                                           na=False)]
    if modalidad_sel != "(Todas)":
        f = f[f["modalidad_de_contrataci_n"] == modalidad_sel]
    if tipo_sel != "(Todos)":
        f = f[f["tipo_de_contrato"] == tipo_sel]

    if f.empty:
        st.warning("Ningún contrato cumple los filtros seleccionados.")
        st.stop()

    # ---------------- Generar PDFs ----------------
    if generar_pdfs:
        bar = st.sidebar.progress(0, text="Generando PDFs...")

        def pcb(i, total):
            bar.progress(i / total, text=f"PDF {i}/{total}")

        try:
            archivos = generar_todos_los_pdfs(f, year, progress=pcb)
            bar.empty()
            st.sidebar.success("PDFs generados en outputs/:\n\n" +
                               "\n".join(f"· {a}" for a in archivos))
        except Exception as e:  # noqa: BLE001
            bar.empty()
            st.sidebar.error(f"Error generando PDFs: {e}")

    # ---------------- KPIs ----------------
    k = kpis(f)
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Total contratado", format_money(k["total"]))
    c2.metric("Contratos", f"{k['n_contratos']:,}".replace(",", "."))
    c3.metric("Entidades", f"{k['n_entidades']:,}".replace(",", "."))
    c4.metric("Contratistas", f"{k['n_contratistas']:,}".replace(",", "."))
    c5.metric("Promedio", format_money(k["promedio"]))
    c6.metric("Mediana", format_money(k["mediana"]))

    # ---------------- Tabs ----------------
    t1, t2, t3, t4, t5, td, t6, t7 = st.tabs([
        "Resumen", "Categorías", "Entidades", "Contratistas",
        "Modalidades", " Directa vs. competitiva",
        "Flujo completo", "Tabla cruda",
    ])

    def mostrar_top(df_top, label):
        d = df_top.copy()
        d["valor_total"] = d["valor_total"].apply(format_money)
        d.columns = [LABELS.get(c, c) for c in d.columns]
        st.dataframe(d, use_container_width=True, hide_index=True)

    with t1:
        st.subheader("Resumen general")
        ca, cb = st.columns(2)
        with ca:
            st.markdown(f"**Top {top_n} entidades**")
            mostrar_top(top_by(f, "nombre_de_la_entidad", top_n), "Entidad")
            st.markdown(f"**Top {top_n} tipos de contrato**")
            mostrar_top(top_by(f, "tipo_de_contrato", top_n), "Tipo")
        with cb:
            st.markdown(f"**Top {top_n} contratistas**")
            mostrar_top(top_by(f, "nom_raz_social_contratista", top_n),
                        "Contratista")
            st.markdown(f"**Top {top_n} modalidades**")
            mostrar_top(top_by(f, "modalidad_de_contrataci_n", top_n),
                        "Modalidad")

    with t2:
        st.subheader("Flujo por categoría: Total → Tipo de contrato → Contratista")
        st.plotly_chart(
            build_sankey(f, ["tipo_de_contrato", "nom_raz_social_contratista"],
                         year, top_n=top_n), use_container_width=True)

    with t3:
        st.subheader("Flujo por entidad: Total → Entidad → Tipo de contrato")
        st.plotly_chart(
            build_sankey(f, ["nombre_de_la_entidad", "tipo_de_contrato"],
                         year, top_n=top_n), use_container_width=True)

    with t4:
        st.subheader("Flujo por contratista: Total → Contratista → Entidad")
        st.plotly_chart(
            build_sankey(f, ["nom_raz_social_contratista",
                             "nombre_de_la_entidad"],
                         year, top_n=top_n), use_container_width=True)

    with t5:
        st.subheader("Flujo por modalidad: Total → Modalidad → Tipo de contrato")
        st.plotly_chart(
            build_sankey(f, ["modalidad_de_contrataci_n", "tipo_de_contrato"],
                         year, top_n=top_n), use_container_width=True)

    with td:
        st.subheader("¿Cuánto se contrató SIN competencia?")
        st.caption("La contratación directa es legal y muchas veces necesaria "
                   "(urgencias, arrendamientos, contratos entre entidades…). "
                   "Pero una proporción alta merece atención: significa que esa "
                   "plata se adjudicó sin un proceso competitivo abierto. "
                   "Esto NO prueba irregularidad.")

        # --- Cifras de contratación directa ---
        comp = f.groupby("competencia")["valor_contrato"].sum()
        total = f["valor_contrato"].sum()
        directa_val = float(comp.get("CONTRATACIÓN DIRECTA", 0))
        directa = f[f["competencia"] == "CONTRATACIÓN DIRECTA"]
        pct = (directa_val / total * 100) if total else 0

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("% sin competencia", f"{pct:.1f}%")
        m2.metric("Total contratación directa", format_money(directa_val))
        m3.metric("Contratos directos",
                  f"{len(directa):,}".replace(",", "."))
        m4.metric("Empresas con directa",
                  f"{directa['nom_raz_social_contratista'].nunique():,}"
                  .replace(",", "."))

        st.info(f"**De cada $100 contratados en {year}, "
                f"${pct:.0f} se adjudicaron por contratación directa "
                f"(sin competencia abierta).**")

        # --- Sankey super simple: Total -> Directa / Competitiva / Régimen ---
        st.markdown("#### ¿En qué se reparte: directa vs. competitiva?")
        st.plotly_chart(
            build_sankey(f, ["competencia"], year, top_n=10,
                         title="Total → Tipo de adjudicación"),
            use_container_width=True)

        # --- Top 100 empresas en contratación directa ---
        st.markdown("#### Top 100 empresas más usadas en contratación directa")
        if directa.empty:
            st.warning("No hay contratación directa con los filtros actuales.")
        else:
            ranking = (
                directa.groupby("nom_raz_social_contratista")
                .agg(valor_total=("valor_contrato", "sum"),
                     n_contratos=("valor_contrato", "count"),
                     n_entidades=("nombre_de_la_entidad", "nunique"))
                .sort_values("valor_total", ascending=False)
                .head(100)
                .reset_index()
            )
            ranking.insert(0, "#", range(1, len(ranking) + 1))
            ranking["% del total directo"] = (
                ranking["valor_total"] / directa_val * 100
            ).round(2)

            show_rank = ranking.copy()
            show_rank["valor_total"] = show_rank["valor_total"].apply(format_money)
            show_rank = show_rank.rename(columns={
                "nom_raz_social_contratista": "Contratista",
                "valor_total": "Valor en directa",
                "n_contratos": "Contratos",
                "n_entidades": "N° entidades",
            })
            st.dataframe(show_rank, use_container_width=True, hide_index=True)

            st.download_button(
                "⬇️ Descargar ranking (CSV)",
                ranking.to_csv(index=False).encode("utf-8"),
                file_name=f"top100_directa_{year}.csv",
                mime="text/csv",
            )

            # --- Citar los contratos de una empresa ---
            st.markdown("#### Ver los contratos directos de una empresa")
            empresa = st.selectbox(
                "Elige una empresa del Top 100",
                ranking["nom_raz_social_contratista"].tolist(),
            )
            contratos = (
                directa[directa["nom_raz_social_contratista"] == empresa]
                [["nombre_de_la_entidad", "numero_del_contrato",
                  "objeto_a_contratar", "valor_contrato",
                  "fecha_de_firma_del_contrato", "modalidad_de_contrataci_n",
                  "url_contrato"]]
                .sort_values("valor_contrato", ascending=False)
                .reset_index(drop=True)
            )
            st.caption(f"**{empresa}** — {len(contratos)} contrato(s) directo(s) "
                       f"por {format_money(contratos['valor_contrato'].sum())}")

            show_c = contratos.copy()
            show_c["valor_contrato"] = show_c["valor_contrato"].apply(format_money)
            show_c = show_c.rename(columns={
                "nombre_de_la_entidad": "Entidad",
                "numero_del_contrato": "N° contrato",
                "objeto_a_contratar": "Objeto",
                "valor_contrato": "Valor",
                "fecha_de_firma_del_contrato": "Fecha firma",
                "modalidad_de_contrataci_n": "Modalidad",
                "url_contrato": "Ver contrato",
            })
            st.dataframe(
                show_c, use_container_width=True, hide_index=True,
                column_config={
                    "Ver contrato": st.column_config.LinkColumn(
                        "Ver contrato", display_text="Abrir 🔗"),
                },
            )
            st.download_button(
                f"⬇️ Descargar contratos de esta empresa (CSV)",
                contratos.to_csv(index=False).encode("utf-8"),
                file_name=f"contratos_directos_{year}.csv",
                mime="text/csv",
                key="dl_empresa",
            )

    with t6:
        st.subheader("Flujo completo: Entidad → Modalidad → Tipo → Contratista")
        st.plotly_chart(
            build_sankey(f, ["nombre_de_la_entidad",
                             "modalidad_de_contrataci_n",
                             "tipo_de_contrato",
                             "nom_raz_social_contratista"],
                         year, top_n=top_n), use_container_width=True)

    with t7:
        st.subheader("Tabla cruda (filtrada)")
        show = f.copy()
        show["valor_contrato"] = show["valor_contrato"].apply(format_money)
        show = show.rename(columns=LABELS)
        st.dataframe(show, use_container_width=True, hide_index=True)
        st.download_button(
            "Descargar CSV filtrado",
            f.to_csv(index=False).encode("utf-8"),
            file_name=f"contratos_filtrados_{year}.csv",
            mime="text/csv",
        )


def main():
    render_streamlit_dashboard()


if __name__ == "__main__":
    main()
