"""Logging configuration for pi_agent_sdk."""

import logging


LogLevel = int | str


def get_logger(name: str, log_level: LogLevel | None = None) -> logging.Logger:
    """Get a logger for the given name.

    Args:
        name: The name of the logger.
              Will be prefixed with 'pi_agent_sdk'
        log_level: The logging level to set for the logger

    Returns:
        A logger instance
    """
    logger = logging.getLogger(f"pi_agent_sdk.{name}")
    if log_level is not None:
        logger.setLevel(log_level)
    return logger
