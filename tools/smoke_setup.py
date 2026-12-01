"""Smoke test do instalador (usado no CI): copia os programas de dist/ para uma pasta temporária e
confere que o instalador e o desinstalador enxergam os arquivos. Não cria atalhos nem mexe no registro."""
import os
import sys
import tempfile

from unfrag import installer

src = sys.argv[1] if len(sys.argv) > 1 else "dist"
if installer.find_payload(src) is None:
    raise SystemExit("payload incompleto em %s" % src)
dest = os.path.join(tempfile.mkdtemp(prefix="unfrag-setup-"), "Unfrag Dark")
installer.copy_payload(src, dest)
for f in installer.PAYLOAD:
    assert os.path.isfile(os.path.join(dest, f)), f
installer.remove_tree(dest)
assert not os.path.exists(dest)
print("instalador: cópia e remoção ok em", dest)
