#!/usr/bin/env bash
# Double-click in macOS Finder to open a terminal ready to run media-rename CLI commands.
cd "$(dirname "$0")" || exit 1
clear
echo "========================================================================"
echo "  media-rename CLI  (dry-run by default; add --apply to rename files)"
echo "========================================================================"
echo ""
echo "Quick examples (tip: drag any folder into this window to paste its path):"
echo "  python3 run_cli.py --inspect \"/path/to/media\" --max-files 5"
echo "  python3 run_cli.py \"/path/to/media\""
echo "  python3 run_cli.py \"/path/to/media\" --naming-style plex --separate-libraries"
echo "  python3 run_cli.py \"/path/to/media\" --apply"
echo ""
echo "Run 'python3 run_cli.py --help' for all options."
echo "------------------------------------------------------------------------"
exec "${SHELL:-/bin/zsh}" -i
