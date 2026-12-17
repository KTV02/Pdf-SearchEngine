# Third-party components

The project's own code is licensed as described in [README.md](README.md#license). The components below are separate works under their own licences. They are not changed by this project. Licences are those stated by each package; update this list when a dependency changes.

## Python packages in the backend and mail images

| Licence | Packages |
| --- | --- |
| BSD | Flask, IMAPClient, itsdangerous, Jinja2, MarkupSafe, PyPDF2, Pygments, Werkzeug, Whoosh, click, idna, lxml, psutil, reportlab |
| MIT or MIT-CMU | blinker, charset-normalizer, exceptiongroup, flask-cors, iniconfig, pdf2image, Pillow, pluggy, pytest, tomli, urllib3 |
| Apache-2.0 | pytesseract, requests |
| Apache-2.0 or BSD-2-Clause | packaging |
| BSD and public domain | pycryptodome |
| PSF-2.0 | typing_extensions |
| MPL-2.0 | certifi, pikepdf |
| LGPL-3.0 | fpdf, img2pdf |
| LGPL | clamd, pyzmail36 |

## Programs in the images

| Program | Licence | Use |
| --- | --- | --- |
| Ghostscript | AGPL-3.0 or commercial licence from Artifex | Compresses PDF pages, run as a separate process |
| Poppler | GPL-2.0 or later | Page previews and text extraction, run as a separate process |
| qpdf | Apache-2.0 | PDF processing |
| Tesseract and its language data | Apache-2.0 | OCR |
| nginx | BSD-2-Clause | Serves the frontend |
| Python | PSF-2.0 | Runtime |

The images are based on Alpine and Debian images, which contain further packages under their own licences.

## Loaded or run separately

| Component | Licence | How |
| --- | --- | --- |
| Vue 2 | MIT | Loaded by the browser from a CDN |
| axios | MIT | Loaded by the browser from a CDN |
| ClamAV | GPL-2.0 | Official image in its own container |

Whoever passes on images must also meet the conditions of these licences, for example by including licence texts and offering the source code of GPL and LGPL components.
