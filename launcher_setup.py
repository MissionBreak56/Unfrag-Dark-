"""Ponto de entrada do instalador (PyInstaller). Instala ou, com --uninstall, desinstala."""
from unfrag.installer import main

if __name__ == "__main__":
    raise SystemExit(main())
