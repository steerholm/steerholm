"""PyInstaller entry point for holmd.exe: the system install's Windows
services (steerholm/winservice.py), `holmd.exe service daemon|spawner`.

Built with --windowed: a service has no console, and none is made for it.
"""
import sys

from steerholm.winservice import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
