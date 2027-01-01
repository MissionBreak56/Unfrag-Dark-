"""Gera o ícone do app (desenho original): disco com trilhas, uma delas fragmentada."""
import math
import os
from PIL import Image, ImageDraw

S = 1024
OUT = os.path.join(os.path.dirname(__file__), "..", "src", "unfrag", "assets")
BG, EDGE, DISK = (23, 26, 32), (42, 47, 57), (31, 35, 43)
BLUE, RED, HUB = (76, 141, 255), (239, 83, 80), (231, 233, 238)
C = S // 2


def arc(d, r, a0, a1, color, w):
    R = r + w / 2  # PIL desenha a espessura para dentro; assim r é a linha central
    box = [C - R, C - R, C + R, C + R]
    d.arc(box, a0, a1, fill=color, width=w)
    for a in (a0, a1):  # pontas arredondadas
        x, y = C + r * math.cos(math.radians(a)), C + r * math.sin(math.radians(a))
        d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=color)


def draw() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([24, 24, S - 24, S - 24], radius=210, fill=BG, outline=EDGE, width=10)
    d.ellipse([C - 400, C - 400, C + 400, C + 400], fill=DISK, outline=EDGE, width=8)
    w = 56
    # trilha externa: fragmentada (pedaços azuis e vermelhos espalhados)
    for a0, a1, col in ((-80, -20, BLUE), (0, 14, RED), (32, 100, BLUE), (122, 136, RED),
                        (156, 232, BLUE), (256, 270, RED), (288, 300, BLUE)):
        arc(d, 330, a0, a1, col, w)
    # trilha do meio: quase contínua
    arc(d, 235, -70, 250, BLUE, w)
    arc(d, 235, 272, 286, RED, w)
    # trilha interna: contínua (já desfragmentada)
    arc(d, 140, 0, 359.9, BLUE, w)
    # eixo
    d.ellipse([C - 62, C - 62, C + 62, C + 62], fill=HUB)
    d.ellipse([C - 22, C - 22, C + 22, C + 22], fill=DISK)
    return img


def draw_small() -> Image.Image:
    """Para 16–48 px: sem detalhes finos, que viram borrão. Um anel grosso com um trecho fragmentado."""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=220, fill=BG, outline=(86, 96, 116), width=40)
    d.ellipse([C - 430, C - 430, C + 430, C + 430], fill=DISK)
    arc(d, 300, 25, 295, BLUE, 180)
    arc(d, 300, 325, 355, RED, 180)
    d.ellipse([C - 120, C - 120, C + 120, C + 120], fill=HUB)
    return img


SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def frames():
    """Cada tamanho é reduzido direto do original (nunca de uma redução), com o desenho adequado."""
    small, big = draw_small(), draw()
    return [(small if s <= 48 else big).resize((s, s), Image.LANCZOS) for s in SIZES]


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    big = draw()
    big.resize((256, 256), Image.LANCZOS).save(os.path.join(OUT, "icon.png"))
    imgs = frames()
    imgs[-1].save(os.path.join(OUT, "icon.ico"), sizes=[(s, s) for s in SIZES], append_images=imgs[:-1])
    big.resize((512, 512), Image.LANCZOS).save(os.path.join(OUT, "..", "..", "..", "docs", "icon.png"))
    print("ok")
