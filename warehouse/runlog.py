from contextlib import contextmanager

from django.utils import timezone

from .models import PipelineRun


@contextmanager
def track(dag, task, run_date=None, source=""):
    """Записать запуск шага в журнал. В блоке можно задать run.rows, run.message и run.status='suspicious'."""
    run = PipelineRun.objects.create(dag=dag, task=task, source=source,
                                     run_date=run_date or timezone.localdate())
    try:
        yield run
    except Exception as e:
        run.status, run.message = "failed", str(e)[:2000]
        raise
    else:
        if run.status == "running":
            run.status = "success"
    finally:
        run.finished_at = timezone.now()
        run.save()
