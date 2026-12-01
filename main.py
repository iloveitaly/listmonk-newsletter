import os

from apscheduler.schedulers.background import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from structlog_config import configure_logger

from listmonk_newsletter import generate_campaign
from listmonk_newsletter.internet import wait_for_internet_connection

log = configure_logger()

DEFAULT_SCHEDULE = "0 6 * * 1"


def job() -> None:
    wait_for_internet_connection()
    generate_campaign()


def cron() -> None:
    schedule = os.environ.get("SCHEDULE", DEFAULT_SCHEDULE)
    log.info("running on schedule", schedule=schedule)

    scheduler = BlockingScheduler()
    scheduler.add_job(job, CronTrigger.from_crontab(schedule))
    scheduler.start()


if __name__ == "__main__":
    cron()
