#!/usr/bin/env bash
# Donna installer: the same as ./bootstrap.sh (dependency check, .venv,
# packages, setup wizard, launch agents). See ./bootstrap.sh --help.
#
#   ./install.sh               interactive install + setup wizard
#   ./install.sh --dry-run     check everything and walk through the wizard
#                              without installing or writing anything
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/bootstrap.sh" "$@"
