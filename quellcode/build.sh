#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
find app -name __pycache__ -prune -exec rm -rf {} +
tar --sort=name --mtime='2026-12-05 00:00Z' --owner=0 --group=0 --numeric-owner -C app -cf - quizboerse fonts | gzip -9n > payload.tgz
python3 -I - <<'PY'
import base64,hashlib
tgz=open('payload.tgz','rb').read()
s=open('head.sh',encoding='utf-8').read()
s=s.replace('@@SHA256@@',hashlib.sha256(tgz).hexdigest()).replace('@@PAYLOAD@@',base64.encodebytes(tgz).decode().rstrip('\n'))
open('install-quizboerse.sh','w',encoding='utf-8').write(s)
PY
chmod +x install-quizboerse.sh
bash -n install-quizboerse.sh && echo BASH-SYNTAX-OK
ls -la install-quizboerse.sh payload.tgz
