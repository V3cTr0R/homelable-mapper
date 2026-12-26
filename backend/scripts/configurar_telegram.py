"""Liga os alertas do Homelable a um bot do Telegram (fork).

Antes: no Telegram, fale com @BotFather, envie /newbot e copie o token.
No shell do Proxmox:

  pct exec 101 -- /opt/homelable/backend/.venv/bin/python /opt/homelable/backend/scripts/configurar_telegram.py

O token nao aparece na tela e fica so em data/alertas-telegram.json (modo 600).
Para desligar os alertas, apague esse arquivo.
"""
import getpass
import os
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
os.chdir(BACKEND)  # o .env e lido da pasta atual
sys.path.insert(0, str(BACKEND))

from app.services import telegram  # noqa: E402
from app.services.alerts import config_path  # noqa: E402
from app.services.telegram_bot import POLL_SECONDS, pause_path  # noqa: E402


def main() -> None:
    token = getpass.getpass("Cole o token do bot (nao aparece na tela): ").strip()
    bot = telegram.call(token, "getMe")["username"]
    input(f"Abra https://t.me/{bot}, toque em Iniciar, mande um oi e aperte Enter aqui... ")
    chats = {
        u["message"]["chat"]["id"]: u["message"]["chat"]
        for u in telegram.call(token, "getUpdates")
        if u.get("message", {}).get("chat", {}).get("type") == "private"
    }
    # Qualquer pessoa pode escrever para um bot: confirmar quem recebe.
    for chat_id, chat in chats.items():
        name = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
        if input(f"Enviar os alertas para {name} (@{chat.get('username', '-')})? [s/n] ").strip().lower() == "s":
            config = {"token": token, "chat_id": chat_id}
            telegram.send(config, "Homelable: alertas ligados. Este é um teste.")
            telegram.save_private(config_path(), config)
            print("Pronto. Confira a mensagem de teste no Telegram.")
            return
    sys.exit("Nenhuma conversa escolhida. Mande uma mensagem para o bot e rode de novo.")


if __name__ == "__main__":
    # O servico para de ler as mensagens do bot enquanto este script as le.
    pause_path().touch()
    time.sleep(POLL_SECONDS + 1)
    try:
        main()
    except telegram.TelegramError as exc:
        sys.exit(f"Erro: {exc}. Nada foi gravado.")
    finally:
        pause_path().unlink(missing_ok=True)
