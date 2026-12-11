"""VIScan training SDK.

On your PC:
    from viscan_train import Client
    job = Client().run("train.py", dataset="malhari", args={"steps": 200})
    job.stream_logs()

Inside a training job:
    from viscan_train import log, data_dir, output_dir
    log(step=10, loss=0.42)
"""

from .client import Client, Job, ViscanTrainError
from .track import data_dir, job_id, log, output_dir

__all__ = ["Client", "Job", "ViscanTrainError", "log", "data_dir", "output_dir", "job_id"]
__version__ = "0.1.0"
