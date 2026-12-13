"""
cbgram Client factory and lifecycle helpers.
"""

import logging

from cbgram import Client

from bot.config import BotConfig
from bot.handlers import register_handlers

logger = logging.getLogger("vegamovies.bot")


def create_bot_client(config: BotConfig) -> Client:
    kwargs: dict = {
        "name": config.session_name,
        "api_id": config.api_id,
        "api_hash": config.api_hash,
        "workdir": str(config.workdir),
        "in_memory": config.in_memory,
    }
    if config.session_string:
        kwargs["session_string"] = config.session_string
    elif config.bot_token:
        kwargs["bot_token"] = config.bot_token

    app = Client(**kwargs)
    register_handlers(app, config)
    return app


def create_premium_client(config: BotConfig) -> Client | None:
    """
    Create optional secondary cbgram user-session Client for 2GB+ (up to 4GB)
    Telegram Premium uploads alongside the main bot.
    """
    if not (config.api_id and config.api_hash and config.premium_session_string):
        return None
    return Client(
        name=f"{config.session_name}_premium",
        api_id=config.api_id,
        api_hash=config.api_hash,
        session_string=config.premium_session_string,
        workdir=str(config.workdir),
        in_memory=True,
        no_updates=True,
    )
