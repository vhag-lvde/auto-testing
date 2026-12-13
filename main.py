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
from bot.client import create_bot_client, create_premium_client
from bot.config import BotConfig, load_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("vegamovies.main")


async def run_combined(config: BotConfig, run_api: bool = True, run_bot: bool = True) -> None:
    bot_client = None
    bot_started = False
    premium_client = None
    premium_started = False

    if run_bot:
        if config.is_configured:
            if config.premium_session_string:
                premium_client = create_premium_client(config)
                if premium_client is not None:
                    try:
                        logger.info("Starting Telegram Premium uploader session...")
                        await premium_client.start()
                        premium_started = True
                        config.premium_client = premium_client
                        p_me = await premium_client.get_me()
                        logger.info(
                            "Premium uploader connected as %s (id=%s, is_premium=%s)",
                            p_me.first_name or p_me.username,
                            p_me.id,
                            getattr(p_me, "is_premium", None),
                        )
                    except Exception as exc:
                        logger.warning("Failed to start PREMIUM_SESSION_STRING client: %s", exc)
                        premium_client = None
                        config.premium_client = None

            bot_client = create_bot_client(config)
            logger.info("Starting cbgram Telegram bot...")
            await bot_client.start()
            bot_started = True
            me = await bot_client.get_me()
            logger.info("Bot connected as @%s (id=%s)", me.username, me.id)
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
                log_level="info",
            )
            server = uvicorn.Server(uv_config)
            logger.info("Starting FastAPI server on http://%s:%s", config.host, config.port)
            await server.serve()
        elif bot_started:
            from cbgram import idle
            logger.info("Bot running in standalone mode (--bot-only). Waiting for updates...")
            await idle()
    finally:
        if bot_started and bot_client is not None:
            logger.info("Stopping cbgram Telegram bot...")
            try:
                await bot_client.stop()
            except Exception as exc:
                logger.warning("Error stopping bot cleanly: %s", exc)
        if premium_started and premium_client is not None:
            logger.info("Stopping Telegram Premium uploader session...")
            try:
                await premium_client.stop()
            except Exception as exc:
                logger.warning("Error stopping premium session cleanly: %s", exc)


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
