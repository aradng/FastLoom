import logging
import re
from collections.abc import Mapping
from re import Pattern

import click


class ColoredFormatter(logging.Formatter):
    @staticmethod
    def get_colored_levelname(level_name, levelno):
        level_colors = {
            logging.DEBUG: lambda text: click.style(text, fg="bright_blue"),
            logging.INFO: lambda text: click.style(text, fg="green"),
            logging.WARNING: lambda text: click.style(text, fg="yellow"),
            logging.ERROR: lambda text: click.style(text, fg="red"),
            logging.CRITICAL: lambda text: click.style(text, fg="bright_red"),
        }
        return level_colors.get(levelno, lambda text: text)(level_name)

    def format(self, record):
        formatted_message = super().format(record)
        levelname = self.get_colored_levelname(
            record.levelname, record.levelno
        )
        name = click.style(record.name, fg="magenta")
        message = click.style(formatted_message, fg="bright_cyan")

        colorized_message = f"{levelname}: \t  {name} {message}"
        return colorized_message


class EndpointFilter(logging.Filter):
    def __init__(
        self, excluded_endpoints: tuple[Pattern | str, ...] = ()
    ) -> None:
        super().__init__()
        self.excluded_endpoints = excluded_endpoints

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, Mapping):
            endpoint = record.args.get("path")
        elif isinstance(record.args, tuple) and len(record.args) >= 3:
            endpoint = record.args[2]
        else:
            return True
        if not isinstance(endpoint, str):
            return True
        return not any(
            re.match(exp, endpoint) for exp in self.excluded_endpoints
        )


class _AttrFilter(logging.Filter):
    attr: str

    def __init__(self, excluded: tuple[Pattern | str, ...] = ()):
        super().__init__()
        self.excluded = excluded

    def filter(self, record: logging.LogRecord) -> bool:
        value: str = getattr(record, self.attr, "")
        if record.levelno >= logging.ERROR:
            return True
        return not any(re.match(exp, value) for exp in self.excluded)


class QueueFilter(_AttrFilter):
    attr = "queue"


class TopicFilter(_AttrFilter):
    attr = "topic"
