# Шрифты Ideco brand style

В этой папке лежат шрифты, готовые к использованию без интернета — для генерации PDF, DOCX, HTML и других материалов.

## Состав

### Manrope (`manrope/`)
Основной шрифт замены TT Interphases Pro. Лицензия: **SIL Open Font License 1.1** (`LICENSE.txt`).

**TTF (для PDF/DOCX, полная поддержка кириллицы):**
- `Manrope-Light.ttf` (300)
- `Manrope-Regular.ttf` (400)
- `Manrope-Medium.ttf` (500)
- `Manrope-SemiBold.ttf` (600)
- `Manrope-Bold.ttf` (700)

**WOFF2 (для веба, по subset'ам):** 20 файлов, разбитых по весам и subset'ам (`latin`, `latin-ext`, `cyrillic`, `cyrillic-ext`).

**CSS:** `manrope.css` — готовый `@font-face`-набор с относительными путями и `unicode-range`. Просто подключи `<link rel="stylesheet" href="…/fonts/manrope/manrope.css">`.

### Open Sans (`open-sans/`)
Шрифт, используемый в фирменном бланке DOCX `Ideco-blank-pisma.docx`. Лицензия: **SIL Open Font License 1.1** (`LICENSE.txt`).

**TTF:**
- `OpenSans-Regular.ttf` (400)
- `OpenSans-Italic.ttf` (400, italic)
- `OpenSans-SemiBold.ttf` (600)
- `OpenSans-Bold.ttf` (700)

**WOFF2:** 16 файлов по subset'ам (`latin`, `latin-ext`, `cyrillic`, `cyrillic-ext`).

**CSS:** `open-sans.css` — готовый `@font-face`-набор.

## Использование

### HTML / CSS
```html
<link rel="stylesheet" href="assets/fonts/manrope/manrope.css">
<link rel="stylesheet" href="assets/fonts/open-sans/open-sans.css">
<style>
  body { font-family: 'Manrope', 'Open Sans', sans-serif; }
</style>
```

Никаких запросов к `fonts.googleapis.com` / `fonts.gstatic.com` — всё локально.

### Python — PDF (ReportLab)
```python
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

FONTS = "assets/fonts/manrope"
pdfmetrics.registerFont(TTFont("Manrope", f"{FONTS}/Manrope-Regular.ttf"))
pdfmetrics.registerFont(TTFont("Manrope-Bold", f"{FONTS}/Manrope-Bold.ttf"))
pdfmetrics.registerFont(TTFont("Manrope-SemiBold", f"{FONTS}/Manrope-SemiBold.ttf"))
```

### Python — DOCX (python-docx)
python-docx сам шрифт в файл не встраивает — только прописывает имя. Чтобы у получателя гарантированно отрисовался Open Sans, либо доставь TTF получателю отдельно, либо используй системный путь. Программно установить шрифт в Linux:
```bash
mkdir -p ~/.local/share/fonts && cp assets/fonts/open-sans/*.ttf ~/.local/share/fonts/ && fc-cache -f
```

### Python — WeasyPrint / HTML → PDF
Подключай CSS как в HTML-примере. WeasyPrint автоматически использует локальные `@font-face`.

## Поддерживаемые символы
Все TTF и подключённые subset'ы содержат полную **кириллицу** и латиницу, цифры, основные знаки препинания, евро (€), доллар ($), рубль (₽). Греческий и вьетнамский удалены ради размера.

## Источник
Файлы получены с официального CDN Google Fonts (`fonts.gstatic.com`) — это канонические сборки от издателей шрифтов.
