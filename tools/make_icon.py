"""Gera o ícone do app a partir da arte fornecida (tools/icon-source.png, o desenho maior)."""
import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "icon-source.png")
OUT = os.path.join(HERE, "..", "src", "unfrag", "assets")
BOX, RADIUS = (1303, 75, 1924, 672), 125  # o quadrado arredondado maior dentro da arte
SIZES = (16, 20, 24, 30, 32, 36, 40, 48, 64, 96, 128, 256)


def master() -> Image.Image:
    """Recorte em resolução original, fundo claro transparente, centralizado num quadrado sem distorcer."""
    art = Image.open(SOURCE).convert("RGBA").crop(BOX)
    w, h = art.size
    mask = Image.new("L", (w * 4, h * 4), 0)  # 4x para a borda sair suave
    ImageDraw.Draw(mask).rounded_rectangle([4, 4, w * 4 - 5, h * 4 - 5], radius=RADIUS * 4, fill=255)
    art.putalpha(mask.resize((w, h), Image.LANCZOS))
    side = max(w, h)
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    square.paste(art, ((side - w) // 2, (side - h) // 2))
    return square


def frames():
    """Cada tamanho é reduzido direto da arte original, nunca de uma redução."""
    art = master()
    return [art.resize((s, s), Image.LANCZOS) for s in SIZES]


if __name__ == "__main__":
    art = master()
    art.resize((256, 256), Image.LANCZOS).save(os.path.join(OUT, "icon.png"))
    imgs = frames()
    imgs[-1].save(os.path.join(OUT, "icon.ico"), sizes=[(s, s) for s in SIZES], append_images=imgs[:-1])
    art.resize((512, 512), Image.LANCZOS).save(os.path.join(HERE, "..", "docs", "icon.png"))
    print("ok")
