import asyncio
import os
import sys
from pathlib import Path
import qrcode
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

# Fix Windows console UTF-8 encoding
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from app.__main__ import load_env

load_env()
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_NAME = os.environ.get("SESSION_NAME", "sessions/fuckjoin")
PASSWORD = os.environ.get("TG_2FA_PASSWORD", "")

async def main():
    Path("sessions").mkdir(parents=True, exist_ok=True)
    
    from app.settings import parse_proxy
    proxy = parse_proxy(os.environ.get("TG_PROXY"))

    client = TelegramClient(
        SESSION_NAME,
        API_ID,
        API_HASH,
        proxy=proxy,
        device_model="Desktop",
        system_version="Windows 11",
        app_version="5.10.3 x64",
    )
    await client.connect()

    if await client.is_user_authorized():
        me = await client.get_me()
        print(f"\n[ALREADY_LOGGED_IN] You are already logged in as: {me.first_name} (@{me.username}) [ID: {me.id}]")
        await client.disconnect()
        return

    qr_login = await client.qr_login()
    
    # Save QR code as an image file
    qr_img_path = Path("sessions/login_qr.png").resolve()
    img = qrcode.make(qr_login.url)
    img.save(str(qr_img_path))

    print("\n" + "=" * 60)
    print("  TELEGRAM QR CODE LOGIN")
    print("=" * 60)
    print(f"\n1. QR Code image saved to:\n   {qr_img_path}\n")
    print("2. In your Telegram app (on phone):")
    print("   Go to: Settings -> Devices -> Link Desktop Device")
    print("   (تنظیمات -> دستگاه‌ها -> اتصال دستگاه)")
    print("   and scan the QR code!\n")
    print("=" * 60 + "\n")

    try:
        qr = qrcode.QRCode()
        qr.add_data(qr_login.url)
        qr.print_ascii(invert=True)
    except Exception:
        pass

    print("\nWaiting for QR scan (timeout: 120s)...")
    
    try:
        await qr_login.wait(timeout=120)
    except SessionPasswordNeededError:
        print("\n[2FA] Session password required, applying 2FA password automatically...")
        await client.sign_in(password=PASSWORD)
    except TimeoutError:
        print("\n[TIMEOUT] QR code expired. Please run the script again to get a new QR code.")
        await client.disconnect()
        return

    me = await client.get_me()
    print(f"\n[SUCCESS] Successfully logged in as: {me.first_name} {getattr(me, 'last_name', '') or ''} (@{me.username}) [ID: {me.id}]")
    print("Session saved permanently to sessions/fuckjoin.session!")
    print("Now you can simply run: python -m app\n")
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
