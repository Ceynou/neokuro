"""PDF volumes. Needs the "pdf" extra: import this module only when a PDF is processed."""
import io
import math
import unicodedata
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from pikepdf import Array, Dictionary, Name

from neokuro.converter import parse_owocr_file
from neokuro.owosocket import OwocrResult


DEFAULT_DPI = 300
MAX_SIDE = 5000  # pixels
JPEG_QUALITY = 95

# A font whose only character is a line without area, as large as an em square, so nothing is ever
# drawn. It is not simply empty because PDFium drops text whose glyphs have no size.
GLYPHLESS_FONT = Path(__file__).with_name("glyphless.ttf")
ASCENT = 880
DESCENT = -120
# Not exactly one em (1000), because Poppler then puts spaces between the characters of some lines.
VERTICAL_ADVANCE = 1010

Point = tuple[float, float]


class PdfError(Exception):
    """A PDF that cannot be read."""


def render_pages(pdf_path: Path, output_dir: Path) -> bool:
    """Write every page as page_0001.jpg, ... Returns whether the PDF already contains text."""
    has_text = False
    try:
        with pdfium.PdfDocument(pdf_path) as pdf:
            digits = max(4, len(str(len(pdf))))
            for number, page in enumerate(pdf, 1):
                image = page.render(scale=_get_render_scale(page)).to_pil().convert("RGB")
                image.save(output_dir / f"page_{number:0{digits}}.jpg", quality=JPEG_QUALITY)
                if not has_text:
                    has_text = _has_text(page)
                page.close()
    except pdfium.PdfiumError as error:
        raise PdfError(f"The PDF could not be read: {error}") from error
    return has_text


def _get_render_scale(page: pdfium.PdfPage) -> float:
    """Pixels per point: the resolution of the scan if the page is one, else DEFAULT_DPI."""
    width, height = page.get_size()
    scale = DEFAULT_DPI / 72
    largest_area = width * height / 2
    for image in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
        # Bounds inside a form are relative to the form, so only top level images are usable.
        if image.level > 0:
            continue
        left, bottom, right, top = image.get_bounds()
        area = (right - left) * (top - bottom)
        if area > largest_area:
            largest_area = area
            pixel_width, pixel_height = image.get_px_size()
            scale = math.sqrt(pixel_width * pixel_height / area)
    return min(scale, MAX_SIDE / max(width, height))


def write_searchable_pdf(
    pdf_path: Path, output_path: Path, results: list[OwocrResult], ignore_text: bool = False,
) -> None:
    """Copy the PDF, adding the recognised text of each page as an invisible layer.

    With ignore_text, the text that the PDF already contains is not selectable in the copy.
    """
    with pdfium.PdfDocument(pdf_path) as rendered, pikepdf.open(pdf_path) as pdf:
        if ignore_text:
            _remove_text(rendered, pdf)
        font = _TextLayerFont(pdf)
        for rendered_page, page, result in zip(rendered, pdf.pages, results, strict=True):
            content = _build_text_layer(font, rendered_page, result)
            if not content:
                continue
            # Resources can be shared between pages or inherited: give the page its own.
            resources = Dictionary(page.resources)
            fonts = Dictionary(resources.get(Name.Font, Dictionary()))
            fonts[font.HORIZONTAL] = font.horizontal
            fonts[font.VERTICAL] = font.vertical
            resources.Font = fonts
            page.obj.Resources = resources
            # Isolate the page's own graphics state from the text layer.
            page.contents_add(b"q\n", prepend=True)
            page.contents_add(b"\nQ\n" + content)
        font.finish()
        pdf.save(output_path)


def _remove_text(rendered: pdfium.PdfDocument, pdf: pikepdf.Pdf) -> None:
    """Remove invisible text, and turn the pages that have visible text into images."""
    with_text = [number for number, page in enumerate(rendered) if _has_text(page)]
    for number in with_text:
        page = pdf.pages[number]
        page.obj.Resources = Dictionary(page.resources)
        page.obj.Contents = pdf.make_stream(_strip_invisible_text(pdf, page, page.obj.Resources))

    buffer = io.BytesIO()
    pdf.save(buffer)
    with pdfium.PdfDocument(buffer.getvalue()) as stripped:
        for number in with_text:
            if _has_text(stripped[number]) or not _look_same(rendered[number], stripped[number]):
                _replace_with_image(pdf, pdf.pages[number], rendered[number])


def _has_text(page: pdfium.PdfPage) -> bool:
    return page.get_textpage().count_chars() > 0


def _look_same(page: pdfium.PdfPage, other: pdfium.PdfPage) -> bool:
    return page.render(scale=1).to_pil().tobytes() == other.render(scale=1).to_pil().tobytes()


def _strip_invisible_text(pdf: pikepdf.Pdf, source, resources: Dictionary, mode: int = 0) -> bytes:
    """The content of a page or form without the text shown in rendering mode 3 (invisible).

    Forms inherit the mode, so they are replaced in the resources by stripped copies.
    """
    forms = Dictionary(resources.get(Name.XObject, Dictionary()))
    modes = []
    kept = []
    for instruction in pikepdf.parse_content_stream(source):
        operator = str(instruction.operator)
        if operator == "q":
            modes.append(mode)
        elif operator == "Q" and modes:
            mode = modes.pop()
        elif operator == "Tr":
            mode = int(instruction.operands[0])
        elif operator in ("Tj", "TJ", "'", '"') and mode == 3:
            continue
        elif operator == "Do":
            form = forms.get(instruction.operands[0])
            if form is not None and form.get(Name.Subtype) == Name.Form:
                form_resources = Dictionary(form.get(Name.Resources, resources))
                content = _strip_invisible_text(pdf, form, form_resources, mode)
                stripped = pdf.make_stream(content)
                for key, value in form.stream_dict.items():
                    if key not in ("/Length", "/Filter", "/DecodeParms"):
                        stripped[key] = value
                stripped.Resources = form_resources
                name = Name.random(prefix="Neokuro")
                forms[name] = pdf.make_indirect(stripped)
                instruction = pikepdf.ContentStreamInstruction([name], instruction.operator)
        kept.append(instruction)
    resources.XObject = forms
    return pikepdf.unparse_content_stream(kept)


def _replace_with_image(pdf: pikepdf.Pdf, page: pikepdf.Page, rendered: pdfium.PdfPage) -> None:
    # Annotations stay on the page, so they must not be in the image too.
    bitmap = rendered.render(scale=_get_render_scale(rendered), may_draw_forms=False, draw_annots=False)
    image = bitmap.to_pil().convert("RGB")
    jpeg = io.BytesIO()
    image.save(jpeg, "JPEG", quality=JPEG_QUALITY)
    xobject = pdf.make_stream(
        jpeg.getvalue(),
        Type=Name.XObject,
        Subtype=Name.Image,
        Width=image.width,
        Height=image.height,
        ColorSpace=Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=Name.DCTDecode,
    )
    to_page = _get_pixel_to_page(rendered, 1, 1)
    top_left, bottom_right, bottom_left = to_page(0, 0), to_page(1, 1), to_page(0, 1)
    matrix = (
        bottom_right[0] - bottom_left[0], bottom_right[1] - bottom_left[1],
        top_left[0] - bottom_left[0], top_left[1] - bottom_left[1],
        *bottom_left,
    )
    numbers = " ".join(f"{n:.5f}" for n in matrix)
    page.obj.Resources = Dictionary(XObject=Dictionary(NeokuroPage=xobject))
    page.obj.Contents = pdf.make_stream(f"q {numbers} cm /NeokuroPage Do Q\n".encode("ascii"))


def _build_text_layer(font: "_TextLayerFont", page: pdfium.PdfPage, result: OwocrResult) -> bytes:
    page_data = parse_owocr_file(result["json_data"], result["filename"])
    to_page = _get_pixel_to_page(page, page_data["img_width"], page_data["img_height"])

    lines = []
    for block in page_data["blocks"]:
        for text, corners in zip(block["lines"], block["lines_coords"]):
            text = "".join(c for c in text if c.isprintable()).strip()
            if not text:
                continue
            top_left, top_right, _, bottom_left = (to_page(x, y) for x, y in corners)
            matrix = _get_text_matrix(text, block["vertical"], top_left, top_right, bottom_left)
            if matrix is not None:
                lines.append((text, block["vertical"], matrix))
    if not lines:
        return b""

    commands = []
    for number, (text, vertical, matrix) in enumerate(lines):
        # Viewers derive the selection from the font size, so it has to be the real one:
        # with size 1 and all of the scaling in the matrix, PDFium selects boxes without height.
        size = math.hypot(matrix[2], matrix[3])
        scaled = [n / size for n in matrix[:4]] + list(matrix[4:])
        numbers = " ".join(f"{n:.5f}" for n in scaled)
        name = font.VERTICAL if vertical else font.HORIZONTAL
        next_matrix = lines[number + 1][2] if number + 1 < len(lines) else None
        split = _get_split(text, matrix, next_matrix) if vertical else 0
        parts = [part for part in (text[:split], text[split:]) if part]
        shown = " ".join(f"<{font.encode(part)}> Tj" for part in parts)
        commands.append(f"{name} {size:.4f} Tf {numbers} Tm {shown}")
    # 3 Tr: neither filled nor stroked
    return "\n".join(["q BT 3 Tr", *commands, "ET Q\n"]).encode("ascii")


def _get_split(text: str, matrix: tuple[float, ...], next_matrix: tuple[float, ...] | None) -> int:
    """Where to split a vertical line in two strings.

    PDFium sorts consecutive strings that start at the same height from left to right, which would
    reverse vertical columns. A second string that starts at another height than the next line
    prevents it. Splits near the middle are preferred.
    """
    middle = len(text) // 2
    if next_matrix is None:
        return middle
    splits = sorted(range(1, len(text)), key=lambda split: abs(split - middle))
    advance = matrix[3] * VERTICAL_ADVANCE / 1000
    # Distance between the start of the second string and that of the next line, in page units
    distances = {split: abs(matrix[5] - split * advance - next_matrix[5]) for split in splits}
    margin = max(math.hypot(*matrix[:2]), math.hypot(*next_matrix[:2]))
    for split in splits:
        if distances[split] > margin:
            return split
    return max(splits, key=distances.__getitem__, default=0)


def _get_pixel_to_page(page: pdfium.PdfPage, img_width: int, img_height: int):
    """Map image pixels to PDF coordinates, whatever the crop and rotation of the page."""
    size = 1_000_000

    def device_to_page(x: int, y: int) -> Point:
        page_x, page_y = pdfium_c.c_double(), pdfium_c.c_double()
        pdfium_c.FPDF_DeviceToPage(page, 0, 0, size, size, 0, x, y, page_x, page_y)
        return page_x.value, page_y.value

    origin, right, bottom = device_to_page(0, 0), device_to_page(size, 0), device_to_page(0, size)

    def to_page(x: float, y: float) -> Point:
        across, down = x / img_width, y / img_height
        return (
            origin[0] + across * (right[0] - origin[0]) + down * (bottom[0] - origin[0]),
            origin[1] + across * (right[1] - origin[1]) + down * (bottom[1] - origin[1]),
        )

    return to_page


def _get_text_matrix(
    text: str, vertical: bool, top_left: Point, top_right: Point, bottom_left: Point,
) -> tuple[float, ...] | None:
    """Stretch text of font size 1 so that it exactly fills the box of its line."""
    across = (top_right[0] - top_left[0], top_right[1] - top_left[1])
    up = (top_left[0] - bottom_left[0], top_left[1] - bottom_left[1])
    if not math.hypot(*across) or not math.hypot(*up):
        return None

    if vertical:
        # Vertical text starts at the top centre.
        ems = len(text) * VERTICAL_ADVANCE / 1000
        up = (up[0] / ems, up[1] / ems)
        start = (top_left[0] + across[0] / 2, top_left[1] + across[1] / 2)
    else:
        ems = sum(_get_char_width(c) for c in text) / 1000
        across = (across[0] / ems, across[1] / ems)
        descent = -DESCENT / 1000
        start = (bottom_left[0] + up[0] * descent, bottom_left[1] + up[1] * descent)
    return *across, *up, *start


def _get_char_width(char: str) -> int:
    return 500 if unicodedata.east_asian_width(char) in ("Na", "H", "N") else 1000


class _TextLayerFont:
    """The invisible font in both writing directions, with one code per distinct character."""

    HORIZONTAL = Name.NeokuroH
    VERTICAL = Name.NeokuroV

    def __init__(self, pdf: pikepdf.Pdf):
        self._pdf = pdf
        self._codes: dict[str, int] = {}
        self.horizontal = pdf.make_indirect(Dictionary())
        self.vertical = pdf.make_indirect(Dictionary())

    def encode(self, text: str) -> str:
        return "".join(f"{self._codes.setdefault(c, len(self._codes) + 1):04X}" for c in text)

    def finish(self) -> None:
        """Fill in the fonts once every character is known."""
        pdf = self._pdf
        base_font = Name.NeokuroGlyphless
        descriptor = pdf.make_indirect(Dictionary(
            Type=Name.FontDescriptor,
            FontName=base_font,
            Flags=4,
            FontBBox=Array([0, DESCENT, 1000, ASCENT]),
            ItalicAngle=0,
            Ascent=ASCENT,
            Descent=DESCENT,
            CapHeight=ASCENT,
            StemV=80,
            FontFile2=pdf.make_stream(GLYPHLESS_FONT.read_bytes()),
        ))
        descendant = pdf.make_indirect(Dictionary(
            Type=Name.Font,
            Subtype=Name.CIDFontType2,
            BaseFont=base_font,
            CIDSystemInfo=Dictionary(
                Registry=pikepdf.String("Adobe"), Ordering=pikepdf.String("Identity"), Supplement=0,
            ),
            FontDescriptor=descriptor,
            DW=1000,
            W=Array([1, Array([_get_char_width(c) for c in self._codes])]),
            DW2=Array([ASCENT, -VERTICAL_ADVANCE]),
            CIDToGIDMap=pdf.make_stream(b"\x00\x00" + b"\x00\x01" * len(self._codes)),
        ))
        to_unicode = pdf.make_stream(self._build_to_unicode())
        for font, encoding in (
            (self.horizontal, Name("/Identity-H")),
            (self.vertical, Name("/Identity-V")),
        ):
            font.Type = Name.Font
            font.Subtype = Name.Type0
            font.BaseFont = base_font
            font.Encoding = encoding
            font.DescendantFonts = Array([descendant])
            font.ToUnicode = to_unicode

    def _build_to_unicode(self) -> bytes:
        lines = [
            "/CIDInit /ProcSet findresource begin",
            "12 dict begin",
            "begincmap",
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
            "/CMapName /Adobe-Identity-UCS def",
            "/CMapType 2 def",
            "1 begincodespacerange",
            "<0000> <FFFF>",
            "endcodespacerange",
        ]
        mappings = [
            f"<{code:04X}> <{char.encode('utf-16-be').hex().upper()}>"
            for char, code in self._codes.items()
        ]
        for start in range(0, len(mappings), 100):  # The most a section can hold
            section = mappings[start:start + 100]
            lines += [f"{len(section)} beginbfchar", *section, "endbfchar"]
        lines += [
            "endcmap",
            "CMapName currentdict /CMap defineresource pop",
            "end",
            "end",
        ]
        return "\n".join(lines).encode("ascii")
