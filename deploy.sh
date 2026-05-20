#!/bin/bash
set -e

SERVER=ubuntu@111.88.247.181
KEY=~/.ssh/ideco_bot_ed25519
REMOTE=/opt/ideco-artifact-bot

echo "==> Синхронизация файлов..."
rsync -avz --exclude='.git' --exclude='.venv' --exclude='__pycache__' \
  -e "ssh -i $KEY" \
  ./ $SERVER:$REMOTE/

echo "==> Проверка LibreOffice..."
ssh -i $KEY $SERVER "which libreoffice || which soffice || sudo apt-get install -y -q libreoffice"

echo "==> Установка зависимостей..."
ssh -i $KEY $SERVER "cd $REMOTE && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"

echo "==> Установка systemd-сервиса..."
ssh -i $KEY $SERVER "sudo cp $REMOTE/ideco-bot.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable ideco-bot && sudo systemctl restart ideco-bot"

echo "==> Статус:"
ssh -i $KEY $SERVER "sudo systemctl status ideco-bot --no-pager"
