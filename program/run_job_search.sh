#!/bin/bash
# Runs the job search on a Mac. Used by the daily 5 AM job and by the app's "Run search now" (with "now").
# Writes only output/jobs.json and output/seen.json.
cd "$(dirname "$0")" || exit 1
PY=""
for p in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [ -x "$p" ] && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then echo "NO_PYTHON: Python 3.9 or newer wasn't found" >&2; exit 3; fi
if [ "$1" = "now" ]; then exec "$PY" -u jobsearch.py --lean; fi
"$PY" jobsearch.py --lean >/dev/null 2>&1
