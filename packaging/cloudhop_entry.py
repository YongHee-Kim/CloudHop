"""PyInstaller entry point: runs the same ``cloudhop`` command that pip installs."""

from cloudhop.cli import main

if __name__ == "__main__":
    main()
