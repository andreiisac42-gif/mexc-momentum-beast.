#!/data/data/com.termux/files/usr/bin/bash
set -e
cd "$(dirname "$0")"
if [ -n "$(git status --porcelain --untracked-files=all)" ]; then
    echo "STOP: сначала проверь локальные изменения и новые файлы:"
    git status --short
    exit 1
fi
git push origin main
echo "Отправка на GitHub завершена."
