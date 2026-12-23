from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .config import ZedConfig

ENV = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    undefined=StrictUndefined,
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
)
ENV.filters["bool"] = bool


def render(cfg: ZedConfig, template: str) -> str:
    values = {"zed_" + key: value for key, value in cfg.model_dump().items()}
    values["zed_scrub_spindown_script_path"] = cfg.scrub_spindown_script_path or ""
    return ENV.get_template(template).render(**values)


def pool_schedule(cfg: ZedConfig, pool: str) -> str | None:
    """The drop-in with a pool's own calendar, None for a pool on the shared one."""
    calendar = cfg.scrub_pool_on_calendar.get(pool)
    if calendar is None:
        return None
    # The empty OnCalendar= drops the template's; Persistent and the delay stay.
    return f"[Unit]\nDescription=ZFS scrub for pool {pool}\n\n[Timer]\nOnCalendar=\nOnCalendar={calendar}\n"
