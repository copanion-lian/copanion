# Working with files

Copanion can inspect and create files in its workspace. Upload or drag files into
the WebUI, or give the agent a path accessible from the machine where it runs.
Uploaded files are associated with the active session. `FILE_BASE_PATH` controls
the data root; file and shell permissions still apply to reads and writes.

## Where finished files go

Copanion keeps a workflow copy of finished files in `<workspace>/deliverables/`
by default. Auto Research exports each accepted paper to
`problems/<problem_id>/deliverables/`. If you request an output directory or a
specific file path, Copanion also copies the finished artifact there. For example,
asking for the PDF at `reports/final.pdf` gives you that file in your workspace
and keeps the paper export available to the research workflow.

## Supported inputs

| Format | Reader or capability |
| --- | --- |
| Text, Markdown, code, JSON, CSV | Text reading. |
| PDF | Text extraction with PyMuPDF, with optional reader fallbacks. Scanned pages may require OCR. |
| Excel `.xlsx` | Workbook reading with `openpyxl`. |
| Word `.docx` | Document reading with `python-docx`. |
| Images | Configured vision-model input, with OCR fallback for text extraction. |
| Legacy Excel `.xls` | Optional `xlrd` reader. |
| Legacy Word `.doc` | Optional `antiword`, then `textract` fallback. |

Image understanding depends on the configured model and endpoint. OCR extracts
text; it does not replace vision for interpreting diagrams or other visual content.
See [model connections](model-connections.md) and the vision settings in
[.env.example](../../.env.example).

## Optional readers

Install the Excel legacy reader if needed:

```bash
python -m pip install xlrd
```

For OCR, install the Python extra and the Tesseract executable:

```bash
python -m pip install -e ".[ocr]"
```

On Debian/Ubuntu, install Tesseract with `sudo apt-get install tesseract-ocr`.
On macOS, use `brew install tesseract`. On Windows, install Tesseract and make
its executable available on PATH. Add language packs for the languages you read.

For `.doc` files on Debian/Ubuntu, install `antiword` with
`sudo apt-get install antiword`. Converting legacy Office files to `.docx` or
`.xlsx` is another option. The `legacy-docs` extra provides a Python fallback:

```bash
python -m pip install -e ".[legacy-docs]"
```

Run `python scripts/check_system_deps.py` from the repository root to inspect
available system dependencies, including browser fonts.

## Files through the API

The server exposes `GET /files` and `POST /files/upload`, plus file deletion and
clearing endpoints. Consult `http://127.0.0.1:8000/docs` for the request schema
and session parameters before integrating a client.

See [Running Copanion](running-copanion.md) for server startup and
[Configuration](../configuration.md) for storage and permission settings.
