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


def create_extra_upload_clients(config: BotConfig) -> tuple[list[Client], list[Client]]:
    """
    Build extra uploader clients from `EXTRA_BOT_TOKENS` and `EXTRA_SESSION_STRINGS`
    for multi-client parallel uploads without single-token FloodWait.
    Returns `(extra_bot_clients, extra_session_clients)`.
    """
    bot_clients: list[Client] = []
    sess_clients: list[Client] = []
    if not (config.api_id and config.api_hash):
        return bot_clients, sess_clients

    for idx, tok in enumerate(config.extra_bot_tokens, start=2):
        bot_clients.append(
            Client(
                name=f"{config.session_name}_upbot_{idx}",
                api_id=config.api_id,
                api_hash=config.api_hash,
                bot_token=tok,
                workdir=str(config.workdir),
                in_memory=True,
                no_updates=True,
            )
        )

    for idx, sstr in enumerate(config.extra_session_strings, start=2):
        sess_clients.append(
            Client(
                name=f"{config.session_name}_upsess_{idx}",
                api_id=config.api_id,
                api_hash=config.api_hash,
                session_string=sstr,
                workdir=str(config.workdir),
                in_memory=True,
                no_updates=True,
            )
        )

    return bot_clients, sess_clients
