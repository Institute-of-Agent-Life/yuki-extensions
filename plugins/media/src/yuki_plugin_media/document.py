"""Bounded, disposable reader for untrusted PDFs and still images."""

import base64
from io import BytesIO
import json
import resource
import sys
import warnings


def read():
    resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (4, 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    content = sys.stdin.buffer.read((16 << 20) + 1)
    if len(content) > 16 << 20:
        raise ValueError("oversize")

    def restrict(event, args):
        if event in ("socket.connect", "socket.bind", "socket.getaddrinfo", "os.system", "subprocess.Popen"):
            raise PermissionError(event)
        if event == "open" and isinstance(args[2], int) and args[2] & 3:
            raise PermissionError("writes denied")

    sys.addaudithook(restrict)
    if content.startswith(b"%PDF-"):
        from pypdf import PdfReader

        pdf = PdfReader(BytesIO(content), strict=True)
        if pdf.is_encrypted:
            raise ValueError("encrypted")
        pages = len(pdf.pages)
        text = "\n".join(pdf.pages[i].extract_text() for i in range(min(8, pages)))
        if not text.strip():
            raise ValueError("no text")
        return {"kind": "pdf", "text": text[:8000], "pages": pages,
                "truncated": pages > 8 or len(text) > 8000}

    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 16_000_000
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    with Image.open(BytesIO(content), formats=["JPEG", "PNG", "GIF", "WEBP"]) as image:
        # MPO cover only. Animated files must not spin through a long frame sequence.
        image.seek(0)
        photo = ImageOps.exif_transpose(image).convert("RGB")
        photo.thumbnail((1024, 1024))
        output = BytesIO()
        photo.save(output, "PNG")
        return {"kind": "image", "format": image.format, "png": base64.b64encode(output.getvalue()).decode()}


if __name__ == "__main__":
    print(json.dumps(read(), ensure_ascii=False))
