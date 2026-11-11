#!/usr/bin/env python
import os
import sys
import tempfile

sys.pycache_prefix = os.path.join(tempfile.gettempdir(), "geodom-pycache")  # без папок __pycache__ в проекте


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
