#!/data/data/com.termux/files/usr/bin/bash
set -e
cd "$(dirname "$0")"
if [ -n "$(git status --porcelain)" ]; then
    echo "STOP: есть локальные изменения или новые файлы."
    git status --short
    exit 1
fi
git pull --ff-only origin main
echo "Синхронизация завершена."
