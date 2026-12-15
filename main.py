"""
Unified Runner for API + Telegram Bot (Koyeb, Heroku, Render, VPS).

Usage:
    python main.py             # Runs FastAPI server ($PORT) + cbgram bot together
    python main.py --bot-only  # Runs only the Telegram bot (VPS)
    python main.py --api-only  # Runs only the FastAPI server
"""

import argparse
import asyncio
import logging
import sys

import uvicorn

from api.index import app as fastapi_app
from bot.client import create_bot_client, create_extra_upload_clients, create_premium_client
from bot.config import BotConfig, load_config
from bot.handlers import run_new_posts_watcher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("vegamovies.main")


class _ShortFloodWaitFilter(logging.Filter):
    """Hide noisy 1-5s Pyro/cbgram upload chunk FloodWait warnings while keeping real errors."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "FloodWait on upload.SaveBigFilePart: retrying after " in msg:
            for s in (" 1 seconds", " 2 seconds", " 3 seconds", " 4 seconds", " 5 seconds"):
                if msg.endswith(s):
                    return False
        return True


def _configure_clean_logging() -> None:
    # Stop httpx/httpcore from flooding Koyeb logs (also prevents Seedr access_token from printing)
    for noisy in ("httpx", "httpcore", "uvicorn.access", "pyrogram.session", "pyrogram.connection"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("pyrogram.core_transfer").addFilter(_ShortFloodWaitFilter())


_configure_clean_logging()


async def run_combined(config: BotConfig, run_api: bool = True, run_bot: bool = True) -> None:
    bot_client = None
    bot_started = False
    extra_started_clients = []
    watcher_task = None

    if run_bot:
        if config.is_configured:
            if config.premium_session_string:
                p_client = create_premium_client(config)
                if p_client is not None:
                    try:
                        logger.info("Starting Telegram Premium uploader session...")
                        await p_client.start()
                        config.premium_client = p_client
                        config.premium_clients.append(p_client)
                        extra_started_clients.append(p_client)
                        p_me = await p_client.get_me()
                        logger.info(
                            "Premium uploader connected as %s (id=%s, is_premium=%s)",
                            p_me.first_name or p_me.username,
                            p_me.id,
                            getattr(p_me, "is_premium", None),
                        )
                    except Exception as exc:
                        logger.warning("Failed to start PREMIUM_SESSION_STRING client: %s", exc)
                        config.premium_client = None
                        config.premium_session_failed = True

            extra_bots, extra_sess = create_extra_upload_clients(config)
            for bc in extra_bots:
                try:
                    await bc.start()
                    extra_started_clients.append(bc)
                    config.upload_clients.append(bc)
                    b_me = await bc.get_me()
                    logger.info("Extra upload bot connected as @%s (id=%s)", b_me.username, b_me.id)
                except Exception as exc:
                    logger.warning("Failed to start extra upload bot client: %s", exc)

            for sc in extra_sess:
                try:
                    await sc.start()
                    extra_started_clients.append(sc)
                    config.premium_clients.append(sc)
                    if config.premium_client is None:
                        config.premium_client = sc
                    s_me = await sc.get_me()
                    logger.info("Extra user uploader connected as %s (id=%s)", s_me.first_name or s_me.username, s_me.id)
                except Exception as exc:
                    logger.warning("Failed to start extra session uploader: %s", exc)

            bot_client = create_bot_client(config)
            logger.info("Starting cbgram Telegram bot...")
            await bot_client.start()
            bot_started = True
            config.upload_clients.insert(0, bot_client)
            config.clients_initialized = True
            me = await bot_client.get_me()
            logger.info(
                "Bot connected as @%s (id=%s) | Workers: process=%d dl=%d ul=%d | Upload clients: %d bot / %d premium",
                me.username,
                me.id,
                config.process_workers,
                config.download_workers,
                config.upload_workers,
                len(config.upload_clients),
                len(config.premium_clients),
            )
            if config.new_posts_channel_id:
                watcher_task = asyncio.create_task(run_new_posts_watcher(bot_client, config))
        else:
            logger.warning(
                "Telegram bot credentials missing (API_ID / API_HASH / BOT_TOKEN). "
                "Running FastAPI server only."
            )

    try:
        if run_api:
            uv_config = uvicorn.Config(
                fastapi_app,
                host=config.host,
                port=config.port,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(uv_config)
            logger.info("Starting FastAPI server on http://%s:%s", config.host, config.port)
            await server.serve()
        elif bot_started:
            from cbgram import idle
            logger.info("Bot running in standalone mode (--bot-only). Waiting for updates...")
            await idle()
    finally:
        if watcher_task is not None and not watcher_task.done():
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if bot_started and bot_client is not None:
            logger.info("Stopping cbgram Telegram bot...")
            try:
                await bot_client.stop()
            except Exception as exc:
                logger.warning("Error stopping bot cleanly: %s", exc)
        for ex_client in extra_started_clients:
            try:
                await ex_client.stop()
            except Exception as exc:
                logger.warning("Error stopping extra client cleanly: %s", exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run VegaMovies API + cbgram Telegram Bot")
    parser.add_argument("--bot-only", action="store_true", help="Run only the Telegram bot")
    parser.add_argument("--api-only", action="store_true", help="Run only the FastAPI web server")
    args = parser.parse_args()

    if args.bot_only and args.api_only:
        print("Cannot pass both --bot-only and --api-only", file=sys.stderr)
        sys.exit(1)

    config = load_config()
    run_api = not args.bot_only
    run_bot = not args.api_only

    try:
        asyncio.run(run_combined(config, run_api=run_api, run_bot=run_bot))
    except KeyboardInterrupt:
        logger.info("Shutdown requested by user.")


if __name__ == "__main__":
    main()
