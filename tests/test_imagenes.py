"""
S6 / A-08 — Límites de las imágenes subidas a la IA.

`decodificar_bytes_imagen_sync` valida el número mágico (JPEG/PNG), lee las
dimensiones de la cabecera y rechaza >40 MP antes de descomprimir, y entrega a
YOLO la imagen con lado mayor <= 2048 px. Los endpoints responden 413 (bomba) y
422 (no es una imagen) sin llegar a la inferencia.
"""
import io
import struct
import zlib

import numpy as np
import pytest
from PIL import Image

from app.vision import pipeline
from app.vision.pipeline import (
    MAX_IMAGE_PIXELS,
    MAX_LADO_INFERENCIA_PX,
    ImagenDemasiadoGrande,
    ImagenNoValida,
    decodificar_bytes_imagen_sync,
    detectar_formato_imagen,
)
from tests.fakes import bearer, nuevo_usuario, token_acceso

API = "/api/v1"


def _imagen_bytes(ancho: int, alto: int, formato: str = "PNG", modo: str = "RGB", **kwargs) -> bytes:
    buf = io.BytesIO()
    Image.new(modo, (ancho, alto), color=(200, 120, 40) if modo == "RGB" else 128).save(buf, format=formato, **kwargs)
    return buf.getvalue()


def _png_bomba(ancho: int, alto: int) -> bytes:
    """PNG de pocos bytes cuya cabecera IHDR declara `ancho`x`alto` (CRC válido)."""
    png = bytearray(_imagen_bytes(8, 8, "PNG", modo="L"))
    # Firma (8) + longitud (4) + "IHDR" (4) → ancho y alto en los bytes 16..24.
    png[16:24] = struct.pack(">II", ancho, alto)
    png[29:33] = struct.pack(">I", zlib.crc32(bytes(png[12:29])) & 0xFFFFFFFF)
    return bytes(png)


# ---------------------------------------------------------------------------
# Validación del tipo real
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("formato", ["JPEG", "PNG"])
def test_detecta_formato_por_numero_magico(formato):
    assert detectar_formato_imagen(_imagen_bytes(16, 16, formato)) == formato


@pytest.mark.parametrize(
    "contenido",
    [
        pytest.param(b"GIF89a" + b"\x00" * 64, id="gif"),
        pytest.param(b"<svg xmlns='http://www.w3.org/2000/svg'/>", id="svg"),
        pytest.param(b"%PDF-1.7\n" + b"\x00" * 64, id="pdf"),
        pytest.param(b"\x00\x00\x00", id="binario"),
    ],
)
def test_rechaza_formatos_no_permitidos(contenido):
    with pytest.raises(ImagenNoValida):
        decodificar_bytes_imagen_sync(contenido)


def test_rechaza_firma_valida_con_contenido_corrupto():
    with pytest.raises(ImagenNoValida):
        decodificar_bytes_imagen_sync(b"\x89PNG\r\n\x1a\n" + b"basura" * 20)
    with pytest.raises(ImagenNoValida):
        decodificar_bytes_imagen_sync(b"\xff\xd8\xff\xe0prueba")


def test_rechaza_png_disfrazado_de_jpeg():
    """La firma decide el decodificador: un PNG con cabecera JPEG no se abre como PNG."""
    png = _imagen_bytes(16, 16, "PNG")
    with pytest.raises(ImagenNoValida):
        decodificar_bytes_imagen_sync(b"\xff\xd8\xff" + png[3:])


def test_jpeg_truncado_es_422_no_500():
    jpeg = _imagen_bytes(64, 64, "JPEG")
    with pytest.raises(ImagenNoValida):
        decodificar_bytes_imagen_sync(jpeg[: len(jpeg) // 3])


# ---------------------------------------------------------------------------
# Límite de píxeles (bomba de descompresión)
# ---------------------------------------------------------------------------
def test_limite_global_de_pillow():
    assert Image.MAX_IMAGE_PIXELS == MAX_IMAGE_PIXELS == 40_000_000


@pytest.mark.parametrize("ancho,alto", [(8000, 5001), (20000, 20000), (65535, 65535)])
def test_bomba_png_se_rechaza_por_cabecera(ancho, alto):
    bomba = _png_bomba(ancho, alto)
    assert len(bomba) < 200
    assert struct.unpack(">II", bomba[16:24]) == (ancho, alto)  # la cabecera declara la bomba
    with pytest.raises(ImagenDemasiadoGrande):
        decodificar_bytes_imagen_sync(bomba)


def test_bomba_no_descomprime(monkeypatch):
    """El rechazo ocurre antes de cargar los píxeles."""
    cargas = []
    original = Image.Image.load

    def _load_espia(self, *a, **k):
        cargas.append(self.size)
        return original(self, *a, **k)

    monkeypatch.setattr(Image.Image, "load", _load_espia)
    with pytest.raises(ImagenDemasiadoGrande):
        decodificar_bytes_imagen_sync(_png_bomba(20000, 20000))
    assert (20000, 20000) not in cargas


def test_imagen_justo_en_el_limite_no_es_bomba():
    # 40 MP exactos por cabecera: pasa el límite y falla después por datos insuficientes (422).
    with pytest.raises(ImagenNoValida) as exc:
        decodificar_bytes_imagen_sync(_png_bomba(8000, 5000))
    assert not isinstance(exc.value, ImagenDemasiadoGrande)


# ---------------------------------------------------------------------------
# Redimensionado seguro
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("formato", ["JPEG", "PNG"])
def test_imagen_pequena_conserva_tamano(formato):
    img = decodificar_bytes_imagen_sync(_imagen_bytes(640, 480, formato))
    assert img.shape == (480, 640, 3) and img.dtype == np.uint8


@pytest.mark.parametrize(
    "ancho,alto,esperado",
    [
        (4032, 3024, (1536, 2048)),  # horizontal 12 MP → (alto, ancho)
        (3024, 4032, (2048, 1536)),  # vertical
        (5000, 1000, (410, 2048)),
        (2048, 2048, (2048, 2048)),  # en el límite: intacta
    ],
)
@pytest.mark.parametrize("formato", ["JPEG", "PNG"])
def test_redimensiona_al_lado_mayor_2048(formato, ancho, alto, esperado):
    img = decodificar_bytes_imagen_sync(_imagen_bytes(ancho, alto, formato))
    assert max(img.shape[:2]) <= MAX_LADO_INFERENCIA_PX
    assert img.shape[:2] == pytest.approx(esperado, abs=1)


def test_aplica_rotacion_exif_antes_de_redimensionar():
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotar 90° (foto vertical de móvil)
    img = decodificar_bytes_imagen_sync(_imagen_bytes(4000, 3000, "JPEG", exif=exif.tobytes()))
    assert img.shape[:2] == (2048, 1536)


@pytest.mark.parametrize("modo", ["L", "RGBA", "P"])
def test_convierte_a_bgr_de_3_canales(modo):
    img = decodificar_bytes_imagen_sync(_imagen_bytes(32, 24, "PNG", modo=modo))
    assert img.shape == (24, 32, 3)


def test_redimensionar_no_cambia_las_medidas_en_cm():
    """E05 (3024x4032, tablero ArUco) decodificada a 1536x2048 da el mismo peso (±2 %)."""
    import cv2

    from tests.golden.escenas import ESCENAS_POR_ID, cargar_png, ejecutar

    escena = ESCENAS_POR_ID["E05"]
    original = cargar_png(escena)
    ok, png = cv2.imencode(".png", original)
    assert ok
    reducida = decodificar_bytes_imagen_sync(png.tobytes())
    assert reducida.shape[:2] == (2048, 1536)

    completo = ejecutar(escena, original)
    reducido = ejecutar(escena, reducida)
    assert reducido["metodo_calibracion"] == completo["metodo_calibracion"]
    for campo in ("peso_estimado_kg", "largo_cm", "ancho_cm", "area_cm2"):
        assert reducido[campo] == pytest.approx(completo[campo], rel=0.02), campo
    assert reducido["bbox"]["resolucion"] == "1536x2048"


# ---------------------------------------------------------------------------
# Endpoints: 413 / 422 antes de la inferencia
# ---------------------------------------------------------------------------
@pytest.fixture
def cliente_decodificacion_real(client, db, monkeypatch):
    """`client` con el decodificador real y una inferencia que registra si se llamó."""
    from app.api.v1.endpoints import pesajes
    from tests.fakes import RESULTADO_INFERENCIA

    monkeypatch.setattr(pesajes, "decodificar_bytes_imagen_sync", pipeline.decodificar_bytes_imagen_sync)
    inferencias = []

    def _inferencia(model, img_bgr, *a, **k):
        inferencias.append(img_bgr.shape)
        return dict(RESULTADO_INFERENCIA)

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferencia)
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    return client, bearer(token_acceso(admin)), inferencias


def _post_vision(client, headers, contenido, nombre="foto.jpg", tipo="image/jpeg"):
    return client.post(
        f"{API}/pesajes/vision",
        files={"file": (nombre, contenido, tipo)},
        data={"persistir": "false"},
        headers=headers,
    )


def test_endpoint_bomba_png_413(cliente_decodificacion_real):
    client, headers, inferencias = cliente_decodificacion_real
    resp = _post_vision(client, headers, _png_bomba(20000, 20000), "bomba.png", "image/png")
    assert resp.status_code == 413, resp.text
    assert inferencias == []


def test_endpoint_no_confia_en_content_type(cliente_decodificacion_real):
    client, headers, inferencias = cliente_decodificacion_real
    resp = _post_vision(client, headers, b"<?php echo 1; ?>" * 10, "foto.jpg", "image/jpeg")
    assert resp.status_code == 422, resp.text
    assert inferencias == []


def test_endpoint_entrega_a_yolo_imagen_reducida(cliente_decodificacion_real):
    client, headers, inferencias = cliente_decodificacion_real
    resp = _post_vision(client, headers, _imagen_bytes(4032, 3024, "JPEG"))
    assert resp.status_code == 200, resp.text
    assert inferencias == [(1536, 2048, 3)]


def test_endpoint_calibracion_bomba_413(cliente_decodificacion_real):
    client, headers, _ = cliente_decodificacion_real
    resp = client.post(
        f"{API}/pesajes/calibrar-aruco",
        files={"file": ("bomba.png", _png_bomba(20000, 20000), "image/png")},
        headers=headers,
    )
    assert resp.status_code == 413, resp.text
