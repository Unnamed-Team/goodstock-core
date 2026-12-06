import logging
import sys


def configure_logging(level_name: str = "INFO") -> None:
    resolved_level = getattr(logging, level_name.upper(), logging.INFO)
    if not isinstance(resolved_level, int):
        resolved_level = logging.INFO

    package_logger = logging.getLogger("src")
    package_logger.setLevel(resolved_level)

    if not package_logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        package_logger.addHandler(handler)
        package_logger.propagate = False
