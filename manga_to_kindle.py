"""
manga_to_kindle.py
Pipeline: download ZIP de mangá → EPUB otimizado para Kindle Paperwhite 6" → envia por email

Uso:
  python manga_to_kindle.py                    # envia ZIPs pendentes em zips/
  python manga_to_kindle.py --download 1152 1178  # baixa capítulos e envia
"""

import argparse
import json
import os
import re
import sys
import time
import uuid
import zipfile
import smtplib
import tempfile
import shutil
from pathlib import Path
from email import encoders
from email.header import Header
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO

import requests
from PIL import Image
from dotenv import load_dotenv

# ── Configuração ──────────────────────────────────────────────────────────────

load_dotenv(Path(__file__).parent / ".env")

KINDLE_EMAIL   = os.environ["KINDLE_EMAIL"]
GMAIL_USER     = os.environ["GMAIL_USER"]
GMAIL_APP_PASS = os.environ["GMAIL_APP_PASSWORD"]
MANGA_AUTHOR   = os.environ.get("MANGA_AUTHOR", "Desconhecido")

ZIPS_DIR  = Path(__file__).parent / "zips"
DONE_DIR  = Path(__file__).parent / "enviados"
SENT_LOG  = Path(__file__).parent / "enviados.json"

BASE_URL = "https://scan.onepieceproject.com.br/?Capitulo={}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9",
}

# Kindle Paperwhite 6" — 1072 × 1448 px
SCREEN_W, SCREEN_H = 1072, 1448

# ── Utilitários ───────────────────────────────────────────────────────────────

def load_sent_log() -> set:
    if SENT_LOG.exists():
        return set(json.loads(SENT_LOG.read_text(encoding="utf-8")))
    return set()


def save_sent_log(sent: set) -> None:
    SENT_LOG.write_text(json.dumps(sorted(sent), indent=2, ensure_ascii=False), encoding="utf-8")


def clean_title(stem: str) -> str:
    """Remove caracteres problemáticos mantendo Unicode legível."""
    cleaned = re.sub(r'[<>:"/\\|?*]', "", stem).strip()
    return re.sub(r"\s+", " ", cleaned)


def natural_key(s: str):
    """Ordena strings com números de forma natural (pagina-2 < pagina-10)."""
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r"(\d+)", s)]


def prepare_image(data: bytes) -> bytes:
    """Redimensiona para a tela do Kindle em tons de cinza e retorna JPEG bytes."""
    img = Image.open(BytesIO(data)).convert("L")
    img.thumbnail((SCREEN_W, SCREEN_H), Image.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


# ── Download ──────────────────────────────────────────────────────────────────

def already_have(chapter: int) -> bool:
    """Retorna True se o ZIP do capítulo já está em zips/ ou enviados/."""
    pattern = re.compile(rf"\b{chapter}\b")
    for d in (ZIPS_DIR, DONE_DIR):
        if d.exists():
            for f in d.glob("*.zip"):
                if pattern.search(f.stem):
                    return True
    return False


def fetch_chapter_data(chapter: int) -> tuple[str, list[str]] | tuple[None, None]:
    """
    Extrai título e lista de URLs de imagens do objeto `chapters` no JS da página.
    O site não tem ZIP pré-gerado — as imagens ficam em catbox.moe e o browser
    monta o ZIP via JSZip no clique do botão.
    """
    url = BASE_URL.format(chapter)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"  Erro ao acessar página do capítulo {chapter}: {e}")
        return None, None

    # requests às vezes detecta encoding errado (latin-1) para páginas UTF-8 sem BOM;
    # decodificamos os bytes diretamente para garantir
    html = resp.content.decode("utf-8", errors="replace")

    # Localiza o bloco `<número>: { title: "...", pages: [...] }` no JS inline
    pattern = re.compile(
        rf'{chapter}\s*:\s*\{{'
        r'\s*title\s*:\s*"([^"]+)"'
        r'.*?pages\s*:\s*\[([^\]]+)\]',
        re.DOTALL,
    )
    m = pattern.search(html)
    if not m:
        print(f"  Dados do capítulo {chapter} não encontrados no JS da página.")
        return None, None

    title = m.group(1).strip()
    urls = re.findall(r'https?://[^\s"\']+', m.group(2))
    if not urls:
        print(f"  Nenhuma URL de imagem encontrada para o capítulo {chapter}.")
        return None, None

    return title, urls


def download_chapter(chapter: int) -> Path | None:
    """
    Baixa as imagens do capítulo, empacota em ZIP e salva em zips/.
    Retorna o caminho do ZIP ou None em caso de falha.
    """
    ZIPS_DIR.mkdir(exist_ok=True)

    if already_have(chapter):
        print(f"  Capítulo {chapter} já baixado — pulando.")
        return None

    print(f"  Buscando dados do capítulo {chapter}...")
    title, img_urls = fetch_chapter_data(chapter)
    if not title or not img_urls:
        return None

    print(f"  {len(img_urls)} páginas encontradas — baixando imagens...")

    filename = clean_title(title) + ".zip"
    dest = ZIPS_DIR / filename

    try:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as zf:
            for i, img_url in enumerate(img_urls, 1):
                try:
                    r = requests.get(img_url, headers=HEADERS, timeout=30)
                    r.raise_for_status()
                except requests.RequestException as e:
                    print(f"  Aviso: falha ao baixar página {i}: {e}")
                    continue
                ext = img_url.rsplit(".", 1)[-1].lower() or "jpg"
                zf.writestr(f"pagina-{i:03d}.{ext}", r.content)
                print(f"  [{i}/{len(img_urls)}] página {i} OK", end="\r")
    except Exception as e:
        print(f"  Erro ao criar ZIP: {e}")
        dest.unlink(missing_ok=True)
        return None

    print()  # quebra a linha do progresso
    size_kb = dest.stat().st_size // 1024
    print(f"  Salvo: {dest.name} ({size_kb} KB)")
    time.sleep(1)  # pausa gentil entre downloads
    return dest


def download_range(start: int, end: int) -> None:
    """Baixa capítulos de start até end (inclusive)."""
    print(f"\nBaixando capítulos {start}–{end}...\n")
    for chapter in range(start, end + 1):
        print(f"[↓] Capítulo {chapter}")
        download_chapter(chapter)


# ── Construção do EPUB ────────────────────────────────────────────────────────

def build_epub(title: str, pages: list[tuple[str, bytes]], out_path: Path) -> None:
    imgs_data = [prepare_image(data) for _, data in pages]
    book_id = str(uuid.uuid4())

    title_xml = (title
                 .replace("&", "&amp;")
                 .replace("<", "&lt;")
                 .replace(">", "&gt;")
                 .replace('"', "&quot;"))
    author_xml = MANGA_AUTHOR.replace("&", "&amp;")

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as epub:
        # mimetype deve ser o primeiro arquivo e sem compressão
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        epub.writestr(info, "application/epub+zip")

        epub.writestr("META-INF/container.xml", (
            '<?xml version="1.0"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            '  <rootfiles>\n'
            '    <rootfile full-path="OEBPS/content.opf"'
            ' media-type="application/oebps-package+xml"/>\n'
            '  </rootfiles>\n'
            '</container>'
        ))

        for i, img_data in enumerate(imgs_data):
            epub.writestr(f"OEBPS/images/page_{i+1:03d}.jpg", img_data)

        for i in range(len(imgs_data)):
            xhtml = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN"'
                ' "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
                '<html xmlns="http://www.w3.org/1999/xhtml">\n'
                '<head>\n'
                f'  <title>Página {i+1}</title>\n'
                '  <style>body{margin:0;padding:0;background:#000;}'
                'img{display:block;width:100%;height:auto;}</style>\n'
                '</head>\n'
                '<body>\n'
                f'  <img src="../images/page_{i+1:03d}.jpg" alt="Página {i+1}"/>\n'
                '</body>\n'
                '</html>'
            )
            epub.writestr(f"OEBPS/pages/page_{i+1:03d}.xhtml", xhtml)

        img_items = []
        for i in range(len(imgs_data)):
            if i == 0:
                img_items.append(
                    '    <item id="img-cover" href="images/page_001.jpg"'
                    ' media-type="image/jpeg" properties="cover-image"/>'
                )
            else:
                img_items.append(
                    f'    <item id="img-{i+1:03d}" href="images/page_{i+1:03d}.jpg"'
                    f' media-type="image/jpeg"/>'
                )

        page_items = [
            f'    <item id="page-{i+1:03d}" href="pages/page_{i+1:03d}.xhtml"'
            f' media-type="application/xhtml+xml"/>'
            for i in range(len(imgs_data))
        ]

        spine_items = [
            f'    <itemref idref="page-{i+1:03d}"/>'
            for i in range(len(imgs_data))
        ]

        content_opf = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"'
            f' unique-identifier="bookid">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            f'    <dc:identifier id="bookid">{book_id}</dc:identifier>\n'
            f'    <dc:title>{title_xml}</dc:title>\n'
            f'    <dc:creator>{author_xml}</dc:creator>\n'
            '    <dc:language>pt</dc:language>\n'
            '    <meta name="cover" content="img-cover"/>\n'
            '  </metadata>\n'
            '  <manifest>\n'
            '    <item id="nav" href="nav.xhtml"'
            ' media-type="application/xhtml+xml" properties="nav"/>\n'
            '    <item id="ncx" href="toc.ncx"'
            ' media-type="application/x-dtbncx+xml"/>\n'
            + "\n".join(img_items) + "\n"
            + "\n".join(page_items) + "\n"
            '  </manifest>\n'
            '  <spine toc="ncx">\n'
            + "\n".join(spine_items) + "\n"
            '  </spine>\n'
            '</package>'
        )
        epub.writestr("OEBPS/content.opf", content_opf)

        nav_points = "\n".join(
            f'    <navPoint id="page{i+1}" playOrder="{i+1}">\n'
            f'      <navLabel><text>Página {i+1}</text></navLabel>\n'
            f'      <content src="pages/page_{i+1:03d}.xhtml"/>\n'
            f'    </navPoint>'
            for i in range(len(imgs_data))
        )
        toc_ncx = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN"'
            ' "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            '  <head>\n'
            f'    <meta name="dtb:uid" content="{book_id}"/>\n'
            '  </head>\n'
            f'  <docTitle><text>{title_xml}</text></docTitle>\n'
            '  <navMap>\n'
            + nav_points + "\n"
            '  </navMap>\n'
            '</ncx>'
        )
        epub.writestr("OEBPS/toc.ncx", toc_ncx)

        nav_items = "\n".join(
            f'      <li><a href="pages/page_{i+1:03d}.xhtml">Página {i+1}</a></li>'
            for i in range(len(imgs_data))
        )
        nav_xhtml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"'
            ' xmlns:epub="http://www.idpf.org/2007/ops">\n'
            f'<head><title>{title_xml}</title></head>\n'
            '<body>\n'
            '  <nav epub:type="toc">\n'
            '    <ol>\n'
            + nav_items + "\n"
            '    </ol>\n'
            '  </nav>\n'
            '</body>\n'
            '</html>'
        )
        epub.writestr("OEBPS/nav.xhtml", nav_xhtml)

    print(f"  EPUB criado: {out_path.name} ({out_path.stat().st_size // 1024} KB)")


# ── Envio por email ───────────────────────────────────────────────────────────

def send_to_kindle(epub_path: Path, title: str) -> None:
    msg = MIMEMultipart()
    msg["From"]    = GMAIL_USER
    msg["To"]      = KINDLE_EMAIL
    msg["Subject"] = Header(title, "utf-8").encode()

    msg.attach(MIMEText("Enviado pelo pipeline manga_to_kindle.", "plain"))

    with open(epub_path, "rb") as f:
        part = MIMEBase("application", "epub+zip")
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header(
        "Content-Disposition",
        "attachment",
        filename=("utf-8", "", f"{title}.epub"),
    )
    msg.attach(part)

    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.ehlo()
        server.starttls()
        server.login(GMAIL_USER, GMAIL_APP_PASS)
        server.sendmail(GMAIL_USER, KINDLE_EMAIL, msg.as_string())

    time.sleep(3)  # pausa para evitar throttling do Gmail
    print(f"  Enviado para {KINDLE_EMAIL}")


# ── Pipeline principal ────────────────────────────────────────────────────────

def process_zip(zip_path: Path, tmp_dir: Path, sent_log: set) -> None:
    print(f"\n[→] {zip_path.name}")

    if zip_path.name in sent_log:
        print("  Já enviado anteriormente — pulando.")
        return

    pages_raw: dict[str, bytes] = {}
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            try:
                name = info.filename.encode("cp437").decode("utf-8")
            except (UnicodeDecodeError, UnicodeEncodeError):
                name = info.filename

            if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                pages_raw[Path(name).name] = zf.read(info.filename)

    if not pages_raw:
        print("  Nenhuma imagem encontrada — pulando.")
        return

    sorted_names = sorted(pages_raw.keys(), key=natural_key)
    print(f"  {len(sorted_names)} páginas encontradas")

    pages = [(name, pages_raw[name]) for name in sorted_names]

    title     = clean_title(zip_path.stem)
    epub_path = tmp_dir / f"{title}.epub"
    build_epub(title, pages, epub_path)

    send_to_kindle(epub_path, title)

    sent_log.add(zip_path.name)
    save_sent_log(sent_log)

    DONE_DIR.mkdir(exist_ok=True)
    shutil.move(str(zip_path), DONE_DIR / zip_path.name)
    print(f"  ZIP movido para enviados/")


def send_pending() -> None:
    zips = sorted(ZIPS_DIR.glob("*.zip"), key=lambda p: natural_key(p.name))

    if not zips:
        print("Nenhum ZIP encontrado em", ZIPS_DIR)
        sys.exit(0)

    sent_log = load_sent_log()
    pending  = [z for z in zips if z.name not in sent_log]

    if not pending:
        print("Todos os ZIPs já foram enviados anteriormente.")
        sys.exit(0)

    print(f"Encontrados {len(zips)} ZIP(s), {len(pending)} pendente(s).\n")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        errors  = []
        for zip_path in pending:
            try:
                process_zip(zip_path, tmp_dir, sent_log)
            except Exception as e:
                print(f"  ERRO: {e}")
                errors.append((zip_path.name, str(e)))

    print("\n── Concluído ──")
    if errors:
        print("Falhas:")
        for name, err in errors:
            print(f"  {name}: {err}")
    else:
        print(f"Todos os {len(pending)} capítulo(s) enviados com sucesso!")


def main():
    parser = argparse.ArgumentParser(description="Manga → Kindle pipeline")
    parser.add_argument(
        "--download", nargs=2, metavar=("INICIO", "FIM"), type=int,
        help="Baixa capítulos no intervalo [INICIO, FIM] antes de enviar",
    )
    args = parser.parse_args()

    if args.download:
        start, end = args.download
        download_range(start, end)

    send_pending()


if __name__ == "__main__":
    main()
