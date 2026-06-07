# Contratos Bajo la Lupa: Mapa del Gasto Público

Herramienta en local en Python para visualizar la contratación pública colombiana
(**SECOP Integrado**, datos.gov.co) por categoría, entidad, contratista y
modalidad con diagramas Sankey y exportación a PDF.


## Instalación

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Correr

```bash
streamlit run app.py
```

Luego abre: http://localhost:8501

## Cómo se usa

1. En la barra lateral elige el **Año** (2025, 2024, etc.).
2. Pulsa **Descargar/actualizar** la primera vez (descarga desde SECOP y
   guarda un CSV limpio en `data/`). Las siguientes veces se carga desde disco.
3. Explora las pestañas: Resumen, Categorías, Entidades, Contratistas,
   Modalidades, Flujo completo y Tabla cruda.
4. Usa los filtros (valor mínimo, buscar entidad/contratista, modalidad, tipo).
5. Pulsa **Generar PDFs** para crear los 6 reportes en `outputs/`.

## Estructura

```
CBL/
├── app.py              #código
├── requirements.txt
├── data/               # CSV crudos y limpios por año (se crean solos)
└── outputs/            # PDFs generados
```

## Notas

- **Selección de año:** el selector descarga y cachea cada año por separado
  (`data/clean_secop_2025.csv`, `data/clean_secop_2024.csv`).
- **Token de Socrata (opcional):** para subir el límite de peticiones de la API
  pública, exporta tu token antes de correr:
  ```bash
  export SOCRATA_APP_TOKEN="tu_token"
  ```
- **Filtros aplicados al descargar:** contratos firmados en el año elegido, con
  `valor_contrato > 0`, contratista y entidad no vacíos.
- **Categoría inteligente:** `app.py` incluye una clasificación heurística
  opcional por palabras clave del objeto (Infraestructura, Tecnología, Salud,
  Educación, Alimentación, Transporte). El MVP no depende de ella.

## Dataset

SECOP Integrado — `rpmr-utcd`
Endpoint: `https://www.datos.gov.co/resource/rpmr-utcd.json`
