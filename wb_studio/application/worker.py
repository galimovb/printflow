"""Queue worker wiring for the studio job kinds."""

from printflow.config import QueueSettings
from printflow.wb_studio.domain.models import PRODUCT


def queue_settings(env):
    delays = tuple(float(x.strip()) for x in env.get("PRINTFLOW_WB_RETRY_DELAYS_SEC", "15,60,180").split(","))
    if not delays or min(delays) < 0:
        raise ValueError("PRINTFLOW_WB_RETRY_DELAYS_SEC: нужны неотрицательные паузы")
    return QueueSettings(
        workers=max(1, int(env.get("PRINTFLOW_WB_WORKERS", "90"))),
        max_attempts=max(1, int(env.get("PRINTFLOW_WB_MAX_ATTEMPTS", "3"))),
        retry_delays_sec=delays,
        poll_sec=max(0.01, float(env.get("PRINTFLOW_WB_QUEUE_POLL_SEC", "2"))),
        error_pause_sec=max(0.01, float(env.get("PRINTFLOW_WB_ERROR_PAUSE_SEC", "5"))),
        first_article_number=1,
    )


def worker(studio, env, *, publication=True):
    from printflow.domain.models import JobKind
    from printflow.workers.queue import QueueWorker

    handlers = {JobKind.WB_DISCOVER: studio.discovery, JobKind.WB_CARD: studio.card,
                JobKind.WB_PRINT: studio.redraw_print_file, JobKind.OZON_PUBLISH: studio.publish_to_ozon,
                JobKind.WB_PHOTOS: studio.redraw_photos, JobKind.WB_SET: studio.make_set}
    if publication:
        handlers[JobKind.WB_PUBLISH] = studio.publish
    # Publications mostly wait out WB rate limits (429): 27 of 30 places were taken by them and only 3 cards were
    # generated (2026-11-12). They get their own ceiling inside the pool. Ozon publications wait on an import task
    # most of their time, so they get their own ceiling too and never fill the pool.
    # PRINTFLOW_OZON_PUBLISH=0 pauses the Ozon publication: a ceiling of zero means the queue never takes such a
    # job, so they wait in the queue instead of failing for want of a worker.
    paused = env.get("PRINTFLOW_OZON_PUBLISH", "1") in ("0", "false", "no")
    limits = {JobKind.WB_PUBLISH: max(1, int(env.get("PRINTFLOW_WB_PUBLISH_WORKERS", "4"))),
              JobKind.OZON_PUBLISH: 0 if paused else max(1, int(env.get("PRINTFLOW_OZON_PUBLISH_WORKERS", "60"))),
              # A photo redraw is as heavy as a new card, so it gets its own ceiling and never takes the pool.
              JobKind.WB_PHOTOS: max(1, int(env.get("PRINTFLOW_WB_PHOTOS_WORKERS", "12"))),
              JobKind.WB_SET: max(1, int(env.get("PRINTFLOW_WB_SET_WORKERS", "6")))}  # fmt: skip
    return QueueWorker(studio.repo, handlers, queue_settings(env), product=PRODUCT, kind_limits=limits)
